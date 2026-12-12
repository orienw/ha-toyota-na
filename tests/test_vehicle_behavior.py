import asyncio
import json
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from common import (
    LEXUS_21MM_COUPE,
    TWENTY_FOUR_MM_PHEV,
    make_17cy_vehicle,
    make_24mm_vehicle,
    make_vehicle,
)

from custom_components.toyota_na import websocket_handler as websocket_module
from custom_components.toyota_na.client import ToyotaOneClient
from custom_components.toyota_na.vehicle import (
    ApiVehicleGeneration,
    RemoteRequestCommand,
    ToyotaVehicle,
    VehicleFeatures,
)
from custom_components.toyota_na.vehicle_discovery import get_vehicles
from custom_components.toyota_na.vehicle_helpers import (
    has_remote_subscription,
    normalize_remote_display,
)
from custom_components.toyota_na.wake_policy import (
    CONF_WAKE_INTERVAL,
    LAST_VEHICLE_WAKES,
    automatic_wake_due,
    automatic_wake_interval,
    record_vehicle_wake,
)
from custom_components.toyota_na.websocket_handler import ToyotaWebSocketHandler

ROOT = Path(__file__).resolve().parents[1]


class VehicleMetadataTests(unittest.TestCase):
    def test_commands_use_reported_capabilities(self):
        vehicle = make_vehicle()

        self.assertTrue(vehicle.supports_command(RemoteRequestCommand.DoorLock))
        self.assertTrue(vehicle.supports_command(RemoteRequestCommand.EngineStart))
        self.assertTrue(vehicle.supports_command(RemoteRequestCommand.HazardsOn))
        self.assertTrue(vehicle.supports_command(RemoteRequestCommand.VehicleFinder))

        vehicle._remote_capabilities = {"hazardCapable": False}
        vehicle._extended_capabilities = {}
        self.assertFalse(vehicle.supports_command(RemoteRequestCommand.HazardsOn))
        self.assertTrue(vehicle.supports_command(RemoteRequestCommand.Refresh))

        vehicle._remote_capabilities = {"hazardCapable": None}
        self.assertTrue(vehicle.supports_command(RemoteRequestCommand.HazardsOn))

    def test_engine_commands_follow_remote_engine_start_stop(self):
        directional_off = {"estartEnabled": False, "estopEnabled": False}
        for remote, extended, supported in (
            ({"estartStopCapable": True, **directional_off}, {"remoteEngineStartStop": True}, True),
            ({"estartStopCapable": True}, {"remoteEngineStartStop": False}, False),
            ({"estartStopCapable": False}, {"remoteEngineStartStop": True}, True),
            ({"estartStopCapable": True, **directional_off}, {}, True),
            ({"estartStopCapable": False, "estartEnabled": True}, {}, False),
        ):
            for make in (make_vehicle, make_17cy_vehicle):
                with self.subTest(make=make.__name__, remote=remote, extended=extended):
                    vehicle = make()
                    vehicle._remote_capabilities = remote
                    vehicle._extended_capabilities = extended
                    for command in (
                        RemoteRequestCommand.EngineStart,
                        RemoteRequestCommand.EngineStop,
                    ):
                        self.assertEqual(vehicle.supports_command(command), supported)

    def test_vehicle_finder_requires_explicit_capability_and_transport(self):
        vehicle = make_vehicle()
        vehicle._remote_capabilities = {}
        vehicle._extended_capabilities = {}

        self.assertFalse(vehicle.supports_command(RemoteRequestCommand.VehicleFinder))

        legacy = ToyotaVehicle(
            client=object(),
            has_remote_subscription=True,
            has_electric=False,
            model_name="CAMRY",
            model_year="2018",
            vin="TESTVIN",
            region="US",
            generation=ApiVehicleGeneration.CY17,
            remote_capabilities={"vehicleFinderCapable": True},
        )
        self.assertFalse(legacy.supports_command(RemoteRequestCommand.VehicleFinder))

    def test_explicit_inactive_subscription_takes_precedence(self):
        metadata = {
            "remoteSubscriptionStatus": "INACTIVE",
            "subscriptionStatus": "SUBSCRIBED",
            "remoteSubscriptionExists": True,
        }

        self.assertFalse(has_remote_subscription(metadata))

    def test_remote_display_reads_integers_like_the_apps_gson_model(self):
        for value, expected in (
            (0, 0),
            (7, 7),
            (11, 11),
            (42, 42),
            (" 7 ", 7),
            ("10", 10),
            ("-1", -1),
            (7.0, 7),
            ("7.0", 7),
            ("7e0", 7),
            (7.5, None),
            ("7.5", None),
            (True, None),
            ("", None),
            ("seven", None),
            ("nan", None),
            ("inf", None),
            (None, None),
            ([7], None),
        ):
            with self.subTest(value=value):
                self.assertEqual(normalize_remote_display(value), expected)


class VehicleCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_generation_names_are_normalized_for_supported_vehicles(self):
        generations = ("17cy", "17CyPlus", " 21mm ", "24mM", "26bev", "ng86", " gr86 ")
        client = types.SimpleNamespace(
            get_user_vehicle_list=AsyncMock(
                return_value=[
                    {"vin": f"TEST{i}", "generation": generation}
                    for i, generation in enumerate(generations)
                ]
            )
        )
        with patch.object(ToyotaVehicle, "update", AsyncMock()):
            vehicles = await get_vehicles(client)
        self.assertEqual([f"TEST{i}" for i in range(7)], [vehicle.vin for vehicle in vehicles])
        self.assertEqual(
            ["17CY", "17CYPLUS", "21MM", "24MM", "26BEV", "NG86", "GR86"],
            [vehicle.api_generation for vehicle in vehicles],
        )

    async def test_window_telemetry_option_reaches_every_vehicle_class(self):
        client = types.SimpleNamespace(
            get_user_vehicle_list=AsyncMock(
                return_value=[
                    {"vin": "LEGACY", "generation": "17CY"},
                    {"vin": "CURRENT", "generation": "21MM"},
                ]
            )
        )
        with patch.object(ToyotaVehicle, "update", AsyncMock()):
            for enabled in (False, True, False):
                vehicles = await get_vehicles(client, window_telemetry=enabled)
                self.assertEqual([enabled, enabled], [v._window_telemetry for v in vehicles])

    async def test_unknown_generations_do_not_block_supported_vehicles(self):
        client = types.SimpleNamespace(
            get_user_vehicle_list=AsyncMock(
                return_value=[
                    {"vin": f"SKIPPED{i}", "generation": generation}
                    for i, generation in enumerate(
                        (None, "", "future", "21MM-new", "GR86-new", "pre17cy", 17, [], {})
                    )
                ]
                + [{**LEXUS_21MM_COUPE, "vin": "SUPPORTED"}]
            )
        )
        logger = "custom_components.toyota_na.vehicle_discovery"
        unsupported_vins = set()
        with (
            patch.object(ToyotaVehicle, "update", AsyncMock()) as update,
            self.assertLogs(logger, "WARNING") as logs,
        ):
            vehicles = await get_vehicles(client, unsupported_vins=unsupported_vins)
        self.assertEqual(["SUPPORTED"], [vehicle.vin for vehicle in vehicles])
        update.assert_awaited_once()
        # Only codes Toyota actually reported, and PRE17CY is known, not new.
        self.assertEqual(
            ["FUTURE", "21MM-NEW", "GR86-NEW"],
            [record.args[-1] for record in logs.records],
        )

        with (
            patch.object(ToyotaVehicle, "update", AsyncMock()),
            self.assertNoLogs(logger, "WARNING"),
        ):
            await get_vehicles(client, unsupported_vins=unsupported_vins)

    async def test_invalid_vehicle_records_do_not_block_other_vehicles(self):
        client = types.SimpleNamespace(
            get_user_vehicle_list=AsyncMock(
                return_value=[
                    None,
                    {"vin": 1, "generation": "21MM"},
                    {"vin": "  ", "generation": "21MM"},
                    {"vin": "SUPPORTED", "generation": "21MM"},
                ]
            )
        )
        with patch.object(ToyotaVehicle, "update", AsyncMock()):
            vehicles = await get_vehicles(client)
        self.assertEqual(["SUPPORTED"], [vehicle.vin for vehicle in vehicles])

    async def test_missing_vehicle_names_do_not_block_other_vehicles(self):
        client = types.SimpleNamespace(
            get_user_vehicle_list=AsyncMock(
                return_value=[
                    {"vin": "MISSING", "generation": "21MM"},
                    {"vin": "NULL", "generation": "17CY", "modelName": None, "modelYear": None},
                    {**LEXUS_21MM_COUPE, "vin": "COMPLETE"},
                ]
            )
        )
        with patch.object(ToyotaVehicle, "update", AsyncMock()):
            vehicles = await get_vehicles(client)
        self.assertEqual(["MISSING", "NULL", "COMPLETE"], [vehicle.vin for vehicle in vehicles])
        self.assertEqual(
            ["Vehicle", "Vehicle", "LC 500 2-DOOR COUPE"],
            [vehicle.model_name for vehicle in vehicles],
        )
        self.assertEqual(["", "", "2024"], [vehicle.model_year for vehicle in vehicles])

    async def test_remote_display_is_read_from_every_vehicle_list(self):
        client = types.SimpleNamespace(
            get_user_vehicle_list=AsyncMock(
                return_value=[
                    {**LEXUS_21MM_COUPE, "vin": "ACTIVE", "remoteDisplay": 7},
                    {"vin": "LEGACY", "generation": "17CY", "remoteDisplay": "10"},
                    {"vin": "MISSING", "generation": "24MM"},
                ]
            )
        )
        with patch.object(ToyotaVehicle, "update", AsyncMock()):
            vehicles = await get_vehicles(client)
            self.assertEqual([7, 10, None], [vehicle.remote_display for vehicle in vehicles])
            client.get_user_vehicle_list.return_value = [
                {**LEXUS_21MM_COUPE, "vin": "ACTIVE", "remoteDisplay": 5},
            ]
            (vehicle,) = await get_vehicles(client)
        self.assertEqual(5, vehicle.remote_display)

    async def test_missing_vehicle_names_preserve_previous_identity(self):
        previous = make_vehicle()
        previous._parse_telemetry({"fuelLevel": 61, "lastTimestamp": "2026-09-21T07:00:00Z"})
        client = types.SimpleNamespace(get_user_vehicle_list=AsyncMock())
        vehicles_by_vin = {"TESTVIN": previous}
        with patch.object(ToyotaVehicle, "update", AsyncMock()):
            for generation in ("21MM", "21mm", " 21mM "):
                with self.subTest(generation=generation):
                    client.get_user_vehicle_list.return_value = [
                        {"vin": "TESTVIN", "generation": generation}
                    ]
                    (vehicle,) = await get_vehicles(client, vehicles_by_vin=vehicles_by_vin)
                    self.assertIs(previous, vehicle)
                    self.assertEqual("LC 500 2-DOOR COUPE", vehicle.model_name)
                    self.assertEqual("2024", vehicle.model_year)
                    self.assertEqual(61, vehicle.features[VehicleFeatures.FuelLevel].value)
                    self.assertEqual(previous._feature_timestamps, vehicle._feature_timestamps)

    async def test_vehicle_finder_uses_newer_remote_command(self):
        calls = []

        class Client:
            async def remote_request_21mm(self, *args):
                calls.append(args)

        vehicle = make_vehicle(Client())

        await vehicle.send_command(RemoteRequestCommand.VehicleFinder)

        self.assertEqual(calls, [("TESTVIN", "find-vehicle", "US")])

    async def test_21mm_routes_engine_lock_and_hazard_commands(self):
        client = types.SimpleNamespace(
            remote_request_21mm=AsyncMock(),
            remote_request_17cyplus=AsyncMock(),
        )
        vehicle = make_vehicle(client)
        commands = {
            RemoteRequestCommand.EngineStart: "engine-start",
            RemoteRequestCommand.EngineStop: "engine-stop",
            RemoteRequestCommand.DoorLock: "door-lock",
            RemoteRequestCommand.DoorUnlock: "door-unlock",
            RemoteRequestCommand.HazardsOn: "hazard-on",
            RemoteRequestCommand.HazardsOff: "hazard-off",
        }
        for command, name in commands.items():
            with self.subTest(command=command):
                await vehicle.send_command(command)
                client.remote_request_21mm.assert_awaited_with("TESTVIN", name, "US")
        client.remote_request_17cyplus.assert_not_awaited()

    async def test_17cyplus_keeps_global_command_route(self):
        client = types.SimpleNamespace(
            remote_request_21mm=AsyncMock(),
            remote_request_17cyplus=AsyncMock(),
        )
        vehicle = make_vehicle(client)
        vehicle._generation = ApiVehicleGeneration.CY17PLUS

        await vehicle.send_command(RemoteRequestCommand.DoorLock)

        client.remote_request_17cyplus.assert_awaited_once_with("TESTVIN", "door-lock", "US")
        client.remote_request_21mm.assert_not_awaited()

    async def test_24mm_command_uses_appsync_transport_and_region(self):
        calls = []

        class Client:
            async def remote_request_24mm(self, *args):
                calls.append(args)

            async def remote_request_17cyplus(self, *args):
                raise AssertionError("24MM must not use the REST command path")

        vehicle = make_24mm_vehicle(Client())

        await vehicle.send_command(RemoteRequestCommand.DoorLock)

        self.assertEqual(calls, [("TESTVIN24", "door-lock", "CA")])


class EngineStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_push_received_during_engine_poll_wins(self):
        for generation in (ApiVehicleGeneration.MM21, ApiVehicleGeneration.CY17PLUS):
            with self.subTest(generation=generation):

                async def get_engine_status(*args):
                    vehicle.apply_graphql_status(
                        {
                            "vehicleState": {
                                "engine": {
                                    "running": True,
                                    "lastUpdateDateTime": "2026-09-14T07:01:00Z",
                                },
                            },
                        }
                    )
                    return {"status": "0", "date": "2026-09-14T07:00:00Z", "timer": 20}

                client = types.SimpleNamespace(
                    get_telemetry=AsyncMock(return_value={}),
                    get_vehicle_status_21mm=AsyncMock(return_value={}),
                    get_vehicle_status_17cyplus=AsyncMock(return_value={}),
                    get_engine_status_21mm=get_engine_status,
                    get_engine_status_17cyplus=get_engine_status,
                )
                vehicle = make_vehicle(client)
                vehicle._generation = generation

                await vehicle.update()

                self.assertTrue(vehicle.features[VehicleFeatures.RemoteStartStatus].on)

                # The date is the engine start time, not the status observation time.
                vehicle._parse_engine_status(
                    {"status": "0", "date": "2026-09-14T07:00:00Z", "timer": 20}
                )
                self.assertFalse(vehicle.features[VehicleFeatures.RemoteStartStatus].on)

    def test_unknown_engine_status_does_not_report_stopped(self):
        for make in (make_vehicle, make_17cy_vehicle):
            vehicle = make()
            vehicle._parse_engine_status({"status": "unknown"})
            self.assertNotIn(VehicleFeatures.RemoteStartStatus, vehicle.features)
            vehicle._parse_engine_status({"status": "started"})
            for status in (None, "unknown", "", "unavailable"):
                with self.subTest(status=status):
                    vehicle._parse_engine_status({"status": status})
                    self.assertTrue(vehicle.features[VehicleFeatures.RemoteStartStatus].on)

    def test_legacy_engine_status_2_reports_stopped(self):
        vehicle = make_17cy_vehicle()
        for status in ("2", 2):
            with self.subTest(status=status):
                vehicle._parse_engine_status({"status": "1"})
                vehicle._parse_engine_status({"status": status})
                self.assertFalse(vehicle.features[VehicleFeatures.RemoteStartStatus].on)

        vehicle = make_vehicle()
        vehicle._parse_engine_status({"status": "2"})
        self.assertNotIn(VehicleFeatures.RemoteStartStatus, vehicle.features)

    async def test_poll_uses_generation_specific_engine_status(self):
        for generation in (ApiVehicleGeneration.MM21, ApiVehicleGeneration.CY17PLUS):
            with self.subTest(generation=generation):
                client = types.SimpleNamespace(
                    get_telemetry=AsyncMock(return_value={}),
                    get_vehicle_status_21mm=AsyncMock(return_value={}),
                    get_vehicle_status_17cyplus=AsyncMock(return_value={}),
                    get_engine_status_21mm=AsyncMock(return_value={"status": "started"}),
                    get_engine_status_17cyplus=AsyncMock(return_value={"status": "1"}),
                )
                vehicle = make_vehicle(client)
                vehicle._generation = generation
                vehicle._region = "CA"

                await vehicle.update()

                self.assertTrue(vehicle.features[VehicleFeatures.RemoteStartStatus].on)
                if generation == ApiVehicleGeneration.MM21:
                    client.get_vehicle_status_21mm.assert_awaited_once_with("TESTVIN", "CA")
                    client.get_vehicle_status_17cyplus.assert_not_awaited()
                    client.get_engine_status_21mm.assert_awaited_once_with("TESTVIN", "CA")
                    client.get_engine_status_17cyplus.assert_not_awaited()
                else:
                    client.get_vehicle_status_17cyplus.assert_awaited_once_with("TESTVIN", "CA")
                    client.get_vehicle_status_21mm.assert_not_awaited()
                    client.get_engine_status_17cyplus.assert_awaited_once_with("TESTVIN", "CA")
                    client.get_engine_status_21mm.assert_not_awaited()

    def test_numeric_and_word_engine_statuses(self):
        for make in (make_vehicle, make_17cy_vehicle):
            vehicle = make()
            for status, expected in [
                ("1", True),
                ("0", False),
                ("started", True),
                ("stopped", False),
            ]:
                with self.subTest(status=status):
                    vehicle._parse_engine_status(
                        {
                            "status": status,
                            "date": "2026-09-14T07:00:00Z",
                            "timer": 20,
                        }
                    )
                    feature = vehicle.features[VehicleFeatures.RemoteStartStatus]
                    self.assertEqual(feature.on, expected)
                    self.assertEqual(feature.timer, 20)


class VehicleRefreshTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_electric_poll_and_refresh_pass_actual_vehicle_generation(self):
        for generation in (
            ApiVehicleGeneration.CY17,
            ApiVehicleGeneration.CY17PLUS,
            ApiVehicleGeneration.MM21,
        ):
            with self.subTest(generation=generation):
                client = types.SimpleNamespace(
                    auth=types.SimpleNamespace(get_guid=AsyncMock(return_value="guid"))
                )
                for method in (
                    "get_telemetry",
                    "get_electric_status",
                    "get_electric_realtime_status",
                    "graphql_pre_wake",
                    "graphql_confirm_subscription",
                    "graphql_refresh_status",
                    "get_vehicle_status_17cy",
                    "get_vehicle_status_17cyplus",
                    "get_vehicle_status_21mm",
                    "get_engine_status_17cy",
                    "get_engine_status_17cyplus",
                    "get_engine_status_21mm",
                    "send_refresh_request_17cy",
                    "send_refresh_request_17cyplus",
                    "send_refresh_request_21mm",
                ):
                    setattr(client, method, AsyncMock(return_value=None))
                vehicle = (
                    make_17cy_vehicle(client)
                    if generation == ApiVehicleGeneration.CY17
                    else make_vehicle(client)
                )
                vehicle._generation = generation
                vehicle._has_electric = True
                vehicle._region = "CA"

                await vehicle.update()
                await vehicle.poll_vehicle_refresh()

                client.get_electric_status.assert_awaited_once_with(
                    "TESTVIN", region="CA", generation=generation.value
                )
                client.get_electric_realtime_status.assert_awaited_once_with(
                    "TESTVIN", generation.value, "CA"
                )

    class Auth:
        async def get_guid(self):
            return "guid"

    class Client:
        def __init__(self):
            self.auth = VehicleRefreshTransportTests.Auth()
            self.calls = []

        async def graphql_pre_wake(self, *args):
            self.calls.append(("pre_wake", args))

        async def graphql_confirm_subscription(self, *args):
            self.calls.append(("confirm", args))

        async def graphql_refresh_status(self, *args):
            self.calls.append(("graphql_refresh", args))

        async def send_refresh_request_17cyplus(self, *args):
            self.calls.append(("rest_refresh", args))

        async def send_refresh_request_21mm(self, *args):
            self.calls.append(("route_refresh", args))

    async def test_17cyplus_refresh_uses_only_rest(self):
        client = self.Client()
        vehicle = ToyotaVehicle(
            client=client,
            has_remote_subscription=True,
            has_electric=False,
            model_name="HIGHLANDER",
            model_year="2020",
            vin="RESTVIN",
            region="US",
            generation=ApiVehicleGeneration.CY17PLUS,
        )

        await vehicle.poll_vehicle_refresh()

        self.assertEqual(
            client.calls,
            [("rest_refresh", ("RESTVIN", "US"))],
        )

    async def test_21mm_refresh_keeps_graphql_and_rest(self):
        client = self.Client()
        vehicle = make_vehicle(client)

        await vehicle.poll_vehicle_refresh()

        self.assertEqual(
            client.calls,
            [
                ("pre_wake", ("guid", "US")),
                ("confirm", ("TESTVIN", "trunk", "US")),
                ("graphql_refresh", ("TESTVIN", "US")),
                ("route_refresh", ("TESTVIN", "US")),
            ],
        )

    async def test_24mm_refresh_uses_only_graphql(self):
        client = self.Client()
        vehicle = make_24mm_vehicle(client)

        await vehicle.poll_vehicle_refresh()

        self.assertEqual(
            client.calls,
            [
                ("pre_wake", ("guid", "CA")),
                ("confirm", ("TESTVIN24", "hatch", "CA")),
                ("graphql_refresh", ("TESTVIN24", "CA")),
            ],
        )

    async def test_refresh_failure_is_not_reported_as_success(self):
        class Client(self.Client):
            async def graphql_refresh_status(self, *args):
                raise RuntimeError("refresh rejected")

        with self.assertRaisesRegex(RuntimeError, "refresh rejected"):
            await make_24mm_vehicle(Client()).poll_vehicle_refresh()

    async def test_legacy_refresh_failure_is_not_reported_as_success(self):
        class Client:
            async def send_refresh_request_17cy(self, *args):
                raise RuntimeError("legacy refresh rejected")

        vehicle = ToyotaVehicle(
            client=Client(),
            has_remote_subscription=True,
            has_electric=False,
            model_name="CAMRY",
            model_year="2018",
            vin="LEGACYVIN",
            region="US",
            generation=ApiVehicleGeneration.CY17,
        )

        with self.assertRaisesRegex(RuntimeError, "legacy refresh rejected"):
            await vehicle.poll_vehicle_refresh()


class WakePolicyTests(unittest.TestCase):
    def test_manual_only_never_automatically_wakes(self):
        self.assertFalse(
            automatic_wake_due(
                {},
                {CONF_WAKE_INTERVAL: 0},
                2 * 3600,
                now=100_000,
            )
        )

    def test_missing_or_expired_timestamp_is_due(self):
        self.assertTrue(automatic_wake_due({}, {}, 2 * 3600, now=100_000))
        self.assertTrue(
            automatic_wake_due({"last_refreshed_at": 92_800}, {}, 2 * 3600, now=100_000)
        )

    def test_recent_timestamp_is_not_due(self):
        self.assertFalse(
            automatic_wake_due({"last_refreshed_at": 99_000}, {}, 2 * 3600, now=100_000)
        )

    def test_invalid_interval_uses_source_default(self):
        self.assertEqual(
            automatic_wake_interval({CONF_WAKE_INTERVAL: "never"}, 2 * 3600),
            2 * 3600,
        )

    def test_legacy_timestamp_applies_during_per_vehicle_migration(self):
        self.assertFalse(
            automatic_wake_due(
                {"last_refreshed_at": 99_000},
                {},
                2 * 3600,
                vin="LEGACYVIN",
                now=100_000,
            )
        )

    def test_one_vehicle_wake_does_not_delay_another_vehicle(self):
        class Entry:
            data = {}

        class ConfigEntries:
            @staticmethod
            def async_update_entry(entry, *, data):
                entry.data = data

        class Hass:
            config_entries = ConfigEntries()

        entry = Entry()
        record_vehicle_wake(Hass(), entry, "FIRSTVIN", now=100_000)

        self.assertFalse(
            automatic_wake_due(
                entry.data,
                {},
                2 * 3600,
                vin="FIRSTVIN",
                now=100_001,
            )
        )
        self.assertTrue(
            automatic_wake_due(
                entry.data,
                {},
                2 * 3600,
                vin="SECONDVIN",
                now=100_001,
            )
        )
        self.assertEqual(
            entry.data[LAST_VEHICLE_WAKES],
            [{"vin": "FIRSTVIN", "timestamp": 100_000}],
        )

    def test_recording_same_vehicle_replaces_its_timestamp(self):
        class Entry:
            data = {
                LAST_VEHICLE_WAKES: [
                    {"vin": "FIRSTVIN", "timestamp": 90_000},
                    {"vin": "SECONDVIN", "timestamp": 91_000},
                ]
            }

        class ConfigEntries:
            @staticmethod
            def async_update_entry(entry, *, data):
                entry.data = data

        class Hass:
            config_entries = ConfigEntries()

        entry = Entry()
        record_vehicle_wake(Hass(), entry, "FIRSTVIN", now=100_000)

        self.assertEqual(
            entry.data[LAST_VEHICLE_WAKES],
            [
                {"vin": "SECONDVIN", "timestamp": 91_000},
                {"vin": "FIRSTVIN", "timestamp": 100_000},
            ],
        )


class VehicleStateTests(unittest.TestCase):
    def test_17cy_location_uses_acquisition_time_without_overwriting_newer_readings(self):
        vehicle = make_17cy_vehicle()
        vehicle._parse_telemetry(
            {
                "lastTimestamp": "2026-09-21T07:01:00Z",
                "vehicleLocation": {"latitude": 34.05, "longitude": -118.25},
            }
        )
        for occurrence, acquisition, coordinates, expected in (
            ("2026-09-21T07:02:00Z", "2026-09-21T07:00:00Z", (33, -117), (34.05, -118.25)),
            ("2026-09-21T07:00:00Z", "2026-09-21T07:03:00Z", (35, -119), (35, -119)),
            ("2026-09-21T07:04:00Z", None, (36, -120), (36, -120)),
            ("2026-09-21T07:05:00Z", "invalid", (37, -121), (37, -121)),
            ("2026-09-21T07:04:00Z", None, (36, -120), (37, -121)),
        ):
            with self.subTest(occurrence=occurrence, acquisition=acquisition):
                vehicle._parse_vehicle_status(
                    {
                        "occurrenceDate": occurrence,
                        "locationAcquisitionDatetime": acquisition,
                        "latitude": coordinates[0],
                        "longitude": coordinates[1],
                    }
                )
                location = vehicle.features[VehicleFeatures.ParkingLocation]
                self.assertEqual(expected, (location.latitude, location.longitude))

    def test_rest_location_uses_its_own_acquisition_timestamp(self):
        vehicle = make_vehicle()
        vehicle.apply_graphql_status(
            {
                "location": {
                    "latitude": 34.05,
                    "longitude": -118.25,
                    "lastUpdateDateTime": "2026-09-14T07:01:00Z",
                },
            }
        )
        vehicle._parse_vehicle_status(
            {
                "occurrenceDate": "2026-09-14T07:02:00Z",
                "locationAcquisitionDatetime": "2026-09-14T07:00:00Z",
                "latitude": 35,
                "longitude": -119,
            }
        )
        location = vehicle.features[VehicleFeatures.ParkingLocation]
        self.assertEqual((location.latitude, location.longitude), (34.05, -118.25))

    def test_rest_charging_state_distinguishes_waiting_and_completion(self):
        for make in (make_vehicle, make_17cy_vehicle):
            for plug_status, charging in (
                (40, True),
                (56, True),
                (36, False),
                (45, False),
                (60, False),
            ):
                with self.subTest(plug_status=plug_status):
                    vehicle = make()
                    vehicle._parse_electric_status(
                        {
                            "vehicleInfo": {
                                "chargeInfo": {"plugStatus": plug_status, "connectorStatus": 5}
                            },
                        }
                    )
                    self.assertEqual(
                        vehicle.features[VehicleFeatures.ChargingStatus].closed, not charging
                    )

    def test_unplugging_clears_charging_without_accepting_older_status(self):
        for make in (make_vehicle, make_17cy_vehicle):
            vehicle = make()
            for timestamp, code, charging in (
                ("07:00:00", 40, True),
                ("07:02:00", 12, False),
                ("07:01:00", 40, False),
            ):
                vehicle._parse_electric_status(
                    {
                        "vehicleInfo": {
                            "acquisitionDatetime": f"2026-09-15T{timestamp}Z",
                            "chargeInfo": {"plugStatus": code},
                        },
                    }
                )
                self.assertEqual(
                    vehicle.features[VehicleFeatures.ChargingStatus].closed, not charging
                )

    def test_rest_unavailable_charge_time_clears_estimate_and_preserves_order(self):
        for make in (make_vehicle, make_17cy_vehicle):
            vehicle = make()
            for timestamp, value, expected in (
                ("07:00:00", 30, 30),
                ("07:02:00", 65535, None),
                ("07:01:00", 20, None),
                ("07:03:00", None, None),
                ("07:04:00", 0, 0),
                ("07:05:00", "65535", None),
            ):
                vehicle._parse_electric_status(
                    {
                        "vehicleInfo": {
                            "acquisitionDatetime": f"2026-09-15T{timestamp}Z",
                            "chargeInfo": {"remainingChargeTime": value},
                        },
                    }
                )
                feature = vehicle.features[VehicleFeatures.RemainingChargeTime]
                self.assertEqual(feature.value, expected)
                self.assertEqual(feature.unit, "min")

    def test_appsync_unplugged_connector_clears_charging(self):
        for code in ("12", "unplugged"):
            vehicle = make_24mm_vehicle()
            for timestamp, fields, charging in (
                ("07:00:00", {"chargingState": "charging"}, True),
                ("07:02:00", {"connector": {"plugStatus": code}}, False),
                ("07:01:00", {"chargingState": "charging"}, False),
            ):
                vehicle.apply_graphql_status(
                    {
                        "electric": {
                            "charging": {
                                "lastUpdateDateTime": f"2026-09-15T{timestamp}Z",
                                **fields,
                            }
                        }
                    }
                )
                self.assertEqual(
                    vehicle.features[VehicleFeatures.ChargingStatus].closed, not charging
                )

    def test_appsync_unavailable_charge_times_clear_only_newer_estimates(self):
        vehicle = make_24mm_vehicle()
        for timestamp, value, expected in (
            ("07:00:00", 30, 30),
            ("07:02:00", 65535, None),
            ("07:01:00", 20, None),
            ("07:03:00", None, None),
            ("07:04:00", 0, 0),
            ("07:05:00", "65535", None),
        ):
            vehicle.apply_graphql_status(
                {
                    "electric": {
                        "charging": {
                            "lastUpdateDateTime": f"2026-09-15T{timestamp}Z",
                            "remainingChargeTime": {"value": value, "unit": "min"},
                            "remainingChargeTimeTo80Percent": {"value": value, "unit": "min"},
                        }
                    },
                }
            )
            for key in (
                VehicleFeatures.RemainingChargeTime,
                VehicleFeatures.RemainingChargeTimeTo80,
            ):
                self.assertEqual(vehicle.features[key].value, expected)

        vehicle.apply_graphql_status({"telemetry": {"odo": {"value": 65535, "unit": "mi"}}})
        self.assertEqual(vehicle.features[VehicleFeatures.Odometer].value, 65535)

    def test_appsync_unavailable_power_supply_times_have_no_value(self):
        # The app shows 65535 power supply minutes as blank, as it does charge times.
        vehicle = make_24mm_vehicle()
        for value, expected in ((90, 90), (65535, None), ("65535", None)):
            time = {"value": value, "unit": "min"}
            vehicle.apply_graphql_status(
                {
                    "electric": {
                        "battery": {"powerSupplyPossibleTime": time},
                        "gasoline": {"powerSupplyPossibleTime": time},
                    }
                }
            )
            for key in (
                VehicleFeatures.BatteryPowerSupplyTime,
                VehicleFeatures.GasolinePowerSupplyTime,
            ):
                self.assertEqual(vehicle.features[key].value, expected)

    def test_partial_electric_status_preserves_existing_values(self):
        for make in (make_vehicle, make_17cy_vehicle):
            vehicle = make()
            vehicle._parse_electric_status(
                {
                    "vehicleInfo": {
                        "chargeInfo": {
                            "plugStatus": 40,
                            "chargeRemainingAmount": 65,
                            "evDistance": 30,
                            "evDistanceUnit": "mi",
                        }
                    },
                }
            )
            vehicle._parse_electric_status(
                {
                    "vehicleInfo": {"chargeInfo": {"connectorStatus": 5}},
                }
            )
            self.assertEqual(vehicle.features[VehicleFeatures.ChargeLevel].value, 65)
            self.assertEqual(vehicle.features[VehicleFeatures.ChargeDistance].value, 30)
            self.assertFalse(vehicle.features[VehicleFeatures.ChargingStatus].closed)
            self.assertNotIn(VehicleFeatures.RemainingChargeTime, vehicle.features)

    def test_unknown_charging_code_replaces_the_old_state_but_an_omission_does_not(self):
        for vehicle, apply in (
            (
                make_17cy_vehicle(),
                lambda vehicle, value: vehicle._parse_electric_status(
                    {
                        "vehicleInfo": {"chargeInfo": {"plugStatus": value}},
                    }
                ),
            ),
            (
                make_vehicle(),
                lambda vehicle, value: vehicle._parse_electric_status(
                    {
                        "vehicleInfo": {"chargeInfo": {"plugStatus": value}},
                    }
                ),
            ),
            (
                make_24mm_vehicle(),
                lambda vehicle, value: vehicle._parse_graphql_electric_status(
                    {
                        "charging": {"chargingState": value},
                    }
                ),
            ),
        ):
            with self.subTest(generation=vehicle.api_generation):
                apply(vehicle, "unknown")
                self.assertIsNone(vehicle.features[VehicleFeatures.ChargingStatus].closed)
                apply(vehicle, "40")
                apply(vehicle, None)
                self.assertFalse(vehicle.features[VehicleFeatures.ChargingStatus].closed)
                apply(vehicle, "unknown")
                self.assertIsNone(vehicle.features[VehicleFeatures.ChargingStatus].closed)

    def test_telemetry_tires_use_their_measurement_timestamp(self):
        legacy = ToyotaVehicle(
            client=object(),
            has_remote_subscription=True,
            has_electric=False,
            model_name="CAMRY",
            model_year="2018",
            vin="LEGACYVIN",
            region="US",
            generation=ApiVehicleGeneration.CY17,
        )
        for vehicle in (legacy, make_vehicle()):
            with self.subTest(generation=vehicle.generation):
                vehicle._parse_telemetry(
                    {
                        "lastTimestamp": "2026-08-14T12:02:00Z",
                        "flTirePressure": {"value": 35, "unit": "psi"},
                        "spareTirePressure": 35,
                        "tirePressureTimestamp": "2026-08-14T12:01:00Z",
                    }
                )
                tire_timestamp = vehicle.features[VehicleFeatures.LastTirePressureTimeStamp].value
                vehicle._parse_telemetry(
                    {
                        "lastTimestamp": "2026-08-14T12:03:00Z",
                        "flTirePressure": {"value": 20, "unit": "psi"},
                        "spareTirePressure": 20,
                        "tirePressureTimestamp": "2026-08-14T12:00:00Z",
                        "fuelLevel": 50,
                    }
                )
                self.assertEqual(vehicle.features[VehicleFeatures.FrontDriverTire].value, 35)
                self.assertEqual(vehicle.features[VehicleFeatures.SpareTirePressure].value, 35)
                self.assertEqual(vehicle.features[VehicleFeatures.FuelLevel].value, 50)
                self.assertEqual(
                    vehicle.features[VehicleFeatures.LastTirePressureTimeStamp].value,
                    tire_timestamp,
                )

                vehicle._parse_telemetry(
                    {
                        "lastTimestamp": "2026-08-14T12:04:00Z",
                        "flTirePressure": {"value": 36, "unit": "psi"},
                    }
                )
                self.assertEqual(vehicle.features[VehicleFeatures.FrontDriverTire].value, 36)

    def test_older_rest_tires_do_not_override_or_block_newer_appsync_tires(self):
        vehicle = make_24mm_vehicle()
        vehicle.apply_graphql_status(
            {
                "vehicleState": {
                    "tires": {
                        "lastUpdateDateTime": "2026-08-14T12:01:00Z",
                        "frontLeft": {"psi": 35},
                    }
                }
            }
        )
        vehicle._parse_telemetry(
            {
                "lastTimestamp": "2026-08-14T12:03:00Z",
                "tirePressureTimestamp": "2026-08-14T12:00:00Z",
                "flTirePressure": {"value": 20, "unit": "psi"},
            }
        )
        self.assertEqual(vehicle.features[VehicleFeatures.FrontDriverTire].value, 35)

        vehicle.apply_graphql_status(
            {
                "vehicleState": {
                    "tires": {
                        "lastUpdateDateTime": "2026-08-14T12:02:00Z",
                        "frontLeft": {"psi": 36},
                    }
                }
            }
        )
        self.assertEqual(vehicle.features[VehicleFeatures.FrontDriverTire].value, 36)

    def test_changed_vehicle_context_does_not_inherit_observations(self):
        previous = make_vehicle()
        previous._parse_telemetry({"lastTimestamp": "2026-08-14T12:02:00Z", "fuelLevel": 75})
        for overrides in (
            {"vin": "OTHERVIN"},
            {"region": "CA"},
            {"generation": "24MM"},
            {"evVehicle": True},
        ):
            with self.subTest(overrides=overrides):
                client = types.SimpleNamespace(
                    get_user_vehicle_list=AsyncMock(
                        return_value=[{**LEXUS_21MM_COUPE, "vin": "TESTVIN", **overrides}]
                    )
                )
                vehicles_by_vin = {"TESTVIN": previous}
                with patch.object(ToyotaVehicle, "update", AsyncMock()):
                    (vehicle,) = asyncio.run(get_vehicles(client, vehicles_by_vin=vehicles_by_vin))
                self.assertIsNot(previous, vehicle)
                self.assertEqual(vehicle.features, {})

                vehicle._parse_telemetry({"lastTimestamp": "2026-08-14T12:00:00Z", "fuelLevel": 50})
                self.assertEqual(vehicle.features[VehicleFeatures.FuelLevel].value, 50)
                self.assertEqual(previous.features[VehicleFeatures.FuelLevel].value, 75)

    def test_legacy_status_parser_does_not_depend_on_value_order(self):
        vehicle = ToyotaVehicle(
            client=object(),
            has_remote_subscription=True,
            has_electric=False,
            model_name="CAMRY",
            model_year="2018",
            vin="LEGACYVIN",
            region="US",
            generation=ApiVehicleGeneration.CY17,
        )

        vehicle._parse_vehicle_status(
            {
                "occurrenceDate": "2026-08-14T12:00:00Z",
                "vehicleStatus": [
                    {
                        "category": "Driver Side",
                        "sections": [
                            {
                                "section": "Door",
                                "values": [
                                    {"value": "unlocked"},
                                    {"value": "closed"},
                                ],
                            }
                        ],
                    }
                ],
            }
        )

        door = vehicle.features[VehicleFeatures.FrontDriverDoor]
        self.assertTrue(door.closed)
        self.assertFalse(door.locked)

    def test_legacy_lock_flags_override_inactive_and_unflagged_values(self):
        for make in (make_17cy_vehicle, make_vehicle):
            for values, expected in (
                ([{"value": "locked", "status": 0}], True),
                ([{"value": "locked", "status": None}], True),
                ([{"value": "locked", "status": "0"}], True),
                ([{"value": "locked", "status": 0}, {"value": "unlocked", "status": 0}], True),
                ([{"value": "unlocked", "status": 0}, {"value": "locked", "status": 1}], True),
                ([{"value": "locked", "status": 0}, {"value": "unlocked", "status": 1}], False),
                ([{"value": "locked"}, {"value": "unlocked", "status": 1}], False),
                ([{"value": "unlocked", "status": 0}], None),
                ([{"value": "locked", "status": 1}, {"value": "unlocked", "status": 1}], None),
                ([{"value": "unknown", "status": 0}], None),
            ):
                for ordered in (values, list(reversed(values))):
                    with self.subTest(make=make.__name__, values=ordered):
                        vehicle = make()
                        vehicle._parse_vehicle_status(
                            {
                                "vehicleStatus": [
                                    {
                                        "category": "Driver Side",
                                        "sections": [{"section": "Door", "values": ordered}],
                                    }
                                ]
                            }
                        )
                        door = vehicle.features.get(VehicleFeatures.FrontDriverDoor)
                        self.assertIs(getattr(door, "locked", None), expected)

    def test_rest_tailgate_section_reports_trunk_feature(self):
        for make in (make_17cy_vehicle, make_vehicle):
            with self.subTest(make=make.__name__):
                vehicle = make()
                vehicle._parse_vehicle_status(
                    {
                        "vehicleStatus": [
                            {
                                "category": "Other",
                                "sections": [
                                    {
                                        "section": "Tailgate",
                                        "values": [
                                            {"value": "open", "status": 0},
                                            {"value": "unlocked", "status": 1},
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                )
                tailgate = vehicle.features.get(VehicleFeatures.Trunk)
                self.assertIsNotNone(tailgate)
                self.assertFalse(tailgate.closed)
                self.assertFalse(tailgate.locked)

    def test_rest_backdoor_sections_combine_like_toyota_app(self):
        closed_locked = {
            "section": "Trunk",
            "values": [
                {"value": "closed", "status": 0},
                {"value": "locked", "status": 1},
            ],
        }
        open_unlocked = {
            "section": "Tailgate",
            "values": [
                {"value": "open", "status": 0},
                {"value": "unlocked", "status": 1},
            ],
        }
        position_only = {"section": "Hatch", "values": [{"value": "closed"}]}
        for make in (make_17cy_vehicle, make_vehicle):
            for sections, expected in (
                ([closed_locked, open_unlocked], (False, False)),
                ([open_unlocked, closed_locked], (False, False)),
                ([closed_locked, position_only], (True, True)),
                ([position_only, closed_locked], (True, True)),
            ):
                with self.subTest(make=make.__name__, sections=[s["section"] for s in sections]):
                    vehicle = make()
                    vehicle._parse_vehicle_status(
                        {
                            "vehicleStatus": [
                                {
                                    "category": "Other",
                                    "sections": sections,
                                }
                            ]
                        }
                    )
                    backdoor = vehicle.features[VehicleFeatures.Trunk]
                    self.assertEqual((backdoor.closed, backdoor.locked), expected)

    def test_rest_sections_match_in_any_case(self):
        for make in (make_17cy_vehicle, make_vehicle):
            with self.subTest(make=make.__name__):
                vehicle = make()
                vehicle._parse_vehicle_status(
                    {
                        "vehicleStatus": [
                            {
                                "category": "DRIVER SIDE",
                                "sections": [
                                    {
                                        "section": "door",
                                        "values": [
                                            {"value": "Open", "status": 0},
                                            {"value": "UNLOCKED", "status": 1},
                                        ],
                                    }
                                ],
                            },
                            {
                                "category": "other",
                                "sections": [
                                    {
                                        "section": "TAILGATE",
                                        "values": [
                                            {"value": "closed"},
                                            {"value": "locked", "status": 1},
                                        ],
                                    },
                                    {"section": "Back Window", "values": [{"value": "open"}]},
                                ],
                            },
                        ]
                    }
                )
                door = vehicle.features[VehicleFeatures.FrontDriverDoor]
                backdoor = vehicle.features[VehicleFeatures.Trunk]
                self.assertEqual((door.closed, door.locked), (False, False))
                self.assertEqual((backdoor.closed, backdoor.locked), (True, True))
                self.assertFalse(vehicle.features[VehicleFeatures.GlassHatch].closed)

    def test_rest_open_state_comes_from_the_first_section_in_any_category(self):
        for make in (make_17cy_vehicle, make_vehicle):
            for categories, expected in (
                # Lock state only under Other.
                (
                    [
                        {
                            "category": "Doors",
                            "sections": [
                                {
                                    "section": "Trunk",
                                    "values": [
                                        {"value": "open"},
                                        {"value": "unlocked", "status": 1},
                                    ],
                                }
                            ],
                        }
                    ],
                    (False, None),
                ),
                # The first Trunk section decides open state; Other still decides the lock.
                (
                    [
                        {
                            "category": "Doors",
                            "sections": [{"section": "Trunk", "values": [{"value": "open"}]}],
                        },
                        {
                            "category": "Other",
                            "sections": [
                                {
                                    "section": "Trunk",
                                    "values": [
                                        {"value": "closed"},
                                        {"value": "locked", "status": 1},
                                    ],
                                }
                            ],
                        },
                    ],
                    (False, True),
                ),
                (
                    [
                        {
                            "category": "Other",
                            "sections": [
                                {
                                    "section": "Trunk",
                                    "values": [
                                        {"value": "closed"},
                                        {"value": "locked", "status": 1},
                                    ],
                                }
                            ],
                        },
                        {
                            "category": "Doors",
                            "sections": [{"section": "Trunk", "values": [{"value": "open"}]}],
                        },
                    ],
                    (True, True),
                ),
                # Different names still combine, as the app ORs trunk, hatch and tailgate.
                (
                    [
                        {
                            "category": "Other",
                            "sections": [{"section": "Trunk", "values": [{"value": "closed"}]}],
                        },
                        {
                            "category": "Rear",
                            "sections": [{"section": "Hatch", "values": [{"value": "open"}]}],
                        },
                    ],
                    (False, None),
                ),
            ):
                with self.subTest(make=make.__name__, categories=categories):
                    vehicle = make()
                    vehicle._parse_vehicle_status({"vehicleStatus": categories})
                    backdoor = vehicle.features[VehicleFeatures.Trunk]
                    self.assertEqual((backdoor.closed, getattr(backdoor, "locked", None)), expected)

    def test_rest_moonroof_and_hood_match_in_any_category(self):
        for make in (make_17cy_vehicle, make_vehicle):
            with self.subTest(make=make.__name__):
                vehicle = make()
                vehicle._parse_vehicle_status(
                    {
                        "vehicleStatus": [
                            {
                                "category": "Roof",
                                "sections": [
                                    {"section": "Moonroof", "values": [{"value": "open"}]}
                                ],
                            },
                            {
                                "category": "Front",
                                "sections": [
                                    {"section": "Bonnet", "values": [{"value": "closed"}]}
                                ],
                            },
                            "unexpected",
                            {"category": "Other", "sections": None},
                            {"category": "Other", "sections": ["unexpected", {"section": None}]},
                        ]
                    }
                )
                self.assertFalse(vehicle.features[VehicleFeatures.Moonroof].closed)
                self.assertTrue(vehicle.features[VehicleFeatures.Hood].closed)

    def test_malformed_section_values_do_not_block_other_sections(self):
        for make in (make_17cy_vehicle, make_vehicle):
            with self.subTest(make=make.__name__):
                vehicle = make()
                vehicle._parse_vehicle_status(
                    {
                        "vehicleStatus": [
                            {
                                "category": "Roof",
                                "sections": [{"section": "Moonroof", "values": None}],
                            },
                            {
                                "category": "Other",
                                "sections": [{"section": "Trunk", "values": ["closed", None]}],
                            },
                            {
                                "category": "Driver Side",
                                "sections": [
                                    {
                                        "section": "Door",
                                        "values": [
                                            "unexpected",
                                            {"value": "open"},
                                            {"value": "unlocked", "status": 1},
                                        ],
                                    }
                                ],
                            },
                        ]
                    }
                )
                door = vehicle.features[VehicleFeatures.FrontDriverDoor]
                self.assertEqual((door.closed, door.locked), (False, False))

    def test_24mm_status_parses_state_tires_and_electric_data(self):
        status = json.loads((ROOT / "tests/fixtures/vehicle_24mm.json").read_text())
        vehicle = make_24mm_vehicle()

        self.assertTrue(vehicle.apply_graphql_status(status))

        driver = vehicle.features[VehicleFeatures.FrontDriverDoor]
        passenger = vehicle.features[VehicleFeatures.FrontPassengerDoor]
        self.assertTrue(driver.closed)
        self.assertTrue(driver.locked)
        self.assertFalse(passenger.closed)
        self.assertFalse(passenger.locked)
        self.assertEqual(
            (35.1, "psi"),
            (
                vehicle.features[VehicleFeatures.FrontDriverTire].value,
                vehicle.features[VehicleFeatures.FrontDriverTire].unit,
            ),
        )
        self.assertEqual(
            (240, "kPa"),
            (
                vehicle.features[VehicleFeatures.SpareTirePressure].value,
                vehicle.features[VehicleFeatures.SpareTirePressure].unit,
            ),
        )
        self.assertEqual(
            100,
            vehicle.features[VehicleFeatures.ChargeLevel].value,
        )
        self.assertEqual(
            48,
            vehicle.features[VehicleFeatures.ChargeDistance].value,
        )
        self.assertFalse(vehicle.features[VehicleFeatures.ChargingStatus].closed)
        self.assertFalse(vehicle.features[VehicleFeatures.RemoteStartStatus].on)

    def test_newer_rest_telemetry_survives_older_graphql_telemetry(self):
        vehicle = make_24mm_vehicle()
        vehicle._parse_telemetry(
            {
                "lastTimestamp": "2026-08-14T12:01:00Z",
                "odometer": {"value": 2000, "unit": "mi"},
            }
        )

        vehicle.apply_graphql_status(
            {
                "telemetry": {
                    "lastUpdateDateTime": "2026-08-14T12:00:00Z",
                    "odo": {"value": 1999, "unit": "mi"},
                }
            }
        )

        self.assertEqual(
            2000,
            vehicle.features[VehicleFeatures.Odometer].value,
        )

    def test_placeholder_rear_doors_do_not_create_entities(self):
        vehicle = make_24mm_vehicle()
        vehicle.apply_graphql_status(
            {
                "lastUpdateDateTime": "2026-08-13T12:00:00Z",
                "vehicleState": {
                    "doors": {
                        "rearDriverSide": {
                            "position": {"status": None},
                            "lock": {"status": None},
                        },
                        "rearPassengerSide": {
                            "position": {},
                            "lock": {},
                        },
                    },
                    "hatch": {
                        "position": {"status": None},
                        "lock": {"status": None},
                    },
                    "trunk": {"position": {"status": "close"}},
                    "moonroof": {"position": {"status": "unsupported"}},
                },
            }
        )

        self.assertNotIn(VehicleFeatures.RearDriverDoor, vehicle.features)
        self.assertNotIn(VehicleFeatures.RearPassengerDoor, vehicle.features)
        self.assertNotIn(VehicleFeatures.Moonroof, vehicle.features)
        self.assertTrue(vehicle.features[VehicleFeatures.Trunk].closed)

    def test_empty_preferred_backdoor_does_not_hide_reported_trunk(self):
        vehicle = make_24mm_vehicle()
        vehicle.apply_graphql_status({"vehicleState": {"trunk": {"position": {"status": "close"}}}})

        vehicle.apply_graphql_status(
            {
                "vehicleState": {
                    "hatch": {
                        "position": {"status": None},
                        "lock": {"status": None},
                    },
                    "trunk": {"position": {"status": "open"}},
                }
            }
        )

        self.assertFalse(vehicle.features[VehicleFeatures.Trunk].closed)

    def test_rest_opening_reporting_only_its_lock_reads_as_closed(self):
        for make in (make_17cy_vehicle, make_vehicle):
            for values, expected in (
                ([{"value": "Locked", "status": 0}], (True, True)),
                ([{"value": "locked"}], (True, True)),
                ([{"value": "Unlocked", "status": 1}], (True, False)),
                ([{"value": "Unlocked", "status": 0}], (True, None)),
                ([{"value": "Open", "status": 0}, {"value": "Locked", "status": 0}], (False, True)),
                # A value that isn't a lock state may be a position, so it stays unknown.
                ([{"value": "Ajar", "status": 0}, {"value": "Locked", "status": 0}], (None, True)),
                ([{"value": None}, {"value": "Locked", "status": 0}], (None, True)),
            ):
                with self.subTest(make=make.__name__, values=values):
                    vehicle = make()
                    vehicle._parse_vehicle_status(
                        {
                            "vehicleStatus": [
                                {
                                    "category": "Driver Side",
                                    "sections": [{"section": "Door", "values": values}],
                                }
                            ]
                        }
                    )
                    door = vehicle.features[VehicleFeatures.FrontDriverDoor]
                    self.assertEqual((door.closed, getattr(door, "locked", None)), expected)

    def test_rest_backdoor_reporting_only_its_lock_does_not_hide_an_open_section(self):
        lock_only = {"section": "Hatch", "values": [{"value": "Locked", "status": 0}]}
        open_unlocked = {
            "section": "Trunk",
            "values": [{"value": "Open", "status": 0}, {"value": "Unlocked", "status": 1}],
        }
        for make in (make_17cy_vehicle, make_vehicle):
            for sections, expected in (
                ([lock_only], (True, True)),
                ([lock_only, open_unlocked], (False, False)),
                ([open_unlocked, lock_only], (False, False)),
            ):
                with self.subTest(make=make.__name__, sections=[s["section"] for s in sections]):
                    vehicle = make()
                    vehicle._parse_vehicle_status(
                        {"vehicleStatus": [{"category": "Other", "sections": sections}]}
                    )
                    backdoor = vehicle.features[VehicleFeatures.Trunk]
                    self.assertEqual((backdoor.closed, backdoor.locked), expected)

    def test_windows_come_from_status_not_telemetry(self):
        for factory in (make_17cy_vehicle, make_vehicle):
            for subscribed in (True, False):
                with self.subTest(factory=factory.__name__, subscribed=subscribed):
                    vehicle = factory()
                    vehicle._has_remote_subscription = subscribed
                    # One upload: status reads closed while telemetry still says 1.
                    vehicle._parse_vehicle_status(
                        {
                            "occurrenceDate": "2026-10-31T00:07:38Z",
                            "vehicleStatus": [
                                {
                                    "category": "Driver Side",
                                    "sections": [
                                        {
                                            "section": "Window",
                                            "values": [{"value": "Closed", "status": 0}],
                                        }
                                    ],
                                }
                            ],
                        }
                    )
                    for timestamp in ("2026-10-31T00:07:38Z", "2026-10-31T00:17:38Z"):
                        vehicle._parse_telemetry(
                            {
                                "lastTimestamp": timestamp,
                                "driverWindow": 1,
                                "passengerWindow": 1,
                                "sunRoof": 1,
                            }
                        )

                    self.assertTrue(vehicle.features[VehicleFeatures.FrontDriverWindow].closed)
                    self.assertNotIn(VehicleFeatures.FrontPassengerWindow, vehicle.features)
                    self.assertNotIn(VehicleFeatures.Moonroof, vehicle.features)

    def test_opted_in_telemetry_reports_windows_and_sunroof(self):
        openings = {
            "driverWindow": VehicleFeatures.FrontDriverWindow,
            "passengerWindow": VehicleFeatures.FrontPassengerWindow,
            "rlWindow": VehicleFeatures.RearDriverWindow,
            "rrWindow": VehicleFeatures.RearPassengerWindow,
            "sunRoof": VehicleFeatures.Moonroof,
        }
        for factory in (make_17cy_vehicle, make_vehicle):
            vehicle = factory()
            vehicle._window_telemetry = True
            vehicle._parse_telemetry({key: 0 for key in openings})
            for feature in openings.values():
                self.assertNotIn(feature, vehicle.features)
            # Values other than 1 (open) and 2 (closed), as numbers or text, keep the last reading.
            for value, closed in (
                (1, False),
                (2, True),
                (True, True),
                (3, True),
                ("1", False),
                ({}, False),
                ("2", True),
            ):
                vehicle._parse_telemetry(
                    {"lastTimestamp": "2026-10-31T00:07:38Z", **{key: value for key in openings}}
                )
                for feature in openings.values():
                    with self.subTest(factory=factory.__name__, value=value, feature=feature):
                        self.assertEqual(closed, vehicle.features[feature].closed)

    def test_opted_in_telemetry_never_overrides_status_windows(self):
        rest_status = {
            "occurrenceDate": "2026-10-31T00:07:38Z",
            "vehicleStatus": [
                {
                    "category": "Driver Side",
                    "sections": [{"section": "Window", "values": [{"value": "Closed"}]}],
                }
            ],
        }
        graphql_status = {
            "lastUpdateDateTime": "2026-10-31T00:07:38Z",
            "vehicleState": {"windows": {"driverSide": {"position": {"status": "closed"}}}},
        }
        cases = (
            (make_17cy_vehicle, lambda vehicle: vehicle._parse_vehicle_status(rest_status)),
            (make_vehicle, lambda vehicle: vehicle._parse_vehicle_status(rest_status)),
            (make_24mm_vehicle, lambda vehicle: vehicle.apply_graphql_status(graphql_status)),
        )
        # Telemetry is newer than status here, and still loses in either order.
        telemetry = {"lastTimestamp": "2026-10-31T00:17:38Z", "driverWindow": 1, "sunRoof": 1}
        for factory, apply_status in cases:
            for status_first in (True, False):
                with self.subTest(factory=factory.__name__, status_first=status_first):
                    vehicle = factory()
                    vehicle._window_telemetry = True
                    if status_first:
                        apply_status(vehicle)
                    vehicle._parse_telemetry(telemetry)
                    apply_status(vehicle)
                    vehicle._parse_telemetry(telemetry)

                    self.assertTrue(vehicle.features[VehicleFeatures.FrontDriverWindow].closed)
                    # Telemetry still fills an opening the status report doesn't have.
                    self.assertFalse(vehicle.features[VehicleFeatures.Moonroof].closed)

    def test_failed_status_poll_does_not_let_telemetry_overwrite_untimestamped_status(self):
        rest_closed = {
            "vehicleStatus": [
                {
                    "category": "Driver Side",
                    "sections": [{"section": "Window", "values": [{"value": "Closed"}]}],
                }
            ]
        }
        rest_open = {
            "vehicleStatus": [
                {
                    "category": "Driver Side",
                    "sections": [{"section": "Window", "values": [{"value": "Open"}]}],
                }
            ]
        }
        graphql_closed = {
            "vehicleState": {"windows": {"driverSide": {"position": {"status": "closed"}}}}
        }
        graphql_open = {
            "vehicleState": {"windows": {"driverSide": {"position": {"status": "open"}}}}
        }
        cases = (
            (make_17cy_vehicle, "get_vehicle_status_17cy", rest_closed, rest_open),
            (make_vehicle, "get_vehicle_status_21mm", rest_closed, rest_open),
            (make_24mm_vehicle, "graphql_get_vehicle_status", graphql_closed, graphql_open),
        )
        for factory, status_attr, closed_status, open_status in cases:
            with self.subTest(factory=factory.__name__):
                client = types.SimpleNamespace(
                    get_telemetry=AsyncMock(
                        side_effect=[
                            {"driverWindow": 1, "sunRoof": 1},
                            {"driverWindow": 1, "sunRoof": 2},
                            {"driverWindow": 2, "sunRoof": 2},
                        ]
                    ),
                    get_engine_status_17cy=AsyncMock(return_value=None),
                    get_engine_status_21mm=AsyncMock(return_value=None),
                    get_electric_status=AsyncMock(return_value=None),
                    get_tire_pressure=AsyncMock(return_value=None),
                    **{
                        status_attr: AsyncMock(
                            side_effect=[closed_status, RuntimeError("offline"), open_status]
                        )
                    },
                )
                vehicle = factory(client)
                vehicle._window_telemetry = True

                # Poll 1: untimestamped status wins for driver window; telemetry fills moonroof.
                asyncio.run(vehicle.update())
                self.assertTrue(vehicle.features[VehicleFeatures.FrontDriverWindow].closed)
                self.assertFalse(vehicle.features[VehicleFeatures.Moonroof].closed)

                # Poll 2: status read fails; telemetry must not overwrite driver window,
                # while still updating moonroof which status has never reported.
                asyncio.run(vehicle.update())
                self.assertTrue(vehicle.features[VehicleFeatures.FrontDriverWindow].closed)
                self.assertTrue(vehicle.features[VehicleFeatures.Moonroof].closed)

                # Poll 3: a subsequent status report still updates driver window.
                asyncio.run(vehicle.update())
                self.assertFalse(vehicle.features[VehicleFeatures.FrontDriverWindow].closed)

    def test_telemetry_location_populates_both_location_entities(self):
        vehicle = make_vehicle()

        vehicle._parse_telemetry(
            {
                "lastTimestamp": "2026-08-13T12:01:00Z",
                "vehicleLocation": {
                    "latitude": 34.05,
                    "longitude": -118.25,
                },
            }
        )

        for feature in (
            VehicleFeatures.RealTimeLocation,
            VehicleFeatures.ParkingLocation,
        ):
            with self.subTest(feature=feature):
                location = vehicle.features[feature]
                self.assertEqual(location.latitude, 34.05)
                self.assertEqual(location.longitude, -118.25)

    def test_legacy_timestamp_merge_rejects_older_values(self):
        vehicle = ToyotaVehicle(
            client=object(),
            has_remote_subscription=True,
            has_electric=False,
            model_name="CAMRY",
            model_year="2018",
            vin="LEGACYVIN",
            region="US",
            generation=ApiVehicleGeneration.CY17,
        )
        vehicle._parse_telemetry(
            {
                "lastTimestamp": "2026-08-14T12:01:00Z",
                "fuelLevel": 50,
                "odometer": {"value": 2000, "unit": "mi"},
                "vehicleLocation": {
                    "latitude": 34.05,
                    "longitude": -118.25,
                },
            }
        )

        vehicle._parse_telemetry(
            {
                "lastTimestamp": "2026-08-14T12:00:00Z",
                "fuelLevel": 40,
                "odometer": {"value": 1999, "unit": "mi"},
                "vehicleLocation": {
                    "latitude": 33.95,
                    "longitude": -118.35,
                },
            }
        )
        vehicle._parse_vehicle_status(
            {
                "occurrenceDate": "2026-08-14T11:59:00Z",
                "latitude": 33.85,
                "longitude": -118.45,
                "vehicleStatus": [],
            }
        )

        self.assertEqual(vehicle.features[VehicleFeatures.FuelLevel].value, 50)
        self.assertEqual(vehicle.features[VehicleFeatures.Odometer].value, 2000)
        for feature in (
            VehicleFeatures.RealTimeLocation,
            VehicleFeatures.ParkingLocation,
        ):
            with self.subTest(feature=feature):
                location = vehicle.features[feature]
                self.assertEqual(location.latitude, 34.05)
                self.assertEqual(location.longitude, -118.25)

    def test_location_only_push_is_applied(self):
        vehicle = make_vehicle()

        applied = vehicle.apply_graphql_status({"location": {"latitude": 0.0, "longitude": 0.0}})

        self.assertTrue(applied)
        location = vehicle.features[VehicleFeatures.ParkingLocation]
        self.assertEqual(location.latitude, 0.0)
        self.assertEqual(location.longitude, 0.0)

    def test_graphql_remote_start_populates_session_timing_from_start_and_stop(self):
        vehicle = make_24mm_vehicle()
        vehicle.apply_graphql_status(
            {
                "vehicleState": {
                    "engine": {
                        "running": True,
                        "lastUpdateDateTime": "2026-09-14T12:00:00Z",
                        "startTime": "2026-09-14T12:00:00Z",
                        "stopTime": "2026-09-14T12:10:00Z",
                    }
                }
            }
        )
        remote = vehicle.features[VehicleFeatures.RemoteStartStatus]
        self.assertTrue(remote.on)
        self.assertEqual(remote.timer, 10.0)
        self.assertEqual(remote.start_time.isoformat(), "2026-09-14T12:00:00+00:00")
        self.assertEqual(remote.end_time.isoformat(), "2026-09-14T12:10:00+00:00")


class WebSocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_appsync_keepalive_deadline_ignores_other_traffic(self):
        handler = ToyotaWebSocketHandler(object())
        with patch.object(websocket_module, "monotonic", return_value=100):
            await handler._handle_message(
                {"type": "connection_ack", "payload": {"connectionTimeoutMs": 120_000}},
                "token",
                "guid",
            )
        self.assertEqual(handler._keepalive_deadline, 220)

        with patch.object(websocket_module, "monotonic", return_value=150):
            await handler._handle_message({"type": "data", "payload": {}}, "token", "guid")
            self.assertEqual(handler._keepalive_deadline, 220)
            await handler._handle_message({"type": "ka"}, "token", "guid")
        self.assertEqual(handler._keepalive_deadline, 270)

    async def test_missing_appsync_keepalive_closes_socket_and_session(self):
        websocket = AsyncMock()
        websocket.closed = False
        websocket.receive.return_value = types.SimpleNamespace(
            type=websocket_module.aiohttp.WSMsgType.TEXT,
            data=json.dumps({"type": "connection_ack", "payload": {"connectionTimeoutMs": 1000}}),
        )
        session = MagicMock()
        session.closed = False
        session.ws_connect = AsyncMock(return_value=websocket)
        session.close = AsyncMock()
        auth = types.SimpleNamespace(
            get_access_token=AsyncMock(return_value="token"),
            get_guid=AsyncMock(return_value="guid"),
            get_device_id=lambda: "device",
        )
        handler = ToyotaWebSocketHandler(types.SimpleNamespace(auth=auth))
        handler._running = True
        with (
            patch.object(websocket_module.aiohttp, "ClientSession", return_value=session),
            patch.object(websocket_module, "monotonic", side_effect=[0, 0, 0, 2]),
        ):
            with self.assertRaises(asyncio.TimeoutError):
                await handler._connect_and_listen()

        websocket.close.assert_awaited_once()
        session.close.assert_awaited_once()
        self.assertFalse(handler.is_connected)

    async def test_push_is_forwarded_immediately(self):
        received = []
        handler = ToyotaWebSocketHandler(
            object(), lambda vin, status: received.append((vin, status))
        )
        status = {"vin": "TESTVIN", "vehicleState": {"doors": {}}}
        handler._vehicle_contexts = {"TESTVIN": {}}
        handler._subscriptions = {"TESTVIN": "subscription"}

        await handler._handle_message(
            {
                "type": "data",
                "id": "subscription",
                "payload": {"data": {"onVehicleStatusUpdated": status}},
            },
            None,
            None,
        )

        self.assertEqual(received, [("TESTVIN", status)])
        self.assertEqual(handler.get_cached_status("TESTVIN"), status)

    async def test_subscription_confirmation_uses_vehicle_context(self):
        calls = []

        class Client:
            async def graphql_confirm_subscription(self, *args):
                calls.append(args)
                return {"vin": args[0]}

        handler = ToyotaWebSocketHandler(Client())
        handler._subscriptions = {"TESTVIN": "subscription"}
        handler._vehicle_contexts = {
            "TESTVIN": {
                "brand": "L",
                "backdoor_type": "trunk",
                "region": "CA",
            }
        }

        await handler._handle_message({"type": "start_ack", "id": "subscription"}, None, None)

        self.assertEqual(calls, [("TESTVIN", "trunk", "CA")])

    async def test_subscription_uses_transport_brand_and_vehicle_region(self):
        sent = []

        class Auth:
            def get_device_id(self):
                return "device"

        class Client:
            auth = Auth()

        class WebSocket:
            async def send_json(self, payload):
                sent.append(payload)

        handler = ToyotaWebSocketHandler(Client())
        handler._ws = WebSocket()
        handler._vehicle_contexts = {"TESTVIN": {"brand": "L", "region": "US"}}

        await handler._subscribe_vin("TESTVIN", "token", "guid")

        authorization = sent[0]["payload"]["extensions"]["authorization"]
        self.assertEqual(authorization["X-BRAND"], "T")
        self.assertEqual(authorization["X-APPBRAND"], "T")
        self.assertEqual(authorization["x-region"], "US")
        self.assertEqual(authorization["x-deviceid"], "device")


class ClientMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_21mm_route_status_populates_doors_and_trunk(self):
        status = {
            "occurrenceDate": "2026-09-14T12:00:00Z",
            "vehicleStatus": [
                {
                    "category": "Driver Side",
                    "sections": [
                        {
                            "section": "Door",
                            "values": [
                                {"value": "closed", "status": 0},
                                {"value": "locked", "status": 0},
                            ],
                        },
                    ],
                },
                {
                    "category": "Other",
                    "sections": [
                        {"section": "Trunk", "values": [{"value": "open"}]},
                    ],
                },
            ],
        }

        class Client:
            get_vehicle_status_21mm = ToyotaOneClient.get_vehicle_status_21mm
            get_vehicle_status_route = ToyotaOneClient.get_vehicle_status_route
            api_get = AsyncMock(return_value={"status": status})
            get_telemetry = AsyncMock(return_value=None)
            get_engine_status_21mm = AsyncMock(return_value=None)

        vehicle = make_vehicle(Client())

        await vehicle.update()

        door = vehicle.features.get(VehicleFeatures.FrontDriverDoor)
        trunk = vehicle.features.get(VehicleFeatures.Trunk)
        self.assertIsNotNone(door)
        self.assertIsNotNone(trunk)
        self.assertTrue(door.closed)
        self.assertTrue(door.locked)
        self.assertFalse(trunk.closed)

    async def test_malformed_cached_ev_push_does_not_block_polled_status(self):
        status = json.loads((ROOT / "tests/fixtures/vehicle_24mm.json").read_text())
        client = types.SimpleNamespace(
            get_user_vehicle_list=AsyncMock(
                return_value=[dict(TWENTY_FOUR_MM_PHEV, vin="TESTVIN24")]
            ),
            get_telemetry=AsyncMock(return_value={}),
            graphql_get_vehicle_status=AsyncMock(side_effect=[None, status]),
        )
        vehicles_by_vin = {}
        (current,) = await get_vehicles(client, vehicles_by_vin=vehicles_by_vin)
        self.assertNotIn(VehicleFeatures.ChargeLevel, current.features)

        handler = ToyotaWebSocketHandler(
            client, lambda vin, pushed: current.apply_graphql_status(pushed)
        )
        handler._vehicle_contexts = {"TESTVIN24": {}}
        handler._subscriptions = {"TESTVIN24": "subscription"}
        await handler._handle_message(
            {
                "type": "data",
                "id": "subscription",
                "payload": {
                    "data": {
                        "onVehicleStatusUpdated": {
                            "vin": "TESTVIN24",
                            "electric": {"battery": "malformed"},
                        }
                    }
                },
            },
            "token",
            "guid",
        )

        (recovered,) = await get_vehicles(
            client, vehicles_by_vin=vehicles_by_vin, ws_handler=handler
        )
        self.assertIs(current, recovered)

        self.assertEqual(client.graphql_get_vehicle_status.await_count, 2)
        for feature in (
            VehicleFeatures.ChargeLevel,
            VehicleFeatures.ChargeDistance,
            VehicleFeatures.ChargeDistanceAC,
            VehicleFeatures.ChargingStatus,
            VehicleFeatures.PlugStatus,
            VehicleFeatures.RemainingChargeTime,
            VehicleFeatures.ChargeType,
            VehicleFeatures.ConnectorStatus,
        ):
            self.assertIn(feature, recovered.features)
        self.assertEqual(recovered.features[VehicleFeatures.ChargeLevel].value, 100)

    async def test_pushes_survive_an_inflight_status_poll(self):
        rest_status = {
            "occurrenceDate": "2026-08-14T12:00:00Z",
            "vehicleStatus": [
                {
                    "category": "Driver Side",
                    "sections": [
                        {
                            "section": "Door",
                            "values": [{"value": "closed"}, {"value": "locked"}],
                        }
                    ],
                }
            ],
        }
        graphql_status = {
            "vehicleState": {
                "lastUpdateDateTime": "2026-08-14T12:00:00Z",
                "doors": {
                    "driverSide": {
                        "position": {"status": "close"},
                        "lock": {"status": "lock"},
                    }
                },
            }
        }

        for metadata, status in (
            (LEXUS_21MM_COUPE, rest_status),
            (TWENTY_FOUR_MM_PHEV, graphql_status),
        ):
            with self.subTest(generation=metadata["generation"]):
                polling = asyncio.Event()
                resume = asyncio.Event()

                class Client:
                    block = False

                    async def get_user_vehicle_list(self):
                        return [dict(metadata, vin="TESTVIN")]

                    async def get_telemetry(self, *args):
                        return {}

                    async def get_engine_status_21mm(self, *args):
                        return None

                    async def get_status(self, *args):
                        if self.block:
                            polling.set()
                            await resume.wait()
                        return status

                    get_vehicle_status_21mm = get_status
                    graphql_get_vehicle_status = get_status

                client = Client()
                vehicles_by_vin = {}
                current = (await get_vehicles(client, vehicles_by_vin=vehicles_by_vin))[0]
                handler = ToyotaWebSocketHandler(
                    client, lambda vin, pushed: current.apply_graphql_status(pushed)
                )
                handler._vehicle_contexts = {"TESTVIN": {}}
                handler._subscriptions = {"TESTVIN": "subscription"}
                client.block = True
                task = asyncio.create_task(
                    get_vehicles(client, vehicles_by_vin=vehicles_by_vin, ws_handler=handler)
                )
                try:
                    await asyncio.wait_for(polling.wait(), timeout=1)
                    for pushed in (
                        {
                            "vin": "TESTVIN",
                            "vehicleState": {
                                "lastUpdateDateTime": "2026-08-14T12:01:00Z",
                                "doors": {"driverSide": {"lock": {"status": "unlock"}}},
                            },
                        },
                        {
                            "vin": "TESTVIN",
                            "location": {
                                "latitude": 34.05,
                                "longitude": -118.25,
                                "lastUpdateDateTime": "2026-08-14T12:02:00Z",
                            },
                        },
                    ):
                        await handler._handle_message(
                            {
                                "type": "data",
                                "id": "subscription",
                                "payload": {"data": {"onVehicleStatusUpdated": pushed}},
                            },
                            "token",
                            "guid",
                        )
                finally:
                    resume.set()
                    vehicles = await task

                vehicle = vehicles[0]
                self.assertFalse(vehicle.features[VehicleFeatures.FrontDriverDoor].locked)
                self.assertEqual(vehicle.features[VehicleFeatures.ParkingLocation].latitude, 34.05)

    async def test_vehicle_status_uses_toyota_transport_headers(self):
        calls = []

        class Client:
            async def api_get(self, *args):
                calls.append(args)
                return {"vehicleStatus": [{"category": "Driver Side"}]}

        result = await ToyotaOneClient.get_vehicle_status_17cyplus(Client(), "TESTVIN", "US")

        self.assertIsNotNone(result)
        self.assertEqual(calls[0][0], "v1/global/remote/status")
        self.assertEqual(calls[0][1]["X-BRAND"], "T")
        self.assertNotIn("X-APPBRAND", calls[0][1])
        self.assertEqual(calls[0][1]["VIN"], "TESTVIN")
        self.assertEqual(calls[0][1]["vin"], "TESTVIN")

    async def test_legacy_discovery_keeps_toyota_defaults(self):
        calls = []
        payload = {
            "modelYear": "2018",
            "modelName": "CAMRY",
            "generation": "17CY",
            "region": "US",
            "remoteSubscriptionStatus": "ACTIVE",
            "evVehicle": False,
            "vin": "TESTVIN",
        }

        class Client:
            async def get_user_vehicle_list(self):
                return [payload]

            async def get_vehicle_status_17cy(self, *args):
                calls.append(("status", args))

            async def get_telemetry(self, *args):
                calls.append(("telemetry", args))

            async def get_engine_status_17cy(self, *args):
                calls.append(("engine", args))

        vehicles = await get_vehicles(Client())

        self.assertEqual(vehicles[0].generation, ApiVehicleGeneration.CY17)
        self.assertEqual(vehicles[0].brand, "T")
        self.assertIn(("status", ("TESTVIN", "US")), calls)
        self.assertIn(("telemetry", ("TESTVIN", "US", "17CY")), calls)

    async def test_17cy_untimestamped_status_window_takes_precedence_over_telemetry(self):
        client = types.SimpleNamespace(
            get_telemetry=AsyncMock(return_value={"driverWindow": 1}),
            get_vehicle_status_17cy=AsyncMock(
                return_value={
                    "vehicleStatus": [
                        {
                            "category": "Driver Side",
                            "sections": [{"section": "Window", "values": [{"value": "Closed"}]}],
                        }
                    ]
                }
            ),
            get_engine_status_17cy=AsyncMock(return_value=None),
        )
        vehicle = make_17cy_vehicle(client)
        vehicle._has_electric = False
        vehicle._window_telemetry = True

        await vehicle.update()

        self.assertTrue(vehicle.features[VehicleFeatures.FrontDriverWindow].closed)

    async def test_rest_wins_without_timestamps_but_push_fills_missing_state(self):
        class WebSocketHandler:
            def get_cached_status(self, vin):
                return {
                    "vin": vin,
                    "vehicleState": {
                        "windows": {
                            "driverSide": {"position": {"status": "close"}},
                            "passengerSide": {"position": {"status": "open"}},
                        }
                    },
                }

        class Client:
            async def get_telemetry(self, *args):
                return {}

            async def get_vehicle_status_21mm(self, *args):
                return {
                    "vehicleStatus": [
                        {
                            "category": "Driver Side",
                            "sections": [{"section": "Window", "values": [{"value": "open"}]}],
                        }
                    ]
                }

            async def get_engine_status_21mm(self, *args):
                return None

        vehicle = make_vehicle(Client())

        await vehicle.update(ws_handler=WebSocketHandler())

        self.assertFalse(vehicle.features[VehicleFeatures.FrontDriverWindow].closed)
        self.assertFalse(vehicle.features[VehicleFeatures.FrontPassengerWindow].closed)

    async def test_an_applied_push_is_not_replayed_but_seeds_a_new_vehicle(self):
        push = {
            "vin": "TESTVIN",
            "vehicleState": {"doors": {"driverSide": {"lock": {"status": "lock"}}}},
        }
        handler = types.SimpleNamespace(get_cached_status=lambda vin: push)
        unlocked = {
            "vehicleStatus": [
                {
                    "category": "Driver Side",
                    "sections": [
                        {"section": "Door", "values": [{"value": "closed"}, {"value": "unlocked"}]}
                    ],
                }
            ]
        }

        def client(*statuses):
            return types.SimpleNamespace(
                get_telemetry=AsyncMock(return_value={}),
                get_vehicle_status_21mm=AsyncMock(side_effect=statuses),
                get_engine_status_21mm=AsyncMock(return_value=None),
            )

        vehicle = make_vehicle(client(unlocked, None))
        vehicle.apply_pushed_status(push)
        self.assertTrue(vehicle.features[VehicleFeatures.FrontDriverDoor].locked)

        for _ in range(2):
            await vehicle.update(ws_handler=handler)
            self.assertFalse(vehicle.features[VehicleFeatures.FrontDriverDoor].locked)

        created = make_vehicle(client(None))
        await created.update(ws_handler=handler)
        self.assertTrue(created.features[VehicleFeatures.FrontDriverDoor].locked)

    async def test_discovery_preserves_metadata_for_common_vehicle_class(self):
        calls = []
        payload = dict(LEXUS_21MM_COUPE, vin="TESTVIN")

        class Client:
            async def get_user_vehicle_list(self):
                return [payload]

            async def get_telemetry(self, *args):
                calls.append(("telemetry", args))

            async def get_vehicle_status_21mm(self, *args):
                calls.append(("status", args))

            async def get_engine_status_21mm(self, *args):
                calls.append(("engine", args))

        vehicles = await get_vehicles(Client())

        self.assertEqual(len(vehicles), 1)
        vehicle = vehicles[0]
        self.assertEqual(vehicle.generation, ApiVehicleGeneration.MM21)
        self.assertEqual(vehicle.api_generation, "21MM")
        self.assertEqual(vehicle.endpoint_generation, "17CYPLUS")
        self.assertEqual(vehicle.brand, "L")
        self.assertEqual(vehicle.backdoor_type, "trunk")
        self.assertTrue(vehicle.subscribed)
        self.assertFalse(vehicle.electric)
        self.assertIn(("telemetry", ("TESTVIN", "US", "17CYPLUS")), calls)
        self.assertIn(("status", ("TESTVIN", "US")), calls)

    async def test_24mm_update_uses_direct_appsync_status(self):
        calls = []
        fixture = json.loads((ROOT / "tests/fixtures/vehicle_24mm.json").read_text())

        class Client:
            async def get_telemetry(self, *args):
                calls.append(("telemetry", args))
                return {}

            async def graphql_get_vehicle_status(self, *args):
                calls.append(("graphql_status", args))
                return fixture

            async def get_vehicle_status_17cyplus(self, *args):
                raise AssertionError("24MM must not poll REST remote status")

            async def get_engine_status_17cyplus(self, *args):
                raise AssertionError("24MM must not poll REST engine status")

            async def get_electric_status(self, *args, **kwargs):
                raise AssertionError("24MM must not poll legacy EV status")

        vehicle = make_24mm_vehicle(Client())

        await vehicle.update()

        self.assertEqual(
            calls,
            [
                ("telemetry", ("TESTVIN24", "CA", "17CYPLUS")),
                ("graphql_status", ("TESTVIN24", "hatch", "CA")),
            ],
        )
        self.assertTrue(vehicle.features[VehicleFeatures.FrontDriverDoor].locked)

    async def test_vehicle_state_survives_a_partial_followup_poll(self):
        payload = dict(LEXUS_21MM_COUPE, vin="TESTVIN")
        status_calls = 0

        class Client:
            async def get_user_vehicle_list(self):
                return [payload]

            async def get_telemetry(self, *args):
                return {}

            async def get_vehicle_status_21mm(self, *args):
                nonlocal status_calls
                status_calls += 1
                if status_calls == 1:
                    return {
                        "occurrenceDate": "2026-08-14T12:00:00Z",
                        "vehicleStatus": [
                            {
                                "category": "Driver Side",
                                "sections": [
                                    {
                                        "section": "Door",
                                        "values": [
                                            {"value": "closed"},
                                            {"value": "locked"},
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                return None

            async def get_engine_status_21mm(self, *args):
                return None

        client = Client()
        vehicles_by_vin = {}
        first = (await get_vehicles(client, vehicles_by_vin=vehicles_by_vin))[0]
        second = (await get_vehicles(client, vehicles_by_vin=vehicles_by_vin))[0]

        self.assertIs(first, second)
        self.assertTrue(second.features[VehicleFeatures.FrontDriverDoor].closed)
        self.assertTrue(second.features[VehicleFeatures.FrontDriverDoor].locked)

        client.get_user_vehicle_list = AsyncMock(return_value=[])
        self.assertEqual([], await get_vehicles(client, vehicles_by_vin=vehicles_by_vin))
        self.assertEqual({}, vehicles_by_vin)

    async def test_state_cache_preserves_source_timestamp_ordering(self):
        payload = dict(TWENTY_FOUR_MM_PHEV, vin="TESTVIN24")
        statuses = iter(
            [
                {
                    "telemetry": {
                        "lastUpdateDateTime": "2026-08-14T12:01:00Z",
                        "odo": {"value": 2000, "unit": "mi"},
                    }
                },
                {
                    "telemetry": {
                        "lastUpdateDateTime": "2026-08-14T12:00:00Z",
                        "odo": {"value": 1999, "unit": "mi"},
                    }
                },
            ]
        )

        class Client:
            async def get_user_vehicle_list(self):
                return [payload]

            async def get_telemetry(self, *args):
                return {}

            async def graphql_get_vehicle_status(self, *args):
                return next(statuses)

        client = Client()
        vehicles_by_vin = {}
        first = (await get_vehicles(client, vehicles_by_vin=vehicles_by_vin))[0]
        vehicle = (await get_vehicles(client, vehicles_by_vin=vehicles_by_vin))[0]

        self.assertIs(first, vehicle)
        self.assertEqual(
            2000,
            vehicle.features[VehicleFeatures.Odometer].value,
        )

    async def test_lexus_telemetry_uses_toyota_transport_headers(self):
        calls = []

        class Client:
            async def api_get(self, *args):
                calls.append(args)
                return {}

        await ToyotaOneClient.get_telemetry(Client(), "TESTVIN", "CA", "17CYPLUS")

        self.assertEqual(calls[0][1]["X-BRAND"], "T")
        self.assertNotIn("X-APPBRAND", calls[0][1])
        self.assertEqual(calls[0][1]["x-region"], "CA")

    async def test_legacy_command_uses_toyota_transport_headers(self):
        calls = []

        class Auth:
            async def get_guid(self):
                return "guid"

            def get_device_id(self):
                return "device"

        class Client:
            auth = Auth()

            async def api_post(self, *args):
                calls.append(args)
                return {}

        await ToyotaOneClient.remote_request_17cy(Client(), "TESTVIN", "DL", 1, "CA")

        self.assertEqual(calls[0][2]["X-BRAND"], "T")
        self.assertNotIn("X-APPBRAND", calls[0][2])
        self.assertEqual(calls[0][2]["x-region"], "CA")

    async def test_graphql_confirmation_uses_reported_backdoor_type(self):
        calls = []

        class Client:
            async def graphql_request(self, *args, **kwargs):
                calls.append((args, kwargs))
                return {}

        await ToyotaOneClient.graphql_confirm_subscription(Client(), "TESTVIN", "trunk", "CA")

        args, kwargs = calls[0]
        _, _, variables = args
        self.assertEqual(variables, {"vin": "TESTVIN", "backdoorType": "trunk"})
        self.assertEqual(kwargs["region"], "CA")
        self.assertEqual(kwargs["backdoor_type"], "trunk")


if __name__ == "__main__":
    unittest.main()
