"""Sensor platform for Nice."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any

from homeassistant.components.sensor import (
    DOMAIN as SENSOR_DOMAIN,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricPotential,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .client import NiceBidiStatus
from .connection import NiceConnectionRoute, NiceRouteState
from .coordinator import NiceBidiDataUpdateCoordinator
from .entities.factory import (
    NiceEntityDescriptionMixin,
    build_described_entities,
)
from .entity import NiceCoordinatorEntity
from .protocol.t4.info import scaled_value
from .protocol.t4.bluebus import decode_bluebus_gate
from .protocol.t4.io import decode_hardware_diagnostic, decode_io_diagnostic
from .protocol.t4.enums import (
    AUTOMATION_STATUS_DIAGNOSTICS,
    AUTOMATION_STATUS_OBSTACLE_CODES,
    BLUEBUS_DEVICE_STATUS,
    BLUEBUS_FAULT_STATUSES,
)
from .runtime import get_coordinator
from .entities.access import access_entities
from .entities.lifecycle import lifecycle_entities
from .entities.ecosystem import ecosystem_entities
from .entities.diagnostics import diagnostic_entities
from .entities.configuration import setup_configuration_sensors


@dataclass(frozen=True, kw_only=True)
class NiceBidiSensorEntityDescription(
    NiceEntityDescriptionMixin,
    SensorEntityDescription,
):
    """Description for a Nice sensor."""

    value_fn: Callable[
        [NiceBidiDataUpdateCoordinator], datetime | float | int | str | None
    ]
    extra_attributes_fn: (
        Callable[[NiceBidiDataUpdateCoordinator], dict[str, Any]] | None
    ) = None
    available_fn: Callable[[NiceBidiDataUpdateCoordinator], bool] | None = None


def _status(coordinator: NiceBidiDataUpdateCoordinator) -> NiceBidiStatus | None:
    return coordinator.data


_BLUEBUS_FAULT_NAMES = {BLUEBUS_DEVICE_STATUS[c] for c in BLUEBUS_FAULT_STATUSES}
_NOT_FAILED_NAMES = frozenset({"ok", "undefined"})
_OBSTACLE_NAMES = {AUTOMATION_STATUS_DIAGNOSTICS[c] for c in AUTOMATION_STATUS_OBSTACLE_CODES}


def _bluebus_fault_count(coordinator: NiceBidiDataUpdateCoordinator) -> int | None:
    status = _status(coordinator)
    if status is None or status.bluebus_devices is None:
        return None
    return sum(value in _BLUEBUS_FAULT_NAMES for value in status.bluebus_devices.values())


def _zoned_timestamp(raw: str | datetime | None) -> datetime | None:
    """Accept only timestamps that explicitly establish their UTC offset."""
    try:
        value = datetime.fromisoformat(raw) if isinstance(raw, str) else raw
        return value if isinstance(value, datetime) and value.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def _interface_clock_reading(coordinator: NiceBidiDataUpdateCoordinator):
    """Choose the most recent clock sample with a verified timestamp basis."""
    samples = []
    info = getattr(coordinator, "device_info", None)
    candidates = (
        (getattr(info, "interface_date", None), getattr(info, "interface_date_observed_at", None), "INFO/Interface/Date"),
        (coordinator.nhk_status_fields.get("NHK/InterfaceDate"), coordinator.nhk_status_read_at, "STATUS/Interface/Date"),
    )
    for raw, captured, source in candidates:
        module_time, read_at = _zoned_timestamp(raw), _zoned_timestamp(captured)
        if module_time is not None and read_at is not None:
            samples.append((raw, read_at, source, module_time))
    return max(samples, key=lambda sample: sample[1]) if samples else None


def _interface_clock_offset(coordinator: NiceBidiDataUpdateCoordinator) -> int | None:
    """Clock offset at the last verified INFO or explicitly zoned STATUS sample.

    INFO Date is UTC in the manufacturer app. An unzoned STATUS Date has no
    established cross-model basis and must not inherit Home Assistant's zone.
    """
    reading = _interface_clock_reading(coordinator)
    if reading is None:
        return None
    _raw, read_at, _source, module_time = reading
    return round((module_time - read_at).total_seconds())


def _interface_clock_attributes(coordinator: NiceBidiDataUpdateCoordinator) -> dict:
    reading = _interface_clock_reading(coordinator)
    if reading is None:
        return {"timestamp_basis": "unverified", "source": "none"}
    raw, read_at, source, _module_time = reading
    return {
        "interface_clock": raw,
        "read_at": read_at.isoformat(),
        "source": source,
        "timestamp_basis": "explicit_timezone",
    }


def _nhk_counter(key: str, coordinator: NiceBidiDataUpdateCoordinator) -> int | None:
    value = coordinator.nhk_status_fields.get(key)
    return int(value) if value is not None and value.isdigit() else None


def _status_field(name: str, coordinator: NiceBidiDataUpdateCoordinator) -> Any:
    status = _status(coordinator)
    return getattr(status, name) if status else None


def _decoded_register(coordinator: NiceBidiDataUpdateCoordinator, key: str, decode) -> dict:
    """Return a diagnostics register decoded with its INFO (installed items, percent scale)."""
    status = _status(coordinator)
    raw = status.registers.get(key) if status else None
    try:
        data = bytes.fromhex(raw) if raw else None
    except ValueError:
        return {}
    return decode(data, coordinator.register_info.get(key)) or {}


def _scaled_field(
    name: str, register: str, coordinator: NiceBidiDataUpdateCoordinator
) -> float | int | None:
    """Return a raw setting scaled with its INFO (None until the controller's INFO is known)."""
    return scaled_value(_status_field(name, coordinator), coordinator.register_info.get(register))


def _controller_error_count(coordinator: NiceBidiDataUpdateCoordinator) -> int | None:
    status = _status(coordinator)
    if status is None or status.controller_errors is None:
        return None
    return sum(status.controller_errors.values())


def _last_maneuvers(coordinator: NiceBidiDataUpdateCoordinator) -> tuple[str, ...] | None:
    status = _status(coordinator)
    return status.last_maneuvers if status else None


def _last_maneuvers_count(coordinator: NiceBidiDataUpdateCoordinator) -> int | None:
    names = _last_maneuvers(coordinator)
    # LOCAL-DIAGNOSTIC(pr55): stale log hides the value; see coordinator.py:_cache_extended_status.
    if names is None or coordinator.data.last_maneuvers_stale:
        return None
    if all(name == "ok" for name in names):
        return None  # zero slots do not establish initialized or fresh history
    return sum(name not in _NOT_FAILED_NAMES for name in names)


def _last_maneuvers_attributes(
    coordinator: NiceBidiDataUpdateCoordinator,
) -> dict[str, Any]:
    names = _last_maneuvers(coordinator)
    if names is None:
        return {}
    attributes = {
        "history_quality": "all_zero_unverified" if all(name == "ok" for name in names) else "reported_slots",
        "confirmed_success_count": None,
        "slot_order": "vendor_index_order_newest_unknown",
        "maneuvers": list(names),
        "obstacle_count": sum(name in _OBSTACLE_NAMES for name in names),
    }
    # LOCAL-DIAGNOSTIC(pr55): stale attribute; see coordinator.py:_cache_extended_status.
    if coordinator.data.last_maneuvers_stale:
        attributes["stale"] = True
    return attributes


def _hex_byte(value: int | None) -> str | None:
    if value is None:
        return None
    return f"0x{value:02X}"


def _administration_supported(
    coordinator: NiceBidiDataUpdateCoordinator,
    capability: str,
) -> bool:
    checker = getattr(coordinator, "administration_capability", None)
    if checker is not None:
        return checker(capability)
    capabilities = getattr(coordinator, "capabilities", None)
    return bool(
        capabilities
        and getattr(capabilities, capability, None) is True
    )


def _log_attributes(
    coordinator: NiceBidiDataUpdateCoordinator,
) -> dict[str, Any]:
    snapshot = coordinator.interface_log_snapshot
    if snapshot is None:
        return {}
    return {
        "retrieved_at": (
            snapshot.retrieved_at.isoformat()
            if snapshot.retrieved_at is not None
            else None
        ),
        "retained_event_count": snapshot.count,
        "events": [event.as_dict() for event in snapshot.events],
    }


def _group_attributes(
    coordinator: NiceBidiDataUpdateCoordinator,
) -> dict[str, Any]:
    snapshot = coordinator.access_group_snapshot
    if snapshot is None:
        return {}
    return {
        "retrieved_at": (
            snapshot.retrieved_at.isoformat()
            if snapshot.retrieved_at is not None
            else None
        ),
        "retained_group_count": snapshot.count,
        "groups": [group.as_dict() for group in snapshot.groups],
    }


def _administration_operation_attributes(
    coordinator: NiceBidiDataUpdateCoordinator,
) -> dict[str, Any]:
    operation = coordinator.last_administration_operation
    return operation.as_diagnostics() if operation is not None else {}


SENSORS: tuple[NiceBidiSensorEntityDescription, ...] = (
    NiceBidiSensorEntityDescription(
        key="connection_state",
        name="Connection state",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:connection",
        value_fn=lambda coordinator: coordinator.connection_state,
    ),
    NiceBidiSensorEntityDescription(
        key="last_successful_update",
        name="Last successful update",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        value_fn=lambda coordinator: coordinator.last_successful_update,
    ),
    NiceBidiSensorEntityDescription(
        key="last_error",
        name="Last error",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:alert-circle-outline",
        value_fn=lambda coordinator: coordinator.last_error or "none",
    ),
    NiceBidiSensorEntityDescription(
        key="reconnect_count",
        name="Reconnect count",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda coordinator: coordinator.client.reconnect_count,
    ),
    NiceBidiSensorEntityDescription(
        key="last_command",
        name="Last command",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=lambda coordinator: coordinator.last_command,
    ),
    NiceBidiSensorEntityDescription(
        key="last_command_latency",
        name="Last command latency",
        device_class=SensorDeviceClass.DURATION,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        native_unit_of_measurement="ms",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: coordinator.last_command_latency_ms,
    ),
    NiceBidiSensorEntityDescription(
        key="position_calibration_state",
        name="Position calibration state",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:map-marker-check",
        value_fn=lambda coordinator: coordinator.calibration_state,
    ),
    NiceBidiSensorEntityDescription(
        key="last_position_calibration",
        name="Last position calibration",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        value_fn=lambda coordinator: coordinator.calibration_updated_at,
    ),
    NiceBidiSensorEntityDescription(
        key="position_calibration_error",
        name="Position calibration error",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:alert-circle-outline",
        value_fn=lambda coordinator: coordinator.calibration_last_error or "none",
    ),
    NiceBidiSensorEntityDescription(
        key="position_calibration_quality",
        name="Position calibration quality",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:chart-timeline-variant",
        value_fn=lambda coordinator: coordinator.calibration_quality,
    ),
    NiceBidiSensorEntityDescription(
        key="position_calibration_report",
        name="Position calibration report",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:file-chart-outline",
        value_fn=lambda coordinator: coordinator.calibration_report_summary,
        extra_attributes_fn=lambda coordinator: (
            coordinator.calibration_report_attributes
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="gate_position",
        name="Gate position",
        icon="mdi:gate",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: coordinator.display_position,
    ),
    NiceBidiSensorEntityDescription(
        key="current_encoder_position",
        name="Current encoder position",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).current_position if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="closed_encoder_position",
        name="Closed encoder position",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).closed_position if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="open_encoder_position",
        name="Open encoder position",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).open_position if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="max_open_encoder_position",
        name="Max open encoder position",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).max_open_position if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="partial_open_1_position",
        name="Partial open 1 position",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).partial_open_1_position
            if _status(coordinator)
            else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="partial_open_2_position",
        name="Partial open 2 position",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).partial_open_2_position
            if _status(coordinator)
            else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="partial_open_3_position",
        name="Partial open 3 position",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).partial_open_3_position
            if _status(coordinator)
            else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="opening_speed",
        name="Opening speed",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:speedometer",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).opening_speed if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="closing_speed",
        name="Closing speed",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:speedometer",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).closing_speed if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="opening_force",
        name="Opening force",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:arm-flex",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).opening_force if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="closing_force",
        name="Closing force",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:arm-flex",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).closing_force if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="pause_time",
        name="Pause time",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:timer-pause-outline",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).pause_time if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="opening_slowdown_position",
        name="Opening slowdown position",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:ray-end-arrow",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=partial(_status_field, "opening_slowdown_position"),
    ),
    NiceBidiSensorEntityDescription(
        key="closing_slowdown_position",
        name="Closing slowdown position",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:ray-start-arrow",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=partial(_status_field, "closing_slowdown_position"),
    ),
    NiceBidiSensorEntityDescription(
        key="opening_slowdown_speed",
        name="Opening slowdown speed",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:speedometer-slow",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=partial(_status_field, "opening_slowdown_speed"),
    ),
    NiceBidiSensorEntityDescription(
        key="closing_slowdown_speed",
        name="Closing slowdown speed",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:speedometer-slow",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=partial(_status_field, "closing_slowdown_speed"),
    ),
    NiceBidiSensorEntityDescription(
        key="courtesy_light_time",
        name="Courtesy light time",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:lightbulb-on-outline",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=partial(_status_field, "courtesy_light_time"),
    ),
    NiceBidiSensorEntityDescription(
        key="standby_time",
        name="Standby time",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:power-sleep",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=partial(_status_field, "standby_time"),
    ),
    NiceBidiSensorEntityDescription(
        key="pre_flash_open_time",
        name="Pre-flash time before opening",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:alarm-light-outline",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=partial(_status_field, "pre_flash_open_time"),
    ),
    NiceBidiSensorEntityDescription(
        key="pre_flash_close_time",
        name="Pre-flash time before closing",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:alarm-light-outline",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=partial(_status_field, "pre_flash_close_time"),
    ),
    NiceBidiSensorEntityDescription(
        key="output_1_function",
        name="Output 1 function",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:export",
        value_fn=partial(_status_field, "output_1_function"),
    ),
    NiceBidiSensorEntityDescription(
        key="output_2_function",
        name="Output 2 function",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:export",
        value_fn=partial(_status_field, "output_2_function"),
    ),
    NiceBidiSensorEntityDescription(
        key="step_step_mode",
        name="Step-by-step mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "step_step_mode"),
    ),
    NiceBidiSensorEntityDescription(
        key="standby_mode",
        name="Standby mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:power-sleep",
        value_fn=partial(_status_field, "standby_mode"),
    ),
    NiceBidiSensorEntityDescription(
        key="maintenance_mode",
        name="Maintenance management",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:wrench-cog",
        value_fn=partial(_status_field, "maintenance_mode"),
    ),
    NiceBidiSensorEntityDescription(
        key="input_1_function",
        name="Input 1 function",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:import",
        value_fn=partial(_status_field, "input_1_function"),
    ),
    NiceBidiSensorEntityDescription(
        key="input_2_function",
        name="Input 2 function",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:import",
        value_fn=partial(_status_field, "input_2_function"),
    ),
    NiceBidiSensorEntityDescription(
        key="input_3_function",
        name="Input 3 function",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:import",
        value_fn=partial(_status_field, "input_3_function"),
    ),
    NiceBidiSensorEntityDescription(
        key="input_4_function",
        name="Input 4 function",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:import",
        value_fn=partial(_status_field, "input_4_function"),
    ),
    NiceBidiSensorEntityDescription(
        key="partial_open_mode",
        name="Partial open command mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "partial_open_mode"),
    ),
    NiceBidiSensorEntityDescription(
        key="open_mode",
        name="Open command mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "open_mode"),
    ),
    NiceBidiSensorEntityDescription(
        key="close_mode",
        name="Close command mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "close_mode"),
    ),
    NiceBidiSensorEntityDescription(
        key="stop_mode",
        name="Stop command mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "stop_mode"),
    ),
    NiceBidiSensorEntityDescription(
        key="photo_closing_reaction",
        name="Photo reaction while closing",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "photo_closing_reaction"),
    ),
    NiceBidiSensorEntityDescription(
        key="photo_opening_reaction",
        name="Photo reaction while opening",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "photo_opening_reaction"),
    ),
    NiceBidiSensorEntityDescription(
        key="photo_3_reaction",
        name="Photo 3 reaction",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "photo_3_reaction"),
    ),
    NiceBidiSensorEntityDescription(
        key="alt_opening_reaction",
        name="Alt reaction while opening",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "alt_opening_reaction"),
    ),
    NiceBidiSensorEntityDescription(
        key="alt_closing_reaction",
        name="Alt reaction while closing",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "alt_closing_reaction"),
    ),
    NiceBidiSensorEntityDescription(
        key="obstacle_opening_reaction",
        name="Obstacle reaction while opening",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "obstacle_opening_reaction"),
    ),
    NiceBidiSensorEntityDescription(
        key="obstacle_closing_reaction",
        name="Obstacle reaction while closing",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gesture-tap-button",
        value_fn=partial(_status_field, "obstacle_closing_reaction"),
    ),
    NiceBidiSensorEntityDescription(
        key="electric_lock_time",
        name="Electric lock time",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:timer-outline",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_display_precision=1,
        value_fn=partial(_scaled_field, "electric_lock_time", "04/5A"),
    ),
    NiceBidiSensorEntityDescription(
        key="suction_cup_time",
        name="Suction cup time",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:timer-outline",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_display_precision=1,
        value_fn=partial(_scaled_field, "suction_cup_time", "04/5C"),
    ),
    NiceBidiSensorEntityDescription(
        key="starting_torque_time",
        name="Starting torque time",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:timer-outline",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_display_precision=1,
        value_fn=partial(_scaled_field, "starting_torque_time", "04/91"),
    ),
    NiceBidiSensorEntityDescription(
        key="controller_configuration",
        name="Controller configuration",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:chip",
        value_fn=lambda coordinator: coordinator.controller_configuration,
    ),
    NiceBidiSensorEntityDescription(
        key="transformation_ratio",
        name="Transformation ratio",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:cog-transfer",
        value_fn=partial(_status_field, "transformation_ratio"),
    ),
    NiceBidiSensorEntityDescription(
        key="min_closing_position",
        name="Minimum closing encoder position",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:ray-start",
        value_fn=partial(_status_field, "min_closing_position"),
    ),
    NiceBidiSensorEntityDescription(
        key="maintenance_threshold",
        name="Maintenance threshold",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:wrench-clock",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).maintenance_threshold if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="maintenance_count",
        name="Maintenance count",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:wrench",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda coordinator: (
            _status(coordinator).maintenance_count if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="total_maneuver_count",
        name="Total maneuver count",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda coordinator: (
            _status(coordinator).total_maneuver_count if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="motor_temperature",
        name="Motor temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).motor_temperature if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="interface_clock_offset",
        name="Interface clock offset",
        device_class=SensorDeviceClass.DURATION,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:clock-alert-outline",
        value_fn=_interface_clock_offset,
        extra_attributes_fn=_interface_clock_attributes,
    ),
    NiceBidiSensorEntityDescription(
        key="interface_event_counter",
        name="Interface event counter",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        value_fn=partial(_nhk_counter, "NHK/InterfaceLastEvent"),
    ),
    NiceBidiSensorEntityDescription(
        key="device_event_counter",
        name="Device event counter",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        value_fn=partial(_nhk_counter, "NHK/DeviceLastEvent"),
    ),
    NiceBidiSensorEntityDescription(
        key="service_voltage",
        name="Service voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: (
            _status(coordinator).service_voltage if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="diagnostics_io_byte",
        name="Diagnostics I/O byte",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:code-brackets",
        value_fn=lambda coordinator: (
            _hex_byte(_status(coordinator).diagnostics_io_byte)
            if _status(coordinator)
            else None
        ),
        extra_attributes_fn=lambda coordinator: _decoded_register(
            coordinator, "04/D1", decode_io_diagnostic
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="bluebus_devices",
        name="BlueBus device faults",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:lan-check",
        value_fn=_bluebus_fault_count,
        extra_attributes_fn=lambda coordinator: (
            dict(_status(coordinator).bluebus_devices or {})
            if _status(coordinator)
            else {}
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="bluebus_gate_state",
        name="BlueBus gate state",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:gate",
        value_fn=lambda coordinator: _decoded_register(
            coordinator, "04/D0", decode_bluebus_gate
        ).get("state"),
        extra_attributes_fn=lambda coordinator: {
            key: value
            for key, value in _decoded_register(coordinator, "04/D0", decode_bluebus_gate).items()
            if key != "state"
        },
    ),
    NiceBidiSensorEntityDescription(
        key="controller_errors",
        name="Controller errors",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:alert-circle-outline",
        # bit map seen on one ROBUSR10 only
        entity_registry_visible_default=False,
        value_fn=_controller_error_count,
        extra_attributes_fn=lambda coordinator: (
            dict(_status(coordinator).controller_errors or {})
            if _status(coordinator)
            else {}
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="last_maneuvers",
        name="Last 8 maneuvers",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:history",
        value_fn=_last_maneuvers_count,
        extra_attributes_fn=_last_maneuvers_attributes,
        # LOCAL-DIAGNOSTIC(pr55): last_maneuvers stays available when stale; see coordinator.py:_cache_extended_status.
        # a stale log keeps its attributes, so it stays available with no value
        available_fn=lambda coordinator: _last_maneuvers(coordinator) is not None,
    ),
    NiceBidiSensorEntityDescription(
        key="diagnostics_parameters",
        name="Diagnostics parameters",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:code-array",
        value_fn=lambda coordinator: (
            _status(coordinator).diagnostics_parameters
            if _status(coordinator)
            else None
        ),
        extra_attributes_fn=lambda coordinator: _decoded_register(
            coordinator, "04/D2", decode_hardware_diagnostic
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="oxi_product",
        name="OXI product",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:radio-tower",
        value_fn=lambda coordinator: (
            _status(coordinator).oxi_product if _status(coordinator) else None
        ),
        extra_attributes_fn=lambda coordinator: (
            {
                key: value
                for key, value in (
                    ("receiver_type", _status(coordinator).oxi_receiver_type),
                    ("coding_type", _status(coordinator).oxi_coding_type),
                )
                if value is not None
            }
            if _status(coordinator)
            else {}
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="oxi_firmware",
        name="OXI firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:chip",
        value_fn=lambda coordinator: (
            _status(coordinator).oxi_firmware_version if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="oxi_hardware",
        name="OXI hardware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:chip",
        value_fn=lambda coordinator: (
            _status(coordinator).oxi_hardware_version if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="oxi_description",
        name="OXI description",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:information-outline",
        value_fn=lambda coordinator: (
            _status(coordinator).oxi_description if _status(coordinator) else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="interface_firmware",
        name="Interface firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:chip",
        value_fn=lambda coordinator: (
            coordinator.device_info.interface_fw_version
            if coordinator.device_info
            else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="interface_hardware",
        name="Interface hardware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:chip",
        value_fn=lambda coordinator: (
            coordinator.device_info.interface_hw_version
            if coordinator.device_info
            else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="interface_serial",
        name="Interface serial",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:identifier",
        value_fn=lambda coordinator: (
            coordinator.device_info.interface_serial
            if coordinator.device_info
            else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="control_unit_firmware",
        name="Control unit firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:chip",
        value_fn=lambda coordinator: (
            coordinator.device_info.device_fw_version
            if coordinator.device_info
            else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="control_unit_hardware",
        name="Control unit hardware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:chip",
        value_fn=lambda coordinator: (
            coordinator.device_info.device_hw_version
            if coordinator.device_info
            else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="control_unit_serial",
        name="Control unit serial",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:identifier",
        value_fn=lambda coordinator: (
            coordinator.device_info.device_serial if coordinator.device_info else None
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="control_unit_product_detail",
        name="Control unit product detail",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:information-outline",
        value_fn=lambda coordinator: (
            coordinator.device_info.device_product_detail
            if coordinator.device_info
            else None
        ),
    ),
)


ROUTE_SENSORS: tuple[NiceBidiSensorEntityDescription, ...] = (
    NiceBidiSensorEntityDescription(
        key="active_connection_route",
        name="Active connection route",
        protected=False,
        device_class=SensorDeviceClass.ENUM,
        options=[route.value for route in NiceConnectionRoute],
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=True,
        icon="mdi:transit-connection-variant",
        value_fn=lambda coordinator: coordinator.active_connection_route,
    ),
    NiceBidiSensorEntityDescription(
        key="local_connection_state",
        name="Local connection state",
        protected=False,
        device_class=SensorDeviceClass.ENUM,
        options=[state.value for state in NiceRouteState],
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=True,
        icon="mdi:lan-connect",
        value_fn=lambda coordinator: coordinator.local_connection_state,
    ),
    NiceBidiSensorEntityDescription(
        key="cloud_connection_state",
        name="Cloud connection state",
        protected=False,
        device_class=SensorDeviceClass.ENUM,
        options=[state.value for state in NiceRouteState],
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=True,
        icon="mdi:cloud-check-outline",
        value_fn=lambda coordinator: coordinator.cloud_connection_state,
    ),
)


def _event_supported(
    coordinator: NiceBidiDataUpdateCoordinator,
) -> bool | None:
    capabilities = coordinator.capabilities
    return capabilities.local_events if capabilities is not None else None


def _diagnostic_events_supported(
    coordinator: NiceBidiDataUpdateCoordinator,
) -> bool | None:
    capabilities = coordinator.capabilities
    return capabilities.diagnostic_events if capabilities is not None else None


EVENT_SENSORS: tuple[NiceBidiSensorEntityDescription, ...] = (
    NiceBidiSensorEntityDescription(
        key="event_stream_state",
        name="Event stream state",
        protected=False,
        supported_fn=_event_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:access-point-network",
        value_fn=lambda coordinator: coordinator.event_stream_state,
    ),
    NiceBidiSensorEntityDescription(
        key="last_protocol_event",
        name="Last protocol event",
        protected=False,
        supported_fn=_event_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:message-badge-outline",
        value_fn=lambda coordinator: (
            coordinator.latest_event.category.value
            if coordinator.latest_event is not None
            else None
        ),
        extra_attributes_fn=lambda coordinator: (
            coordinator.latest_event.as_event_attributes()
            if coordinator.latest_event is not None
            else {}
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="last_protocol_event_at",
        name="Last protocol event at",
        protected=False,
        supported_fn=_event_supported,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        value_fn=lambda coordinator: coordinator.last_event_at,
    ),
    NiceBidiSensorEntityDescription(
        key="protocol_event_count",
        name="Protocol event count",
        protected=False,
        supported_fn=_event_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:counter",
        value_fn=lambda coordinator: coordinator.protocol_event_count,
    ),
    NiceBidiSensorEntityDescription(
        key="malformed_protocol_event_count",
        name="Malformed protocol event count",
        protected=False,
        supported_fn=_event_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:message-alert-outline",
        value_fn=lambda coordinator: coordinator.malformed_protocol_event_count,
    ),
    NiceBidiSensorEntityDescription(
        key="last_event_cause",
        name="Last event cause code",
        protected=False,
        supported_fn=_diagnostic_events_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:identifier",
        value_fn=lambda coordinator: coordinator.last_event_cause,
    ),
    NiceBidiSensorEntityDescription(
        key="last_state_change_cause",
        name="Last state change cause",
        protected=False,
        supported_fn=_event_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_visible_default=False,
        icon="mdi:help-rhombus-outline",
        value_fn=lambda coordinator: coordinator.last_t4_cause,
        extra_attributes_fn=lambda coordinator: {
            key: value
            for key, value in (
                ("change_state", coordinator.last_t4_change_state),
                ("basic_diagnostic", coordinator.last_t4_basic_diagnostic),
                ("advanced_diagnostic", coordinator.last_t4_advanced_diagnostic),
                ("last_command", coordinator.last_t4_command),
            )
            if value is not None
        },
    ),
    NiceBidiSensorEntityDescription(
        key="basic_diagnostic_code",
        name="Basic diagnostic code",
        protected=False,
        supported_fn=_diagnostic_events_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:code-tags",
        value_fn=lambda coordinator: coordinator.basic_diagnostic_code,
    ),
    NiceBidiSensorEntityDescription(
        key="advanced_diagnostic_code",
        name="Advanced diagnostic code",
        protected=False,
        supported_fn=_diagnostic_events_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:code-brackets",
        value_fn=lambda coordinator: coordinator.advanced_diagnostic_code,
    ),
    NiceBidiSensorEntityDescription(
        key="bluebus_error_status",
        name="BlueBUS error status",
        protected=False,
        supported_fn=_diagnostic_events_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:lan-disconnect",
        value_fn=lambda coordinator: coordinator.bluebus_error_status,
    ),
    NiceBidiSensorEntityDescription(
        key="manoeuvre_average_current",
        name="Manoeuvre average current",
        protected=False,
        supported_fn=_diagnostic_events_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:current-ac",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda coordinator: coordinator.manoeuvre_average_current,
    ),
    NiceBidiSensorEntityDescription(
        key="last_reset_cause",
        name="Last reset cause",
        protected=False,
        supported_fn=_diagnostic_events_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:restart-alert",
        value_fn=lambda coordinator: coordinator.last_reset_cause,
        extra_attributes_fn=lambda coordinator: (
            {"device_class_code": coordinator.last_reset_device_class}
            if coordinator.last_reset_device_class is not None
            else {}
        ),
    ),
    NiceBidiSensorEntityDescription(
        key="event_battery_level",
        name="Event battery level code",
        protected=False,
        supported_fn=_diagnostic_events_supported,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:battery-alert-variant-outline",
        value_fn=lambda coordinator: coordinator.event_battery_level,
        extra_attributes_fn=lambda coordinator: (
            {"device_type": coordinator.event_battery_device_type}
            if coordinator.event_battery_device_type is not None
            else {}
        ),
    ),
)

ADMINISTRATION_SENSORS: tuple[NiceBidiSensorEntityDescription, ...] = (
    NiceBidiSensorEntityDescription(
        key="interface_log_events",
        name="Interface log events",
        protected=False,
        supported_fn=partial(
            _administration_supported,
            capability="logs",
        ),
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:text-box-search-outline",
        value_fn=lambda coordinator: (
            coordinator.interface_log_snapshot.count
            if coordinator.interface_log_snapshot is not None
            else None
        ),
        extra_attributes_fn=_log_attributes,
    ),
    NiceBidiSensorEntityDescription(
        key="access_groups",
        name="Access groups",
        protected=False,
        supported_fn=partial(
            _administration_supported,
            capability="groups",
        ),
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:account-group-outline",
        value_fn=lambda coordinator: (
            coordinator.access_group_snapshot.count
            if coordinator.access_group_snapshot is not None
            else None
        ),
        extra_attributes_fn=_group_attributes,
    ),
    NiceBidiSensorEntityDescription(
        key="last_administration_operation",
        name="Last administration operation",
        protected=False,
        supported_fn=lambda coordinator: any(
            _administration_supported(coordinator, capability)
            for capability in (
                "logs",
                "groups",
                "interface_name_write",
                "time_sync",
                "reboot",
            )
        ),
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        entity_registry_visible_default=False,
        icon="mdi:shield-check-outline",
        value_fn=lambda coordinator: (
            coordinator.last_administration_operation.action
            if coordinator.last_administration_operation is not None
            else None
        ),
        extra_attributes_fn=_administration_operation_attributes,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensors from a config entry."""
    coordinator = get_coordinator(entry)
    async_add_entities(diagnostic_entities(coordinator, entry))
    async_add_entities(access_entities(coordinator, entry))
    async_add_entities(lifecycle_entities(coordinator, entry))
    async_add_entities(ecosystem_entities(coordinator, entry))
    setup_configuration_sensors(coordinator, entry, async_add_entities)
    async_add_entities(
        build_described_entities(
            coordinator,
            entry,
            (
                *SENSORS,
                *ROUTE_SENSORS,
                *EVENT_SENSORS,
                *ADMINISTRATION_SENSORS,
            ),
            NiceBidiSensor,
        )
    )


class NiceBidiSensor(NiceCoordinatorEntity, SensorEntity):
    """Nice diagnostic sensor."""

    _attr_has_entity_name = True

    entity_description: NiceBidiSensorEntityDescription

    def __init__(
        self,
        coordinator: NiceBidiDataUpdateCoordinator,
        entry: ConfigEntry,
        description: NiceBidiSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(
            coordinator,
            entry,
            platform_domain=SENSOR_DOMAIN,
            unique_id_suffix=description.key,
            name=description.name,
            suggested_id_suffix=description.name,
            description=description,
        )
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Return true if this sensor has a known value."""
        available_fn = self.entity_description.available_fn
        if available_fn is not None:
            return self.coordinator.last_update_success and available_fn(self.coordinator)
        return self.native_value is not None

    @property
    def native_value(self) -> datetime | float | int | str | None:
        """Return the sensor value."""
        return self.entity_description.value_fn(self.coordinator)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra diagnostic attributes."""
        if self.entity_description.extra_attributes_fn is None:
            return None
        return self.entity_description.extra_attributes_fn(self.coordinator)
