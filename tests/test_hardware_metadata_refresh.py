"""Late hardware INFO changes interpretation, not the measurement's capture time."""

from dataclasses import replace

import pytest
from homeassistant.core import HomeAssistant

from custom_components.nice_bidiwifi.observations import ObservationStore
from tests.conftest import FakeClient
from tests.test_coordinator import _coordinator
from tests.test_hardware_diagnostic_values import _data, _status
from tests.test_io_diagnostics import D2_INFO


async def test_late_hardware_info_reinterprets_cached_sensors_and_card_without_get(hass: HomeAssistant):
    owner = _coordinator(hass)
    client = FakeClient()
    unavailable = replace(D2_INFO, values=(0,) * len(D2_INFO.values))
    client.dmp_info = {(4, 0xD2): unavailable}
    owner.client = client
    raw = _data(temperature=28, voltage=32)
    observation = owner.parameters.observe(owner.parameters.address(4, 0xD2), raw)
    initial = replace(_status(raw, None), observation_times={
        "motor_temperature": observation.monotonic,
        "service_voltage": observation.monotonic,
    })
    owner._extended_status_cache = initial
    owner.data = owner.observations.apply_poll(initial, owner.observations.begin_poll())
    owner.diagnostic_runtime.record_poll(owner.data)
    before_primary = owner.observations.observation("motor_temperature")
    before_capture = owner.parameters.observation_for(owner.parameters.address(4, 0xD2))
    before_card = owner.diagnostic_runtime._samples["hardware"]["observed_monotonic"]
    assert owner.data.motor_temperature == 28 and owner.data.service_voltage == 32
    assert owner.diagnostic_runtime.view("hardware")["values"]["motor_temperature"] == 28
    owner.last_update_success = False
    try:
        await owner._async_load_setting_info()
        assert owner.data.motor_temperature is None and owner.data.service_voltage is None
        assert owner._extended_status_cache.motor_temperature is None
        assert owner._extended_status_cache.service_voltage is None
        assert owner.diagnostic_runtime.view("hardware")["values"] == {}
        after_primary = owner.observations.observation("motor_temperature")
        assert after_primary.monotonic == before_primary.monotonic
        assert after_primary.received_at == before_primary.received_at
        assert after_primary.source == before_primary.source
        after_capture = owner.parameters.observation_for(owner.parameters.address(4, 0xD2))
        assert (after_capture.raw, after_capture.monotonic, after_capture.observed_at, after_capture.source) == (
            before_capture.raw, before_capture.monotonic, before_capture.observed_at, before_capture.source,
        )
        assert owner.diagnostic_runtime._samples["hardware"]["observed_monotonic"] == before_card
        assert not owner.data.fresh_registers and not owner.data.observed_fields
        assert owner.last_update_success is False
        assert not client.value_reads and not client.read_status_include_extended
    finally:
        await owner.async_shutdown()


async def test_hardware_reinterpretation_invalidates_an_older_inflight_numeric_poll(hass: HomeAssistant):
    owner = _coordinator(hass)
    owner.client = FakeClient()
    raw = _data()
    initial = _status(raw, None)
    owner.data = owner.observations.apply_poll(initial, owner.observations.begin_poll())
    older = owner.observations.begin_poll()
    owner.parameters.record_info(owner.parameters.address(4, 0xD2), replace(D2_INFO, values=(0,) * len(D2_INFO.values)))
    try:
        owner._reinterpret_hardware_metadata()
        restored = owner.observations.apply_poll(initial, older)
        assert restored.motor_temperature is None and restored.service_voltage is None
    finally:
        await owner.async_shutdown()


async def test_cached_card_reinterprets_latest_info_without_refreshing_capture(hass: HomeAssistant):
    owner = _coordinator(hass)
    owner.client = FakeClient()
    raw = _data(temperature=0x8005)
    owner.parameters.record_info(owner.parameters.address(4, 0xD2), D2_INFO)
    status = _status(raw, D2_INFO)
    owner.diagnostic_runtime.record_poll(status)
    before = dict(owner.diagnostic_runtime._samples["hardware"])
    assert owner.diagnostic_runtime.view("hardware")["values"]["motor_temperature"] == -5
    owner.parameters.record_info(owner.parameters.address(4, 0xD2), replace(D2_INFO, values=(0,) * len(D2_INFO.values)))
    try:
        view = owner.diagnostic_runtime.view("hardware")
        assert view["values"] == {}
        assert view["received_at"] == before["received_at"]
        assert owner.diagnostic_runtime._samples["hardware"]["observed_monotonic"] == before["observed_monotonic"]
    finally:
        await owner.async_shutdown()


def test_reinterpretation_does_not_create_new_fields_or_allow_position_changes():
    store = ObservationStore()
    assert store.reinterpret_fields({"motor_temperature": 28}).motor_temperature is None
    with pytest.raises(ValueError, match="Only decoded primary"):
        store.reinterpret_fields({"position": 100})
