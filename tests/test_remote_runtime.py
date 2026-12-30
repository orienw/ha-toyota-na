"""Runtime extension only for an eligible remote-start session."""

import json
import types
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from appsync_doubles import (
    CommandClient,
    HttpClient,
    HttpSession,
    Response,
    WebSocket,
    WebSocketSession,
)
from common import make_24mm_vehicle, make_vehicle

from custom_components.toyota_na import appsync as appsync_module
from custom_components.toyota_na import client as client_module
from custom_components.toyota_na.vehicle import RemoteRequestCommand, VehicleFeatures


def remote_status(**changes):
    engine = {
        "running": True,
        "lastUpdateBy": "Remote",
        "status": "Running",
        "stopTime": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
    }
    return {"vehicleState": {"engine": {**engine, **changes}}}


class RemoteRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def test_stopping_retires_extension_details_before_another_start(self):
        for stopped in (
            {"running": False},
            {"status": "Stopped"},
            {"running": None, "status": "Off"},
        ):
            with self.subTest(stopped=stopped):
                vehicle = make_24mm_vehicle()
                vehicle.apply_graphql_status(remote_status())
                self.assertTrue(vehicle.supports_command(RemoteRequestCommand.ExtendRuntime))

                vehicle.apply_pushed_status({"vehicleState": {"engine": stopped}})
                self.assertFalse(vehicle.features[VehicleFeatures.RemoteStartStatus].on)
                self.assertFalse(vehicle.supports_command(RemoteRequestCommand.ExtendRuntime))

                vehicle.apply_graphql_status({"vehicleState": {"engine": {"running": True}}})
                self.assertFalse(vehicle.supports_command(RemoteRequestCommand.ExtendRuntime))

    def test_only_a_remote_start_turns_the_sensor_on(self):
        untimed = {"lastUpdateBy": "Vehicle", "stopTime": None}
        for make, changes, expected in (
            (make_24mm_vehicle, {}, True),
            (make_24mm_vehicle, {"lastUpdateBy": "IgOnOff"}, False),
            (make_24mm_vehicle, untimed, False),
            # Toyota's app applies the stop time rule only to 24MM and newer.
            (make_vehicle, {"lastUpdateBy": "IgOnOff"}, False),
            (make_vehicle, untimed, True),
        ):
            with self.subTest(make=make.__name__, changes=changes):
                vehicle = make()
                vehicle.apply_pushed_status(remote_status(**changes))
                self.assertIs(vehicle.features[VehicleFeatures.RemoteStartStatus].on, expected)

    def test_missing_stop_time_or_engine_state_is_not_read_as_stopped(self):
        # The basic status query does not ask for the stop time.
        vehicle = make_24mm_vehicle()
        vehicle.apply_graphql_status({"vehicleState": {"engine": {"running": True}}})
        self.assertTrue(vehicle.features[VehicleFeatures.RemoteStartStatus].on)

        vehicle = make_24mm_vehicle()
        for status in (None, "unknown"):
            with self.subTest(status=status):
                vehicle.apply_graphql_status(
                    remote_status(running=None, status=status, lastUpdateBy="IgOnOff")
                )
                self.assertNotIn(VehicleFeatures.RemoteStartStatus, vehicle.features)

    def test_driver_taking_over_ends_the_remote_start(self):
        vehicle = make_24mm_vehicle()
        vehicle.apply_graphql_status(remote_status())
        vehicle.apply_pushed_status(remote_status(lastUpdateBy="IgOnOff"))
        self.assertFalse(vehicle.features[VehicleFeatures.RemoteStartStatus].on)

    def test_vehicle_running_follows_every_start_and_stop(self):
        def running(vehicle):
            return not vehicle.features[VehicleFeatures.VehicleRunning].closed

        for make in (make_vehicle, make_24mm_vehicle):
            for source in ("Remote", "IgOnOff", "Vehicle"):
                with self.subTest(make=make.__name__, source=source):
                    vehicle = make()
                    vehicle.apply_pushed_status(remote_status(lastUpdateBy=source, stopTime=None))
                    self.assertTrue(running(vehicle))
                    # An update without a recognized state says nothing about a stop.
                    vehicle.apply_pushed_status(remote_status(running=None, status="Pending"))
                    self.assertTrue(running(vehicle))
                    vehicle.apply_pushed_status(remote_status(running=False, lastUpdateBy=source))
                    self.assertFalse(running(vehicle))

    def test_unknown_or_rest_engine_status_does_not_report_vehicle_running(self):
        vehicle = make_vehicle()
        vehicle.apply_pushed_status(remote_status(running=None, status="unknown"))
        vehicle._parse_engine_status({"status": "1"})
        self.assertNotIn(VehicleFeatures.VehicleRunning, vehicle.features)

    async def test_extend_refreshes_session_before_sending(self):
        client = types.SimpleNamespace(
            graphql_get_vehicle_status=AsyncMock(return_value=remote_status())
        )
        client.remote_request_24mm = AsyncMock(
            side_effect=lambda *args: client.graphql_get_vehicle_status.assert_awaited_once()
        )
        vehicle = make_24mm_vehicle(client)
        vehicle.apply_graphql_status(remote_status())
        await vehicle.send_command(RemoteRequestCommand.ExtendRuntime)
        client.graphql_get_vehicle_status.assert_awaited_once_with(
            vehicle.vin, vehicle.backdoor_type, vehicle.region
        )
        client.remote_request_24mm.assert_awaited_once_with(
            vehicle.vin, "add-runtime", vehicle.region
        )

    async def test_local_start_pending_extension_and_expired_session_cannot_extend(self):
        for changes in (
            {"lastUpdateBy": "Vehicle"},
            {"status": "Pending"},
            {"status": "ExtendedRunning"},
            {"status": None},
            {"running": False},
            {"stopTime": None},
            {"stopTime": "2020-01-01T00:00:00Z"},
        ):
            with self.subTest(changes=changes):
                vehicle = make_24mm_vehicle()
                vehicle.apply_graphql_status(remote_status(**changes))
                self.assertFalse(vehicle.supports_command(RemoteRequestCommand.ExtendRuntime))

    async def test_session_that_ends_before_dispatch_is_not_extended(self):
        client = types.SimpleNamespace(
            graphql_get_vehicle_status=AsyncMock(return_value=remote_status(running=False)),
            remote_request_24mm=AsyncMock(),
        )
        vehicle = make_24mm_vehicle(client)
        vehicle.apply_graphql_status(remote_status())
        with self.assertRaisesRegex(ValueError, "unavailable for this session"):
            await vehicle.send_command(RemoteRequestCommand.ExtendRuntime)
        client.remote_request_24mm.assert_not_awaited()

    async def test_timed_out_callback_reports_acceptance_without_claiming_completion(self):
        websocket = WebSocket()
        with (
            patch.object(
                client_module.aiohttp,
                "ClientSession",
                return_value=WebSocketSession(websocket),
            ),
            patch.object(
                appsync_module, "_wait_for_remote_command_result", side_effect=TimeoutError
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "accepted.*did not report completion"):
                await client_module.ToyotaOneClient.remote_request_24mm(
                    CommandClient(), "TESTVIN24", "add-runtime"
                )

    async def test_partial_read_data_survives_an_error_on_another_field(self):
        payload = {
            "data": {"getVehicleStatus": {"telemetry": {"odo": {"value": 1000, "unit": "mi"}}}},
            "errors": [
                {
                    "message": "No access to vehicle state",
                    "path": ["getVehicleStatus", "vehicleState"],
                }
            ],
        }
        with (
            patch.object(Response, "text", AsyncMock(return_value=json.dumps(payload))),
            patch.object(
                client_module.aiohttp,
                "ClientSession",
                return_value=HttpSession(),
            ),
        ):
            result = await client_module.ToyotaOneClient.graphql_get_vehicle_status(
                HttpClient(), "TESTVIN24"
            )
            self.assertEqual(payload["data"]["getVehicleStatus"], result)
            with self.assertRaisesRegex(RuntimeError, "No access"):
                await client_module.ToyotaOneClient.graphql_request(
                    HttpClient(),
                    "SendRemoteCommand",
                    "mutation {}",
                    {},
                )
