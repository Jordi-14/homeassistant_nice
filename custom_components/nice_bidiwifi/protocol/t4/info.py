"""Decode DMP INFO replies (value format of one register).

Layout from MyNice Pro decompileInfo (libnative-lib.so @0x22ba8), checked against INFO replies of a ROBUSR10:
byte 0 = value size (bits 0-6) and value little-endian flag (bit 7).
The legacy field names data_format (byte 1) and function (byte 2) are retained;
function_type and display_format apply the native wire-to-Java translation.
byte 3 = flags. Flag bit 7 adds an index of (flags & 3) bytes. Flag bit 6 = a list follows (count, then the
entries); with bit 5 the list holds the allowed option codes (one byte each), without it one value of `size`
bytes per field (04/D1 installed bits, 04/D2 scales). Without bit 6: min, max, step
(size bytes each) and an optional 2-byte scale.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from .info_types import DISPLAY_FORMATS, FUNCTION_TYPES, LIST_FORMATS

DMP_INFO_FLAGS = 0x89  # req | ack | fin (GET is 0x99: also get)


@dataclass(frozen=True, slots=True)
class DmpInfo:
    """Value format of one DMP register."""

    size: int
    data_format: int
    function: int
    flags: int
    minimum: int | None = None
    maximum: int | None = None
    step: int | None = None
    scale: int | None = None
    options: tuple[int, ...] | None = None
    array_size: int | None = None
    # bit-6 list without option codes: one value of `size` bytes per field (04/D1 present bits, 04/D2 scales)
    values: tuple[int, ...] | None = None
    byte_order: str = "big"
    raw: bytes | None = field(default=None, compare=False, repr=False)
    string_choices: tuple[str, ...] | None = None

    @property
    def function_type(self) -> int | None:
        return FUNCTION_TYPES.get(self.data_format)

    @property
    def display_format(self) -> int | None:
        return DISPLAY_FORMATS.get(self.function)

    @property
    def block_size(self) -> int:
        return 0 if self.indexed else self.flags & 15

    @property
    def scalar_options(self) -> tuple[int | str, ...] | None:
        """The captured boolean list is scalar; diagnostic descriptor lists are not."""
        if self.options is not None:
            return self.options
        if self.display_format == 19 and self.size == 1 and self.minimum == 0 and self.maximum == 1 and self.step == 1 and not self.flags & 0x30:
            return (0, 1)
        if self.string_choices:
            return self.string_choices if self.flags & 0x20 else tuple(range(len(self.string_choices)))
        if self.display_format in LIST_FORMATS and self.values:
            return tuple(range(len(self.values)))
        if self.size == 1 and self.data_format == 0 and self.function == 1 and self.values == (0, 1):
            return self.values
        return None

    @property
    def indexed(self) -> bool:
        return bool(self.flags & 0x80)

    @property
    def index_size(self) -> int:
        return self.flags & 3 if self.indexed else 0

    @property
    def signed(self) -> bool | None:
        """Only the scalar wire formats verified for the current catalog are interpreted."""
        return self.display_format == 10 if self.function_type is not None else None


def decode_dmp_info(data: bytes | None) -> DmpInfo | None:
    """Decode the data of an INFO reply, or return None when it is too short."""
    if not data or len(data) < 4:
        return None
    size = data[0] & 0x7F
    order = "little" if data[0] & 0x80 else "big"
    flags = data[3]
    offset = 4 + (flags & 0x03 if flags & 0x80 else 0)
    info = DmpInfo(size=size, data_format=data[1], function=data[2], flags=flags,
                   byte_order=order, raw=data)
    if flags & 0x80:
        if not flags & 3 or len(data) < offset:
            return None
        info = replace(info, array_size=int.from_bytes(data[4:offset], "big"))
    if flags & 0x40:
        if len(data) <= offset:
            return None if flags & 0x20 else info
        if info.display_format == 4:
            try:
                encoded = data[offset + 1:]
                parts = encoded.split(b"\0")
                if encoded.endswith(b"\0"):
                    parts.pop()
                strings = tuple(part.decode("utf-8") for part in parts)
            except UnicodeDecodeError:
                return None
            if not encoded or not strings or len(strings) > 255 or any(len(s.encode()) > 255 for s in strings):
                return None
            return replace(info, string_choices=strings)
        if not flags & 0x20:
            width = size or 1
            raw = data[offset + 1 : offset + 1 + data[offset] * width]
            if len(raw) != data[offset] * width:
                return info  # cut-off list: header only, as before
            values = tuple(
                int.from_bytes(raw[i : i + width], "big") for i in range(0, len(raw), width)
            )
            return replace(info, values=values or None)
        count = data[offset]
        options = tuple(data[offset + 1 : offset + 1 + count])
        if len(options) != count:
            # truncated list: never restrict a control with incomplete metadata
            return None
        return replace(info, options=options or None)
    if size < 1 or len(data) < offset + 3 * size:
        return info

    def number(index: int) -> int:
        start = offset + index * size
        # Native decompileInfo reads constraint bytes in network order even when
        # the value's little-endian flag is set. INT ranges use signed values.
        return int.from_bytes(data[start : start + size], "big", signed=info.display_format == 10 and index != 2)

    scale_at = offset + 3 * size
    scale = int.from_bytes(data[scale_at : scale_at + 2], "big") if len(data) >= scale_at + 2 else None
    return replace(info, minimum=number(0), maximum=number(1), step=number(2), scale=scale)


def scaled_value(raw: int | None, info: DmpInfo | None) -> float | int | None:
    """Return the value as the app shows it: raw / scale with the divide flag, raw * scale with multiply.

    MyNice Pro StepCounterView.getScaledNum; flags from decompileInfo: divide = bit 4 without bit 6,
    multiply = bit 5 without bit 6. Without INFO the scale is unknown, so None.
    """
    if raw is None or info is None:
        return None
    from .values import ParameterCodec
    from ...errors import NiceParameterError
    try:
        value = ParameterCodec(info).engineering(raw)
    except NiceParameterError:
        return None
    return int(value) if value.denominator == 1 else float(value)


def decode_version_entry(value: bytes | None, *, index_size: int = 1) -> str | None:
    """Return the text of one 04/03 (CTRL_STR_VERSION_CONFIGURATION) element: index byte, then ASCII."""
    if not value or index_size < 1 or len(value) <= index_size:
        return None
    text = value[index_size:].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    return text or None
