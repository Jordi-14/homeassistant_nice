"""The local editing option gates UI, services and the final dispatch boundary."""

import threading

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.nice_bidiwifi.controller_catalog import PARAMETERS_BY_KEY
from custom_components.nice_bidiwifi.controller_editing import (
    CONF_ALLOW_CONTROLLER_EDITS,
    CONTROLLER_EDITING_DISABLED,
    editing_block_reason,
)
from custom_components.nice_bidiwifi.entities.configuration import ConfigurationNumber
from custom_components.nice_bidiwifi.errors import NiceParameterError
from custom_components.nice_bidiwifi.options_flow import NiceAccessOptionsFlow
from custom_components.nice_bidiwifi.protocol.t4.settings import PHOTO_CLOSE_TIME
from tests.native_menu_fixtures import install_menu_fixture
from tests.test_controller_menu import instance
from tests.test_motor_covers import finished, fixture_owner


def set_editing(owner, enabled):
    owner.hass.config_entries.async_update_entry(
        owner.config_entry,
        options=dict(owner.config_entry.options)
        | {CONF_ALLOW_CONTROLLER_EDITS: enabled},
    )


async def test_existing_installations_keep_legacy_behavior_until_opted_out(hass):
    owner = await instance(hass)
    try:
        assert editing_block_reason(owner) is None
        await owner.async_write_setting(PHOTO_CLOSE_TIME, 7)
        assert len(owner.client.dmp_writes) == 1
    finally:
        await owner.async_shutdown()


async def test_locked_legacy_service_is_rejected_before_io_and_unlock_restores(hass):
    owner = await instance(hass)
    try:
        set_editing(owner, False)
        before = len(getattr(owner.client, "dmp_info_reads", []))
        with pytest.raises((HomeAssistantError, NiceParameterError), match="disabled"):
            await owner.async_write_dmp_register(4, 0x85, 7)
        assert not owner.client.dmp_writes
        assert len(getattr(owner.client, "dmp_info_reads", [])) == before
        set_editing(owner, True)
        await owner.async_write_setting(PHOTO_CLOSE_TIME, 7)
        assert len(owner.client.dmp_writes) == 1
    finally:
        await owner.async_shutdown()


async def test_locked_indexed_service_and_display_share_the_policy(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    definition = PARAMETERS_BY_KEY["ctrl_position_opening"]
    try:
        set_editing(owner, False)
        view = owner.configuration.view(definition.key, index=0)
        assert view.state == "available"
        assert view.writable is False
        assert view.reason == CONTROLLER_EDITING_DISABLED
        entity = ConfigurationNumber(owner, owner.config_entry, definition, index=0)
        assert not entity.available
        with pytest.raises(HomeAssistantError, match="disabled"):
            await owner.async_write_indexed_setting(definition.motor_setting, 500, 0)
        assert not owner.client.dmp_writes
        # Movement reads the same permission/menu context, but writes no setting.
        await owner.motor_control.async_move(0, 50)
        await finished(owner)
        assert owner.client.motor_calls[-1] == (0, "stop")
        assert not owner.client.dmp_writes
    finally:
        await owner.async_shutdown()


async def test_lock_applied_after_preparation_still_blocks_final_dispatch(hass):
    owner = await instance(hass)
    original = owner.client.write_parameter

    def queued(prepared, *, before_dispatch):
        changed = threading.Event()

        def disable_on_loop():
            set_editing(owner, False)
            changed.set()

        owner.hass.loop.call_soon_threadsafe(disable_on_loop)
        assert changed.wait(2)
        return original(prepared, before_dispatch=before_dispatch)

    owner.client.write_parameter = queued
    try:
        with pytest.raises(HomeAssistantError, match="disabled"):
            await owner.async_write_setting(PHOTO_CLOSE_TIME, 7)
        assert not owner.client.dmp_writes
    finally:
        await owner.async_shutdown()


async def test_options_toggle_preserves_pro_choice_and_entity_registry(hass):
    owner = await instance(hass)
    install_menu_fixture(owner)
    owner.config_entry.runtime_data = owner
    flow = NiceAccessOptionsFlow(owner.config_entry)
    flow.hass = hass
    flow._owner = lambda: owner
    original_pro = dict(owner.config_entry.options)
    try:
        form = await flow.async_step_controller_settings()
        assert form["data_schema"]({}) == {CONF_ALLOW_CONTROLLER_EDITS: True}
        result = await flow.async_step_controller_settings(
            {CONF_ALLOW_CONTROLLER_EDITS: False}
        )
        assert result["data"] == original_pro | {CONF_ALLOW_CONTROLLER_EDITS: False}
        assert editing_block_reason(owner) == CONTROLLER_EDITING_DISABLED
        result = await flow.async_step_controller_settings(
            {CONF_ALLOW_CONTROLLER_EDITS: True}
        )
        assert result["data"] == original_pro | {CONF_ALLOW_CONTROLLER_EDITS: True}
        assert editing_block_reason(owner) is None
    finally:
        await owner.async_shutdown()


async def test_ordinary_commands_and_readings_are_available_while_locked(hass, monkeypatch):
    owner = await instance(hass)
    monkeypatch.setattr(owner, "_request_refresh_in_background", lambda: None)
    monkeypatch.setattr(owner.position_controller, "_schedule_post_command_refresh", lambda: None)
    try:
        set_editing(owner, False)
        await owner._async_send_action("open", refresh=False)
        await owner._async_send_action("stop", refresh=False)
        await owner._async_send_action("close", refresh=False)
        assert owner.client.actions == ["open", "stop", "close"]
        await owner.async_send_dep_action("partial_open_1")
        assert owner.client.dep_actions[-1] == "partial_open_1"
        assert not owner.client.dmp_writes
        assert owner.data is not None
    finally:
        await owner.async_shutdown()


async def test_indexed_write_is_also_fenced_when_lock_changes_in_queue(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    definition = PARAMETERS_BY_KEY["ctrl_position_opening"]

    def queued(prepared, *, before_dispatch):
        changed = threading.Event()

        def disable_on_loop():
            set_editing(owner, False)
            changed.set()

        owner.hass.loop.call_soon_threadsafe(disable_on_loop)
        assert changed.wait(2)
        before_dispatch()
        raise AssertionError("Locked indexed write reached transmission")

    owner.client.write_parameter = queued
    try:
        with pytest.raises(HomeAssistantError, match="disabled"):
            await owner.async_write_indexed_setting(definition.motor_setting, 500, 0)
        assert not owner.client.dmp_writes
        assert owner.client.opened == {0: 1000, 1: 1000}
    finally:
        await owner.async_shutdown()
