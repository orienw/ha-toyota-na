"""Ensure diagnostic payloads use exact account identifier redaction keys."""

import json
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import payloads
import pytest
from common import FakeVehicle
from ha_helpers import get_diagnostics_for_config_entry
from homeassistant.components.diagnostics import REDACTED


@pytest.fixture
def diagnostics(hass, hass_client, setup_vehicles):
    """Return a function that sets up an account and downloads its diagnostics."""

    async def download(vehicle_list, vehicles=(), **responses):
        account = await setup_vehicles(list(vehicles))
        account.client.get_user_vehicle_list.return_value = vehicle_list
        for name, response in responses.items():
            setattr(account.client, name, AsyncMock(return_value=response))
        return account, await get_diagnostics_for_config_entry(hass, hass_client, account.entry)

    return download


async def test_routed_generations_keep_their_context_in_diagnostics(diagnostics):
    vehicles = [
        {"vin": f"TEST{generation}", "generation": generation, "brand": "T", "region": "CA"}
        for generation in ("NG86", "GR86")
    ]
    account, result = await diagnostics(
        vehicles,
        get_vehicle_status_route={"vehicleStatus": []},
        get_engine_status_route={"status": "stopped"},
        get_telemetry={},
        get_electric_status={},
    )
    client = account.client
    assert result["vehicle_status"]["data"] == [{"vehicleStatus": []}] * 2
    assert result["engine_status"]["data"] == [{"status": "stopped"}] * 2
    for generation in ("NG86", "GR86"):
        client.get_vehicle_status_route.assert_any_await(f"TEST{generation}", generation, "CA", "T")
        client.get_engine_status_route.assert_any_await(f"TEST{generation}", generation, "CA", "T")
        client.get_telemetry.assert_any_await(f"TEST{generation}", "CA", generation)


async def test_raw_vehicle_and_config_data_use_account_identifier_redaction(
    hass, hass_client, setup_vehicles
):
    vehicle = {
        "vin": "vin",
        "generation": "24MM",
        "remoteUserGuid": "remote-user",
        "subscriberGuid": "subscriber",
        "accountInfoId": "account",
        "modelName": "RAV4",
    }
    account = await setup_vehicles([])
    account.client.get_user_vehicle_list.return_value = [vehicle]
    account.client.graphql_get_vehicle_status = AsyncMock(return_value={})
    account.client.get_telemetry = AsyncMock(return_value={})
    # Setup drops a saved password, so put one back to show the report would hide it.
    hass.config_entries.async_update_entry(
        account.entry, data={**account.entry.data, "password": "secret"}
    )

    result = await get_diagnostics_for_config_entry(hass, hass_client, account.entry)

    config = result["config_entry"]
    for key in ("email", "password", "username", "device_id"):
        assert config[key] == REDACTED
    assert config["tokens"]["guid"] == REDACTED
    assert result["vehicle_list"]["data"] == [
        {
            "vin": REDACTED,
            "generation": "24MM",
            "remoteUserGuid": REDACTED,
            "subscriberGuid": REDACTED,
            "accountInfoId": REDACTED,
            "modelName": "RAV4",
        }
    ]


async def test_personal_and_device_details_are_redacted(diagnostics):
    contact = {"firstName": "SampleGiven", "lastName": "SampleSurname", "phoneNumber": "555-0100"}
    private = {
        "nickName": "Test vehicle nickname",
        "contractId": "test-contract-id",
        "registrationNumber": "TESTPLATE",
        "oldImei": "test-old-imei",
        "ctsLinks": "https://example.invalid/TESTVIN24",
        "subscriptionID": "subscription-TESTVIN24",
    }
    dcm = {
        "imei": "test-imei",
        "euiccid": "test-esim-iccid",
        "vehicleUnitTerminalNumber": "test-terminal-number",
    }
    descriptive = {
        "modelName": "RAV4",
        "exteriorColor": "Blue",
        "katashikiCode": "TEST-MODEL-CODE",
        "manufactureDate": "2024-01-01",
        "imageUrl": "https://example.invalid/vehicle.png",
    }
    parking_notes = "Test parking notes"
    _, result = await diagnostics(
        [
            {
                "vin": "TESTVIN24",
                "generation": "24MM",
                "emergencyContact": contact,
                "dcm": dcm,
                **private,
                **descriptive,
            }
        ],
        graphql_get_vehicle_status={},
        get_telemetry={"parkingNotes": parking_notes, "vehicleName": "Test vehicle name"},
    )

    serialized = json.dumps(result)
    for value in (
        *contact.values(),
        *private.values(),
        *dcm.values(),
        parking_notes,
        "Test vehicle name",
    ):
        assert value not in serialized
    vehicle = result["vehicle_list"]["data"][0]
    assert vehicle["emergencyContact"] == REDACTED
    for key in private:
        assert vehicle[key] == REDACTED
    assert vehicle["dcm"] == dict.fromkeys(dcm, REDACTED)
    assert result["telemetry"]["data"] == [{"parkingNotes": REDACTED, "vehicleName": REDACTED}]
    for key, value in descriptive.items():
        assert vehicle[key] == value


async def test_climate_schedules_come_from_the_last_poll(diagnostics):
    schedules = {
        "returnCode": "ONE-RES-10000",
        "airConditioningReservation": [{"reservationNo": 1, "date": "09-22-2026", "time": "06:30"}],
    }
    scheduled = FakeVehicle(set(), vin="SCHEDULED")
    scheduled.climate_schedules = schedules
    _, result = await diagnostics(
        [{"vin": vin, "generation": "24MM"} for vin in ("SCHEDULED", "OTHER")],
        [scheduled, FakeVehicle(set(), vin="OTHER")],
        graphql_get_vehicle_status={},
        get_telemetry={},
    )
    assert result["climate_schedules"]["data"] == [schedules, None]


async def test_climate_settings_and_tire_pressure_come_from_the_last_poll(diagnostics):
    settings = {"temperature": 22.0, "acOperations": []}
    tires = {"vin": "READ", "flTirePressure": {"value": 36, "unit": "psi"}}
    read = FakeVehicle(set(), vin="READ")
    read.climate_settings = settings
    read.tire_pressure = tires
    account, result = await diagnostics(
        [{"vin": vin, "generation": "21MM"} for vin in ("READ", "OTHER")],
        [read, FakeVehicle(set(), vin="OTHER")],
        get_telemetry={},
    )
    assert result["climate_settings"]["data"] == [settings, None]
    assert result["tire_pressure"]["data"] == [{**tires, "vin": REDACTED}, None]
    # Downloading the report asks Toyota for neither again.
    assert "get_climate_settings" not in account.client.calls
    assert "get_tire_pressure" not in account.client.calls


async def test_vehicle_health_comes_from_the_last_poll(diagnostics):
    read = FakeVehicle(set(), vin="READ")
    read.health = {
        "report": {
            "vhrid": "report-1",
            "vhrgenID": "generated-1",
            "vehicleStatus": {},
            "safetyRecallsList": [{"dealerReferenceID": "24V123"}],
            "serviceCampaigns": [{"dealerRefID": "24S456"}],
        },
        "campaigns": [{"campaignNumber": "24V123"}],
    }
    other = FakeVehicle(set(), vin="OTHER")
    other.health = {}
    _, result = await diagnostics(
        [{"vin": vin, "generation": "24MM"} for vin in ("READ", "OTHER")],
        [read, other],
        graphql_get_vehicle_status={},
        get_telemetry={},
    )
    assert result["vehicle_health"]["data"] == [
        {
            "report": {
                "vhrid": REDACTED,
                "vhrgenID": REDACTED,
                "vehicleStatus": {},
                # Campaign numbers stay: recalls are matched across the two lists by them.
                "safetyRecallsList": [{"dealerReferenceID": "24V123"}],
                "serviceCampaigns": [{"dealerRefID": "24S456"}],
            },
            "campaigns": [{"campaignNumber": "24V123"}],
        },
        None,
    ]


async def test_notification_history_keeps_only_structured_fields(diagnostics):
    item = {
        "messageId": "1",
        "category": "RemoteCommand",
        "displayCategory": "Remote",
        "subcategory": None,
        "type": "alert",
        "status": "completed",
        "notificationDate": "2026-10-06T07:00:00Z",
        "isRead": False,
        "title": "Doors locked",
        "message": "Locked at 1 Main St",
        "iconUrl": "https://example.com",
        "lat": 37.1,
        "lon": -122.1,
        "vin": "READ",
        "readTimestamp": None,
    }
    read = FakeVehicle(set(), vin="READ")
    read.notifications = [item]
    _, result = await diagnostics(
        [{"vin": vin, "generation": "24MM"} for vin in ("READ", "UNREAD")],
        [read, FakeVehicle(set(), vin="UNREAD")],
        # Location fields are redacted wherever they appear in the report.
        graphql_get_vehicle_status={
            "lat": 37.1,
            "lon": -122.1,
            "latitude": 37.1,
            "longitude": -122.1,
        },
        get_telemetry={},
    )
    assert result["notification_history"]["data"] == [
        [
            {
                "messageId": "1",
                "category": "RemoteCommand",
                "displayCategory": "Remote",
                "subcategory": None,
                "type": "alert",
                "status": "completed",
                "notificationDate": "2026-10-06T07:00:00Z",
                "isRead": False,
            }
        ],
        None,
    ]
    assert (
        result["vehicle_status"]["data"]
        == [dict.fromkeys(("lat", "lon", "latitude", "longitude"), REDACTED)] * 2
    )


ERROR_TEXT = "No access for JTHTESTVIN0000001 owner@example.com"
ERROR_MESSAGES = [
    {
        "responseCode": "ONE-GLOBAL-RS-10000",
        "description": ERROR_TEXT,
        "detailedDescription": ERROR_TEXT,
    },
    {"responseCode": ERROR_TEXT},
    ERROR_TEXT,
]


# The routed 21MM status read unwraps the error's status, and the 17CY one doesn't.
@pytest.mark.parametrize("generation", ["17CY", "21MM"])
async def test_errors_in_vehicle_readings_keep_codes_but_not_text(
    hass, hass_client, toyota, generation
):
    _, entry = await toyota([payloads.vehicle_entry(generation, False)])
    client = entry.runtime_data.client
    request = client.api_request

    async def api_request(method, endpoint, *args, **kwargs):
        if endpoint.endswith(("/status", "/engine-status", "/telemetry")):
            return {"status": {"messages": ERROR_MESSAGES}}
        return await request(method, endpoint, *args, **kwargs)

    client.api_request = api_request
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert ERROR_TEXT not in json.dumps(result)
    for section in ("vehicle_status", "telemetry", "engine_status"):
        assert result[section]["data"] == [{"error": ["ONE-GLOBAL-RS-10000"]}]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"status": {"messages": {"description": ERROR_TEXT}}}, {"error": []}),
        (
            {"status": "error", "code": 500, "message": ERROR_TEXT, "errors": [ERROR_TEXT]},
            {"status": "error", "code": 500, "message": REDACTED, "errors": REDACTED},
        ),
        ([ERROR_TEXT], {"unexpected": "list"}),
        (ERROR_TEXT, {"unexpected": "str"}),
        ({}, {}),
        (None, None),
    ],
)
async def test_unusual_error_bodies_keep_no_text(diagnostics, body, expected):
    _, result = await diagnostics([{"vin": "TESTVIN", "generation": "17CY"}], get_telemetry=body)
    assert ERROR_TEXT not in json.dumps(result)
    assert result["telemetry"]["data"] == [expected]


def failure(error, code=None):
    if code is not None:
        error.response_code = code
    return AsyncMock(side_effect=error)


def forbidden(message):
    return aiohttp.ClientResponseError(
        MagicMock(real_url="https://example.invalid/oneapi/v2/vehicle/guid"),
        (),
        status=403,
        message=message,
    )


@pytest.mark.parametrize(
    ("lookup", "vehicle_list"),
    [
        (
            failure(
                RuntimeError("No vehicles for JTHTESTVIN0000001 owner@example.com [ONE-VL-10002]"),
                "ONE-VL-10002",
            ),
            {"data": None, "error": "RuntimeError [ONE-VL-10002]"},
        ),
        (
            failure(
                forbidden("Denied for ABCDEF12-3456-7890-ABCD-EF1234567890 [APIGW-403]"),
                "APIGW-403",
            ),
            {"data": None, "error": "ClientResponseError 403 [APIGW-403]"},
        ),
        (failure(TimeoutError()), {"data": None, "error": "TimeoutError"}),
        # Code-shaped text in Toyota's message is never exported.
        (
            failure(forbidden("Account [ONE-ACCOUNT-12345]")),
            {"data": None, "error": "ClientResponseError 403"},
        ),
        (
            failure(RuntimeError("Account [ACCOUNT-123456789012] [ONE-VL-10002]")),
            {"data": None, "error": "RuntimeError"},
        ),
        (
            failure(RuntimeError("Call us"), "PHONE-15555550123"),
            {"data": None, "error": "RuntimeError"},
        ),
        (AsyncMock(return_value=None), {"data": None}),
        (
            AsyncMock(
                return_value={
                    "status": {"messages": {"description": "Unavailable for owner@example.com"}}
                }
            ),
            {"data": None, "unexpected": "dict"},
        ),
    ],
)
async def test_report_survives_a_failed_or_unusable_vehicle_list(
    hass, hass_client, setup_vehicles, lookup, vehicle_list
):
    account = await setup_vehicles([])
    account.client.get_user_vehicle_list = lookup

    result = await get_diagnostics_for_config_entry(hass, hass_client, account.entry)

    assert result["vehicle_list"] == vehicle_list
    assert result["vehicle_status"]["data"] == []


@pytest.mark.parametrize("runtime", ["unloaded", "missing_runtime"])
async def test_report_without_a_client_keeps_config_redacted(
    hass, hass_client, setup_vehicles, runtime
):
    wakes = [{"vin": "TESTVIN24", "timestamp": 1234}]
    account = await setup_vehicles([], data={"last_vehicle_wakes": wakes})
    if runtime == "unloaded":
        assert await hass.config_entries.async_unload(account.entry.entry_id)
    else:
        account.entry.runtime_data = None

    result = await get_diagnostics_for_config_entry(hass, hass_client, account.entry)

    config = result["config_entry"]
    serialized = json.dumps(result)
    for key in ("access_token", "refresh_token", "id_token", "guid"):
        assert config["tokens"][key] == REDACTED
        assert account.entry.data["tokens"][key] not in serialized
    for key in ("email", "username", "device_id"):
        assert config[key] == REDACTED
        assert account.entry.data[key] not in serialized
    assert config["last_vehicle_wakes"] == [{"vin": REDACTED, "timestamp": 1234}]
    assert "TESTVIN24" not in serialized
    assert {key: value for key, value in result.items() if key != "config_entry"} == {
        "options": {"automatic_wake_interval": 0},
        "websocket": {"connected": False},
        "vehicle_list": {"data": None},
        "read_status": {"data": []},
        "vehicle_status": {"data": []},
        "telemetry": {"data": []},
        "engine_status": {"data": []},
        "electric_status": {"data": []},
        "climate_settings": {"data": []},
        "climate_schedules": {"data": []},
        "tire_pressure": {"data": []},
        "vehicle_health": {"data": []},
        "notification_history": {"data": []},
    }
    account.client.get_user_vehicle_list.assert_not_awaited()


async def test_vehicle_entries_without_a_vin_are_skipped(diagnostics):
    vehicles = ["unexpected", {"generation": "21MM"}, {"vin": " BAD "}, {"vin": "TESTVIN"}]
    account, result = await diagnostics(vehicles, get_telemetry={}, get_electric_status={})
    assert result["vehicle_list"]["data"] == [
        "unexpected",
        {"generation": "21MM"},
        {"vin": None},
        {"vin": REDACTED},
    ]
    assert vehicles[2]["vin"] == " BAD "
    # Toyota is asked by generation, so a vehicle listed without one is not read.
    assert result["telemetry"]["data"] == [None]
    account.client.get_telemetry.assert_not_awaited()
    account.client.get_electric_status.assert_not_awaited()


async def test_diagnostics_normalizes_generation_and_redacts_pii_fields(diagnostics):
    account, result = await diagnostics(
        [
            {
                "vin": "TESTVIN",
                "generation": " 21mm ",
                "region": "ca",
                "brand": "l",
                "firstName": "Alex",
                "lastName": "Driver",
                "phoneNumber": "555-0199",
                "address": "123 Main St",
                "dealerName": "Example Toyota",
                "preferredDealerCode": "12345",
            }
        ],
        get_vehicle_status_21mm={"vehicleStatus": []},
        get_engine_status_21mm={"status": "stopped"},
        get_telemetry={},
        get_electric_status={},
    )
    account.client.get_vehicle_status_21mm.assert_awaited_once_with("TESTVIN", "CA")
    account.client.get_engine_status_21mm.assert_awaited_once_with("TESTVIN", "CA")
    account.client.get_telemetry.assert_awaited_once_with("TESTVIN", "CA", "17CYPLUS")
    account.client.get_electric_status.assert_awaited_once_with(
        "TESTVIN", region="CA", generation="21MM"
    )
    assert result["options"] == {"automatic_wake_interval": 0}
    assert result["websocket"] == {"connected": False}
    vehicle = result["vehicle_list"]["data"][0]
    for key in (
        "firstName",
        "lastName",
        "phoneNumber",
        "address",
        "dealerName",
        "preferredDealerCode",
    ):
        assert vehicle[key] == REDACTED
