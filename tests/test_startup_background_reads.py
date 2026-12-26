"""Optional Nice work must not hold HA's startup barrier or lose ownership."""

import asyncio
import threading

from custom_components.nice_bidiwifi.runtime_tasks import RuntimeTasks


async def test_optional_owned_read_does_not_hold_startup_and_is_cancelled(hass):
    owner = RuntimeTasks(hass)
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def read():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    task = owner.create(read(), "nice-setting-info")
    try:
        await started.wait()
        await asyncio.wait_for(hass.async_block_till_done(), 1)
        assert not task.done()
        assert owner.pending == 1
    finally:
        await owner.cancel(close=True)
    assert cleaned.is_set()
    assert owner.pending == 0


async def test_optional_executor_read_is_also_excluded_from_startup(hass):
    owner = RuntimeTasks(hass)
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()

    def network_read():
        entered.set()
        try:
            assert release.wait(5)
        finally:
            exited.set()

    task = owner.create(hass_read(hass, network_read), "nice-controller-configuration")
    try:
        async with asyncio.timeout(2):
            while not entered.is_set():
                await asyncio.sleep(0.005)
        await asyncio.wait_for(hass.async_block_till_done(), 1)
        assert not release.is_set()
        assert not task.done()
    finally:
        release.set()
        await task
        await owner.cancel(close=True)
    assert exited.is_set()
    assert owner.pending == 0


async def hass_read(hass, callback):
    await hass.async_add_executor_job(callback)
