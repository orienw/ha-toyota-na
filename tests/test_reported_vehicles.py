"""The integration against what Toyota returned for reporters' vehicles.

Every other test answers from payloads written from the app. These answer from diagnostics
downloads, saved by `diagnostics_fixture`, so they show what real responses turn into.
"""

import json
from functools import partial
from unittest.mock import patch

import payloads
import pytest
from common import FakeWebSocket, account_entry, set_up
from diagnostics_fixture import FIXTURES, SECTIONS, ReportedClient, fixture_from_download
from ha_helpers import get_diagnostics_for_config_entry
from homeassistant.components.diagnostics import REDACTED
from homeassistant.helpers import entity_registry as er

from custom_components.toyota_na.wake_policy import CONF_WAKE_INTERVAL


def entity_states(hass, entry) -> dict[str, str]:
    """Each entity's state and unit, by vehicle position and name so VINs don't matter."""
    vins = [vehicle.vin for vehicle in entry.runtime_data.coordinator.data]
    states = {}
    for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        vin, _, name = item.unique_id.partition(".")
        state = hass.states.get(item.entity_id)
        unit = state.attributes.get("unit_of_measurement", "") if state else ""
        states[f"{vins.index(vin)} {item.domain} {name}"] = (
            f"{state.state} {unit}".strip() if state else "disabled"
        )
    return states


async def replay(hass, fixture, caplog):
    """Set up an account whose cloud answers from the fixture."""
    with (
        patch("custom_components.toyota_na.ToyotaOneClient", partial(ReportedClient, fixture)),
        patch("custom_components.toyota_na.ToyotaWebSocketHandler", FakeWebSocket),
    ):
        entry = account_entry(options={**fixture["options"], CONF_WAKE_INTERVAL: 0})
        entry.add_to_hass(hass)
        await set_up(hass, entry, caplog)
    return entry


async def test_a_download_replays_into_the_reporters_entities(hass, hass_client, toyota, caplog):
    _, entry = await toyota(
        [
            payloads.vehicle_entry("24MM", True),
            payloads.vehicle_entry("21MM", False),
            payloads.vehicle_entry("17CY", True),
        ]
    )
    reported = entity_states(hass, entry)
    download = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    await hass.config_entries.async_remove(entry.entry_id)

    # A section the cloud never answered would replay as nothing and prove nothing.
    for section in SECTIONS:
        assert any(download[section]["data"]) or section == "notification_history", section

    fixture = fixture_from_download({"data": download})
    replayed = entity_states(hass, await replay(hass, fixture, caplog))

    assert replayed == reported


async def test_malformed_vehicle_entries_do_not_shift_readings(hass, hass_client, toyota):
    first = payloads.vehicle_entry("24MM", True)
    second = payloads.vehicle_entry("21MM", False)
    cloud, entry = await toyota([first, second])
    cloud.telemetry[second["vin"]] = payloads.telemetry(1)
    original = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    cloud.vehicles = [
        "unexpected",
        {"generation": "21MM"},
        {"vin": ""},
        {"vin": "  "},
        first,
        {"vin": f" {second['vin']} ", "generation": "21MM"},
        {"vin": 123},
        {"vin": [first["vin"]]},
        {"vin": None},
        second,
    ]
    mixed = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    for section in SECTIONS:
        assert mixed[section] == original[section], section
    assert fixture_from_download(mixed) == fixture_from_download(original)


def test_older_downloads_can_omit_sections_but_cannot_shift_readings():
    download = {
        "vehicle_list": {"data": [{"vin": REDACTED}, {"vin": REDACTED}]},
        "telemetry": {"data": [None, {"odometer": 12345}]},
    }
    first, second = fixture_from_download(download)["vehicles"]
    assert first["telemetry"] is None
    assert second["telemetry"] == {"odometer": 12345}
    assert second["tire_pressure"] is None

    # Earlier reports also redacted unusable VINs, leaving no way to tell which was skipped.
    download["telemetry"]["data"] = [{"odometer": 12345}]
    with pytest.raises(ValueError, match="telemetry"):
        fixture_from_download(download)


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda path: path.stem)
async def test_reported_vehicle(hass, path, snapshot, freezer, caplog):
    fixture = json.loads(path.read_text())
    freezer.move_to(fixture["recorded"])
    entry = await replay(hass, fixture, caplog)
    states = entity_states(hass, entry)
    assert [f"{name}: {state}" for name, state in sorted(states.items())] == snapshot
