"""Account identity, per-vehicle isolation and recovery after Toyota rejects a request."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import aiohttp
import payloads
import pytest
from common import make_vehicle
from homeassistant import config_entries
from homeassistant.components.diagnostics import REDACTED
from hypothesis import example, given
from hypothesis import strategies as st
from toyota_cloud import ToyotaCloud, pause_token_refresh

from custom_components.toyota_na import ToyotaRuntimeData, async_remove_config_entry_device
from custom_components.toyota_na.auth import ToyotaOneAuth
from custom_components.toyota_na.config_flow import ToyotaNAConfigFlow
from custom_components.toyota_na.const import DOMAIN
from custom_components.toyota_na.diagnostics import TO_REDACT, async_get_config_entry_diagnostics
from custom_components.toyota_na.event import ToyotaNotificationEvent
from custom_components.toyota_na.exceptions import TokenExpired
from custom_components.toyota_na.vehicle_discovery import _read_notification_history, get_vehicles
from custom_components.toyota_na.websocket_handler import ToyotaWebSocketHandler


@given(
    st.lists(
        st.tuples(
            st.integers(0, 1),
            st.sampled_from(["status", "refresh", "telemetry", "climate"]),
            st.booleans(),
        ),
        min_size=1,
        max_size=12,
    )
)
async def test_auth_retries_are_isolated_by_vehicle_and_operation(requests):
    cars = [payloads.vehicle_entry("24MM", electric) for electric in (False, True)]
    cloud = ToyotaCloud(cars)
    client = cloud.make_client()
    blocked = set()
    routes = {
        "status": ("POST", "GetVehicleStatus"),
        "refresh": ("POST", "RefreshVehicleStatus"),
        "telemetry": ("GET", "/oneapi/v2/telemetry"),
        "climate": ("PUT", "/v1/remote/route/climate-settings"),
    }
    for car, operation, refused in requests:
        vin = cars[car]["vin"]
        method, route = routes[operation]
        key = (method, route, vin)
        cloud.refused_requests = {key} if refused else set()
        before = len(cloud.requests)
        refreshes = cloud.refreshes
        write = operation in ("refresh", "climate")
        if write:
            request = (
                client.graphql_refresh_status(vin)
                if operation == "refresh"
                else client.update_climate_settings(vin, "24MM", {"settingsOn": True})
            )
            if refused:
                with pytest.raises((RuntimeError, aiohttp.ClientResponseError)):
                    await request
            else:
                await request
        else:
            result = await (
                client.graphql_get_vehicle_status(vin)
                if operation == "status"
                else client.get_telemetry(vin)
            )
            assert bool(result) is not refused

        first_refusal = refused and key not in blocked
        assert cloud.refreshes == refreshes + int(first_refusal)
        # Retry a refused read once. Only the user may retry a write.
        attempts = [r for r in cloud.requests[before:] if (r["operation"] or r["path"]) == route]
        assert len(attempts) == (2 if first_refusal and not write else 1)
        if refused:
            blocked.add(key)
        else:
            blocked.discard(key)


@given(
    st.lists(
        st.tuples(st.sampled_from(["current", "original", "expired", "valid"]), st.integers(1, 5)),
        min_size=1,
        max_size=8,
    )
)
@example([("current", 4), ("original", 1)]).via(
    "a late rejection of the old token does not refresh again"
)
async def test_concurrent_requests_share_one_refresh_per_rejected_token(batches):
    cloud = ToyotaCloud([])
    client = cloud.make_client()
    auth = client.auth
    initial = cloud.access_token
    refresh = auth.refresh_tokens

    async def delayed_refresh():
        await asyncio.sleep(0)
        await refresh()

    saved_tokens = []
    auth._callback = saved_tokens.append
    auth.refresh_tokens = delayed_refresh
    for reason, callers in batches:
        rejected = {"current": cloud.access_token, "original": initial}.get(reason)
        if reason == "expired":
            auth._expires_at = 0
        should_refresh = reason == "expired" or rejected == cloud.access_token
        before = cloud.refreshes
        await asyncio.gather(*(auth.check_tokens(rejected_token=rejected) for _ in range(callers)))
        assert cloud.refreshes == before + int(should_refresh)
        assert await auth.get_access_token() == cloud.access_token
        assert len(saved_tokens) == cloud.refreshes
        if saved_tokens:
            assert saved_tokens[-1] == auth.get_tokens()
    saved = auth.get_tokens()
    cloud.revoke_access_token(refresh_works=False)
    with pytest.raises(TokenExpired):
        await client.get_user_vehicle_list()
    assert auth.get_tokens() == saved


@given(
    st.lists(
        st.tuples(
            st.lists(st.booleans(), min_size=1, max_size=5),
            st.integers(0, 2),
            st.sampled_from(["continue", "reload", "shutdown"]),
        ),
        min_size=1,
        max_size=5,
    )
)
@example([([True, True], 0, "reload"), ([False], 0, "continue")]).via(
    "a reload keeps the replacement token even when every caller cancels"
)
async def test_cancelled_callers_leave_one_usable_session_after_refresh(batches):
    cloud = ToyotaCloud([])
    auth = cloud.make_client().auth
    saved = []
    auth._callback = saved.append
    for attempt, (cancel, late, action) in enumerate(batches, 1):
        rejected = cloud.access_token
        with pause_token_refresh() as (issued, deliver):
            async with asyncio.TaskGroup() as group:

                def request():
                    return group.create_task(
                        auth.check_tokens(rejected_token=rejected), eager_start=True
                    )

                callers = [request() for _ in cancel]
                assert issued.is_set()
                for task, should_cancel in zip(callers, cancel, strict=True):
                    if should_cancel:
                        task.cancel()
                await asyncio.sleep(0)
                callers.extend(request() for _ in range(late))
                if action != "continue":
                    timeout = 5 if action == "shutdown" else None
                    stopping = group.create_task(auth.stop_refreshes(timeout), eager_start=True)
                    assert not stopping.done()
                deliver.set()

        assert [task.cancelled() for task in callers] == cancel + [False] * late
        if action == "continue":
            await auth.check_tokens(rejected_token=rejected)
        assert cloud.refreshes == len(saved) == attempt
        assert saved[-1] == auth.get_tokens()
        assert saved[-1]["refresh_token"] == cloud.refresh_token
        if action != "continue":
            auth = ToyotaOneAuth(
                initial_tokens=saved[-1], callback=saved.append, session=cloud.session
            )
        assert await auth.get_access_token() == cloud.access_token


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["A", "B"]),
            st.sampled_from(["data", "other", "complete", "late", "subscribe"]),
        ),
        min_size=1,
        max_size=16,
    )
)
async def test_only_the_current_subscription_can_update_each_vehicle(messages):
    received = []
    cloud = ToyotaCloud([])
    handler = ToyotaWebSocketHandler(
        cloud.make_client(), lambda vin, status: received.append((vin, status))
    )
    handler._vehicle_contexts = {"A": {}, "B": {}}
    handler._ws = await cloud.session.ws_connect("wss://test")
    # Drive subscriptions directly so there are no background retries between examples.
    for vin in handler._vehicle_contexts:
        await handler._subscribe_vin(vin, cloud.access_token, "guid")
    current = cloud.subscriptions.copy()
    retired = {}
    expected = []
    cache = {}
    for index, (vin, event) in enumerate(messages):
        other = "B" if vin == "A" else "A"
        if event == "subscribe":
            if vin not in current:
                await handler._subscribe_vin(vin, cloud.access_token, "guid")
                current[vin] = cloud.subscriptions[vin]
        elif event == "complete":
            if vin in current:
                retired[vin] = current.pop(vin)
                await handler._handle_message(
                    {"type": "complete", "id": retired[vin]}, "token", "guid"
                )
        else:
            sub_id = current.get(other if event == "other" else vin)
            if event == "late":
                sub_id = retired.get(vin)
            status = {"vin": vin, "telemetry": {"odo": {"value": index}}}
            payload = {"data": {"onVehicleStatusUpdated": status}}
            await handler._handle_message(
                {"type": "data", "id": sub_id, "payload": payload}, "token", "guid"
            )
            if event == "data" and vin in current:
                expected.append((vin, status))
                cache[vin] = status
        assert handler._cached_status == cache
        assert received == expected
        assert handler._subscriptions == current


@given(
    saved_id=st.sampled_from(["A", "B", None]),
    account=st.sampled_from(["A", "B"]),
    email=st.sampled_from(
        ["user@example.com", "USER@EXAMPLE.COM", "other@example.com", "OTHER@EXAMPLE.COM"]
    ),
    reauth=st.booleans(),
)
async def test_account_id_precedes_email_except_for_legacy_entries(
    saved_id, account, email, reauth
):
    original = "user@example.com"
    entry = SimpleNamespace(
        data={"tokens": {"guid": saved_id}, "email": original, "password": "old"}
    )
    flow = ToyotaNAConfigFlow()
    flow.context = {
        "source": config_entries.SOURCE_REAUTH if reauth else config_entries.SOURCE_USER
    }
    flow._get_reauth_entry = lambda: entry
    flow._async_current_entries = lambda: [entry]

    async def no_existing_id(unique_id):
        return None

    async def show_error(user_input, errors):
        return errors["base"]

    flow.async_set_unique_id = no_existing_id
    flow._async_user_step = show_error
    flow.async_create_entry = lambda **kwargs: "new"
    flow.async_update_reload_and_abort = lambda existing, **kwargs: kwargs["data"]
    data = {"tokens": {"guid": account}, "email": email}
    result = await flow.async_create_or_update_entry(data)
    if saved_id == account or (saved_id is None and email.casefold() == original):
        assert result == data
        assert "password" not in result
    else:
        assert result == ("reauth_wrong_account" if reauth else "new")


INVALID_VIN = st.sampled_from([None, "", "  ", 1, [], ["TESTVIN"], {}])
BAD_RECORD = st.one_of(
    INVALID_VIN, st.fixed_dictionaries({"generation": st.just("24MM"), "vin": INVALID_VIN})
)


@given(
    bad=st.lists(BAD_RECORD, min_size=1, max_size=4),
    position=st.integers(0, 4),
    generation=st.sampled_from(
        [(code, electric) for code, variants in payloads.GENERATIONS for electric in variants]
    ),
)
async def test_discovery_keeps_valid_vehicles_and_rejects_a_wholly_invalid_list(
    bad, position, generation
):
    vehicle = payloads.vehicle_entry(*generation)
    cloud = ToyotaCloud([vehicle])
    cloud.vehicles = list(bad)
    cloud.vehicles.insert(position, vehicle)
    client = cloud.make_client()
    known = {}
    [found] = await get_vehicles(client, vehicles_by_vin=known)
    assert found.vin == vehicle["vin"]
    assert (found.api_generation, found.electric) == generation
    cloud.vehicles = bad
    with pytest.raises(RuntimeError, match="vehicle list"):
        await get_vehicles(client, vehicles_by_vin=known)
    assert known == {found.vin: found}


@given(
    st.lists(
        st.one_of(BAD_RECORD, st.sampled_from([{"vin": "TESTVIN"}, {"vin": "OTHER"}])), max_size=6
    )
)
async def test_removal_requires_a_complete_list_without_the_vehicle(records):
    cloud = ToyotaCloud([])
    cloud.vehicles = records
    runtime = ToyotaRuntimeData(cloud.make_client(), None, None, datetime.now(UTC))
    entry = SimpleNamespace(
        entry_id="test", state=config_entries.ConfigEntryState.LOADED, runtime_data=runtime
    )
    device = SimpleNamespace(identifiers={(DOMAIN, "TESTVIN")})
    allowed = await async_remove_config_entry_device(Mock(), entry, device)
    assert allowed == all(record == {"vin": "OTHER"} for record in records)


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["A", "B", None]),
            st.sampled_from(["A", "B", None]),
            st.integers(0, 6),
            st.integers(-1, 4),
            st.booleans(),
        ),
        max_size=16,
    )
)
async def test_notification_delivery_is_ordered_and_once_per_vehicle(messages):
    started = datetime(2026, 1, 1, tzinfo=UTC)
    vehicles = [make_vehicle(), make_vehicle()]
    coordinator = SimpleNamespace(data=vehicles)
    received = {"A": [], "B": []}
    entities = []
    for vehicle, vin in zip(vehicles, received, strict=True):
        vehicle._vin = vin
        entity = ToyotaNotificationEvent(started, coordinator, "Notifications", vin)
        entity._trigger_event = lambda kind, item, vin=vin: received[vin].append(item["message_id"])
        entity.async_write_ha_state = lambda: None
        entities.append(entity)

    rows = []
    for group, car, number, delta, text in messages:
        item = {
            "vin": car,
            "messageId": str(number) if text else number,
            "notificationDate": (started + timedelta(minutes=delta)).isoformat(),
        }
        rows.append({"vin": group, "notifications": [item]})

    async def read():
        return client.history

    client = SimpleNamespace(get_notification_history=read)
    for batch in (rows, [], rows[::-1], None):
        client.history = batch
        await _read_notification_history(client, vehicles)
        for entity in entities:
            entity._handle_coordinator_update()
    for vin, actual in received.items():
        first = {}
        for group, car, number, delta, _ in sorted(messages, key=lambda x: x[3]):
            if (car or group) == vin:
                first.setdefault(str(number), delta)
        assert actual == [number for number, delta in first.items() if delta > 0]


@given(
    fields=st.lists(st.sampled_from(sorted(TO_REDACT)), min_size=1, max_size=10),
    wrappers=st.lists(st.booleans(), max_size=5),
    outage=st.booleans(),
)
async def test_diagnostics_redact_nested_fields_without_mutating_inputs(fields, wrappers, outage):
    def records(value):
        nested = [{field: value, "index": i} for i, field in enumerate(fields)]
        for array in wrappers:
            nested = [nested] if array else {"section": nested}
        return nested

    marker = "private-test-value"
    nested = records(marker)
    car = {**payloads.vehicle_entry("21MM", False), "vin": marker, "nested": nested}
    cloud = ToyotaCloud([car])
    cloud.telemetry[marker]["nested"] = nested
    client = cloud.make_client()
    if outage:

        async def unavailable():
            raise RuntimeError(marker)

        client.get_user_vehicle_list = unavailable
    vehicle = make_vehicle(client)
    vehicle._vin = marker
    vehicle.notifications = [{"messageId": 1, "title": marker, "message": marker}]
    runtime = ToyotaRuntimeData(client, SimpleNamespace(data=[vehicle]), None, datetime.now(UTC))
    data = {"extra": nested, "tokens": {"access_token": marker}}
    entry = SimpleNamespace(
        data=data, options={}, state=config_entries.ConfigEntryState.LOADED, runtime_data=runtime
    )
    report = await async_get_config_entry_diagnostics(None, entry)
    assert marker not in json.dumps(report)
    redacted = records(REDACTED)
    assert report["config_entry"]["extra"] == redacted
    if not outage:
        assert report["vehicle_list"]["data"][0]["nested"] == redacted
        assert report["telemetry"]["data"][0]["nested"] == redacted
    assert data["tokens"]["access_token"] == marker
    assert data["extra"] == records(marker)


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["A", "B"]),
            st.sampled_from(
                [
                    "ack",
                    "data",
                    "complete",
                    "error",
                    "schema",
                    "timer",
                    "region",
                    "toggle",
                    "reconnect",
                ]
            ),
        ),
        min_size=1,
        max_size=18,
    )
)
async def test_subscription_recovery_keeps_other_vehicles_live(events):
    cloud = ToyotaCloud([])
    handler = ToyotaWebSocketHandler(cloud.make_client())
    contexts = {"A": {"region": "US"}, "B": {"region": "CA"}, "always": {}}
    handler._running = True
    handler._vehicle_contexts = contexts.copy()

    async def connect():
        # Drive frames here, keeping the handler's normal retry tasks and cancellation.
        handler._task = asyncio.create_task(asyncio.Event().wait())
        handler._ws = await cloud.session.ws_connect("wss://test")
        await handler._handle_message({"type": "connection_ack"}, cloud.access_token, "guid")

    basic = set()
    retired = set()
    cached = {}
    try:
        await connect()
        for vin, event in events:
            before = handler._subscriptions.copy()
            sid = before.get(vin)
            if event == "reconnect":
                await handler._disconnect()
                await connect()
            elif event in ("toggle", "region"):
                if event == "toggle" and vin in contexts:
                    del contexts[vin]
                else:
                    old = contexts.get(vin, {}).get("region")
                    contexts[vin] = {"region": "CA" if old == "US" else "US"}
                basic.discard(vin)
                cached.pop(vin, None)
                await handler.update_vehicle_contexts(contexts)
                if vin in contexts:
                    await handler._retry_tasks[vin]
            elif event == "timer":
                if vin in handler._retry_tasks:
                    # Run the pending timeout or resubscription without waiting on wall time.
                    handler._schedule_retry(vin, delay=0)
                    await handler._retry_tasks[vin]
            elif sid:
                frame = {"type": event, "id": sid}
                if event == "ack":
                    frame["type"] = "start_ack"
                elif event == "data":
                    cached[vin] = {"vin": vin, "telemetry": {"odo": {"value": 123}}}
                    frame["payload"] = {"data": {"onVehicleStatusUpdated": cached[vin]}}
                elif event == "schema":
                    basic.add(vin)
                    frame.update(
                        type="error",
                        payload={
                            "errors": [{"message": "Validation error of type FieldUndefined"}]
                        },
                    )
                await handler._handle_message(frame, cloud.access_token, "guid")
            if event != "reconnect":
                for other, sub_id in before.items():
                    if other != vin:
                        assert handler._subscriptions[other] == sub_id
            current = set(handler._subscriptions.values())
            retired.update(set(before.values()) - current)
            assert retired.isdisjoint(current)
            assert handler._subscriptions.keys() | handler._retry_tasks.keys() == contexts.keys()
            assert handler._subscription_tokens.keys() == handler._subscriptions.keys()
            assert handler._basic_status_vins == basic
            assert handler._cached_status == cached
    finally:
        await handler.stop()
    assert not handler._retry_tasks and not handler._subscriptions
