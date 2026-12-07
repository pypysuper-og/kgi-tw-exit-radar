"""Persist workbench events, their state transitions, and command outcomes in SQLite."""
import json
import sqlite3

from .position_engine import initial
from .reference_engine import reduce


_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK (id = 1), body TEXT)',
    'CREATE TABLE IF NOT EXISTS inputs (id TEXT PRIMARY KEY, body TEXT NOT NULL)',
    'CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, body TEXT NOT NULL)',
    'CREATE TABLE IF NOT EXISTS broker_dispatch (id TEXT PRIMARY KEY, stage TEXT NOT NULL)',
)

# Kept in saved configuration so existing journal settings still compare exactly.
_LEGACY_FIELDS = {'lock_ticks': 3, 'big_trade_shares': 100000, 'thin_book_shares': 1000}


class Journal:
    def __init__(self, path, config=None):
        seed = None
        if config is not None:
            settings = _LEGACY_FIELDS | config
            for name in _LEGACY_FIELDS:
                if not isinstance(settings[name], int) or settings[name] <= 0:
                    raise ValueError(name)
            seed = initial(settings)

        db = sqlite3.connect(path, isolation_level=None)
        try:
            db.execute('PRAGMA journal_mode = WAL')
            db.execute('PRAGMA synchronous = FULL')
            with db:
                db.execute('BEGIN IMMEDIATE')
                for statement in _SCHEMA:
                    db.execute(statement)
                row = db.execute('SELECT body FROM state WHERE id = 1').fetchone()
                if row is None:
                    state = seed if seed is not None else initial(_LEGACY_FIELDS)
                else:
                    state = json.loads(row[0])
                    if config and state['config'] != seed['config']:
                        raise ValueError('既有交易日不得無聲修改參數')
                state.update(frozen=True, ready=False, phase=None)
                db.execute(
                    'INSERT INTO state (id, body) VALUES (1, ?) '
                    'ON CONFLICT(id) DO UPDATE SET body = excluded.body',
                    (json.dumps(state),),
                )
        except BaseException:
            db.close()
            raise
        self.db = db

    @property
    def state(self):
        body, = self.db.execute('SELECT body FROM state WHERE id = 1').fetchone()
        return json.loads(body)

    def apply(self, event):
        event_id = event['id']
        body = json.dumps(event, sort_keys=True, ensure_ascii=False)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            prior = self.db.execute('SELECT body FROM inputs WHERE id = ?', (event_id,)).fetchone()
            if prior is not None:
                if prior[0] != body:
                    raise ValueError('同一 event id 對應不同內容')
                return []

            state, commands = reduce(self.state, event)
            self.db.execute('INSERT INTO inputs (id, body) VALUES (?, ?)', (event_id, body))
            self.db.execute('UPDATE state SET body = ? WHERE id = 1', (json.dumps(state),))
            self.db.executemany(
                'INSERT INTO outbox (id, body) VALUES (?, ?)',
                ((command['id'], json.dumps(command, ensure_ascii=False)) for command in commands),
            )
            if event.get('broker_scope'):
                self.db.executemany(
                    'INSERT INTO broker_dispatch (id, stage) VALUES (?, ?)',
                    ((command['id'], 'queued') for command in commands
                     if command['kind'] in ('CREATE', 'CANCEL')),
                )
            return commands

    def close(self):
        self.db.close()
