"""MyNice Pro's manual motor commands, separate from ordinary 01/82 actions."""

from .codec import dmp_checksum

MOTOR_ACTIONS = {
    f"CTRL_MAN_PRESENT_{direction.upper()}_MOTOR_{motor + 1}": (motor, direction)
    for motor in range(2)
    for direction in ("open", "close", "stop")
}


def build_motor_action_frame(motor: int, direction: str) -> bytes:
    """Match native compilePackage for the six audited DEP/01/C1 commands."""
    if isinstance(motor, bool) or not isinstance(motor, int) or motor not in (0, 1):
        raise ValueError("Manual commands have verified bindings only for M1 and M2")
    if direction not in ("open", "close", "stop"):
        raise ValueError("Motor direction must be open, close or stop")
    code = motor * 16 + {"stop": 0, "open": 1, "close": 2}[direction]
    header = [0, 3, 0x50, 0x91, 1, 5]
    payload = [1, 0xC1, code, 0x64]
    body = [*header, dmp_checksum(*header), *payload, dmp_checksum(*payload)]
    return bytes([0x55, len(body), *body, len(body)])
