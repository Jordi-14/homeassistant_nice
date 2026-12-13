"""Menu freshness changes must produce denials rather than unknown_set crashes."""

from types import SimpleNamespace
from unittest.mock import PropertyMock

import pytest

from custom_components.nice_bidiwifi.controller_catalog import PARAMETERS_BY_KEY
from custom_components.nice_bidiwifi.controller_menu import ControllerMenu
from custom_components.nice_bidiwifi.errors import NiceParameterError
from custom_components.nice_bidiwifi.protocol.t4.menu import (
    MenuRole,
    decode_menu_records,
)


def test_permission_profile_is_captured_once_and_checked_again_at_dispatch(monkeypatch):
    row = decode_menu_records(b"\x70\x5a", group=4)[0]
    menu = object.__new__(ControllerMenu)
    menu.snapshot = SimpleNamespace(records=(row,))
    monkeypatch.setattr(ControllerMenu, "enabled", property(lambda _: True))
    monkeypatch.setattr(ControllerMenu, "valid", lambda _, **kwargs: True)
    profile = PropertyMock(side_effect=[MenuRole.INSTALLER, MenuRole.UNKNOWN])
    monkeypatch.setattr(ControllerMenu, "profile", profile)
    setting = PARAMETERS_BY_KEY["ctrl_time_electric_lock"].setting
    menu.require_permission(setting)
    assert profile.call_count == 1
    with pytest.raises(NiceParameterError, match="Fresh module administrator"):
        menu.require_permission(setting)
