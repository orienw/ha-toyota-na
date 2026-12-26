"""Vehicle readings from partial, repeated and out-of-order Toyota responses.

Run all property tests with pytest -m hypothesis. Add --hypothesis-profile=release
for the larger sweep that runs on release tags.
"""

from datetime import datetime
from types import SimpleNamespace

import payloads
from common import make_17cy_vehicle, make_24mm_vehicle, make_vehicle
from hypothesis import example, given
from hypothesis import strategies as st
from test_lock_refresh import graphql_status, rest_status
from test_remote_runtime import remote_status
from toyota_cloud import ToyotaCloud

from custom_components.toyota_na.appsync import _merge_status_fallback
from custom_components.toyota_na.charging_helpers import current_charge_option
from custom_components.toyota_na.vehicle import ApiVehicleGeneration
from custom_components.toyota_na.vehicle import RemoteRequestCommand as Command
from custom_components.toyota_na.vehicle import VehicleFeatures as F


def observations(*fields):
    # A small range gives us tied timestamps as well as out-of-order deliveries.
    return st.lists(st.tuples(st.integers(0, 9), *fields), min_size=1, max_size=12)


def timestamp(minute):
    return f"2026-09-15T12:0{minute}:00Z"


@given(observations(st.booleans(), st.booleans()))
def test_newest_door_lock_reading_wins_across_rest_and_push(updates):
    vehicle = make_vehicle()
    latest, expected = -1, None
    for minute, push, locked in updates:
        if push:
            vehicle.apply_pushed_status(graphql_status(locked, timestamp(minute)))
        else:
            vehicle._parse_vehicle_status(rest_status(locked, timestamp(minute)))
        if minute >= latest:
            latest, expected = minute, locked
        assert vehicle.doors_locked is expected


@given(observations(st.booleans(), st.booleans()))
@example([(1, False, True), (0, False, False)]).via("older window telemetry arrives last")
def test_status_takes_priority_over_telemetry_even_when_older(updates):
    vehicle = make_vehicle()
    vehicle._window_telemetry = True
    latest = {}
    sunroof = {}
    for minute, from_status, closed in updates:
        if from_status:
            window = {"position": {"status": "closed" if closed else "open"}}
            vehicle.apply_pushed_status(
                {
                    "lastUpdateDateTime": timestamp(minute),
                    "vehicleState": {"windows": {"driverSide": window}},
                }
            )
        else:
            vehicle._parse_telemetry(
                {
                    "lastTimestamp": timestamp(minute),
                    "driverWindow": 2 if closed else 1,
                    "sunRoof": 2 if closed else 1,
                }
            )
            sunroof[minute] = closed
        if sunroof:
            assert vehicle.features[F.Moonroof].closed is sunroof[max(sunroof)]
        # Rank the source first, then compare timestamps within the same source.
        latest[from_status, minute] = closed
        assert vehicle.features[F.FrontDriverWindow].closed is latest[max(latest)]


# Only an explicit command state grants a control. A status can end a session
# without offering a new command, while settings alone say nothing about it.
# Each response gives the expected control and charging sensor, respectively.
CHARGING = {
    "charge_now": (Command.ChargeStart, False),
    "resume_charging": (Command.ChargeResume, False),
    "charging": (Command.ChargeStop, True),
    "external_power_active": (Command.PowerSupplyStop, False),
    "no_controls": (None, False),
    "unavailable": (None, False),
    "future_state": (None, None),
}
UNCHANGED = object()
PARTIAL = {
    "active": ({"chargingStatus": "active"}, True),
    "disconnected": ({"connector": {"status": "disconnected"}}, False),
    "unplugged": ({"connector": {"plugStatus": "unplugged"}}, False),
    "12": ({"connector": {"plugStatus": "12"}}, False),
    "40": ({"connector": {"plugStatus": "40"}}, True),
    "32": ({"connector": {"plugStatus": "32"}}, None),
    "plugged_in": ({"connector": {"plugStatus": "plugged_in"}}, None),
    "unknown": ({"connector": {"plugStatus": "unknown"}}, None),
    "connected": ({"connector": {"status": "connected"}}, UNCHANGED),
    "locked": ({"connector": {"status": "locked"}}, UNCHANGED),
    "unlocked": ({"connector": {"status": "unlocked"}}, UNCHANGED),
    "settings": ({"chargeSettings": {"schedules": []}}, UNCHANGED),
    "missing": ({"chargingState": None}, UNCHANGED),
}


@given(observations(st.sampled_from([*CHARGING, *PARTIAL]), st.booleans()))
@example([(1, "no_controls", False), (0, "charge_now", False)]).via("older commands stay disabled")
@example([(0, "charging", False), (2, "12", False), (1, "charging", False)]).via("numeric unplug")
@example([(0, "charging", False), (2, "unplugged", False), (1, "charging", False)]).via(
    "text unplug"
)
@example([(0, "charging", False), (2, "32", True), (1, "charge_now", False)]).via(
    "a plug update without controls supersedes older commands"
)
@example([(0, "charging", False), (1, "active", False)]).via(
    "a charging update without controls supersedes older commands"
)
def test_charging_commands_follow_the_latest_session(updates):
    vehicle = make_24mm_vehicle()
    commands = {command for command, _ in CHARGING.values() if command is not None}
    latest, expected, charging = -1, None, None
    for minute, event, push in updates:
        if event in CHARGING:
            fields = {"chargingState": event}
            command, active = CHARGING[event]
        else:
            fields, active = PARTIAL[event]
            command = None
        apply = vehicle.apply_pushed_status if push else vehicle.apply_graphql_status
        apply({"electric": {"charging": {"lastUpdateDateTime": timestamp(minute), **fields}}})
        if minute >= latest and active is not UNCHANGED:
            latest, expected, charging = minute, command, active
        available = {cmd for cmd in commands if vehicle.supports_command(cmd)}
        assert available == ({expected} if expected else set())
        if latest >= 0:
            assert vehicle.features[F.ChargingStatus].closed is (
                None if charging is None else not charging
            )


BLANK = [None, "", " "]
PLUG_CODES = [12, 32, 36, 40, 45, 56, 60, 0, 999, "unplugged", "plugged_in", "unknown"]
CONNECTOR_CODES = [2, 5, "disconnected", "connected", "locked", "unlocked", "unknown"]


@given(
    observations(
        st.sampled_from([*BLANK, *PLUG_CODES, "unavailable", "no_controls"]),
        st.sampled_from([*BLANK, *CONNECTOR_CODES]),
        st.sampled_from([*BLANK, *CHARGING, "unplugged"]),
        st.booleans(),
    )
)
@example([(2, 12, 5, None, True), (3, "", " ", None, False), (1, 40, 5, None, False)]).via(
    "blank and older updates cannot resolve a conflict"
)
def test_plugged_in_requires_agreement_in_the_latest_report(updates):
    legacy, ev = make_17cy_vehicle(), make_24mm_vehicle()
    rest, appsync = {}, {}
    connected = {5, 32, 36, 40, 45, 56, 60, "locked", "connected", "plugged_in"}
    connected.update({"charging", "charge_now", "resume_charging"})
    disconnected = {2, 12, "disconnected", "unplugged"}
    for minute, plug, connector, state, push in updates:
        at = timestamp(minute)
        info = {"plugStatus": plug, "connectorStatus": connector}
        legacy._parse_electric_status(
            {"vehicleInfo": {"acquisitionDatetime": at, "chargeInfo": info}}
        )
        charging = {
            "lastUpdateDateTime": at,
            "chargingState": state,
            "connector": {"plugStatus": plug, "status": connector},
        }
        apply = ev.apply_pushed_status if push else ev.apply_graphql_status
        apply({"electric": {"charging": charging}})

        # A blank report says nothing. A conflicting or ambiguous one supersedes older data.
        for vehicle, history, fields in (
            (legacy, rest, (plug, connector)),
            (ev, appsync, (plug, connector, state)),
        ):
            codes = set(fields).difference(BLANK)
            if codes:
                present = bool(codes & connected)
                absent = bool(codes & disconnected)
                history[minute] = present if present != absent else None
            assert vehicle.plugged_in is (history[max(history)] if history else None)


@given(
    observations(
        st.sampled_from([40, 56, 36, 12, 45, 60, 32, 999, None]),
        st.one_of(st.none(), st.integers(0, 240)),
    )
)
@example([(0, 40, None), (2, 12, None), (1, 40, None)]).via(
    "unplugging supersedes older charging data"
)
@example([(0, 36, None), (2, 32, None), (1, 36, None)]).via(
    "an older charge command cannot override a newer plug status"
)
def test_rest_charging_and_time_estimates_have_independent_timestamps(updates):
    for vehicle in (make_vehicle(), make_17cy_vehicle()):
        last_state = last_estimate = -1
        can_start = False
        estimate = None
        for minute, code, minutes in updates:
            info = {"plugStatus": code}
            if minutes is not None:
                info["remainingChargeTime"] = minutes
            vehicle._parse_electric_status(
                {"vehicleInfo": {"acquisitionDatetime": timestamp(minute), "chargeInfo": info}}
            )
            if code is not None and minute >= last_state:
                last_state = minute
                charging = {40: True, 56: True, 36: False, 12: False, 45: False, 60: False}.get(
                    code
                )
                can_start = vehicle.electric and code == 36
            assert vehicle.supports_command(Command.ChargeStart) == can_start
            if last_state >= 0:
                assert vehicle.features[F.ChargingStatus].closed is (
                    None if charging is None else not charging
                )
            if minute >= last_estimate:
                if code in (12, 36, 45, 60):
                    last_estimate, estimate = minute, None
                elif minutes is not None:
                    last_estimate, estimate = minute, minutes
            reading = vehicle.features.get(F.RemainingChargeTime)
            assert (reading.value if reading else None) == estimate


@given(
    observations(
        st.sampled_from([{}, {"unit": "%"}, {"value": None}, {"value": 80}, {"value": 90}, None])
    )
)
def test_target_sensor_and_control_agree_after_partial_updates(updates):
    vehicle = make_24mm_vehicle()
    latest, expected = -1, None
    for minute, target in updates:
        settings = {"lastUpdateDateTime": timestamp(minute), "targetLimit": target}
        vehicle.apply_graphql_status({"electric": {"charging": {"chargeSettings": settings}}})
        if target and "value" in target and minute >= latest:
            latest, expected = minute, target["value"]
        sensor = vehicle.features.get(F.ChargeTargetLimit)
        assert (sensor.value if sensor else None) == expected
        option = current_charge_option(vehicle.charge_settings, "targetLimit")
        assert option == (f"{expected}%" if expected is not None else None)


@given(
    st.lists(
        st.sampled_from(
            [("push", True), ("push", False), ("poll", True), ("poll", False), ("poll", None)]
        ),
        min_size=1,
        max_size=12,
    )
)
async def test_empty_engine_polls_never_replay_old_pushes(events):
    cloud = ToyotaCloud([{**payloads.vehicle_entry("21MM", False), "vin": "TESTVIN"}])
    vehicle = make_vehicle(cloud.make_client())
    cached = None
    handler = SimpleNamespace(get_cached_status=lambda vin: cached)
    expected = None
    for source, running in events:
        if running is not None:
            expected = running
        if source == "push":
            cached = {"vehicleState": {"engine": {"running": running}}}
            vehicle.apply_pushed_status(cached)
        else:
            cloud.engine_status[vehicle.vin] = None if running is None else {"status": int(running)}
            await vehicle.update(ws_handler=handler)
        engine = vehicle.features.get(F.RemoteStartStatus)
        assert (engine.on if engine else None) is expected


@given(observations(st.sampled_from(["remote", "stopped", "running", "pending", "extended"])))
def test_runtime_extension_cannot_outlive_a_remote_start(updates):
    vehicle = make_24mm_vehicle()
    engines = {
        "remote": remote_status()["vehicleState"]["engine"],
        "stopped": {"status": "Stopped"},
        "running": {"running": True},
        "pending": {"status": "Pending"},
        "extended": {"status": "ExtendedRunning"},
    }
    latest, eligible = -1, False
    for minute, event in updates:
        engine = {"lastUpdateDateTime": timestamp(minute), **engines[event]}
        vehicle.apply_pushed_status({"vehicleState": {"engine": engine}})
        if minute >= latest:
            latest = minute
            if event != "running":
                eligible = event == "remote"
        assert vehicle.supports_command(Command.ExtendRuntime) is eligible


@given(
    observations(
        st.sampled_from(["telemetry", "tires", "parked", "push", "poll"]), st.integers(1, 50)
    )
)
def test_each_measurement_uses_its_own_latest_observation(updates):
    vehicle = make_vehicle()
    readings = {
        key: {} for key in (F.Odometer, F.FrontDriverTire, F.RealTimeLocation, F.ParkingLocation)
    }
    for minute, source, value in updates:
        at = timestamp(minute)
        location = {"latitude": value, "longitude": -value}
        if source == "telemetry":
            vehicle._parse_telemetry(
                {
                    "lastTimestamp": at,
                    "odometer": value,
                    "flTirePressure": value,
                    "vehicleLocation": location,
                }
            )
            changed = readings.keys()
        elif source == "tires":
            vehicle._parse_tire_pressure(
                {"tirePressureTimestamp": at, "flTirePressure": {"value": value}}
            )
            changed = [F.FrontDriverTire]
        elif source == "parked":
            vehicle._parse_vehicle_status({"occurrenceDate": at, **location})
            changed = [F.ParkingLocation]
        else:
            apply = (
                vehicle.apply_pushed_status if source == "push" else vehicle.apply_graphql_status
            )
            apply(
                {
                    "lastUpdateDateTime": at,
                    "telemetry": {"odo": {"value": value}},
                    "vehicleState": {"tires": {"frontLeft": {"psi": value}}},
                    "location": location,
                }
            )
            changed = [F.Odometer, F.FrontDriverTire, F.ParkingLocation]
        for key in changed:
            readings[key][minute] = value
        for key, history in readings.items():
            if not history:
                assert key not in vehicle.features
                continue
            reading = vehicle.features[key]
            expected = history[max(history)]
            if key in (F.RealTimeLocation, F.ParkingLocation):
                assert (reading.latitude, reading.longitude) == (expected, -expected)
            else:
                assert reading.value == expected


@given(
    primary=st.integers(0, 9),
    fallback=st.integers(0, 9),
    battery_time=st.booleans(),
    charging_time=st.booleans(),
)
def test_appsync_fallback_only_recovers_missing_sections(
    primary, fallback, battery_time, charging_time
):
    original = {
        "lastUpdateDateTime": timestamp(primary),
        "electric": {"battery": {"plugInEnergy": {"value": 73}}, "charging": None},
    }
    retry = {
        "lastUpdateDateTime": timestamp(fallback),
        "electric": {
            "battery": {"plugInEnergy": {"value": 20}},
            "charging": {"remainingChargeTime": {"value": 45}},
        },
    }
    if battery_time:
        original["electric"]["lastUpdateDateTime"] = timestamp(4)
    if charging_time:
        retry["electric"]["charging"]["lastUpdateDateTime"] = timestamp(7)
    merged = _merge_status_fallback(
        {"getVehicleStatus": original}, {"getVehicleStatus": retry}, {"electric"}
    )
    vehicle = make_24mm_vehicle()
    vehicle.apply_graphql_status(merged["getVehicleStatus"])
    for feature, value, minute in (
        (F.ChargeLevel, 73, 4 if battery_time else primary),
        (F.RemainingChargeTime, 45, 7 if charging_time else fallback),
    ):
        assert vehicle.features[feature].value == value
        assert vehicle._feature_timestamps[feature, "value"] == datetime.fromisoformat(
            timestamp(minute)
        )


FEATURE_FLAGS = st.fixed_dictionaries(
    {
        name: st.sampled_from([0, 1, 2, None])
        for name in ("vehicleState", "remoteCommands", "remoteClimate", "chargeSetting")
    }
)


@given(
    generation=st.sampled_from(list(ApiVehicleGeneration)),
    updates=st.lists(
        st.tuples(st.booleans(), st.sampled_from([None, 7, 10, 11]), st.booleans(), FEATURE_FLAGS),
        min_size=1,
        max_size=10,
    ),
)
def test_remote_access_changes_gate_commands_and_settings(generation, updates):
    vehicle = make_24mm_vehicle()
    vehicle._generation = generation
    for subscribed, display, climate_capable, flags in updates:
        vehicle.update_metadata(
            has_remote_subscription=subscribed,
            remote_display=display,
            remote_capabilities={"doorLockUnlockCapable": True},
            extended_capabilities={"climateCapable": climate_capable},
            feature_flags=flags,
        )
        active = subscribed and display not in (10, 11)
        assert vehicle.supports_command(Command.Refresh) == (active and flags["vehicleState"] == 1)
        commands = active and flags["remoteCommands"] == 1
        assert vehicle.supports_command(Command.DoorLock) == commands
        if not commands:
            assert not any(
                vehicle.supports_command(cmd) for cmd in Command if cmd != Command.Refresh
            )
        climate = active and climate_capable and flags["remoteClimate"] == 1
        assert vehicle.supports_climate_settings == climate
        assert vehicle.supports_climate_schedules == (
            climate and generation not in (ApiVehicleGeneration.CY17, ApiVehicleGeneration.NG86)
        )
        assert vehicle.supports_charge_setting("targetLimit") == (
            active and vehicle.uses_appsync and flags["chargeSetting"] == 1
        )
