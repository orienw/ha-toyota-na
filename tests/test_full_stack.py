"""The real integration against a fake Toyota cloud, faked only at the aiohttp session.

Other integration tests replace the client, vehicles or WebSocket handler. These run all of them,
so they catch the seams between those parts: sign-in recovery, reauthentication and live updates.
"""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import aiohttp
import payloads
import pytest
from common import entity_id, poll
from ha_helpers import async_fire_time_changed
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.script import Script
from homeassistant.util import dt as dt_util
from toyota_cloud import Response, pause_token_refresh

from custom_components import toyota_na
from custom_components.toyota_na import command_refresh
from custom_components.toyota_na.vehicle import RemoteRequestCommand

APPSYNC_EV = payloads.vehicle_entry("24MM", True)
APPSYNC_GAS = payloads.vehicle_entry("24MM", False)
REST_GAS = payloads.vehicle_entry("21MM", False)
LEGACY_GAS = payloads.vehicle_entry("17CY", False)


def odometer(hass, vehicle):
    return hass.states.get(entity_id(hass, "sensor", f"{vehicle['vin']}.Odometer")).state


def reauth_started(hass):
    return any(
        flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress()
    )


def pushed_status(vin, odometer_miles):
    status = payloads.graphql_status(0, vin)
    status["lastUpdateDateTime"] = "2026-09-15T13:00:00Z"
    status["telemetry"]["lastUpdateDateTime"] = "2026-09-15T13:00:00Z"
    status["telemetry"]["odo"] = {"value": odometer_miles, "unit": "mi"}
    return status


async def test_appsync_vehicle_reads_and_follows_live_updates(hass, toyota):
    cloud, _ = await toyota([APPSYNC_EV])
    assert odometer(hass, APPSYNC_EV) == "12345"
    assert not cloud.socket.closed
    assert APPSYNC_EV["vin"] in cloud.subscriptions
    assert cloud.requested(operation="ConfirmSubscriptionStatus")

    cloud.push_status(APPSYNC_EV["vin"], pushed_status(APPSYNC_EV["vin"], 20000))
    await hass.async_block_till_done()
    assert odometer(hass, APPSYNC_EV) == "20000"


async def test_an_engine_push_is_not_replayed_after_rest_reports_it_stopped(hass, toyota):
    cloud, entry = await toyota([REST_GAS])
    vin = REST_GAS["vin"]
    engine = entity_id(hass, "binary_sensor", f"{vin}.Remote Start")
    assert hass.states.get(engine).state == "off"

    cloud.push_status(
        vin,
        {
            "vin": vin,
            "lastUpdateDateTime": "2026-09-15T13:00:00Z",
            "vehicleState": {"engine": {"running": True}},
        },
    )
    await hass.async_block_till_done()
    assert hass.states.get(engine).state == "on"

    cloud.engine_status[vin] = payloads.engine_status(1)
    await poll(hass, entry)
    assert hass.states.get(engine).state == "off"
    cloud.engine_status[vin] = None
    await poll(hass, entry)
    assert hass.states.get(engine).state == "off"


@pytest.mark.parametrize("car", [REST_GAS, APPSYNC_GAS], ids=["21MM", "24MM"])
async def test_vehicle_running_covers_a_drive_that_is_not_a_remote_start(hass, toyota, car):
    cloud, entry = await toyota([car])
    vin = car["vin"]

    async def drive(minute, running):
        cloud.push_status(
            vin,
            {
                "vin": vin,
                "vehicleState": {
                    "engine": {
                        "running": running,
                        "lastUpdateBy": "IgOnOff",
                        "lastUpdateDateTime": f"2026-09-15T13:{minute}:00Z",
                    }
                },
            },
        )
        await hass.async_block_till_done()

    def states():
        return [
            hass.states.get(entity_id(hass, "binary_sensor", f"{vin}.{name}")).state
            for name in ("Vehicle Running", "Remote Start")
        ]

    await drive(10, True)
    assert states() == ["on", "off"]
    # REST engine status still says no remote start is active.
    await poll(hass, entry)
    assert states() == ["on", "off"]
    await drive(20, False)
    assert states() == ["off", "off"]


async def test_a_lock_push_is_not_replayed_over_a_read_with_the_same_timestamp(hass, toyota):
    cloud, entry = await toyota([APPSYNC_GAS])
    vin = APPSYNC_GAS["vin"]
    lock = entity_id(hass, "binary_sensor", f"{vin}.Front Driver Door Lock")
    assert hass.states.get(lock).state == "off"

    updated = "2026-09-15T13:00:00Z"
    cloud.push_status(
        vin,
        {
            "vin": vin,
            "vehicleState": {
                "lastUpdateDateTime": updated,
                "doors": {"driverSide": {"lock": {"status": "unlock"}}},
            },
        },
    )
    await hass.async_block_till_done()
    assert hass.states.get(lock).state == "on"

    status = payloads.graphql_status(0, vin)
    status["vehicleState"]["lastUpdateDateTime"] = updated
    cloud.graphql_status[vin] = status
    await poll(hass, entry)
    assert hass.states.get(lock).state == "off"
    cloud.graphql_status[vin] = None
    await poll(hass, entry)
    assert hass.states.get(lock).state == "off"


async def test_rest_vehicle_reads_into_entities(hass, toyota):
    cloud, entry = await toyota([REST_GAS])
    assert odometer(hass, REST_GAS) == "12345"
    door = entity_id(hass, "binary_sensor", f"{REST_GAS['vin']}.Front Driver Door")
    assert hass.states.get(door).state == "off"
    assert cloud.requested("/v1/remote/route/status")
    # The tire endpoint's newer reading replaces telemetry's 240 kPa.
    tire = entity_id(hass, "sensor", f"{REST_GAS['vin']}.Front Driver Tire")
    assert hass.states.get(tire).state == "36"
    warning = entity_id(
        hass, "binary_sensor", f"{REST_GAS['vin']}.Front Driver Tire Pressure Warning"
    )
    assert hass.states.get(warning).state == "off"

    # Toyota nests some route responses under "status".
    cloud.rest_status[REST_GAS["vin"]] = {"status": payloads.rest_status(1)}
    cloud.telemetry[REST_GAS["vin"]] = payloads.telemetry(1)
    await poll(hass, entry)
    assert hass.states.get(door).state == "on"
    assert odometer(hass, REST_GAS) == "12346"


async def test_vehicle_without_live_updates_reads_without_a_socket(hass, toyota):
    cloud, _ = await toyota([LEGACY_GAS])
    assert odometer(hass, LEGACY_GAS) == "12345"
    door = entity_id(hass, "binary_sensor", f"{LEGACY_GAS['vin']}.Front Driver Door")
    assert hass.states.get(door).state == "off"
    assert cloud.requested("/v2/legacy/remote/status")
    assert cloud.sockets == []


async def test_revoked_access_token_is_refreshed_and_the_read_retried(hass, toyota):
    cloud, entry = await toyota([REST_GAS])
    cloud.revoke_access_token()
    cloud.telemetry[REST_GAS["vin"]] = payloads.telemetry(1)

    await poll(hass, entry)

    assert cloud.refreshes == 1
    assert entry.data["tokens"]["access_token"] == "access-1"
    assert odometer(hass, REST_GAS) == "12346"
    assert not reauth_started(hass)


@pytest.fixture
def pending_refresh():
    with pause_token_refresh() as events:
        yield events


@pytest.mark.parametrize(
    ("action", "expected_token"),
    [("shutdown", "refresh-1"), ("reload", "refresh-1"), ("reauth", "new-session")],
)
async def test_session_saved_when_a_poll_is_interrupted_during_token_refresh(
    hass, hass_storage, toyota, pending_refresh, monkeypatch, action, expected_token
):
    if action == "reload":
        # A reload can wait for the HTTP request even past HA's shutdown deadline.
        monkeypatch.setattr(toyota_na, "SHUTDOWN_REFRESH_TIMEOUT", 0)
    cloud, entry = await toyota([LEGACY_GAS])
    issued, deliver = pending_refresh
    cloud.revoke_access_token()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=11))
    await asyncio.wait_for(issued.wait(), 1)

    auth = entry.runtime_data.client.auth

    async def finish_refresh():
        # Hold the replacement token until the old session starts shutting down.
        async with asyncio.timeout(1):
            while not auth._stopping:
                await asyncio.sleep(0)
        deliver.set()

    async with asyncio.TaskGroup() as group:
        group.create_task(finish_refresh())
        if action == "reauth":
            tokens = {**entry.data["tokens"], "refresh_token": "new-session"}
            hass.config_entries.async_update_entry(entry, data={**entry.data, "tokens": tokens})
            assert await hass.config_entries.async_unload(entry.entry_id)
        elif action == "reload":
            assert await hass.config_entries.async_reload(entry.entry_id)
            assert (
                entry.runtime_data.client.auth.get_tokens()["refresh_token"] == cloud.refresh_token
            )
        await hass.async_stop(force=True)

    assert cloud.refreshes == 1
    assert entry.data["tokens"]["refresh_token"] == expected_token
    [saved] = hass_storage["core.config_entries"]["data"]["entries"]
    assert saved["entry_id"] == entry.entry_id
    assert saved["data"]["tokens"] == entry.data["tokens"]


async def test_setup_timeout_during_a_token_refresh_keeps_the_session(
    hass, toyota, pending_refresh
):
    cloud, entry = await toyota([LEGACY_GAS])
    assert await hass.config_entries.async_unload(entry.entry_id)
    issued, deliver = pending_refresh
    cloud.revoke_access_token()
    setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
    await asyncio.wait_for(issued.wait(), 1)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=toyota_na.FIRST_REFRESH_TIMEOUT)
    )
    await asyncio.sleep(0)
    assert not setup.done()
    deliver.set()
    assert not await setup
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.data["tokens"]["refresh_token"] == cloud.refresh_token
    assert await hass.config_entries.async_reload(entry.entry_id)

    assert not reauth_started(hass)
    assert cloud.refreshes == 1
    assert entry.data["tokens"]["refresh_token"] == cloud.refresh_token


async def assert_session_survives_cancellation(hass, entry, cloud, deliver):
    deliver.set()
    await poll(hass, entry)
    assert entry.runtime_data.coordinator.last_update_success
    assert not reauth_started(hass)
    assert cloud.refreshes == 1
    assert entry.data["tokens"]["refresh_token"] == cloud.refresh_token


async def test_socket_drop_during_subscription_retry_keeps_the_session(
    hass, toyota, pending_refresh
):
    cloud, entry = await toyota([APPSYNC_EV])
    issued, deliver = pending_refresh
    vin = APPSYNC_EV["vin"]
    handler = entry.runtime_data.ws_handler
    handler._retry_delays[vin] = 0
    cloud.revoke_access_token()
    cloud.socket._put(
        {
            "type": "error",
            "id": cloud.subscriptions[vin],
            "payload": {"errors": [{"errorType": "APPSYNC-AUTH-403", "message": "Unauthorized"}]},
        }
    )
    await asyncio.wait_for(issued.wait(), 1)
    retry = handler._retry_tasks[vin]
    await cloud.socket.close()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(retry, 1)

    await assert_session_survives_cancellation(hass, entry, cloud, deliver)


async def test_stopping_a_script_cancels_the_command_but_keeps_the_session(
    hass, toyota, pending_refresh
):
    cloud, entry = await toyota([LEGACY_GAS])
    issued, deliver = pending_refresh
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    action = {"action": "toyota_na.door_lock", "data": {"vehicle": device.id}}
    script = Script(hass, cv.SCRIPT_SCHEMA([action]), "Lock doors", "script")
    entry.runtime_data.client.auth._expires_at = 0
    run = hass.async_create_task(script.async_run(context=Context()))
    await asyncio.wait_for(issued.wait(), 1)
    await asyncio.wait_for(script.async_stop(), 1)
    with pytest.raises(asyncio.CancelledError):
        await run

    await assert_session_survives_cancellation(hass, entry, cloud, deliver)
    assert not cloud.requested("/legacy/remote/command")


@pytest.mark.parametrize("action", ["disable", "remove", "reload"])
@pytest.mark.parametrize("car", [REST_GAS, APPSYNC_GAS], ids=["21MM", "24MM"])
async def test_unloading_during_manual_refresh_stops_before_the_wake(hass, toyota, car, action):
    cloud, entry = await toyota([car])
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    waiting, answer = asyncio.Event(), asyncio.Event()
    read_text = Response.text

    async def delay_confirmation(response):
        body = await read_text(response)
        if "confirmSubscriptionStatus" in body and not waiting.is_set():
            waiting.set()
            await answer.wait()
        return body

    with patch.object(Response, "text", delay_confirmation):
        refresh = hass.async_create_task(
            hass.services.async_call("toyota_na", "refresh", {"vehicle": device.id}, blocking=True)
        )
        await asyncio.wait_for(waiting.wait(), 1)
        if action == "disable":
            # The reply can arrive while Home Assistant is still unloading platforms.
            entry.async_on_unload(entry.async_on_state_change(answer.set))
            await hass.config_entries.async_set_disabled_by(
                entry.entry_id, ConfigEntryDisabler.USER
            )
        elif action == "remove":
            await hass.config_entries.async_remove(entry.entry_id)
        else:
            assert await hass.config_entries.async_reload(entry.entry_id)
        answer.set()
        with pytest.raises(HomeAssistantError, match="unloaded"):
            await refresh
        await hass.async_block_till_done(wait_background_tasks=True)

    assert not cloud.requested(operation="RefreshVehicleStatus")
    assert not cloud.requested("/remote/route/refresh-status")
    assert "last_vehicle_wakes" not in entry.data


@pytest.mark.parametrize("source", ["engine", "vehicle"])
async def test_followup_timeout_keeps_the_session(
    hass, toyota, pending_refresh, monkeypatch, source
):
    cloud, entry = await toyota([LEGACY_GAS])
    issued, deliver = pending_refresh
    coordinator = entry.runtime_data.coordinator
    [vehicle] = coordinator.data
    entry.runtime_data.client.auth._expires_at = 0
    if source == "engine":
        monkeypatch.setattr(command_refresh, "ENGINE_STATUS_INTERVAL", 0)
        followup = command_refresh.refresh_after_command(
            coordinator, vehicle.vin, RemoteRequestCommand.EngineStart
        )
    else:
        followup = command_refresh.follow_vehicle_refresh(
            coordinator, vehicle, vehicle.status_observed_at, delay=0
        )

    task = asyncio.create_task(followup)
    await asyncio.wait_for(issued.wait(), 1)
    # Cross both the per-read and overall deadlines while Toyota holds the reply.
    now = hass.loop.time
    with patch.object(hass.loop, "time", lambda: now() + 91):
        async_fire_time_changed(hass, dt_util.utcnow())
        await asyncio.wait_for(task, 1)
    await assert_session_survives_cancellation(hass, entry, cloud, deliver)


async def test_revoked_access_token_is_refreshed_and_live_updates_resume(hass, toyota):
    cloud, entry = await toyota([APPSYNC_EV, APPSYNC_GAS])
    vin = APPSYNC_EV["vin"]
    entry.runtime_data.ws_handler._retry_delays[vin] = 0  # retry at once
    # The connection outlives its first token: a poll replaces it before Toyota revokes again.
    cloud.revoke_access_token()
    await poll(hass, entry)
    cloud.revoke_access_token()

    # Toyota ends one subscription, then refuses the old token when it is started again.
    ended = cloud.subscriptions[vin]
    cloud.socket._put({"type": "complete", "id": ended})
    async with asyncio.timeout(1):
        while cloud.subscriptions[vin] == ended:
            await asyncio.sleep(0)

    assert cloud.refreshes == 2
    assert cloud.subscriptions[vin] != ended
    cloud.push_status(vin, pushed_status(vin, 20000))
    cloud.push_status(APPSYNC_GAS["vin"], pushed_status(APPSYNC_GAS["vin"], 30000))
    await hass.async_block_till_done()
    assert odometer(hass, APPSYNC_EV) == "20000"
    # The other vehicle's subscription was never interrupted.
    assert odometer(hass, APPSYNC_GAS) == "30000"
    assert not cloud.socket.closed
    assert not reauth_started(hass)


async def test_failed_token_refresh_starts_reauth_and_stops_live_updates(hass, toyota):
    cloud, entry = await toyota([APPSYNC_EV])
    cloud.revoke_access_token(refresh_works=False)

    await poll(hass, entry)

    assert odometer(hass, APPSYNC_EV) == "unavailable"
    assert reauth_started(hass)
    assert cloud.socket.closed
    assert not entry.runtime_data.ws_handler.is_connected


async def test_vehicle_toyota_refuses_keeps_the_account_signed_in(hass, toyota):
    cloud, entry = await toyota([APPSYNC_EV, APPSYNC_GAS])
    refusal = ("POST", "GetVehicleStatus", APPSYNC_EV["vin"])
    cloud.refused_requests.add(refusal)
    cloud.graphql_status[APPSYNC_GAS["vin"]] = pushed_status(APPSYNC_GAS["vin"], 30000)

    await poll(hass, entry)
    # Success for a different operation or another VIN does not re-arm the refresh.
    await entry.runtime_data.client.graphql_confirm_subscription(APPSYNC_EV["vin"])
    await poll(hass, entry)

    # The refusal looks like a rejected token, so the client refreshes once, then gives up.
    assert cloud.refreshes == 1
    assert not reauth_started(hass)
    assert odometer(hass, APPSYNC_GAS) == "30000"
    assert odometer(hass, APPSYNC_EV) == "12345"
    assert not cloud.socket.closed
    cloud.refused_requests.remove(refusal)
    await poll(hass, entry)
    cloud.refused_requests.add(refusal)
    await poll(hass, entry)
    assert cloud.refreshes == 2


async def test_rest_refusals_refresh_once_per_vehicle_and_endpoint(hass, toyota):
    cloud, entry = await toyota([REST_GAS, LEGACY_GAS])
    telemetry = ("GET", "/oneapi/v2/telemetry", REST_GAS["vin"])
    tire_path = "/oneapi/v1/telemetry/tires/pressure"
    cloud.refused_requests.update({telemetry, ("GET", tire_path, REST_GAS["vin"])})
    await poll(hass, entry)
    await poll(hass, entry)
    assert cloud.refreshes == 2

    cloud.refused_requests.add(("GET", tire_path, LEGACY_GAS["vin"]))
    await poll(hass, entry)
    assert cloud.refreshes == 3
    cloud.refused_requests.remove(telemetry)
    await poll(hass, entry)
    cloud.refused_requests.add(telemetry)
    await poll(hass, entry)
    assert cloud.refreshes == 4
    assert not reauth_started(hass)


async def test_refused_notification_history_refreshes_once(hass, toyota):
    cloud, entry = await toyota([REST_GAS])
    cloud.refused_requests.add(("GET", "/oneapi/v2/notification/history", None))
    for _ in range(3):
        await poll(hass, entry)
        assert entry.runtime_data.coordinator.last_update_success
        assert cloud.refreshes == 1


@pytest.mark.parametrize("transport", ["REST", "GraphQL"])
async def test_refused_writes_wait_for_user_retries_and_recover_after_success(toyota, transport):
    cloud, entry = await toyota([APPSYNC_EV])
    client = entry.runtime_data.client
    vin = APPSYNC_EV["vin"]
    if transport == "REST":
        refusal = ("PUT", "/v1/remote/route/climate-settings", vin)
        requests = {"path": refusal[1]}

        def send():
            return client.update_climate_settings(vin, "24MM", {"settingsOn": True})

        error = aiohttp.ClientResponseError
    else:
        refusal = ("POST", "RefreshVehicleStatus", vin)
        requests = {"operation": refusal[1]}

        def send():
            return client.graphql_refresh_status(vin)

        error = RuntimeError

    cloud.refused_requests.add(refusal)
    before = len(cloud.requested(**requests))
    with pytest.raises(RuntimeError, match="Credentials were refreshed"):
        await send()
    assert cloud.refreshes == 1
    # Another endpoint can rotate the token before the next explicit command.
    cloud.revoke_access_token()
    await client.get_user_vehicle_list()
    assert cloud.refreshes == 2
    for _ in range(2):
        with pytest.raises(error):
            await send()
    assert cloud.refreshes == 2
    assert len(cloud.requested(**requests)) == before + 3
    cloud.refused_requests.remove(refusal)
    await send()
    cloud.refused_requests.add(refusal)
    with pytest.raises(RuntimeError, match="Credentials were refreshed"):
        await send()
    assert cloud.refreshes == 3
    assert len(cloud.requested(**requests)) == before + 5


async def test_sign_in_failure_during_an_action_stops_live_updates(hass, toyota):
    cloud, entry = await toyota([APPSYNC_EV])
    cloud.revoke_access_token(refresh_works=False)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "lock",
            "lock",
            {"entity_id": entity_id(hass, "lock", f"{APPSYNC_EV['vin']}.")},
            blocking=True,
        )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert reauth_started(hass)
    assert odometer(hass, APPSYNC_EV) == "unavailable"
    assert cloud.socket.closed
    assert not entry.runtime_data.ws_handler.is_connected
