"""Optional per-motor covers; positions are observed, never animated."""

from homeassistant.components.cover import (
    ATTR_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import callback
from homeassistant.helpers.entity import EntityCategory

from ..entity import NiceCoordinatorEntity


class MotorCover(NiceCoordinatorEntity, CoverEntity):
    _attr_device_class = CoverDeviceClass.GATE
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_entity_registry_visible_default = False

    def __init__(self, owner, entry, motor):
        suffix = f"motor_m{motor + 1}"
        super().__init__(
            owner,
            entry,
            platform_domain="cover",
            unique_id_suffix=suffix,
            name=f"Motor M{motor + 1}",
            suggested_id_suffix=suffix,
        )
        self.motor = motor
        self._previous = None
        self._observed_direction = None
        self._owned_motion = False

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        for key in (
            "ctrl_position_current",
            "ctrl_position_opening",
            "ctrl_position_closing",
            "ctrl_position_minimum_closing",
        ):
            self.async_on_remove(self.coordinator.configuration.watch(key))

    @property
    def position(self):
        return self.coordinator.motor_control.position(self.motor)

    @property
    def supported_features(self):
        features = CoverEntityFeature.STOP if self.motor < 2 else CoverEntityFeature(0)
        if (
            self.motor < 2
            and self.coordinator.controller_menu.enabled
            and self.coordinator.motor_control.profile_supported()
            and self.position is not None
        ):
            features |= (
                CoverEntityFeature.OPEN
                | CoverEntityFeature.CLOSE
                | CoverEntityFeature.SET_POSITION
            )
        return features

    @property
    def available(self):
        owner = self.coordinator
        operation = owner.motor_control.current
        stop_needed = (
            operation is not None
            and operation.motor == self.motor
            or bool(owner.motor_control.unconfirmed_stops)
        )
        if self.motor < 2 and (owner.controller_menu.enabled or stop_needed):
            # Keep Stop accessible when feedback, permission freshness or the
            # connection fails. A new move still runs the complete preflight.
            return not owner.observations.closed and (
                stop_needed or owner.motor_control.motor_count == 2
            )
        return (
            super().available
            and owner.controller_menu.enabled
            and self.position is not None
        )

    @property
    def current_cover_position(self):
        return round(self.position.percent) if self.position is not None else None

    @property
    def is_closed(self):
        return self.position.percent == 0 if self.position is not None else None

    @property
    def direction(self):
        operation = self.coordinator.motor_control.current
        if (
            operation is not None
            and operation.motor == self.motor
            and operation.transmitted
            and not operation.cancelled.is_set()
        ):
            return operation.direction
        return self._observed_direction

    @property
    def is_opening(self):
        return self.direction == "open"

    @property
    def is_closing(self):
        return self.direction == "close"

    @callback
    def _handle_coordinator_update(self):
        position = self.position
        if position is not None:
            stop_at = self.coordinator.motor_control.last_stop_at.get(
                self.motor, float("-inf")
            )
            if self._previous is not None and self._previous.captured <= stop_at:
                # The first fresh sample after Stop establishes the actual
                # stopped position. Its delta can be overshoot, not new motion.
                self._previous = None
                self._observed_direction = None
            if (
                self._previous is not None
                and position.captured > self._previous.captured
            ):
                delta = position.percent - self._previous.percent
                self._observed_direction = (
                    "open" if delta > 0 else "close" if delta < 0 else None
                )
            if position.percent in (0, 100):
                self._observed_direction = None
            self._previous = position if position.captured > stop_at else None
        else:
            self._observed_direction = None
        operation = self.coordinator.motor_control.current
        owned = (
            operation is not None
            and operation.motor == self.motor
            and operation.transmitted
            and not operation.cancelled.is_set()
        )
        if self._owned_motion and not owned:
            self._observed_direction = None
        self._owned_motion = owned
        super()._handle_coordinator_update()

    @property
    def extra_state_attributes(self):
        position = self.position
        runtime = self.coordinator.motor_control
        operation = runtime.current
        return {
            "motor": f"M{self.motor + 1}",
            "position_source": "controller_indexed_current_position",
            "position_estimated": False,
            "current_position_raw": position.raw if position else None,
            "open_position_raw": position.opened if position else None,
            "closed_position_raw": position.closed if position else None,
            "movement_block_reason": runtime.block_reason(self.motor),
            "target_position": operation.target
            if operation and operation.motor == self.motor
            else None,
            "control_mode": "supervised_individual_motor_control",
        }

    async def async_open_cover(self, **kwargs):
        await self.coordinator.motor_control.async_move(self.motor, 100)

    async def async_close_cover(self, **kwargs):
        await self.coordinator.motor_control.async_move(self.motor, 0)

    async def async_stop_cover(self, **kwargs):
        await self.coordinator.motor_control.async_stop(self.motor)
        self._observed_direction = None
        if getattr(self, "hass", None) is not None:
            self.async_write_ha_state()

    async def async_set_cover_position(self, **kwargs):
        await self.coordinator.motor_control.async_move(
            self.motor, kwargs[ATTR_POSITION]
        )


def setup_motor_covers(owner, entry, add_entities):
    if not hasattr(owner, "motor_control"):
        return None
    added = set()

    def discover():
        if (
            not owner.controller_menu.enabled
            or owner.motor_control.motor_count != 2
            or not owner.motor_control.profile_supported()
            or owner.controller_menu.report()["state"] != "available"
        ):
            return
        new = []
        for motor in range(2):
            if motor not in added:
                added.add(motor)
                new.append(MotorCover(owner, entry, motor))
        if new:
            add_entities(new)

    remove = owner.async_add_listener(discover)
    entry.async_on_unload(remove)
    discover()
    return remove
