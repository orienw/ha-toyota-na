"""Run the integration in a real Home Assistant with Toyota's cloud stubbed."""

import asyncio
import logging
from copy import deepcopy
from datetime import timedelta
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import aiohttp
import pytest
from common import EMAIL, STATUS_24MM, FakeClient, FakeWebSocket, account_entry, set_up, settle
from ha_helpers import async_fire_time_changed
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import UnitOfLength
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.setup import SLOW_SETUP_MAX_WAIT
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import DistanceConverter

from custom_components.toyota_na import FIRST_REFRESH_TIMEOUT
from custom_components.toyota_na.const import CONF_WINDOW_TELEMETRY, DOMAIN
from custom_components.toyota_na.exceptions import TokenExpired
from custom_components.toyota_na.session import HTTP_TIMEOUT
from custom_components.toyota_na.wake_policy import CONF_WAKE_INTERVAL, LAST_VEHICLE_WAKES

VIN = "TESTVIN24"
LOCK = "lock.2026_rav4_plug_in_hybrid"


@pytest.fixture
async def loaded(hass, caplog):
    # A wake interval of 0 keeps setup from waking the vehicle.
    entry = account_entry(options={CONF_WAKE_INTERVAL: 0})
    entry.add_to_hass(hass)
    with (
        patch("custom_components.toyota_na.ToyotaOneClient", FakeClient),
        patch("custom_components.toyota_na.ToyotaWebSocketHandler", FakeWebSocket),
        patch("custom_components.toyota_na.COMMAND_REFRESH_DELAY", 0),
    ):
        await set_up(hass, entry, caplog)
        runtime = entry.runtime_data
        yield entry, runtime.client, runtime.ws_handler
        if entry.state is ConfigEntryState.LOADED:
            assert await hass.config_entries.async_unload(entry.entry_id)


async def test_setup_reads_the_vehicle_into_entities_and_unloads(hass, loaded):
    entry, client, websocket = loaded
    session = client._session

    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
    assert session.timeout.total == 60
    assert session is client.auth._session
    assert session is not async_get_clientsession(hass)
    assert not session.closed
    assert hass.states.get(LOCK).state == "unlocked"
    odometer = hass.states.get("sensor.2026_rav4_plug_in_hybrid_odometer")
    assert float(odometer.state) == pytest.approx(
        DistanceConverter.convert(1234, UnitOfLength.MILES, UnitOfLength.KILOMETERS)
    )
    assert odometer.attributes["unit_of_measurement"] == UnitOfLength.KILOMETERS
    assert hass.states.get("binary_sensor.2026_rav4_plug_in_hybrid_front_passenger_door").state == (
        "on"
    )
    websocket.start.assert_awaited_once_with({VIN: {"region": "CA", "backdoor_type": "hatch"}})

    assert await hass.config_entries.async_unload(entry.entry_id)

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert getattr(entry, "runtime_data", None) is None
    assert session.closed
    websocket.stop.assert_awaited_once()
    assert hass.states.get(LOCK).state == "unavailable"


async def test_startup_retries_when_toyota_stops_answering(hass):
    entry = account_entry(options={CONF_WAKE_INTERVAL: 0})
    entry.add_to_hass(hass)

    async def never_answers(*args):
        await asyncio.Event().wait()

    with (
        patch("custom_components.toyota_na.ToyotaOneClient", FakeClient),
        patch("custom_components.toyota_na.ToyotaWebSocketHandler", FakeWebSocket),
    ):
        with (
            patch.object(FakeClient, "get_telemetry", never_answers, create=True),
            patch("custom_components.toyota_na.FIRST_REFRESH_TIMEOUT", 0.01),
        ):
            assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert entry.reason == "Toyota took too long to respond."

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=1))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.state is ConfigEntryState.LOADED
        assert hass.states.get(LOCK).state == "unlocked"
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_startup_does_not_wait_for_the_poll_after_a_wake(hass):
    entry = account_entry(options={CONF_WAKE_INTERVAL: 7200})
    entry.add_to_hass(hass)
    with (
        patch("custom_components.toyota_na.ToyotaOneClient", FakeClient),
        patch("custom_components.toyota_na.ToyotaWebSocketHandler", FakeWebSocket),
        patch("custom_components.toyota_na.COMMAND_REFRESH_DELAY", 3600),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        async with asyncio.timeout(1):
            await hass.async_block_till_done()
        client = entry.runtime_data.client
        client.graphql_refresh_status.assert_awaited_once()
        client.get_user_vehicle_list.assert_awaited_once()
        assert await hass.config_entries.async_unload(entry.entry_id)


def test_startup_limit_leaves_room_for_two_token_refreshes():
    assert 2 * HTTP_TIMEOUT.total + FIRST_REFRESH_TIMEOUT < SLOW_SETUP_MAX_WAIT


async def test_pushed_status_updates_entities(hass, loaded):
    _, _, websocket = loaded
    status = deepcopy(STATUS_24MM)
    status["lastUpdateDateTime"] = status["vehicleState"]["lastUpdateDateTime"] = (
        "2026-08-14T12:05:00Z"
    )
    status["vehicleState"]["doors"]["passengerSide"]["lock"]["status"] = "lock"

    websocket.on_status(VIN, status)
    await hass.async_block_till_done()

    assert hass.states.get(LOCK).state == "locked"


async def test_frequent_pushes_keep_account_polling_without_waking(hass, freezer, loaded):
    entry, client, websocket = loaded
    for reading in range(1, 5):
        freezer.tick(timedelta(seconds=300))
        websocket.on_status(
            VIN,
            {
                "vin": VIN,
                "telemetry": {
                    "lastUpdateDateTime": dt_util.utcnow().isoformat(),
                    "odo": {"value": 1234 + reading, "unit": "mi"},
                },
            },
        )
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

        assert float(
            hass.states.get("sensor.2026_rav4_plug_in_hybrid_odometer").state
        ) == pytest.approx(
            DistanceConverter.convert(1234 + reading, UnitOfLength.MILES, UnitOfLength.KILOMETERS)
        )
        polls = 1 + reading // 2
        assert client.get_user_vehicle_list.await_count == polls
        assert client.get_notification_history.await_count == polls
        assert client.get_vehicle_health_report.await_count == polls
    assert LAST_VEHICLE_WAKES not in entry.data
    client.graphql_refresh_status.assert_not_awaited()


@pytest.mark.parametrize("failure", [RuntimeError("Account read failed"), TokenExpired()])
async def test_push_preserves_failed_poll_and_its_retry_behavior(hass, freezer, loaded, failure):
    entry, client, websocket = loaded
    coordinator = entry.runtime_data.coordinator
    client.get_user_vehicle_list.side_effect = failure
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not coordinator.last_update_success
    error = coordinator.last_exception
    reads = client.get_user_vehicle_list.await_count
    if isinstance(failure, TokenExpired):
        websocket.stop.assert_awaited_once()
        assert hass.states.get(LOCK).state == "unavailable"
        assert hass.states.get("sensor.2026_rav4_plug_in_hybrid_odometer").state == "unavailable"
    else:
        websocket.stop.assert_not_awaited()
        assert hass.states.get(LOCK).state == "unlocked"

    status = deepcopy(STATUS_24MM)
    status["vehicleState"]["lastUpdateDateTime"] = "2026-08-14T12:05:00Z"
    status["vehicleState"]["doors"]["passengerSide"]["lock"]["status"] = "lock"
    websocket.on_status(VIN, status)
    await hass.async_block_till_done()

    assert hass.states.get(LOCK).state == (
        "unavailable" if isinstance(failure, TokenExpired) else "locked"
    )
    assert not coordinator.last_update_success
    assert coordinator.last_exception is error
    assert client.get_user_vehicle_list.await_count == reads
    client.get_user_vehicle_list.side_effect = None
    freezer.tick(timedelta(seconds=601))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    if isinstance(failure, TokenExpired):
        assert not coordinator.last_update_success
        assert client.get_user_vehicle_list.await_count == reads
        assert any(
            flow["context"]["source"] == "reauth"
            for flow in hass.config_entries.flow.async_progress()
        )
    else:
        assert coordinator.last_update_success
        assert client.get_user_vehicle_list.await_count == reads + 1


async def test_websocket_auth_error_marks_entities_unavailable_and_starts_reauth(
    hass, freezer, loaded
):
    entry, client, websocket = loaded
    coordinator = entry.runtime_data.coordinator
    reads = client.get_user_vehicle_list.await_count

    websocket.on_auth_error(TokenExpired())
    await hass.async_block_till_done()

    assert not coordinator.last_update_success
    assert hass.states.get(LOCK).state == "unavailable"
    assert hass.states.get("sensor.2026_rav4_plug_in_hybrid_odometer").state == "unavailable"
    assert any(
        flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress()
    )
    freezer.tick(timedelta(seconds=601))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert client.get_user_vehicle_list.await_count == reads


@pytest.mark.parametrize("source", ["poll", "websocket"])
async def test_transient_outage_followed_by_auth_error_marks_entities_unavailable(
    hass, loaded, source
):
    entry, client, websocket = loaded
    coordinator = entry.runtime_data.coordinator
    client.get_user_vehicle_list.side_effect = RuntimeError("Temporary outage")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert not coordinator.last_update_success
    assert hass.states.get(LOCK).state == "unlocked"

    if source == "poll":
        client.get_user_vehicle_list.side_effect = TokenExpired()
        await coordinator.async_refresh()
    else:
        websocket.on_auth_error(TokenExpired())
    await hass.async_block_till_done()

    assert hass.states.get(LOCK).state == "unavailable"
    assert hass.states.get("sensor.2026_rav4_plug_in_hybrid_odometer").state == "unavailable"
    if source == "poll":
        websocket.stop.assert_awaited_once()
    assert any(
        flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress()
    )


@pytest.mark.parametrize("success", [True, False])
async def test_poll_finishing_after_websocket_auth_error_keeps_reauth(
    hass, freezer, loaded, success
):
    entry, client, websocket = loaded
    coordinator = entry.runtime_data.coordinator

    async def poll_interrupted_by_auth_error():
        websocket.on_auth_error(TokenExpired())
        if success:
            return client.get_user_vehicle_list.return_value
        raise RuntimeError("Temporary outage")

    client.get_user_vehicle_list.side_effect = poll_interrupted_by_auth_error
    with patch("custom_components.toyota_na.automatic_wake_due", return_value=True):
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    reads = client.get_user_vehicle_list.await_count

    assert coordinator.reauth_required
    client.graphql_refresh_status.assert_not_awaited()
    assert not coordinator.last_update_success
    assert hass.states.get(LOCK).state == "unavailable"
    freezer.tick(timedelta(seconds=601))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == "unavailable"
    assert client.get_user_vehicle_list.await_count == reads
    assert any(
        flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress()
    )


@pytest.mark.parametrize("response", [None, [None], [{"vin": " "}]])
async def test_unusable_vehicle_list_fails_the_poll_and_keeps_readings(hass, loaded, response):
    entry, client, _ = loaded
    coordinator = entry.runtime_data.coordinator
    [vehicle] = coordinator.data
    client.get_user_vehicle_list.side_effect = [response]

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert not coordinator.last_update_success
    assert coordinator.data == [vehicle]
    assert hass.states.get(LOCK).state == "unlocked"


async def test_failed_polls_keep_tracebacks_at_debug(hass, setup_vehicles, caplog):
    account = await setup_vehicles([])
    await settle(hass)
    polls = account.get_vehicles.await_count
    error = ValueError("Vehicle read failed")
    account.get_vehicles.side_effect = error
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger="custom_components.toyota_na"):
        for _ in range(2):
            await account.coordinator.async_refresh()
            await settle(hass)

    assert account.get_vehicles.await_count == polls + 2
    assert not account.coordinator.last_update_success
    records = [record for record in caplog.records if record.name == "custom_components.toyota_na"]
    errors = [record for record in records if record.levelno >= logging.WARNING]
    assert [record.getMessage() for record in errors] == [
        "Error fetching toyota_na data: Vehicle read failed"
    ]
    tracebacks = [record for record in records if record.getMessage() == "Error fetching data"]
    assert len(tracebacks) == 2
    assert all(record.levelno == logging.DEBUG for record in tracebacks)
    assert all(record.exc_info and record.exc_info[1] is error for record in tracebacks)


async def test_request_timeouts_are_named_in_the_log(hass, loaded, caplog):
    entry, client, _ = loaded
    client.graphql_refresh_status.side_effect = TimeoutError()
    with patch("custom_components.toyota_na.automatic_wake_due", return_value=True):
        await entry.runtime_data.coordinator.async_refresh()
    assert "Vehicle refresh failed (TimeoutError)" in caplog.text

    client.get_user_vehicle_list.side_effect = TimeoutError()
    await entry.runtime_data.coordinator.async_refresh()
    assert "Error fetching toyota_na data: TimeoutError" in caplog.text


async def test_token_refresh_timeout_at_startup_is_named(hass):
    entry = account_entry()
    entry.add_to_hass(hass)
    with patch("custom_components.toyota_na.ToyotaOneAuth.check_tokens", side_effect=TimeoutError):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.reason == "TimeoutError"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_service_finds_the_vehicle_through_its_device(hass, loaded):
    entry, client, _ = loaded
    device_id = er.async_get(hass).async_get(LOCK).device_id

    read_status = AsyncMock(wraps=client.graphql_get_vehicle_status)
    with patch.object(client, "graphql_get_vehicle_status", read_status):
        await hass.services.async_call(DOMAIN, "door_lock", {"vehicle": device_id}, blocking=True)
        await settle(hass)

    client.remote_request_24mm.assert_awaited_once_with(VIN, ANY, "CA")
    assert [wake["vin"] for wake in entry.data[LAST_VEHICLE_WAKES]] == [VIN]
    # Only this vehicle's cached status is re-read after the command.
    assert client.get_user_vehicle_list.await_count == 1
    assert read_status.await_count == 3


async def test_registered_actions_have_names_in_the_action_picker(hass, loaded):
    actions = (await async_get_all_descriptions(hass))[DOMAIN]
    assert set(actions) == set(hass.services.async_services()[DOMAIN])
    assert all(action["name"] and action["description"] for action in actions.values())
    assert actions["door_lock"]["name"] == "Lock doors"
    assert actions["refresh"]["name"] == "Refresh status"


async def test_sign_in_with_a_one_time_code_creates_the_account(hass):
    client = MagicMock()
    client.auth.authorize = AsyncMock(side_effect=[{"otp": True}, "test-authorization"])
    client.auth.request_tokens = AsyncMock()
    client.auth.get_id_info = AsyncMock(return_value={"email": EMAIL})
    client.auth.get_tokens = MagicMock(return_value={"access_token": "test-access"})

    with (
        patch("custom_components.toyota_na.config_flow.ToyotaOneClient", return_value=client),
        patch("custom_components.toyota_na.async_setup_entry", AsyncMock(return_value=True)),
        patch("custom_components.toyota_na.async_unload_entry", AsyncMock(return_value=True)),
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "user")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"username": EMAIL, "password": "test-password"}
        )
        assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "otp")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "123456"}
        )
        await hass.async_block_till_done()
        assert result["type"] is FlowResultType.CREATE_ENTRY
        # Setup was stubbed, so unload with the stub before the real unload sees the entry.
        assert await hass.config_entries.async_unload(result["result"].entry_id)

    assert result["title"] == EMAIL
    assert result["data"] == {
        "tokens": {"access_token": "test-access"},
        "email": EMAIL,
        "username": EMAIL,
    }
    assert result["result"].unique_id == f"{DOMAIN}:{EMAIL}"
    client.auth.request_tokens.assert_awaited_once_with("test-authorization")


async def test_options_save_the_wake_interval(hass):
    entry = account_entry()
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "init")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_WAKE_INTERVAL: "0"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_WAKE_INTERVAL: 0, CONF_WINDOW_TELEMETRY: False}


async def test_window_telemetry_option_reaches_discovery_and_reloads(hass, setup_vehicles):
    account = await setup_vehicles([], options={CONF_WINDOW_TELEMETRY: True})
    await settle(hass)
    account.get_vehicles.assert_awaited_with(
        ANY,
        window_telemetry=True,
        vehicles_by_vin=ANY,
        unsupported_vins=ANY,
        ws_handler=ANY,
    )

    result = await hass.config_entries.options.async_init(account.entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_WAKE_INTERVAL: "0", CONF_WINDOW_TELEMETRY: False}
    )
    await settle(hass)

    # Turning it off reloads with a new coordinator and client, whose fresh vehicle
    # state drops telemetry readings already shown.
    assert account.entry.state is ConfigEntryState.LOADED
    runtime = account.entry.runtime_data
    assert runtime.coordinator is not account.coordinator
    assert runtime.client is not account.client
    account.get_vehicles.assert_awaited_with(
        ANY,
        window_telemetry=False,
        vehicles_by_vin=ANY,
        unsupported_vins=ANY,
        ws_handler=ANY,
    )
