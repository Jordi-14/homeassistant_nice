"""One typed INFO/value interpreter for observation, HA projection and writes."""

from __future__ import annotations

from fractions import Fraction
import math

from ...errors import NiceParameterError
from .info import DmpInfo
from .info_types import (
    FORMAT_NAMES,
    NUMERIC_FUNCTIONS,
    PROCEDURE_FUNCTIONS,
    SECRET_FUNCTIONS,
    UNITS,
)
from .option_labels import OPTION_LABELS

NUMERIC_FORMATS = frozenset(
    {0, 1, 2, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 26, 27, 28}
)


class ParameterCodec:
    """Interpret wire metadata; Java enum ordinals are never used as opcodes."""

    def __init__(self, info: DmpInfo, *, transformation_ratio=None, names=None):
        self.info = info
        self.transformation_ratio = transformation_ratio
        self.names = {**OPTION_LABELS.get(info.function, {}), **(names or {})}

    @property
    def format_name(self):
        return FORMAT_NAMES.get(self.info.display_format, "unknown")

    @property
    def kind(self):
        info = self.info
        if info.function_type in SECRET_FUNCTIONS or info.display_format == 25:
            return "secret"
        if info.function_type is None or info.display_format is None:
            return "unknown"
        if info.function_type in PROCEDURE_FUNCTIONS or info.display_format == 1007:
            return "procedure"
        if info.scalar_options:
            return "choice"
        if info.function_type == 9 or info.display_format in {3, 24}:
            return "text"
        if info.values is not None or info.display_format in {4, 5, 6, 7, 29}:
            return "structure"
        if info.display_format in NUMERIC_FORMATS:
            return "block" if info.block_size > 1 else "number"
        return "unknown"

    @property
    def readable(self):
        return (
            self.kind not in {"unknown", "secret", "procedure", "structure"}
            and (
                0 <= self.info.size <= 127
                if self.kind == "text" or self.info.string_choices
                else 1 <= self.info.size <= 127
            )
            and (not self.info.indexed or 1 <= self.info.index_size <= 3)
        )

    @property
    def numeric(self):
        return self.kind in {"number", "choice"} and self.info.size <= 8

    @property
    def unit(self):
        return UNITS.get(self.info.display_format) if self.kind == "number" else None

    @property
    def factor(self):
        info = self.info
        if info.display_format == 20 and self.kind != "choice":
            if info.maximum is None or info.maximum <= 0:
                raise NiceParameterError(
                    "Controller percentage maximum is not available"
                )
            return Fraction(100, info.maximum)
        if info.function_type == 11:
            ratio = self.transformation_ratio
            if not isinstance(ratio, int) or isinstance(ratio, bool) or ratio <= 0:
                raise NiceParameterError(
                    "Controller transformation ratio is not available"
                )
            return Fraction(1, ratio)
        if not info.flags & 0x40 and info.flags & 0x30:
            if info.flags & 0x30 == 0x30 or not info.scale:
                raise NiceParameterError("Controller scaling metadata is incomplete")
            return (
                Fraction(1, info.scale) if info.flags & 0x10 else Fraction(info.scale)
            )
        return Fraction(1)

    def engineering(self, raw):
        if not isinstance(raw, int) or isinstance(raw, bool):
            raise NiceParameterError("A numeric controller value is required")
        return Fraction(raw) * self.factor

    def to_raw(self, value):
        if self.kind == "choice":
            self.validate(value)
            return value
        try:
            raw = Fraction(str(value)) / self.factor
        except (ValueError, ZeroDivisionError) as error:
            raise NiceParameterError("Value must be finite") from error
        if raw.denominator != 1:
            # HA number services carry floats. Accept only floating-point
            # roundoff around an exact controller point, not user-value rounding.
            nearest = round(raw)
            tolerance = (
                math.ulp(value) * 4 / abs(float(self.factor))
                if isinstance(value, float)
                else 0
            )
            if tolerance < 0.25 and abs(float(raw - nearest)) <= tolerance:
                raw = Fraction(nearest)
            else:
                raise NiceParameterError(
                    "Value cannot be represented exactly by the controller"
                )
        self.validate(int(raw))
        return int(raw)

    @property
    def options(self):
        info = self.info
        result = []
        for key in info.scalar_options or ():
            if info.string_choices:
                name = str(key) if info.flags & 0x20 else info.string_choices[key]
            else:
                label_code = (
                    info.values[key]
                    if info.values is not None and not info.flags & 0x20
                    else key
                )
                name = self.names.get(
                    label_code,
                    "off"
                    if info.display_format == 19 and label_code == 0
                    else "on"
                    if info.display_format == 19 and label_code == 1
                    else f"code_{label_code}",
                )
            label = (
                str(name)
                if info.string_choices
                else str(name).replace("_", " ").capitalize()
            )
            result.append((f"{key}: {label}" if isinstance(key, int) else label, key))
        return tuple(result)

    @property
    def write_reason(self):
        info = self.info
        if info.function_type not in NUMERIC_FUNCTIONS or self.kind not in {
            "number",
            "choice",
        }:
            return "This controller type is read-only or requires a separate procedure"
        if self.kind == "choice" and info.string_choices and 0 <= info.size <= 127:
            return None
        if not 1 <= info.size <= 8 or info.byte_order not in {"big", "little"}:
            return "Controller value width/order is not supported"
        if self.kind == "choice":
            return (
                None if info.scalar_options else "Controller option list is incomplete"
            )
        if (
            info.minimum is None
            or info.maximum is None
            or info.step is None
            or info.step <= 0
            or info.minimum > info.maximum
        ):
            return "Controller INFO constraints are incomplete"
        try:
            _ = self.factor
        except NiceParameterError as error:
            return str(error)
        return None

    def validate_observation(self, value):
        """Validate a reported scalar without imposing the editor's increment.

        Position capture in Pro saves the actual encoder value, which need not
        lie on the input widget's step lattice. A peer readback is not a new edit.
        """
        info = self.info
        if not self.readable or self.kind not in {"number", "choice"}:
            raise NiceParameterError("Controller value has no supported scalar interpretation")
        if info.byte_order not in {"big", "little"}:
            raise NiceParameterError("Controller value byte order is not supported")
        if self.kind == "choice":
            if isinstance(value, bool) or value not in info.scalar_options:
                raise NiceParameterError("Value is not one of the controller's options")
            if isinstance(value, str):
                encoded = value.encode("utf-8")
                if len(encoded) > 255:
                    raise NiceParameterError("Controller text option is too long")
                # GET may carry a zero-terminated empty choice. That is valid
                # observed state even though a new SET needs a nonempty payload.
                encoded = encoded or b"\0"
            else:
                if not self.numeric or not isinstance(value, int):
                    raise NiceParameterError("Controller choice must be a supported scalar")
                try:
                    encoded = value.to_bytes(info.size, info.byte_order)
                except OverflowError as error:
                    raise NiceParameterError("Value does not fit the controller's width") from error
        else:
            if not self.numeric or not isinstance(value, int) or isinstance(value, bool):
                raise NiceParameterError("Controller value must be an integer")
            if (
                info.minimum is not None and info.maximum is not None and info.minimum > info.maximum
                or info.minimum is not None and value < info.minimum
                or info.maximum is not None and value > info.maximum
            ):
                raise NiceParameterError("Value is outside the controller's range")
            try:
                encoded = value.to_bytes(info.size, info.byte_order, signed=bool(info.signed))
            except OverflowError as error:
                raise NiceParameterError("Value does not fit the controller's width") from error
        decoded, interpreted = self.decode(encoded)
        if decoded != value or interpreted is None:
            raise NiceParameterError("Controller value is unavailable or cannot be interpreted")

    def validate(self, value):
        if reason := self.write_reason:
            raise NiceParameterError(reason)
        info = self.info
        if self.kind == "choice":
            if value not in info.scalar_options or isinstance(value, bool):
                raise NiceParameterError("Value is not one of the controller's options")
        elif not isinstance(value, int) or isinstance(value, bool):
            raise NiceParameterError("Controller value must be an integer")
        elif (
            not info.minimum <= value <= info.maximum
            or (value - info.minimum) % info.step
        ):
            raise NiceParameterError("Value is outside the controller's range or step")

    def encode(self, value):
        self.validate(value)
        if isinstance(value, str):
            data = value.encode("utf-8")
            if not 1 <= len(data) <= 255:
                raise NiceParameterError("Controller text option is too long")
            return data
        try:
            return value.to_bytes(
                1 if self.kind == "choice" else self.info.size,
                self.info.byte_order,
                signed=bool(self.info.signed),
            )
        except OverflowError as error:
            raise NiceParameterError(
                "Value does not fit the controller's width"
            ) from error

    def decode(self, data: bytes | None):
        if not data or not self.readable:
            return None, None
        info = self.info
        if self.kind == "text" or info.string_choices and info.flags & 0x20:
            try:
                text = data.rstrip(b"\0").decode("utf-8")
            except UnicodeDecodeError:
                return None, None
            return text, text if len(text) <= 255 else text[:252] + "..."
        if self.kind in {"structure", "block"}:
            if (
                self.kind == "block"
                and len(data) == info.size * info.block_size
                and info.block_size <= 16
            ):
                try:
                    return None, ", ".join(
                        str(
                            self.engineering(
                                int.from_bytes(
                                    data[i : i + info.size],
                                    info.byte_order,
                                    signed=bool(info.signed),
                                )
                            )
                        )
                        for i in range(0, len(data), info.size)
                    )[:255]
                except NiceParameterError:
                    return None, None
            return None, data[:64].hex(" ") + (" ..." if len(data) > 64 else "")
        if self.kind == "choice" and 1 <= len(data) <= max(info.size, 1):
            return int.from_bytes(data, info.byte_order), int.from_bytes(
                data, info.byte_order
            )
        if len(data) != info.size:
            return None, None
        raw = int.from_bytes(data, info.byte_order, signed=bool(info.signed))
        if (
            all(x == 255 for x in data)
            and not info.signed
            and info.display_format not in {1, 9}
            and raw not in (info.scalar_options or ())
        ):
            return None, None
        if self.kind == "choice":
            return raw, raw
        try:
            value = self.engineering(raw)
        except NiceParameterError:
            return raw, None
        return raw, int(value) if value.denominator == 1 else float(value)
