"""The real integration against a fake Toyota cloud, faked only at the aiohttp session.

Other integration tests replace the client, vehicles or WebSocket handler. These run all of them,
so they catch the seams between those parts: sign-in recovery, reauthentication and live updates.
"""

import aiohttp
import payloads
import pytest
from common import entity_id
from homeassistant.exceptions import HomeAssistantError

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


async def poll(hass, entry):
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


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

    cloud.rest_status[REST_GAS["vin"]] = payloads.rest_status(1)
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
    for _ in range(20):
        await hass.async_block_till_done()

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
    await hass.async_block_till_done()

    assert reauth_started(hass)
    assert odometer(hass, APPSYNC_EV) == "unavailable"
    assert cloud.socket.closed
    assert not entry.runtime_data.ws_handler.is_connected
