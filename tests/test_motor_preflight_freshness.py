"""Slow authorization must precede the final pinned stationary feedback."""

import asyncio
import threading
import time

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.nice_bidiwifi import motor_control
from tests.test_motor_covers import finished, fixture_owner


@pytest.mark.parametrize("motor", [0, 1])
@pytest.mark.parametrize("slow_phase", ["menu", "session"])
async def test_slow_preparation_refreshes_feedback_before_first_pulse(
    hass, monkeypatch, motor, slow_phase
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.positions[motor] = 0
    monkeypatch.setattr(motor_control, "FEEDBACK_MAX_AGE", 0.15)
    ages = []
    if slow_phase == "menu":
        refresh = owner.controller_menu.async_refresh

        async def slow_menu(**kwargs):
            await asyncio.sleep(0.25)
            return await refresh(**kwargs)

        monkeypatch.setattr(owner.controller_menu, "async_refresh", slow_menu)
    else:
        reserve = owner.client.open_motor_session

        def slow_session(*args, **kwargs):
            time.sleep(0.25)
            return reserve(*args, **kwargs)

        monkeypatch.setattr(owner.client, "open_motor_session", slow_session)

    def sent(index, direction):
        if direction != "stop":
            operation = owner.motor_control.current
            ages.append(time.monotonic() - operation.last_feedback)

    owner.client.before_send = sent
    try:
        await owner.motor_control.async_move(motor, 50)
        await finished(owner)
        assert ages and max(ages) < 0.15
        assert owner.client.motor_calls[-1] == (motor, "stop")
        assert owner.motor_control.last_reason == "target_reached"
    finally:
        await owner.async_shutdown()


async def test_movement_during_menu_preparation_is_rejected_without_a_pulse(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    refresh = owner.controller_menu.async_refresh

    async def menu(**kwargs):
        result = await refresh(**kwargs)
        owner.client.positions[0] = 250
        return result

    monkeypatch.setattr(owner.controller_menu, "async_refresh", menu)
    try:
        with pytest.raises(HomeAssistantError, match="moved during preparation"):
            await owner.motor_control.async_move(0, 50)
        assert not owner.client.motor_calls
        assert owner.motor_control.current is None
    finally:
        await owner.async_shutdown()


async def test_preflight_cancellation_releases_the_reserved_session_without_a_pulse(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    read = owner.client.read_dmp_indexed

    def feedback(group, parameter, index, **kwargs):
        if kwargs.get("feedback"):
            entered.set()
            assert release.wait(2)
        return read(group, parameter, index, **kwargs)

    monkeypatch.setattr(owner.client, "read_dmp_indexed", feedback)
    request = asyncio.create_task(owner.motor_control.async_move(0, 50))
    try:
        async with asyncio.timeout(2):
            while not entered.is_set():
                await asyncio.sleep(0.005)
        request.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not owner.client.motor_calls
        assert owner.motor_control.current is None
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        await owner.async_shutdown()


@pytest.mark.parametrize("expired", ["command", "feedback"])
async def test_dispatch_and_feedback_expiry_have_distinct_reasons(
    hass, monkeypatch, expired
):
    owner = await fixture_owner(hass, monkeypatch)
    dispatch = threading.local()
    context = owner.motor_control._context

    def checked(operation):
        context(operation)
        if getattr(dispatch, "sending", False) and expired == "feedback":
            operation.last_feedback = time.monotonic() - 3

    monkeypatch.setattr(owner.motor_control, "_context", checked)
    send = owner.client.send_motor_action

    def queued(motor, direction, **kwargs):
        if direction == "stop":
            return send(motor, direction, **kwargs)
        if expired == "command":
            time.sleep(0.65)
        dispatch.sending = True
        try:
            return send(motor, direction, **kwargs)
        finally:
            dispatch.sending = False

    monkeypatch.setattr(owner.client, "send_motor_action", queued)
    try:
        with pytest.raises(
            HomeAssistantError, match="Motor " + expired + " expired before dispatch"
        ):
            await owner.motor_control.async_move(0, 50)
        assert not owner.client.motor_calls
    finally:
        await owner.async_shutdown()


async def test_stale_stationary_sample_rejects_without_a_pulse(hass, monkeypatch):
    from dataclasses import replace

    owner = await fixture_owner(hass, monkeypatch)
    position = owner.motor_control.position

    def stale(motor):
        value = position(motor)
        operation = owner.motor_control.current
        if (
            value is not None
            and operation is not None
            and operation.channel is not None
        ):
            return replace(value, captured=time.monotonic() - 3)
        return value

    monkeypatch.setattr(owner.motor_control, "position", stale)
    try:
        with pytest.raises(HomeAssistantError, match="Fresh stationary motor feedback"):
            await owner.motor_control.async_move(0, 50)
        assert not owner.client.motor_calls
        assert owner.motor_control.current is None
    finally:
        await owner.async_shutdown()


async def test_failed_preflight_drains_the_other_motor_read(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    read = owner.motor_control._read
    peer_entered, release, peer_finished = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def failing(operation, parameters, motors, *, feedback=False):
        if not feedback:
            return await read(operation, parameters, motors)
        if tuple(motors) == (0,):
            await peer_entered.wait()
            raise motor_control.NiceParameterError("Selected motor feedback failed")
        peer_entered.set()
        try:
            await release.wait()
            return await read(operation, parameters, motors, feedback=True)
        finally:
            peer_finished.set()

    monkeypatch.setattr(owner.motor_control, "_read", failing)
    request = asyncio.create_task(owner.motor_control.async_move(0, 50))
    try:
        await asyncio.wait_for(peer_entered.wait(), 2)
        await asyncio.sleep(0)
        assert not request.done()
        assert owner.motor_control.current is not None
        release.set()
        with pytest.raises(HomeAssistantError, match="Selected motor feedback failed"):
            await request
        assert peer_finished.is_set()
        assert not owner.client.motor_calls
        assert owner.motor_control.current is None
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        await owner.async_shutdown()
