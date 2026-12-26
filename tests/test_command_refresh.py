"""Command follow-ups poll only the requested vehicle and stop promptly."""

import asyncio
import types
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import payloads
import pytest
from common import (
    FakeVehicle,
    entity_id,
    make_17cy_vehicle,
    make_24mm_vehicle,
    make_vehicle,
    settle,
)
from ha_helpers import async_fire_time_changed
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.toyota_na import command_refresh
from custom_components.toyota_na.const import DOMAIN
from custom_components.toyota_na.exceptions import TokenExpired
from custom_components.toyota_na.vehicle import (
    ApiVehicleGeneration,
    RemoteRequestCommand,
)


async def press(hass, name):
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity_id(hass, "button", f"TESTVIN.{name}")},
        blocking=True,
    )


async def test_signalling_commands_send_without_a_followup_poll(hass, setup_vehicles):
    commands = {
        "sound_horn": RemoteRequestCommand.SoundHorn,
        "hazards_on": RemoteRequestCommand.HazardsOn,
        "hazards_off": RemoteRequestCommand.HazardsOff,
        "headlights_on": RemoteRequestCommand.HeadlightsOn,
        "find_vehicle": RemoteRequestCommand.VehicleFinder,
        "sound_buzzer": RemoteRequestCommand.SoundBuzzer,
    }
    vehicle = FakeVehicle(set(commands.values()))
    account = await setup_vehicles([vehicle])
    button = entity_id(hass, "button", "TESTVIN.Flash Hazards")
    device_id = er.async_get(hass).async_get(button).device_id
    polls = account.get_vehicles.await_count
    for service in commands:
        await hass.services.async_call(DOMAIN, service, {"vehicle": device_id}, blocking=True)
    await press(hass, "Flash Hazards")
    await settle(hass)
    assert vehicle.sent == [*commands.values(), RemoteRequestCommand.HazardsOn]
    assert account.get_vehicles.await_count == polls


async def test_engine_button_polls_until_started_without_account_polls_or_wakes(
    hass, setup_vehicles
):
    client = types.SimpleNamespace(
        remote_request_21mm=AsyncMock(),
        get_engine_status_21mm=AsyncMock(side_effect=[{"status": "OFF"}, {"status": "ON"}]),
    )
    vehicle = make_vehicle(client)
    other = FakeVehicle(set(), vin="OTHER")
    other.poll_engine_status = AsyncMock()
    account = await setup_vehicles([vehicle, other])
    refreshes = account.get_vehicles.await_count
    with patch.object(command_refresh, "ENGINE_STATUS_INTERVAL", 0):
        await press(hass, "Remote Start")
        await hass.async_block_till_done(wait_background_tasks=True)
    client.remote_request_21mm.assert_awaited_once()
    assert client.get_engine_status_21mm.await_count == 2
    running = entity_id(hass, "binary_sensor", "TESTVIN.Remote Start")
    assert hass.states.get(running).state == "on"
    assert account.get_vehicles.await_count == refreshes
    other.poll_engine_status.assert_not_awaited()


@pytest.mark.parametrize("status, count", [("ON", 4), ("OFF", 1)])
@pytest.mark.parametrize(
    "factory, generation, getter",
    [
        (make_17cy_vehicle, ApiVehicleGeneration.CY17, "get_engine_status_17cy"),
        (make_vehicle, ApiVehicleGeneration.CY17PLUS, "get_engine_status_17cyplus"),
        (make_vehicle, ApiVehicleGeneration.MM21, "get_engine_status_21mm"),
    ],
)
async def test_stop_followup_is_limited_even_if_status_never_changes(
    hass, setup_vehicles, factory, generation, getter, status, count
):
    read = AsyncMock(return_value={"status": status})
    client = types.SimpleNamespace(
        **{getter: read},
        remote_request_17cy=AsyncMock(),
        remote_request_17cyplus=AsyncMock(),
        remote_request_21mm=AsyncMock(),
    )
    vehicle = factory(client)
    vehicle._generation = generation
    account = await setup_vehicles([vehicle])
    refreshes = account.get_vehicles.await_count
    button = entity_id(hass, "button", "TESTVIN.Remote Stop")
    device_id = er.async_get(hass).async_get(button).device_id
    with patch.object(command_refresh, "ENGINE_STATUS_INTERVAL", 0):
        await hass.services.async_call(DOMAIN, "engine_stop", {"vehicle": device_id}, blocking=True)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert read.await_count == count
    assert account.get_vehicles.await_count == refreshes


@pytest.mark.parametrize(
    ("command", "method"),
    [
        (RemoteRequestCommand.DoorLock, "poll_vehicle_status"),
        (RemoteRequestCommand.EngineStart, "poll_engine_status"),
    ],
)
async def test_followup_stops_when_another_request_starts_reauth(
    hass, setup_vehicles, monkeypatch, command, method
):
    vehicle = make_vehicle()
    account = await setup_vehicles([vehicle])
    monkeypatch.setattr(command_refresh, "ENGINE_STATUS_INTERVAL", 0)

    async def interrupted():
        account.websocket.on_auth_error(TokenExpired())
        return False

    read = AsyncMock(side_effect=interrupted)
    monkeypatch.setattr(vehicle, method, read)
    await command_refresh.refresh_after_command(account.coordinator, vehicle.vin, command, delay=0)
    await hass.async_block_till_done()
    read.assert_awaited_once()


async def test_followup_does_not_treat_cached_engine_state_as_confirmation(hass, setup_vehicles):
    client = types.SimpleNamespace(
        remote_request_21mm=AsyncMock(), get_engine_status_21mm=AsyncMock(return_value={})
    )
    vehicle = make_vehicle(client)
    vehicle._parse_engine_status({"status": "ON"})
    await setup_vehicles([vehicle])
    with patch.object(command_refresh, "ENGINE_STATUS_INTERVAL", 0):
        await press(hass, "Remote Start")
        await hass.async_block_till_done(wait_background_tasks=True)
    assert client.get_engine_status_21mm.await_count == 4


async def test_missing_vehicle_or_elapsed_deadline_stops_followup(hass, setup_vehicles):
    vehicle = make_vehicle(types.SimpleNamespace(remote_request_21mm=AsyncMock()))
    vehicle.poll_engine_status = AsyncMock()
    account = await setup_vehicles([vehicle])
    with patch.object(command_refresh, "ENGINE_STATUS_TIMEOUT", 0):
        await press(hass, "Remote Start")
        await hass.async_block_till_done()
    # wait_for cancels an expired read before it is awaited, so check for any call.
    vehicle.poll_engine_status.assert_not_called()
    account.coordinator.async_set_updated_data([])
    await hass.async_block_till_done()
    # The button can't be pressed without its vehicle, so follow up as it would.
    await command_refresh.refresh_after_command(
        account.coordinator, vehicle.vin, RemoteRequestCommand.EngineStart
    )
    vehicle.poll_engine_status.assert_not_called()


async def test_unload_cancels_engine_followup(hass, setup_vehicles):
    vehicle = make_vehicle(types.SimpleNamespace(remote_request_21mm=AsyncMock()))
    vehicle.poll_engine_status = AsyncMock()
    account = await setup_vehicles([vehicle])
    await press(hass, "Remote Start")
    unloaded = await hass.config_entries.async_unload(account.entry.entry_id)
    # Past the follow-up's first wait, a task that wasn't cancelled would read now.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=100))
    async with asyncio.timeout(1):
        await hass.async_block_till_done()
    vehicle.poll_engine_status.assert_not_awaited()
    # A failed unload skips the coordinator's shutdown, so stop its timers here.
    await account.coordinator.async_shutdown()
    assert unloaded


async def test_stalled_engine_read_is_cancelled_at_the_followup_deadline(
    hass, setup_vehicles, freezer
):
    async def stall():
        freezer.tick(timedelta(seconds=command_refresh.ENGINE_STATUS_TIMEOUT))
        async_fire_time_changed(hass, dt_util.utcnow())
        await asyncio.sleep(0)
        pytest.fail("The engine read outlived its deadline")

    vehicle = make_vehicle(types.SimpleNamespace(remote_request_21mm=AsyncMock()))
    vehicle.poll_engine_status = AsyncMock(side_effect=stall)
    await setup_vehicles([vehicle])
    with patch.object(command_refresh, "ENGINE_STATUS_INTERVAL", 0):
        await press(hass, "Remote Stop")
        await hass.async_block_till_done(wait_background_tasks=True)
    vehicle.poll_engine_status.assert_awaited_once()


async def test_engine_followup_auth_error_starts_reauth_without_account_poll(hass, setup_vehicles):
    client = types.SimpleNamespace(
        remote_request_21mm=AsyncMock(),
        get_engine_status_21mm=AsyncMock(side_effect=TokenExpired()),
    )
    vehicle = make_vehicle(client)
    account = await setup_vehicles([vehicle])
    polls = account.get_vehicles.await_count
    with patch.object(command_refresh, "ENGINE_STATUS_INTERVAL", 0):
        await press(hass, "Remote Start")
        await hass.async_block_till_done()
    client.get_engine_status_21mm.assert_awaited_once()
    assert account.get_vehicles.await_count == polls
    account.websocket.stop.assert_awaited_once()
    assert hass.states.get(entity_id(hass, "button", "TESTVIN.Remote Start")).state == "unavailable"
    assert any(
        flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress()
    )


@pytest.mark.parametrize("button", [True, False])
async def test_refresh_waits_for_a_new_status_only_on_the_selected_car(
    hass, toyota, monkeypatch, button
):
    target = payloads.vehicle_entry("17CY", False)
    other = payloads.vehicle_entry("21MM", False)
    cloud, _ = await toyota([target, other])
    vin = target["vin"]
    refresh = entity_id(hass, "button", f"{vin}.Refresh Status")
    door = entity_id(hass, "binary_sensor", f"{vin}.Front Driver Door")
    assert hass.states.get(door).state == "off"
    cloud.requests.clear()
    original = cloud._rest
    replies = iter([payloads.rest_status(0), payloads.rest_status(1)])

    def delayed(method, path, vehicle):
        if path.endswith("/legacy/remote/status"):
            assert vehicle == vin
            return next(replies)
        return original(method, path, vehicle)

    monkeypatch.setattr(cloud, "_rest", delayed)
    cloud.telemetry[vin] = payloads.telemetry(1)
    if button:
        await hass.services.async_call("button", "press", {"entity_id": refresh}, blocking=True)
    else:
        device = er.async_get(hass).async_get(refresh).device_id
        await hass.services.async_call(DOMAIN, "refresh", {"vehicle": device}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(door).state == "on"
    assert hass.states.get(entity_id(hass, "sensor", f"{vin}.Odometer")).state == "12346"
    assert len(cloud.requested("/legacy/remote/refresh-status")) == 1
    assert len(cloud.requested("/legacy/remote/status")) == 2
    assert len(cloud.requested("/telemetry")) == 1
    assert not cloud.requested("/vehicle/guid")
    assert not cloud.requested("/remote/route/status")
    assert not cloud.requested("/notification/history")


@pytest.mark.parametrize("section", ["doors", "location", "engine", "charging", "vehicle"])
async def test_push_during_refresh_avoids_duplicate_status_read(hass, setup_vehicles, section):
    client = types.SimpleNamespace(
        graphql_get_vehicle_status=AsyncMock(), get_telemetry=AsyncMock(return_value={})
    )
    vehicle = make_24mm_vehicle(client)
    account = await setup_vehicles([vehicle])
    updated = "2026-12-10T12:00:00Z"
    door = {"driverSide": {"lock": {"status": "lock"}}}
    status = {
        "doors": {"vehicleState": {"lastUpdateDateTime": updated, "doors": door}},
        "location": {"location": {"lastUpdateDateTime": updated, "latitude": 1, "longitude": 2}},
        "engine": {"vehicleState": {"engine": {"lastUpdateDateTime": updated, "running": True}}},
        "charging": {
            "electric": {"charging": {"lastUpdateDateTime": updated, "chargingState": "charging"}}
        },
        "vehicle": {"lastUpdateDateTime": updated, "telemetry": {"odo": {"value": 15}}},
    }[section]

    async def wake():
        account.websocket.on_status(vehicle.vin, status)

    vehicle.poll_vehicle_refresh = wake
    await account.coordinator.async_refresh_vehicle(vehicle)
    await hass.async_block_till_done()
    assert vehicle.status_observed_at == dt_util.parse_datetime(updated)
    client.graphql_get_vehicle_status.assert_not_awaited()
    client.get_telemetry.assert_awaited_once()


async def test_refresh_accepts_new_location_only_status_but_not_separate_telemetry():
    vehicle = make_vehicle()
    vehicle._parse_vehicle_status(payloads.rest_status(0))
    previous = vehicle.status_observed_at
    vehicle._parse_telemetry({"lastTimestamp": "2026-12-10T12:00:00Z"})
    vehicle._parse_vehicle_status({"occurrenceDate": "2026-12-10T12:00:00Z", "vehicleStatus": []})
    assert vehicle.status_observed_at == previous
    vehicle._parse_vehicle_status(
        {
            "occurrenceDate": "2026-12-10T11:59:00Z",
            "latitude": 1,
            "longitude": 2,
        }
    )
    changed = vehicle.status_observed_at
    assert changed > previous
    vehicle._parse_vehicle_status(payloads.rest_status(0))
    assert vehicle.status_observed_at == changed


async def test_manual_refresh_stops_after_removal_or_reauth_and_times_out(
    hass, setup_vehicles, freezer
):
    vehicle = FakeVehicle(set())
    account = await setup_vehicles([vehicle])
    coordinator = account.coordinator
    vehicle.poll_vehicle_status = AsyncMock(side_effect=TokenExpired())
    coordinator.async_set_updated_data([])
    await command_refresh.follow_vehicle_refresh(coordinator, vehicle, None, delay=0)
    vehicle.poll_vehicle_status.assert_not_awaited()
    coordinator.async_set_updated_data([vehicle])

    async def stall():
        freezer.tick(timedelta(seconds=46))  # Leave the last quarter of the minute for other reads.
        async_fire_time_changed(hass, dt_util.utcnow())
        await asyncio.sleep(0)
        pytest.fail("The status read used up the time reserved for other readings")

    vehicle.poll_vehicle_status.side_effect = stall
    vehicle.read_after_refresh = AsyncMock()
    await command_refresh.follow_vehicle_refresh(coordinator, vehicle, None, delay=0)
    vehicle.poll_vehicle_status.assert_awaited_once()
    vehicle.read_after_refresh.assert_awaited_once()

    vehicle.poll_vehicle_status.side_effect = TokenExpired()
    await command_refresh.follow_vehicle_refresh(coordinator, vehicle, None, delay=0)
    assert coordinator.reauth_required
    await command_refresh.follow_vehicle_refresh(coordinator, vehicle, None, delay=0)
    assert vehicle.poll_vehicle_status.await_count == 2


async def test_manual_refresh_timeout_still_publishes_completed_reads(hass, setup_vehicles):
    async def stall(*args):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=1))
        await asyncio.sleep(0)
        pytest.fail("The engine read outlived the refresh deadline")

    client = types.SimpleNamespace(
        get_vehicle_status_21mm=AsyncMock(return_value=payloads.rest_status(1)),
        get_telemetry=AsyncMock(return_value=payloads.telemetry(1)),
        get_engine_status_21mm=AsyncMock(side_effect=stall),
    )
    vehicle = make_vehicle(client)
    vehicle._parse_telemetry(payloads.telemetry(0))
    hass.config.units = US_CUSTOMARY_SYSTEM
    account = await setup_vehicles([vehicle])
    sensor = entity_id(hass, "sensor", "TESTVIN.Odometer")
    assert hass.states.get(sensor).state == "12345"
    await command_refresh.follow_vehicle_refresh(account.coordinator, vehicle, None, delay=0)
    await hass.async_block_till_done()
    client.get_engine_status_21mm.assert_awaited_once()
    assert hass.states.get(sensor).state == "12346"
