"""Each door, window, tire and reading Toyota reports reaches the entity named after it.

Every value differs from its neighbors, so an entity that shows another one's reading fails.
"""

from unittest.mock import AsyncMock

import payloads
import pytest
from common import entity_id

from custom_components.toyota_na.const import BINARY_SENSORS, SENSORS

POSITIONS = ("Front Driver", "Front Passenger", "Rear Driver", "Rear Passenger")
REST_CATEGORIES = ("Driver Side", "Passenger Side", "Driver Side Rear", "Passenger Side Rear")
APPSYNC_POSITIONS = ("driverSide", "passengerSide", "rearDriverSide", "rearPassengerSide")
REST_TIRES = ("flTirePressure", "frTirePressure", "rlTirePressure", "rrTirePressure")
APPSYNC_TIRES = ("frontLeft", "frontRight", "rearLeft", "rearRight")
CARGO = {"Trunk": "Hatch", "Hood": "Hood", "Moonroof": "Moonroof", "Glass Hatch": "Glass Hatch"}
APPSYNC_CARGO = {
    "Trunk": "hatch",
    "Hood": "hood",
    "Moonroof": "moonroof",
    "Glass Hatch": "glassHatch",
}
DOORS = [f"{position} Door" for position in POSITIONS]
WINDOWS = [f"{position} Window" for position in POSITIONS]
TIRE_WARNINGS = [f"{position} Tire Pressure Warning" for position in (*POSITIONS, "Spare")]
LOCKS = [f"{name} Lock" for name in (*DOORS, "Trunk Door")]
OPENINGS = [*DOORS, *WINDOWS, *CARGO, *LOCKS, *TIRE_WARNINGS]


async def poll(hass, entry):
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


def sensors(hass, vin, names):
    states = {}
    for name in names:
        state = hass.states.get(entity_id(hass, "sensor", f"{vin}.{name}"))
        states[name] = (state.state, state.attributes.get("unit_of_measurement"))
    return states


def rest_openings(on):
    """REST vehicle status with only the named entities open or unlocked."""

    def section(name, opening, lock=None):
        values = ["open" if opening in on else "closed"]
        if lock is not None:
            values.append("unlocked" if lock in on else "locked")
        return {"section": name, "values": [{"value": value} for value in values]}

    return {
        "vehicleStatus": [
            *(
                {
                    "category": category,
                    "sections": [
                        section("Door", f"{position} Door", f"{position} Door Lock"),
                        section("Window", f"{position} Window"),
                    ],
                }
                for category, position in zip(REST_CATEGORIES, POSITIONS, strict=True)
            ),
            {
                "category": "Other",
                "sections": [
                    section(name, opening, "Trunk Door Lock" if opening == "Trunk" else None)
                    for opening, name in CARGO.items()
                ],
            },
        ]
    }


def rest_tires(vin, on):
    keys = (*REST_TIRES, "spareTirePressure")
    return {
        "vin": vin,
        **{
            key: {"displayLowTirePressureWarning": warning in on}
            for key, warning in zip(keys, TIRE_WARNINGS, strict=True)
        },
    }


def appsync_openings(on):
    """AppSync vehicle status with only the named entities open or unlocked."""

    def opening(name, lock=None):
        state = {"position": {"status": "open" if name in on else "close"}}
        if lock is not None:
            state["lock"] = {"status": "unlock" if lock in on else "lock"}
        return state

    positions = list(zip(APPSYNC_POSITIONS, POSITIONS, strict=True))
    return {
        "vehicleState": {
            "doors": {
                key: opening(f"{position} Door", f"{position} Door Lock")
                for key, position in positions
            },
            "windows": {key: opening(f"{position} Window") for key, position in positions},
            "tires": {
                key: {"displayLowTirePressureWarning": warning in on}
                for key, warning in zip((*APPSYNC_TIRES, "spare"), TIRE_WARNINGS, strict=True)
            },
            **{
                key: opening(name, "Trunk Door Lock" if name == "Trunk" else None)
                for name, key in APPSYNC_CARGO.items()
            },
        }
    }


def test_every_opening_and_sensor_is_checked():
    assert {config["name"] for config in BINARY_SENSORS} - {"Remote Start", "Charging Status"} == (
        set(OPENINGS)
    )
    assert {config["name"] for config in SENSORS} == {
        *REST_READINGS,
        *REST_ELECTRIC_READINGS,
        *APPSYNC_READINGS,
        *POWER_SUPPLY_READINGS,
    }


@pytest.mark.parametrize("generation", ["17CY", "24MM"])
async def test_each_opening_turns_on_only_its_own_entity(hass, toyota, generation):
    car = payloads.vehicle_entry(generation, False)
    vin = car["vin"]
    cloud, entry = await toyota([car])
    vehicle = entry.runtime_data.coordinator.data[0]
    # Report from scratch, without the timestamps and readings of the default responses.
    vehicle._features.clear()
    vehicle._feature_timestamps.clear()
    read_tires = AsyncMock()
    entry.runtime_data.client.get_tire_pressure = read_tires

    for expected in OPENINGS:
        read_tires.return_value = rest_tires(vin, {expected})
        cloud.rest_status[vin] = rest_openings({expected})
        cloud.graphql_status[vin] = appsync_openings({expected})
        await poll(hass, entry)
        for name in OPENINGS:
            state = hass.states.get(entity_id(hass, "binary_sensor", f"{vin}.{name}"))
            assert state.state == ("on" if name == expected else "off"), (expected, name)


REST_READINGS = {
    "Distance To Empty": ("250", "mi"),
    "Fuel Level": ("81", "%"),
    "Odometer": ("12345", "mi"),
    "Trip Details A": ("11", "mi"),
    "Trip Details B": ("12", "mi"),
    "Next Service": ("4000", "mi"),
    "Speed": ("33", "mph"),
    "Front Driver Tire": ("31", "psi"),
    "Front Passenger Tire": ("32", "psi"),
    "Rear Driver Tire": ("34", "psi"),
    "Rear Passenger Tire": ("35", "psi"),
    "Spare Tire Pressure": ("60", "psi"),
    "Last Update Timestamp": ("2026-09-15T13:01:00+00:00", None),
    "Last Tire Pressure Update Timestamp": ("2026-09-15T13:02:00+00:00", None),
}
REST_ELECTRIC_READINGS = {
    "EV Range": ("41", "mi"),
    "EV Range AC": ("38", "mi"),
    "EV Battery Level": ("72", "%"),
    "Gasoline Range": ("301", "mi"),
    "Remaining Charge Time": ("95", "min"),
    "Charge Type": ("1", None),
    "Plug Status": ("charging", None),
    "Connector Status": ("locked", None),
    "Charge Schedules": ("1", None),
}


async def test_rest_readings_reach_their_own_sensors(hass, toyota):
    car = payloads.vehicle_entry("17CY", True) | {"fuelType": "I"}
    vin = car["vin"]
    cloud, entry = await toyota([car])
    entry.runtime_data.client.get_tire_pressure = AsyncMock(return_value=None)
    cloud.rest_status[vin] = rest_openings(())
    cloud.telemetry[vin] = {
        "lastTimestamp": "2026-09-15T13:01:00Z",
        "tirePressureTimestamp": "2026-09-15T13:02:00Z",
        "distanceToEmpty": {"value": 250, "unit": "mi"},
        "fuelLevel": 81,
        "odometer": {"value": 12345, "unit": "mi"},
        "tripA": {"value": 11, "unit": "mi"},
        "tripB": {"value": 12, "unit": "mi"},
        "nextService": {"value": 4000, "unit": "mi"},
        "speed": {"value": 33, "unit": "mph"},
        **{
            key: {"value": value, "unit": "psi"}
            for key, value in zip(REST_TIRES, (31, 32, 34, 35), strict=True)
        },
        "spareTirePressure": {"value": 60, "unit": "psi"},
    }
    entry.runtime_data.client.get_electric_status = AsyncMock(
        return_value={
            "vehicleInfo": {
                "acquisitionDatetime": "2026-09-15T13:03:00Z",
                "chargeInfo": {
                    "evDistance": 41,
                    "evDistanceAC": 38,
                    "evDistanceUnit": "mi",
                    "chargeRemainingAmount": 72,
                    "gasolineTravelableDistance": 301,
                    "remainingChargeTime": 95,
                    "chargeType": 1,
                    "plugStatus": 40,
                    "connectorStatus": 5,
                },
                "timerChargeInfo": [{"settingId": 1}],
            }
        }
    )
    await poll(hass, entry)

    expected = REST_READINGS | REST_ELECTRIC_READINGS
    assert sensors(hass, vin, expected) == expected


APPSYNC_READINGS = {
    "Distance To Empty": ("250", "mi"),
    "Fuel Level": ("81", "%"),
    "Odometer": ("12345", "mi"),
    "Trip Details A": ("11", "mi"),
    "Trip Details B": ("12", "mi"),
    "Trip Count": ("7", None),
    "Average Fuel Consumption": ("39", "mpg"),
    "Trip Fuel Consumption": ("44", "mpg"),
    "Front Driver Tire": ("31", "psi"),
    "Front Passenger Tire": ("32", "psi"),
    "Rear Driver Tire": ("34", "psi"),
    "Rear Passenger Tire": ("35", "psi"),
    "Spare Tire Pressure": ("60", "psi"),
    "Last Update Timestamp": ("2026-09-15T13:01:00+00:00", None),
    "Last Tire Pressure Update Timestamp": ("2026-09-15T13:00:30+00:00", None),
    "EV Range": ("41", "mi"),
    "EV Range AC": ("38", "mi"),
    "EV Battery Level": ("72", "%"),
    "Gasoline Range": ("301", "mi"),
    "Remaining Charge Time": ("95", "min"),
    "Remaining Charge Time to 80%": ("55", "min"),
    "Charging Rate": ("6", "kW"),
    "Charge Target": ("90", "%"),
    "Charge Schedules": ("1", None),
}
POWER_SUPPLY_READINGS = {
    "Battery Power Supply Time": ("21", "h"),
    "Gasoline Power Supply Time": ("22", "h"),
}


async def test_appsync_readings_reach_their_own_sensors(hass, toyota):
    def reading(value, unit=None):
        return {"value": value, "unit": unit}

    car = payloads.vehicle_entry("24MM", True) | {"fuelType": "I"}
    vin = car["vin"]
    cloud, entry = await toyota([car])
    cloud.telemetry[vin] = {}
    status = {
        "lastUpdateDateTime": "2026-09-15T13:01:00Z",
        "vehicleState": {
            "tires": {
                "lastUpdateDateTime": "2026-09-15T13:00:30Z",
                **{
                    key: {"psi": value}
                    for key, value in zip(
                        (*APPSYNC_TIRES, "spare"), (31, 32, 34, 35, 60), strict=True
                    )
                },
            }
        },
        "telemetry": {
            "range": reading(250, "mi"),
            "fugage": reading(81, "%"),
            "odo": reading(12345, "mi"),
            "totalAverageFuelConsumption": reading(39, "mpg"),
            "averageFuelConsumptionSinceStart": reading(44, "mpg"),
        },
        "tripdetails": {
            "tripA": reading(11, "mi"),
            "tripB": reading(12, "mi"),
            "tripCount": reading(7),
        },
        "electric": {
            "battery": {
                "plugInEnergy": reading(72, "%"),
                "travelableDistance": reading(41, "mi"),
                "travelableDistanceAC": reading(38, "mi"),
            },
            "gasoline": {"travelableDistance": reading(301, "mi")},
            "charging": {
                "chargingState": "charging",
                "connector": {"plugStatus": "plugged_in"},
                "remainingChargeTime": reading(95, "min"),
                "remainingChargeTimeTo80Percent": reading(55, "min"),
                "actualChargingRate": reading(6, "kW"),
                "chargeSettings": {
                    "targetLimit": reading(90, "%"),
                    "schedules": [{"settingId": 1}],
                },
            },
        },
    }
    cloud.graphql_status[vin] = status
    await poll(hass, entry)
    assert sensors(hass, vin, APPSYNC_READINGS) == APPSYNC_READINGS

    electric = status["electric"]
    electric["charging"]["chargingState"] = "external_power_active"
    electric["battery"]["powerSupplyPossibleTime"] = reading(21, "h")
    electric["gasoline"]["powerSupplyPossibleTime"] = reading(22, "h")
    await poll(hass, entry)
    assert sensors(hass, vin, POWER_SUPPLY_READINGS) == POWER_SUPPLY_READINGS
