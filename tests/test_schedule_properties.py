"""Charging and climate settings, local times and confirmed schedule changes."""

from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
import test_charge_schedules as charge
import test_climate_schedules as climate
from hypothesis import given
from hypothesis import strategies as st
from test_climate_controls import operation

from custom_components.toyota_na.charging_helpers import (
    CHARGE_SETTINGS,
    WEEKDAYS,
    build_charge_schedule,
    charge_options,
    current_charge_option,
    schedule_matches,
)
from custom_components.toyota_na.climate_helpers import (
    AIRFLOWS,
    SEATS,
    apply_climate_changes,
    climate_parameters,
)
from custom_components.toyota_na.climate_schedule_helpers import (
    build_climate_schedule,
    climate_schedule_matches,
    local_climate_schedule,
)
from custom_components.toyota_na.vehicle import ApiVehicleGeneration

TIMES = st.integers(0, 1439).map(lambda minute: f"{minute // 60:02}:{minute % 60:02}")
DAYS = st.lists(st.sampled_from(WEEKDAYS), min_size=1, max_size=8)


@given(
    zone=st.sampled_from(
        ["America/Los_Angeles", "America/St_Johns", "America/Phoenix", "Asia/Tokyo"]
    ),
    today=st.dates(date(2026, 1, 1), date(2032, 12, 31)),
    start=TIMES,
    days=DAYS,
    repeating=st.booleans(),
    temperature=st.integers(36, 60).map(lambda n: n / 2),
)
def test_climate_schedules_keep_local_days_and_time(
    zone, today, start, days, repeating, temperature
):
    zone = ZoneInfo(zone)
    now = datetime.combine(today, time(12), zone)
    tomorrow = today + timedelta(days=1)
    when = {"days": days} if repeating else {"date": tomorrow}
    changes = {"time": start, "temperature": temperature, **when}
    local = datetime.combine(today if repeating else tomorrow, time.fromisoformat(start), zone)
    utc = local.astimezone(UTC)
    if utc.astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None):
        with pytest.raises(ValueError, match="clocks move forward"):
            build_climate_schedule(climate.SETTINGS, None, changes, zone, now=now)
        return
    body = build_climate_schedule(climate.SETTINGS, None, changes, zone, now=now)
    assert body["date"] == utc.strftime("%m-%d-%Y")
    assert body["time"] == utc.strftime("%H:%M")
    assert float(body["temperature"]) == temperature
    assert climate_schedule_matches(body, body, zone, now=now)
    later = now + timedelta(days=182)
    shown = local_climate_schedule(body, zone, now=later)
    assert shown["time"] == start
    if repeating:
        assert set(shown["days"]) == set(days)
        edited = build_climate_schedule(
            climate.SETTINGS, body, {"days": ["Friday"]}, zone, now=later
        )
        assert edited["time"] == body["time"]
        assert local_climate_schedule(edited, zone)["days"] == ["Friday"]
    else:
        assert shown["date"] == tomorrow.isoformat()
    disabled = build_climate_schedule(climate.SETTINGS, body, {"enabled": False}, zone, now=now)
    assert disabled == {**body, "status": "inactive"}
    assert not climate_schedule_matches({**body, "status": "active"}, disabled, zone)


@given(start=TIMES, end=TIMES, days=DAYS, identifier=st.integers(0, 100), enabled=st.booleans())
def test_charge_schedule_edit_round_trips_without_read_only_fields(
    start, end, days, identifier, enabled
):
    original = {
        "startTime": start,
        "endTime": end,
        "daysOfTheWeek": list(dict.fromkeys(days)),
        "enabled": enabled,
    }
    body = build_charge_schedule([], **{**original, "daysOfTheWeek": days})
    assert body == original
    reported = {**body, "settingId": str(identifier), "status": "active"}
    before = deepcopy(reported)
    edit = build_charge_schedule([reported], identifier, enabled=not enabled)
    assert reported == before
    assert edit == {**original, "settingId": identifier, "enabled": not enabled}
    assert not schedule_matches(reported, edit)
    assert schedule_matches({**edit, "startTime": start + ":00", "daysOfTheWeek": days[::-1]}, edit)


@given(
    field=st.sampled_from(list(CHARGE_SETTINGS)),
    choices=st.dictionaries(st.integers(1, 100), st.booleans(), min_size=1, max_size=10),
)
def test_charge_choices_round_trip_only_enabled_values(field, choices):
    key = CHARGE_SETTINGS[field][1]
    if field == "targetLimit":
        offered = [str(value) for value in choices]
        expected = set(choices)
    else:
        offered = [{"key": str(value), "enabled": enabled} for value, enabled in choices.items()]
        expected = {value for value, enabled in choices.items() if enabled}
    settings = {field: {}, key: offered}
    options = charge_options(settings, field)
    assert set(options.values()) == expected
    for label, value in options.items():
        settings[field] = {"value": value}
        assert current_charge_option(settings, field) == label


@given(
    seat=st.sampled_from(list(SEATS)),
    mode=st.sampled_from(["Heat", "Ventilate", "Off"]),
    flow=st.sampled_from(list(AIRFLOWS)),
    enabled=st.booleans(),
    temp=st.integers(36, 60).map(lambda n: n / 2),
)
def test_climate_changes_only_affect_the_selected_seat_and_preferences(
    seat, mode, flow, enabled, temp
):
    settings = {
        **climate.SETTINGS,
        "temperature": 22,
        "acOperations": [
            operation(category, *[(name, True, enabled) for name in names])
            for category, names in (
                ("seatHeat", SEATS),
                ("seatVent", SEATS.values()),
                ("airflow", AIRFLOWS),
            )
        ],
    }
    before = deepcopy(settings)
    result = apply_climate_changes(
        settings, {"temperature": temp, "seat": (seat, mode), "airflow": flow}
    )
    assert settings == before
    assert result["temperature"] == temp
    for position, vent in SEATS.items():
        heat_on = climate_parameters(result, "seatHeat")[position]["enabled"]
        vent_on = climate_parameters(result, "seatVent")[vent]["enabled"]
        assert (heat_on, vent_on) == (
            (mode == "Heat", mode == "Ventilate") if position == seat else (enabled, enabled)
        )
    assert [
        name for name, item in climate_parameters(result, "airflow").items() if item["enabled"]
    ] == [flow]


@given(
    generation=st.sampled_from(
        [
            ApiVehicleGeneration.CY17,
            ApiVehicleGeneration.MM21,
            ApiVehicleGeneration.MM24,
            ApiVehicleGeneration.BEV26,
        ]
    ),
    edits=st.lists(
        st.tuples(
            st.sampled_from([1, 2]),
            st.one_of(
                st.fixed_dictionaries({"enabled": st.booleans()}),
                st.fixed_dictionaries({"startTime": TIMES}),
                st.fixed_dictionaries({"endTime": TIMES}),
                st.fixed_dictionaries({"daysOfTheWeek": DAYS}),
            ),
        ),
        min_size=1,
        max_size=6,
    ),
)
async def test_charge_schedule_writes_preserve_other_schedules(generation, edits):
    cloud = charge.Cloud()
    vehicle = cloud.make_vehicle(generation)
    new = {"startTime": "10:00", "endTime": "12:00", "daysOfTheWeek": ["Sunday"]}
    expected = [deepcopy(charge.SCHEDULE), {**new, "enabled": True, "settingId": 2}]
    with climate.fake_clock():
        await vehicle.update_charge_schedule(**new)
        assert cloud.client.save_charge_schedule.call_args.args[1] == generation.value
        assert vehicle.charge_settings["schedules"] == expected
        for identifier, changes in edits:
            await vehicle.update_charge_schedule(identifier, **changes)
            expected[identifier - 1].update(changes)
            if "daysOfTheWeek" in changes:
                expected[identifier - 1]["daysOfTheWeek"] = list(
                    dict.fromkeys(changes["daysOfTheWeek"])
                )
            assert vehicle.charge_settings["schedules"] == cloud.schedules == expected
        await vehicle.update_charge_schedule(2, delete=True)
        assert vehicle.charge_settings["schedules"] == cloud.schedules == expected[:1]


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["create", "delete", "days", "time", "temperature", "enabled"]),
            st.integers(0, 6),
        ),
        min_size=1,
        max_size=7,
    )
)
async def test_climate_schedule_writes_preserve_other_reservations_and_options(edits):
    cloud = climate.Cloud()
    vehicle = climate.make_schedule_vehicle(cloud)
    await vehicle.update_climate_schedules()
    with climate.fake_clock():
        for action, index in edits:
            before = deepcopy(cloud.server["airConditioningReservation"])
            if action == "create" or not before:
                await vehicle.update_climate_schedule(
                    zone=climate.ZONE, time=f"1{index}:00", days=[WEEKDAYS[index]], temperature=19
                )
                assert cloud.server["airConditioningReservation"][:-1] == before
            else:
                chosen = before[index % len(before)]
                number = chosen["reservationNo"]
                value = {
                    "days": [WEEKDAYS[index]],
                    "time": f"1{index}:30",
                    "temperature": 18 + index,
                    "enabled": bool(index % 2),
                    "delete": True,
                }[action]
                await vehicle.update_climate_schedule(number, zone=climate.ZONE, **{action: value})
                current = {
                    item["reservationNo"]: item
                    for item in cloud.server["airConditioningReservation"]
                }
                for item in before:
                    if item != chosen:
                        assert current[item["reservationNo"]] == item
                if action == "delete":
                    assert number not in current
                else:
                    local = local_climate_schedule(current[number], climate.ZONE)
                    assert local["acOptions"] == chosen["acOptions"]
                    assert local["ventilationOptions"] == chosen["ventilationOptions"]
                    if action == "enabled":
                        assert (local["status"] == "active") == value
                    else:
                        assert local[action] == value
            assert vehicle.climate_schedules == cloud.server
