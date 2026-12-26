"""Sanitized end-to-end coverage across all supported vehicle generations."""

import types
from unittest.mock import AsyncMock

import payloads
import pytest
from common import account_entry
from homeassistant.config_entries import ConfigEntryState
from toyota_cloud import ToyotaCloud

from custom_components.toyota_na.diagnostics import async_get_config_entry_diagnostics
from custom_components.toyota_na.vehicle import (
    GENERATION_TRANSPORTS,
    ApiVehicleGeneration,
    RemoteRequestCommand,
    VehicleFeatures,
)
from custom_components.toyota_na.vehicle_discovery import get_vehicles

REST_STATUS = {
    "occurrenceDate": "2026-09-15T12:00:00Z",
    "vehicleStatus": [
        {
            "category": "Driver Side",
            "sections": [
                {
                    "section": "Door",
                    "values": [{"value": "closed"}, {"value": "locked"}],
                }
            ],
        }
    ],
}

GRAPHQL_STATUS = {
    "lastUpdateDateTime": "2026-09-15T12:00:00Z",
    "vehicleState": {
        "lastUpdateDateTime": "2026-09-15T12:00:00Z",
        "doors": {
            "driverSide": {
                "position": {"status": "close"},
                "lock": {"status": "lock"},
            }
        },
        "engine": {"status": "off"},
    },
    "telemetry": {
        "lastUpdateDateTime": "2026-09-15T12:00:00Z",
        "odo": {"value": 1500, "unit": "km"},
    },
}

GENERATION_VEHICLES = [
    {
        "vin": "VIN00000000017CY",
        "generation": "17CY",
        "brand": "T",
        "region": "US",
        "modelYear": "2019",
        "modelName": "SEDAN",
        "remoteSubscriptionStatus": "ACTIVE",
        "evVehicle": False,
        "remoteServiceCapabilities": {"dlockUnlockCapable": True},
    },
    {
        "vin": "VIN0000017CYPLUS",
        "generation": "17CYPLUS",
        "brand": "T",
        "region": "US",
        "modelYear": "2021",
        "modelName": "SUV",
        "remoteSubscriptionStatus": "ACTIVE",
        "evVehicle": False,
        "remoteServiceCapabilities": {"dlockUnlockCapable": True},
    },
    {
        "vin": "VIN00000000021MM",
        "generation": "21MM",
        "brand": "L",
        "region": "US",
        "modelYear": "2023",
        "modelName": "COUPE",
        "remoteSubscriptionStatus": "ACTIVE",
        "evVehicle": False,
        "remoteServiceCapabilities": {"dlockUnlockCapable": True},
    },
    {
        "vin": "VIN00000000024MM",
        "generation": "24MM",
        "brand": "T",
        "region": "CA",
        "modelYear": "2025",
        "modelName": "HYBRID",
        "subscriptionStatus": "SUBSCRIBED",
        "backdoorType": "hatch",
        "evVehicle": True,
        "remoteServiceCapabilities": {"dlockUnlockCapable": True},
    },
    {
        "vin": "VIN0000000026BEV",
        "generation": "26BEV",
        "brand": "T",
        "region": "US",
        "modelYear": "2026",
        "modelName": "ELECTRIC",
        "subscriptionStatus": "SUBSCRIBED",
        "backdoorType": "hatch",
        "evVehicle": True,
        "remoteServiceCapabilities": {"dlockUnlockCapable": True},
    },
    {
        "vin": "VIN000000000NG86",
        "generation": "NG86",
        "brand": "T",
        "region": "US",
        "modelYear": "2022",
        "modelName": "SPORTS",
        "remoteSubscriptionStatus": "ACTIVE",
        "evVehicle": False,
        "remoteServiceCapabilities": {"dlockUnlockCapable": True},
    },
    {
        "vin": "VIN000000000GR86",
        "generation": "GR86",
        "brand": "T",
        "region": "US",
        "modelYear": "2024",
        "modelName": "SPORTS",
        "remoteSubscriptionStatus": "ACTIVE",
        "evVehicle": False,
        "remoteServiceCapabilities": {"dlockUnlockCapable": True},
    },
]


def _make_multi_gen_client():
    return types.SimpleNamespace(
        auth=types.SimpleNamespace(get_guid=AsyncMock(return_value="test-guid")),
        get_user_vehicle_list=AsyncMock(return_value=list(GENERATION_VEHICLES)),
        get_telemetry=AsyncMock(return_value={"odometer": {"value": 1500, "unit": "km"}}),
        get_vehicle_status_17cy=AsyncMock(return_value=REST_STATUS),
        get_vehicle_status_17cyplus=AsyncMock(return_value=REST_STATUS),
        get_vehicle_status_21mm=AsyncMock(return_value=REST_STATUS),
        get_vehicle_status_route=AsyncMock(return_value=REST_STATUS),
        graphql_get_vehicle_status=AsyncMock(return_value=GRAPHQL_STATUS),
        get_engine_status_17cy=AsyncMock(return_value={"status": "OFF"}),
        get_engine_status_17cyplus=AsyncMock(return_value={"status": "OFF"}),
        get_engine_status_21mm=AsyncMock(return_value={"status": "OFF"}),
        get_engine_status_route=AsyncMock(return_value={"status": "OFF"}),
        get_electric_status=AsyncMock(return_value=None),
        get_tire_pressure=AsyncMock(return_value=None),
        get_notification_history=AsyncMock(return_value=[]),
        graphql_pre_wake=AsyncMock(),
        graphql_confirm_subscription=AsyncMock(),
        graphql_refresh_status=AsyncMock(),
        send_refresh_request_17cy=AsyncMock(),
        send_refresh_request_17cyplus=AsyncMock(),
        send_refresh_request_21mm=AsyncMock(),
        send_refresh_request_route=AsyncMock(),
        remote_request_17cy=AsyncMock(),
        remote_request_17cyplus=AsyncMock(),
        remote_request_21mm=AsyncMock(),
        remote_request_24mm=AsyncMock(),
        remote_request_route=AsyncMock(),
    )


async def test_all_seven_supported_generations_discover_poll_command_and_refresh():
    client = _make_multi_gen_client()
    vehicles_by_vin = {}

    vehicles = await get_vehicles(client, vehicles_by_vin=vehicles_by_vin)

    assert {vehicle.generation for vehicle in vehicles} == set(GENERATION_TRANSPORTS)
    assert len(vehicles) == len(ApiVehicleGeneration)
    for vehicle in vehicles:
        assert vehicle.doors_locked is True
        assert vehicle.features[VehicleFeatures.Odometer].value == 1500
        await vehicle.send_command(RemoteRequestCommand.DoorLock)
        await vehicle.poll_vehicle_refresh()

    client.get_vehicle_status_17cy.assert_awaited_once_with("VIN00000000017CY", "US")
    client.get_vehicle_status_17cyplus.assert_awaited_once_with("VIN0000017CYPLUS", "US")
    client.get_vehicle_status_21mm.assert_awaited_once_with("VIN00000000021MM", "US")
    assert client.get_vehicle_status_route.await_count == 2
    assert client.graphql_get_vehicle_status.await_count == 2

    client.remote_request_17cy.assert_awaited_once_with("VIN00000000017CY", "DL", 1, "US")
    client.remote_request_17cyplus.assert_awaited_once_with("VIN0000017CYPLUS", "door-lock", "US")
    client.remote_request_21mm.assert_awaited_once_with("VIN00000000021MM", "door-lock", "US")
    assert client.remote_request_24mm.await_count == 2
    assert client.remote_request_route.await_count == 2

    # 21MM triggers both GraphQL and REST refresh; 24MM/26BEV trigger GraphQL only.
    assert client.graphql_refresh_status.await_count == 3
    client.send_refresh_request_21mm.assert_awaited_once_with("VIN00000000021MM", "US")
    client.send_refresh_request_17cy.assert_awaited_once_with("VIN00000000017CY", "US")
    client.send_refresh_request_17cyplus.assert_awaited_once_with("VIN0000017CYPLUS", "US")
    assert client.send_refresh_request_route.await_count == 2


async def test_gr86_commands_require_capability_feature_and_subscription(subtests):
    car = {
        "vin": "TESTGR86",
        "generation": "GR86",
        "brand": "T",
        "region": "CA",
        "modelName": "GR86",
        "modelYear": "2025",
        "fuelType": "G",
        "remoteSubscriptionStatus": "ACTIVE",
        "remoteServiceCapabilities": {"dlockUnlockCapable": True, "estartStopCapable": False},
        "features": {"remoteCommands": 1, "vehicleState": 1, "tirePressure": 1},
    }
    cloud = ToyotaCloud([car])
    client = cloud.make_client()
    known = {}
    [vehicle] = await get_vehicles(client, vehicles_by_vin=known)
    assert vehicle.supports_command(RemoteRequestCommand.DoorLock)
    for command in (RemoteRequestCommand.EngineStart, RemoteRequestCommand.HazardsOn):
        with subtests.test(command=command.name), pytest.raises(ValueError, match="unavailable"):
            await vehicle.send_command(command)

    for change, subscribed in (
        ({"remoteServiceCapabilities": {}}, True),
        ({"features": {**car["features"], "remoteCommands": 2}}, True),
        ({"remoteSubscriptionStatus": "INACTIVE"}, False),
    ):
        cloud.vehicles = [{**car, **change}]
        if not subscribed:
            cloud.rest_status[car["vin"]] = REST_STATUS
            cloud.telemetry[car["vin"]] = {**payloads.telemetry(1), "fuelLevel": 60}
        [vehicle] = await get_vehicles(client, vehicles_by_vin=known)
        assert vehicle.supports_command(RemoteRequestCommand.Refresh) is subscribed
        assert not vehicle.supports_command(RemoteRequestCommand.DoorLock)
        with pytest.raises(ValueError, match="unavailable"):
            await vehicle.send_command(RemoteRequestCommand.DoorLock)

    assert not cloud.requested("/remote/route/command")
    assert vehicle.features[VehicleFeatures.FrontDriverDoor].locked is True
    assert vehicle.features[VehicleFeatures.FuelLevel].value == 60
    assert len(cloud.requested("/remote/route/status")) == 4


async def test_diagnostics_covers_all_seven_generations():
    client = _make_multi_gen_client()
    distances = {car["vin"]: index for index, car in enumerate(GENERATION_VEHICLES)}
    client.get_telemetry.side_effect = lambda vin, *_: {"odometer": distances[vin]}
    entry = account_entry(state=ConfigEntryState.LOADED)
    entry.runtime_data = types.SimpleNamespace(client=client)
    report = await async_get_config_entry_diagnostics(None, entry)

    for car, listed, status, telemetry, engine in zip(
        GENERATION_VEHICLES,
        report["vehicle_list"]["data"],
        report["vehicle_status"]["data"],
        report["telemetry"]["data"],
        report["engine_status"]["data"],
        strict=True,
    ):
        appsync = car["generation"] in ("24MM", "26BEV")
        assert listed["generation"] == car["generation"]
        assert car["vin"] not in str(report)
        assert status == (GRAPHQL_STATUS if appsync else REST_STATUS)
        assert telemetry == {"odometer": distances[car["vin"]]}
        assert engine == (None if appsync else {"status": "OFF"})


@pytest.mark.parametrize(
    ("generation", "markers", "level", "level_without_plug_in_energy"),
    [
        ("24MM", {"evVehicle": False, "fuelType": "I"}, 58, 58),
        ("24MM", {"evVehicle": True, "fuelType": "I"}, 58, 58),
        ("24MM", {"evVehicle": True, "fuelType": "E"}, 10, 11),
        ("26BEV", {"evVehicle": True}, 10, 11),
    ],
)
async def test_battery_level_uses_the_field_toyotas_app_shows(
    generation, markers, level, level_without_plug_in_energy
):
    client = _make_multi_gen_client()
    client.get_user_vehicle_list.return_value = [
        {"vin": "TESTVIN", "generation": generation, **markers}
    ]
    (vehicle,) = await get_vehicles(client)

    # Reported by a 2026 RAV4 plug-in hybrid while Toyota's app showed 58%.
    battery = {
        "stateOfChargeDisplay": {"value": 10, "unit": "%"},
        "chargeRemainingAmount": {"value": 10, "unit": "%"},
        "plugInEnergy": {"value": 58, "unit": "%"},
    }
    vehicle.apply_graphql_status({"electric": {"battery": battery}})
    assert vehicle.features[VehicleFeatures.ChargeLevel].value == level

    vehicle.apply_graphql_status(
        {
            "electric": {
                "battery": {
                    **battery,
                    "stateOfChargeDisplay": {"value": 11, "unit": "%"},
                    "plugInEnergy": None,
                }
            }
        }
    )
    assert vehicle.features[VehicleFeatures.ChargeLevel].value == level_without_plug_in_energy

    # An empty battery is a reading, not a missing one.
    if vehicle.plug_in_hybrid:
        vehicle.apply_graphql_status(
            {"electric": {"battery": {**battery, "plugInEnergy": {"value": 0, "unit": "%"}}}}
        )
        assert vehicle.features[VehicleFeatures.ChargeLevel].value == 0


async def test_21mm_plug_in_hybrid_battery_level_comes_only_from_rest():
    client = _make_multi_gen_client()
    client.get_user_vehicle_list.return_value = [
        {"vin": "TESTVIN", "generation": "21MM", "evVehicle": True, "fuelType": "I"}
    ]
    (vehicle,) = await get_vehicles(client)
    vehicle._parse_electric_status({"vehicleInfo": {"chargeInfo": {"chargeRemainingAmount": 60}}})

    vehicle.apply_graphql_status(
        {
            "electric": {
                "battery": {
                    "stateOfChargeDisplay": {"value": 10, "unit": "%"},
                    "chargeRemainingAmount": {"value": 10, "unit": "%"},
                    "plugInEnergy": {"value": 58, "unit": "%"},
                    "travelableDistance": {"value": 35.73, "unit": "mi"},
                }
            }
        }
    )

    assert vehicle.features[VehicleFeatures.ChargeLevel].value == 60
    assert vehicle.features[VehicleFeatures.ChargeDistance].value == 35.73
