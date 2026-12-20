"""Nonblocking diagnostic/market capture. The trading Journal remains authoritative."""
from datetime import datetime, timezone
import json
from copy import deepcopy
from pathlib import Path
from queue import Queue, Full, Empty
import threading
from uuid import uuid4


REPORT_EVIDENCE = ('cnt', 'cntn', 'price_flag')


def display_reports(view):
    """Keep recorder-only correlation fields out of both live and replay views."""
    return {**view, **{key: [{k: v for k, v in row.items() if k not in REPORT_EVIDENCE}
                             for row in view[key]] for key in ('orders', 'fills') if key in view}}


class Recorder:
    def __init__(self, directory, run_id, *, capacity=8192):
        self.directory = Path(directory)
        self.session = uuid4().hex
        self.path = self.directory / (run_id + '-' + self.session + '.jsonl')
        self.queue = Queue(maxsize=capacity)
        self.lock = threading.Lock()
        self.sequence = self.accepted = self.written = self.dropped = 0
        self.error = None
        self.stopping = threading.Event()
        self.closed = False
        self.thread = threading.Thread(target=self._write, name='record-writer', daemon=True)
        self.thread.start()

    def emit(self, topic, payload):
        # Serialize before enqueue so later mutations cannot alter the record.
        with self.lock:
            self.sequence += 1
            record = dict(schema=1, session=self.session, seq=self.sequence, topic=topic,
                          received_at=datetime.now(timezone.utc).isoformat(),
                          dropped_before=self.dropped, payload=payload)
            body = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
            if self.closed or self.stopping.is_set():
                self.dropped += 1
                return False
            try:
                self.queue.put_nowait(body)
                self.accepted += 1
                return True
            except Full:
                self.dropped += 1
                return False

    def status(self):
        with self.lock:
            return dict(session=self.session, file=self.path.name, queued=self.queue.qsize(),
                        accepted=self.accepted, written=self.written, dropped=self.dropped,
                        error=self.error, closed=self.closed,
                        complete=self.closed and not self.error and not self.dropped
                        and self.accepted == self.written)

    def _write(self):
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with self.path.open('a', encoding='utf-8', buffering=1) as stream:
                while not self.stopping.is_set() or not self.queue.empty():
                    try:
                        body = self.queue.get(timeout=.1)
                    except Empty:
                        continue
                    stream.write(body + '\n')
                    with self.lock:
                        self.written += 1
                stream.flush()
        except Exception as error:
            with self.lock:
                self.error = type(error).__name__ + ': ' + str(error)

    def close(self):
        self.stopping.set()
        self.thread.join(5)
        with self.lock:
            self.closed = True
            if self.thread.is_alive():
                self.error = self.error or '紀錄未在關閉期限內寫完；交易帳本另行保存'
        return self.status()


def replay_source(text):
    """Recover actual accepted trade envelopes, retaining provenance and equal timestamps."""
    result, previous, session, first_topic, last_topic = [], 0, None, None, None
    references = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get('schema') != 1 or type(record.get('seq')) is not int:
            raise ValueError('不是本版行情紀錄格式')
        if session is None:
            session = record['session']
        if record['session'] != session or record['seq'] != previous + 1 or record.get('dropped_before'):
            raise ValueError('紀錄有缺口或混合不同會話；保留原檔查核')
        previous = record['seq']
        if first_topic is None:
            first_topic = record['topic']
        last_topic = record['topic']
        if record['topic'] in ('session_start', 'reference_data'):
            references = record['payload'].get('contracts', {})
        if record['topic'] != 'accepted_trade':
            continue
        row = record['payload']
        if row['symbol'] not in references:
            raise ValueError('成交紀錄缺少當時的商品參考資料；保留原檔查核')
        result.append(dict(at=row['at'], symbol=row['symbol'], price=row['last'],
                           reference=deepcopy(references[row['symbol']]),
                           mode='COMMON', data_type=2, simtrade=0,
                           **({'market_order_allowed': row['market_order_allowed']}
                              if 'market_order_allowed' in row else {}),
                           bid=row['bid'], ask=row['ask'],
                           bid_shares=row['bid_shares'], ask_shares=row['ask_shares'],
                           trade_shares=row['trade_shares'], provenance=dict(
                               recording_session=session, recording_seq=record['seq'])))
    if first_topic != 'session_start' or last_topic != 'session_end':
        raise ValueError('紀錄尚未完整結束；請先匯出行情紀錄或正常關閉')
    if not result or len(result) > 50000:
        raise ValueError('需有 1 至 50000 筆可用成交紀錄')
    if len({r['at'][:10] for r in result}) != 1:
        raise ValueError('每個帳本限單一交易日期')
    # Do not sort equal-time trades: recorded receive order is part of the evidence.
    return result
