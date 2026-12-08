"""Small, credential-free startup receipts for the Windows progress window."""
from datetime import datetime
import json
import os
from pathlib import Path
import threading
import time
from uuid import uuid4


class StartupProgress:
    def __init__(self, path, runtime):
        self.path = Path(path) if path else None
        self.runtime = Path(runtime)
        self.started = time.monotonic()
        self.lock = threading.Lock()
        self.stage = 'idle'

    def __call__(self, stage, message):
        state = 'ready' if stage == 'ready' else 'failed' if stage == 'failed' else 'starting'
        record = dict(stage=stage, message=message, status=state,
                      elapsed_seconds=round(time.monotonic()-self.started, 2),
                      at=datetime.now().astimezone().isoformat())
        with self.lock:
            self.stage = stage
            self.runtime.mkdir(parents=True, exist_ok=True)
            with (self.runtime / 'startup.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
            if self.path:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                stage_path = self.path.with_name(self.path.stem + '-' + uuid4().hex + '.tmp')
                stage_path.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
                os.replace(stage_path, self.path)
