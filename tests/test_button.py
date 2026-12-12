"""Vehicle controls, door and location entities, and polling in a real Home Assistant."""

import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
from common import FakeClient, FakeVehicle, FakeWebSocket, account_entry, entity_id, set_up, settle
from ha_helpers import async_capture_events, async_fire_time_changed
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import EVENT_STATE_CHANGED, UnitOfPressure
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

from custom_components.toyota_na.const import CONF_WINDOW_TELEMETRY, DOMAIN
from custom_components.toyota_na.vehicle import (
    ApiVehicleGeneration,
    RemoteRequestCommand,
    VehicleFeatures,
)
from custom_components.toyota_na.vehicle_values import (
    Location,
    Measurement,
    Opening,
)
from custom_components.toyota_na.wake_policy import (
    CONF_WAKE_INTERVAL,
    LAST_VEHICLE_WAKES,
    LAST_WAKE_AT,
)

LC_CONTROLS = ["Remote Start", "Remote Stop", "Flash Hazards", "Find Vehicle", "Refresh Status"]
STALE_TRUNK = ["binary_sensor.testvin_trunk", "binary_sensor.testvin_trunk_door_lock"]


def registry_entries(hass, entry, domain):
    return [
        item
        for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if item.domain == domain
    ]


async def update(hass, account):
    account.coordinator.async_set_updated_data(account.coordinator.data)
    await hass.async_block_till_done()


def add_registry_entries(hass, entities):
    """Register entities an earlier version created, before setup runs."""
    registry = er.async_get(hass)
    for unique_id, entity in entities.items():
        registry.async_get_or_create(
            "binary_sensor", DOMAIN, unique_id, suggested_object_id=entity.split(".")[1]
        )
    return async_capture_events(hass, er.EVENT_ENTITY_REGISTRY_UPDATED)


def removed(events):
    return [event.data["entity_id"] for event in events if event.data["action"] == "remove"]


class TestButtons:
    @pytest.fixture
    async def controls(self, hass, setup_vehicles):
        vehicle = FakeVehicle(
            {
                RemoteRequestCommand.DoorLock,
                RemoteRequestCommand.DoorUnlock,
                RemoteRequestCommand.EngineStart,
                RemoteRequestCommand.EngineStop,
                RemoteRequestCommand.HazardsOn,
                RemoteRequestCommand.VehicleFinder,
            }
        )
        account = await setup_vehicles([vehicle])
        await settle(hass)
        return vehicle, account

    async def press(self, hass, name):
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": entity_id(hass, "button", f"TESTVIN.{name}")},
            blocking=True,
        )
        await hass.async_block_till_done()

    async def test_creates_only_supported_lc_controls(self, hass, controls):
        _, account = controls
        buttons = registry_entries(hass, account.entry, "button")
        assert [item.unique_id for item in buttons] == [f"TESTVIN.{name}" for name in LC_CONTROLS]
        assert [item.original_name for item in buttons] == LC_CONTROLS
        assert all(item.has_entity_name for item in buttons)
        assert hass.states.get(buttons[0].entity_id).attributes["friendly_name"] == (
            "2024 LC 500 2-DOOR COUPE Remote Start"
        )

    async def test_command_button_does_not_issue_an_extra_vehicle_wake(self, hass, controls):
        vehicle, account = controls
        polls = account.get_vehicles.await_count
        await self.press(hass, "Remote Start")
        await settle(hass)

        assert vehicle.sent == [RemoteRequestCommand.EngineStart]
        assert vehicle.refresh_requests == 0
        assert account.get_vehicles.await_count == polls + 1
        data = account.entry.data
        assert LAST_WAKE_AT in data
        assert data[LAST_VEHICLE_WAKES] == [{"vin": "TESTVIN", "timestamp": data[LAST_WAKE_AT]}]

    async def test_refresh_button_explicitly_requests_vehicle_status(self, hass, controls):
        vehicle, account = controls
        polls = account.get_vehicles.await_count
        await self.press(hass, "Refresh Status")
        await settle(hass)

        assert vehicle.refresh_requests == 1
        assert vehicle.status_reads == 3
        assert account.get_vehicles.await_count == polls
        assert LAST_WAKE_AT in account.entry.data
        assert account.entry.data[LAST_VEHICLE_WAKES][0]["vin"] == "TESTVIN"

    async def test_lock_command_does_not_issue_an_extra_vehicle_wake(self, hass, controls):
        vehicle, account = controls
        polls = account.get_vehicles.await_count
        await hass.services.async_call(
            "lock", "lock", {"entity_id": entity_id(hass, "lock", "TESTVIN.")}, blocking=True
        )
        await settle(hass)

        assert vehicle.sent == [RemoteRequestCommand.DoorLock]
        assert vehicle.refresh_requests == 0
        assert account.get_vehicles.await_count == polls
        assert vehicle.status_reads == 3
        assert LAST_WAKE_AT in account.entry.data

    async def test_primary_lock_ignores_other_lockable_openings(self, hass, controls, subtests):
        vehicle, account = controls
        lock = entity_id(hass, "lock", "TESTVIN.")
        doors = (
            VehicleFeatures.FrontDriverDoor,
            VehicleFeatures.FrontPassengerDoor,
            VehicleFeatures.RearDriverDoor,
            VehicleFeatures.RearPassengerDoor,
        )
        for door in doors:
            for locked in (True, False):
                with subtests.test(door=door, locked=locked):
                    vehicle.features = {key: Opening(closed=True, locked=True) for key in doors}
                    vehicle.features[door] = Opening(closed=True, locked=locked)
                    for key in (
                        VehicleFeatures.Trunk,
                        VehicleFeatures.Hood,
                        VehicleFeatures.GlassHatch,
                    ):
                        vehicle.features[key] = Opening(closed=True, locked=not locked)
                    await update(hass, account)
                    assert hass.states.get(lock).state == ("locked" if locked else "unlocked")

    async def test_primary_lock_is_unknown_without_reported_door_locks(
        self, hass, controls, subtests
    ):
        vehicle, account = controls
        lock = entity_id(hass, "lock", "TESTVIN.")
        for door in (
            None,
            Opening(closed=True),
            Opening(closed=False),
            Opening(closed=True, locked=None),
        ):
            for cargo_locked in (True, False):
                with subtests.test(door=door, cargo_locked=cargo_locked):
                    vehicle.features = {
                        VehicleFeatures.FrontDriverDoor: door,
                        VehicleFeatures.Trunk: Opening(closed=True, locked=cargo_locked),
                    }
                    await update(hass, account)
                    assert hass.states.get(lock).state == "unknown"

    async def test_lock_availability_tracks_capabilities(self, hass, controls):
        vehicle, account = controls
        [lock] = registry_entries(hass, account.entry, "lock")
        assert lock.has_entity_name
        assert lock.original_name is None
        assert lock.unique_id == "TESTVIN."
        assert hass.states.get(lock.entity_id).attributes["friendly_name"] == (
            "2024 LC 500 2-DOOR COUPE"
        )

        vehicle.supported.remove(RemoteRequestCommand.DoorUnlock)
        await update(hass, account)

        assert hass.states.get(lock.entity_id).state == "unavailable"


async def test_windows_and_moonroof_use_the_home_assistant_window_icon(hass, setup_vehicles):
    vehicle = FakeVehicle(set())
    windows = {
        "Front Driver Window": VehicleFeatures.FrontDriverWindow,
        "Front Passenger Window": VehicleFeatures.FrontPassengerWindow,
        "Rear Driver Window": VehicleFeatures.RearDriverWindow,
        "Rear Passenger Window": VehicleFeatures.RearPassengerWindow,
        "Moonroof": VehicleFeatures.Moonroof,
    }
    vehicle.features = {feature: Opening(closed=True) for feature in windows.values()}
    vehicle.features[VehicleFeatures.FrontDriverDoor] = Opening(closed=True, locked=True)
    account = await setup_vehicles([vehicle])

    def attributes(name):
        return hass.states.get(entity_id(hass, "binary_sensor", f"{vehicle.vin}.{name}")).attributes

    for closed in (True, False):
        for feature in windows.values():
            vehicle.features[feature] = Opening(closed=closed)
        await update(hass, account)
        for name in windows:
            assert attributes(name)["device_class"] == "window"
            assert "icon" not in attributes(name)
    assert attributes("Front Driver Door")["icon"] == "mdi:car-door"
    assert attributes("Front Driver Door Lock")["icon"] == "mdi:car-door-lock"


class TestBinarySensorCleanup:
    @pytest.mark.parametrize("closed", [True, False])
    async def test_position_only_door_does_not_report_lock_state(
        self, hass, setup_vehicles, closed
    ):
        vehicle = FakeVehicle(set())
        vehicle.features[VehicleFeatures.FrontDriverDoor] = Opening(closed=closed)
        account = await setup_vehicles([vehicle])
        lock = entity_id(hass, "binary_sensor", "TESTVIN.Front Driver Door Lock")
        door = entity_id(hass, "binary_sensor", "TESTVIN.Front Driver Door")
        assert hass.states.get(lock).attributes["device_class"] == "lock"
        assert hass.states.get(door).attributes["device_class"] == "door"
        assert hass.states.get(lock).state == "unavailable"
        assert hass.states.get(door).state == ("off" if closed else "on")

        vehicle.features[VehicleFeatures.FrontDriverDoor] = Opening(closed=None, locked=True)
        await update(hass, account)

        assert hass.states.get(lock).state == "off"
        assert hass.states.get(door).state == "unavailable"

    async def test_tailgate_removes_stale_trunk_entities(self, hass, setup_vehicles):
        vehicle = FakeVehicle(set())
        vehicle.backdoor_type = "tailgate"
        events = add_registry_entries(
            hass, dict(zip(("TESTVIN.Trunk", "TESTVIN.Trunk Door Lock"), STALE_TRUNK, strict=True))
        )

        await setup_vehicles([vehicle])

        assert removed(events) == STALE_TRUNK

    @pytest.mark.parametrize("backdoor_type", ["tailgate", "Tailgate"])
    async def test_tailgate_replaces_trunk_entities_with_tailgate(
        self, hass, setup_vehicles, backdoor_type
    ):
        vehicle = FakeVehicle(set())
        vehicle.backdoor_type = backdoor_type
        vehicle.features[VehicleFeatures.Trunk] = Opening(closed=False, locked=False)
        events = add_registry_entries(
            hass,
            {
                "TESTVIN.Trunk": STALE_TRUNK[0],
                "TESTVIN.Trunk Door Lock": STALE_TRUNK[1],
                "TESTVIN.Tailgate": "binary_sensor.testvin_tailgate",
            },
        )

        account = await setup_vehicles([vehicle])

        assert removed(events) == STALE_TRUNK
        sensors = {
            item.original_name: item
            for item in registry_entries(hass, account.entry, "binary_sensor")
        }
        assert set(sensors) == {"Tailgate", "Tailgate Lock", "Data Update Problem"}
        assert sensors["Tailgate"].unique_id == "TESTVIN.Tailgate"
        assert sensors["Tailgate Lock"].unique_id == "TESTVIN.Tailgate Lock"
        assert hass.states.get(sensors["Tailgate"].entity_id).state == "on"
        assert hass.states.get(sensors["Tailgate Lock"].entity_id).state == "on"

    @pytest.mark.parametrize("backdoor_type", ["trunk", "hatch", None])
    async def test_other_backdoors_keep_trunk_entities(self, hass, setup_vehicles, backdoor_type):
        vehicle = FakeVehicle(set())
        vehicle.backdoor_type = backdoor_type
        vehicle.features[VehicleFeatures.Trunk] = Opening(closed=True, locked=True)
        events = add_registry_entries(hass, {"TESTVIN.Trunk": STALE_TRUNK[0]})

        account = await setup_vehicles([vehicle])

        assert removed(events) == []
        assert {
            item.unique_id for item in registry_entries(hass, account.entry, "binary_sensor")
        } == {
            "TESTVIN.Trunk",
            "TESTVIN.Trunk Door Lock",
            "TESTVIN.Data Update Problem",
        }


class TestNumericSensors:
    @pytest.mark.parametrize(
        ("value", "unit", "expected"),
        [
            (240, "kPa", 34.8),
            (240, "kpa", 34.8),
            (2.4, "bar", 34.8),
            (2.4, "BAR", 34.8),
            (0, "kPa", 0.0),
        ],
    )
    async def test_pressure_sensor_converts_reported_units_to_psi(
        self, hass, setup_vehicles, value, unit, expected
    ):
        hass.config.units = US_CUSTOMARY_SYSTEM
        vehicle = FakeVehicle(set())
        vehicle.features[VehicleFeatures.SpareTirePressure] = Measurement(value, unit)
        await setup_vehicles([vehicle])

        state = hass.states.get(entity_id(hass, "sensor", "TESTVIN.Spare Tire Pressure"))
        assert float(state.state) == pytest.approx(expected, abs=0.05)
        assert state.attributes["unit_of_measurement"] == UnitOfPressure.PSI
        assert state.attributes["device_class"] == SensorDeviceClass.PRESSURE

    async def test_pressure_sensor_uses_kpa_in_metric_home_assistant(self, hass, setup_vehicles):
        hass.config.units = METRIC_SYSTEM
        vehicle = FakeVehicle(set())
        vehicle.features[VehicleFeatures.SpareTirePressure] = Measurement(240, "kPa")
        await setup_vehicles([vehicle])

        state = hass.states.get(entity_id(hass, "sensor", "TESTVIN.Spare Tire Pressure"))
        assert float(state.state) == pytest.approx(240.0, abs=0.01)
        assert state.attributes["unit_of_measurement"] == UnitOfPressure.KPA
        assert state.attributes["device_class"] == SensorDeviceClass.PRESSURE

    async def test_native_and_missing_pressure_values_do_not_need_conversion(
        self, hass, setup_vehicles, subtests
    ):
        hass.config.units = US_CUSTOMARY_SYSTEM
        vehicle = FakeVehicle(set())
        vehicle.features[VehicleFeatures.SpareTirePressure] = Measurement(35, "psi")
        account = await setup_vehicles([vehicle])
        pressure = entity_id(hass, "sensor", "TESTVIN.Spare Tire Pressure")
        for value, unit in ((35, "psi"), (35, "PSI"), (35, ""), (35, None), (None, "kPa")):
            with subtests.test(value=value, unit=unit):
                vehicle.features[VehicleFeatures.SpareTirePressure] = Measurement(value, unit)
                await update(hass, account)
                assert hass.states.get(pressure).state == ("unknown" if value is None else "35")
        vehicle.features[VehicleFeatures.SpareTirePressure] = Measurement(35, "atm")
        await update(hass, account)
        assert hass.states.get(pressure).state == "unknown"


class TestDeviceTracker:
    async def test_tracker_only_fires_a_state_change_when_its_location_changes(
        self, hass, setup_vehicles
    ):
        vehicle = FakeVehicle(set())
        vehicle.features[VehicleFeatures.ParkingLocation] = Location(34.05, -118.25)
        account = await setup_vehicles([vehicle])
        tracker = entity_id(hass, "device_tracker", "TESTVIN.Last Parked Location")
        events = async_capture_events(hass, EVENT_STATE_CHANGED)

        await account.coordinator.async_refresh()
        await update(hass, account)
        assert not [event for event in events if event.data["entity_id"] == tracker]

        vehicle.features[VehicleFeatures.ParkingLocation] = Location(34.06, -118.25)
        await update(hass, account)
        assert [
            event.data["new_state"].attributes["latitude"]
            for event in events
            if event.data["entity_id"] == tracker
        ] == [34.06]

    async def test_unsubscribed_vehicle_exposes_both_location_entities(self, hass, setup_vehicles):
        vehicle = FakeVehicle(set())
        vehicle.subscribed = False
        location = Location(34.05, -118.25)
        vehicle.features = {
            VehicleFeatures.ParkingLocation: location,
            VehicleFeatures.RealTimeLocation: location,
        }

        account = await setup_vehicles([vehicle])

        assert [
            (item.original_name, item.disabled_by is None)
            for item in registry_entries(hass, account.entry, "device_tracker")
        ] == [("Last Parked Location", True), ("Current Location", False)]


class TestCoordinatorUpdate:
    @pytest.mark.parametrize("previous_wake", [None, 0])
    async def test_existing_entry_without_wake_option_only_reads_cloud(
        self, hass, freezer, caplog, previous_wake
    ):
        data = (
            {LAST_VEHICLE_WAKES: [{"vin": "TESTVIN24", "timestamp": previous_wake}]}
            if previous_wake is not None
            else {}
        )
        entry = account_entry(data=data)
        entry.add_to_hass(hass)
        with (
            patch("custom_components.toyota_na.ToyotaOneClient", FakeClient),
            patch("custom_components.toyota_na.ToyotaWebSocketHandler", FakeWebSocket),
            patch("custom_components.toyota_na.COMMAND_REFRESH_DELAY", 0),
        ):
            await set_up(hass, entry, caplog)
            try:
                client = entry.runtime_data.client
                client.get_user_vehicle_list.assert_awaited_once()
                client.graphql_refresh_status.assert_not_awaited()

                freezer.tick(timedelta(seconds=601))
                async_fire_time_changed(hass, dt_util.utcnow())
                await hass.async_block_till_done()

                assert client.get_user_vehicle_list.await_count == 2
                assert client.get_notification_history.await_count == 2
                assert client.get_vehicle_health_report.await_count == 2
                client.graphql_refresh_status.assert_not_awaited()
                assert entry.options == {}
                assert entry.data.get(LAST_VEHICLE_WAKES) == data.get(LAST_VEHICLE_WAKES)
            finally:
                assert await hass.config_entries.async_unload(entry.entry_id)

    async def test_poll_reconciles_only_current_push_capable_vehicles(
        self, hass, setup_vehicles, caplog
    ):
        vehicles = []
        for vin, generation, subscribed in (
            ("NEWVIN", ApiVehicleGeneration.MM21, True),
            ("OTHERNEWVIN", ApiVehicleGeneration.MM24, True),
            ("EXPIREDVIN", ApiVehicleGeneration.MM24, False),
            ("LEGACYVIN", ApiVehicleGeneration.CY17, True),
        ):
            vehicle = FakeVehicle(set(), vin=vin)
            vehicle.generation = generation
            vehicle.subscribed = subscribed
            vehicle.region = "CA"
            vehicles.append(vehicle)
        account = await setup_vehicles(vehicles)
        # Polls during setup already pushed the contexts once.
        account.websocket.update_vehicle_contexts.reset_mock()
        caplog.clear()

        await account.coordinator.async_refresh()
        await hass.async_block_till_done()

        assert account.coordinator.data == vehicles
        account.websocket.update_vehicle_contexts.assert_awaited_once_with(
            {
                "NEWVIN": {"region": "CA", "backdoor_type": "trunk"},
                "OTHERNEWVIN": {"region": "CA", "backdoor_type": "trunk"},
                "EXPIREDVIN": {"region": "CA", "backdoor_type": "trunk"},
            }
        )
        assert not [
            record
            for record in caplog.records
            if record.name.startswith("custom_components.toyota_na")
            and record.levelno >= logging.WARNING
        ]

    @pytest.mark.parametrize("interval", [2 * 3600, 12 * 3600])
    async def test_automatic_wakes_schedule_one_followup_poll(self, hass, setup_vehicles, interval):
        vehicles = [FakeVehicle(set(), vin="FIRSTVIN"), FakeVehicle(set(), vin="SECONDVIN")]
        account = await setup_vehicles(vehicles)
        await settle(hass)
        # Neither vehicle has a recorded wake, so the next poll wakes both.
        hass.config_entries.async_update_entry(
            account.entry, options={CONF_WAKE_INTERVAL: interval}
        )
        polls = account.get_vehicles.await_count

        await account.coordinator.async_refresh()
        await hass.async_block_till_done()
        # A second follow-up would have waited out the cooldown of the first.
        await settle(hass)

        assert account.coordinator.data == vehicles
        assert [vehicle.refresh_requests for vehicle in vehicles] == [1, 1]
        # This poll and one follow-up.
        assert account.get_vehicles.await_count == polls + 2

    async def test_failed_automatic_wake_waits_the_configured_interval(
        self, setup_vehicles, freezer
    ):
        vehicle = FakeVehicle(set())
        with patch.object(vehicle, "poll_vehicle_refresh", side_effect=RuntimeError) as wake:
            account = await setup_vehicles([vehicle], options={CONF_WAKE_INTERVAL: 7200})
            wake.assert_awaited_once()
            freezer.tick(timedelta(minutes=10))
            await account.coordinator.async_refresh()
            wake.assert_awaited_once()

            freezer.tick(timedelta(minutes=110))
            await account.coordinator.async_refresh()
            assert wake.await_count == 2


class TestOptionsFlow:
    async def open(self, hass, *, options=None):
        entry = account_entry(options=options or {})
        entry.add_to_hass(hass)
        return entry, await hass.config_entries.options.async_init(entry.entry_id)

    async def test_default_selects_cloud_updates_only(self, hass):
        _, result = await self.open(hass)

        assert result["data_schema"]({}) == {CONF_WAKE_INTERVAL: "0", CONF_WINDOW_TELEMETRY: False}

    async def test_manual_only_is_saved(self, hass):
        entry, result = await self.open(hass)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_WAKE_INTERVAL: "0"}
        )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == ""
        assert result["data"] == {CONF_WAKE_INTERVAL: 0, CONF_WINDOW_TELEMETRY: False}
        assert entry.options == {CONF_WAKE_INTERVAL: 0, CONF_WINDOW_TELEMETRY: False}

    @pytest.mark.parametrize("interval", [0, 2 * 3600, 12 * 3600])
    async def test_saved_interval_is_selected_when_reopened(self, hass, interval):
        _, result = await self.open(hass, options={CONF_WAKE_INTERVAL: interval})

        assert result["data_schema"]({}) == {
            CONF_WAKE_INTERVAL: str(interval),
            CONF_WINDOW_TELEMETRY: False,
        }

    async def test_window_telemetry_is_saved_and_selected_when_reopened(self, hass):
        entry, result = await self.open(hass)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_WAKE_INTERVAL: "0", CONF_WINDOW_TELEMETRY: True}
        )

        assert entry.options == {CONF_WAKE_INTERVAL: 0, CONF_WINDOW_TELEMETRY: True}
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["data_schema"]({})[CONF_WINDOW_TELEMETRY] is True
