"""Pure interpretation of comparable controller position coordinates."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from fractions import Fraction
import math

from ...errors import NiceParameterError
from .info import DmpInfo
from .values import ParameterCodec

POSITION_REGISTERS = ("04/11", "04/18", "04/19")
PositionMetadata = Mapping[str, DmpInfo | None]


def scalar_coordinate_metadata(metadata: PositionMetadata | None) -> dict[str, DmpInfo] | None:
    """Project a confirmed single-element vector into the existing main cover.

    This is a view for coordinate interpretation, never a change to the stored
    INFO or the indexed request/response format. Multi-element vectors stay
    distinct; no aggregate gate position is invented.
    """
    if metadata is None or any(metadata.get(key) is None for key in POSITION_REGISTERS):
        return None
    result = {}
    for key in POSITION_REGISTERS:
        info = metadata[key]
        if info.indexed:
            if info.array_size != 1 or info.index_size not in (1, 2, 3):
                return None
            info = replace(info, flags=(info.flags & 0x70) | 1, array_size=None, raw=None)
        result[key] = info
    return result


@dataclass(frozen=True, slots=True)
class PositionCoordinates:
    """Physical coordinates and their conversion to the current register's units."""

    current: Fraction
    opened: Fraction
    closed: Fraction
    current_factor: Fraction = Fraction(1)

    @property
    def percent(self) -> float:
        """Return the unbounded percentage so callers can reject disagreement."""
        return float((self.current - self.closed) * 100 / (self.opened - self.closed))

    @property
    def open_in_current_units(self) -> Fraction:
        return self.opened / self.current_factor

    @property
    def closed_in_current_units(self) -> Fraction:
        return self.closed / self.current_factor


def _scalar_codec(info: DmpInfo | None, transformation_ratio: int | None):
    if info is None or info.indexed or info.byte_order not in {"big", "little"}:
        return None
    codec = ParameterCodec(info, transformation_ratio=transformation_ratio)
    if not codec.readable or not codec.numeric or codec.kind != "number":
        return None
    if info.minimum is not None and info.maximum is not None and info.minimum > info.maximum:
        return None
    try:
        if codec.factor <= 0:
            return None
    except (NiceParameterError, ValueError, ZeroDivisionError):
        return None
    return codec


def interpret_coordinates(
    raw_values: tuple[int | None, int | None, int | None],
    metadata: PositionMetadata | None,
    transformation_ratio: int | None = None,
) -> PositionCoordinates | None:
    """Interpret current/open/closed values with one shared validation contract.

    Values are already decoded integers. Re-encoding through each codec checks
    its width, signedness and unavailable-value rules without applying the
    register's byte order twice. None metadata keeps legacy integer coordinates;
    incomplete metadata never combines typed and untyped coordinates.
    """
    if any(not isinstance(value, int) or isinstance(value, bool) for value in raw_values):
        return None
    factors = [Fraction(1)] * 3
    if metadata is not None:
        codecs = [_scalar_codec(metadata.get(key), transformation_ratio) for key in POSITION_REGISTERS]
        if any(codec is None for codec in codecs) or len({codec.unit for codec in codecs}) != 1:
            return None
        for index, (raw, codec) in enumerate(zip(raw_values, codecs, strict=True)):
            info = codec.info
            if (
                info.minimum is not None and raw < info.minimum
                or info.maximum is not None and raw > info.maximum
            ):
                return None
            try:
                encoded = raw.to_bytes(info.size, info.byte_order, signed=bool(info.signed))
                decoded, displayed = codec.decode(encoded)
                if decoded != raw or displayed is None:
                    return None
                factors[index] = codec.factor
            except (NiceParameterError, OverflowError, ValueError, ZeroDivisionError):
                return None
    current, opened, closed = (
        Fraction(value) * factor for value, factor in zip(raw_values, factors, strict=True)
    )
    if opened == closed:
        return None
    result = PositionCoordinates(current, opened, closed, factors[0])
    try:
        if not math.isfinite(result.percent):
            return None
    except OverflowError:
        return None
    return result


def live_values_supported(
    metadata: PositionMetadata | None,
    transformation_ratio: int | None = None,
) -> bool:
    """Whether the app's unsigned two-byte live value matches current-position INFO.

    Endpoint widths and scales may differ: interpret_coordinates converts them
    separately. Missing, signed or wider current-position metadata cannot prove
    that a live unsigned 16-bit value uses that register's representation.
    """
    if metadata is None:
        return False
    codecs = [_scalar_codec(metadata.get(key), transformation_ratio) for key in POSITION_REGISTERS]
    return bool(
        all(codec is not None for codec in codecs)
        and len({codec.unit for codec in codecs}) == 1
        and codecs[0].info.size == 2
        and not codecs[0].info.signed
    )
