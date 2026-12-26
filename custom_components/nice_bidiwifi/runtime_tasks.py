"""Lifecycle ownership for runtime work, including delayed refresh children."""

from __future__ import annotations

import asyncio


class RuntimeTasks:
    def __init__(self, hass):
        self._hass = hass
        self._tasks: set[asyncio.Task] = set()
        self.closed = False

    def create(self, coroutine, name=None):
        if self.closed:
            coroutine.close()
            return None
        # A caller often stores this handle in its own _task field. Inline
        # completion under HA's eager default can clear that field before
        # the assignment and leave a finished task blocking future work.
        # These are owned runtime jobs, not awaited entry-setup prerequisites.
        # HA must not include slow optional reads (or their executor children)
        # in its startup barrier. Ownership/cancellation remains ours below.
        task = self._hass.async_create_background_task(
            coroutine, name=name or "nice-runtime", eager_start=False
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def cancel(self, *, close=False):
        self.closed = close
        tasks = self._tasks - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.difference_update(tasks)

    @property
    def pending(self):
        return sum(not task.done() for task in self._tasks)
