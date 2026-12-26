"""HA listener management never waits for a network request or reader drain."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from tests.conftest import FakeClient
from tests.test_client import _client
from tests.test_coordinator import _coordinator


def held_request(client, entered, release):
    def request():
        entered.set()
        assert release.wait(5)

    client._ensure_connected_locked = lambda: None
    return client._run_with_reconnect(request)


@pytest.mark.parametrize("kind", ["event", "failure"])
async def test_register_and_remove_do_not_block_the_ha_loop_behind_network_io(kind):
    client = _client()
    add = (
        client.add_event_callback
        if kind == "event"
        else client.add_event_failure_callback
    )
    remove = add(lambda _: None)
    entered, release = threading.Event(), threading.Event()
    timer = threading.Timer(
        2, release.set
    )  # Prevent an old-code failure from hanging pytest.
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(held_request, client, entered, release)
        assert entered.wait(1)
        timer.start()
        try:
            remove()
            another = add(lambda _: None)
            heartbeat = asyncio.Event()
            asyncio.get_running_loop().call_soon(heartbeat.set)
            await asyncio.sleep(0)
            assert heartbeat.is_set()
            assert not release.is_set(), (
                "Listener operation waited for the pending request"
            )
            another()
        finally:
            release.set()
            timer.cancel()
            request.result(timeout=3)


async def test_actual_event_controller_shutdown_keeps_loop_responsive(hass):
    owner = _coordinator(hass)
    client = _client()
    owner.client = client
    owner.event_controller.ensure_registered()
    entered, release = threading.Event(), threading.Event()
    timer = threading.Timer(2, release.set)
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(held_request, client, entered, release)
        assert entered.wait(1)
        timer.start()
        try:
            owner.event_controller.shutdown()
            await asyncio.sleep(0)
            assert not release.is_set(), (
                "Shutdown blocked HA until the request completed"
            )
            assert owner.event_controller._accept_events is False
            assert not client._event_callbacks
            assert not client._event_failure_callbacks
        finally:
            release.set()
            timer.cancel()
            request.result(timeout=3)
            owner.client = FakeClient()
            await owner.async_shutdown()


@pytest.mark.parametrize("kind", ["event", "failure"])
def test_removal_is_idempotent_and_does_not_remove_another_subscription(kind):
    client = _client()
    add = (
        client.add_event_callback
        if kind == "event"
        else client.add_event_failure_callback
    )
    attr = "_event_callbacks" if kind == "event" else "_failure_callbacks"

    def callback(_):
        pass

    first = add(callback)
    second = add(callback)
    transport = Mock()
    client._set_transport(transport)
    first()
    first()
    assert getattr(client._dispatcher, attr) == [callback]
    with client._lock:
        client._close_locked()
        client._set_transport(Mock())
    assert getattr(client._dispatcher, attr) == [callback]
    second()
    assert not getattr(client._dispatcher, attr)
    client.close()


def test_callback_lock_is_not_held_while_dispatcher_close_drains():
    client = _client()
    client._set_transport(Mock())
    entered, release = threading.Event(), threading.Event()
    dispatcher = client._dispatcher

    def drain():
        entered.set()
        assert release.wait(5)

    dispatcher.close = drain
    timer = threading.Timer(2, release.set)
    with ThreadPoolExecutor(max_workers=1) as pool:
        closing = pool.submit(client.close)
        assert entered.wait(1)
        timer.start()
        try:

            def event(_):
                pass

            def failure(_):
                pass

            remove_event = client.add_event_callback(event)
            remove_failure = client.add_event_failure_callback(failure)
            assert not release.is_set(), (
                "Callback registration waited for dispatcher drain"
            )
        finally:
            release.set()
            timer.cancel()
            closing.result(timeout=3)
    client._set_transport(Mock())
    assert client._dispatcher._event_callbacks == [event]
    assert client._dispatcher._failure_callbacks == [failure]
    remove_event()
    remove_failure()
    client.close()


def test_reconnect_and_listener_updates_do_not_resurrect_removed_callbacks():
    client = _client()

    def callback(_):
        pass

    def failure(_):
        pass

    def reconnect():
        for _ in range(100):
            with client._lock:
                client._close_locked()
                client._set_transport(Mock())

    with ThreadPoolExecutor(max_workers=1) as pool:
        reconnecting = pool.submit(reconnect)
        for _ in range(100):
            remove = client.add_event_callback(callback)
            remove_failure = client.add_event_failure_callback(failure)
            remove()
            remove_failure()
        reconnecting.result(timeout=5)
    assert not client._event_callbacks and not client._event_failure_callbacks
    assert (
        not client._dispatcher._event_callbacks
        and not client._dispatcher._failure_callbacks
    )
    client.close()


async def test_late_event_and_old_removers_cannot_affect_new_registration(hass):
    from custom_components.nice_bidiwifi.protocol.nhk.codec import frame_xml
    from tests.conftest import make_status

    owner = _coordinator(hass)
    client = _client()
    owner.client = client
    owner.async_set_updated_data(make_status(state="closed"))
    try:
        for _ in range(5):
            owner.event_controller.ensure_registered()
            assert len(client._event_callbacks) == 1
            old_remove = owner.event_controller._remove_event_callback
            # Queue a valid event, then shut down before the HA loop handles it.
            client._event_callbacks[0](
                frame_xml(
                    '<Event type="CHANGE"><Devices><Device id="1"><Properties>'
                    "<DoorStatus>open</DoorStatus></Properties></Device></Devices></Event>"
                )
            )
            owner.event_controller.shutdown()
            await asyncio.sleep(0)
            assert owner.data.state == "closed"
            assert owner.event_controller.protocol_event_count == 0
            owner.event_controller.ensure_registered()
            old_remove()  # A previous subscription cannot unsubscribe the new one.
            assert len(client._event_callbacks) == 1
            assert len(client._event_failure_callbacks) == 1
            owner.event_controller.shutdown()
    finally:
        owner.event_controller.shutdown()
        owner.client = FakeClient()
        await owner.async_shutdown()
