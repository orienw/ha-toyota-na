from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    DEVICE_CLASS_UNITS,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EntityCategory,
    UnitOfLength,
    UnitOfPressure,
    UnitOfSpeed,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PressureConverter

from . import ToyotaCoordinator
from .base_entity import ToyotaNABaseEntity, vehicle_entity_unique_id
from .climate_schedule_helpers import local_climate_schedule
from .const import DOMAIN, HEALTH_SENSORS, REMOTE_ACCESS_STATES, SENSORS
from .entity_discovery import setup_entity_discovery
from .health_helpers import health_reading
from .vehicle import VehicleFeatures
from .vehicle_values import Measurement

# Toyota reports measurement units in varying case and spellings.
_PRESSURE_UNITS = {"psi": UnitOfPressure.PSI, "kpa": UnitOfPressure.KPA, "bar": UnitOfPressure.BAR}
_DISPLAY_PRECISION: dict[SensorDeviceClass | None, int] = {
    SensorDeviceClass.PRESSURE: 1,
    SensorDeviceClass.DISTANCE: 0,
    SensorDeviceClass.DURATION: 0,
    SensorDeviceClass.SPEED: 0,
}
_DISTANCE_UNITS = {
    "mi": UnitOfLength.MILES,
    "mile": UnitOfLength.MILES,
    "miles": UnitOfLength.MILES,
    "km": UnitOfLength.KILOMETERS,
    "kms": UnitOfLength.KILOMETERS,
    "kilometer": UnitOfLength.KILOMETERS,
    "kilometers": UnitOfLength.KILOMETERS,
}
_SPEED_UNITS = {
    "mph": UnitOfSpeed.MILES_PER_HOUR,
    "km/h": UnitOfSpeed.KILOMETERS_PER_HOUR,
    "kph": UnitOfSpeed.KILOMETERS_PER_HOUR,
}
_DURATION_UNITS = {
    "min": UnitOfTime.MINUTES,
    "mins": UnitOfTime.MINUTES,
    "minute": UnitOfTime.MINUTES,
    "minutes": UnitOfTime.MINUTES,
    "h": UnitOfTime.HOURS,
    "hr": UnitOfTime.HOURS,
    "hrs": UnitOfTime.HOURS,
    "hour": UnitOfTime.HOURS,
    "hours": UnitOfTime.HOURS,
    "s": UnitOfTime.SECONDS,
    "sec": UnitOfTime.SECONDS,
    "secs": UnitOfTime.SECONDS,
    "seconds": UnitOfTime.SECONDS,
    "d": UnitOfTime.DAYS,
    "day": UnitOfTime.DAYS,
    "days": UnitOfTime.DAYS,
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_devices: AddEntitiesCallback,
):
    """Set up vehicle sensors."""
    coordinator: ToyotaCoordinator = config_entry.runtime_data.coordinator

    # EV Travelable Distance was removed. It repeated EV Range, in kilometers on older vehicles.
    registry = er.async_get(hass)
    for entry in er.async_entries_for_config_entry(registry, config_entry.entry_id):
        if (
            entry.domain == "sensor"
            and entry.platform == DOMAIN
            and entry.unique_id.endswith(".EV Travelable Distance")
        ):
            registry.async_remove(entry.entity_id)

    def remove_stale_gasoline_ranges():
        # Older versions created this sensor on battery EVs. A car can return after setup.
        for vehicle in coordinator.data or []:
            if not vehicle.electric or vehicle.plug_in_hybrid:
                continue
            unique_id = vehicle_entity_unique_id(vehicle.vin, "Gasoline Range")
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            if entity_id and registry.entities[entity_id].config_entry_id == config_entry.entry_id:
                registry.async_remove(entity_id)
                yield unique_id

    def discover_sensors():
        for vehicle in coordinator.data or []:
            if isinstance(vehicle.climate_schedules.get("airConditioningReservation"), list):
                yield ToyotaClimateSchedulesSensor(coordinator, "Climate Schedules", vehicle.vin)
            if vehicle.remote_display is not None:
                yield ToyotaRemoteAccessSensor(coordinator, "Remote Access", vehicle.vin)
            for config in HEALTH_SENSORS:
                if health_reading(vehicle, config["features"], config["items"]) is not None:
                    yield ToyotaHealthSensor(config, coordinator, config["name"], vehicle.vin)
            for config in SENSORS:
                feature = vehicle.features.get(config["feature"])
                if not isinstance(feature, Measurement):
                    continue
                if vehicle.electric is False and config["electric"]:
                    continue
                # Like Toyota's app. Battery-electric vehicles always report 0.
                if (
                    config["feature"] is VehicleFeatures.GasolineRange
                    and not vehicle.plug_in_hybrid
                ):
                    continue
                yield ToyotaSensor(
                    config["feature"],
                    config.get("icon"),
                    config["unit"],
                    config["state_class"],
                    coordinator,
                    config["name"],
                    vehicle.vin,
                    device_class=config.get("device_class"),
                    display_precision=config.get("display_precision"),
                    states=config.get("states"),
                    translation_key=config.get("translation_key"),
                )

    setup_entity_discovery(
        config_entry,
        coordinator,
        async_add_devices,
        discover_sensors,
        remove_stale_entities=remove_stale_gasoline_ranges,
    )


class ToyotaClimateSchedulesSensor(ToyotaNABaseEntity, SensorEntity):
    _attr_icon = "mdi:calendar-clock"

    @property
    def available(self):
        return (
            super().available
            and self.vehicle is not None
            and isinstance(self.vehicle.climate_schedules.get("airConditioningReservation"), list)
        )

    @property
    def native_value(self):
        vehicle = self.vehicle
        if vehicle is not None and self.available:
            return len(vehicle.climate_schedules["airConditioningReservation"])
        return None

    @property
    def extra_state_attributes(self):
        vehicle = self.vehicle
        if vehicle is None or not self.available:
            return None
        settings = vehicle.climate_schedules
        zone = dt_util.get_default_time_zone()
        return {
            "schedules": [
                local_climate_schedule(item, zone)
                for item in settings["airConditioningReservation"]
            ],
            "temperature_unit": settings.get("temperatureUnit"),
            "min_temperature": settings.get("minTemp"),
            "max_temperature": settings.get("maxTemp"),
            "temperature_step": settings.get("tempInterval"),
        }


class ToyotaRemoteAccessSensor(ToyotaNABaseEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:car-connected"
    _attr_options = list(dict.fromkeys(REMOTE_ACCESS_STATES.values()))
    _attr_translation_key = "remote_access"

    @property
    def available(self):
        return (
            super().available
            and self.vehicle is not None
            and self.vehicle.remote_display is not None
        )

    @property
    def native_value(self):
        vehicle = self.vehicle
        if vehicle is None or not self.available:
            return None
        return REMOTE_ACCESS_STATES.get(vehicle.remote_display)

    @property
    def extra_state_attributes(self):
        vehicle = self.vehicle
        if vehicle is None or not self.available:
            return None
        return {"raw_value": vehicle.remote_display}


class ToyotaHealthSensor(ToyotaNABaseEntity, SensorEntity):
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, config, *args):
        super().__init__(*args)
        self._config = config
        self._attr_icon = config["icon"]

    @property
    def _items(self):
        return health_reading(self.vehicle, self._config["features"], self._config["items"])

    @property
    def available(self):
        return super().available and self._items is not None

    @property
    def native_value(self):
        items = self._items
        return None if items is None else len(items)

    @property
    def extra_state_attributes(self):
        items = self._items
        return None if items is None else {self._config["attribute"]: items}


class ToyotaSensor(ToyotaNABaseEntity, SensorEntity):
    def __init__(
        self,
        vehicle_feature: VehicleFeatures,
        icon: str | None,
        unit_of_measurement: str | None,
        state_class: SensorStateClass | None,
        *args: Any,
        device_class: SensorDeviceClass | None = None,
        display_precision: int | None = None,
        states: dict[str, str] | None = None,
        translation_key: str | None = None,
    ):
        super().__init__(*args)
        self._attr_icon = icon
        self._attr_state_class = state_class
        self._configured_device_class = device_class
        # Without one, Home Assistant infers two decimals for distances, durations and speed.
        if display_precision is None:
            display_precision = _DISPLAY_PRECISION.get(device_class)
        self._attr_suggested_display_precision = display_precision
        self._attr_translation_key = translation_key
        self._attr_options = list(dict.fromkeys(states.values())) if states else None
        self._states = states
        self._unit_of_measurement = unit_of_measurement
        self._vehicle_feature = vehicle_feature

    @property
    def device_class(self) -> SensorDeviceClass | None:
        device_class = self._configured_device_class
        if device_class is None:
            return None
        allowed_units = DEVICE_CLASS_UNITS.get(device_class)
        if allowed_units is not None and self.native_unit_of_measurement not in allowed_units:
            return None
        return device_class

    @property
    def native_value(self):
        feature = self.feature(self._vehicle_feature)
        if not isinstance(feature, Measurement) or feature.value is None:
            return None
        if self._vehicle_feature == VehicleFeatures.FuelLevel and isinstance(
            feature.value, (int, float)
        ):
            return min(100, max(0, feature.value))
        if self._states:
            return self._states.get(str(feature.value).lower())
        if self._configured_device_class == SensorDeviceClass.TIMESTAMP:
            return datetime.fromtimestamp(feature.value, UTC)
        if self._unit_of_measurement == UnitOfPressure.PSI and feature.unit:
            unit = _PRESSURE_UNITS.get(str(feature.unit).lower())
            if unit is None:
                return None
            if unit != UnitOfPressure.PSI:
                return PressureConverter.convert(feature.value, unit, UnitOfPressure.PSI)
        return feature.value

    @property
    def native_unit_of_measurement(self):
        if self._configured_device_class in (SensorDeviceClass.ENUM, SensorDeviceClass.TIMESTAMP):
            return None
        feature = self.feature(self._vehicle_feature)
        unit = feature.unit if isinstance(feature, Measurement) else None
        if self._vehicle_feature == VehicleFeatures.Speed:
            if not unit:
                return self._unit_of_measurement
            return _SPEED_UNITS.get(str(unit).strip().lower(), unit)
        if self._unit_of_measurement in (None, "MI_OR_KM"):
            if not unit:
                return None
            normalized = str(unit).strip().lower()
            if self._configured_device_class == SensorDeviceClass.DISTANCE:
                return _DISTANCE_UNITS.get(normalized, unit)
            if self._configured_device_class == SensorDeviceClass.DURATION:
                return _DURATION_UNITS.get(normalized, unit)
            return unit
        return self._unit_of_measurement or None

    @property
    def available(self):
        return super().available and isinstance(self.feature(self._vehicle_feature), Measurement)

    @property
    def extra_state_attributes(self):
        if self._states:
            feature = self.feature(self._vehicle_feature)
            return {"raw_value": feature.value if isinstance(feature, Measurement) else None}
        if self._vehicle_feature == VehicleFeatures.ChargeScheduleCount and self.vehicle:
            return {"schedules": self.vehicle.charge_settings.get("schedules", [])}
        return None
