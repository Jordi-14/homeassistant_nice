"""Thin HA adapters sharing the controller configuration model."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.entity import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from ..configuration import MAX_INDEXED_ELEMENTS, scalar_info_valid
from ..parameters import SupportState
from ..controller_catalog import PARAMETERS
from ..entity import NiceCoordinatorEntity
from ..protocol.t4.settings import SETTINGS, ADDITIONAL_SETTINGS, APP_SETTINGS, TYPED_SETTINGS_BY_REGISTER
from ..protocol.t4.motors import motor_name
from ..protocol.t4.values import ParameterCodec


class ConfigurationEntity(NiceCoordinatorEntity):
    _attr_entity_registry_enabled_default = False
    _attr_entity_registry_visible_default = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, entry, definition, domain, *, index=None):
        group, parameter = definition.binding
        suffix = f"parameter_{group:02x}_{parameter:02x}"
        title = definition.title
        if index is not None:
            suffix += f"_element_{index}"
            title += f" {motor_name(index)}" if definition.motor_identity else f" element {index}"
        super().__init__(
            coordinator,
            entry,
            platform_domain=domain,
            unique_id_suffix=suffix,
            name=title,
            suggested_id_suffix=f"{title} parameter {group:02x} {parameter:02x}",
        )
        self.definition = definition
        self.index = index
        self._parameter_title = title
        if definition.symbol == "CTRL_POSITION_CURRENT" and index is not None and coordinator.controller_menu.enabled:
            self._attr_entity_registry_enabled_default = True
            self._attr_entity_registry_visible_default = True
        if domain in {"number", "select"} and self.setting is not None and self.setting.requires_menu_permission and (
            index is not None or definition.setting is not None and definition.setting.requires_menu_permission
        ):
            self._attr_entity_registry_enabled_default = True
            self._attr_entity_registry_visible_default = True

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.configuration.watch(self.definition.key))

    @property
    def setting(self):
        return self.definition.motor_setting if self.index is not None else self.definition.typed_setting if self.coordinator.controller_menu.enabled else self.definition.setting

    @property
    def view(self):
        return self.coordinator.configuration.view(
            self.definition.key, index=self.index
        )

    @property
    def available(self):
        return self.coordinator.last_update_success and self.view.state == "available"

    @property
    def extra_state_attributes(self):
        view = self.view
        return {
            "parameter_state": view.state,
            "unavailable_reason": view.reason if view.state != "available" else None,
            "write_block_reason": view.reason if not view.writable else None,
            "gap": view.gap,
            "register": "/".join(f"{part:02X}" for part in self.definition.binding),
            "raw_value": view.raw_value,
            "writable": view.writable,
            "element_index": self.index,
            "identity_basis": "MyNice_Pro_motor_index_plus_one" if self.index is not None and self.definition.motor_identity else "unassigned_index"
            if self.index is not None
            else "controller_parameter",
            **({"motor": motor_name(self.index)} if self.index is not None and self.definition.motor_identity else {}),
            "value_format": ParameterCodec(info).format_name if (info := self.coordinator.parameters.info_for(self.coordinator.configuration.address(self.definition))) else None,
            **({"formatted_value": hex(view.raw_value) if info.display_format == 9 else f"0b{view.raw_value:0{info.size * 8}b}"}
               if info and info.display_format in {1, 9} and isinstance(view.raw_value, int) else {}),
        }


class ConfigurationSensor(ConfigurationEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry, definition, *, index=None):
        super().__init__(coordinator, entry, definition, "sensor", index=index)

    @property
    def native_value(self):
        return self.view.value

    @property
    def native_unit_of_measurement(self):
        return None if self.view.options else self.view.unit


class ConfigurationSelect(ConfigurationEntity, SelectEntity):
    def __init__(self, coordinator, entry, definition, *, index=None):
        super().__init__(coordinator, entry, definition, "select", index=index)
        if not self.setting.requires_menu_permission:
            self._attr_translation_key = definition.setting.key
            del self._attr_name

    @property
    def available(self):
        return super().available and self.view.writable and bool(self.options)

    @property
    def options(self):
        if self.setting.requires_menu_permission:
            return [label for label, _ in self.view.options]
        return [f"code_{code}" for _, code in self.view.options]

    @property
    def current_option(self):
        if self.setting.requires_menu_permission:
            return next((label for label, code in self.view.options if code == self.view.raw_value), None)
        value = f"code_{self.view.raw_value}"
        return value if value in self.options else None

    async def async_select_option(self, option):
        choices = {f"code_{code}": label for label, code in self.view.options}
        if self.setting.requires_menu_permission:
            choices.update({label: label for label, _ in self.view.options})
        if option not in choices:
            raise HomeAssistantError("Option is not advertised by this controller")
        await self.coordinator.configuration.async_write(
            self.definition.key, choices[option], option=True, **({"index": self.index} if self.index is not None else {})
        )


class ConfigurationNumber(ConfigurationEntity, NumberEntity):
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator, entry, definition, *, index=None):
        super().__init__(coordinator, entry, definition, "number", index=index)
        self._attr_translation_key = "controller_parameter_value"
        self._attr_translation_placeholders = {"parameter": self._parameter_title}
        del self._attr_name
        # Existing bus_t4_* entities retain their identities and raw integer API.

    @property
    def available(self):
        return (
            super().available
            and self.view.writable
            and not self.view.options
            and self.native_min_value is not None
            and self.native_max_value is not None
        )

    @property
    def native_value(self):
        return self.view.value if not self.view.options else None

    @property
    def native_unit_of_measurement(self):
        return self.view.unit

    @property
    def native_min_value(self):
        return self.view.minimum

    @property
    def native_max_value(self):
        return self.view.maximum

    @property
    def native_step(self):
        return self.view.step or 1

    async def async_set_native_value(self, value):
        await self.coordinator.configuration.async_write(self.definition.key, value, **({"index": self.index} if self.index is not None else {}))


def setup_configuration_sensors(coordinator, entry, async_add_entities):
    if not hasattr(coordinator, "configuration"):
        return
    added = set()

    def add_new():
        entities = []
        for definition in PARAMETERS:
            if not definition.safe_read:
                continue
            group, parameter = definition.binding
            info = coordinator.parameters.info_for(
                coordinator.configuration.address(definition)
            )
            if info is None or not scalar_info_valid(info):
                continue
            if (
                info
                and info.indexed
                and info.array_size is not None
                and 0 < info.array_size <= MAX_INDEXED_ELEMENTS
            ):
                for index in range(info.array_size):
                    identity = (group, parameter, index)
                    address = coordinator.configuration.address(definition, index)
                    if identity not in added and coordinator.parameters.support_for(address, "get") is not SupportState.UNSUPPORTED:
                        entities.append(
                            ConfigurationSensor(
                                coordinator, entry, definition, index=index
                            )
                        )
                        added.add(identity)
            elif not info.indexed:
                identity = (group, parameter, None)
                address = coordinator.configuration.address(definition)
                if identity not in added and coordinator.parameters.support_for(address, "get") is not SupportState.UNSUPPORTED:
                    entities.append(ConfigurationSensor(coordinator, entry, definition))
                    added.add(identity)
        if entities:
            async_add_entities(entities)

    add_new()
    remove = coordinator.async_add_listener(add_new)
    entry.async_on_unload(remove)
    return remove


def configuration_controls(coordinator, entry, kind):
    if not hasattr(coordinator, "configuration"):
        return []
    entities = []
    seen = set()
    candidates = (
        *(setting for setting in SETTINGS.values() if not setting.requires_menu_permission and setting.kind != "boolean"),
        *ADDITIONAL_SETTINGS, *APP_SETTINGS,
        *(TYPED_SETTINGS_BY_REGISTER.values() if coordinator.controller_menu.enabled else ()),
    )
    for setting in candidates:
        definition = next(row for row in PARAMETERS if row.binding == (setting.group, setting.parameter))
        if definition.binding in seen:
            continue
        seen.add(definition.binding)
        info = coordinator.parameters.info_for(coordinator.configuration.address(definition))
        if info is None or info.indexed or not scalar_info_valid(info):
            continue
        view = coordinator.configuration.view(definition.key)
        if not view.writable:
            continue
        if kind == "select" and view.options:
            entities.append(ConfigurationSelect(coordinator, entry, definition))
        elif kind == "number" and not view.options:
            entities.append(ConfigurationNumber(coordinator, entry, definition))
    if coordinator.controller_menu.enabled:
        for definition in PARAMETERS:
            if definition.motor_setting is None or not definition.safe_read:
                continue
            info = coordinator.parameters.info_for(coordinator.configuration.address(definition))
            if not info or not info.indexed or info.array_size is None or not 1 <= info.array_size <= MAX_INDEXED_ELEMENTS:
                continue
            for index in range(info.array_size):
                view = coordinator.configuration.view(definition.key, index=index)
                if not view.writable:
                    continue
                if kind == "select" and view.options:
                    entities.append(ConfigurationSelect(coordinator, entry, definition, index=index))
                elif kind == "number" and not view.options:
                    entities.append(ConfigurationNumber(coordinator, entry, definition, index=index))
    return list({entity.unique_id: entity for entity in entities}.values())


def setup_configuration_controls(coordinator, entry, kind, async_add_entities):
    if not hasattr(coordinator, "configuration"):
        return
    added = set()
    def add_new():
        rows = []
        for entity in configuration_controls(coordinator, entry, kind):
            if entity.unique_id not in added:
                added.add(entity.unique_id)
                rows.append(entity)
        if rows:
            async_add_entities(rows)
    add_new()
    remove = coordinator.async_add_listener(add_new)
    entry.async_on_unload(remove)
    return remove
