from typing import Any, cast

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ToyotaCoordinator
from .base_entity import ToyotaNABaseEntity
from .const import COMMAND_BUTTONS
from .entity_discovery import setup_entity_discovery
from .vehicle import RemoteRequestCommand


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up vehicle command buttons."""
    coordinator: ToyotaCoordinator = config_entry.runtime_data.coordinator

    def discover_buttons():
        for vehicle in coordinator.data or []:
            if not vehicle.subscribed:
                continue
            for config in COMMAND_BUTTONS:
                command = cast(RemoteRequestCommand, config["command"])
                if vehicle.supports_command(command):
                    yield ToyotaCommandButton(
                        command,
                        cast(str, config["icon"]),
                        coordinator,
                        cast(str, config["name"]),
                        vehicle.vin,
                    )
            if vehicle.supports_command(RemoteRequestCommand.Refresh):
                yield ToyotaRefreshButton(coordinator, "Refresh Status", vehicle.vin)

    setup_entity_discovery(
        config_entry,
        coordinator,
        async_add_entities,
        discover_buttons,
    )


class ToyotaCommandButton(ToyotaNABaseEntity, ButtonEntity):
    """Send a capability-gated remote command."""

    def __init__(
        self,
        command: RemoteRequestCommand,
        icon: str,
        *args: Any,
    ) -> None:
        super().__init__(*args)
        self._command = command
        self._attr_icon = icon

    @property
    def available(self) -> bool:
        vehicle = self.vehicle
        return (
            super().available
            and vehicle is not None
            and vehicle.subscribed
            and vehicle.supports_command(self._command)
        )

    async def async_press(self) -> None:
        """Send the command and schedule a status poll."""
        vehicle = self.vehicle
        if vehicle is None:
            return
        await self.coordinator.async_send_command(vehicle, self._command)


class ToyotaRefreshButton(ToyotaNABaseEntity, ButtonEntity):
    """Request fresh vehicle status."""

    _attr_icon = "mdi:refresh"

    @property
    def available(self) -> bool:
        vehicle = self.vehicle
        return (
            super().available
            and vehicle is not None
            and vehicle.supports_command(RemoteRequestCommand.Refresh)
        )

    async def async_press(self) -> None:
        """Request a vehicle refresh and schedule a status poll."""
        vehicle = self.vehicle
        if vehicle is None:
            return
        await self.coordinator.async_refresh_vehicle(vehicle)
