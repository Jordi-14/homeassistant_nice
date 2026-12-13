"""Typed controller metadata, observations and reviewed write policies.

Wire formats remain protocol-specific. This repository contains no Home Assistant
or network code. Motor identities require the explicit app semantic allowlist.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from dataclasses import replace
from datetime import UTC, datetime
from enum import StrEnum
from fractions import Fraction
import math
from threading import RLock
import time

from .errors import NiceParameterError
from .permission_context import DISPLAY_PERMISSION_MAX_AGE, WRITE_PERMISSION_MAX_AGE
from .models.device import NiceDeviceInfo
from .models.profiles import normalized_device_identity
from .protocol.t4.menu import MenuPermission
from .protocol.t4.info import DmpInfo, scaled_value
from .protocol.t4.settings import SETTINGS_BY_REGISTER, TYPED_SETTINGS_BY_REGISTER, DmpSetting
from .protocol.t4.motors import MAX_MOTOR_ELEMENTS, MOTOR_SETTINGS
from .protocol.t4.values import ParameterCodec
from .protocol.t4.coordinates import interpret_coordinates, scalar_coordinate_metadata
from .write_policy import dmp_write_block_reason


class SupportState(StrEnum):
    UNKNOWN = "unknown"
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    INVALID = "invalid"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class ParameterAddress:
    device_id: int
    group: int
    parameter: int
    address: int = 0
    endpoint: int = 3
    index: int | None = None

    def __post_init__(self) -> None:
        if self.device_id < 1 or any(
            not 0 <= x <= 255
            for x in (self.address, self.endpoint, self.group, self.parameter)
        ):
            raise ValueError("Invalid parameter target")
        if self.index is not None and self.index < 0:
            raise ValueError("Invalid parameter index")

    @property
    def key(self) -> str:
        suffix = f"[{self.index}]" if self.index is not None else ""
        return f"{self.device_id}:{self.address:02X}.{self.endpoint:02X}/{self.group:02X}/{self.parameter:02X}{suffix}"


@dataclass(frozen=True, slots=True)
class ParameterObservation:
    raw: bytes | None
    raw_value: int | str | None
    value: int | float | str | None
    source: str
    observed_at: datetime
    monotonic: float


@dataclass(slots=True)
class ParameterRecord:
    metadata: DmpInfo | None = None
    raw_info: bytes | None = None
    support: dict[str, SupportState] = field(
        default_factory=lambda: {
            "info": SupportState.UNKNOWN,
            "get": SupportState.UNKNOWN,
            "set": SupportState.UNKNOWN,
        }
    )
    observation: ParameterObservation | None = None
    last_error: str | None = None
    indexed_observed: bool = False


@dataclass(frozen=True, slots=True)
class PreparedParameterWrite:
    setting: DmpSetting
    value: int | str
    payload: bytes
    byte_order: str = "big"
    address: ParameterAddress | None = None
    metadata: DmpInfo | None = None


class ParameterRepository:
    """Per-entry parameter identity, metadata and independently tracked operations."""

    def __init__(self, device_id: int = 1) -> None:
        self.device_id = device_id
        self._records: dict[ParameterAddress, ParameterRecord] = {}
        self._menu_permissions: dict[ParameterAddress, MenuPermission] = {}
        self._menu_generation = 0
        self._lock = RLock()
        self._position_ratio = None
        # Stable compatibility views while the HA adapters are migrated.
        self.setting_info: dict[str, DmpInfo] = {}
        self.register_info: dict[str, DmpInfo] = {}

    def address(
        self, group: int, parameter: int, *, target=(0, 3), index=None
    ) -> ParameterAddress:
        return ParameterAddress(self.device_id, group, parameter, *target, index)

    def metadata(self, setting: DmpSetting) -> DmpInfo | None:
        return self.setting_info.get(setting.key) or self.info_for(
            self.address(setting.group, setting.parameter)
        )

    def support_for(self, address: ParameterAddress, operation: str) -> SupportState:
        """Expose operation support without leaking mutable repository records."""
        self._check_scope(address)
        if operation not in {"info", "get", "set"}:
            raise ValueError("Unknown parameter operation")
        with self._lock:
            record = self._records.get(address)
            return record.support[operation] if record else SupportState.UNKNOWN

    def observation_for(self, address: ParameterAddress) -> ParameterObservation | None:
        self._check_scope(address)
        with self._lock:
            record = self._records.get(address)
            return record.observation if record else None

    def _check_scope(self, address: ParameterAddress) -> None:
        if address.device_id != self.device_id:
            raise ValueError("Parameter belongs to a different device")

    def info_for(self, address: ParameterAddress) -> DmpInfo | None:
        with self._lock:
            record = self._records.get(replace(address, index=None))
            return record.metadata if record else None

    def record_info(
        self,
        address: ParameterAddress,
        info: DmpInfo | None,
        *,
        raw: bytes | None = None,
        state: SupportState | None = None,
    ) -> None:
        self._check_scope(address)
        with self._lock:
            record = self._records.setdefault(address, ParameterRecord())
            record.metadata, record.raw_info = (
                info,
                raw if raw is not None else (info.raw if info else None),
            )
            record.indexed_observed |= bool(info and info.indexed) or bool(
                raw and len(raw) >= 4 and raw[3] & 0x80
            )
            record.support["info"] = state or (
                SupportState.SUPPORTED if info else SupportState.UNAVAILABLE
            )
            if address.address == 0 and address.endpoint == 3 and address.index is None:
                setting = SETTINGS_BY_REGISTER.get((address.group, address.parameter))
                store = self.setting_info if setting else self.register_info
                key = (
                    setting.key
                    if setting
                    else f"{address.group:02X}/{address.parameter:02X}"
                )
                if info is None:
                    store.pop(key, None)
                else:
                    store[key] = info
            if record.observation is not None:
                old = record.observation
                raw_value, value = self._decode(address, old.raw, info)
                record.observation = ParameterObservation(
                    old.raw,
                    raw_value,
                    value,
                    old.source,
                    old.observed_at,
                    old.monotonic,
                )

    def record_support(
        self,
        address: ParameterAddress,
        operation: str,
        state: SupportState,
        *,
        error: str | None = None,
    ) -> None:
        self._check_scope(address)
        if operation not in {"info", "get", "set"}:
            raise ValueError("Unknown parameter operation")
        with self._lock:
            record = self._records.setdefault(address, ParameterRecord())
            record.support[operation] = state
            record.last_error = error

    def support_state(self, address: ParameterAddress, operation: str) -> SupportState:
        with self._lock:
            record = self._records.get(address)
            return record.support[operation] if record else SupportState.UNKNOWN

    def observe(
        self, address: ParameterAddress, raw: bytes | None, *, source="dmp_get"
    ) -> ParameterObservation:
        self._check_scope(address)
        with self._lock:
            if (address.address, address.endpoint, address.group, address.parameter, address.index) == (0, 3, 4, 0x10, None):
                self.record_position_ratio(raw)
            record = self._records.setdefault(address, ParameterRecord())
            info = record.metadata
            if info is None and address.index is not None:
                base = self._records.get(replace(address, index=None))
                info = base.metadata if base else None
            setting = SETTINGS_BY_REGISTER.get((address.group, address.parameter))
            if setting and address.address == 0 and address.endpoint == 3:
                info = self.setting_info.get(setting.key, info)
            raw_value, value = self._decode(address, raw, info)
            if (
                setting
                and (address.address, address.endpoint) == (0, 3)
                and setting.kind == "boolean"
                and isinstance(value, (int, bool))
            ):
                value = bool(value)
            observation = ParameterObservation(
                raw, raw_value, value, source, datetime.now(UTC), time.monotonic()
            )
            record.observation = observation
            if raw is not None:
                record.support["get"] = SupportState.SUPPORTED
            return observation

    @staticmethod
    def _decode(address: ParameterAddress, raw: bytes | None, info: DmpInfo | None):
        if not raw:
            return None, None
        data = raw
        if info is None:
            if all(b == 0xFF for b in raw):
                return None, None
            setting = SETTINGS_BY_REGISTER.get((address.group, address.parameter))
            if (
                setting is None
                or (address.address, address.endpoint) != (0, 3)
                or address.index is not None
                or len(data) != setting.size
            ):
                return None, None
        if info is not None:
            if info.indexed:
                if (
                    address.index is None
                    or info.array_size is None
                    or address.index >= info.array_size
                    or len(data) <= info.index_size
                ):
                    return None, None
                if int.from_bytes(data[: info.index_size], "big") != address.index:
                    return None, None
                data = data[info.index_size :]
            return ParameterCodec(info).decode(data)
        value = int.from_bytes(data, info.byte_order if info else "big")
        return value, scaled_value(value, info) if info else value

    def record_menu_permission(self, address: ParameterAddress, permission: MenuPermission) -> None:
        """Record a verified session/menu adapter observation for the exact target."""
        self._check_scope(address)
        if ((address.address, address.endpoint, address.index) != (0, 3, None)
                or permission.device_id != address.device_id
                or permission.binding != (address.group, address.parameter)
                or permission.entry.binding != permission.binding
                or permission.session_generation != self._menu_generation):
            raise NiceParameterError("Menu permission has a different scope or session")
        from .controller_catalog import PARAMETERS_BY_REGISTER
        definition = PARAMETERS_BY_REGISTER.get((address.group, address.parameter))
        if definition is None or definition.app_id != permission.entry.app_id:
            raise NiceParameterError("Menu command identity does not match the reviewed binding")
        with self._lock:
            self._menu_permissions[address] = permission

    @property
    def menu_generation(self) -> int:
        return self._menu_generation

    def invalidate_menu_permissions(self) -> None:
        with self._lock:
            self._menu_generation += 1
            self._menu_permissions.clear()

    def block_reason(
        self, setting: DmpSetting, device: NiceDeviceInfo | None = None, *, for_display=False
    ) -> str | None:
        if reason := dmp_write_block_reason(device, setting.group, setting.parameter):
            return reason
        info = self.metadata(setting)
        if setting.requires_menu_permission:
            permission = self._menu_permissions.get(self.address(setting.group, setting.parameter))
            max_age = DISPLAY_PERMISSION_MAX_AGE if for_display else WRITE_PERMISSION_MAX_AGE
            if permission is None or permission.session_generation != self._menu_generation or not 0 <= time.monotonic() - permission.verified_monotonic <= max_age or permission.can_set() is None:
                return "controller menu permissions are not verified"
            if not permission.can_set():
                return "controller menu denies this write for the current role"
            if info is None:
                return "controller INFO is required for this setting"
        if info is not None:
            if info.indexed:
                return "indexed setting: scalar writes are not supported"
            reason = ParameterCodec(info, transformation_ratio=self.position_ratio()).write_reason
            if reason:
                return "unverified scalar value format: " + reason
            if not info.flags & 0x40 and any(
                x is None for x in (info.minimum, info.maximum, info.step)
            ):
                return "scalar INFO constraints are incomplete"
            try:
                self.limits(setting)
            except NiceParameterError as err:
                return str(err)
        else:
            identity = normalized_device_identity(device)
            if (setting.group, setting.parameter) in {(4, 0x4A), (4, 0x4B)} and any(
                x in identity for x in ("mc824h", "hyke")
            ):
                return "MC824H / HYKE force metadata is missing or invalid"
        with self._lock:
            record = self._records.get(self.address(setting.group, setting.parameter))
            if record and record.indexed_observed:
                return "indexed setting observed; scalar writes remain disabled"
            if record and record.support["set"] is SupportState.UNSUPPORTED:
                return "controller does not support SET for this setting"
            if (
                record
                and record.support["info"] is SupportState.INVALID
                and info is None
            ):
                return "controller INFO is malformed"
        return None

    def limits(
        self, setting: DmpSetting, *, dynamic_max: int | None = None
    ) -> tuple[int, int]:
        low, high = setting.minimum, setting.maximum
        info = self.metadata(setting)
        if info:
            values = info.scalar_options or ()
            if values and all(isinstance(v, int) for v in values):
                low, high = (
                    (min(values), max(values)) if setting.metadata_driven
                    else (max(low, min(values)), min(high, max(values)))
                )
            else:
                if info.minimum is not None:
                    low = info.minimum if setting.metadata_driven else max(low, info.minimum)
                if info.maximum is not None:
                    high = info.maximum if setting.metadata_driven else min(high, info.maximum)
        if dynamic_max is not None:
            high = min(high, dynamic_max)
        if low > high:
            raise NiceParameterError(
                "controller INFO contradicts the reviewed setting range"
            )
        return low, high

    def _position_raw(self, parameter: int, fallback):
        """Use the typed observation when present, preserving unavailable reads."""
        base = self.address(4, parameter)
        info = self.info_for(base)
        if info is not None and info.indexed:
            if info.array_size != 1:
                return None
            address = self.address(4, parameter, index=0)
        else:
            address = base
        observation = self.observation_for(address)
        return observation.raw_value if observation is not None else fallback

    def partial_open_percent(self, parameter: int, status) -> float | None:
        """Compare a partial target in its own units with the opening geometry."""
        fields = {0x21: "partial_open_1_position", 0x22: "partial_open_2_position", 0x23: "partial_open_3_position"}
        if parameter not in fields:
            return None
        raw = self._position_raw(parameter, getattr(status, fields[parameter]))
        opened = self._position_raw(0x18, status.open_position)
        closed = self._position_raw(0x19, status.closed_position)
        metadata = {
            "04/11": self.info_for(self.address(4, parameter)),
            "04/18": self.info_for(self.address(4, 0x18)),
            "04/19": self.info_for(self.address(4, 0x19)),
        }
        if any(metadata.values()):
            metadata = scalar_coordinate_metadata(metadata)
            if metadata is None:
                return None
        else:
            metadata = None
        coordinates = interpret_coordinates((raw, opened, closed), metadata, self.position_ratio())
        if coordinates is None or not 0 <= coordinates.percent <= 100:
            return None
        return coordinates.percent

    def _position_limit_in_setting_units(self, setting: DmpSetting, parameter: int, fallback):
        raw = self._position_raw(parameter, fallback)
        if raw is None:
            return None
        source = self.info_for(self.address(4, parameter))
        target = self.metadata(setting)
        if source is None and target is None:
            if not isinstance(raw, int) or isinstance(raw, bool):
                return None
            return Fraction(raw)
        metadata = scalar_coordinate_metadata({"04/11": source, "04/18": target, "04/19": target})
        if metadata is None:
            return None
        source_codec = ParameterCodec(metadata["04/11"], transformation_ratio=self.position_ratio())
        target_codec = ParameterCodec(metadata["04/18"], transformation_ratio=self.position_ratio())
        if (not source_codec.numeric or source_codec.kind != "number"
                or not target_codec.numeric or target_codec.kind != "number"
                or source_codec.unit != target_codec.unit):
            return None
        try:
            source_codec.validate_observation(raw)
            factor = target_codec.factor
            if factor <= 0:
                return None
            return source_codec.engineering(raw) / factor
        except NiceParameterError:
            return None

    def dynamic_maximum(self, setting: DmpSetting, status) -> int | None:
        """Express a legacy partial editor's physical cap in that editor's raw units."""
        if not setting.dynamic_max_field or status is None:
            return None
        if setting.dynamic_max_field != "max_open_position":
            raise NiceParameterError("Unverified dynamic setting limit")
        candidates = []
        maximum_raw = self._position_raw(0x12, status.max_open_position)
        if maximum_raw is not None:
            candidates.append((0x12, maximum_raw))
        if status.open_position is not None:
            candidates.append((0x18, status.open_position))
        for parameter, fallback in candidates:
            maximum = self._position_limit_in_setting_units(setting, parameter, fallback)
            if maximum is None:
                continue
            # Reverse encoder axes put the larger raw value at the closed end.
            closed = self._position_limit_in_setting_units(setting, 0x19, status.closed_position)
            if closed is not None:
                maximum = max(maximum, closed)
            raw_maximum = math.floor(maximum)
            self.limits(setting, dynamic_max=raw_maximum)
            return raw_maximum
        if candidates:
            raise NiceParameterError("Controller position limit cannot be converted to this setting's units")
        return None

    def position_ratio(self):
        if self._position_ratio is not None:
            return self._position_ratio
        observation = self.observation_for(self.address(4, 0x10))
        value = observation.raw_value if observation else None
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else self._position_ratio

    def record_position_ratio(self, raw):
        self._position_ratio = (int.from_bytes(raw, "big") if raw and 1 <= len(raw) <= 4 and not all(x == 255 for x in raw) else None)
        if self._position_ratio == 0:
            self._position_ratio = None
        return self._position_ratio

    def prepare_write(
        self,
        setting: DmpSetting,
        value: int,
        *,
        device=None,
        dynamic_max: int | None = None,
    ) -> PreparedParameterWrite:
        if setting not in (SETTINGS_BY_REGISTER.get((setting.group, setting.parameter)), TYPED_SETTINGS_BY_REGISTER.get((setting.group, setting.parameter))):
            raise NiceParameterError("setting is not in the reviewed catalog")
        if reason := self.block_reason(setting, device):
            raise NiceParameterError(reason)
        info = self.metadata(setting)
        codec = ParameterCodec(info, transformation_ratio=self.position_ratio()) if info else None
        if isinstance(value, str) and setting.requires_menu_permission and codec and codec.kind == "choice":
            return PreparedParameterWrite(setting, value, codec.encode(value), info.byte_order,
                self.address(setting.group, setting.parameter), info)
        if not isinstance(value, int) or isinstance(value, bool):
            raise NiceParameterError("setting value must be an integer")
        low, high = self.limits(setting, dynamic_max=dynamic_max)
        if not low <= value <= high:
            raise NiceParameterError(f"{setting.key} must be between {low} and {high}")
        info = self.metadata(setting)
        if info and info.scalar_options:
            if value not in info.scalar_options:
                raise NiceParameterError(
                    f"{setting.key} must be one of {list(info.scalar_options)}"
                )
        elif info and info.step:
            anchor = info.minimum if info.minimum is not None else setting.minimum
            if (value - anchor) % info.step:
                raise NiceParameterError(
                    f"{setting.key} must follow step {info.step} from {anchor}"
                )
        size, order = (info.size, info.byte_order) if info else (setting.size, "big")
        try:
            payload = codec.encode(value) if codec and codec.kind == "choice" else value.to_bytes(size, order, signed=bool(info and info.signed))
        except OverflowError as err:
            raise NiceParameterError(
                f"value does not fit the controller's {size}-byte format"
            ) from err
        return PreparedParameterWrite(
            setting,
            value,
            payload,
            order,
            self.address(setting.group, setting.parameter),
            info if setting.requires_menu_permission else None,
        )

    def prepare_native_write(
        self, setting: DmpSetting, value: int | float, *, index=None, **kwargs
    ) -> PreparedParameterWrite:
        """Convert engineering units exactly; existing HA numbers retain their raw API."""
        info = self.metadata(setting)
        if info:
            raw = ParameterCodec(info, transformation_ratio=self.position_ratio()).to_raw(value)
        else:
            try:
                fraction = Fraction(str(value))
            except (ValueError, ZeroDivisionError) as error:
                raise NiceParameterError("value must be finite") from error
            if fraction.denominator != 1:
                raise NiceParameterError("value cannot be represented exactly by the controller")
            raw = int(fraction)
        if index is not None:
            return self.prepare_indexed_write(setting, raw, index)
        return self.prepare_write(setting, raw, **kwargs)

    def prepare_indexed_write(self, setting: DmpSetting, value: int, index: int) -> PreparedParameterWrite:
        """Prepare only app-identified motor parameters with complete fresh evidence."""
        info = self.validate_indexed_write(setting, value, index)
        codec = ParameterCodec(info, transformation_ratio=self.position_ratio())
        try:
            payload = codec.encode(value)
        except OverflowError as error:
            raise NiceParameterError("Motor value does not fit its INFO width") from error
        return PreparedParameterWrite(setting, value, payload, info.byte_order, self.address(setting.group, setting.parameter, index=index), info)

    def validate_indexed_write(self, setting: DmpSetting, value: int, index: int, *, for_display=False) -> DmpInfo:
        """Check a motor control without turning display evidence into a payload."""
        if MOTOR_SETTINGS.get((setting.group, setting.parameter)) != setting:
            raise NiceParameterError("Indexed setting is not in the reviewed motor catalog")
        if isinstance(index, bool) or not isinstance(index, int):
            raise NiceParameterError("Motor index must be an integer")
        info = self.metadata(setting)
        if (info is None or not info.indexed or info.index_size != 1
                or info.array_size is None or not 0 <= index < min(info.array_size, MAX_MOTOR_ELEMENTS)
                or not 1 <= info.array_size <= MAX_MOTOR_ELEMENTS):
            raise NiceParameterError("Complete motor INFO with a native one-byte index is required")
        base = self.address(setting.group, setting.parameter)
        permission = self._menu_permissions.get(base)
        max_age = DISPLAY_PERMISSION_MAX_AGE if for_display else WRITE_PERMISSION_MAX_AGE
        if (permission is None or permission.session_generation != self._menu_generation
                or not 0 <= time.monotonic() - permission.verified_monotonic <= max_age
                or permission.can_set() is not True):
            raise NiceParameterError("Fresh controller menu permission is required for this motor setting")
        # Indexed elements use controller INFO, not the legacy scalar fallback limits.
        codec = ParameterCodec(info, transformation_ratio=self.position_ratio())
        if for_display:
            if reason := codec.write_reason:
                raise NiceParameterError(reason)
            codec.validate_observation(value)
        else:
            codec.validate(value)
        address = self.address(setting.group, setting.parameter, index=index)
        if self.support_for(base, "info") is not SupportState.SUPPORTED:
            raise NiceParameterError("Motor metadata is not currently supported")
        if self.support_for(address, "set") is SupportState.UNSUPPORTED:
            raise NiceParameterError("Controller rejected SET for this motor element")
        return info

    def validate_motor_value(self, info: DmpInfo, value: int) -> None:
        """Reject sentinel/out-of-range peer readings before changing a vector."""
        ParameterCodec(info, transformation_ratio=self.position_ratio()).validate_observation(value)

    def diagnostics(self) -> dict:
        with self._lock:
            result = {}
            for address, record in self._records.items():
                if (address.group, address.parameter) in {
                    (4, 0xFB),
                    (4, 0xB8),
                    (4, 0xBA),
                    (4, 0xBB),
                }:
                    continue
                observation = record.observation
                info = asdict(record.metadata) if record.metadata else None
                if info:
                    info.pop("raw", None)
                    info["signed"] = record.metadata.signed
                    info["function_type"] = record.metadata.function_type
                    info["display_format"] = record.metadata.display_format
                sensitive = record.metadata is not None and ParameterCodec(record.metadata).kind == "secret"
                if sensitive:
                    info = {k: v for k, v in info.items() if k in {"size", "data_format", "function", "flags", "byte_order", "function_type", "display_format"}}
                result[address.key] = {
                    "metadata": info,
                    "raw_info": record.raw_info.hex(" ") if record.raw_info and not sensitive else None,
                    "support": {k: v.value for k, v in record.support.items()},
                    "raw": observation.raw.hex(" ")
                    if observation and observation.raw and not sensitive
                    else None,
                    "value": observation.value if observation and not sensitive else None,
                    "raw_value": observation.raw_value if observation and not sensitive else None,
                    "source": observation.source if observation else None,
                    "observed_at": observation.observed_at.isoformat()
                    if observation
                    else None,
                    "last_error": record.last_error,
                    "indexed_observed": record.indexed_observed,
                    "definition": asdict(
                        SETTINGS_BY_REGISTER[(address.group, address.parameter)]
                    )
                    if (address.address, address.endpoint) == (0, 3)
                    and (address.group, address.parameter) in SETTINGS_BY_REGISTER
                    else None,
                }
            return result
