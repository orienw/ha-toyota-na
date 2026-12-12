import logging
from typing import Any, cast

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ToyotaCoordinator
from .base_entity import ToyotaNABaseEntity, vehicle_entity_unique_id
from .const import BINARY_SENSORS, DOMAIN, HEALTH_BINARY_SENSORS
from .entity_discovery import setup_entity_discovery
from .health_helpers import health_reading
from .vehicle import VehicleFeatures
from .vehicle_values import Opening, RemoteStart

_LOGGER = logging.getLogger(__name__)

# Tailgate state arrives in the Trunk feature. Name its sensors after the
# tailgate, like Toyota's app, and replace the trunk-named entities.
_BACKDOOR_SENSOR_NAMES: dict[str | None, dict[str, str]] = {
    "tailgate": {"Trunk": "Tailgate", "Trunk Door Lock": "Tailgate Lock"},
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_devices: AddEntitiesCallback,
):
    """Set up the binary_sensor platform."""
    coordinator: ToyotaCoordinator = config_entry.runtime_data.coordinator
    registry = er.async_get(hass)

    def discover_binary_sensors():
        for vehicle in coordinator.data or []:
            yield ToyotaDataUpdateProblem(coordinator, "Data Update Problem", vehicle.vin)
            if vehicle.electric:
                yield ToyotaPluggedIn(coordinator, "Plugged In", vehicle.vin)
            backdoor_type = getattr(vehicle, "backdoor_type", None)
            sensor_names = _BACKDOOR_SENSOR_NAMES.get(
                backdoor_type.lower() if isinstance(backdoor_type, str) else None,
                {},
            )
            for entity_config in BINARY_SENSORS:
                if vehicle.electric is False and cast(bool, entity_config["electric"]):
                    continue
                feature = cast(VehicleFeatures, entity_config["feature"])
                name = cast(str, entity_config["name"])
                if name in sensor_names:
                    stale_entity_id = registry.async_get_entity_id(
                        "binary_sensor",
                        DOMAIN,
                        vehicle_entity_unique_id(vehicle.vin, name),
                    )
                    if stale_entity_id is not None:
                        _LOGGER.info(
                            "Replacing %s with %s for backdoor type %s",
                            stale_entity_id,
                            sensor_names[name],
                            backdoor_type,
                        )
                        registry.async_remove(stale_entity_id)
                    name = sensor_names[name]
                if vehicle.features.get(feature) is None:
                    continue
                yield ToyotaBinarySensor(
                    feature,
                    cast(str | None, entity_config.get("icon")),
                    cast(BinarySensorDeviceClass, entity_config["device_class"]),
                    coordinator,
                    name,
                    vehicle.vin,
                )
            for config in HEALTH_BINARY_SENSORS:
                if health_reading(vehicle, config["features"], config["value"]) is not None:
                    yield ToyotaHealthBinarySensor(config, coordinator, config["name"], vehicle.vin)

    setup_entity_discovery(
        config_entry,
        coordinator,
        async_add_devices,
        discover_binary_sensors,
    )


class ToyotaPluggedIn(ToyotaNABaseEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.PLUG

    @property
    def available(self):
        return super().available and self.vehicle is not None and self.vehicle.electric

    @property
    def is_on(self):
        return self.vehicle.plugged_in if self.vehicle else None


class ToyotaDataUpdateProblem(ToyotaNABaseEntity, BinarySensorEntity):
    """A previously working source has stopped answering polls."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self):
        return super().available and self.vehicle is not None

    @property
    def is_on(self):
        vehicle = self.vehicle
        return vehicle is not None and any(read.problem for read in vehicle.read_status.values())

    @property
    def extra_state_attributes(self):
        vehicle = self.vehicle
        if vehicle is None:
            return None
        # Keep routine poll timestamps out of the recorder.
        failed = {
            name: read.last_success for name, read in vehicle.read_status.items() if read.problem
        }
        return {"failed_sources": list(failed), "last_success": failed}


class ToyotaBinarySensor(ToyotaNABaseEntity, BinarySensorEntity):
    _device_class: BinarySensorDeviceClass | str
    _vehicle_feature: VehicleFeatures

    def __init__(
        self,
        vehicle_feature: VehicleFeatures,
        icon: str | None,
        device_class: BinarySensorDeviceClass | str,
        *args: Any,
    ):
        super().__init__(*args)
        self._attr_icon = icon
        self._device_class = device_class
        self._vehicle_feature = vehicle_feature

    @property
    def device_class(self):
        return self._device_class

    @property
    def is_on(self):
        sensor = self.feature(self._vehicle_feature)

        if self.device_class == BinarySensorDeviceClass.LOCK:
            if isinstance(sensor, Opening):
                return None if sensor.locked is None else not sensor.locked
            return None
        if isinstance(sensor, Opening):
            return None if sensor.closed is None else not sensor.closed
        if isinstance(sensor, RemoteStart) and self.device_class == BinarySensorDeviceClass.RUNNING:
            return sensor.on

    @property
    def extra_state_attributes(self):
        if self._vehicle_feature == VehicleFeatures.RemoteStartStatus:
            remote_start = cast(
                RemoteStart,
                self.feature(self._vehicle_feature),
            )
            if (
                remote_start is not None
                and remote_start.time_left is not None
                and remote_start.start_time is not None
            ):
                attributes = {
                    "end_time": remote_start.end_time,
                    "start_time": remote_start.start_time,
                    "total_runtime": remote_start.timer,
                }
                # A finished session has no time left, and a poll can lag a session's end.
                if remote_start.on:
                    attributes["minutes_remaining"] = max(0, remote_start.time_left)
                return attributes

    @property
    def available(self):
        if not super().available:
            return False
        sensor = self.feature(self._vehicle_feature)
        if sensor is None:
            return False
        if self.device_class == BinarySensorDeviceClass.LOCK:
            return isinstance(sensor, Opening) and sensor.locked is not None
        if self.device_class == BinarySensorDeviceClass.DOOR and isinstance(sensor, Opening):
            return sensor.closed is not None
        return True


class ToyotaHealthBinarySensor(ToyotaNABaseEntity, BinarySensorEntity):
    def __init__(self, config, *args):
        super().__init__(*args)
        self._config = config
        self._attr_icon = config["icon"]
        self._attr_device_class = config["device_class"]

    @property
    def device_class(self):
        return self._attr_device_class

    @property
    def available(self):
        return super().available and self.is_on is not None

    @property
    def is_on(self):
        return health_reading(self.vehicle, self._config["features"], self._config["value"])

    @property
    def extra_state_attributes(self):
        attributes = self._config.get("attributes")
        return (
            health_reading(self.vehicle, self._config["features"], attributes)
            if attributes
            else None
        )
