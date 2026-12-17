"""Separate live-data books; only BrokerWorkspace can enqueue SDK orders."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import hashlib
import json

from .trading_time import TZ

from .workspace import Workspace
from .sdk_session import (contract_for_day, BoundaryError, raw_quote_time, raw_exit_market, quote_flags,
                          regular_match, match_volume, number)
from .prices import align
from .external_positions import classify_credit_fills, credit_entry_condition, credit_report_balances
from .position_accounting import CREDIT_CONDITIONS, is_credit, position_key
from .position_engine import short_sale_restriction, short_sale_wait


def historical_order(row, day):
    """Only proven terminal history is excluded from the current trading scope."""
    if row.get('terminal') not in ('FILLED', 'CANCELLED', 'REJECTED'):
        return False
    if (row.get('send_state') == 'not_sent' and not row.get('broker_id')
            and not row.get('executions')):
        return True
    dates = []
    at = row.get('command', {}).get('at')
    if at:
        try:
            timestamp = datetime.fromisoformat(at)
            if timestamp.tzinfo is None:
                return False
            dates.append(timestamp.astimezone(TZ).date().isoformat())
        except (TypeError, ValueError):
            return False
    for fill in row.get('executions', []):
        value = str(fill.get('id', '')).split(':')[0]
        if len(value) == 8 and value.isdigit():
            try:
                dates.append(datetime.strptime(value, '%Y%m%d').date().isoformat())
            except ValueError:
                return False
    return bool(dates) and all(value < day for value in dates)


class LiveWorkspace(Workspace):
    def __init__(self, runtime, **kwargs):
        super().__init__(runtime, live=True, **kwargs)
        if not getattr(self, 'broker_execution', False):
            self.paper_notices = {}
            self.paper_stale_seconds = self.state['config']['stale_seconds']

    def _paper_book(self, symbol):
        book = self.paper_depth.get(symbol)
        if (book and 'ask' in book and book['generation'] == self.connection_generation
                and 0 <= (self.clock - book['received']).total_seconds() <= self.paper_stale_seconds):
            return book
        return None

    def _matching_depth(self, cmd):
        if getattr(self, 'broker_execution', False):
            return super()._matching_depth(cmd)
        if cmd['purpose'] != 'ENTRY' and super()._matching_depth(cmd) is None:
            return None
        return self._paper_book(cmd['symbol'])

    def _paper_notice(self, symbol, raw, stamp, *, same_time, older_book, older_trade):
        # The book and trade feeds may announce different restrictions at the same instant.
        # A pause overrides a limit-only notice in either order. Missing flags grant nothing.
        if not older_book:
            self.paper_depth.pop(symbol, None)
        prior = self.paper_notices[symbol]['phase'] if same_time else None
        # Receipt age was checked locally. Use the exchange clock only to decode the phase.
        evidence = raw_exit_market(raw, stamp['source'])
        phase = evidence[1] if evidence else prior
        if prior == 'UNKNOWN':
            phase = prior
        self.paper_notices[symbol] = dict(stamp, phase=phase)
        if phase and phase != prior and not older_trade:
            self.clock = max(self.clock, stamp['received'])
            self._send('EXIT_MARKET', symbol=symbol, source_at=stamp['received'].isoformat(),
                       market_phase=phase)
            self._drain()

    def accept_paper_quote(self, event):
        """Match against the current connection's book. Notices change phase, never last price."""
        if getattr(self, 'broker_execution', False) or not self.online or event['generation'] != self.connection_generation:
            return False
        raw = event['raw']
        symbol = str(raw.get('symbol', ''))
        contract = self.contracts.get(symbol)
        if not contract or symbol not in self.subscriptions or raw.get('exchange') not in ('TWSE', 'OTC'):
            return False
        received = datetime.fromisoformat(event['received_at'])
        source = raw_quote_time(raw, received)
        if (not source or source.date() != self.clock.date() or received.date() != self.clock.date()
                or (self.clock - received).total_seconds() > self.paper_stale_seconds):
            return False
        # Keep source ordering per stream, without subtracting two different machines' clocks.
        kind = number(raw.get('data_type', -1))
        if kind not in (1, 2):
            return False
        notice = self.paper_notices.get(symbol)
        same_time = False
        if notice and notice['generation'] == self.connection_generation:
            if source < notice['source'] or received < notice['received']:
                return False
            same_time = source == notice['source']
        previous = self.paper_depth.get(symbol)
        older_book = (previous and previous['generation'] == self.connection_generation
                      and (source < previous['source'] or received < previous['received']))
        trade = self.quotes.get(symbol) if symbol in self.fresh_symbols else None
        older_trade = (trade and (source < datetime.fromisoformat(trade['exchange_at'])
                                  or received < datetime.fromisoformat(trade['at'])))
        flags = quote_flags(raw)
        volume = match_volume(raw) if kind == 2 else 0
        stamp = dict(source=source, received=received, generation=self.connection_generation)
        if not flags or not regular_match(flags) or (kind == 2 and not volume):
            self._paper_notice(symbol, raw, stamp, same_time=same_time,
                               older_book=older_book, older_trade=older_trade)
            return False
        if same_time:  # Only strictly newer regular data may restore either stream.
            return False
        low, high = Decimal(contract['low']), Decimal(contract['high'])

        def checked_price(value):
            price = Decimal(str(value))
            if not price.is_finite() or not low <= price <= high or align(price, True, self.clock.date()) != price:
                raise ValueError('本機撮合行情超出當日範圍或不符合跳動檔位')
            return str(price)

        if kind == 1:
            if older_book:
                return False
            # Retire the superseded prices even when validation of their replacement fails.
            self.paper_depth[symbol] = stamp
            book = stamp.copy()
            for side in ('bid', 'ask'):
                prices, volumes = raw.get(side + '_prices'), raw.get(side + '_volumes')
                size = number(volumes[0]) if volumes else 0
                if size < 0 or (size and not prices):
                    raise ValueError('本機撮合最佳檔數量或價格不完整')
                book[side] = checked_price(prices[0]) if size else '0'
                book[side + '_shares'] = size * 1000
            if Decimal(book['ask']) and Decimal(book['bid']) > Decimal(book['ask']):
                raise ValueError('本機撮合買賣價倒置')
            self.clock = max(self.clock, received)
            self.paper_depth[symbol] = book
            for row in tuple(self.venue.values()):
                cmd = row['command']
                if not row['terminal'] and cmd['symbol'] == symbol and cmd['purpose'] == 'ENTRY':
                    self._match(row)
            if self._commands:
                self._drain()
            return False
        if older_trade:
            return False
        price = checked_price(raw['close'])
        self.clock = max(self.clock, received)
        book = self._paper_book(symbol) or {}
        return self._apply_quote(
            dict(symbol=symbol, at=received.isoformat(), price=price, market_order_allowed=bool(flags[1] & 16)),
            exchange_at=source.isoformat(), trade_shares=volume * 1000,
            bid=book.get('bid', '0'), ask=book.get('ask', '0'),
            bid_shares=book.get('bid_shares', 0), ask_shares=book.get('ask_shares', 0))

    def _schedule_recovery(self, message, **kwargs):
        self.recovery.update(phase='waiting_connection', message=message)

    def _recover_tick(self):
        pass  # SDK recovery owns connection/subscription truth.

    def _complete_recovery_if_ready(self):
        pass  # The coordinator also requires reports and inventory before resuming.

    def reconcile(self):
        super().reconcile()
        if not self.state['frozen']:
            self._send('REEVALUATE', symbols=sorted(self.fresh_symbols),
                       generation=self.connection_generation)
            self._drain()

    def action(self, path, body):
        if path in ('/api/quote', '/api/raw-quote', '/api/fault', '/api/holdings',
                    '/api/disconnect', '/api/reconnect', '/api/control', '/api/finish'):
            raise ValueError('即時行情帳本不接受本機測試工具；請切回離線帳本使用')
        return super().action(path, body)

    def _snapshot(self, state):
        result = super()._snapshot(state)
        result.update(mode='paper', source='SuperPy 原始即時行情', playing=self.online)
        context = self.recording_context
        result['book_account_label'] = context.get('account_label')
        result['environments'].update(
            quote_login_environment=context.get('quote_login_environment', 'unknown'),
            trade_environment=context.get('trade_environment', 'unknown'),
            execution_model=context.get('execution_model', 'local_simplified'))
        for row in result['quotes'] + result['units']:
            row['name'] = self.contracts.get(row['symbol'], {}).get('name', row['name'])
        return result


class BrokerWorkspace(LiveWorkspace):
    broker_execution = True
    simulate_exits = False
    def __init__(self, runtime, **kwargs):
        self.jobs = []
        self.reports_observed = set()
        self.reports_working = set()
        self.reports_working_prices = {}
        self.reports_generation = None
        super().__init__(runtime, **kwargs)
        self.journal.db.execute('CREATE TABLE IF NOT EXISTS broker_baseline (id INTEGER PRIMARY KEY, body TEXT)')
        row = self.journal.db.execute('SELECT body FROM broker_baseline WHERE id=1').fetchone()
        self.opening_inventory = json.loads(row[0]) if row else None
        self.baseline_id = 1
        self.baseline = None
        self._materialize_external_entries()
        self.latest_inventory = None
        self._repair_control_prices()
        self._restore_dispatch()
        self._resume_legacy_external_tp()

    def _resume_legacy_external_tp(self):
        state = self.state
        if state['day'] != self.clock.date().isoformat():
            return
        candidates = {ticket for ticket, unit in state['units'].items()
                      if unit['intent'] == 'MANUAL' and unit['opened'] > unit['closed']
                      and not unit['exit'] and not unit.get('control_hold_id')}
        if not candidates:
            return
        messages = self.journal.db.execute('SELECT body FROM outbox WHERE json_extract(body, "$.kind") = ? '
                                           'AND json_extract(body, "$.message") = ?',
                                           ('ALERT', '外部刪單：停止自動接管；剩餘部位需人工確認'))
        legacy_alerts = {(event['at'], event.get('unit')) for (body,) in messages if (event := json.loads(body))}
        inputs = self.journal.db.execute('SELECT body FROM inputs WHERE json_extract(body, "$.type") '
                                         'IN (\'TERMINAL\', \'EXTERNAL_CHANGE\', \'MANUAL_CLOSE\') ORDER BY rowid')
        restorable = set()
        orders = state['orders']
        for (body,) in inputs:
            event = json.loads(body)
            if event['type'] == 'TERMINAL':
                order = orders.get(event['order'], {})
                ticket = order.get('unit')
                if ticket not in candidates or order['purpose'] == 'ENTRY':
                    continue
                restorable.discard(ticket)
                if (order['purpose'] == 'TP' and event['status'] == order['terminal'] == 'CANCELLED'
                        and order['filled'] == order['terminal_filled'] == event['cumulative_filled']
                        and (event['at'], ticket) in legacy_alerts):
                    restorable.add(ticket)
            else:
                restorable.discard(event['ticket'])
        for ticket in sorted(restorable):
            self._send('RESUME_EXTERNAL_TP', ticket=ticket)
        if restorable:
            self._drain()

    def _restore_dispatch(self):
        orders = self.state['orders']
        rows = self.journal.db.execute('SELECT outbox.body, broker_dispatch.stage FROM broker_dispatch '
                                      'JOIN outbox USING (id) ORDER BY outbox.rowid')
        known_creates = set()
        for body, stage in rows:
            command = json.loads(body)
            key = command.get('order', command['id'])
            order = orders.get(key)
            if not order or order['terminal']:
                continue
            row = self.venue.get(key)
            if command['kind'] == 'CREATE':
                known_creates.add(key)
                if stage == 'queued' and not order['broker_id'] and not order['filled']:
                    if row is None:
                        self._create(command)
                    elif row.get('send_state') == 'queued':
                        self.jobs.append(('create', key))
                elif stage == 'started' and row and row.get('send_state') == 'queued':
                    row['send_state'] = 'sending'
            elif stage == 'queued' and row and row['broker_id'] == command['order_id'] and order['cancel_pending']:
                row['cancel_sent'] = True
                row['cancel_command'] = command['id']
                self.jobs.append(('cancel', key))
        for key, row in self.active_venue().items():
            order = orders[key]
            if not order['broker_id'] and order['terminal'] == 'CANCELLED' and not order['filled']:
                row.update(terminal='CANCELLED', watermark=0, send_state='not_sent')
            elif (key not in known_creates and row.get('send_state') == 'queued'
                  and not row['broker_id'] and not order['broker_id'] and not order['filled']):
                self.withdraw_local(key)
        self._save()

    def mark_dispatch(self, kind, key, stage):
        if kind == 'create':
            command_id = key
        else:
            command_id = self.venue[key].get('cancel_command')
            if not command_id:
                return
        self.journal.db.execute('UPDATE broker_dispatch SET stage=? WHERE id=?', (stage, command_id))

    def active_venue(self):
        orders = self.state['orders']
        return {key: row for key, row in self.venue.items() if key in orders}

    def orphan_issues(self):
        state, issues = self.state, {}
        day = self.clock.date().isoformat()
        for key, row in self.venue.items():
            if key in state['orders'] or historical_order(row, day) or self.simulate_exits and row.get('external'):
                continue
            symbol = row.get('command', {}).get('symbol')
            if not symbol:
                raise BoundaryError('原帳本有無法辨識股票的委託紀錄，不能確認可出場股數')
            issues[symbol] = '本機委託缺少對應部位，該標的出場暫停；等待原單與成交核對'
        return issues

    def set_baseline(self, inventory, fills=()):
        baseline_id = int(self.clock.strftime('%Y%m%d')) if self.simulate_exits else 1
        if self.baseline_id != baseline_id:
            row = self.journal.db.execute('SELECT body FROM broker_baseline WHERE id=?', (baseline_id,)).fetchone()
            self.opening_inventory = json.loads(row[0]) if row else None
            self.baseline_id = baseline_id
        if self.opening_inventory is None:
            state = self.state
            if any(not is_credit(state['units'][order['unit']]) for order in state['orders'].values()):
                raise ValueError('舊委託缺少庫存基準，不能重建或猜測')
            self.opening_inventory = dict(inventory)
            # Separate the observed current-day execution flows from protected existing holdings.
            seen = set()
            for fill in fills:
                if fill.get('order_class', '0') not in ('0', '9'):
                    continue
                identity = (fill['broker_id'], fill['id'])
                if identity in seen:
                    continue
                seen.add(identity)
                symbol = fill['symbol']
                self.opening_inventory[symbol] = self.opening_inventory.get(symbol, 0) - fill['shares'] * (1 if fill['side'] == 'B' else -1)
            self.journal.db.execute('INSERT INTO broker_baseline VALUES(?, ?)',
                                    (baseline_id, json.dumps(self.opening_inventory)))
        self.baseline = dict(self.opening_inventory)
        for record in self.state.get('external_imports', {}).values():
            if record.get('inventory_shares'):
                symbol = record['fill']['symbol']
                self.baseline[symbol] = self.baseline.get(symbol, 0) - record['inventory_shares']

    def _materialize_external_entries(self):
        for key, order in self.state['orders'].items():
            if not order.get('external'):
                continue
            unit = self.state['units'][order['unit']]
            executions = [dict(id=record['fill']['id'], shares=record['opened'], price=record['fill']['price'])
                          for record in self.state.get('external_imports', {}).values()
                          if record['entry'] == key and record['opened']]
            self.venue[key] = dict(command=dict(id=key, unit=unit['ticket'], purpose='ENTRY',
                symbol=unit['symbol'], side=unit['side'], shares=order['qty'],
                price=str(sum((Decimal(r['price']) * r['shares'] for r in executions), Decimal(0)) / order['qty']), tif='ROD', price_type='LMT',
                sdk_name='', order_cond=unit['entry_cond']), broker_id=order['broker_id'],
                executions=executions, terminal='FILLED', watermark=order['filled'],
                held=False, withheld=False, due=None, external=True, send_state='observed')

    def _repair_control_prices(self):
        for key, order in self.state['orders'].items():
            if order.get('manual_price') and key in self.venue:
                self.venue[key]['command']['price'] = order['manual_price']

    def _create(self, cmd):
        if cmd['id'] in self.venue:
            raise ValueError('原券商委託不可重送')
        # Persist intent before the effect, including indeterminate create outcomes.
        name = hashlib.sha256((self.run_id + ':' + cmd['id']).encode()).hexdigest()[:16]
        if any(row['command'].get('sdk_name') == name for row in self.venue.values()):
            raise ValueError('本機策略代號衝突，保留原單待核對')
        cmd = dict(cmd, sdk_name=name)
        self.venue[cmd['id']] = dict(command=cmd, broker_id=None, executions=[],
            terminal=None, held=False, withheld=False, due=None, fault='', send_state='queued')
        self._save()
        self.jobs.append(('create', cmd['id']))

    def _match(self, row, **kwargs):
        pass  # Only brokerage executions can change this book.

    def _cancel(self, key, *, command_id=None):
        row = self.venue[key]
        if row.get('cancel_sent') or row['terminal']:
            return
        row['cancel_sent'] = True
        row['cancel_command'] = command_id
        self._save()
        self.jobs.append(('cancel', key))

    def manual_exit(self, ticket):
        raise ValueError('券商模式不產生本機成交；請依實際委託與成交回報處理')

    def open(self, body):
        symbol, side = body['symbol'], body['side']
        issue = self.state.get('symbol_holds', {}).get(symbol)
        if issue:
            raise ValueError(issue)
        if self.reports_generation != self.connection_generation:
            raise ValueError('請先完成本次連線的券商庫存與回報核對')
        if not contract_for_day(self.contracts.get(symbol), self.clock.date().isoformat()):
            raise ValueError('等待可驗證的當日進場資格與商品資料')
        credit = body.get('daytrade_type') == 'credit'
        if credit:
            book = position_key(symbol, credit=True)
            quantity = self.venue_inventory.get(book, 0)
        else:
            if self.latest_inventory is None:
                raise ValueError('等待現股庫存核對')
            quantity = self.latest_inventory.get(symbol, 0)
        if (side == 'LONG' and quantity < 0) or (side == 'SHORT' and quantity > 0):
            raise ValueError('同標的券商庫存與進場方向衝突')
        return super().open(body)

    def order_issues(self):
        state, issues = self.state, self.orphan_issues()
        for key, order in state['orders'].items():
            symbol = state['units'][order['unit']]['symbol']
            row = self.venue.get(key)
            if row is None:
                issues[symbol] = '本機查無原委託，保留數量待核對'
                continue
            complete = (row['terminal'] and order['terminal'] and not order['cancel_pending']
                        and order['filled'] == order['terminal_filled'] == self._filled(row)
                        and row.get('watermark', self._filled(row)) == self._filled(row))
            if complete:
                continue  # Fully resolved history need not remain in today's SDK cache.
            if row['broker_id'] and (self.reports_generation != self.connection_generation or key not in self.reports_observed):
                issues[symbol] = '原委託尚未出現在本次券商回報'
            elif row.get('watermark', self._filled(row)) != self._filled(row):
                issues[symbol] = '券商終態與逐筆成交仍有缺口'
            elif order['cancel_pending'] and not row['terminal']:
                issues[symbol] = '等待券商確認原單撤銷'
            elif not row['broker_id'] and row.get('send_state') not in ('queued', 'not_sent') and row['terminal'] != 'REJECTED':
                issues[symbol] = '原送單結果未明，保留數量待核對'
        return issues

    def reconcile(self, holds=None):
        if holds is None or not self.online or self.reports_generation != self.connection_generation:
            raise ValueError('請先取得同一連線的券商回報與庫存')
        state = self.state
        symbols = {u['symbol'] for u in state['units'].values()} - holds.keys()
        for symbol in sorted(symbols):
            if not super()._reconciliation({symbol})['consistent']:
                holds[symbol] = '成交歸屬與庫存待核對'
        snapshot = super()._reconciliation(symbols - holds.keys())
        queued = [key for key in snapshot['orders'] if self.venue[key].get('send_state') == 'queued']
        self._send('RECONCILE', **snapshot, symbol_holds=holds, local_queued=queued)
        if not self.state['frozen']:
            self._send('REEVALUATE', symbols=sorted(self.fresh_symbols - holds.keys()),
                       generation=self.connection_generation)
        self._drain()

    def withdraw_local(self, key, reason='原委託尚未送出', *, market_status=None):
        row = self.venue[key]
        self._send('LOCAL_WITHDRAW', order=key, market_status=market_status)
        self.mark_dispatch('create', key, 'retired')
        row.update(terminal='CANCELLED', watermark=0, send_state='not_sent', not_sent_reason=reason)
        job = ('create', key)
        if job in self.jobs:
            self.jobs.remove(job)
        self._save()

    def withdraw_stale_queued_orders(self):
        retired = False
        for kind, key in list(self.jobs):
            row = self.venue[key]
            if kind != 'create' or row.get('send_state') != 'queued':
                continue
            order = self.state['orders'][key]
            unit = self.state['units'][order['unit']]
            if order['purpose'] == 'IOC':
                self.withdraw_local(key, '舊版自動出場 IOC 尚未送出，改按 ROD 規則處理')
                retired = True
            elif order['want_cancel'] or (order['purpose'] != 'ENTRY' and order['qty'] > unit['opened'] - unit['closed']):
                # This request has never crossed the SDK boundary. Retire it without a broker effect.
                self.withdraw_local(key, '部位或出場條件已變更')
                retired = True
        if retired:
            self._drain()

    def accepts_external_fill(self, fill):
        return fill.get('order_class') in ('0', '9') or credit_entry_condition(fill) is not None

    def prepare_reports(self, reports):
        return dict(reports, fills=classify_credit_fills(reports, self.state.get('external_imports', {})))

    def accept_reports(self, reports, inventory):
        self.latest_inventory = inventory
        self.reports_observed = set()
        self.reports_working.clear()
        self.reports_working_prices.clear()
        self.reports_generation = None
        if inventory is not None:
            self.set_baseline(inventory, reports['fills'])
        baseline = self.baseline if self.baseline is not None else {}
        day = self.clock.strftime('%Y%m%d')
        if not self.simulate_exits:
            references = {}
            for report in reports.get('order_rows', []):
                if report.get('short_sale_reference') and str(report.get('TradeDate')) == day:
                    symbol = str(report['StockID'])
                    references[symbol] = max(references.get(symbol, Decimal(0)), Decimal(report['short_sale_reference']))
            limits = self.state.get('short_sale_limits', {})
            for symbol, reference in references.items():
                prior = limits.get(symbol)
                if not prior or Decimal(prior['reference']) < reference:
                    self._send('SHORT_SALE_LIMIT', symbol=symbol, reference=str(reference))
        trades = [r for r in reports['trades'] if r.get('day') == day]
        by_id = {r['broker_id']: r for r in trades}
        credit_balances, credit_conflicts = credit_report_balances(reports['fills'], day)
        issues = self.orphan_issues()
        if inventory is None:
            cash_symbols = {u['symbol'] for u in self.state['units'].values() if not is_credit(u)}
            cash_symbols.update(f['symbol'] for f in reports['fills'] if f.get('order_class') in ('0', '9'))
            for symbol in cash_symbols:
                issues.setdefault(symbol, '等待現股庫存核對')
        for symbol in credit_conflicts:
            issues[symbol] = '信用成交序號重複但內容不同'
        for trade in reports['trades']:
            if trade.get('lot') == 'Common' and not trade.get('day'):
                issues[trade['symbol']] = '委託交易日尚未確認，不能當作今日委託'
        by_name = {}
        matched_trades = {}
        for trade in trades:
            if trade['name']:
                by_name.setdefault(trade['name'], []).append(trade)
        for key, row in self.active_venue().items():
            if row.get('external'):
                continue
            cmd = row['command']
            trade = by_id.get(row['broker_id']) if row['broker_id'] else None
            if trade is None and row.get('send_state') not in ('queued', 'not_sent') and len(by_name.get(cmd['sdk_name'], [])) == 1:
                trade = by_name[cmd['sdk_name']][0]
            if trade:
                if (trade['symbol'] != cmd['symbol'] or trade['side'] != ('Buy' if cmd['side'] == 'LONG' else 'Sell')
                        or trade['lot'] != 'Common'):
                    issues[cmd['symbol']] = issues[trade['symbol']] = '原單身分、商品或交易單位不符'
                    continue
                if (cmd['order_cond'] in CREDIT_CONDITIONS and trade['condition'] != cmd['order_cond']):
                    issues[cmd['symbol']] = '信用原單交易別不符，須重新核對'
                    continue
                if not row['broker_id'] and (trade['quantity'] != cmd['shares']
                        or trade['tif'] != cmd['tif'] or trade['price_type'] != cmd.get('price_type', 'LMT')
                        or trade['condition'] != cmd['order_cond']):
                    issues[cmd['symbol']] = '原單效期、交易別或股數不符'
                    continue
                matched_trades[key] = trade
                row['broker_id'] = trade['broker_id']
                self.reports_observed.add(key)
                if row['broker_id'] and not self.state['orders'][key]['broker_id']:
                    self._send('ACK', order=key, order_id=row['broker_id'])
        owned = {row['broker_id']: (key, row) for key, row in self.active_venue().items()
                 if row['broker_id'] and not row.get('external')}
        prior_external = {r['fill']['broker_id']: r['fill']['symbol']
                          for r in self.state.get('external_imports', {}).values()}
        def chronology(fill):
            sequence = fill['id'].rsplit(':', 1)[-1]
            return (fill.get('source_time', '').ljust(12, '0'), sequence.zfill(24))
        for fill in sorted(reports['fills'], key=chronology):
            if fill.get('day') != day:
                continue
            if fill['symbol'] in issues:
                continue
            match = owned.get(fill['broker_id'])
            if match:
                key, row = match
                cmd = row['command']
                if fill['symbol'] != cmd['symbol'] or fill['side'] != ('B' if cmd['side'] == 'LONG' else 'S'):
                    issues[cmd['symbol']] = issues[fill['symbol']] = '成交歸屬與原委託不符'
                    continue
                credit_condition = credit_entry_condition(fill)
                if (cmd['order_cond'] in CREDIT_CONDITIONS or credit_condition) and credit_condition != cmd['order_cond']:
                    issues[cmd['symbol']] = '成交交易別與原委託不符'
                    continue
                existing = next((x for x in row['executions'] if x['id'] == fill['id']), None)
                execution = dict(id=fill['id'], shares=fill['shares'], price=fill['price'])
                if existing and existing != execution:
                    issues[cmd['symbol']] = '成交序號重複但內容不同'
                    continue
                if not existing:
                    if self._filled(row) + fill['shares'] > cmd['shares']:
                        issues[cmd['symbol']] = '券商回報超過原委託量'
                        continue
                    row['executions'].append(execution)
                    self._save()
                    self._log('FILL', '券商成交已確認', order=key, shares=fill['shares'], price=fill['price'])
                if key + ':' + fill['id'] not in self.state['seen_fills']:
                    self._send('FILL', order=key, execution_id=fill['id'], shares=fill['shares'], price=fill['price'])
            else:
                if any(not v.get('external') and not v['broker_id'] and v.get('send_state') in ('sending', 'returned')
                       and v['terminal'] != 'REJECTED' and v['command']['symbol'] == fill['symbol']
                       and not (matched_trades.get(key, {}).get('status') == 'Failed'
                                and matched_trades[key]['filled'] == 0)
                       for key, v in self.venue.items()):
                    issues[fill['symbol']] = '同商品原送單結果未明，成交歸屬待確認'
                    continue
                if fill.get('order_class') is None:
                    issues[fill['symbol']] = '外部成交缺少交易別，等待歸屬確認'
                    continue
                if not self.accepts_external_fill(fill):
                    continue
                if fill['symbol'] not in self.contracts:
                    continue
                old = self.state.get('external_imports', {}).get(fill['broker_id'] + ':' + fill['id'])
                if old and all(fill.get(k) == v for k, v in old['fill'].items()):
                    continue
                try:
                    self._send('EXTERNAL_FILL', fill=fill, protected_inventory=baseline.get(fill['symbol'], 0))
                except ValueError as error:
                    symbol = fill['symbol']
                    issues[symbol] = issues[prior_external.get(fill['broker_id'], symbol)] = str(error)
                    continue
                prior_external[fill['broker_id']] = fill['symbol']
                if not old:
                    record = self.state['external_imports'][fill['broker_id'] + ':' + fill['id']]
                    if record['inventory_shares']:
                        self.baseline[fill['symbol']] -= record['inventory_shares']
                    self._log('EXTERNAL_FILL', '帳戶外部成交已納入；反向先沖銷，正在自動核對',
                              broker_id=fill['broker_id'], symbol=fill['symbol'], shares=fill['shares'])
        self._materialize_external_entries()
        self.external_holdings = {s: dict(COMMON=q, ODD=0) for s, q in baseline.items()}
        self.venue_inventory = {} if inventory is None else {
            s: inventory.get(s, 0) - baseline.get(s, 0)
            for s in {u['symbol'] for u in self.state['units'].values() if not is_credit(u)}}
        self.venue_inventory.update(credit_balances)
        for key, row in self.active_venue().items():
            if row.get('external') or row['command']['symbol'] in issues:
                continue
            trade = matched_trades.get(key)
            if trade:
                watermark = max(trade['filled'], self._filled(row), row.get('watermark', 0))
                row['watermark'] = watermark
                terminal = {'Filled': 'FILLED', 'Cancelled': 'CANCELLED',
                            'PartFilled_Cancelled': 'CANCELLED', 'Failed': 'REJECTED'}.get(trade['status'])
                if (trade['status'] in ('Submitted', 'PartFilled') and not row['terminal']
                        and watermark == self._filled(row)):
                    self.reports_working.add(key)
                if terminal:
                    row['terminal'] = terminal
                    if not self.state['orders'][key]['terminal']:
                        cmd = row['command']
                        terminal_function = 'D' if terminal == 'CANCELLED' else 'I'
                        routes = {report['exit_restriction'] for report in reports.get('order_rows', [])
                                  if report.get('exit_restriction') and report.get('OrderFunc') == terminal_function
                                  and report.get('OrdLot') in (0, '0') and str(report.get('TradeDate')) == day
                                  and str(report.get('StockID')) == cmd['symbol']
                                  and report.get('Side') == ('B' if cmd['side'] == 'LONG' else 'S')
                                  and (row['broker_id'] and str(report.get('OrderNo')) == row['broker_id']
                                       or terminal_function == 'I' and trade.get('sequence')
                                       and trade['sequence'] in (str(report.get('CNTN')), str(report.get('CNT'))))}
                        route = next(iter(routes)) if len(routes) == 1 else None
                        self._send('TERMINAL', order=key, status=terminal, cumulative_filled=watermark,
                                   exit_restriction=route, short_sale_reference=trade.get('short_sale_reference'),
                                   explicit_cancel=trade.get('explicit_cancel', False))
        self._save()
        self._drain()
        self.withdraw_stale_queued_orders()
        self.reports_generation = self.connection_generation
        return issues

    def _snapshot(self, state):
        expected = {}
        for unit in state['units'].values():
            if is_credit(unit):
                continue
            expected[unit['symbol']] = expected.get(unit['symbol'], 0) + (unit['opened'] - unit['closed']) * (1 if unit['side'] == 'LONG' else -1)
        observed = self.latest_inventory or {}
        differences = {symbol: observed.get(symbol, 0) - (self.baseline or {}).get(symbol, 0) - qty
                       for symbol, qty in expected.items()
                       if self.latest_inventory is not None and observed.get(symbol, 0) - (self.baseline or {}).get(symbol, 0) != qty}
        snapshot = super()._snapshot(state)
        for unit in snapshot['units']:
            restriction = short_sale_restriction(state, unit, self.clock)
            if restriction and unit['position'] > 0 and unit['intent'] != 'MANUAL':
                unit['short_sale_restriction'] = dict(reference=restriction['reference'],
                                                     waiting=short_sale_wait(state, unit, self.clock))
        for order in snapshot['orders']:
            row = self.venue.get(order['id'], {})
            order.update(send_state=row.get('send_state'), not_sent_reason=row.get('not_sent_reason'))
        held = {u['symbol'] for u in state['units'].values()
                if not u.get('simulated_exit') and (u['opened'] > u['closed'] or u['state'] != 'CLOSED')}
        held.update(differences)
        return {**snapshot, 'mode': 'broker', 'inventory_difference': differences,
                'account_frozen': state['frozen'],
                'frozen': state['frozen'] or bool(held and held <= state.get('symbol_holds', {}).keys())}


class SimulatedExitWorkspace(BrokerWorkspace):
    simulate_exits = True

    def __init__(self, runtime, **kwargs):
        super().__init__(runtime, **kwargs)
        self.simulation_notice_start = len(self.state.get('simulation_exits', ()))
        self.inventory_confirmed_at = None

    def _restore_dispatch(self):
        if any(not order.get('external') for order in self.state['orders'].values()):
            raise BoundaryError('模擬出場帳本含有券商委託，請核對帳本來源')

    def _create(self, cmd):
        raise BoundaryError('模擬出場只允許本機訊號')

    def _cancel(self, key, *, command_id=None):
        raise BoundaryError('模擬出場禁止撤銷券商委託')

    def _snapshot(self, state):
        result = super()._snapshot(state)
        exits = state.get('simulation_exits', ())
        result.update(mode='hybrid', simulation_exits=list(exits[-100:]),
                      simulation_exit_count=len(exits),
                      simulation_notice_ids=[record['id'] for record in exits[self.simulation_notice_start:][-100:]],
                      broker_inventory=self.latest_inventory,
                      broker_inventory_at=self.inventory_confirmed_at)
        return result
