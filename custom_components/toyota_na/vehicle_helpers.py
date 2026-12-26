"""Pure helpers for normalizing Toyota vehicle metadata and state."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

_POSITION_STATES = {
    "close": True,
    "closed": True,
    "open": False,
    "opened": False,
}
_LOCK_STATES = {
    "lock": True,
    "locked": True,
    "unlock": False,
    "unlocked": False,
}


def vehicle_vin(record: Any) -> str | None:
    """Read a usable vehicle identifier from a Toyota response."""
    vin = record.get("vin") if isinstance(record, dict) else None
    return vin if isinstance(vin, str) and vin and vin == vin.strip() else None


def vehicle_route(vehicle: Mapping[str, Any]) -> tuple[str, str, str | None]:
    """Return the region, brand and backdoor type that requests for a vehicle carry."""
    region = vehicle.get("region")
    brand = vehicle.get("brand")
    backdoor_type = vehicle.get("backdoorType")
    return (
        region.upper() if isinstance(region, str) and region else "US",
        brand.upper() if isinstance(brand, str) and brand else "T",
        backdoor_type.lower() if isinstance(backdoor_type, str) and backdoor_type else None,
    )


def has_remote_subscription(vehicle: Mapping[str, Any]) -> bool:
    """Normalize the subscription shapes returned by different API generations."""
    remote_status = vehicle.get("remoteSubscriptionStatus")
    subscription_status = vehicle.get("subscriptionStatus")
    if isinstance(remote_status, str) and remote_status:
        return remote_status.upper() == "ACTIVE"
    if isinstance(subscription_status, str) and subscription_status:
        return subscription_status.upper() in ("ACTIVE", "SUBSCRIBED")
    return vehicle.get("remoteSubscriptionExists") is True


def app_string(value: Any) -> str | None:
    """Read a JSON value as the app's Gson String fields do: scalars become text."""
    if isinstance(value, str):
        return value
    if isinstance(value, (bool, int, float)):
        return json.dumps(value)
    return None


def app_flag(value: Any) -> bool:
    """Read a JSON value as the app's Gson Boolean fields do, including "true" as text."""
    return value is True or (isinstance(value, str) and value.lower() == "true")


def app_int(value: Any) -> int | None:
    """Read a JSON value as the app's Gson Integer fields do: integral numbers, also as text."""
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            try:
                value = float(value.strip())
            except ValueError:
                return None
    return int(value) if type(value) is float and value.is_integer() else None


def normalize_remote_display(value: Any) -> int | None:
    """Return Toyota's remote activation state."""
    return app_int(value)


def is_electric_vehicle(vehicle: Mapping[str, Any]) -> bool:
    """Normalize electric-vehicle markers returned by different generations."""
    fuel_type = vehicle.get("fuelType")
    return vehicle.get("evVehicle") is True or (
        isinstance(fuel_type, str) and fuel_type.upper() in ("E", "I")
    )


def is_plug_in_hybrid(vehicle: Mapping[str, Any]) -> bool:
    """Match the fuel type Toyota's app uses for plug-in hybrids."""
    fuel_type = vehicle.get("fuelType")
    return isinstance(fuel_type, str) and fuel_type.upper() == "I"


def first_capability(
    remote: Mapping[str, Any],
    extended: Mapping[str, Any],
    keys: Iterable[str],
) -> bool | None:
    """Return the first explicitly reported capability value."""
    for key in keys:
        if key in remote:
            value = remote[key]
            if isinstance(value, bool):
                return value
        if key in extended:
            value = extended[key]
            if isinstance(value, bool):
                return value
    return None


def normalize_position(value: Any) -> bool | None:
    """Return True for closed, False for open, and None for unknown."""
    if not isinstance(value, str):
        return None
    return _POSITION_STATES.get(value.lower())


def normalize_lock(value: Any) -> bool | None:
    """Return True for locked, False for unlocked, and None for unknown."""
    if not isinstance(value, str):
        return None
    return _LOCK_STATES.get(value.lower())


def normalize_engine_state(value: Any) -> bool | None:
    """Normalize REST and GraphQL engine states, preserving unknown values."""
    normalized = str(value).lower()
    if normalized in ("on", "running", "started", "true", "1"):
        return True
    if normalized in ("off", "stopped", "false", "0"):
        return False
    return None


def can_extend_remote_runtime(engine: Mapping[str, Any]) -> bool:
    stop_time = parse_api_timestamp(engine.get("stopTime"))
    return (
        engine.get("running") is True
        and str(engine.get("lastUpdateBy", "")).lower() == "remote"
        and bool(engine.get("status"))
        and str(engine["status"]).lower() not in ("pending", "extendedrunning")
        and stop_time is not None
        and stop_time > datetime.now(UTC)
    )


def first_status_code(*values: Any) -> Any:
    """Skip missing or blank Toyota status fields, preserving numeric zero."""
    for value in values:
        if value is not None and (not isinstance(value, str) or value.strip()):
            return value
    return None


def normalize_charging_state(value: Any) -> bool | None:
    """Distinguish active charging from waiting, completion, and power supply."""
    normalized = str(value).lower()
    if normalized in ("charging", "40", "56", "active", "in_progress", "in-progress"):
        return True
    if normalized in (
        "12",
        "36",
        "45",
        "60",
        "unplugged",
        "charge_now",
        "resume_charging",
        "no_controls",
        "unavailable",
        "external_power_active",
        "external_power_active_hybrid",
    ):
        return False
    return None


def plugged_in(plug_status: Any, connector_status: Any, charging_state: Any) -> bool | None:
    """Infer a physical connection only from unambiguous, agreeing evidence."""
    codes = {str(plug_status).lower(), str(charging_state).lower()}
    connector = str(connector_status).lower()
    connected = connector in ("5", "locked", "connected") or any(
        code in ("32", "36", "45", "60", "plugged_in", "charge_now", "resume_charging")
        or normalize_charging_state(code) is True
        for code in codes
    )
    disconnected = connector in ("2", "disconnected") or not codes.isdisjoint(("12", "unplugged"))
    return connected if connected != disconnected else None


def opening_state_from_values(
    values: Iterable[Mapping[str, Any]],
) -> tuple[bool | None, bool | None]:
    """Extract position and lock state without relying on response order."""
    values = list(values)
    closed = None
    active_locks = set()
    fallback_locks = set()
    for item in values:
        value = item.get("value")
        if closed is None:
            closed = normalize_position(value)
        locked = normalize_lock(value)
        if locked is not None:
            # A reported locked value can carry status=0.
            if locked or "status" not in item:
                fallback_locks.add(locked)
            if item.get("status") == 1:
                active_locks.add(locked)
    if values and all(normalize_lock(item.get("value")) is not None for item in values):
        # Some vehicles report only a lock state. Toyota's app shows an opening as
        # closed unless a value says it is open.
        closed = True
    locks = active_locks or fallback_locks
    return closed, next(iter(locks)) if len(locks) == 1 else None


def merge_opening_states(
    first: tuple[bool | None, bool | None],
    second: tuple[bool | None, bool | None],
) -> tuple[bool | None, bool | None]:
    """Combine sections for one opening: open or unlocked if either says so."""

    def either(a: bool | None, b: bool | None) -> bool | None:
        if a is False or b is False:
            return False
        if a is True or b is True:
            return True
        return None

    return either(first[0], second[0]), either(first[1], second[1])


def opening_state_from_graphql(
    opening: Mapping[str, Any],
) -> tuple[bool | None, bool | None]:
    """Extract position and lock state from an AppSync opening object."""
    position = opening.get("position") or {}
    lock = opening.get("lock") or {}
    return normalize_position(position.get("status")), normalize_lock(lock.get("status"))


def backdoor_state_from_graphql(
    vehicle_state: Mapping[str, Any], backdoor_type: str | None
) -> tuple[bool | None, bool | None]:
    """Read the cargo opening like Toyota's app, which counts a trunk and hatch as one."""
    hatch, trunk, tailgate = (
        opening_state_from_graphql(vehicle_state.get(key) or {})
        for key in ("hatch", "trunk", "tailgate")
    )
    cargo = merge_opening_states(hatch, trunk)
    unknown = (None, None)
    if isinstance(backdoor_type, str) and backdoor_type.lower() == "tailgate":
        return cargo if tailgate == unknown else tailgate
    return tailgate if cargo == unknown else cargo


def parse_api_timestamp(value: Any) -> datetime | None:
    """Parse the ISO-8601 timestamp variants returned by Toyota APIs."""
    if not isinstance(value, str) or not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None
