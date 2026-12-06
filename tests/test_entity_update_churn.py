"""Repeated reads must not turn acquisition metadata into HA state changes."""

import time

import pytest
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.nice_bidiwifi.controller_catalog import parameter_for_setting
from custom_components.nice_bidiwifi.diagnostic_runtime import DIAGNOSTICS_BY_KEY
from custom_components.nice_bidiwifi.entities.access import ModuleRoleSensor
from custom_components.nice_bidiwifi.entities.configuration import (
    ConfigurationNumber,
    ConfigurationSelect,
    ConfigurationSensor,
)
from custom_components.nice_bidiwifi.entities.diagnostics import DiagnosticScreenSensor
from custom_components.nice_bidiwifi.protocol.t4.info import decode_dmp_info
from tests.native_menu_fixtures import install_menu_fixture
from tests.test_controller_menu import instance


async def add_entity(hass, entity, domain="sensor"):
    assert await async_setup_component(hass, domain, {})
    entity._attr_entity_registry_enabled_default = True
    await hass.data[domain].async_add_entities([entity])
    await hass.async_block_till_done()
    assert hass.states.get(entity.entity_id) is not None
    return async_capture_events(hass, "state_changed")


async def flush(owner):
    owner.async_update_listeners()
    await owner.hass.async_block_till_done()


def changes(events, entity):
    return [event for event in events if event.data["entity_id"] == entity.entity_id]


async def test_permission_rereads_keep_state_quiet_but_publish_errors_and_role(hass):
    owner = await instance(hass)
    entity = ModuleRoleSensor(owner, owner.config_entry)
    events = await add_entity(hass, entity)
    try:
        for _ in range(75):
            await owner.access.async_refresh()
            owner.access._verified_at -= 0.1
            await flush(owner)
        assert not changes(events, entity)
        assert owner.access.diagnostics()["received_at"]
        assert owner.access.diagnostics()["role_age_seconds"] is not None
        owner.access.last_error = "NicePermissionError"
        await flush(owner)
        assert len(changes(events, entity)) == 1
        owner.client.reconnect_count += 1
        await flush(owner)
        assert hass.states.get(entity.entity_id).state == "unverified"
        assert len(changes(events, entity)) == 2
    finally:
        await hass.data["sensor"].async_remove_entity(entity.entity_id)
        await owner.async_shutdown()


@pytest.mark.parametrize("key", ["controller_menu", "automation_state", "counters", "receiver"])
async def test_diagnostic_metadata_is_quiet_and_meaningful_changes_still_publish(
    hass, monkeypatch, key
):
    owner = await instance(hass)
    runtime = owner.diagnostic_runtime
    # Drive observations explicitly; these tests exercise HA publication, not IO timing.
    monkeypatch.setattr(runtime, "watch", lambda key: lambda: None)
    if key == "controller_menu":
        install_menu_fixture(owner)
        await owner.controller_menu.async_refresh()
    elif key == "receiver":
        owner.receiver.snapshot = {"state": "available", "reported_count": 1}
        owner.receiver.scope = owner.client.access_session_scope
        owner.receiver.captured = time.monotonic()
        owner.receiver.received_at = "initial"
    elif key == "automation_state":
        runtime._samples[key] = runtime._decode(
            DIAGNOSTICS_BY_KEY[key], bytes.fromhex("05 ff 03 00"), None
        )
        runtime._samples[key].update(observed_monotonic=time.monotonic(), source="poll")
    else:
        address = owner.parameters.address(4, 0xB3)
        owner.parameters.observe(address, (7).to_bytes(4))
    entity = DiagnosticScreenSensor(owner, owner.config_entry, DIAGNOSTICS_BY_KEY[key])
    events = await add_entity(hass, entity)
    try:
        for i in range(75):
            if key == "controller_menu":
                owner.controller_menu.received_at = str(i)
                owner.controller_menu.captured -= 0.001
            elif key == "receiver":
                owner.receiver.received_at = str(i)
                owner.receiver.captured -= 0.001
            elif key == "automation_state":
                runtime._samples[key].update(
                    source=("poll", "selective_get", "cached_status")[i % 3],
                    received_at=str(i), observed_monotonic=time.monotonic() - i / 1000,
                )
                runtime._attempts[key] = time.monotonic()
            else:
                owner.parameters.observe(address, (7).to_bytes(4))
            await flush(owner)
        assert not changes(events, entity)
        full = runtime.report()[key]
        assert "field_age_seconds" in full if key == "counters" else "age_seconds" in full
        if key == "automation_state":
            runtime._samples[key]["values"] = {
                **runtime._samples[key]["values"], "diagnostic_code": 4,
            }
        elif key == "controller_menu":
            owner.controller_menu.last_error = "NiceResponseError"
        elif key == "receiver":
            owner.receiver.snapshot["reported_count"] = 2
        else:
            owner.parameters.observe(address, (8).to_bytes(4))
        await flush(owner)
        assert len(changes(events, entity)) == 1
        if key == "automation_state":
            runtime._samples[key]["observed_monotonic"] -= 11
            await flush(owner)
            assert hass.states.get(entity.entity_id).state == "stale"
            assert len(changes(events, entity)) == 2
            runtime._samples[key]["observed_monotonic"] = time.monotonic()
            await flush(owner)
            assert hass.states.get(entity.entity_id).state == "available"
            assert len(changes(events, entity)) == 3
    finally:
        await hass.data["sensor"].async_remove_entity(entity.entity_id)
        await owner.async_shutdown()


@pytest.mark.parametrize("entity_type,domain", [
    (ConfigurationNumber, "number"), (ConfigurationSelect, "select"),
    (ConfigurationSensor, "sensor"),
])
async def test_setting_rereads_are_quiet_but_new_values_and_availability_publish(
    hass, monkeypatch, entity_type, domain
):
    owner = await instance(hass)
    monkeypatch.setattr(owner.configuration, "watch", lambda key: lambda: None)
    option = domain == "select"
    definition = parameter_for_setting("photo_close_mode" if option else "pause_time")
    address = owner.configuration.address(definition)
    info = decode_dmp_info(bytes.fromhex("0100f561021011" if option else "01001111016401000a"))
    owner.parameters.record_info(address, info)
    value = b"\x10" if option else b"\x1e"
    owner.parameters.observe(address, value)
    entity = entity_type(owner, owner.config_entry, definition)
    events = await add_entity(hass, entity, domain)
    try:
        for i in range(75):
            owner.parameters.observe(address, value, source="poll" if i % 2 else "dmp_get")
            await flush(owner)
        assert not changes(events, entity)
        assert owner.parameters.diagnostics()[address.key]["observed_at"]
        owner.parameters.observe(address, b"\x11" if option else b"\x28")
        await flush(owner)
        assert len(changes(events, entity)) == 1
        owner.last_update_success = False
        await flush(owner)
        assert hass.states.get(entity.entity_id).state == "unavailable"
        assert len(changes(events, entity)) == 2
    finally:
        await hass.data[domain].async_remove_entity(entity.entity_id)
        await owner.async_shutdown()
