"""Diagnostics support for Nice."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .parity import parity_summary, validation_matrix
from .feature_catalog import GAPS
from .diagnostic_profiles import diagnostic_profile
from .const import (
    CONF_CONNECTION_MODE,
    CONF_LEGACY_LOCAL_TLS,
    CONF_SOURCE_ID,
    CONF_TARGET_MAC,
)
from .models.config import ConnectionMode
from .controllers.administration import ADMINISTRATION_HISTORY_LIMIT
from .protocol.t4.enums import EVT_ERROR
from .protocol.t4.replies import DMP_ERRORS
from .protocol.nhk.administration import (
    LOG_EVENTS_PER_SCOPE,
    MAX_ADMINISTRATION_XML_BYTES,
    MAX_GROUPS,
    MAX_GROUP_RULES,
    MAX_LOG_EVENTS,
)
from .redaction import (
    SENSITIVE_CONFIG_KEYS,
    allowed_config_diagnostics,
    bounded_protocol_observations,
    configured_secrets,
    redact_evidence_tree,
    redact_text,
)
from .runtime import get_coordinator
from .transport.relay import (
    RELAY_TLS_CERTIFICATE_VERIFICATION,
    RELAY_TLS_COMPATIBILITY_REASON,
    RELAY_TLS_ENCRYPTED,
    RELAY_TLS_HOSTNAME_VERIFICATION,
)

TO_REDACT = {
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SOURCE_ID,
    CONF_TARGET_MAC,
    CONF_USERNAME,
    "configuration_url",
    "device_serial",
    "interface_serial",
    "serial_number",
    *SENSITIVE_CONFIG_KEYS,
}


def _command_error_name(result) -> str | None:
    if result is None or result.error_code is None:
        return None
    if result.error_layer == "dmp":
        try:
            return DMP_ERRORS.get(int(result.error_code, 16))
        except ValueError:
            return None
    return EVT_ERROR.get(int(result.error_code)) if result.error_code.isdecimal() else None


def _capability_diagnostics(capability) -> dict[str, Any]:
    """Serialize one advertised capability through an explicit allowlist."""
    return {
        "owner": capability.owner,
        "owner_id": capability.owner_id,
        "name": capability.name,
        "path": capability.path,
        "value_type": capability.value_type,
        "permission": capability.permission,
        "values": capability.values,
    }


def _device_info_diagnostics(device_info) -> dict[str, Any] | None:
    """Serialize INFO metadata through an explicit allowlist."""
    if device_info is None:
        return None
    return {
        "interface_hw_version": device_info.interface_hw_version,
        "interface_fw_version": device_info.interface_fw_version,
        "interface_manufacturer": device_info.interface_manufacturer,
        "interface_product": device_info.interface_product,
        "interface_serial": device_info.interface_serial,
        "device_type": device_info.device_type,
        "device_manufacturer": device_info.device_manufacturer,
        "device_product": device_info.device_product,
        "device_description": device_info.device_description,
        "device_hw_version": device_info.device_hw_version,
        "device_fw_version": device_info.device_fw_version,
        "device_serial": device_info.device_serial,
        "device_product_detail": device_info.device_product_detail,
        "interface_name_present": device_info.interface_name is not None,
        "interface_date": device_info.interface_date,
        "interface_date_observed_at": getattr(device_info, "interface_date_observed_at", None),
        "interface_zone": device_info.interface_zone,
        "interface_dst": device_info.interface_dst,
        "interface_commands": device_info.interface_commands,
        "protocol_version": device_info.protocol_version,
        "services": [
            _capability_diagnostics(capability) for capability in device_info.services
        ],
        "properties": [
            _capability_diagnostics(capability) for capability in device_info.properties
        ],
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    if getattr(entry, "runtime_data", None) is None:
        return {
            "entry": async_redact_data(allowed_config_diagnostics(entry.data), TO_REDACT),
            "setup": {"runtime_available": False, "state": str(entry.state)},
            "evidence_gaps": [asdict(gap) for gap in GAPS],
        }
    coordinator = get_coordinator(entry)
    parity_data = await hass.async_add_executor_job(parity_summary)
    matrix_data = await hass.async_add_executor_job(validation_matrix)
    status = coordinator.data
    device_info = coordinator.device_info
    command_result = getattr(coordinator, "last_command_result", None)
    capabilities = getattr(coordinator, "capabilities", None)
    log_snapshot = getattr(coordinator, "interface_log_snapshot", None)
    group_snapshot = getattr(coordinator, "access_group_snapshot", None)
    administration_history = getattr(
        coordinator,
        "administration_history",
        (),
    )
    secrets = configured_secrets(entry.data)
    connection_mode = str(
        entry.data.get(CONF_CONNECTION_MODE, ConnectionMode.LOCAL_ONLY.value)
    )
    relay_configured = connection_mode in {
        ConnectionMode.LOCAL_WITH_CLOUD_FALLBACK.value,
        ConnectionMode.CLOUD_ONLY.value,
    }
    local_configured = connection_mode in {
        ConnectionMode.LOCAL_WITH_CLOUD_FALLBACK.value,
        ConnectionMode.LOCAL_ONLY.value,
    }
    legacy_local_tls_enabled = bool(
        entry.data.get(CONF_LEGACY_LOCAL_TLS, False)
    )

    diagnostics: dict[str, Any] = {
        "entry": allowed_config_diagnostics(entry.data),
        "connection": {
            "state": coordinator.connection_state,
            "active_route": coordinator.active_connection_route,
            "local_state": coordinator.local_connection_state,
            "cloud_state": coordinator.cloud_connection_state,
            "relay_tls": {
                "configured": relay_configured,
                "encrypted": RELAY_TLS_ENCRYPTED if relay_configured else False,
                "certificate_verification": (
                    RELAY_TLS_CERTIFICATE_VERIFICATION if relay_configured else None
                ),
                "hostname_verification": (
                    RELAY_TLS_HOSTNAME_VERIFICATION if relay_configured else None
                ),
                "compatibility_reason": (
                    RELAY_TLS_COMPATIBILITY_REASON if relay_configured else None
                ),
            },
            "local_tls": {
                "configured": local_configured,
                "legacy_compatibility_enabled": (
                    legacy_local_tls_enabled if local_configured else False
                ),
                "legacy_compatibility_active": getattr(
                    coordinator.client,
                    "local_tls_legacy_active",
                    False,
                ),
                "cipher_security_level": getattr(
                    coordinator.client,
                    "local_tls_cipher_security_level",
                    None,
                ),
            },
            "status_polling_supported": coordinator.status_polling_supported,
            "last_error": redact_text(coordinator.last_error, secrets),
            "last_successful_update": (
                coordinator.last_successful_update.isoformat()
                if coordinator.last_successful_update
                else None
            ),
            "reconnect_count": coordinator.client.reconnect_count,
            "selected_route": getattr(
                coordinator.client,
                "selected_route",
                coordinator.active_connection_route,
            ),
            "local_failure_count": getattr(
                coordinator.client,
                "local_failure_count",
                0,
            ),
            "local_recovery_success_count": getattr(
                coordinator.client,
                "local_recovery_success_count",
                0,
            ),
            "local_probe_interval_seconds": getattr(
                coordinator.client,
                "local_probe_interval_seconds",
                None,
            ),
        },
        "motor_control": coordinator.motor_control.report() if hasattr(coordinator, "motor_control") else {},
        "command": {
            "last_command": coordinator.last_command,
            "last_command_latency_ms": coordinator.last_command_latency_ms,
            "acknowledgement": (
                command_result.acknowledgement if command_result is not None else None
            ),
            "error_code": (
                command_result.error_code if command_result is not None else None
            ),
            "error_layer": command_result.error_layer if command_result is not None else None,
            "verification": command_result.verification if command_result is not None else None,
            "details": dict(command_result.details) if command_result is not None else {},
            "error_name": _command_error_name(command_result),
        },
        "event_stream": {
            "state": coordinator.event_stream_state,
            "error": coordinator.event_stream_error,
            "last_event_at": (
                coordinator.last_event_at.isoformat()
                if coordinator.last_event_at is not None
                else None
            ),
            "event_count": coordinator.protocol_event_count,
            "malformed_event_count": coordinator.malformed_protocol_event_count,
            "diagnostic_reports": coordinator.event_controller.diagnostic_reports.diagnostics(),
            # LOCAL-DIAGNOSTIC(pr55): abnormal-stop counter; see controllers/events.py:_check_abnormal_stop.
            "abnormal_stop_count": coordinator.abnormal_stop_count,
            "controller_limits_changed": coordinator.controller_limits_changed,
            # LOCAL-DIAGNOSTIC(pr55): last abnormal-stop data; see controllers/events.py:_check_abnormal_stop.
            "last_abnormal_stop": coordinator.last_abnormal_stop,
            "controller_event_history": [
                row.as_dict() for row in coordinator.controller_event_history
            ],
            "controller_event_history_error": redact_text(
                coordinator.controller_event_history_error, secrets
            ),
            "history_limit": coordinator.event_history.maxlen,
            "history": [event.as_diagnostics() for event in coordinator.event_history],
        },
        # filled only while debug logging is on: motor load and inputs sampled during the last moves
        "motion_traces": list(coordinator.motion_trace.traces),
        "parameters": coordinator.parameters.diagnostics(),
        "status": {
            "movement_speed_profile": coordinator.movement_speed_profile,
            "state": status.state if status else None,
            "position": status.position if status else None,
            "current_position": status.current_position if status else None,
            "closed_position": status.closed_position if status else None,
            "open_position": status.open_position if status else None,
            "display_position": coordinator.display_position,
            "display_position_estimated": coordinator.display_position_estimated,
            "position_reporting_observed": coordinator.position_reporting_observed,
            "state_source": coordinator.state_source,
            "position_source": coordinator.position_source,
            "position_confidence": coordinator.position_confidence,
            "position_simulation_action": coordinator.position_simulation_action,
            "position_simulation_speed_percent_per_second": (
                coordinator.position_simulation_speed_percent_per_second
            ),
            "observed_position_speed_percent_per_second": (
                coordinator.observed_position_speed_percent_per_second
            ),
            "is_moving": status.is_moving if status else None,
            "rejected_t4_actions": coordinator.rejected_t4_actions,
            "protocol_observations": (
                bounded_protocol_observations(status.registers) if status else {}
            ),
            "bus_t4": {
                "max_open_position": status.max_open_position if status else None,
                "partial_open_1_position": status.partial_open_1_position
                if status
                else None,
                "partial_open_2_position": status.partial_open_2_position
                if status
                else None,
                "partial_open_3_position": status.partial_open_3_position
                if status
                else None,
                "opening_speed": status.opening_speed if status else None,
                "closing_speed": status.closing_speed if status else None,
                "opening_force": status.opening_force if status else None,
                "closing_force": status.closing_force if status else None,
                "pause_time": status.pause_time if status else None,
                "maintenance_threshold": status.maintenance_threshold
                if status
                else None,
                "maintenance_count": status.maintenance_count if status else None,
                "total_maneuver_count": status.total_maneuver_count if status else None,
                "input_1": status.input_1 if status else None,
                "input_2": status.input_2 if status else None,
                "input_3": status.input_3 if status else None,
                "input_4": status.input_4 if status else None,
                "input_1_function": status.input_1_function if status else None,
                "input_2_function": status.input_2_function if status else None,
                "input_3_function": status.input_3_function if status else None,
                "input_4_function": status.input_4_function if status else None,
                "auto_close": status.auto_close if status else None,
                "photo_close": status.photo_close if status else None,
                "always_close": status.always_close if status else None,
                "standby": status.standby if status else None,
                "pre_flash": status.pre_flash if status else None,
                "key_lock": status.key_lock if status else None,
                "limit_closed": status.limit_closed if status else None,
                "limit_open": status.limit_open if status else None,
                "obstacle": status.obstacle if status else None,
                "diagnostics_io_byte": status.diagnostics_io_byte if status else None,
                "bluebus_devices": status.bluebus_devices if status else None,
                "last_maneuvers": (
                    list(status.last_maneuvers)
                    if status and status.last_maneuvers is not None
                    else None
                ),
                "diagnostics_parameters": status.diagnostics_parameters
                if status
                else None,
                "oxi_detected": status.oxi_detected if status else None,
                "oxi_product": status.oxi_product if status else None,
                "oxi_hardware_version": status.oxi_hardware_version if status else None,
                "oxi_firmware_version": status.oxi_firmware_version if status else None,
                "oxi_description": status.oxi_description if status else None,
                "oxi_receiver_type": status.oxi_receiver_type if status else None,
                "oxi_coding_type": status.oxi_coding_type if status else None,
            },
        },
        "device_info": _device_info_diagnostics(device_info),
        "capabilities": (
            {
                "family": capabilities.family,
                "profile_key": capabilities.profile_key,
                "device_id": capabilities.device_id,
                "high_level_actions": capabilities.high_level_actions,
                "readable_status": capabilities.readable_status,
                "obstruction": capabilities.obstruction,
                # LOCAL-DIAGNOSTIC(pr55): obstacle seed outcome; see coordinator.py:_set_obstacle_seed.
                "nhk_obstacle_seed": getattr(coordinator, "nhk_obstacle_seed", None),
                "t4_allowed_advertised": (capabilities.t4_allowed.advertised),
                "t4_action_route": "nhk_t4action" if getattr(coordinator, "t4_actions_via_nhk", False) else "dep",
                "t4_allowed_valid": capabilities.t4_allowed_valid,
                "t4_allowed_mask": capabilities.t4_allowed_mask,
                "supported_t4_action_codes": (
                    sorted(capabilities.supported_t4_action_codes)
                    if capabilities.supported_t4_action_codes is not None
                    else None
                ),
                "observed_dmp_registers": sorted(capabilities.observed_dmp_registers),
                "status_sources": sorted(capabilities.status_sources),
                "position_sources": sorted(capabilities.position_sources),
                "local_available": capabilities.local_available,
                "relay_available": capabilities.relay_available,
                "local_events": capabilities.local_events,
                "diagnostic_events": capabilities.diagnostic_events,
                "logs": capabilities.logs,
                "groups": capabilities.groups,
                "tables": capabilities.tables,
                "interface_name_write": capabilities.interface_name_write,
                "time_sync": capabilities.time_sync,
                "reboot": capabilities.reboot,
            }
            if capabilities is not None
            else None
        ),
        "parity_closure": parity_data,
        "validation_matrix": matrix_data,
        "ecosystem": coordinator.ecosystem.diagnostics() if hasattr(coordinator, "ecosystem") else {},
        "installer_lifecycle": coordinator.lifecycle.diagnostics() if hasattr(coordinator, "lifecycle") else {},
        "access": coordinator.access.diagnostics() if hasattr(coordinator, "access") else {},
        "session_authentication": coordinator.client.session_diagnostics if hasattr(coordinator.client, "session_diagnostics") else {},
        "diagnostic_profile": diagnostic_profile(device_info),
        "diagnostic_screens": coordinator.diagnostic_runtime.report() if hasattr(coordinator, "diagnostic_runtime") else {},
        "incident_timeline": coordinator.incidents.export() if hasattr(coordinator, "incidents") else {},
        "controller_configuration": coordinator.configuration.report() if hasattr(coordinator, "configuration") else {},
        "receiver": coordinator.receiver.report(include_memory=True) if hasattr(coordinator, "receiver") else {},
        "controller_menu": coordinator.controller_menu.report(include_records=True) if hasattr(coordinator, "controller_menu") else {},
        "feature_report": getattr(coordinator, "capability_report", {}),
        "evidence_gaps": [asdict(gap) for gap in GAPS],
        "observations": coordinator.observations.diagnostics(),
        "runtime": {
            "pending_tasks": coordinator.tasks.pending,
            "scheduler": coordinator.client.scheduler_diagnostics if hasattr(coordinator.client, "scheduler_diagnostics") else None,
        },
        "calibration": {
            "state": coordinator.calibration_state,
            "quality": coordinator.calibration_quality,
            "updated_at": coordinator.calibration_updated_at.isoformat()
            if coordinator.calibration_updated_at
            else None,
            "last_error": coordinator.calibration_last_error,
            "cancel_reason": coordinator.calibration_cancel_reason,
            "cancel_stop_requested": coordinator.calibration_cancel_stop_requested,
            "cancel_stop_sent": coordinator.calibration_cancel_stop_sent,
            "summary": coordinator.calibration_report_summary,
        },
        "administration": {
            "capability_basis": (
                "inferred_from_shared_wifi_product_family"
                if capabilities is not None
                and any(
                    value is True
                    for value in (
                        capabilities.logs,
                        capabilities.groups,
                        capabilities.interface_name_write,
                        capabilities.time_sync,
                        capabilities.reboot,
                    )
                )
                else "not_identified"
            ),
            "mutation_blocked_while_moving": True,
            "currently_moving": bool(status and status.is_moving),
            "writes_replayed_after_ambiguous_failure": False,
            "name_round_trip_verification": True,
            "clock_round_trip_verification": True,
            "group_mutation_exposed": False,
            "limits": {
                "events_per_scope_requested": LOG_EVENTS_PER_SCOPE,
                "maximum_events_retained": MAX_LOG_EVENTS,
                "maximum_groups_retained": MAX_GROUPS,
                "maximum_rules_counted_per_owner": MAX_GROUP_RULES,
                "maximum_administration_response_bytes": (
                    MAX_ADMINISTRATION_XML_BYTES
                ),
                "operation_history": getattr(
                    administration_history,
                    "maxlen",
                    ADMINISTRATION_HISTORY_LIMIT,
                ),
            },
            "logs": (
                {
                    "retrieved_at": (
                        log_snapshot.retrieved_at.isoformat()
                        if log_snapshot.retrieved_at is not None
                        else None
                    ),
                    "retained_count": log_snapshot.count,
                    "events": [
                        event.as_dict() for event in log_snapshot.events
                    ],
                }
                if log_snapshot is not None
                else None
            ),
            "groups": (
                {
                    "retrieved_at": (
                        group_snapshot.retrieved_at.isoformat()
                        if group_snapshot.retrieved_at is not None
                        else None
                    ),
                    "retained_count": group_snapshot.count,
                    "summaries": [
                        group.as_dict() for group in group_snapshot.groups
                    ],
                }
                if group_snapshot is not None
                else None
            ),
            "operation_history": [
                operation.as_diagnostics()
                for operation in administration_history
            ],
        },
    }
    return async_redact_data(redact_evidence_tree(diagnostics, secrets), TO_REDACT)
