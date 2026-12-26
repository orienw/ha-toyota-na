"""Polls, wake intervals and the lifetime of command follow-ups."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from common import FakeVehicle, make_vehicle
from homeassistant.exceptions import ConfigEntryAuthFailed
from hypothesis import example, given
from hypothesis import strategies as st
from test_lock_refresh import rest_status

from custom_components.toyota_na import ToyotaCoordinator, command_refresh
from custom_components.toyota_na import vehicle as vehicle_module
from custom_components.toyota_na.vehicle import RemoteRequestCommand as Command
from custom_components.toyota_na.wake_policy import (
    CONF_WAKE_INTERVAL,
    LAST_VEHICLE_WAKES,
    WAKE_INTERVAL_OPTIONS,
    automatic_wake_due,
    record_vehicle_wake,
)


@given(
    command=st.sampled_from(
        [Command.DoorLock, Command.DoorUnlock, Command.EngineStart, Command.EngineStop]
    ),
    replies=st.lists(
        st.sampled_from(["on", "off", "empty", "timeout", "reauth", "removed"]),
        min_size=4,
        max_size=4,
    ),
)
@example(command=Command.EngineStart, replies=["off"] * 4)
async def test_command_followups_stop_on_confirmation_removal_or_reauth(command, replies):
    lock = command in (Command.DoorLock, Command.DoorUnlock)
    target = "on" if command in (Command.DoorLock, Command.EngineStart) else "off"
    reads = []

    async def read(*args):
        # The follow-up treats IndexError like a failed read and keeps going.
        if len(reads) >= len(replies):
            pytest.fail("Unexpected extra command follow-up")
        reply = replies[len(reads)]
        reads.append(reply)
        if reply == "timeout":
            raise TimeoutError
        if reply == "removed":
            coordinator.data = []
        if reply == "reauth":
            coordinator.reauth_required = True
        if reply in ("on", "off"):
            return rest_status(reply == "on") if lock else {"status": int(reply == "on")}
        return None

    vehicle = make_vehicle(
        SimpleNamespace(get_vehicle_status_21mm=read, get_engine_status_21mm=read)
    )
    coordinator = SimpleNamespace(
        data=[vehicle], reauth_required=False, async_update_listeners=lambda: None
    )
    with patch.object(command_refresh, "ENGINE_STATUS_INTERVAL", 0):
        await command_refresh.refresh_after_command(coordinator, vehicle.vin, command, delay=0)

    limit = 3 if lock else 4
    for index, reply in enumerate(replies[:limit]):
        if reply in (target, "removed", "reauth"):
            limit = index + 1
            break
    assert reads == replies[:limit]


@given(
    pushed=st.booleans(),
    replies=st.lists(
        st.sampled_from(["fresh", "stale", "timeout", "removed", "reauth"]), min_size=3, max_size=3
    ),
)
@example(pushed=False, replies=["stale"] * 3)
async def test_manual_refresh_follows_only_a_pending_upload(pushed, replies):
    calls = []
    vehicle = FakeVehicle(set())
    coordinator = SimpleNamespace(
        data=[vehicle], reauth_required=False, async_update_listeners=lambda: None
    )

    async def read():
        if len(calls) >= len(replies):
            pytest.fail("Unexpected extra status read after a manual refresh")
        reply = replies[len(calls)]
        calls.append(reply)
        if reply == "fresh":
            vehicle.status_observed_at = 1
        elif reply == "timeout":
            raise TimeoutError
        elif reply == "removed":
            coordinator.data = []
        elif reply == "reauth":
            coordinator.reauth_required = True

    async def finish():
        calls.append("other readings")

    vehicle.poll_vehicle_status = read
    vehicle.read_after_refresh = finish
    vehicle.status_observed_at = int(pushed)
    await command_refresh.follow_vehicle_refresh(coordinator, vehicle, 0, delay=0)

    expected = []
    if not pushed:
        for reply in replies:
            expected.append(reply)
            if reply in ("fresh", "removed", "reauth"):
                break
    if not expected or expected[-1] not in ("removed", "reauth"):
        expected.append("other readings")
    assert calls == expected


def save_entry(entry, *, data):
    entry.data = data


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["FIRSTVIN", "SECONDVIN"]),
            st.integers(0, 86400),
            st.booleans(),
            st.sampled_from(list(WAKE_INTERVAL_OPTIONS)),
        ),
        min_size=1,
        max_size=12,
    )
)
@example([("FIRSTVIN", 100000, True, 7200), ("FIRSTVIN", 1, False, 7200)]).via(
    "a wake never delays another car"
)
@example(
    [
        ("FIRSTVIN", 90000, True, 7200),
        ("SECONDVIN", 1000, True, 7200),
        ("FIRSTVIN", 9000, True, 7200),
    ]
).via("replace a previous wake for the same car")
def test_wakes_are_recorded_once_per_vehicle(events):
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=save_entry))
    entry = SimpleNamespace(data={})
    last = {}
    now = 0
    for vin, delta, wake, interval in events:
        now += delta
        if wake:
            record_vehicle_wake(hass, entry, vin, now=now)
            last.pop(vin, None)
            last[vin] = now
        assert entry.data.get(LAST_VEHICLE_WAKES, []) == [
            {"vin": car, "timestamp": at} for car, at in last.items()
        ]
        for car in ("FIRSTVIN", "SECONDVIN"):
            due = interval > 0 and (car not in last or now - last[car] >= interval)
            options = {} if interval == 7200 else {CONF_WAKE_INTERVAL: interval}
            assert automatic_wake_due(entry.data, options, 7200, vin=car, now=now) == due


@given(subscriptions=st.lists(st.booleans(), min_size=1, max_size=6), interrupt=st.integers(0, 7))
async def test_reauth_during_a_poll_stops_remaining_vehicle_wakes(subscriptions, interrupt):
    vehicles = []
    wakes = []
    entry = SimpleNamespace(
        data={},
        options={CONF_WAKE_INTERVAL: 7200},
        async_create_background_task=lambda hass, coro, name: coro,
    )
    coordinator = SimpleNamespace(
        config_entry=entry,
        client=None,
        ws_handler=None,
        _vehicles_by_vin={},
        _unsupported_vins=set(),
        reauth_required=False,
        _shutdown_requested=False,
        hass=SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=save_entry)),
        schedule_background_task=lambda coro: coro.close(),
    )

    async def lookup(*args, **kwargs):
        coordinator.reauth_required = interrupt == 0
        return vehicles

    for i, subscribed in enumerate(subscriptions):
        vehicle = FakeVehicle(set(), vin=str(i))
        vehicle.subscribed = subscribed

        async def wake(vin=vehicle.vin):
            wakes.append(vin)
            coordinator.reauth_required = len(wakes) == interrupt

        vehicle.poll_vehicle_refresh = wake
        vehicles.append(vehicle)

    eligible = [car.vin for car in vehicles if car.subscribed]
    with (
        patch("custom_components.toyota_na.get_vehicles", lookup),
        patch("custom_components.toyota_na.sync_remote_access_issues"),
    ):
        if interrupt <= len(eligible):
            with pytest.raises(ConfigEntryAuthFailed):
                await ToyotaCoordinator._async_update_data(coordinator)
        else:
            await ToyotaCoordinator._async_update_data(coordinator)
    assert wakes == eligible[:interrupt]
    assert [item["vin"] for item in entry.data.get(LAST_VEHICLE_WAKES, [])] == wakes


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["telemetry", "vehicle_status"]),
            st.sampled_from(["ok", "missing", "error", "disabled"]),
        ),
        min_size=1,
        max_size=20,
    )
)
@example(
    [
        ("telemetry", "ok"),
        ("telemetry", "error"),
        ("vehicle_status", "ok"),
        ("telemetry", "missing"),
        ("telemetry", "error"),
        ("telemetry", "ok"),
    ]
)
async def test_only_consecutive_failures_of_a_working_source_raise_a_problem(events):
    vehicle = make_vehicle()
    history = {}
    for source, outcome in events:

        async def read():
            if outcome == "error":
                raise TimeoutError
            return None if outcome == "disabled" else outcome == "ok"

        await vehicle._poll(source, read)
        if outcome == "disabled":
            history.pop(source, None)
        else:
            history.setdefault(source, []).append(outcome)
        assert vehicle.read_status.keys() == history.keys()
        for key, results in history.items():
            current = vehicle.read_status[key]
            successes = [i for i, item in enumerate(results) if item == "ok"]
            failures = len(results) - (successes[-1] + 1 if successes else 0)
            assert current.consecutive_failures == failures
            assert (current.last_success is not None) == bool(successes)
            assert current.problem == (bool(successes) and failures >= 3)


@given(
    st.lists(
        st.tuples(
            st.sampled_from([0, 600, 3599, 3600]),
            st.sampled_from(["ok", "empty", "timeout", "missing", "wrong type"]),
            st.booleans(),
        ),
        min_size=1,
        max_size=16,
    )
)
async def test_health_reads_retry_until_discovered_then_wait_an_hour(events):
    calls = []

    async def report(*args):
        calls.append(now)
        if reply == "timeout":
            raise TimeoutError
        return {"ok": {"at": now}, "empty": {}, "missing": None, "wrong type": []}[reply]

    vehicle = make_vehicle(SimpleNamespace(get_vehicle_health_report=report))
    now = attempts = 0
    next_read = 0
    latest = None
    with patch.object(vehicle_module, "time", SimpleNamespace(monotonic=lambda: now)):
        for delta, reply, enabled in events:
            now += delta
            vehicle._feature_flags = {"vehicleHealthReport": int(enabled)}
            before = len(calls)
            await vehicle.update_health()
            due = enabled and now >= next_read
            assert len(calls) == before + int(due)
            if not enabled:
                attempts = 0
            if due:
                attempts += 1
                if reply == "ok":
                    latest = {"at": now}
                if latest or attempts >= 3:
                    next_read = now + 3600
            assert vehicle.health.get("report") == latest
