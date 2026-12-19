"""Identity of the decoder used for one scalar opening-limit observation."""

from __future__ import annotations

from dataclasses import replace
import json

from ...errors import NiceParameterError
from .info import DmpInfo
from .values import ParameterCodec

LIMIT_FORMAT_KEY = "ControllerLimits/OpenFormat"


def limit_format(info: DmpInfo | None, transformation_ratio: int | None = None) -> str | None:
    """Return a stable identity only for a verified comparable scalar format.

    One-element indexed coordinates have the same decoded representation as
    their scalar projection. Multi-motor arrays never become a gate baseline.
    Raw INFO permissions and ranges are deliberately not decoder identities.
    """
    if info is None or info.byte_order not in {"big", "little"}:
        return None
    if info.indexed:
        if info.array_size != 1 or info.index_size not in (1, 2, 3):
            return None
        info = replace(info, flags=(info.flags & 0x70) | 1, array_size=None, raw=None)
    codec = ParameterCodec(info, transformation_ratio=transformation_ratio)
    if not codec.readable or not codec.numeric or codec.kind != "number":
        return None
    try:
        factor = codec.factor
        if factor <= 0:
            return None
    except (NiceParameterError, ValueError, ZeroDivisionError):
        return None
    return json.dumps(
        {
            "version": 1,
            "size": info.size,
            "byte_order": info.byte_order,
            "signed": bool(info.signed),
            "function": info.function_type,
            "display": info.display_format,
            "unit": codec.unit,
            "factor": [factor.numerator, factor.denominator],
        },
        sort_keys=True,
    )
