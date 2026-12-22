"""Visibility of repeated cloud read failures without losing the last good data."""

import logging
from unittest.mock import AsyncMock, Mock

import payloads
from common import entity_id
from ha_helpers import get_diagnostics_for_config_entry
from homeassistant.const import EntityCategory
from homeassistant.helpers import entity_registry as er

from custom_components.toyota_na import vehicle as vehicle_module


async def poll(hass, entry):
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


async def test_failed_reads_are_independent_per_vehicle_and_clear_on_recovery(
    hass, hass_client, toyota, caplog
):
    first = payloads.vehicle_entry("17CY", False)
    other = payloads.vehicle_entry("21MM", False)
    cloud, entry = await toyota([first, other])
    vin = first["vin"]
    problem = entity_id(hass, "binary_sensor", f"{vin}.Data Update Problem")
    other_problem = entity_id(hass, "binary_sensor", f"{other['vin']}.Data Update Problem")
    odometer = entity_id(hass, "sensor", f"{vin}.Odometer")
    assert er.async_get(hass).async_get(problem).entity_category == EntityCategory.DIAGNOSTIC
    initial = hass.states.get(problem)
    assert initial.state == "off"
    assert initial.attributes["device_class"] == "problem"
    assert initial.attributes["last_success"] == {}

    caplog.set_level(logging.INFO, logger="custom_components.toyota_na.vehicle")
    cloud.telemetry[vin] = None
    for _ in range(2):
        await poll(hass, entry)
        assert hass.states.get(problem).state == "off"
    # An unchanged response is still a successful read.
    cloud.telemetry[vin] = payloads.telemetry(0)
    await poll(hass, entry)
    cloud.telemetry[vin] = {}
    cloud.engine_status[vin] = None
    for expected in ("off", "off", "on", "on"):
        await poll(hass, entry)
        assert hass.states.get(problem).state == expected
        assert hass.states.get(other_problem).state == "off"
        assert hass.states.get(odometer).state == "12345"

    attributes = hass.states.get(problem).attributes
    assert set(attributes["failed_sources"]) == {"telemetry", "engine_status"}
    diagnostic = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    sources = diagnostic["read_status"]["data"][0]["sources"]
    assert sources["telemetry"] == {
        "consecutive_failures": 4,
        "last_success": attributes["last_success"]["telemetry"],
    }
    assert sources["telemetry"]["last_success"]
    assert sources["vehicle_status"]["consecutive_failures"] == 0
    assert vin not in str(diagnostic["read_status"])

    cloud.engine_status[vin] = {"status": "2"}
    await poll(hass, entry)
    assert hass.states.get(problem).attributes["failed_sources"] == ["telemetry"]
    cloud.telemetry[vin] = payloads.telemetry(0)
    await poll(hass, entry)
    assert hass.states.get(problem).state == "off"
    assert hass.states.get(problem).attributes["failed_sources"] == []
    transitions = [m for m in caplog.messages if "Toyota telemetry reads" in m]
    assert len(transitions) == 2
    assert "failed" in transitions[0] and "recovered" in transitions[1]
    assert all(vin not in message for message in transitions)


async def test_account_failure_reaches_entities_and_diagnostics_during_outage(
    hass, hass_client, toyota
):
    vehicle = payloads.vehicle_entry("17CY", False)
    _, entry = await toyota([vehicle])
    problem = entity_id(hass, "binary_sensor", f"{vehicle['vin']}.Data Update Problem")
    client = entry.runtime_data.client
    lookup = client.get_user_vehicle_list
    client.get_user_vehicle_list = AsyncMock(side_effect=TimeoutError())
    for expected in ("off", "off", "on"):
        await poll(hass, entry)
        assert hass.states.get(problem).state == expected
    assert hass.states.get(problem).attributes["failed_sources"] == ["account"]
    diagnostic = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert diagnostic["vehicle_list"]["data"] is None
    assert diagnostic["read_status"]["data"][0]["sources"]["account"]["consecutive_failures"] == 3
    client.get_user_vehicle_list = lookup
    await poll(hass, entry)
    assert hass.states.get(problem).state == "off"


async def test_skipped_reads_and_empty_history_are_not_failures(hass, toyota):
    vehicle = payloads.vehicle_entry("17CY", False)
    cloud, entry = await toyota([vehicle])
    runtime = entry.runtime_data
    problem = entity_id(hass, "binary_sensor", f"{vehicle['vin']}.Data Update Problem")
    runtime.client.get_tire_pressure = AsyncMock(side_effect=TimeoutError())
    runtime.client.get_notification_history = AsyncMock(return_value=None)
    for _ in range(3):
        await poll(hass, entry)
    assert set(hass.states.get(problem).attributes["failed_sources"]) == {
        "notification_history",
        "tire_pressure",
    }
    runtime.client.get_notification_history.return_value = []
    cloud.vehicles[0]["features"]["tirePressure"] = 0
    await poll(hass, entry)
    assert runtime.client.get_tire_pressure.await_count == 3
    assert hass.states.get(problem).state == "off"


async def test_engine_error_envelope_and_blank_codes_count_as_failed_reads(hass, toyota):
    car = payloads.vehicle_entry("17CY", False)
    vin = car["vin"]
    cloud, entry = await toyota([car])
    problem = entity_id(hass, "binary_sensor", f"{vin}.Data Update Problem")
    engine = entity_id(hass, "binary_sensor", f"{vin}.Remote Start")
    for raw in ({"messages": [{"description": "Failed"}]}, "", "  "):
        cloud.engine_status[vin] = {"status": raw}
        await poll(hass, entry)
    assert hass.states.get(problem).attributes["failed_sources"] == ["engine_status"]
    assert hass.states.get(engine).state == "off"
    cloud.engine_status[vin] = {"status": 0}
    await poll(hass, entry)
    assert hass.states.get(problem).state == "off"


async def test_health_alert_counts_actual_reads_and_recovers(hass, toyota, monkeypatch):
    clock = Mock()
    monkeypatch.setattr(vehicle_module, "time", clock)
    clock.monotonic.return_value = 0
    car = payloads.vehicle_entry("17CY", False)
    _, entry = await toyota([car])
    problem = entity_id(hass, "binary_sensor", f"{car['vin']}.Data Update Problem")
    read = AsyncMock(return_value=None)
    entry.runtime_data.client.get_vehicle_health_report = read
    for now in (3600, 4200, 4800, 7200, 10200):
        clock.monotonic.return_value = now
        await poll(hass, entry)
        assert hass.states.get(problem).state == "off"
    clock.monotonic.return_value = 10800
    await poll(hass, entry)
    assert read.await_count == 3
    assert hass.states.get(problem).attributes["failed_sources"] == ["health_report"]
    read.return_value = payloads.health_report()
    clock.monotonic.return_value = 14400
    await poll(hass, entry)
    assert hass.states.get(problem).state == "off"


async def test_vehicle_status_readings_stand_in_for_an_empty_telemetry_report(hass, toyota):
    car = payloads.vehicle_entry("21MM", False)
    vin = car["vin"]
    cloud, entry = await toyota([car])
    names = ("Fuel Level", "Distance To Empty", "Odometer", "Last Update Timestamp")

    def states():
        return [hass.states.get(entity_id(hass, "sensor", f"{vin}.{name}")).state for name in names]

    def report(minute, **telemetry):
        cloud.rest_status[vin] = {
            "occurrenceDate": f"2026-09-15T12:{minute}:00Z",
            "telemetry": {
                key: {"value": value, "unit": "%" if key == "fugage" else "Mile"}
                for key, value in telemetry.items()
            },
        }

    assert states() == ["80", "250", "12345", "2026-09-15T12:00:00+00:00"]

    # Telemetry wins when both reports are from the same time.
    cloud.telemetry[vin]["lastTimestamp"] = "2026-09-15T12:00:00Z"
    report("00", fugage=99, rage=99, odo=99)
    await poll(hass, entry)
    assert states() == ["80", "250", "12345", "2026-09-15T12:00:00+00:00"]

    cloud.telemetry[vin] = {}
    report(30, fugage=43, rage=233, odo=13011)
    await poll(hass, entry)
    newest = ["43", "233", "13011", "2026-09-15T12:30:00+00:00"]
    assert states() == newest

    # An older upload can't replace them, and one without a reading isn't an update.
    report(20, fugage=99, rage=99, odo=99)
    await poll(hass, entry)
    assert states() == newest
    failures = entry.runtime_data.coordinator.data[0].read_status["vehicle_status"]
    assert failures.consecutive_failures == 0
    for empty in ({"fugage": None}, {}):
        report(40, **empty)
        await poll(hass, entry)
        assert states() == newest
    assert failures.consecutive_failures == 2

    cloud.telemetry[vin] = {**payloads.telemetry(1), "lastTimestamp": "2026-09-15T12:50:00Z"}
    await poll(hass, entry)
    assert states() == ["79", "249", "12346", "2026-09-15T12:50:00+00:00"]


async def test_rest_status_is_not_requested_after_remote_connect_ends(hass, toyota):
    rest = [payloads.vehicle_entry(name, False) for name in ("17CY", "17CYPLUS", "21MM", "NG86")]
    appsync = payloads.vehicle_entry("24MM", False)
    cloud, entry = await toyota([*rest, appsync])
    vins = [car["vin"] for car in rest]
    problems = [entity_id(hass, "binary_sensor", f"{vin}.Data Update Problem") for vin in vins]
    doors = [entity_id(hass, "binary_sensor", f"{vin}.Front Driver Door") for vin in vins]
    odometers = [entity_id(hass, "sensor", f"{vin}.Odometer") for vin in vins]

    def states(entities):
        return {hass.states.get(entity).state for entity in entities}

    async def status_requests():
        cloud.requests.clear()
        await poll(hass, entry)
        paths = [request["path"] for request in cloud.requests]
        return (
            sum(path.endswith("status") and "remote" in path for path in paths),
            sum(request["operation"] == "GetVehicleStatus" for request in cloud.requests),
        )

    def account(remote_display, subscription):
        for car in cloud.vehicles:
            car["remoteDisplay"] = remote_display
            car["remoteSubscriptionStatus"] = subscription

    assert await status_requests() == (8, 1)

    # Failures from before it ended no longer count as a problem.
    for vin in vins:
        cloud.engine_status[vin] = None
    for _ in range(3):
        await poll(hass, entry)
    assert states(problems) == {"on"}
    for remote_display in (2, 3, 8, 9):
        account(remote_display, "INACTIVE")
        for vin in vins:
            cloud.telemetry[vin] = payloads.telemetry(remote_display)
        assert await status_requests() == (0, 1)
        assert states(problems) == {"off"}
        assert states(doors) == {"off"}
        assert states(odometers) == {str(12345 + remote_display)}

    # Other inactive states, or an account Toyota still calls active, keep reading.
    for remote_display, subscription in ((5, "INACTIVE"), (None, "INACTIVE"), (9, "ACTIVE")):
        account(remote_display, subscription)
        assert await status_requests() == (8, 1)

    account(7, "ACTIVE")
    for vin in vins:
        cloud.rest_status[vin] = payloads.rest_status(1)
    assert await status_requests() == (8, 1)
    assert states(doors) == {"on"}
