"""Per-symbol ordered async lanes; shared ledger effects remain on the engine owner."""
import asyncio
from collections import defaultdict


class SymbolPipelines:
    def __init__(self, handler, *, capacity=256):
        self.handler = handler
        self.capacity = capacity
        self.queues = {}
        self.tasks = {}
        self.counts = defaultdict(int)
        self.errors = []

    def submit(self, key, item):
        if key not in self.queues:
            self.queues[key] = asyncio.Queue(maxsize=self.capacity)
            self.tasks[key] = asyncio.create_task(self._run(key))
        self.queues[key].put_nowait(item)

    async def enqueue(self, key, item):
        if key not in self.queues:
            self.queues[key] = asyncio.Queue(maxsize=self.capacity)
            self.tasks[key] = asyncio.create_task(self._run(key))
        await self.queues[key].put(item)

    async def _run(self, key):
        queue = self.queues[key]
        while True:
            item = await queue.get()
            try:
                await self.handler(item)
                self.counts[key] += 1
            except Exception as error:
                self.errors.append(error)
            finally:
                queue.task_done()

    async def drain(self):
        await asyncio.gather(*(queue.join() for queue in self.queues.values()))
        if self.errors:
            raise self.errors.pop(0)

    async def close(self):
        await self.drain()
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)


def retry_delay(attempt):
    if type(attempt) is not int or attempt < 0:
        raise ValueError('retry attempt')
    return min(300, 2 ** min(attempt, 9))
