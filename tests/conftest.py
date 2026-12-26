"""Fixtures that set up the integration in a real Home Assistant."""

from dataclasses import dataclass
from unittest.mock import AsyncMock

import pytest
from common import FakeClient, FakeWebSocket, account_entry, set_up
from ha_helpers import HomeAssistantSnapshotExtension, MockConfigEntry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from hypothesis import settings
from syrupy.assertion import SnapshotAssertion
from toyota_cloud import ToyotaCloud

from custom_components.toyota_na.const import DOMAIN
from custom_components.toyota_na.wake_policy import CONF_WAKE_INTERVAL

# Regular CI repeats the same examples. Sample fresh sequences before each release.
settings.register_profile(
    "release", settings.get_profile("ci"), max_examples=2000, derandomize=False
)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(request: pytest.FixtureRequest) -> None:
    """Enable custom components only for tests that already need Home Assistant."""
    if "hass" in request.fixturenames:
        request.getfixturevalue("enable_custom_integrations")


@pytest.fixture
def snapshot(snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """Store snapshots in tests/snapshots on every supported Home Assistant version."""
    return snapshot.use_extension(HomeAssistantSnapshotExtension)


@dataclass
class Account:
    entry: MockConfigEntry
    coordinator: DataUpdateCoordinator
    client: FakeClient
    get_vehicles: AsyncMock
    websocket: FakeWebSocket

    async def publish(self):
        """Send edited vehicle readings to the entities without polling Toyota."""
        self.coordinator.async_set_updated_data(self.coordinator.data)
        await self.coordinator.hass.async_block_till_done()


@pytest.fixture
async def setup_account(hass, caplog, monkeypatch):
    """Load a test account and unload it while its cloud patches are still active."""
    # Poll right after a command. Locks import their own copy of the delay.
    for module in ("", ".lock"):
        monkeypatch.setattr(f"custom_components.toyota_na{module}.COMMAND_REFRESH_DELAY", 0)

    async def setup(*, options=None, data=None):
        # A wake interval of 0 keeps setup from waking the vehicle.
        entry = account_entry(options={CONF_WAKE_INTERVAL: 0, **(options or {})}, data=data)
        entry.add_to_hass(hass)
        await set_up(hass, entry, caplog)
        return entry

    yield setup
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.fixture
def setup_vehicles(setup_account, monkeypatch):
    """Return the given vehicles on every coordinator refresh."""
    monkeypatch.setattr("custom_components.toyota_na.ToyotaOneClient", FakeClient)
    monkeypatch.setattr("custom_components.toyota_na.ToyotaWebSocketHandler", FakeWebSocket)

    async def setup(vehicles, *, options=None, data=None) -> Account:
        get_vehicles = AsyncMock(return_value=vehicles)
        monkeypatch.setattr("custom_components.toyota_na.get_vehicles", get_vehicles)
        entry = await setup_account(options=options, data=data)
        runtime = entry.runtime_data
        return Account(entry, runtime.coordinator, runtime.client, get_vehicles, runtime.ws_handler)

    return setup


@pytest.fixture
def toyota(hass, setup_account, monkeypatch):
    """Set up an account against a fake cloud serving the given vehicles."""
    hass.config.units = US_CUSTOMARY_SYSTEM

    async def setup(vehicles):
        cloud = ToyotaCloud(vehicles)
        monkeypatch.setattr(
            "custom_components.toyota_na.async_create_clientsession",
            lambda *args, **kwargs: cloud.session,
        )
        return cloud, await setup_account()

    return setup
