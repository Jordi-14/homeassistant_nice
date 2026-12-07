"""Delayed background work must not flicker controls or authorize stale writes."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.nice_bidiwifi.controller_catalog import PARAMETERS_BY_KEY
from custom_components.nice_bidiwifi.diagnostic_runtime import DIAGNOSTICS_BY_KEY
from custom_components.nice_bidiwifi.entities.configuration import ConfigurationNumber
from custom_components.nice_bidiwifi.entities.diagnostics import DiagnosticScreenSensor
from custom_components.nice_bidiwifi.errors import (
    NiceParameterError,
    NiceReadPreemptedError,
)
from custom_components.nice_bidiwifi.models.commands import CommandReceipt
from custom_components.nice_bidiwifi.number import NUMBERS, NiceBidiNumber
from custom_components.nice_bidiwifi.protocol.nhk.access import UserRole
from custom_components.nice_bidiwifi.protocol.t4.info import decode_dmp_info
from custom_components.nice_bidiwifi.switch import CONFIG_SWITCHES, NiceBidiConfigSwitch
from tests.native_menu_fixtures import install_menu_fixture
from tests.test_controller_menu import instance
from tests.test_entity_update_churn import add_entity, changes, flush
from tests.test_motor_parameters import OPENING, SETTING, motor_owner


def age_context(owner, seconds):
    owner.controller_menu.captured -= seconds
    owner.access._verified_at -= seconds
    owner.parameters._menu_permissions = {
        address: replace(permission, verified_monotonic=permission.verified_monotonic - seconds)
        for address, permission in owner.parameters._menu_permissions.items()
    }


async def scalar_owner(hass, monkeypatch):
    owner = await instance(hass)
    monkeypatch.setattr(owner.configuration, "schedule_pro_metadata", lambda: None)
    monkeypatch.setattr(owner.configuration, "watch", lambda key: lambda: None)
    monkeypatch.setattr(owner.diagnostic_runtime, "watch", lambda key: lambda: None)
    install_menu_fixture(owner, bytes.fromhex("70 5a 70 42 70 80"))
    info = decode_dmp_info(bytes.fromhex("01001111016401000a"))
    owner.client.dmp_info = {(4, 0x5A): info}
    owner.parameters.record_info(owner.parameters.address(4, 0x5A), info)
    owner.parameters.observe(owner.parameters.address(4, 0x5A), b"\x14")
    await owner.controller_menu.async_refresh()
    return owner


@pytest.mark.parametrize("kind,domain", [
    ("legacy_number", "number"), ("legacy_switch", "switch"),
    ("scalar", "number"), ("menu", "sensor"),
])
async def test_ui_stays_quiet_across_write_expiry_and_renewal(hass, monkeypatch, kind, domain):
    owner = await scalar_owner(hass, monkeypatch)
    if kind == "legacy_number":
        description = next(d for d in NUMBERS if d.key == "bus_t4_opening_speed")
        entity = NiceBidiNumber(owner, owner.config_entry, description)
    elif kind == "legacy_switch":
        description = next(d for d in CONFIG_SWITCHES if d.key == "bus_t4_auto_close")
        entity = NiceBidiConfigSwitch(owner, owner.config_entry, description)
    elif kind == "menu":
        entity = DiagnosticScreenSensor(owner, owner.config_entry, DIAGNOSTICS_BY_KEY["controller_menu"])
    else:
        entity = ConfigurationNumber(owner, owner.config_entry, PARAMETERS_BY_KEY["ctrl_time_electric_lock"])
    events = await add_entity(hass, entity, domain)
    initial = hass.states.get(entity.entity_id).state
    assert initial not in {"unknown", "unavailable"}
    try:
        for _ in range(3):
            age_context(owner, 35)
            await flush(owner)
            assert hass.states.get(entity.entity_id).state == initial
            assert not owner.controller_menu.valid()
            with pytest.raises(NiceParameterError):
                owner.controller_menu.require_permission(PARAMETERS_BY_KEY["ctrl_time_electric_lock"].setting)
            await owner.controller_menu.async_refresh()
            await flush(owner)
        assert not changes(events, entity)
        owner.client.reconnect_count += 1
        await flush(owner)
        # A session change invalidates both menu and role context immediately.
        assert hass.states.get(entity.entity_id).state == ("stale" if kind == "menu" else "unavailable")
        assert len(changes(events, entity)) == 1
    finally:
        await hass.data[domain].async_remove_entity(entity.entity_id)
        await owner.async_shutdown()


async def test_motor_display_cache_cannot_prepare_a_stale_payload(hass, monkeypatch):
    owner = await motor_owner(hass, monkeypatch)
    try:
        age_context(owner, 35)
        assert owner.configuration.view(OPENING.key, index=1).writable
        with pytest.raises(NiceParameterError, match="Fresh controller menu permission"):
            owner.parameters.prepare_indexed_write(SETTING, 3000, 1)
        await owner.configuration.async_write(OPENING.key, 3000, index=1)
        assert len(owner.client.motor_writes) == 1
        assert owner.client.motor_values == {0: 3410, 1: 3000}
        assert owner.controller_menu.valid()
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize("denied", [False, True])
async def test_clicking_cached_scalar_renews_before_sending(hass, monkeypatch, denied):
    owner = await scalar_owner(hass, monkeypatch)
    definition = PARAMETERS_BY_KEY["ctrl_time_electric_lock"]
    age_context(owner, 35)
    assert owner.configuration.view(definition.key).writable
    assert owner.setting_write_block_reason(definition.setting) is not None
    sent = []

    def write(prepared, *, before_dispatch):
        before_dispatch()
        assert owner.controller_menu.valid()
        owner.access.require_admin()
        sent.append(prepared.payload)
        return CommandReceipt()

    owner.client.write_parameter = write
    owner.client.read_dmp_value = lambda *args, **kwargs: b"\x19"
    if denied:
        install_menu_fixture(owner, bytes.fromhex("40 5a"))
    try:
        if denied:
            with pytest.raises(HomeAssistantError, match="does not advertise"):
                await owner.configuration.async_write(definition.key, 2.5)
            assert not sent
            assert not owner.configuration.view(definition.key).writable
        else:
            await owner.configuration.async_write(definition.key, 2.5)
            assert sent == [b"\x19"]
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize("change", ["expired", "future", "role", "firmware", "disabled"])
async def test_display_context_is_bounded_and_revocable(hass, monkeypatch, change):
    owner = await scalar_owner(hass, monkeypatch)
    try:
        if change == "expired":
            age_context(owner, 301)
        elif change == "future":
            age_context(owner, -100)
        elif change == "role":
            owner.access.invalidate()
        elif change == "firmware":
            owner.device_info = replace(owner.device_info, device_fw_version="new")
        else:
            owner.controller_menu.invalidate()
        assert not owner.configuration.view("ctrl_time_electric_lock").writable
        with pytest.raises(HomeAssistantError):
            await owner.configuration.async_write("ctrl_time_electric_lock", 2.5)
        assert not owner.client.dmp_writes
    finally:
        await owner.async_shutdown()


async def test_preempted_renewal_keeps_display_but_never_fresh_authorization(hass, monkeypatch):
    owner = await scalar_owner(hass, monkeypatch)
    age_context(owner, 35)
    snapshot, captured = owner.controller_menu.snapshot, owner.controller_menu.captured
    owner.client.read_controller_menu = Mock(side_effect=NiceReadPreemptedError("control waiting"))
    try:
        with pytest.raises(NiceReadPreemptedError):
            await owner.controller_menu.async_refresh()
        assert owner.controller_menu.snapshot is snapshot
        assert owner.controller_menu.captured == captured
        assert owner.configuration.view("ctrl_time_electric_lock").writable
        with pytest.raises(NiceParameterError):
            owner.controller_menu.require_permission(PARAMETERS_BY_KEY["ctrl_time_electric_lock"].setting)
    finally:
        await owner.async_shutdown()


async def test_menu_view_does_not_block_automation_refresh_behind_renewal(hass, monkeypatch):
    owner = await scalar_owner(hass, monkeypatch)
    age_context(owner, 35)
    pending = asyncio.create_task(asyncio.Event().wait())
    owner.controller_menu._task = pending
    owner.diagnostic_runtime._watched = {"controller_menu": 1, "automation_state": 1}
    owner.client.dmp_values[(4, 1)] = bytes.fromhex("05 ff 00 00")
    owner.client.read_controller_menu = Mock(side_effect=AssertionError("duplicate read"))
    try:
        await asyncio.wait_for(owner.diagnostic_runtime._refresh(), 1)
        assert owner.diagnostic_runtime.view("automation_state")["state"] == "available"
        assert not pending.done()
        owner.client.read_controller_menu.assert_not_called()
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        owner.controller_menu._task = None
        await owner.async_shutdown()


async def test_admin_refresh_failure_revokes_display_context(hass, monkeypatch):
    owner = await scalar_owner(hass, monkeypatch)
    owner.access.async_prepare_admin = AsyncMock(side_effect=NiceParameterError("Denied"))
    try:
        with pytest.raises(NiceParameterError, match="Denied"):
            await owner.controller_menu.async_refresh()
        assert owner.controller_menu.snapshot is None
        assert not owner.configuration.view("ctrl_time_electric_lock").writable
    finally:
        await owner.async_shutdown()


async def test_slow_menu_read_does_not_refresh_older_role_authorization(hass, monkeypatch):
    owner = await scalar_owner(hass, monkeypatch)
    read_menu = owner.client.read_controller_menu

    def delayed_menu(**kwargs):
        owner.access._verified_at -= 35
        return read_menu(**kwargs)

    owner.client.read_controller_menu = delayed_menu
    try:
        await owner.controller_menu.async_refresh()
        assert owner.configuration.view("ctrl_time_electric_lock").writable
        assert owner.controller_menu.report()["state"] == "available"
        setting = PARAMETERS_BY_KEY["ctrl_time_electric_lock"].setting
        with pytest.raises(NiceParameterError):
            owner.parameters.prepare_write(setting, 25)
        with pytest.raises(NiceParameterError):
            owner.controller_menu.require_permission(setting)
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize("role", [UserRole.USER, UserRole.DISABLED, UserRole.WAIT])
async def test_reported_role_change_overrides_display_cache_immediately(hass, monkeypatch, role):
    owner = await scalar_owner(hass, monkeypatch)
    snapshot = owner.access.snapshot
    owner.client.read_pairings = lambda **kwargs: replace(
        snapshot, users=tuple(replace(user, role=role) for user in snapshot.users)
    )
    try:
        await owner.access.async_refresh()
        assert not owner.configuration.view("ctrl_time_electric_lock").writable
        assert owner.controller_menu.report()["state"] == "admin_required"
        with pytest.raises(HomeAssistantError):
            await owner.configuration.async_write("ctrl_time_electric_lock", 2.5)
        assert not owner.client.dmp_writes
    finally:
        await owner.async_shutdown()


async def test_inflight_renewal_leaves_the_existing_control_visible(hass, monkeypatch):
    owner = await scalar_owner(hass, monkeypatch)
    entity = ConfigurationNumber(owner, owner.config_entry, PARAMETERS_BY_KEY["ctrl_time_electric_lock"])
    events = await add_entity(hass, entity, "number")
    age_context(owner, 35)
    entered, finish = asyncio.Event(), asyncio.Event()
    prepare_admin = owner.access.async_prepare_admin

    async def delayed_admin(**kwargs):
        entered.set()
        await finish.wait()
        await prepare_admin(**kwargs)

    owner.access.async_prepare_admin = delayed_admin
    task = asyncio.create_task(owner.controller_menu.async_refresh(background=True))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        # A plain listener update is enough to observe the old failure; avoid
        # draining all HA tasks while the intentional renewal is held here.
        assert entity.available and entity.native_value == 2
        finish.set()
        await task
        await flush(owner)
        assert hass.states.get(entity.entity_id).state == "2"
        assert not changes(events, entity)
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
        await hass.data["number"].async_remove_entity(entity.entity_id)
        await owner.async_shutdown()
