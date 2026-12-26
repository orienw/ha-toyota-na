"""Enable the vehicle's saved climate preferences."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .base_entity import ToyotaNABaseEntity, vehicle_entity_unique_id
from .climate_helpers import climate_parameters
from .climate_schedule_helpers import local_climate_schedule
from .const import DOMAIN
from .entity_discovery import setup_entity_discovery
from .service_helpers import translate_service_errors
from .wake_policy import record_vehicle_wake

CLIMATE_SWITCHES = (
    ("Front Defroster", "mdi:car-defrost-front", ("defrost", "frontDefrost")),
    ("Rear Defroster", "mdi:car-defrost-rear", ("defrost", "rearDefrost")),
    ("Steering Wheel Heat", "mdi:steering", ("steeringHeaterCat", "steeringWheel")),
    ("Recirculate Air", "mdi:car-air-filter", ("airCirculate", "insideAirCirculate")),
    ("Longer Climate Runtime", "mdi:timer-plus-outline", "extendedRuntime"),
)


async def async_setup_entry(hass, config_entry, async_add_entities):
    coordinator = config_entry.runtime_data.coordinator

    def remove_stale_schedules():
        if not coordinator.last_update_success:
            return
        registry = er.async_get(hass)
        entries = er.async_entries_for_config_entry(registry, config_entry.entry_id)
        for vehicle in coordinator.data or []:
            for switch in SCHEDULE_SWITCHES:
                schedules = switch.schedules(vehicle)
                if not isinstance(schedules, list) or any(
                    not isinstance(schedule, dict) or schedule.get(switch.key) is None
                    for schedule in schedules
                ):
                    continue
                prefix = vehicle_entity_unique_id(vehicle.vin, f"{switch.label} ")
                current_ids = {f"{prefix}{schedule[switch.key]}" for schedule in schedules}
                for entry in entries:
                    if (
                        entry.domain == "switch"
                        and entry.platform == DOMAIN
                        and entry.unique_id.startswith(prefix)
                        and entry.unique_id not in current_ids
                    ):
                        registry.async_remove(entry.entity_id)
                        yield entry.unique_id

    def discover_switches():
        for vehicle in coordinator.data or []:
            entity: ToyotaNABaseEntity = ToyotaClimateSettingsSwitch(
                coordinator, "Use Climate Settings", vehicle.vin
            )
            if entity.available:
                yield entity
            for name, icon, setting in CLIMATE_SWITCHES:
                entity = ToyotaClimatePreferenceSwitch(
                    setting, icon, coordinator, name, vehicle.vin
                )
                if entity.available:
                    yield entity
            for switch in SCHEDULE_SWITCHES:
                for schedule in switch.schedules(vehicle) or []:
                    if not isinstance(schedule, dict) or schedule.get(switch.key) is None:
                        continue
                    entity = switch(str(schedule[switch.key]), coordinator, vehicle.vin)
                    if entity.available:
                        yield entity

    setup_entity_discovery(
        config_entry,
        coordinator,
        async_add_entities,
        discover_switches,
        remove_stale_entities=remove_stale_schedules,
    )


class ToyotaClimateSettingsSwitch(ToyotaNABaseEntity, SwitchEntity):
    _attr_icon = "mdi:car-cog"
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def available(self):
        vehicle = self.vehicle
        return (
            super().available
            and vehicle is not None
            and vehicle.supports_climate_settings
            and isinstance((vehicle.climate_settings or {}).get("settingsOn"), bool)
        )

    @property
    def is_on(self):
        if self.vehicle:
            return (self.vehicle.climate_settings or {}).get("settingsOn")
        return None

    async def async_turn_on(self, **kwargs):
        await self._set_enabled(True)

    async def async_turn_off(self, **kwargs):
        await self._set_enabled(False)

    async def _set_enabled(self, enabled):
        vehicle = self.vehicle
        if vehicle is None or not self.available:
            raise ServiceValidationError("Climate settings are unavailable for this vehicle.")
        with translate_service_errors(self.coordinator):
            await vehicle.update_climate_settings(**self._changes(enabled))
        self.coordinator.async_update_listeners()

    def _changes(self, enabled):
        return {"settingsOn": enabled}


class ToyotaClimatePreferenceSwitch(ToyotaClimateSettingsSwitch):
    def __init__(self, setting, icon, *args):
        super().__init__(*args)
        self._setting = setting
        self._attr_icon = icon

    @property
    def setting(self):
        settings = self.vehicle.climate_settings if self.vehicle else {}
        if self._setting == "extendedRuntime":
            runtime = settings.get("extendedRuntime") or {}
            return runtime if runtime.get("available") is True else {}
        category, name = self._setting
        return climate_parameters(settings, category).get(name, {})

    @property
    def available(self):
        return (
            super(ToyotaClimateSettingsSwitch, self).available
            and self.vehicle is not None
            and self.vehicle.supports_climate_settings
            and isinstance(self.setting.get("enabled"), bool)
        )

    @property
    def is_on(self):
        return self.setting.get("enabled")

    def _changes(self, enabled):
        if self._setting == "extendedRuntime":
            return {"extendedRuntime": enabled}
        return {"parameter": (*self._setting, enabled)}


class ToyotaScheduleSwitch(ToyotaNABaseEntity, SwitchEntity):
    """Turn one saved schedule on or off."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:calendar-clock"
    label: str
    key: str

    def __init__(self, identifier, coordinator, vin):
        super().__init__(coordinator, f"{self.label} {identifier}", vin)
        self._identifier = identifier

    @staticmethod
    def schedules(vehicle):
        """Return the schedules Toyota last reported for the vehicle."""
        raise NotImplementedError

    async def _update_schedule(self, vehicle, enabled):
        raise NotImplementedError

    @property
    def schedule(self):
        schedules = self.schedules(self.vehicle) if self.vehicle else None
        return next(
            (
                item
                for item in schedules or []
                if isinstance(item, dict) and str(item.get(self.key)) == self._identifier
            ),
            {},
        )

    async def async_turn_on(self, **kwargs):
        await self._set_enabled(True)

    async def async_turn_off(self, **kwargs):
        await self._set_enabled(False)

    async def _set_enabled(self, enabled):
        vehicle = self.vehicle
        if vehicle is None or not self.available:
            raise ServiceValidationError(f"This {self.label.lower()} is unavailable.")
        with translate_service_errors(self.coordinator):
            await self._update_schedule(vehicle, enabled)
        self.coordinator.async_update_listeners()


class ToyotaClimateScheduleSwitch(ToyotaScheduleSwitch):
    label = "Climate Schedule"
    key = "reservationNo"

    @staticmethod
    def schedules(vehicle):
        return vehicle.climate_schedules.get("airConditioningReservation")

    @property
    def available(self):
        return (
            super().available
            and self.vehicle is not None
            and self.vehicle.supports_climate_schedules
            and self.is_on is not None
        )

    @property
    def is_on(self):
        # Like Toyota's app, a schedule is on only when reported as "active".
        return self.schedule.get("status") == "active" if self.schedule else None

    @property
    def extra_state_attributes(self):
        if self.schedule:
            return local_climate_schedule(self.schedule, dt_util.get_default_time_zone())
        return None

    async def _update_schedule(self, vehicle, enabled):
        await vehicle.update_climate_schedule(
            self._identifier, zone=dt_util.get_default_time_zone(), enabled=enabled
        )


class ToyotaChargeScheduleSwitch(ToyotaScheduleSwitch):
    label = "Charge Schedule"
    key = "settingId"

    @staticmethod
    def schedules(vehicle):
        return vehicle.charge_settings.get("schedules")

    @property
    def available(self):
        return (
            super().available
            and self.vehicle is not None
            and self.vehicle.supports_charge_schedules
            and isinstance(self.schedule.get("enabled"), bool)
        )

    @property
    def is_on(self):
        return self.schedule.get("enabled")

    @property
    def extra_state_attributes(self):
        return {
            key: self.schedule.get(key)
            for key in ("startTime", "endTime", "daysOfTheWeek", "settingId")
        }

    async def _update_schedule(self, vehicle, enabled):
        await vehicle.update_charge_schedule(self._identifier, enabled=enabled)
        record_vehicle_wake(self.hass, self.coordinator.config_entry, self.vin)


SCHEDULE_SWITCHES = (ToyotaChargeScheduleSwitch, ToyotaClimateScheduleSwitch)
