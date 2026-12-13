"""Shared fixtures for Nice integration tests."""

from __future__ import annotations

from collections import deque
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
)

from custom_components.nice_bidiwifi.client import (
    NiceBidiDeviceInfo,
    NiceBidiServiceCapability,
    NiceBidiStatus,
    NiceReadPreemptedError,
)
from custom_components.nice_bidiwifi.const import (
    CONF_DEVICE_ID,
    CONF_SOURCE_ID,
    CONF_T4_TIMEOUT_MS,
    CONF_TARGET_MAC,
)
from custom_components.nice_bidiwifi.diagnostic_reports import DiagnosticReports
from custom_components.nice_bidiwifi.models.administration import (
    NiceGroupSnapshot,
    NiceInterfaceClock,
    NiceLogSnapshot,
)
from custom_components.nice_bidiwifi.observations import ObservationStore
from custom_components.nice_bidiwifi.parameters import ParameterRepository
from custom_components.nice_bidiwifi.protocol.nhk.access import (
    PairedUser,
    PairingsSnapshot,
    UserRole,
)
from custom_components.nice_bidiwifi.protocol.t4.settings import DmpSetting
from custom_components.nice_bidiwifi.write_policy import dmp_write_block_reason


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable custom integrations for all tests."""
    yield


def config_entry_data(**overrides: Any) -> dict[str, Any]:
    """Return valid config entry data with optional overrides."""
    data: dict[str, Any] = {
        CONF_NAME: "Parking Gate",
        CONF_HOST: "192.0.2.10",
        CONF_PORT: 443,
        CONF_TARGET_MAC: "AA:BB:CC:DD:EE:FF",
        CONF_USERNAME: "user",
        CONF_PASSWORD: "AA" * 32,
        CONF_SOURCE_ID: "source",
        CONF_DEVICE_ID: 1,
        CONF_T4_TIMEOUT_MS: 200,
    }
    data.update(overrides)
    return data


def config_entry(entry_id: str = "entry-1", **overrides: Any) -> SimpleNamespace:
    """Return a minimal config entry-like object for direct entity tests."""
    return SimpleNamespace(
        entry_id=entry_id, data=config_entry_data(**overrides), runtime_data=None
    )


def make_status(
    *,
    state: str | None = "opening",
    position: float | None = 42.4,
    current_position: int | None = 424,
    closed_position: int | None = 0,
    open_position: int | None = 1000,
    max_open_position: int | None = 1010,
    partial_open_1_position: int | None = 250,
    partial_open_2_position: int | None = 500,
    partial_open_3_position: int | None = 750,
    opening_speed: int | None = 60,
    closing_speed: int | None = 55,
    opening_force: int | None = 70,
    closing_force: int | None = 65,
    pause_time: int | None = 30,
    photo_close_time: int | None = 5,
    photo_close_mode: int | None = 1,
    always_close_time: int | None = 10,
    always_close_mode: int | None = 2,
    maintenance_threshold: int | None = 7000,
    maintenance_count: int | None = 12,
    total_maneuver_count: int | None = 345,
    limit_closed: bool | None = False,
    limit_open: bool | None = True,
    obstacle: bool | None = True,
    auto_close: bool | None = True,
    photo_close: bool | None = False,
    always_close: bool | None = False,
    standby: bool | None = False,
    pre_flash: bool | None = False,
    key_lock: bool | None = False,
    diagnostics_parameters: str
    | None = "00 00 00 bc 00 bc 00 00 00 20 00 00 00 00 00 33 00 00 00 00 00 00 00 00 00 00 00 00",
    motor_temperature: int | None = 42,
    service_voltage: int | None = 32,
    oxi_detected: bool | None = True,
    oxi_product: str | None = "OXI",
    bluebus_devices: dict[str, str] | None = {"photo": "on"},  # noqa: B006
    last_maneuvers: tuple[str, ...] | None = ("ok",) * 8,
) -> NiceBidiStatus:
    """Create a Nice status object."""
    return NiceBidiStatus(
        state=state,
        position=position,
        current_position=current_position,
        closed_position=closed_position,
        open_position=open_position,
        registers={"04/01": "02"},
        max_open_position=max_open_position,
        partial_open_1_position=partial_open_1_position,
        partial_open_2_position=partial_open_2_position,
        partial_open_3_position=partial_open_3_position,
        opening_speed=opening_speed,
        closing_speed=closing_speed,
        opening_force=opening_force,
        closing_force=closing_force,
        pause_time=pause_time,
        photo_close_time=photo_close_time,
        photo_close_mode=photo_close_mode,
        always_close_time=always_close_time,
        always_close_mode=always_close_mode,
        maintenance_threshold=maintenance_threshold,
        maintenance_count=maintenance_count,
        total_maneuver_count=total_maneuver_count,
        limit_closed=limit_closed,
        limit_open=limit_open,
        obstacle=obstacle,
        auto_close=auto_close,
        photo_close=photo_close,
        always_close=always_close,
        standby=standby,
        pre_flash=pre_flash,
        key_lock=key_lock,
        diagnostics_parameters=diagnostics_parameters,
        motor_temperature=motor_temperature,
        service_voltage=service_voltage,
        oxi_detected=oxi_detected,
        oxi_product=oxi_product,
        bluebus_devices=bluebus_devices,
        last_maneuvers=last_maneuvers,
    )


def make_device_info(
    *,
    nhk_status: bool = False,
    device_product: str | None = "NewRobus",
    device_description: str | None = "NewRobus",
    device_product_detail: str | None = "detail",
) -> NiceBidiDeviceInfo:
    """Create static device metadata."""
    properties = ()
    if nhk_status:
        properties = (
            NiceBidiServiceCapability(
                owner="Device",
                owner_id="1",
                name="DoorStatus",
                path='Response/Devices/Device[@id="1"]/Properties/DoorStatus',
                value_type="string",
                permission="r",
                values_raw="open, closed, opening, closing, stopped",
                values=("open", "closed", "opening", "closing", "stopped"),
            ),
            NiceBidiServiceCapability(
                owner="Device",
                owner_id="1",
                name="Obstruct",
                path='Response/Devices/Device[@id="1"]/Properties/Obstruct',
                value_type="bool",
                permission="r",
                values_raw=None,
                values=(),
            ),
        )
    return NiceBidiDeviceInfo(
        interface_hw_version="HW1",
        interface_fw_version="FW1",
        interface_manufacturer="NICE",
        interface_product="BiDi-WiFi",
        interface_serial="IFACE123",
        device_type="gate",
        device_manufacturer="NICE",
        device_product=device_product,
        device_description=device_description,
        device_hw_version="HW2",
        device_fw_version="FG01h",
        device_serial="0E6809FF",
        device_product_detail=device_product_detail,
        interface_name="Parking interface",
        interface_date="2026-05-28T12:00:00Z",
        interface_zone="+01:00",
        interface_dst="+01:00",
        interface_commands=("Reboot",),
        services=(
            NiceBidiServiceCapability(
                owner="Device",
                owner_id="1",
                name="DoorAction",
                path='Response/Devices/Device[@id="1"]/Services/DoorAction',
                value_type="string",
                permission="w",
                values_raw="open, stop, close",
                values=("open", "stop", "close"),
            ),
        ),
        properties=properties,
    )


class FakeClient:
    """Client fake for coordinator and entity tests."""

    reconnect_count = 3

    def __init__(self) -> None:
        self.actions: list[str] = []
        self.t4_actions: list[str] = []
        self.dep_actions: list[str] = []
        self.closed = False
        self.read_status_result = make_status(
            state="open", position=100.0, current_position=1000
        )
        self.read_nhk_status_result = make_status(
            state="open",
            position=None,
            current_position=None,
            closed_position=None,
            open_position=None,
        )
        self.read_info_result = make_device_info()
        self.read_status_error: Exception | None = None
        self.read_status_extra_registers: list[tuple] = []
        self.read_nhk_status_error: Exception | None = None
        self.read_info_error: Exception | None = None
        self.send_action_error: Exception | None = None
        self.send_dep_action_error: Exception | None = None
        self.write_dmp_register_error: Exception | None = None
        self.read_logs_result = NiceLogSnapshot(events=())
        self.read_groups_result = NiceGroupSnapshot(groups=())
        self.read_t4_logs_result: tuple = ()
        self.read_t4_logs_error: Exception | None = None
        self.read_t4_logs_calls = 0
        self.read_logs_error: Exception | None = None
        self.read_groups_error: Exception | None = None
        self.update_interface_name_error: Exception | None = None
        self.update_interface_clock_error: Exception | None = None
        self.reboot_interface_error: Exception | None = None
        self.updated_interface_names: list[str] = []
        self.updated_interface_clocks: list[NiceInterfaceClock] = []
        self.interface_reboots = 0
        self.info_reads = 0
        self.nhk_status_reads = 0
        self.read_status_include_extended: list[bool] = []
        self.read_status_preemptible: list[bool] = []
        self.dmp_writes: list[tuple[int, int, int, int]] = []
        self.dmp_values = {}
        self.value_reads = []
        self.read_dmp_value_error = None
        self.event_callbacks: list = []
        self.event_failure_callbacks: list = []

    def add_event_callback(self, callback):
        """Register an unsolicited frame callback."""
        self.event_callbacks.append(callback)

        def remove() -> None:
            if callback in self.event_callbacks:
                self.event_callbacks.remove(callback)

        return remove

    def add_event_failure_callback(self, callback):
        """Register a reader failure callback."""
        self.event_failure_callbacks.append(callback)

        def remove() -> None:
            if callback in self.event_failure_callbacks:
                self.event_failure_callbacks.remove(callback)

        return remove

    def emit_event(self, frame: bytes) -> None:
        """Publish an unsolicited frame."""
        for callback in tuple(self.event_callbacks):
            callback(frame)

    def fail_event_stream(self, error: Exception) -> None:
        """Publish a reader failure."""
        for callback in tuple(self.event_failure_callbacks):
            callback(error)

    @property
    def event_stream_active(self) -> bool:
        """Return whether the fake has an event callback."""
        return bool(self.event_callbacks)

    @property
    def event_stream_error(self) -> str | None:
        """Return no persistent fake error."""
        return None

    def read_status(
        self, *, include_extended: bool = False, preemptible: bool = False, extra_registers=()
    ) -> NiceBidiStatus:
        """Return status or raise a configured error."""
        self.read_status_extra_registers.append(extra_registers)
        self.read_status_include_extended.append(include_extended)
        self.read_status_preemptible.append(preemptible)
        if self.read_status_error is not None:
            raise self.read_status_error
        return self.read_status_result

    def read_nhk_status(self, *, preemptible: bool = False) -> NiceBidiStatus:
        """Return NHK status or raise a configured error."""
        self.nhk_status_reads += 1
        if self.read_nhk_status_error is not None:
            raise self.read_nhk_status_error
        return self.read_nhk_status_result

    @property
    def access_session_scope(self):
        return ("local", self.reconnect_count)

    def read_pairings(self, *, background=False):
        return PairingsSnapshot((PairedUser("1","user","source",UserRole.ADMIN),))

    def read_dmp_info(self, group: int, parameter: int, *, preemptible: bool = False):
        """Return no INFO unless a test sets one; yield once per queued preemption."""
        self.dmp_info_reads = getattr(self, "dmp_info_reads", []) + [(group, parameter, preemptible)]
        if preemptible and getattr(self, "dmp_info_preempt_at", None) == (group, parameter):
            self.dmp_info_preempt_at = None
            raise NiceReadPreemptedError("INFO read yielded to a pending command")
        return getattr(self, "dmp_info", {}).get((group, parameter))

    def read_info(self) -> NiceBidiDeviceInfo:
        """Return device info or raise a configured error."""
        self.info_reads += 1
        if self.read_info_error is not None:
            raise self.read_info_error
        return self.read_info_result

    def send_action(self, action: str, *, before_dispatch=None) -> None:
        """Record a command or raise a configured error."""
        if before_dispatch is not None:
            before_dispatch()
        if self.send_action_error is not None:
            raise self.send_action_error
        self.actions.append(action)

    def read_logs(self) -> NiceLogSnapshot:
        """Return a bounded log snapshot or raise a configured error."""
        if self.read_logs_error is not None:
            raise self.read_logs_error
        return self.read_logs_result

    def read_t4_logs(self, max_rows: int = 100, *, preemptible: bool = False) -> tuple:
        """Return controller history rows or raise a configured error."""
        self.read_t4_logs_calls += 1
        self.read_t4_logs_args = (max_rows, preemptible)
        if self.read_t4_logs_error is not None:
            raise self.read_t4_logs_error
        return self.read_t4_logs_result

    def read_groups(self) -> NiceGroupSnapshot:
        """Return a group snapshot or raise a configured error."""
        if self.read_groups_error is not None:
            raise self.read_groups_error
        return self.read_groups_result

    def update_interface_name(self, name: str, *, before_dispatch=None) -> None:
        """Record a name update and expose it to the INFO round trip."""
        if before_dispatch is not None:
            before_dispatch()
        if self.update_interface_name_error is not None:
            raise self.update_interface_name_error
        self.updated_interface_names.append(name)
        self.read_info_result = replace(
            self.read_info_result,
            interface_name=name,
        )

    def update_interface_clock(self, clock: NiceInterfaceClock, *, before_dispatch=None) -> None:
        """Record a clock update and expose it to the INFO round trip."""
        if before_dispatch is not None:
            before_dispatch()
        if self.update_interface_clock_error is not None:
            raise self.update_interface_clock_error
        self.updated_interface_clocks.append(clock)
        self.read_info_result = replace(
            self.read_info_result,
            interface_date=clock.date,
            interface_zone=clock.zone,
            interface_dst=clock.dst,
        )

    def reboot_interface(self, *, before_dispatch=None) -> None:
        """Record an interface reboot request."""
        if before_dispatch is not None:
            before_dispatch()
        if self.reboot_interface_error is not None:
            raise self.reboot_interface_error
        self.interface_reboots += 1

    def send_dep_action(self, action: str, *, before_dispatch=None) -> None:
        """Record a DEP command or raise a configured error."""
        if before_dispatch is not None:
            before_dispatch()
        if self.send_dep_action_error is not None:
            raise self.send_dep_action_error
        self.dep_actions.append(action)

    def send_t4_action(self, action: str, *, before_dispatch=None) -> None:
        """Record a T4Action (NHK CHANGE) command."""
        if before_dispatch is not None:
            before_dispatch()
        self.t4_actions.append(action)

    def write_dmp_register(
        self, group: int, parameter: int, value: int, *, size: int = 1, byte_order="big", before_dispatch=None
    ) -> None:
        """Record a DMP write or raise a configured error."""
        if self.write_dmp_register_error is not None:
            raise self.write_dmp_register_error
        if before_dispatch is not None:
            before_dispatch()
        self.dmp_writes.append((group, parameter, value, size))
        self.dmp_values.setdefault((group, parameter), value.to_bytes(size, byte_order))

    def read_dmp_value(self, group, parameter, *, preemptible=False, background=False):
        self.value_reads.append((group, parameter))
        if self.read_dmp_value_error is not None:
            raise self.read_dmp_value_error
        return self.dmp_values.get((group, parameter))

    def write_parameter(self, prepared, *, before_dispatch=None):
        return self.write_dmp_register(prepared.setting.group, prepared.setting.parameter, prepared.value,
            size=len(prepared.payload), byte_order=prepared.byte_order, before_dispatch=before_dispatch)

    def close(self) -> None:
        """Record that the client was closed."""
        self.closed = True


    def shutdown(self):
        self.close()


class FakeCoordinator:
    """Minimal coordinator fake for entity unit tests."""

    def __init__(self) -> None:
        self.data = make_status()
        self.device_info = make_device_info()
        self.setting_info = {}
        self.register_info = {}
        self.parameters = ParameterRepository()
        self.controller_configuration = None
        self.event_controller = SimpleNamespace(diagnostic_reports=DiagnosticReports({}))
        self.observations = ObservationStore()
        self.tasks = SimpleNamespace(pending=0)
        self.movement_speed_profile = {}
        self.capabilities = None
        self.status_polling_supported = True
        self.last_update_success = True
        self.connection_state = "connected"
        self.active_connection_route = "local"
        self.local_connection_state = "connected"
        self.cloud_connection_state = "not_configured"
        self.last_successful_update = datetime(2026, 5, 28, tzinfo=UTC)
        self.last_error = None
        self.client = FakeClient()
        self.last_command = "open"
        self.last_command_latency_ms = 123
        self.calibration_state = "calibrated"
        self.calibration_updated_at = datetime(2026, 5, 27, tzinfo=UTC)
        self.calibration_last_error = None
        self.calibration_cancel_reason = None
        self.calibration_cancel_stop_requested = False
        self.calibration_cancel_stop_sent = False
        self.calibration_quality = "good"
        self.calibration_report_summary = "good: 8/8 repeatable targets"
        self.calibration_report_attributes = {"quality": "good", "point_count": 8}
        self.supported_t4_actions: set[str] | None = None
        self.calls: list[tuple[str, object | None]] = []
        self.event_stream_state = "active"
        self.event_stream_error = None
        self.latest_event = None
        self.event_sequence = 0
        self.protocol_event_count = 0
        self.malformed_protocol_event_count = 0
        self.last_event_at = None
        self.last_event_cause = None
        self.abnormal_stop_count = 0
        self.controller_event_history: tuple = ()
        self.controller_event_history_error: str | None = None
        self.controller_limits_changed = None
        self.last_abnormal_stop = None
        self.last_t4_cause = None
        self.last_t4_change_state = None
        self.last_t4_basic_diagnostic = None
        self.last_t4_advanced_diagnostic = None
        self.last_t4_command = None
        self.basic_diagnostic_code = None
        self.advanced_diagnostic_code = None
        self.bluebus_error_status = None
        self.manoeuvre_average_current = None
        self.last_reset_cause = None
        self.last_reset_device_class = None
        self.event_battery_level = None
        self.event_battery_device_type = None
        self.event_history = deque(maxlen=32)
        self.motion_trace = SimpleNamespace(traces=deque(maxlen=5))
        self.interface_log_snapshot = None
        self.access_group_snapshot = None
        self.last_administration_operation = None

    @property
    def display_position(self) -> float | None:
        """Return the displayed cover position."""
        return (
            self.data.position if self.data and self.data.position is not None else None
        )

    @property
    def display_position_estimated(self) -> bool:
        """Return whether the displayed position is estimated."""
        return False

    @property
    def position_reporting_observed(self) -> bool:
        """Return whether the fake controller reports numeric position."""
        return self.data is not None and self.data.position is not None

    @property
    def position_simulation_action(self) -> str | None:
        """Return active simulated movement direction."""
        return None

    @property
    def position_simulation_speed_percent_per_second(self) -> float | None:
        """Return active simulated movement speed."""
        return None

    @property
    def observed_position_speed_percent_per_second(self) -> dict[str, float]:
        """Return no learned movement speed for the fake coordinator."""
        return {}

    @property
    def rejected_t4_actions(self) -> tuple[str, ...]:
        """Return no runtime action rejections for the fake coordinator."""
        return ()

    @property
    def state_source(self) -> str:
        """Return fake state provenance."""
        return "dmp_04_01"

    @property
    def position_source(self) -> str:
        """Return fake position provenance."""
        return "dmp_encoder"

    @property
    def position_confidence(self) -> str:
        """Return fake position confidence."""
        return "measured"

    def async_add_listener(self, update_callback, context=None):
        """Return a no-op listener remover for registered CoordinatorEntity tests."""
        return lambda: None

    async def async_send_action(self, action: str) -> None:
        """Record a cover action."""
        self.calls.append(("action", action))

    async def async_send_dep_action(self, action: str) -> None:
        """Record a DEP action."""
        self.calls.append(("dep_action", action))

    def t4_action_supported(self, action: str) -> bool:
        """Return configurable action support for entity tests."""
        return self.supported_t4_actions is None or action in self.supported_t4_actions

    def administration_capability(self, capability: str) -> bool:
        """Return shared Wi-Fi administration support for entity tests."""
        return capability in {
            "logs",
            "groups",
            "interface_name_write",
            "time_sync",
            "reboot",
        }

    async def async_set_position(self, position: int) -> None:
        """Record a set-position request."""
        self.calls.append(("position", position))

    async def async_request_refresh(self) -> None:
        """Record a refresh request."""
        self.calls.append(("refresh", None))

    async def async_reconnect(self) -> None:
        """Record a reconnect request."""
        self.calls.append(("reconnect", None))

    async def async_start_position_calibration(self) -> None:
        """Record a calibration request."""
        self.calls.append(("calibrate", None))

    async def async_refresh_interface_logs(self) -> None:
        """Record a bounded log refresh."""
        self.calls.append(("refresh_logs", None))

    async def async_refresh_controller_history(self, *, raise_errors: bool = False) -> None:
        """Record a controller history refresh."""
        self.calls.append(("refresh_controller_history", None))

    async def async_refresh_access_groups(self) -> None:
        """Record a group refresh."""
        self.calls.append(("refresh_groups", None))

    async def async_sync_interface_time(self) -> None:
        """Record a clock synchronization."""
        self.calls.append(("sync_time", None))

    async def async_reboot_interface(self) -> None:
        """Record an interface reboot."""
        self.calls.append(("reboot_interface", None))

    async def async_update_interface_name(self, name: str) -> None:
        """Record an interface-name update."""
        self.calls.append(("interface_name", name))

    async def async_write_dmp_register(
        self,
        group: int,
        parameter: int,
        value: int,
        *,
        size: int = 1,
    ) -> None:
        """Record a DMP write."""
        self.calls.append(("dmp_write", (group, parameter, value, size)))

    async def async_write_setting(
        self,
        setting: DmpSetting,
        value: int,
    ) -> None:
        """Record a semantic DMP setting write."""
        await self.async_write_dmp_register(
            setting.group,
            setting.parameter,
            value,
            size=setting.size,
        )

    def setting_write_block_reason(
        self,
        setting: DmpSetting,
        *, for_display=False,
    ) -> str | None:
        """Return the production device-specific setting block reason."""
        return dmp_write_block_reason(
            self.device_info,
            setting.group,
            setting.parameter,
        )
