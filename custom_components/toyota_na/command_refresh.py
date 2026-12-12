"""Bounded cloud reads after vehicle commands."""

import asyncio
import logging

from .exceptions import AuthError
from .vehicle import RemoteRequestCommand

_LOGGER = logging.getLogger(__name__)
ENGINE_STATUS_INTERVAL = 20
ENGINE_STATUS_TIMEOUT = 90
REFRESH_TIMEOUT = 60


async def _handle_auth_error(coordinator, err: AuthError) -> None:
    """Mark the coordinator as needing reauthentication without an extra full poll."""
    handler = getattr(coordinator, "handle_auth_error", None)
    if handler is not None:
        handler(err)
        return
    if coordinator.config_entry is not None:
        coordinator.config_entry.async_start_reauth_if_available(coordinator.hass)


async def follow_vehicle_refresh(coordinator, vehicle, previous, *, delay):
    """Wait for the selected vehicle's upload, without waking it again."""
    loop = asyncio.get_running_loop()
    start = loop.time()
    try:
        async with asyncio.timeout(REFRESH_TIMEOUT):
            # Check at 10, 25 and 40 seconds. Reserve the last quarter of the
            # minute for telemetry, electric status, engine and tires.
            status_deadline = start + REFRESH_TIMEOUT * 0.75
            for offset in (delay, 2.5 * delay, 4 * delay):
                await asyncio.sleep(max(0, start + offset - loop.time()))
                if coordinator.reauth_required or vehicle not in (coordinator.data or []):
                    return
                if vehicle.status_observed_at != previous:
                    break  # A push or a regular poll already delivered the upload.
                if loop.time() >= status_deadline:
                    break
                try:
                    async with asyncio.timeout_at(status_deadline):
                        await vehicle.poll_vehicle_status()
                except AuthError:
                    raise
                except Exception as err:
                    _LOGGER.debug("Post-refresh status read failed: %s", err)
                coordinator.async_update_listeners()
                if vehicle.status_observed_at != previous:
                    break
            if not coordinator.reauth_required and vehicle in (coordinator.data or []):
                await vehicle.read_after_refresh()
                coordinator.async_update_listeners()
    except AuthError as err:
        await _handle_auth_error(coordinator, err)
    except TimeoutError:
        _LOGGER.debug("Timed out waiting for refreshed vehicle data")
        # Other reads for this vehicle may already have completed.
        coordinator.async_update_listeners()


async def refresh_after_command(coordinator, vin=None, command=None, *, delay=10):
    if command in (
        RemoteRequestCommand.SoundHorn,
        RemoteRequestCommand.HazardsOn,
        RemoteRequestCommand.HazardsOff,
        RemoteRequestCommand.HeadlightsOn,
        RemoteRequestCommand.VehicleFinder,
        RemoteRequestCommand.SoundBuzzer,
    ):
        return
    try:
        if command in (RemoteRequestCommand.DoorLock, RemoteRequestCommand.DoorUnlock):
            for _ in range(3):
                await asyncio.sleep(delay)
                if coordinator.reauth_required:
                    return
                vehicle = next((item for item in coordinator.data or [] if item.vin == vin), None)
                if vehicle is None:
                    return
                try:
                    received = await vehicle.poll_vehicle_status()
                except AuthError as err:
                    await _handle_auth_error(coordinator, err)
                    return
                except Exception as err:
                    _LOGGER.debug("Post-command vehicle status failed: %s", err)
                    continue
                vehicle = next((item for item in coordinator.data or [] if item.vin == vin), None)
                if vehicle is None:
                    return
                coordinator.async_update_listeners()
                if received and vehicle.doors_locked is (command == RemoteRequestCommand.DoorLock):
                    return
            return
        if command in (RemoteRequestCommand.EngineStart, RemoteRequestCommand.EngineStop):
            vehicle = next((item for item in coordinator.data or [] if item.vin == vin), None)
            if vehicle is None:
                return
            if not vehicle.uses_appsync:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + ENGINE_STATUS_TIMEOUT
                for _ in range(4):
                    await asyncio.sleep(min(ENGINE_STATUS_INTERVAL, max(0, deadline - loop.time())))
                    remaining = deadline - loop.time()
                    vehicle = next(
                        (item for item in coordinator.data or [] if item.vin == vin), None
                    )
                    if remaining <= 0 or vehicle is None or coordinator.reauth_required:
                        return
                    try:
                        running = await asyncio.wait_for(
                            vehicle.poll_engine_status(), min(20, remaining)
                        )
                    except AuthError as err:
                        await _handle_auth_error(coordinator, err)
                        return
                    except Exception as err:
                        _LOGGER.debug("Post-command engine status failed: %s", err)
                        continue
                    coordinator.async_update_listeners()
                    if running is (command == RemoteRequestCommand.EngineStart):
                        return
                return
        await asyncio.sleep(delay)
        if not coordinator.reauth_required:
            await coordinator.async_request_refresh()
    except Exception as err:
        _LOGGER.debug("Post-command refresh failed: %s", err)
