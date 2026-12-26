import asyncio
import logging
from typing import Any

from homeassistant.components.lock import (
    LockEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ToyotaCoordinator
from .base_entity import ToyotaNABaseEntity
from .command_refresh import refresh_after_command
from .const import COMMAND_REFRESH_DELAY
from .entity_discovery import setup_entity_discovery
from .service_helpers import translate_service_errors
from .vehicle import RemoteRequestCommand
from .wake_policy import record_vehicle_wake

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_devices: AddEntitiesCallback,
):
    """Set up the lock platform."""
    coordinator: ToyotaCoordinator = config_entry.runtime_data.coordinator

    def discover_locks():
        for vehicle in coordinator.data or []:
            if vehicle.subscribed is False or not (
                vehicle.supports_command(RemoteRequestCommand.DoorLock)
                and vehicle.supports_command(RemoteRequestCommand.DoorUnlock)
            ):
                continue
            yield ToyotaLock(
                config_entry,
                coordinator,
                "",
                vehicle.vin,
            )

    setup_entity_discovery(
        config_entry,
        coordinator,
        async_add_devices,
        discover_locks,
    )


class ToyotaLock(ToyotaNABaseEntity, LockEntity):
    @property
    def name(self):
        """Use the vehicle name for its primary lock entity."""
        return None

    def __init__(
        self,
        config_entry: ConfigEntry,
        *args: Any,
    ):
        super().__init__(*args)
        self._config_entry = config_entry
        # Commands still in progress by ID, oldest first.
        self._commands: dict[int, RemoteRequestCommand] = {}
        self._command_id = 0

    @property
    def _requested_command(self) -> RemoteRequestCommand | None:
        return next(reversed(self._commands.values()), None)

    @property
    def icon(self):
        return "mdi:car-key"

    @property
    def is_locked(self):
        if self.vehicle is None:
            return None

        return self.vehicle.doors_locked

    @property
    def is_locking(self):
        return self._requested_command == RemoteRequestCommand.DoorLock and self.is_locked is False

    @property
    def is_unlocking(self):
        return self._requested_command == RemoteRequestCommand.DoorUnlock and self.is_locked is True

    async def async_lock(self, **kwargs):
        """Lock all or specified locks. A code to lock the lock with may optionally be specified."""
        await self.toggle_lock(RemoteRequestCommand.DoorLock)

    async def async_unlock(self, **kwargs):
        """Unlock all or specified locks. A code to unlock the lock with may optionally be specified."""
        await self.toggle_lock(RemoteRequestCommand.DoorUnlock)

    async def toggle_lock(self, command: RemoteRequestCommand):
        """Set the lock state via the provided command."""
        if self.vehicle is not None:
            self._command_id += 1
            command_id = self._command_id
            self._commands[command_id] = command
            self.async_write_ha_state()
            try:
                with translate_service_errors(self.coordinator):
                    await self.vehicle.send_command(command)
            except Exception, asyncio.CancelledError:
                self._commands.pop(command_id, None)
                self.async_write_ha_state()
                raise
            record_vehicle_wake(self.hass, self._config_entry, self.vin)
            self.coordinator.schedule_background_task(self._background_refresh(command_id, command))

    async def _background_refresh(self, command_id, command):
        """Refresh coordinator state after a remote command."""
        try:
            await refresh_after_command(
                self.coordinator, self.vin, command, delay=COMMAND_REFRESH_DELAY
            )
        except Exception as err:
            _LOGGER.debug("Post-command refresh failed: %s", err)
        finally:
            self._commands = {
                key: value for key, value in self._commands.items() if key > command_id
            }
            self.async_write_ha_state()

    @property
    def available(self):
        vehicle = self.vehicle
        return (
            super().available
            and vehicle is not None
            and vehicle.subscribed
            and vehicle.supports_command(RemoteRequestCommand.DoorLock)
            and vehicle.supports_command(RemoteRequestCommand.DoorUnlock)
        )
