"""Read-only views of the workbench's existing diagnostic recordings."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re

from .recording import display_reports


TAIPEI = timezone(timedelta(hours=8))
MAX_ROW = 4 * 1024 * 1024
PROGRESS_BYTES = 2 * 1024 * 1024
ROOT_BOOK = hashlib.sha256(b'').hexdigest()[:24]


def recorded_at(row):
    value = datetime.fromisoformat(row['received_at'])
    if value.tzinfo is None:
        raise ValueError('Missing recording timezone')
    return value.astimezone(TAIPEI)


def read_record(line):
    try:
        row = json.loads(line)
        if (isinstance(row, dict) and row.get('schema') == 1 and type(row.get('seq')) is int
                and isinstance(row.get('session'), str) and isinstance(row.get('topic'), str)
                and isinstance(row.get('payload'), dict)):
            recorded_at(row)
            return row
    except (ValueError, TypeError, KeyError, RecursionError):
        pass
    return None


@dataclass(frozen=True)
class Segment:
    path: Path
    size: int
    session: str
    run: str
    start: datetime
    end: datetime
    status: str
    model: str
    label: str
    fees: dict


def tail_record(stream, size, header):
    span = min(size, 64 * 1024)
    while span:
        offset = size - span
        stream.seek(offset)
        tail = stream.read(span)
        # The writer can be appending while we read. Only complete lines are published.
        end = tail.rfind(b'\n')
        while end >= 0:
            start = tail.rfind(b'\n', 0, end) + 1
            if offset and start == 0:
                break
            row = read_record(tail[start:end])
            if row and row['session'] == header['session']:
                return row
            end = start - 1
        larger = min(size, MAX_ROW, span * 4)
        if larger == span:
            break
        span = larger
    return header


def describe(path, book_name, active_file):
    """Sample both ends. Day browsing never scans the body of each recording."""
    try:
        with path.open('rb') as stream:
            size = stream.seek(0, 2)
            stream.seek(0)
            header = read_record(stream.readline(min(size, MAX_ROW)))
            if not header or header['topic'] != 'session_start' or header['seq'] != 1:
                return None
            end_record = tail_record(stream, size, header)
    except OSError:
        return None
    info = header['payload']
    model = info.get('execution_model')
    if model not in ('broker', 'local_simplified'):
        model = 'broker' if book_name.startswith('broker') else 'local_simplified'
    if model == 'broker':
        environment = ('測試' if book_name.startswith('brokertest') else
                       '正式' if book_name.startswith('brokerproduction') else
                       {'test':'測試', 'production':'正式'}.get(info.get('trade_environment')))
        label = '券商帳本' + (' · ' + environment if environment else '')
    else:
        label = '即時行情模擬' if book_name else '本機模擬'
    account = re.search(r'[0-9]{1,4}$', str(info.get('account_label') or ''))
    if account:
        label += ' · ••••' + account[0]
    start, end = recorded_at(header), recorded_at(end_record)
    if end_record['seq'] == 1 and path.name != active_file:
        return None
    status = ('closed' if end_record['topic'] == 'session_end' else
              'writing' if path.name == active_file else 'unfinished')
    config = info.get('config')
    fees = fields(config, 'fee', 'tax', 'borrow') if isinstance(config, dict) else {}
    return Segment(path, size, header['session'], str(info.get('run_id') or header['session']),
                   start, max(start, end), status, model, label, fees)


class LocalReview:
    def __init__(self, runtime):
        self.root = Path(runtime).resolve()

    def _directories(self):
        yield self.root / 'records', ''
        books = self.root / 'books'
        if books.resolve() == books and books.is_dir():
            for book in books.iterdir():
                if book.resolve() == book and book.is_dir():
                    yield book / 'records', book.name

    def _books(self, active_file, selected=None):
        for folder, book_name in self._directories():
            if folder.resolve() != folder or not folder.is_dir():
                continue
            key = hashlib.sha256(book_name.encode()).hexdigest()[:24]
            if selected is not None and key != selected:
                continue
            segments = []
            for path in folder.glob('*.jsonl'):
                if path.resolve() == path and path.is_file():
                    segment = describe(path, book_name, active_file)
                    if segment:
                        segments.append(segment)
            if segments:
                segments.sort(key=lambda segment: (segment.start, segment.path.name))
                yield key, segments

    def catalog(self, active_file):
        books = []
        today = datetime.now(TAIPEI).date()
        for key, segments in self._books(active_file):
            days = set()
            for segment in segments:
                first, last = segment.start.date(), min(segment.end.date(), today)
                if first <= last:
                    days.update((first + timedelta(days=i)).isoformat()
                                for i in range((last - first).days + 1))
            if days:
                # Prefer the latest known masked account suffix, even if a newer segment predates login.
                label = next((s.label for s in reversed(segments) if '••••' in s.label), segments[-1].label)
                books.append(dict(id=key, label=label, mode=segments[-1].model, days=sorted(days, reverse=True),
                                  active=any(s.status == 'writing' for s in segments)))
        books.sort(key=lambda book: (not (book['active'] and book['id'] != ROOT_BOOK),
                                    book['mode'] != 'broker', not book['active'], book['label'], book['id']))
        return dict(today=today.isoformat(), books=books)

    def segments(self, book, day, active_file):
        for _, segments in self._books(active_file, selected=book):
            return [s for s in segments if s.start.date() <= day <= s.end.date()]
        return []


def snapshot_rows(segment):
    """Read the captured byte extent, ignoring a live writer's partial final line."""
    if segment.path.resolve() != segment.path:
        raise OSError('Recording path changed')
    with segment.path.open('rb') as stream:
        offset = 0
        oversized = False
        while offset < segment.size:
            line = stream.readline(min(segment.size - offset, MAX_ROW + 1))
            if not line:
                yield offset, None
                break
            offset += len(line)
            if not line.endswith(b'\n'):
                oversized = oversized or len(line) > MAX_ROW
                if offset == segment.size and (oversized or segment.status != 'writing'):
                    yield offset, None
                continue
            yield offset, None if oversized or len(line) > MAX_ROW else read_record(line)
            oversized = False


def fields(source, *keys):
    return {key: source[key] for key in keys if isinstance(source.get(key), (str, int))}


def project(row, base, triggers, orders, model):
    """Project the recorded values to the timeline without invoking strategy logic."""
    payload, topic = row['payload'], row['topic']
    at = payload.get('at') or base['received']
    if topic == 'accepted_trade':
        if 'symbol' in payload and 'last' in payload:
            yield dict(base, at=at, kind='quote', **fields(payload, 'symbol', 'last'))
    elif topic == 'control_result':
        yield dict(base, at=at, kind='control_result',
                   **fields(payload, 'control_id', 'status', 'message', 'monitoring_stopped'))
    elif topic in ('working_review', 'report_review'):
        if topic == 'report_review':
            payload = display_reports(payload)
        yield dict(base, at=at, kind=topic, orders=payload.get('orders', []),
                   **({k: payload[k] for k in ('fills', 'order_count', 'fill_count') if k in payload}
                      if topic == 'report_review' else {}))
    elif topic == 'broker_order_event':
        report = payload.get('report')
        if isinstance(report, dict):
            yield dict(base, at=at, kind='callback', source='券商事件通知',
                       **fields(report, 'task', 'status', 'order_id', 'seqno', 'action', 'symbol',
                                'quantity', 'price', 'order_cond', 'odd_lot', 'ts'))
    elif topic == 'activity':
        yield dict(base, at=at, kind='activity', **fields(payload, 'message', 'symbol'))
    elif topic == 'position_review':
        units = payload.get('units')
        if isinstance(units, dict):
            yield dict(base, at=at, kind='positions', units=[
                dict(fields(u, 'symbol', 'side', 'opened', 'closed', 'notional', 'cost_basis',
                            'state', 'tp', 'sl', 'closed_basis', 'external_closed', 'external_exit_value', 'sell_tax'), ticket=ticket)
                for ticket, u in units.items() if isinstance(u, dict)])
    elif topic == 'command':
        kind = payload.get('kind')
        if kind == 'CREATE':
            order = payload.get('id')
            details = fields(payload, 'symbol', 'side', 'purpose')
            if isinstance(order, str):
                orders[order] = details
            evidence = payload.get('exit_trigger') or payload.get('take_profit_trigger')
            if isinstance(evidence, dict) and isinstance(evidence.get('trade_at'), str):
                identity = (base['run'], str(payload.get('unit')), evidence['trade_at'])
                if identity not in triggers:
                    triggers.add(identity)
                    yield dict(base, at=evidence['trade_at'], kind='trigger', source='策略觸價',
                               **fields(payload, 'symbol', 'purpose'), **fields(evidence, 'reason', 'price'))
            yield dict(base, at=at, kind='send', source='程式指令', order=order, ticket=payload.get('unit'),
                       **fields(payload, 'symbol', 'side', 'purpose', 'price', 'price_type', 'shares', 'tif',
                                'exit_stage', 'paper_fill'))
        elif kind == 'CANCEL':
            yield dict(base, at=at, kind='cancel', source='程式指令',
                       **(orders.get(str(payload.get('order')), {}) | fields(payload, 'order', 'order_id', 'message')))
        elif kind == 'ALERT':
            yield dict(base, at=at, kind='alert', source='程式提醒', **fields(payload, 'message', 'symbol'))
    elif topic == 'input':
        source = '券商回報' if model == 'broker' else '本機撮合'
        kind = payload.get('type')
        order = str(payload.get('order'))
        details = orders.get(order, {})
        if kind == 'ACK':
            if 'order_id' in payload and order in orders:
                details['order_id'] = payload['order_id']
            yield dict(base, at=at, kind='ack', source='券商介面' if model == 'broker' else source,
                       **(details | fields(payload, 'order', 'order_id')))
        elif kind in ('EXTERNAL_FILL', 'FILL'):
            fill = payload.get('fill') if kind == 'EXTERNAL_FILL' else payload
            if isinstance(fill, dict):
                external = (dict(order_id=fill.get('broker_id'), execution_id=fill.get('id'))
                            if kind == 'EXTERNAL_FILL' else {})
                yield dict(base, at=fill.get('at') or at, state_at=at, kind='fill', source=source,
                           **(details | external | fields(fill, 'order', 'order_id', 'symbol', 'side',
                                                         'price', 'shares', 'execution_id')))
        elif kind == 'TERMINAL':
            yield dict(base, at=at, kind='terminal', source=source,
                       **details, **fields(payload, 'order', 'status', 'cumulative_filled'))
        elif kind == 'LOCAL_WITHDRAW':
            yield dict(base, at=at, kind='withdraw', source='本機紀錄',
                       **(details | fields(payload, 'order')))
        elif kind == 'ORDER_CONTROL_REQUEST':
            request = payload.get('request')
            if isinstance(request, dict) and request.get('action') in ('cancel', 'reprice'):
                yield dict(base, at=at, kind=request['action'], source='程式指令',
                           control_id=payload.get('control_id'), order=request.get('logical_order'),
                           order_id=request.get('broker_id'), **fields(request, 'symbol', 'side', 'price', 'origin',
                           'manual_intervention', 'stop_monitoring', 'scope', 'ticket'))
        elif kind == 'ORDER_CONTROL_RESULT':
            yield dict(base, at=at, kind='control_result', **fields(payload, 'control_id', 'status', 'message'))


def timeline(segments, day: date):
    triggers = set()
    orders_by_run = {}
    for number, segment in enumerate(segments, 1):
        orders = orders_by_run.setdefault(segment.run, {})
        boundary = max(segment.start, datetime.combine(day, datetime.min.time(), TAIPEI)).isoformat()
        yield dict(kind='segment', at=boundary, received=boundary, run=segment.run, number=number,
                   status=segment.status, model=segment.model, fees=segment.fees)
        previous, next_progress = 0, PROGRESS_BYTES
        gap, announced_gap = False, False
        try:
            for offset, row in snapshot_rows(segment):
                if offset >= next_progress:
                    yield dict(kind='progress')
                    next_progress = offset + PROGRESS_BYTES
                if row is None or row['session'] != segment.session:
                    gap = True
                    continue
                gap |= row['seq'] != previous + 1 or bool(row.get('dropped_before'))
                previous = row['seq']
                received = recorded_at(row)
                if received.date() != day:
                    continue
                base = dict(received=received.isoformat(), run=segment.run)
                if gap and not announced_gap:
                    yield dict(base, kind='gap', at=received.isoformat())
                    announced_gap = True
                yield from project(row, base, triggers, orders, segment.model)
        except OSError:
            gap = True
        if gap and not announced_gap:
            last = segment.end.isoformat() if segment.end.date() == day else boundary
            yield dict(kind='gap', at=last, received=last, run=segment.run)
    yield dict(kind='end')
