"""Simulated executions, local market playback, and position views.

The engine owner holds this object and its SQLite connection on one thread.
The paper venue is deliberately simple; it does not model exchange priority.
"""
from collections import deque
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from uuid import uuid4
import csv
import hashlib
import io
import json
import os
import time

from .trading_time import TZ
from .prices import (DEFAULT_GUARD_TICKS, align, decimal, guard_ticks, is_etf, preview_price, product_for,
                     sell_tax, targets)
from .journal import Journal
from .recording import REPORT_EVIDENCE, Recorder
from .market import retry_delay
from .working_orders import cancellation_plan, execution_average, working_rows
from .order_options import WATCH_LIMIT, entry_options
from .position_accounting import (average, entries, active_order, projected_cost, is_credit, position_key,
                                  CREDIT_CONDITIONS)
from .position_engine import (CLOSING_START, DEFAULTS, DEFAULT_EXIT_REPRICE_SECONDS, closing_intent,
                              exit_reprice_seconds, normalize_schedule)


CATALOG = {'2330': ('台積電', '100'), '2317': ('鴻海', '50'),
           '2454': ('聯發科', '1000')}


def write_manifest(path, run_id):
    path = Path(path)
    stage = path.with_name('current-' + run_id + '-' + uuid4().hex + '.tmp')
    stage.write_text(json.dumps({'run': run_id}), encoding='utf-8')
    os.replace(stage, path)  # A process interruption keeps the previous complete pointer.


def synthetic_source():
    day = datetime.now(TZ).date().isoformat()
    start = datetime.fromisoformat(day + 'T09:00:00+08:00')
    paths = {
        '2330': [(0, '100'), (60, '104'), (120, '101'), (200, '105'), (270, '102')],
        '2317': [(0, '50'), (50, '50.5'), (100, '48'), (200, '49'), (270, '50')],
        '2454': [(0, '1000'), (80, '960'), (160, '990'), (270, '1010')],
    }
    result = []
    for seconds in range(0, 270 * 60 + 1, 30):
        minute = D(seconds) / 60
        for symbol, points in paths.items():
            a, b = next(((a, b) for a, b in zip(points, points[1:])
                         if a[0] <= minute <= b[0]), (points[-2], points[-1]))
            fraction = (minute - a[0]) / (b[0] - a[0])
            price = align(D(a[1]) + (D(b[1]) - D(a[1])) * fraction, True, day)
            result.append(dict(at=(start + timedelta(seconds=seconds)).isoformat(),
                               symbol=symbol, price=str(price)))
    return result


def csv_source(text):
    result = []
    for row in csv.DictReader(io.StringIO(text.lstrip('\ufeff'))):
        at = datetime.fromisoformat(row['at'])
        if at.tzinfo is None:
            raise ValueError('CSV 時間須含時區')
        row['symbol'] = row['symbol'].strip().upper()
        if row['symbol'] not in CATALOG and not is_etf(row['symbol']):
            raise ValueError('CSV 限 2330、2317、2454 及新臺幣整張 ETF')
        price = decimal(row['price'])
        if align(price, True, at.astimezone(TZ).date(), symbol=row['symbol']) != price:
            raise ValueError('CSV 價格須符合商品跳動檔位')
        result.append(dict(at=at.astimezone(TZ).isoformat(), symbol=row['symbol'],
                           price=str(price)))
    if not result or len(result) > 50000:
        raise ValueError('CSV 須包含 1 至 50000 筆行情')
    if len({r['symbol'] for r in result}) > WATCH_LIMIT:
        raise ValueError('CSV 最多 50 檔商品')
    result.sort(key=lambda row: row['at'])
    if len({row['at'][:10] for row in result}) != 1:
        raise ValueError('初版每輪限單一交易日期')
    return result


class Workspace:
    def __init__(self, runtime, *, new=False, config=None, source=None, resume=False, reference_data=None, live=False,
                 recording_context=None, market_now=None, awaiting_login=False, publish=True):
        self.live = live
        self.on_activity = None
        self.should_stop = lambda: False
        self.runtime = Path(runtime).resolve()
        self.runtime.mkdir(parents=True, exist_ok=True)
        manifest = self.runtime / 'current.json'
        existing = None
        if manifest.exists() and not new:
            existing = json.loads(manifest.read_text(encoding='utf-8'))['run']
            if not existing.isalnum():
                raise ValueError('演練識別不合法')
        self.run_id = existing or uuid4().hex
        path = self.runtime / (self.run_id + '.sqlite3')
        if existing is None:
            config = {'limit_guard_ticks': DEFAULT_GUARD_TICKS,
                      'force': DEFAULTS['force'], 'closing_fallback': DEFAULTS['closing_fallback'],
                      'exit_reprice_seconds': DEFAULT_EXIT_REPRICE_SECONDS, **(config or {})}
        self.journal = Journal(str(path), config)
        self.journal.db.execute('CREATE TABLE IF NOT EXISTS demo (id INTEGER PRIMARY KEY, body TEXT)')
        self.journal.db.execute('CREATE TABLE IF NOT EXISTS demo_source (id INTEGER PRIMARY KEY, body TEXT)')
        row = self.journal.db.execute('SELECT body FROM demo WHERE id=1').fetchone()
        saved = json.loads(row[0]) if row else None
        self.recording_context = dict(recording_context or (saved or {}).get('recording_context') or dict(
            execution_model='broker' if getattr(self, 'broker_execution', False) else 'local_simplified',
            trade_environment='unknown' if getattr(self, 'broker_execution', False) else 'none',
            quote_login_environment='unknown' if live else 'none',
            quote_source='live_raw' if live else 'offline'))
        self.recovered = saved is not None
        stored_source = self.journal.db.execute('SELECT body FROM demo_source WHERE id=1').fetchone()
        self.source = json.loads(stored_source[0]) if stored_source else ([] if live else (deepcopy(source) if source else synthetic_source()))
        self.source_fingerprint = hashlib.sha256(json.dumps(self.source, sort_keys=True).encode()).hexdigest()
        if not stored_source:
            self.journal.db.execute('INSERT INTO demo_source VALUES(1, ?)', (json.dumps(self.source),))
        self.source_kind = 'SuperPy 原始即時行情' if live else saved['source_kind'] if saved else ('已錄製成交行情回放' if source and source[0].get('provenance') else 'CSV 自備資料' if source else '固定腳本示意行情')
        if live and saved and awaiting_login:
            # A fast PC must not advance an offline, restored journal past a trading
            # boundary before the first clock sample. Reattach advances it in _update_reference.
            self.clock = datetime.fromisoformat(self.state.get('now') or saved['clock'])
        elif live:
            self.clock = market_now() if market_now else datetime.now(TZ)
        else:
            self.clock = datetime.fromisoformat(saved['clock'] if saved else self.source[0]['at'])
        self.cursor = saved['cursor'] if saved else 0
        self.speed = saved['speed'] if saved else 54
        self.playing = bool(resume and saved and saved.get('playing'))
        self.online = not self.recovered and not live
        self.link_available = True
        self._link_restore_at = None
        self.connection_generation = saved.get('connection_generation', 0) + 1 if saved else 1
        self.recovery = dict(phase='idle', attempt=0, next_retry=None, message='本機通道可用')
        self._recovery_due = None
        self.venue = saved['venue'] if saved else {}
        self.manual_fills = saved.get('manual_fills', []) if saved else []
        self.quotes = saved['quotes'] if saved else {}
        # A fresh book supplies finite simulated liquidity. Never edit the recorded quote.
        self.paper_depth = {}
        self.events = saved['events'] if saved else []
        self.faults = {}
        self.contracts = saved['contracts'] if saved else (reference_data if reference_data is not None else self._contracts())
        self.disposal = saved.get('disposal', []) if saved else []
        self.desired_subscriptions = set(saved.get('watch_symbols', self.contracts)) if saved else set(self.contracts)
        # Older live books saved the demo trio without marking its origin. Only
        # retire an intact seed, never a partial/custom list or an active position.
        if live and saved and 'explicit_watch' not in saved:
            seed = {'2330', '2317', '2454'}
            if seed <= self.desired_subscriptions:
                self.desired_subscriptions -= seed
        if live:
            self.desired_subscriptions.update(self.required_symbols())
        self.subscriptions = set(self.desired_subscriptions) if self.online else set()
        self.fresh_symbols = set() if self.recovered else set(self.quotes)
        self.external_holdings = saved.get('external_holdings', {}) if saved else {}
        self.venue_inventory = saved.get('venue_inventory') if saved else {}
        if self.venue_inventory is None:
            # Migration of old local-model books only; this is not a broker inventory query.
            self.venue_inventory = {}
            for row in self.venue.values():
                cmd = row['command']
                book = position_key(cmd['symbol'], credit=cmd.get('order_cond') in CREDIT_CONDITIONS)
                self.venue_inventory[book] = self.venue_inventory.get(book, 0) + self._filled(row) * (1 if cmd['side'] == 'LONG' else -1)
            for fill in self.manual_fills:
                unit = self.state['units'][fill['unit']]
                book = position_key(unit['symbol'], credit=is_credit(unit))
                self.venue_inventory[book] = self.venue_inventory.get(book, 0) - fill['shares'] * (1 if unit['side'] == 'LONG' else -1)
        self.recorder = Recorder(self.runtime / 'records', self.run_id)
        self.review_views = {}
        self._start_recording()
        self._commands = deque()
        self._wall = time.monotonic()
        self._advance = 0.0
        stored_executions = {k: deepcopy(v['executions']) for k, v in self.venue.items()}
        for record in self.state.get('external_imports', {}).values():
            if record['entry'] and record['opened'] and record['entry'] not in stored_executions:
                stored_executions.setdefault(record['entry'], [])
        for key in list(stored_executions):
            if key not in self.venue:
                stored_executions[key] = [dict(id=r['fill']['id'], shares=r['opened'], price=r['fill']['price'], at=r['at'])
                                          for r in self.state.get('external_imports', {}).values() if r['entry'] == key and r['opened']]
        self._send('POSITION_POLICY', executions=stored_executions, manual_ids=[r['id'] for r in self.manual_fills])
        self._send('BOOTSTRAP', day=self.clock.date().isoformat(),
                   contracts=self.contracts, disposal=self.disposal)
        if not self.recovered and not live:
            self._send('HEALTH', api_ok=True, report_channel_ok=True, quote_channel_ok=True)
            self._send('RECONCILE', **self._reconciliation())
            self.step()
        elif self.recovered:
            self._log('ALERT', '已載入原帳本，正在自動恢復；保留原委託，不重送')
            self._schedule_recovery('重建通道、訂閱及策略帳務')
        self._drain()
        self._save()
        if publish:
            write_manifest(manifest, self.run_id)

    @property
    def state(self):
        return self.journal.state

    def _contracts(self):
        first = {}
        for row in self.source:
            first.setdefault(row['symbol'], D(row['price']))
        return {symbol: self._paper_contract(symbol, price) for symbol, price in first.items()}

    def _paper_contract(self, symbol, price):
        day = self.clock.date()
        low = align(price * D('.9'), True, day, symbol=symbol)
        high = align(price * D('1.1'), False, day, symbol=symbol)
        if not low < price < high or align(price, True, day, symbol=symbol) != price:
            raise ValueError('參考價須符合商品跳動檔位並留有模擬漲跌空間')
        return dict(product=product_for(symbol), daytrade=True,
                    name=CATALOG.get(symbol, ('模擬 ETF' if is_etf(symbol) else symbol,))[0],
                    reference=str(price), low=str(low), high=str(high),
                    eligibility='離線資料 · 整張當沖示意',
                    entry_conditions={'LONG': ['CASH', CREDIT_CONDITIONS[0]], 'SHORT': ['CASH_SELLING', CREDIT_CONDITIONS[1]]},
                    exit_conditions={'LONG': ['CASH', CREDIT_CONDITIONS[1]], 'SHORT': ['CASH', CREDIT_CONDITIONS[0]]})

    def _add_paper_etf(self, body):
        if self.live or getattr(self, 'broker_execution', False) or body.get('run_id') != self.run_id:
            raise ValueError('請回到原本的離線模擬帳本新增 ETF')
        symbol = str(body.get('symbol', '')).strip().upper()
        if not is_etf(symbol):
            raise ValueError('請輸入新臺幣 ETF 代號，例如 0050、00878 或 00981A')
        if symbol in self.contracts:
            raise ValueError('此商品已在清單，請直接選取')
        if len(self.contracts) >= WATCH_LIMIT:
            raise ValueError('模擬清單最多 50 檔')
        contract = self._paper_contract(symbol, decimal(str(body.get('reference', ''))))
        contracts = {**self.contracts, symbol: contract}
        self._send('REFERENCE', day=self.clock.date().isoformat(), contracts=contracts, disposal=self.disposal)
        self.contracts = contracts
        self.desired_subscriptions.add(symbol)
        if self.online:
            self.subscriptions.add(symbol)
        self.recorder.emit('reference_data', dict(at=self.clock.isoformat(), contracts=contracts))
        self._save()
        return dict(symbol=symbol)

    def required_symbols(self):
        state = self.state
        active = {order['unit'] for order in state['orders'].values()
                  if not order['terminal'] or order['filled'] != order['terminal_filled']}
        required = {u['symbol'] for key, u in state['units'].items()
                    if key in active or u['opened'] > u['closed']}
        required.update(row['command']['symbol'] for row in self.venue.values()
                        if not row.get('terminal') and row.get('command', {}).get('symbol'))
        return required

    def _save(self):
        body = dict(source_kind=self.source_kind,
                    clock=self.clock.isoformat(), cursor=self.cursor, speed=self.speed,
                    venue=self.venue, manual_fills=self.manual_fills, quotes=self.quotes,
                    events=self.events[-500:], contracts=self.contracts, disposal=self.disposal,
                    playing=self.playing, connection_generation=self.connection_generation,
                    venue_inventory=self.venue_inventory, external_holdings=self.external_holdings)
        body['watch_symbols'] = sorted(self.desired_subscriptions)
        body['explicit_watch'] = True
        body['recording_context'] = self.recording_context
        self.journal.db.execute('INSERT OR REPLACE INTO demo VALUES(1, ?)',
                                (json.dumps(body, ensure_ascii=False),))

    def _log(self, kind, message, **fields):
        event = dict(at=self.clock.isoformat(), kind=kind, message=message, **fields)
        self.events.append(event)
        self.events = self.events[-500:]
        self.recorder.emit('activity', event)
        if kind == 'ALERT':
            event['resolved'] = False
        if self.on_activity:
            self.on_activity(deepcopy(event))

    def _send(self, kind, **fields):
        state = self.state
        previous = state.get('now')
        if previous:
            self.clock = max(self.clock, datetime.fromisoformat(previous))
        self.clock += timedelta(microseconds=1)
        event = dict(id=uuid4().hex, type=kind, at=self.clock.isoformat(), **fields)
        simulate_exits = getattr(self, 'simulate_exits', False)
        if simulate_exits:
            event['simulate_exits'] = True
        if self.live:
            event['live_quotes'] = True
            reader = getattr(self, 'read_timed_depth', None)
            if reader and self.online and not simulate_exits and self.clock.time() < CLOSING_START:
                config = state['config']
                if kind == 'SCHEDULE' and fields.get('evaluate'):
                    # An earlier cutoff can make this very event the first eligible one.
                    config = config | fields['schedule']
                force = closing_intent(self.clock.time(), config) == 'FORCE'
                symbols = {u['symbol'] for u in state['units'].values()
                           if u['opened'] > u['closed'] and (force or u['intent'] == 'FORCE')}
                if symbols:
                    event['timed_depth'] = reader(self.connection_generation, symbols)
        if getattr(self, 'broker_execution', False):
            event['broker_scope'] = True
        self.recorder.emit('input', event)
        commands = self.journal.apply(event)
        if kind == 'POSITION_POLICY':
            updated = self.state
            for key, row in self.venue.items():
                if key in updated['orders']:
                    row['command']['unit'] = updated['orders'][key]['unit']
            aliases = updated.get('position_aliases', {})
            for fill in self.manual_fills:
                if fill['unit'] in aliases:
                    fill.setdefault('original_unit', fill['unit'])
                    fill['unit'] = aliases[fill['unit']]
        self._commands.extend(commands)
        for command in commands:
            self.recorder.emit('command', command)
        if kind in ('FILL', 'EXTERNAL_FILL', 'RECONCILE', 'TERMINAL'):
            updated = self.state
            for key, control in updated.get('order_controls', {}).items():
                previous_control = state.get('order_controls', {}).get(key, {})
                if control.get('manual_intervention') and control['status'] != previous_control.get('status'):
                    self.recorder.emit('control_result', dict(at=self.clock.isoformat(), control_id=key,
                                       status=control['status'], message=control.get('message', ''),
                                       monitoring_stopped=control.get('monitoring_stopped', False)))
            reviewed = {ticket: dict(unit, sell_tax=str(sell_tax(updated['config'], unit['symbol'], updated['day'])))
                        for ticket, unit in updated['units'].items()}
            self.recorder.emit('position_review', dict(at=self.clock.isoformat(),
                               units=reviewed, venue_inventory=self.venue_inventory))
        if kind == 'OPERATION_FAILED' and not event.get('symbol'):
            self._schedule_recovery('查核結果未明的原委託')

    def _drain(self):
        # One bounded event pump; persisted outbox is never used as a replay queue.
        count = 0
        while self._commands:
            count += 1
            if count > 256:
                self.playing = False
                raise RuntimeError('本輪命令超過離線演練上限，請保留資料核對')
            cmd = self._commands.popleft()
            kind = cmd['kind']
            if cmd.get('reason') == 'CLOSE_RESOLVED':
                for event in self.events:
                    prior = event.get('command', {})
                    if prior.get('reason') == 'CLOSE_REMAINDER' and prior.get('unit') == cmd['unit']:
                        event['resolved'] = True
                kind = 'RECONCILED'
            self._log(kind, cmd.get('message') or {
                'CREATE': '準備券商委託' if getattr(self, 'broker_execution', False) else '產生模擬委託',
                'CANCEL': '要求撤銷券商委託' if getattr(self, 'broker_execution', False) else '撤銷模擬委託',
                'RECONCILE_REQUIRED': '等待委託、成交與策略庫存核對',
                'BOOT_REQUEST': '產生初始化要求',
                'HEALTH_CHECK_REQUEST': '產生健康檢查要求',
                'LOGOUT_REQUEST': '產生離線暫停要求',
            }.get(kind, kind), command=cmd)
            if kind == 'CREATE':
                self._create(cmd)
            elif kind == 'CANCEL':
                self._cancel(cmd['order'], command_id=cmd['id'])
            elif kind == 'BOOT_REQUEST':
                self._schedule_recovery('核心要求重建業務狀態')
        self._save()

    def _create(self, cmd):
        if cmd['id'] in self.venue:
            raise ValueError('原模擬委託不可重送')
        if not self.online:
            raise ValueError('通道未恢復，不能建立本機委託')
        if cmd['purpose'] != 'ENTRY':
            unit = self.state['units'][cmd['unit']]
            reserved = sum(o['qty'] - o['filled'] for key, o in self.state['orders'].items()
                           if key != cmd['id'] and o['unit'] == cmd['unit'] and o['purpose'] != 'ENTRY'
                           and not (o['terminal'] and o['filled'] == o['terminal_filled']))
            available = max(0, unit['opened'] - unit['closed'] - reserved)
            if cmd['shares'] > available:
                raise ValueError('平倉量超過已確認部位扣除在途預留')
        fault = '' if cmd.get('paper_fill') else self.faults.pop(cmd['symbol'], '')
        row = dict(command=cmd, broker_id='SIM-' + cmd['id'], executions=[],
                   terminal=None, fault=fault, held=False, withheld=False,
                   due=(self.clock + timedelta(seconds=3)).isoformat() if fault == 'delay' else None)
        self.venue[cmd['id']] = row
        self._save()
        if fault == 'unknown':
            row['withheld'] = True
            self._match(row, deliver=False)
            self._send('OPERATION_FAILED', message='演練回報遺失：原委託已被本機執行器接收，先核對不重送')
            return
        self._send('ACK', order=cmd['id'], order_id=row['broker_id'])
        if fault == 'reject':
            row['terminal'] = 'REJECTED'
            self._save()
            self._send('TERMINAL', order=cmd['id'], status='REJECTED', cumulative_filled=0)
        else:
            self._match(row)

    def _filled(self, row):
        return sum(x['shares'] for x in row['executions'])

    def _matching_depth(self, cmd):
        symbol = cmd['symbol']
        quote = self.quotes.get(symbol)
        if (quote and symbol in self.fresh_symbols
                and 0 <= (self.clock - datetime.fromisoformat(quote['at'])).total_seconds() <= 6):
            return quote if self.live else self.paper_depth.get(symbol)
        return None

    def _match(self, row, *, deliver=True, finish=False):
        if row['terminal'] or (row['held'] and not finish):
            return
        if row['due'] and self.clock < datetime.fromisoformat(row['due']):
            return
        cmd = row['command']
        if not self.online:
            return
        buying = cmd['side'] == 'LONG'
        remaining = cmd['shares'] - self._filled(row)
        q = None
        if cmd.get('paper_fill') and cmd['purpose'] == 'ENTRY':
            # A user-specified fill is a venue execution, never a market quote.
            price, qty = D(cmd['price']), remaining
        else:
            q = self._matching_depth(cmd)
            if q is None:
                # A resting entry can wait. Immediate orders must finish on this attempt.
                if cmd['purpose'] != 'ENTRY' or cmd['tif'] == 'ROD':
                    return
                price, qty = D(0), 0
            else:
                price = D(q['ask'] if buying else q['bid'])
                available = q['ask_shares'] if buying else q['bid_shares']
                eligible = price > 0 and (cmd.get('price_type') == 'MKT' or
                                         (price <= D(cmd['price']) if buying else price >= D(cmd['price'])))
                qty = min(remaining, (max(0, available) // 1000) * 1000) if eligible else 0
        if cmd['tif'] == 'FOK' and qty < remaining:
            qty = 0
        if row['fault'] == 'partial' and cmd['tif'] != 'FOK' and not finish and qty >= 2000:
            qty = 1000
            row['held'] = True
        if qty:
            if q is not None and not getattr(self, 'broker_execution', False):
                q['ask_shares' if buying else 'bid_shares'] -= qty
            execution = dict(id=uuid4().hex, shares=qty, price=str(price), at=self.clock.isoformat())
            row['executions'].append(execution)
            book = position_key(cmd['symbol'], credit=cmd['order_cond'] in CREDIT_CONDITIONS)
            self.venue_inventory[book] = self.venue_inventory.get(book, 0) + qty * (1 if buying else -1)
            if self._filled(row) == cmd['shares']:
                row['terminal'] = 'FILLED'
            self._save()  # Venue custody precedes delivery; reconciliation can recover lost reports.
            if deliver and not row['withheld']:
                self._send('FILL', order=cmd['id'], execution_id=execution['id'], shares=qty, price=str(price))
                if row['fault'] == 'duplicate':
                    self._send('FILL', order=cmd['id'], execution_id=execution['id'], shares=qty, price=str(price))
                self._log('FILL', '指定價建倉' if cmd.get('paper_fill') else '模擬成交',
                          order=cmd['id'], shares=qty, price=str(price))
        if cmd['tif'] in ('IOC', 'FOK') and row['terminal'] is None:
            row['terminal'] = 'CANCELLED'
        self._save()
        if row['terminal'] and deliver and not row['withheld']:
            self._send('TERMINAL', order=cmd['id'], status=row['terminal'],
                       cumulative_filled=self._filled(row))

    def _cancel(self, key, *, command_id=None):
        row = self.venue[key]
        if self.faults.get(row['command']['symbol']) == 'cancel_unknown':
            self.faults.pop(row['command']['symbol'])
            row['withheld'] = True
            self._send('OPERATION_FAILED', message='演練撤單回報不明；保留原單並等待核對')
            return
        if row['terminal'] is None:
            row['terminal'] = 'CANCELLED'
        self._save()
        self._send('TERMINAL', order=key, status=row['terminal'],
                   cumulative_filled=self._filled(row))

    def _apply_quote(self, row, **overrides):
        if not self.live and row.get('reference') and self.contracts.get(row['symbol']) != row['reference']:
            self.contracts[row['symbol']] = deepcopy(row['reference'])
            self.recorder.emit('reference_data', dict(at=self.clock.isoformat(), contracts=self.contracts))
            self.reconcile()
        if row['symbol'] not in self.contracts:
            raise ValueError('行情商品不在目前商品清單')
        self.recorder.emit('raw_quote', dict(row=row, fields=overrides,
                           generation=self.connection_generation, source=self.source_kind))
        mode = overrides.pop('mode', row.get('mode', 'COMMON'))
        data_type = overrides.pop('data_type', row.get('data_type', 2))
        simtrade = overrides.pop('simtrade', row.get('simtrade', 0))
        generation = overrides.pop('generation', self.connection_generation)
        source_at = datetime.fromisoformat(row['at'])
        if source_at.tzinfo is None:
            raise ValueError('行情時間須含時區')
        if source_at.astimezone(TZ).date() != self.clock.date():
            raise ValueError('行情跨日，需先建立相符交易日的參考資料')
        self.clock = max(self.clock, datetime.fromisoformat(row['at']))
        if (not self.online or generation != self.connection_generation or mode != 'COMMON'
                or data_type != 2 or simtrade != 0):
            return False
        if not 0 <= (self.clock - source_at).total_seconds() <= self.state['config']['stale_seconds']:
            return False
        price = decimal(row['price'])
        q = dict(last=str(price), bid=str(price), ask=str(price),
                 trade_shares=1000, bid_shares=100000, ask_shares=100000,
                 market_order_allowed=row.get('market_order_allowed', not self.live))
        q.update(overrides)
        for name in ('last', 'bid', 'ask'):
            val = D(q[name])
            if not val.is_finite() or val < 0:
                raise ValueError('報價必須為有限非負數')
            if val > 0 and align(val, True, self.clock.date(), symbol=row['symbol']) != val:
                raise ValueError('報價須符合商品跳動檔位')
            q[name] = str(val)
        for name in ('trade_shares', 'bid_shares', 'ask_shares'):
            if type(q[name]) is not int or q[name] < 0:
                raise ValueError('成交與最佳檔數量須為非負整數股')
        q['at'] = row['at']
        # Equal source timestamps can contain distinct trades. Preserve receive order in the ledger.
        previous = self.quotes.get(row['symbol'])
        if previous and source_at < datetime.fromisoformat(previous['at']):
            return False
        self.quotes[row['symbol']] = q
        if not self.live:
            self.paper_depth[row['symbol']] = q.copy()
        self.fresh_symbols.add(row['symbol'])
        self.recorder.emit('accepted_trade', dict(symbol=row['symbol'], **q))
        resting = tuple(self.venue.values())
        self._complete_recovery_if_ready()
        self._send('QUOTE', symbol=row['symbol'], mode='COMMON', indicative=False,
                   source_at=source_at.isoformat(), **{k: v for k, v in q.items() if k != 'at'})
        self._drain()
        for order in resting:
            if order['command']['symbol'] == row['symbol']:
                self._match(order)
        self._drain()
        return True

    def _timer(self):
        broker_execution = getattr(self, 'broker_execution', False)
        if self.recovery['phase'] != 'idle' and not broker_execution:
            return
        if self.online and not broker_execution:
            self._send('HEALTH', api_ok=True, report_channel_ok=True, quote_channel_ok=True)
        fields = {}
        if broker_execution:
            fields['working_exits'] = sorted(self.reports_working) if self.reports_generation == self.connection_generation else []
            if fields['working_exits']:
                fields['working_exit_prices'] = dict(self.reports_working_prices)
        self._send('TIMER', trading_day=True, **fields)
        self._drain()

    def update_schedule(self, values):
        if not isinstance(values, dict):
            raise ValueError('請提供交易時間設定')
        state = self.state
        schedule, adjusted_from = normalize_schedule(state['config'], values)
        if any(state['config'].get(key) != value for key, value in schedule.items()):
            self._send('SCHEDULE', schedule=schedule, evaluate=self.online and not state['frozen'])
            self._drain()
        return dict(schedule=schedule, adjusted_from=adjusted_from)

    def update_exit_reprice(self, seconds):
        seconds = exit_reprice_seconds({'exit_reprice_seconds': seconds})
        if self.state['config'].get('exit_reprice_seconds') != seconds:
            self._send('EXIT_REPRICE_SETTING', seconds=seconds)
            self._drain()
        return dict(exit_reprice_seconds=seconds)

    def step(self):
        if self.cursor >= len(self.source):
            self.playing = False
            return False
        at = self.source[self.cursor]['at']
        while self.cursor < len(self.source) and self.source[self.cursor]['at'] == at:
            row = self.source[self.cursor]
            self.cursor += 1
            fields = {k: row[k] for k in ('bid', 'ask', 'bid_shares', 'ask_shares', 'trade_shares') if k in row}
            self._apply_quote(row, **fields)
        self._timer()
        if self.cursor == len(self.source):
            self.playing = False
        self._save()
        return True

    def tick(self):
        self._recover_tick()
        wall = time.monotonic()
        elapsed, self._wall = wall - self._wall, wall
        if not self.playing:
            self._advance = 0
            return
        self._advance += elapsed * self.speed
        frames = 0
        while self.cursor < len(self.source) and frames < 30:
            delta = max(0, (datetime.fromisoformat(self.source[self.cursor]['at']) - self.clock).total_seconds())
            if self._advance < delta:
                break
            self._advance -= delta
            self.step()
            frames += 1

    def seek(self, value):
        target = datetime.fromisoformat(value if 'T' in value else self.clock.date().isoformat() + 'T' + value + '+08:00')
        if target.tzinfo is None or target.date() != self.clock.date() or target < self.clock:
            raise ValueError('只接受同日向前推進；回起點請建立新演練')
        self.playing = False
        while self.cursor < len(self.source) and datetime.fromisoformat(self.source[self.cursor]['at']) <= target:
            if self.should_stop():
                self._save()
                return
            self.step()
            if self.cursor % 30 == 0 and self.on_activity:
                self.on_activity(dict(kind='PROGRESS', message='正在推進行情至 ' + self.clock.strftime('%H:%M:%S')))
        self.clock = max(self.clock, target)
        self._timer()

    def preview(self, symbol, price, side, lots=1, *, credit=False):
        if side not in ('LONG', 'SHORT') or symbol not in self.contracts:
            raise ValueError('商品或方向不支援')
        c = self.contracts[symbol]
        if type(lots) is not int or lots <= 0:raise ValueError('張數須為正整數')
        estimate, shares, scale_in = projected_cost(self.state['units'].values(), symbol, side, lots * 1000,
                                                   preview_price(price, symbol), credit=credit)
        tp, sl = targets(estimate, side, self.state['config'], D(c['low']), D(c['high']), self.clock.date(), symbol=symbol)
        return dict(tp=str(tp), sl=str(sl), low=c['low'], high=c['high'], average=str(estimate), shares=shares, scale_in=scale_in)

    def open(self, body, *, paper_fill=False):
        broker = getattr(self, 'broker_execution', False)
        if paper_fill and (broker or body.get('price_type', 'LMT') != 'LMT' or body.get('tif', 'ROD') != 'ROD'):
            raise ValueError('指定價建倉僅限本機模擬，請輸入指定成交價')
        if not broker and not self.online:
            raise ValueError('本機帳本尚未恢復，請先完成連線與帳務核對')
        spec = entry_options(body, self.contracts, self.quotes.get(body.get('symbol'), {}).get('last'),
                             day=self.clock.date())
        if self.live and broker:
            quote = self.quotes.get(body['symbol'])
            if body['symbol'] not in self.desired_subscriptions or body['symbol'] not in self.fresh_symbols or not quote or not 0 <= (self.clock - datetime.fromisoformat(quote['at'])).total_seconds() <= 6:
                raise ValueError('請先加入股票清單，並等待本次連線的有效成交行情')
        elif self.live and body['symbol'] not in self.desired_subscriptions:
            raise ValueError('請先將商品加入股票清單')
        if paper_fill:
            spec['paper_fill'] = True
        lots = body['lots']
        if type(lots) is not int or lots <= 0:
            raise ValueError('張數須為正整數')
        side = body['side']
        credit = is_credit(spec)
        # Each transaction type has one net inventory per stock.
        for unit in self.state['units'].values():
            entry_active = any(active_order(self.state['orders'][key]) for key in entries(unit))
            if (unit['symbol'] == body['symbol'] and is_credit(unit) == credit and unit['side'] != side
                    and (unit['opened'] > unit['closed'] or entry_active)):
                raise ValueError('本機參考不支援同股雙向同時管理；請先了結原部位。雙向沖抵歸屬需另訂策略。')
        ticket = 'U-' + uuid4().hex[:12]
        self._send('MANUAL_OPEN', ticket=ticket, symbol=body['symbol'], side=side,
                   shares=lots * 1000, **spec)
        self._drain()
        return self.state.get('open_requests', {}).get(ticket, ticket)

    def _reconciliation(self, symbols=None):
        state = self.state
        selected = {key: unit for key, unit in state['units'].items()
                    if symbols is None or unit['symbol'] in symbols}
        orders = {key: deepcopy(order) for key, order in state['orders'].items()
                  if order['unit'] in selected}
        venue = {key: row for key, row in self.venue.items()
                 if key in orders}
        for key, o in orders.items():
            if key not in self.venue:
                raise ValueError('本機執行器查無原委託，不能自動恢復或重送')
            row = self.venue[key]
            o.update(broker_id=row['broker_id'], filled=self._filled(row),
                     terminal=row['terminal'],
                     terminal_filled=self._filled(row) if row['terminal'] else None,
                     cancel_pending=False, want_cancel=False)
        units, inventory, seen = {}, {}, []
        for key, row in venue.items():
            seen.extend(key + ':' + x['id'] for x in row['executions'])
        for ticket, unit in selected.items():
            allocations = unit.get('entry_fills', [])
            opened = sum(r['shares'] for r in allocations)
            attributed = sum(x['shares'] for x in self.manual_fills if x['unit'] == ticket) + unit.get('external_closed', 0)
            closed = sum(self._filled(v) for v in venue.values()
                         if v['command']['unit'] == ticket and v['command']['purpose'] != 'ENTRY') + attributed
            units[ticket] = dict(opened=opened, closed=closed,
                                 notional=str(sum((D(x['price']) * x['shares'] for x in allocations), D(0))),
                                 cost_basis=unit['cost_basis'], closed_basis=unit['closed_basis'],
                                 attributed_manual_closed=attributed)
            sign = 1 if unit['side'] == 'LONG' else -1
            key = position_key(unit['symbol'], credit=is_credit(unit))
            inventory[key] = inventory.get(key, 0) + (opened - closed) * sign
        independent = {key: self.venue_inventory.get(key, 0) for key in inventory}
        consistent = inventory == independent
        allocated = {}
        for unit in selected.values():
            for fill in unit.get('entry_fills', []) + unit.get('closing_fills', []):
                key = (fill['order'], fill['id'])
                entry = next((r for r in self.venue[fill['order']]['executions'] if r['id'] == fill['id']), None)
                if not entry or D(entry['price']) != D(fill['price']):consistent = False
                allocated[key] = allocated.get(key, 0) + fill['shares']
        for key, row in venue.items():
            if row['command']['purpose'] == 'ENTRY':
                for fill in row['executions']:
                    if allocated.get((key, fill['id']), 0) != fill['shares']:consistent = False
        sides = {}
        for unit in selected.values():
            if unit['opened'] > unit['closed']:
                sides.setdefault(position_key(unit['symbol'], credit=is_credit(unit)), set()).add(unit['side'])
        if any(len(directions) > 1 for directions in sides.values()):
            consistent = False
        return dict(day=self.clock.date().isoformat(), consistent=consistent, orders=orders,
                    units=units, strategy_inventory=independent, seen_fills=seen)

    def reconcile(self):
        if not self.online:
            raise ValueError('請先恢復演練連線')
        # Recover retained executions through the same allocation path as the original report.
        state = self.state
        pending = [(x.get('at', ''), key, x) for key, row in self.venue.items() for x in row['executions']
                   if key in state['orders'] and not row.get('external') and key + ':' + x['id'] not in state['seen_fills']]
        for _, key, fill in sorted(pending, key=lambda r: (r[0], self.state['orders'][r[1]]['purpose'] != 'ENTRY')):
            if not self.state['orders'][key]['broker_id'] and self.venue[key]['broker_id']:
                self._send('ACK', order=key, order_id=self.venue[key]['broker_id'])
            self._send('FILL', order=key, execution_id=fill['id'], shares=fill['shares'], price=fill['price'])
        for fill in self.manual_fills:
            if fill['id'] not in self.state.get('manual_closed_ids', []):
                self._send('MANUAL_CLOSE', ticket=fill['unit'], execution_id=fill['id'], shares=fill['shares'])
        # Snapshot comes from the separate venue, never UI-entered consistent=True.
        # The local venue is authoritative after a simulated lost cancellation reply.
        for key, order in self.state['orders'].items():
            if order.get('manual_cancel_id') and not self.venue[key]['terminal']:
                self._send('ORDER_CONTROL_RESULT', control_id=order['manual_cancel_id'],
                           status='not_sent', message='本機核對後原單仍在，未停止監控')
        snapshot = self._reconciliation()
        for key, order in snapshot['orders'].items():
            if not self.state['orders'][key]['broker_id'] and order['broker_id']:
                self._send('ACK', order=key, order_id=order['broker_id'])
        self._send('BOOTSTRAP', day=self.clock.date().isoformat(),
                   contracts=self.contracts, disposal=self.disposal)
        self._send('RECONCILE', **snapshot)
        for row in self.venue.values():
            row['withheld'] = False
        if not self.state['frozen']:
            for event in self.events:
                if event['kind'] == 'ALERT':
                    event['resolved'] = True
            self._log('RECONCILE', '已依原委託、逐筆模擬成交及策略庫存差額核對')
        self._drain()
        if not self.state['frozen']:
            self.recovery.update(phase='idle', attempt=0, next_retry=None, message='通道、訂閱與帳務已恢復')
            self._recovery_due = None

    def cancel_paper(self, payload):
        if getattr(self, 'broker_execution', False):
            raise ValueError('券商帳本不可使用本機撤單')
        if not self.online:
            raise ValueError('待模擬帳本恢復後再撤單')
        plan = cancellation_plan(payload, self.run_id, working_rows(self.state, self.venue, self.run_id))
        results = []
        for row, request in plan:
            if self.should_stop():
                break
            key = request['logical_order']
            control_id = uuid4().hex
            self._send('ORDER_CONTROL_REQUEST', control_id=control_id, request=request)
            self._cancel(key)
            self._drain()
            if not self.venue[key]['terminal']:
                self._send('ORDER_CONTROL_RESULT', control_id=control_id, status='unknown',
                           message='本機撤單結果待核對，不重送')
            status = self.state['order_controls'][control_id]['status']
            results.append(dict(broker_id=row['broker_id'], status=status))
            self._log('ORDER_CONTROL', '本機手動撤單' + ('已確認' if status == 'confirmed' else '待核對'),
                      control_id=control_id, symbol=row['symbol'], unit=request['ticket'])
            self._save()
            if status == 'unknown':
                break
        return dict(results=results, total=len(plan))

    def manual_exit(self, ticket):
        unit = self.state['units'][ticket]
        if self.state['frozen'] or not self.online:
            raise ValueError('先恢復連線並核對結果，才能演練人工平倉')
        self._send('EXTERNAL_CHANGE', ticket=ticket)
        self._drain()
        unit = self.state['units'][ticket]
        related = [o for o in self.state['orders'].values() if o['unit'] == ticket]
        if any(not (o['terminal'] and o['filled'] == o['terminal_filled']) for o in related):
            raise ValueError('仍有場上單或成交缺口，保留人工接手狀態')
        qty = unit['opened'] - unit['closed']
        if qty <= 0:
            raise ValueError('已沒有可平倉股數')
        quote = self.quotes[unit['symbol']]
        if (self.clock - datetime.fromisoformat(quote['at'])).total_seconds() > 6:
            raise ValueError('行情已過期，先提供新行情')
        price = decimal(quote['bid'] if unit['side'] == 'LONG' else quote['ask'])
        available = quote['bid_shares'] if unit['side'] == 'LONG' else quote['ask_shares']
        qty = min(qty, (available // 1000) * 1000)
        if not qty:
            raise ValueError('沒有可用對手盤，保留人工接手狀態')
        self.manual_fills.append(dict(id=uuid4().hex, unit=ticket, shares=qty,
                                     price=str(price), at=self.clock.isoformat()))
        book = position_key(unit['symbol'], credit=is_credit(unit))
        self.venue_inventory[book] = self.venue_inventory.get(book, 0) - qty * (1 if unit['side'] == 'LONG' else -1)
        self._save()
        self._log('MANUAL_FILL', '人工平倉演練已產生逐筆歸屬成交', unit=ticket, shares=qty)
        self.reconcile()

    def action(self, path, body):
        if path == '/api/paper-etf':
            return self._add_paper_etf(body)
        if path in ('/api/open', '/api/paper-position'):
            direct = path == '/api/paper-position'
            if getattr(self, 'broker_execution', False):
                if direct:
                    raise ValueError('指定價建倉僅限本機模擬')
                return dict(ticket=self.open(body))
            ticket = self.open(body, paper_fill=True) if direct else self.open(body)
            state = self.state
            key = entries(state['units'][ticket])[-1]
            order = state['orders'][key]
            return dict(ticket=ticket, order_id=key, filled=order['filled'], terminal=order['terminal'])
        if path == '/api/preview':
            return self.preview(body['symbol'], body['price'], body['side'], credit=body.get('daytrade_type') == 'credit')
        if path == '/api/control':
            action = body['action']
            if action == 'play':
                self.playing = not self.playing and self.cursor < len(self.source)
                self._wall = time.monotonic()
            elif action == 'pause':
                self.playing = False
            elif action == 'step':
                self.playing = False
                self.step()
            elif action == 'seek':
                self.seek(body['at'])
            elif action == 'speed':
                speed = body['value']
                if isinstance(speed, bool) or not isinstance(speed, (int, float)) or not 1 <= speed <= 3000:
                    raise ValueError('倍率限 1 至 3000')
                self.speed = speed
            else:
                raise ValueError('未知播放操作')
        elif path == '/api/quote':
            self.playing = False
            self.clock += timedelta(seconds=1)
            symbol = body.pop('symbol')
            price = body.pop('last')
            self._apply_quote(dict(symbol=symbol, price=price, at=self.clock.isoformat()), **body)
            self._timer()
        elif path == '/api/raw-quote':
            symbol, price, at = body.pop('symbol'), body.pop('last'), body.pop('source_at')
            self._apply_quote(dict(symbol=symbol, price=price, at=at), **body)
            self._timer()
        elif path == '/api/holdings':
            if self.state['units']:
                raise ValueError('既有庫存基準請在此帳本第一筆交易前設定')
            common, odd = body['common_shares'], body['odd_shares']
            if (type(common) is not int or common < 0 or common % 1000
                    or type(odd) is not int or not 0 <= odd < 1000 or body['symbol'] not in self.contracts):
                raise ValueError('整股需為 1000 股整數倍；零股限 0 至 999 股')
            self.external_holdings[body['symbol']] = dict(COMMON=common, ODD=odd)
            self._log('HOLDINGS', '設定本機既有庫存基準；不納入本策略出場', symbol=body['symbol'], common=common, odd=odd)
        elif path == '/api/fault':
            kind = body['kind']
            if kind not in ('delay', 'partial', 'reject', 'unknown', 'duplicate', 'cancel_unknown', 'clear'):
                raise ValueError('未知故障類型')
            self.faults[body['symbol']] = '' if kind == 'clear' else kind
            self._log('FAULT', '已設定下筆委託的演練情境', symbol=body['symbol'], scenario=kind)
        elif path == '/api/reconcile':
            self.reconcile()
        elif path == '/api/disconnect':
            self.online = False
            self.link_available = False
            seconds = body.get('restore_after')
            if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 1 <= seconds <= 300):
                raise ValueError('通道恢復時間限 1 至 300 秒')
            self._link_restore_at = time.monotonic() + seconds if seconds else None
            self.connection_generation += 1
            self.subscriptions.clear()
            self.fresh_symbols.clear()
            self._send('DISCONNECTED')
            self._drain()
            self._schedule_recovery('通道中斷，持續退避重試')
        elif path == '/api/reconnect':
            self.link_available = True
            self._schedule_recovery('通道已可用，正在恢復訂閱與帳務', immediate=True)
            self._recover_tick()
        elif path == '/api/cancel':
            return self.cancel_paper(body)
        elif path == '/api/finish':
            row = self.venue[body['order']]
            row['held'] = False
            self._match(row, finish=True)
            self._drain()
        elif path == '/api/manual-exit':
            self.manual_exit(body['ticket'])
        else:
            raise ValueError('未知操作')
        self._save()
        return dict(ok=True)

    def snapshot(self):
        return self._snapshot(self.state)

    def _snapshot(self, state):
        cfg = dict(state['config'], limit_guard_ticks=guard_ticks(state['config']),
                   exit_reprice_seconds=exit_reprice_seconds(state['config']))
        fee, borrow = D(cfg['fee']), D(cfg['borrow'])
        exits_by_unit = {}
        for row in self.venue.values():
            if row['command']['purpose'] != 'ENTRY':
                exits_by_unit.setdefault(row['command']['unit'], []).extend(row['executions'])
        for fill in self.manual_fills:
            exits_by_unit.setdefault(fill['unit'], []).append(fill)
        units = []
        for u in state['units'].values():
            if u.get('simulated_exit'):
                continue
            position = u['opened'] - u['closed']
            tax = sell_tax(cfg, u['symbol'], state['day'])
            unit_average = average(u)
            last = D(self.quotes.get(u['symbol'], {}).get('last', str(unit_average)))
            sign = 1 if u['side'] == 'LONG' else -1
            exits = exits_by_unit.get(u['ticket'], ())
            exit_value = sum((D(x['price']) * x['shares'] for x in exits), D(0))
            exit_value += D(u.get('external_exit_value', '0'))
            allocated = D(u['closed_basis'])
            # A lost report is not yet confirmed application P&L.
            if sum(x['shares'] for x in exits) + u.get('external_closed', 0) != u['closed']:
                exit_value = D(0)
                realized = None
            else:
                costs = (allocated + exit_value) * fee + (exit_value if sign == 1 else allocated) * tax
                costs += allocated * borrow if sign == -1 else 0
                realized = sign * (exit_value - allocated) - costs
            unrealized = sign * (last - unit_average) * position
            net_unrealized = unrealized - (unit_average + last) * position * fee
            net_unrealized -= (last if sign == 1 else unit_average) * position * tax
            net_unrealized -= unit_average * position * borrow if sign == -1 else 0
            units.append({**u, 'name': self.contracts.get(u['symbol'], {}).get('name', u['symbol']),
                          'sell_tax': str(tax),
                          'position': position, 'average': str(unit_average), 'last': str(last),
                          'unrealized': str(net_unrealized), 'unrealized_gross': str(unrealized),
                          'realized': str(realized) if realized is not None else None,
                          'exit_value': str(exit_value),
                          'pnl_pct': str(sign * (last / unit_average - 1) * 100) if unit_average else '0'})
        orders = []
        for key, order in state['orders'].items():
            cmd = self.venue.get(key, {}).get('command', {})
            status = order['terminal'] or ('CANCEL_PENDING' if order['cancel_pending'] else
                     'WAIT_ACK' if not order['broker_id'] else 'PARTIAL' if order['filled'] else 'WORKING')
            if order['terminal'] and order['filled'] != order['terminal_filled']:
                status = 'WAIT_FILL_DETAILS'
            average_fill = execution_average(self.venue.get(key, {}).get('executions', ()), order['filled'])
            orders.append(dict(id=key, **order, symbol=cmd.get('symbol'), side=cmd.get('side'),
                               average_fill=average_fill,
                               created_at=cmd.get('at'),
                               **({'paper_fill': True} if cmd.get('paper_fill') else {}),
                               price=cmd.get('price'), price_type=cmd.get('price_type', 'LMT'),
                               exit_trigger=cmd.get('exit_trigger'), tif=cmd.get('tif'), status=status))
        quotes = [dict(symbol=symbol, name=self.contracts.get(symbol, {}).get('name', symbol), **q,
                       fresh=self.online and symbol in self.fresh_symbols and 0 <= (self.clock - datetime.fromisoformat(q['at'])).total_seconds() <= cfg['stale_seconds'])
                  for symbol, q in self.quotes.items()]
        market = {quote['symbol']: quote for quote in quotes if D(quote['last']) > 0}
        held = {unit['symbol'] for unit in units if unit['position'] > 0}
        priced = held & market.keys()
        marked = sum((D(unit['unrealized']) for unit in units
                      if unit['position'] > 0 and unit['symbol'] in priced), D(0))
        # Show the same net-price rounding as the position engine in the parameter guide.
        example_tp, example_sl = targets(D('100'), 'LONG', cfg, D('90'), D('110'), self.clock.date(), symbol='2330')
        return dict(run_id=self.run_id, recovered=self.recovered, mode='offline', ledger_day=state.get('day'),
                    target_example=dict(tp=str(example_tp), sl=str(example_sl)),
                     symbol_holds=dict(state.get('symbol_holds', {})),
                    order_controls=list(state.get('order_controls', {}).values())[-50:],
                    working_orders=[] if getattr(self, 'broker_execution', False)
                    else working_rows(state, self.venue, self.run_id),
                    clock=self.clock.isoformat(), playing=self.playing, speed=self.speed,
                    cursor=self.cursor, total=len(self.source), source=self.source_kind,
                    source_fingerprint=self.source_fingerprint,
                    online=self.online, frozen=state['frozen'], phase=state['phase'],
                     effective_schedule=dict(force=min(cfg['force'], CLOSING_START.isoformat()),
                                             closing_fallback=CLOSING_START.isoformat()),
                    recovery={**self.recovery, 'generation': self.connection_generation,
                              'desired_subscriptions': sorted(self.desired_subscriptions),
                              'subscriptions': sorted(self.subscriptions),
                              'fresh_symbols': sorted(self.fresh_symbols)},
                    recording=self.recorder.status(), venue_inventory=self.venue_inventory,
                    external_holdings=self.external_holdings,
                    environments=dict(quote_source=self.source_kind, quote_login_environment='none',
                                      trade_environment='none', execution_model='local_simplified', validation_stage='development'),
                    config=cfg, used=state['used'], contracts=self.contracts,
                    units=units, orders=orders, quotes=quotes,
                    alerts=[e for e in self.events if e['kind'] == 'ALERT' and not e.get('resolved')][-12:] +
                    ([dict(at=self.clock.isoformat(), kind='ALERT', message='診斷紀錄有缺口或寫入異常；交易帳本仍獨立保存。')]
                     if self.recorder.status()['error'] or self.recorder.status()['dropped'] else []),
                    events=list(reversed(self.events[-100:])), faults=self.faults,
                    valuation=dict(unrealized=str(marked) if priced or not held else None,
                                   priced=len(priced), held=len(held),
                                   uses_last_trade=any(not market[symbol]['fresh'] for symbol in priced)),
                    summary=dict(unrealized=str(sum((D(u['unrealized']) for u in units), D(0))),
                                 realized=str(sum((D(u['realized']) for u in units if u['realized'] is not None), D(0))),
                                 closed=sum(u['state'] == 'CLOSED' and bool(u['opened']) for u in units)))

    def export(self):
        return dict(snapshot=self.snapshot(), core=self.state,
                    inputs=[json.loads(row[0]) for row in self.journal.db.execute('SELECT body FROM inputs ORDER BY rowid')],
                    commands=[json.loads(row[0]) for row in self.journal.db.execute('SELECT body FROM outbox ORDER BY rowid')],
                    paper_venue=self.venue, attributed_manual_fills=self.manual_fills)

    def close(self):
        self.playing = False
        if self.on_activity:
            self.on_activity(dict(kind='PROGRESS', message='正在保存帳本與未完成狀態'))
        self._save()
        self.recorder.emit('session_end', dict(at=self.clock.isoformat(), run_id=self.run_id))
        status = self.recorder.close()
        if not status['complete']:
            self.events.append(dict(at=self.clock.isoformat(), kind='ALERT', message='部分診斷紀錄未保存，交易帳本另行保存', resolved=False))
            self._save()
            if self.on_activity:
                self.on_activity(dict(kind='PROGRESS', message='診斷紀錄有缺口；交易帳本已另行保存'))
        if self.on_activity:
            self.on_activity(dict(kind='PROGRESS', message='正在關閉資料庫'))
        self.journal.close()

    def _start_recording(self):
        self.recorder.emit('session_start', dict(run_id=self.run_id, config=self.state['config'],
                           source=self.source_kind, **self.recording_context, contracts=self.contracts,
                           source_fingerprint=self.source_fingerprint))

    def set_recording_context(self, context):
        if self.recording_context != context:
            self.recording_context = dict(context)
            self.recorder.emit('environment', dict(at=self.clock.isoformat(), **context))
            self._save()

    def record_review_view(self, topic, view):
        # Archive completed reads. Exclude account identifiers and all order-control fields.
        if topic == 'working_review':
            keys = ('broker_id', 'symbol', 'side', 'quantity', 'filled', 'remaining',
                    'price', 'price_type', 'tif', 'day', 'status', 'issue', 'origin', 'purpose')
            data = {'orders': [{k: row[k] for k in keys if k in row} for row in view['orders']
                               if row.get('issue') or not row.get('terminal')]}
        else:
            keys = ('order_id', 'symbol', 'side', 'price', 'quantity', 'unit', 'condition',
                    'tif', 'kind', 'day', 'at', 'sequence', 'code', 'message', *REPORT_EVIDENCE)
            data = {kind: [{k: row[k] for k in keys if k in row} for row in view[kind]]
                    for kind in ('orders', 'fills')}
            data.update(order_count=view['order_count'], fill_count=view['fill_count'])
        read_at = view['read_at']
        signature = (self.recorder.session, read_at[:10], view.get('generation'), data)
        if self.review_views.get(topic) != signature and self.recorder.emit(topic, dict(at=read_at, **data)):
            self.review_views[topic] = signature

    def rotate_recording(self):
        self.recorder.emit('session_end', dict(at=self.clock.isoformat(), run_id=self.run_id))
        self.recorder.close()
        old = self.recorder
        text = old.path.read_text(encoding='utf-8')
        status = old.status()
        self.recorder = Recorder(self.runtime / 'records', self.run_id)
        self._start_recording()
        return dict(filename=old.path.name, text=text, status=status)

    def _schedule_recovery(self, message, *, immediate=False):
        if self.should_stop():
            return
        if self.recovery['phase'] == 'idle' or self._recovery_due is None:
            self.recovery['attempt'] = 0
            self._recovery_due = time.monotonic() + 1
        if immediate:
            self._recovery_due = time.monotonic()
        self.recovery.update(phase='waiting', message=message,
                             next_retry=time.time() + max(0, self._recovery_due - time.monotonic()))

    def _recover_tick(self):
        if self.should_stop() or self.recovery['phase'] == 'idle':
            return
        try:
            if self._link_restore_at is not None and time.monotonic() >= self._link_restore_at:
                self.link_available = True
                self._link_restore_at = None
            if self.recovery['phase'] == 'waiting_data':
                self._complete_recovery_if_ready()
                return
            if self._recovery_due is None or time.monotonic() < self._recovery_due:
                return
            if not self.link_available:
                raise ValueError('本機通道仍中斷')
            self.online = True
            self.subscriptions = set(self.desired_subscriptions)
            self._send('HEALTH', api_ok=True, report_channel_ok=True, quote_channel_ok=True)
            self.recovery.update(phase='waiting_data', next_retry=None, message='已恢復訂閱，等待本次連線的新成交')
            self._log('RECOVERY', '通道與訂閱已恢復，核對本次資料及原委託', subscriptions=sorted(self.subscriptions))
            self._complete_recovery_if_ready()
        except (ValueError, OSError) as error:
            attempt = self.recovery['attempt'] + 1
            delay = retry_delay(attempt)
            self._recovery_due = time.monotonic() + delay
            self.recovery.update(phase='waiting', attempt=attempt, next_retry=time.time() + delay,
                                 message=str(error))
            self._log('RECOVERY', '恢復尚未完成，' + str(delay) + ' 秒後重試', attempt=attempt)

    def _complete_recovery_if_ready(self):
        if self.recovery['phase'] != 'waiting_data':
            return
        needed = {u['symbol'] for u in self.state['units'].values() if u['opened'] > u['closed']}
        if not needed.issubset(self.fresh_symbols):
            return
        self.reconcile()
        if self.state['frozen']:
            raise ValueError('原委託、成交與本機庫存仍有差異，保留預留並持續查核')
