"""Review a position or replace a disputed journal without dispatching orders."""
from collections import defaultdict
import hashlib
import json
import tempfile
import time
from uuid import uuid4

from .live_workspace import BrokerWorkspace
from .order_options import contract_for_day
from .position_accounting import is_credit
from .working_orders import OPEN_CONTROLS
from .workspace import write_manifest


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _check_local(work, day, action):
    state = work.state
    if not state.get('day') or state['day'] > day:
        raise ValueError('原帳本交易日無法確認，請先核對日期')
    if (work.jobs or work.order_issues() or any(c['status'] in OPEN_CONTROLS
                                               for c in state.get('order_controls', {}).values())
            or any(not o['terminal'] or o['cancel_pending'] or o['filled'] != o['terminal_filled']
                   for o in state['orders'].values())
            or any(row.get('conflicting_create') and not row.get('broker_id') for row in work.venue.values())):
        raise ValueError('仍有未結委託、撤單或成交明細待確認，請先核對原單，不能重建帳本')
    held = defaultdict(int)
    for unit in state['units'].values():
        qty = unit['opened'] - unit['closed']
        if not qty or action == 'resume':
            continue
        if is_credit(unit) or unit['side'] != 'LONG':
            raise ValueError('仍有信用或放空部位，不能轉為現股續抱或略過核對')
        if (state['day'] == day and (unit.get('control_hold_id') or unit['intent'] == 'MANUAL')
                and (not unit.get('dismissal') or unit.get('manual_scope_change'))):
            raise ValueError('今日有人工接手的部位，不能重置後重新啟動自動出場')
        held[unit['symbol']] += qty
    if action == 'carry' and (not held or state['day'] == day):
        raise ValueError('僅能確認前一交易日留下的現股多單')
    return dict(held)


def _restore_dismissals(state, book):
    """Keep a same-day handoff only when it is still the very same filled position."""
    if state['day'] != book.state['day']:
        return {}

    def identity(source, unit):
        return (unit['symbol'], unit['side'], unit['entry_cond'], unit['opened'], unit['closed'],
                sorted((source['orders'][f['order']]['broker_id'], f['id'], f['shares'], f['price'])
                       for f in unit['entry_fills']))

    manual = {}
    for unit in state['units'].values():
        if not unit.get('dismissal') or unit['opened'] <= unit['closed']:
            continue
        current = book.state
        expected = identity(state, unit)
        matches = [u for u in current['units'].values() if identity(current, u) == expected]
        if len(matches) != 1:
            raise ValueError(unit['symbol'] + ' 已移交手動的成交或股數已變更，請重新核對原帳本')
        qty = unit['opened'] - unit['closed']
        manual[unit['symbol']] = qty
        review = dict(unit['dismissal'], ticket=matches[0]['ticket'], shares=qty)
        book._send('DISMISS_POSITION', review=review)
    return manual


def _check_reports(work, reports, working, day, symbol=None):
    def relevant(row):
        return not symbol or not row.get('symbol') or row['symbol'] == symbol

    pending = working['symbol_issues']
    if ((symbol in pending if symbol else pending)
            or any(not r['terminal'] or r.get('issue') for r in working['orders'] if relevant(r))):
        raise ValueError('券商仍有在途委託或委託資料未確認，請先核對原單')
    fills, totals = {}, defaultdict(int)
    for fill in reports['fills']:
        if not relevant(fill):
            continue
        key = (fill['broker_id'], fill['id'])
        if (not all(key) or fill['day'] != day.replace('-', '') or fill['shares'] <= 0
                or fill['side'] not in ('B', 'S') or not work.accepts_external_fill(fill)):
            raise ValueError('今日成交的交易別、股數或日期未確認，不能重建')
        if key in fills:
            if fills[key] != fill:
                raise ValueError('今日成交序號重複且內容不同')
            continue
        totals[key[0]] += fill['shares']
        fills[key] = fill
    for trade in reports['trades']:
        if trade['lot'] != 'Common' or not relevant(trade):
            continue
        if trade['status'] not in ('Filled', 'Cancelled', 'PartFilled_Cancelled', 'Failed'):
            raise ValueError('券商原委託尚未結束，請先核對原單')
        if trade['day'] == working['day'] and trade['filled'] != totals[trade['broker_id']]:
            raise ValueError('委託成交數與逐筆成交不符，請稍後重試')
    if work.state['day'] == day:
        known = {(row['broker_id'], e['id']) for row in work.active_venue().values()
                 if relevant(row['command']) for e in row['executions']}
        known.update((r['fill']['broker_id'], r['fill']['id'])
                     for r in work.state.get('external_imports', {}).values()
                     if relevant(r['fill']) and r['fill'].get('day') == working['day'])
        if known - fills.keys():
            raise ValueError('今日已記帳成交未完整出現在券商回報，請保留原帳本')
        if symbol and fills.keys() - known:
            raise ValueError('該股票有新增成交，請重新核對最新部位')
    return list(fills.values())


class BookRecovery:
    def __init__(self, runtime):
        self.runtime = runtime
        self.preview = None

    def _check_owner(self, work, owner, *, single=False):
        rt, session = self.runtime, self.runtime.session
        if (rt.service.startup_mode != 'broker' or not isinstance(work, BrokerWorkspace)
                or work.simulate_exits or session.read_only or rt.service.stop_requested.is_set()
                or not rt._owns_live_feed(work, session.generation)
                or owner != (work.run_id, session.account_key, session.generation,
                             session.market_now().date().isoformat())):
            raise ValueError('請重新確認實單帳號、連線、交易日與目前帳本')
        if single and work.book_recovery.get('pending'):
            raise ValueError('請先確認新帳本的納管範圍')
        if not single and not rt.monitor_disabled and not work.state.get('symbol_holds'):
            raise ValueError('目前帳本正常，無須重建')

    async def _item(self, work, owner, payload):
        session, day = self.runtime.session, owner[-1]
        ticket, step = payload.get('ticket'), payload.get('step')
        preview, self.preview = self.preview, None
        if step != 'preview' and (step != 'commit' or payload.get('confirmed') is not True or not preview
                                  or preview[:3] != (payload.get('token'), owner, 'dismiss')):
            raise ValueError('請重新確認要略過的部位')
        self._check_owner(work, owner, single=True)
        reports = work.prepare_reports(await session.call('reports'))
        inventory = await session.call('inventory')
        working = await session.call('working_orders', reports)
        self._check_owner(work, owner, single=True)
        state = work.state
        unit = state['units'].get(ticket)
        if (inventory is None or working['day'] != day.replace('-', '') or not state['day']
                or working['account_key'] != owner[1] or working['generation'] != owner[2]
                or state['day'] > day or not unit or unit['opened'] <= unit['closed']
                or (unit.get('dismissal') and not unit.get('manual_scope_change'))):
            raise ValueError('部位已變更或已略過，請重新檢視')
        symbol = unit['symbol']
        if state['day'] < day and (is_credit(unit) or unit['side'] != 'LONG'):
            raise ValueError('跨日信用或放空部位須另行核對，不能略過')
        if (unit['exit'] or symbol in work.order_issues()
                or any(work.venue.get(key, {}).get('command', {}).get('symbol', symbol) == symbol
                       for _, key in work.jobs)
                or any(c['status'] in OPEN_CONTROLS and c.get('symbol', symbol) == symbol
                       for c in state.get('order_controls', {}).values())
                or any(o['unit'] == ticket and (not o['terminal'] or o['cancel_pending']
                                                or o['filled'] != o['terminal_filled'])
                       for o in state['orders'].values())):
            raise ValueError('這筆部位仍有未結委託或成交明細待確認，請先核對原單')
        fills = _check_reports(work, reports, working, day, symbol)
        view = dict(ticket=ticket, symbol=symbol, side=unit['side'], credit=is_credit(unit),
                    shares=unit['opened'] - unit['closed'], opened=unit['opened'], inventory=inventory.get(symbol, 0),
                    day=state['day'], today=day, reason=state.get('symbol_holds', {}).get(symbol, ''),
                    evidence=_fingerprint(fills))
        if step == 'preview':
            token = uuid4().hex
            self.preview = (token, owner, 'dismiss', time.monotonic(), view)
            return dict(token=token, account=session.account_label, **view)
        if view != preview[4] or time.monotonic() - preview[3] > 120:
            raise ValueError('部位、成交或庫存已變更，請重新確認')
        work._send('DISMISS_POSITION', review=view)
        work._log('INFO', symbol + ' 已逐筆確認並移交手動，保留成交與庫存核對', ticket=ticket)
        work._save()
        return dict(ticket=ticket, dismissed=True)

    async def _read(self, work, owner, action):
        session, day = self.runtime.session, owner[-1]
        self._check_owner(work, owner)
        _check_local(work, day, action)
        reports = work.prepare_reports(await session.call('reports'))
        self._check_owner(work, owner)
        inventory = await session.call('inventory')
        working = await session.call('working_orders', reports)
        self._check_owner(work, owner)
        held = _check_local(work, day, action)
        if (inventory is None or working['day'] != day.replace('-', '')
                or working['account_key'] != owner[1] or working['generation'] != owner[2]):
            raise ValueError('券商庫存或回報範圍未確認')
        reports['fills'] = _check_reports(work, reports, working, day)
        evidence = _fingerprint([day, inventory, sorted(reports['fills'], key=lambda f: (f['broker_id'], f['id'])),
                                 sorted(r['revision'] for r in working['orders'])])
        return reports, inventory, held, evidence

    def _build(self, folder, work, owner, action, data):
        reports, inventory, held, evidence = data
        rt, day = self.runtime, owner[-1]
        state = work.state
        watch = work.desired_subscriptions | rt.session.watch
        symbols = watch | {f['symbol'] for f in reports['fills']}
        contracts = {s: rt.contracts[s] for s in symbols if s in rt.contracts}
        if any(f['symbol'] not in contracts for f in reports['fills']):
            raise ValueError('今日成交商品資料未齊，請先重新確認帳號與帳務')
        book = BrokerWorkspace(folder, new=True, publish=False, reference_data=contracts,
                               config=state['config'], market_now=rt.session.market_now,
                               recording_context=work.recording_context)
        try:
            book.online = True
            book.connection_generation = owner[2]
            book.desired_subscriptions = set(watch)
            book.subscriptions = set(rt.session.watch)
            issues = book.accept_reports(reports, inventory)
            if issues:
                raise ValueError('今日成交無法完整納管，' + str(next(iter(issues.values()))))
            # Validate the entire account. No exclusion of a held symbol in the new journal.
            book._send('RECONCILE', **book._reconciliation(), review_only=True)
            book._drain()
            new = book.state
            if (new['phase'] != 'REVIEWED' or new.get('symbol_holds') or book.jobs or book.order_issues()
                    or new['day'] != day):
                raise ValueError('新帳本仍有待核對的部位或委託，已保留原帳本')
            cash = rt._owned_inventory(new)
            credit = rt._owned_inventory(new, credit=True)
            manual = _restore_dismissals(state, book)
            rows = []
            for symbol in sorted(held.keys() | cash.keys() | credit.keys() | inventory.keys()):
                opening = book.opening_inventory.get(symbol, 0)
                base = book.baseline.get(symbol, 0)
                qty, margin = cash.get(symbol, 0), credit.get(symbol, 0)
                if action == 'carry' and opening < held.get(symbol, 0):
                    raise ValueError(symbol + ' 的期初庫存不足以確認續抱股數，請先核對成交與庫存')
                if (base < 0 or inventory.get(symbol, 0) - base != qty
                        or ((qty or margin) and not contract_for_day(contracts.get(symbol), day, exit_only=True))):
                    raise ValueError(symbol + ' 的部位、庫存或商品資料尚未核對完成')
                rows.append(dict(symbol=symbol, previous=held.get(symbol, 0), inventory=inventory.get(symbol, 0),
                                 protected=base, today=qty, credit=margin))
                if symbol in manual:
                    rows[-1].update(manual=manual[symbol], today=qty - manual[symbol])
            review = dict(action=action, day=day, previous_day=state['day'], previous_run=work.run_id,
                          evidence=evidence, rows=rows)
            book.desired_subscriptions.update(book.required_symbols())
            book._send('BOOK_REBUILT', review=review, used_floor=state['used'] if state['day'] == day else '0')
            book.book_recovery = book.state['book_recovery']
            book._log('INFO', '已確認現股續抱，原帳本已封存' if action == 'carry' else '已重建帳本，原帳本已封存',
                      previous_run=work.run_id, previous_day=state['day'])
            book._save()
            return book
        except Exception:
            book.close()
            raise

    async def handle(self, payload):
        rt, work, session = self.runtime, self.runtime.work, self.runtime.session
        action, step = payload.get('action'), payload.get('step')
        owner = (payload.get('run_id'), payload.get('account_key'), payload.get('generation'),
                 session.market_now().date().isoformat())
        if action == 'dismiss':
            return await self._item(work, owner, payload)
        self._check_owner(work, owner)
        if step == 'resume':
            review = work.book_recovery
            if not review.get('pending') or payload.get('confirmed') is not True:
                raise ValueError('請先確認重新納管範圍')
            data = await self._read(work, owner, 'resume')
            if data[-1] != review['evidence']:
                raise ValueError('交易日、庫存或成交已變更，請重新預覽並重置帳本')
            work._send('BOOK_RESUMED')
            work.book_recovery = work.state['book_recovery']
            work.fresh_symbols.clear()
            rt._reset_monitoring()
            rt.needs_reconcile = True
            ready = await rt._attach_monitoring()
            return dict(ready=ready)
        if step not in ('preview', 'commit') or action not in ('carry', 'reset'):
            raise ValueError('不支援的帳本操作')
        if step == 'preview':
            self.preview = None
            data = await self._read(work, owner, action)
            with tempfile.TemporaryDirectory(dir=work.runtime, prefix='preview-') as folder:
                candidate = self._build(folder, work, owner, action, data)
                try:
                    review = candidate.book_recovery
                finally:
                    candidate.close()
            token = uuid4().hex
            self.preview = (token, owner, action, time.monotonic(), review)
            return dict(token=token, day=review['day'], previous_day=review['previous_day'],
                        rows=review['rows'], action=action, account=session.account_label)
        preview, self.preview = self.preview, None
        if (not preview or payload.get('confirmed') is not True
                or preview[:3] != (payload.get('token'), owner, action) or time.monotonic() - preview[3] > 120):
            raise ValueError('確認已失效，請重新預覽帳本')
        data = await self._read(work, owner, action)
        if preview[4]['evidence'] != data[-1] or time.monotonic() - preview[3] > 120:
            raise ValueError('庫存、成交或委託已變更，請重新預覽帳本')
        book = self._build(work.runtime, work, owner, action, data)
        try:
            self._check_owner(work, owner)
            if book.book_recovery['rows'] != preview[4]['rows']:
                raise ValueError('納管範圍已變更，請重新預覽帳本')
            work._save()
            # Same account directory. The only commit point is its current-run pointer.
            write_manifest(work.runtime / 'current.json', book.run_id)
        except Exception:
            book.close()
            raise
        rt._adopt(book)
        rt._pause_rebuilt()
        work.on_activity = None
        try:
            work.close()
        except Exception:
            book._log('ALERT', '已切換新帳本，原帳本關閉異常，請保留兩份資料')
        return dict(run_id=book.run_id, pending=True)
