"""Local opt-out for controller configuration writes, independent of Pro UI."""

from .errors import NiceParameterError

CONF_ALLOW_CONTROLLER_EDITS = "allow_controller_setting_changes"
CONTROLLER_EDITING_DISABLED = (
    "Controller setting changes are disabled in integration options"
)


def editing_block_reason(owner):
    # Absence preserves existing installations. Only a real True enables a
    # stored option; malformed values cannot accidentally grant permission.
    return (
        None
        if owner.config_entry.options.get(CONF_ALLOW_CONTROLLER_EDITS, True) is True
        else CONTROLLER_EDITING_DISABLED
    )


def require_controller_editing(owner):
    if reason := editing_block_reason(owner):
        raise NiceParameterError(reason)
