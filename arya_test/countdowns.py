"""The headless device's local countdown clock and simulated alarm output."""
import asyncio
import time

import aiohttp


class Countdowns:
    def __init__(self):
        self.active = {}
        self.ringing = {}
        self.ended = {}
        self.tasks = {}
        self.report = None
        self.offset = time.time() - time.monotonic()

    async def attach(self, report, offset):
        self.offset = offset
        self.report = report
        for cid in list(self.ringing):
            await self.notify(cid, 'ringing')
        self.prune()
        for cid, (deadline, expiry, pending) in list(self.ended.items()):
            if pending and await self.notify(cid, 'ended'):
                self.ended[cid] = deadline, expiry, False

    async def notify(self, cid, state):
        if self.report:
            try:
                await self.report(type='countdown', countdown_id=cid, **{state: True})
            except (ConnectionError, aiohttp.ClientConnectionError):
                return False
            return True
        return False

    def prune(self):
        now = time.monotonic()
        self.ended = {cid: entry for cid, entry in self.ended.items() if entry[2] or entry[1] >= now}

    async def receive(self, frame):
        self.prune()
        cid, deadline = frame['countdown_id'], frame['deadline_unix_ms']
        if self.active.get(cid, {}).get('deadline_unix_ms') == deadline:
            return
        if cid in self.ended and self.ended[cid][0] == deadline:
            await self.notify(cid, 'ended')
            return
        self.ended.pop(cid, None)
        self.remove(cid)
        self.active[cid] = frame
        at = deadline / 1000 - self.offset
        if time.monotonic() - at > 5:
            await self.end(cid)
        else:
            self.tasks[cid] = asyncio.create_task(self.run(cid, at, frame))

    async def run(self, cid, at, frame):
        await asyncio.sleep(max(0, at - time.monotonic()))
        if time.monotonic() - at <= 5:
            self.ringing[cid] = frame['sound']
            await self.notify(cid, 'ringing')
            await asyncio.sleep(frame['ring_seconds'])
        await self.end(cid)

    @property
    def sound(self):
        return next(iter(self.ringing.values()), None)

    def remove(self, cid):
        task = self.tasks.pop(cid, None)
        if task and task is not asyncio.current_task():
            task.cancel()
        self.ringing.pop(cid, None)
        return self.active.pop(cid, None)

    async def end(self, cid):
        frame = self.remove(cid)
        if frame:
            deadline = frame['deadline_unix_ms']
            expiry = deadline / 1000 - self.offset + frame['ring_seconds']
            self.ended[cid] = deadline, expiry, True
            if await self.notify(cid, 'ended'):
                self.ended[cid] = deadline, expiry, False

    async def dismiss(self):
        for cid in list(self.ringing):
            await self.end(cid)

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
