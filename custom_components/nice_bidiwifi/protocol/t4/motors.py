"""Motor-indexed settings explicitly named by MyNice Pro's configuration UI.

BaseConfigurationFragment.prependMotorLabel supplies this semantic allowlist.
IndexedMoverView and IndexStepCounterView label index i as Motor M(i + 1).
Controller INFO still supplies format, element count, limits and scaling.
"""

from .settings import DmpSetting

MAX_MOTOR_ELEMENTS = 16

MOTOR_PARAMETERS = (
    ("CTRL_POSITION_OPENING", 0x18),
    ("CTRL_POSITION_CLOSING", 0x19),
    ("CTRL_FORCE_OPENING", 0x4A),
    ("CTRL_FORCE_CLOSING", 0x4B),
    ("CTRL_POSITION_MAXIMUM_OPENING", 0x12),
    ("CTRL_POSITION_MINIMUM_CLOSING", 0x13),
    ("CTRL_INITIAL_DECELERATION_DURING_CLOSING", 0x33),
    ("CTRL_INITIAL_DECELERATION_DURING_OPENING", 0x32),
    ("CTRL_FORCE_AUTOMATIC_SLOWING_DOWN_MAXIMUM", 0xE2),
    ("CTRL_FORCE_AUTOMATIC_SLOWING_DOWN_MINIMUM", 0xE3),
    ("CTRL_MANAGEMENT_DISCHARGING_OPENING", 0x2C),
    ("CTRL_MANAGEMENT_DISCHARGING_CLOSING", 0x2D),
    # CTRL_INTERMEDIATE_POSITION has no verified register binding.
    ("CTRL_INTERMEDIATE_POSITION_1", 0x21),
    ("CTRL_INTERMEDIATE_POSITION_2", 0x22),
    ("CTRL_INTERMEDIATE_POSITION_3", 0x23),
    ("CTRL_PEDESTRIAN_POSITION_OPENING_1", 0x1B),
    ("CTRL_PEDESTRIAN_POSITION_OPENING_2", 0x1C),
    ("CTRL_PEDESTRIAN_POSITION_OPENING_3", 0x1D),
    ("CTRL_DECELERATION_POSITION_OPENING", 0x24),
    ("CTRL_DECELERATION_POSITION_CLOSING", 0x25),
    ("CTRL_DECELERATION", 0x5F),
    ("CTRL_DISCHARGING_CLOSING", 0x2B),
    ("CTRL_DISCHARGING_OPENING", 0x2A),
    ("CTRL_SENSITIVITY_DECELERATION_CLOSING", 0x3E),
    ("CTRL_SENSITIVITY_DECELERATION_OPENING", 0x3D),
)
MOTOR_SYMBOLS = frozenset(symbol for symbol, _ in MOTOR_PARAMETERS)
MOTOR_SETTINGS = {
    (4, parameter): DmpSetting(
        "motor_" + symbol.removeprefix("CTRL_").lower(),
        4, parameter, maximum=0xFFFFFFFFFFFFFFFF,
        requires_menu_permission=True, legacy_status=False,
    )
    for symbol, parameter in MOTOR_PARAMETERS
}


def motor_name(index: int) -> str:
    return f"M{index + 1}"
