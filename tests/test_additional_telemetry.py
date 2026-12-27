"""Additional returned measurements, with units and source ordering."""

import unittest
from copy import deepcopy
from datetime import UTC, datetime

import payloads
import pytest
from common import FakeVehicle, entity_id, make_17cy_vehicle, make_24mm_vehicle, make_vehicle, poll
from ha_helpers import MockConfigEntry
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

from custom_components.toyota_na.const import DOMAIN
from custom_components.toyota_na.vehicle import VehicleFeatures

STATUS = {
    "telemetry": {
        "lastUpdateDateTime": "2026-09-14T12:00:00Z",
        "totalAverageFuelConsumption": {"value": 5.4, "unit": "L/100km"},
        "averageFuelConsumptionSinceStart": {"value": 6.1, "unit": "L/100km"},
    },
    "tripdetails": {"tripCount": {"value": 4}},
    "electric": {
        "lastUpdateDateTime": "2026-09-14T12:00:00Z",
        "battery": {"powerSupplyPossibleTime": {"value": 3, "unit": "h"}},
        "gasoline": {
            "powerSupplyPossibleTime": {"value": 8, "unit": "h"},
            "travelableDistance": {"value": 120, "unit": "km"},
        },
        "charging": {
            "remainingChargeTimeTo80Percent": {"value": 0, "unit": "min"},
            "chargeSettings": {"targetLimit": {"value": 80, "unit": "%"}},
        },
    },
}


async def test_session_sensors_follow_dated_readings_ends_and_partial_pushes(hass, setup_vehicles):
    vehicle = make_24mm_vehicle()
    charge = {
        "remainingChargeTime": {"value": 35, "unit": "min"},
        "remainingChargeTimeTo80Percent": {"value": 15, "unit": "min"},
        "actualChargingRate": {"value": 6, "unit": "kW"},
        "chargeType": "AC",
    }
    supply = {"powerSupplyPossibleTime": {"value": 3, "unit": "h"}}

    def report(minute, **sections):
        vehicle.apply_graphql_status(
            {
                "electric": {
                    "lastUpdateDateTime": f"2026-09-14T12:{minute:02d}:00Z",
                    **sections,
                }
            }
        )

    report(0, charging=charge, battery=supply, gasoline=supply)
    account = await setup_vehicles([vehicle])
    names = (
        "Remaining Charge Time",
        "Remaining Charge Time to 80%",
        "Charging Rate",
        "Charge Type",
        "Battery Power Supply Time",
        "Gasoline Power Supply Time",
    )
    ids = [entity_id(hass, "sensor", f"{vehicle.vin}.{name}") for name in names]

    def states():
        account.coordinator.async_update_listeners()
        return [hass.states.get(sensor).state for sensor in ids]

    active = states()
    assert all(value not in ("unknown", "unavailable") for value in active)
    report(2, charging={"actualChargingRate": {"unit": "kW"}}, gasoline={})
    assert states() == active
    report(
        3,
        charging={"actualChargingRate": {"value": None}, "chargeType": None},
        battery={"powerSupplyPossibleTime": None},
    )
    report(1, charging=charge, battery=supply, gasoline=supply)
    assert states() == [*active[:2], "unknown", "unknown", "unknown", active[5]]

    report(4, charging={**charge, "chargingState": "external_power_active"}, battery=supply)
    # Toyota reports a charge type between sessions, so only the estimates clear.
    assert states() == ["unknown"] * 3 + active[3:]
    report(5, charging={"chargingState": "charging", **charge})
    assert states() == active[:4] + ["unknown"] * 2
    report(7, charging={"connector": {"plugStatus": "unplugged"}})
    report(6, charging=charge, battery=supply, gasoline=supply)
    assert states() == ["unknown"] * 3 + [active[3]] + ["unknown"] * 2
    report(8, charging=charge, battery=supply, gasoline=supply)
    assert states() == active
    report(
        9,
        battery={**supply, "lastUpdateDateTime": "2026-09-14T12:11:00Z"},
        charging={"connector": {"status": "disconnected", "plugStatus": "plugged_in"}},
    )
    assert states() == ["unknown"] * 3 + [active[3], active[4], "unknown"]


def test_rest_charge_time_clears_on_explicit_null_and_completion():
    vehicle = make_17cy_vehicle()

    def report(minute, **charge_info):
        vehicle._parse_electric_status(
            {
                "vehicleInfo": {
                    "acquisitionDatetime": f"2026-09-14T12:{minute:02d}:00Z",
                    "chargeInfo": charge_info,
                }
            }
        )

    def values():
        return [
            vehicle.features[key].value
            for key in (VehicleFeatures.RemainingChargeTime, VehicleFeatures.ChargeType)
        ]

    report(1, remainingChargeTime=25, chargeType=1, plugStatus=40)
    report(2, remainingChargeTime=None)
    assert values() == [None, 1]
    report(4, plugStatus=45, chargeType=15)
    report(3, remainingChargeTime=10, chargeType=1, plugStatus=40)
    assert values() == [None, 15]


@pytest.mark.parametrize("section", ["Back window", "Glass Hatch"])
@pytest.mark.parametrize("factory", [make_17cy_vehicle, make_vehicle])
async def test_legacy_glass_hatch_reports_position_without_adding_a_lock(
    hass, setup_vehicles, factory, section
):
    vehicle = factory()
    vehicle._has_remote_subscription = False

    def update(timestamp, values):
        vehicle._parse_vehicle_status(
            {
                "occurrenceDate": f"2026-09-15T{timestamp}Z",
                "vehicleStatus": [
                    {
                        "category": "Other",
                        "sections": [
                            {
                                "section": section,
                                "values": values,
                            }
                        ],
                    }
                ],
            }
        )

    update("12:00:00", [{"value": "unknown"}])
    assert VehicleFeatures.GlassHatch not in vehicle.features
    update("12:02:00", [{"value": "open"}, {"value": "unlocked", "status": 1}])
    update("12:01:00", [{"value": "closed"}])
    update("12:03:00", [])
    assert vehicle.features[VehicleFeatures.GlassHatch].closed is False
    assert vehicle.features[VehicleFeatures.GlassHatch].locked is None

    await setup_vehicles([vehicle])

    assert hass.states.get(entity_id(hass, "binary_sensor", "TESTVIN.Glass Hatch")).state == "on"


@pytest.mark.parametrize("factory", [make_17cy_vehicle, make_vehicle])
async def test_door_reporting_only_its_lock_shows_closed(hass, setup_vehicles, factory):
    vehicle = factory()
    vehicle._parse_vehicle_status(
        {
            "vehicleStatus": [
                {
                    "category": "Driver Side",
                    "sections": [{"section": "Door", "values": [{"value": "Locked", "status": 0}]}],
                }
            ]
        }
    )

    await setup_vehicles([vehicle])

    door = entity_id(hass, "binary_sensor", "TESTVIN.Front Driver Door")
    lock = entity_id(hass, "binary_sensor", "TESTVIN.Front Driver Door Lock")
    assert hass.states.get(door).state == "off"
    assert hass.states.get(lock).state == "off"


@pytest.mark.parametrize(
    ("extra", "unit"),
    [
        ({"evDistanceUnit": "km"}, "km"),
        ({"evDistanceUnit": "mi"}, "mi"),
        ({"evDistanceUnit": None}, "mi"),
        ({}, "mi"),
    ],
)
@pytest.mark.parametrize("factory", [make_17cy_vehicle, make_vehicle])
async def test_rest_ranges_keep_zero_values_and_report_distance_units(
    hass, setup_vehicles, factory, extra, unit
):
    hass.config.units = US_CUSTOMARY_SYSTEM if unit == "mi" else METRIC_SYSTEM
    vehicle = factory()
    vehicle._has_electric = True
    vehicle.fuel_type = "I"
    vehicle._has_remote_subscription = False
    vehicle._parse_electric_status(
        {
            "vehicleInfo": {
                "chargeInfo": {
                    "evDistance": 24,
                    "evDistanceAC": 20,
                    "evTravelableDistance": 24,
                    "gasolineTravelableDistance": 0,
                    **extra,
                }
            }
        }
    )

    await setup_vehicles([vehicle])

    for name, value in (
        ("EV Range", "24"),
        ("EV Range AC", "20"),
        ("Gasoline Range", "0"),
    ):
        state = hass.states.get(entity_id(hass, "sensor", f"TESTVIN.{name}"))
        assert state.state == value
        assert state.attributes["unit_of_measurement"] == unit
        assert state.attributes["device_class"] == SensorDeviceClass.DISTANCE
    assert entity_id(hass, "sensor", "TESTVIN.EV Travelable Distance") is None


async def test_battery_electric_vehicle_has_no_gasoline_range(hass, setup_vehicles):
    vehicle = make_vehicle()
    vehicle._has_electric = True
    vehicle.fuel_type = "E"
    vehicle._parse_electric_status(
        {"vehicleInfo": {"chargeInfo": {"evDistance": 24, "gasolineTravelableDistance": 0}}}
    )
    await setup_vehicles([vehicle])
    assert entity_id(hass, "sensor", "TESTVIN.EV Range")
    assert entity_id(hass, "sensor", "TESTVIN.Gasoline Range") is None


@pytest.mark.parametrize("ev_flag", [True, False])
async def test_missing_fuel_type_keeps_a_plug_in_hybrids_gasoline_range(hass, toyota, ev_flag):
    car = payloads.vehicle_entry("17CYPLUS", ev_flag) | {"fuelType": "I"}
    cloud, entry = await toyota([car])
    unique_id = f"{car['vin']}.Gasoline Range"
    sensor = entity_id(hass, "sensor", unique_id)
    assert hass.states.get(sensor).state == "300"

    del car["fuelType"]
    await poll(hass, entry)
    assert entity_id(hass, "sensor", unique_id) == sensor
    assert hass.states.get(sensor).state == "300"

    # Even without a previous poll to go on, keep the registry entry until Toyota
    # identifies the vehicle as a battery EV.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entity_id(hass, "sensor", unique_id) == sensor
    cloud.vehicles = [{**car, "fuelType": "I"}]
    await poll(hass, entry)
    assert hass.states.get(sensor).state == "300"
    cloud.vehicles = [{**car, "fuelType": "E"}]
    await poll(hass, entry)
    assert entity_id(hass, "sensor", unique_id) is None


async def test_upgrade_removes_gasoline_range_only_for_known_battery_evs(hass, setup_vehicles):
    electric = FakeVehicle(set())
    electric.electric = True
    electric.fuel_type = "E"
    hybrid = make_24mm_vehicle()
    account = await setup_vehicles([electric, hybrid])
    registry = er.async_get(hass)

    # These sensors were registered before the upgrade. Neither car has sent a range yet.
    def register(vin, entry=account.entry):
        return registry.async_get_or_create(
            "sensor", DOMAIN, f"{vin}.Gasoline Range", config_entry=entry
        ).entity_id

    stale = register(electric.vin)
    retained = register(hybrid.vin)
    absent = register("OTHERVIN")
    other = MockConfigEntry(domain=DOMAIN)
    other.add_to_hass(hass)
    foreign = register("SHAREDVIN", other)
    assert await hass.config_entries.async_reload(account.entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get(stale) is None
    assert registry.async_get(retained) is not None
    assert registry.async_get(absent) is not None

    # Toyota can omit a vehicle from the first poll.
    returning = FakeVehicle(set(), vin="OTHERVIN")
    shared = FakeVehicle(set(), vin="SHAREDVIN")
    returning.electric = shared.electric = True
    returning.fuel_type = shared.fuel_type = "E"
    account.get_vehicles.return_value = [electric, hybrid, returning, shared]
    await poll(hass, account.entry)
    assert registry.async_get(absent) is None
    assert registry.async_get(retained) is not None
    assert registry.async_get(foreign) is not None


async def test_removed_ev_travelable_distance_sensor_leaves_the_registry(hass, setup_vehicles):
    hass.config.units = US_CUSTOMARY_SYSTEM
    vehicle = make_vehicle()
    vehicle._has_electric = True
    vehicle._has_remote_subscription = False
    vehicle._parse_electric_status(
        {"vehicleInfo": {"chargeInfo": {"evDistance": 24, "evTravelableDistance": 39}}}
    )
    account = await setup_vehicles([vehicle])
    registry = er.async_get(hass)
    # An earlier version created this sensor.
    stale = registry.async_get_or_create(
        "sensor", DOMAIN, "TESTVIN.EV Travelable Distance", config_entry=account.entry
    )

    assert await hass.config_entries.async_reload(account.entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get(stale.entity_id) is None
    assert hass.states.get(entity_id(hass, "sensor", "TESTVIN.EV Range")).state == "24"


async def test_graphql_updates_timestamp_sensors_without_regressing_other_sections(
    hass, setup_vehicles
):
    vehicle = make_24mm_vehicle()
    vehicle.apply_graphql_status(
        {
            "lastUpdateDateTime": "2026-09-15T12:05:00Z",
            "vehicleState": {
                "lastUpdateDateTime": "2026-09-15T12:00:00Z",
                "tires": {
                    "lastUpdateDateTime": "2026-09-15T11:58:00Z",
                    "frontLeft": {"psi": 35},
                },
            },
            "telemetry": {"lastUpdateDateTime": "2026-09-15T12:03:00Z", "odo": {"value": 123}},
        }
    )
    vehicle._parse_telemetry(
        {
            "lastTimestamp": "2026-09-15T12:01:00Z",
            "tirePressureTimestamp": "2026-09-15T11:57:00Z",
        }
    )
    account = await setup_vehicles([vehicle])
    updated = entity_id(hass, "sensor", "TESTVIN24.Last Update Timestamp")
    tire_updated = entity_id(hass, "sensor", "TESTVIN24.Last Tire Pressure Update Timestamp")
    assert hass.states.get(updated).state == datetime(2026, 9, 15, 12, 5, tzinfo=UTC).isoformat()
    assert (
        hass.states.get(tire_updated).state == datetime(2026, 9, 15, 11, 58, tzinfo=UTC).isoformat()
    )

    account.websocket.on_status(
        "TESTVIN24",
        {
            "location": {
                "lastUpdateDateTime": "2026-09-15T12:10:00Z",
                "latitude": 1,
                "longitude": 2,
            }
        },
    )
    account.websocket.on_status(
        "TESTVIN24",
        {
            "lastUpdateDateTime": "2026-09-15T12:04:00Z",
            "vehicleState": {
                "tires": {
                    "lastUpdateDateTime": "2026-09-15T12:02:00Z",
                    "frontLeft": {"psi": 36},
                }
            },
        },
    )
    await hass.async_block_till_done()
    # The next poll updates the same long-lived vehicle without erasing newer pushed state.
    vehicle._parse_telemetry({"lastTimestamp": "2026-09-15T12:07:00Z"})
    await account.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(updated).state == datetime(2026, 9, 15, 12, 10, tzinfo=UTC).isoformat()
    assert (
        hass.states.get(tire_updated).state == datetime(2026, 9, 15, 12, 2, tzinfo=UTC).isoformat()
    )


async def test_hatch_and_tire_warnings_use_reported_states_without_pressure(hass, setup_vehicles):
    vehicle = make_24mm_vehicle()
    vehicle._has_remote_subscription = False
    vehicle.apply_graphql_status(
        {
            "vehicleState": {
                "glassHatch": {"position": {"status": "Open"}},
                "tires": {
                    "frontLeft": {"displayLowTirePressureWarning": True},
                    "frontRight": {"displayLowTirePressureWarning": False},
                    "rearLeft": {"displayLowTirePressureWarning": None},
                    "rearRight": {"displayLowTirePressureWarning": "unknown"},
                },
            },
        }
    )
    account = await setup_vehicles([vehicle])

    def binary_sensor(name):
        return entity_id(hass, "binary_sensor", f"TESTVIN24.{name}")

    assert hass.states.get(binary_sensor("Glass Hatch")).state == "on"
    assert hass.states.get(binary_sensor("Front Driver Tire Pressure Warning")).state == "on"
    assert hass.states.get(binary_sensor("Front Passenger Tire Pressure Warning")).state == "off"
    assert binary_sensor("Rear Driver Tire Pressure Warning") is None
    assert binary_sensor("Rear Passenger Tire Pressure Warning") is None
    account.websocket.on_status(
        "TESTVIN24", {"vehicleState": {"glassHatch": {"position": {"status": None}}}}
    )
    await hass.async_block_till_done()
    assert hass.states.get(binary_sensor("Glass Hatch")).state == "on"


async def test_returned_measurements_are_discovered_without_subscription(
    hass, setup_vehicles, subtests
):
    vehicle = make_vehicle()
    vehicle._has_electric = True
    vehicle.fuel_type = "I"
    vehicle._has_remote_subscription = False
    vehicle._feature_flags = {"electric": 2, "vehicleState": 0}
    vehicle.apply_graphql_status(deepcopy(STATUS))

    await setup_vehicles([vehicle])

    for name, value, unit in (
        ("Average Fuel Consumption", "5.4", "L/100km"),
        ("Trip Fuel Consumption", "6.1", "L/100km"),
        ("Trip Count", "4", None),
        ("Battery Power Supply Time", "3", "h"),
        ("Gasoline Power Supply Time", "8", "h"),
        ("Gasoline Range", "120", "km"),
        ("Remaining Charge Time to 80%", "0", "min"),
        ("Charge Target", "80", "%"),
    ):
        with subtests.test(name=name):
            state = hass.states.get(entity_id(hass, "sensor", f"TESTVIN.{name}"))
            assert state.state != "unavailable"
            assert state.state == value
            assert state.attributes.get("unit_of_measurement") == unit


class AdditionalTelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_tire_section_does_not_invent_a_tire_timestamp(self):
        vehicle = make_24mm_vehicle()
        vehicle.apply_graphql_status(
            {"vehicleState": {"lastUpdateDateTime": "2026-09-15T12:00:00Z", "tires": None}}
        )
        self.assertNotIn(VehicleFeatures.LastTirePressureTimeStamp, vehicle.features)

    async def test_malformed_graphql_sections_do_not_drop_other_readings(self):
        status = {
            "lastUpdateDateTime": "2026-09-15T12:00:00Z",
            "vehicleState": {"doors": {"driverSide": {"position": {"status": "close"}}}},
            "location": {"latitude": 1, "longitude": 2},
            "telemetry": {"odo": {"value": 123}},
            "electric": {"battery": {"plugInEnergy": {"value": 80}}},
            "tripdetails": {"tripCount": {"value": 3}},
        }
        readings = {
            "vehicleState": (VehicleFeatures.FrontDriverDoor, "closed", True),
            "location": (VehicleFeatures.ParkingLocation, "latitude", 1),
            "telemetry": (VehicleFeatures.Odometer, "value", 123),
            "electric": (VehicleFeatures.ChargeLevel, "value", 80),
            "tripdetails": (VehicleFeatures.TripCount, "value", 3),
        }
        for section in readings:
            for malformed in (["invalid"], "invalid", 7, True, None, [], {}):
                with self.subTest(section=section, malformed=malformed):
                    vehicle = make_24mm_vehicle()
                    update = {**deepcopy(status), section: malformed}
                    original = deepcopy(update)

                    self.assertTrue(vehicle.apply_graphql_status(update))

                    for key, (feature, attribute, expected) in readings.items():
                        if key == section:
                            self.assertNotIn(feature, vehicle.features)
                        else:
                            self.assertEqual(
                                expected, getattr(vehicle.features[feature], attribute)
                            )
                    self.assertEqual(
                        datetime(2026, 9, 15, 12, tzinfo=UTC).timestamp(),
                        vehicle.features[VehicleFeatures.LastTimeStamp].value,
                    )
                    self.assertEqual(original, update)

    async def test_unusable_graphql_updates_preserve_cached_state(self):
        vehicle = make_24mm_vehicle()
        vehicle.apply_graphql_status({"telemetry": {"odo": {"value": 123}}})
        features = vehicle.features.copy()
        for malformed in (None, [], {}, False, True, 7, "invalid", ["invalid"]):
            for update in (malformed, {"telemetry": malformed}):
                with self.subTest(update=update):
                    self.assertFalse(vehicle.apply_graphql_status(update))
                    self.assertEqual(features, vehicle.features)

        self.assertTrue(
            vehicle.apply_graphql_status(
                {
                    "telemetry": ["invalid"],
                    "location": {"latitude": 1, "longitude": 2},
                }
            )
        )
        self.assertEqual(123, vehicle.features[VehicleFeatures.Odometer].value)
        self.assertEqual(1, vehicle.features[VehicleFeatures.ParkingLocation].latitude)

    async def test_charging_rate_retains_precision_and_actual_unit(self):
        vehicle = make_24mm_vehicle()
        vehicle.apply_graphql_status(
            {
                "electric": {
                    "charging": {
                        "actualChargingRate": {"value": 7.25, "unit": "kW"},
                    }
                }
            }
        )
        measurement = vehicle.features[VehicleFeatures.ChargingRate]
        self.assertEqual(7.25, measurement.value)
        self.assertEqual("kW", measurement.unit)

    async def test_partial_and_older_updates_keep_observed_values(self):
        vehicle = make_vehicle()
        vehicle.apply_graphql_status(deepcopy(STATUS))
        vehicle.apply_graphql_status({"electric": {"charging": {"chargeSettings": {}}}})
        older = deepcopy(STATUS)
        older["electric"]["lastUpdateDateTime"] = "2026-09-14T11:00:00Z"
        older["electric"]["charging"]["chargeSettings"]["targetLimit"]["value"] = 90
        older["telemetry"]["lastUpdateDateTime"] = "2026-09-14T11:00:00Z"
        older["telemetry"]["totalAverageFuelConsumption"]["value"] = 9.8
        vehicle.apply_graphql_status(older)
        self.assertEqual(80, vehicle.features[VehicleFeatures.ChargeTargetLimit].value)
        self.assertEqual(5.4, vehicle.features[VehicleFeatures.AverageFuelConsumption].value)

    async def test_gasoline_supply_data_does_not_require_charging_section(self):
        vehicle = make_vehicle()
        status = deepcopy(STATUS)
        del status["electric"]["charging"]
        vehicle.apply_graphql_status(status)
        self.assertEqual(8, vehicle.features[VehicleFeatures.GasolinePowerSupplyTime].value)

    async def test_electric_observations_use_root_timestamp_when_section_has_none(self):
        vehicle = make_24mm_vehicle()
        for timestamp, value in (("12:00:00", 80), ("12:10:00", 81), ("12:05:00", 79)):
            vehicle.apply_graphql_status(
                {
                    "lastUpdateDateTime": f"2026-09-14T{timestamp}Z",
                    "electric": {"battery": {"plugInEnergy": {"value": value, "unit": "%"}}},
                }
            )
        self.assertEqual(81, vehicle.features[VehicleFeatures.ChargeLevel].value)
