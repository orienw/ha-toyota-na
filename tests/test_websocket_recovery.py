"""Subscription recovery with multiple vehicles on one connection."""

import asyncio
import base64
import json
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import aiohttp
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.toyota_na import websocket_handler as websocket_module
from custom_components.toyota_na.exceptions import TokenExpired
from custom_components.toyota_na.websocket_handler import ToyotaWebSocketHandler

SCHEMA_ERROR = {"message": "Validation error of type FieldUndefined: actualChargingRate"}


class SubscriptionRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.auth = types.SimpleNamespace(
            get_access_token=AsyncMock(return_value="fresh-token"),
            get_guid=AsyncMock(return_value="guid"),
            get_device_id=lambda: "device",
        )
        self.client = types.SimpleNamespace(
            auth=self.auth,
            graphql_confirm_subscription=AsyncMock(return_value={"vin": "FIRSTVIN"}),
        )
        self.socket = AsyncMock()
        self.socket.closed = False
        self.received = []
        self.handler = ToyotaWebSocketHandler(
            self.client,
            lambda vin, status: self.received.append((vin, status)),
        )
        self.handler._ws = self.socket
        self.handler._running = True
        self.handler._ready = True
        self.handler._vehicle_contexts = {
            "FIRSTVIN": {"region": "US"},
            "SECONDVIN": {"region": "CA"},
        }
        self.handler._subscriptions = {"FIRSTVIN": "first", "SECONDVIN": "second"}
        self.handler._task = asyncio.create_task(asyncio.Event().wait())
        self.sleeps = asyncio.Queue()
        sleep_patch = patch.object(websocket_module.asyncio, "sleep", side_effect=self.sleep)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)
        self.addAsyncCleanup(self.handler.stop)

    async def sleep(self, delay):
        resume = asyncio.Event()
        self.sleeps.put_nowait((delay, resume))
        await resume.wait()

    async def next_sleep(self, expected):
        delay, resume = await asyncio.wait_for(self.sleeps.get(), timeout=1)
        self.assertEqual(delay, expected)
        return resume

    async def test_malformed_push_does_not_interrupt_other_subscriptions(self):
        cached = {
            "vin": "FIRSTVIN",
            "electric": {"battery": {"stateOfChargeDisplay": {"value": 85}}},
        }
        self.handler._cached_status["FIRSTVIN"] = cached
        for payload in (
            None,
            [],
            {"data": None},
            {"data": ["invalid"]},
            {"data": {"onVehicleStatusUpdated": ["invalid"]}},
            {"data": {"onVehicleStatusUpdated": {"vin": ["FIRSTVIN"]}}},
        ):
            with self.subTest(payload=payload):
                await self.handler._handle_message(
                    {"type": "data", "id": "first", "payload": payload}, "token", "guid"
                )
                self.assertEqual(cached, self.handler.get_cached_status("FIRSTVIN"))
                self.assertEqual(
                    {"FIRSTVIN": "first", "SECONDVIN": "second"}, self.handler._subscriptions
                )
                self.socket.close.assert_not_awaited()
        state = {"vin": "SECONDVIN", "telemetry": {"odo": {"value": 1234}}}
        await self.handler._handle_message(
            {
                "type": "data",
                "id": "second",
                "payload": {"data": {"onVehicleStatusUpdated": state}},
            },
            "token",
            "guid",
        )
        self.assertEqual([("SECONDVIN", state)], self.received)

    async def test_malformed_subscription_errors_retry_only_the_affected_vehicle(self):
        for payload in (
            "Unauthorized",
            [],
            {"errors": ["Validation error"]},
            {"errors": "invalid"},
            {"errors": [None, {"extensions": "invalid"}]},
        ):
            with self.subTest(payload=payload):
                self.handler._subscriptions["FIRSTVIN"] = "first"
                self.handler._retry_delays.clear()
                with self.assertLogs(websocket_module.__name__, level="WARNING"):
                    await self.handler._handle_message(
                        {"type": "error", "id": "first", "payload": payload}, "token", "guid"
                    )
                self.assertEqual({"SECONDVIN": "second"}, self.handler._subscriptions)
                self.assertEqual({"FIRSTVIN"}, set(self.handler._retry_tasks))
                self.assertNotIn("FIRSTVIN", self.handler._basic_status_vins)
                self.socket.close.assert_not_awaited()
                await self.next_sleep(5)
                await self.handler._cancel_retries()

    async def test_schema_rejection_recovers_status_without_downgrading_other_car(self):
        with self.assertLogs(websocket_module.__name__, level="WARNING"):
            await self.handler._handle_message(
                {
                    "type": "error",
                    "id": "first",
                    "payload": {
                        "errors": [
                            {
                                "message": "Validation error of type FieldUndefined: actualChargingRate"
                            }
                        ]
                    },
                },
                "token",
                "guid",
            )
        retry = self.handler._retry_tasks["FIRSTVIN"]
        resume = await self.next_sleep(5)
        resume.set()
        await retry
        sent = self.socket.send_json.call_args.args[0]
        query = json.loads(sent["payload"]["data"])["query"]
        self.assertNotIn("actualChargingRate", query)
        self.assertIn("stateOfChargeDisplay", query)
        self.assertEqual(self.handler._subscriptions["SECONDVIN"], "second")
        self.socket.close.assert_not_awaited()

        await self.next_sleep(30)
        timeout = self.handler._retry_tasks["FIRSTVIN"]
        await self.handler._handle_message({"type": "start_ack", "id": sent["id"]}, "token", "guid")
        await asyncio.gather(timeout, return_exceptions=True)
        state = {
            "vin": "FIRSTVIN",
            "electric": {"battery": {"stateOfChargeDisplay": {"value": 85}}},
        }
        await self.handler._handle_message(
            {
                "type": "data",
                "id": sent["id"],
                "payload": {"data": {"onVehicleStatusUpdated": state}},
            },
            "token",
            "guid",
        )
        self.assertEqual(self.received, [("FIRSTVIN", state)])
        self.assertEqual(self.handler.get_cached_status("FIRSTVIN"), state)

        await self.handler._subscribe_vin("SECONDVIN", "token", "guid")
        second = self.socket.send_json.call_args.args[0]
        self.assertIn("actualChargingRate", json.loads(second["payload"]["data"])["query"])

    async def test_readded_vehicle_retries_full_fields_and_ignores_retired_schema_errors(self):
        rejection = {"type": "error", "id": "first", "payload": {"errors": [SCHEMA_ERROR]}}
        with self.assertLogs(websocket_module.__name__, level="WARNING"):
            await self.handler._handle_message(rejection, "token", "guid")
        retry = self.handler._retry_tasks["FIRSTVIN"]
        await self.next_sleep(5)
        await self.handler.update_vehicle_contexts({"SECONDVIN": {"region": "CA"}})
        await asyncio.gather(retry, return_exceptions=True)
        self.assertTrue(retry.cancelled())
        await self.handler._handle_message(rejection, "token", "guid")
        await self.handler.update_vehicle_contexts(
            {"FIRSTVIN": {"region": "US"}, "SECONDVIN": {"region": "CA"}}
        )
        retry = self.handler._retry_tasks["FIRSTVIN"]
        resume = await self.next_sleep(0)
        resume.set()
        await retry
        sent = self.socket.send_json.call_args.args[0]
        self.assertIn("actualChargingRate", json.loads(sent["payload"]["data"])["query"])

    async def test_reconnect_keeps_fallback_isolated_to_the_rejected_vehicle(self):
        with self.assertLogs(websocket_module.__name__, level="WARNING"):
            await self.handler._handle_message(
                {
                    "type": "error",
                    "id": "first",
                    "payload": {"errors": [SCHEMA_ERROR]},
                },
                "token",
                "guid",
            )
        retry = self.handler._retry_tasks["FIRSTVIN"]
        await self.next_sleep(5)
        await self.handler._disconnect()
        self.assertTrue(retry.cancelled())
        self.assertEqual({}, self.handler._subscriptions)
        self.handler._ws = self.socket
        self.socket.reset_mock()
        await self.handler._handle_message({"type": "connection_ack"}, "fresh-token", "guid")
        documents = [
            json.loads(call.args[0]["payload"]["data"])
            for call in self.socket.send_json.call_args_list
        ]
        queries = {doc["variables"]["vin"]: doc["query"] for doc in documents}
        self.assertNotIn("actualChargingRate", queries["FIRSTVIN"])
        self.assertIn("actualChargingRate", queries["SECONDVIN"])

    async def test_rejected_subscription_retries_with_fresh_auth_and_preserves_other_car(self):
        with self.assertLogs(websocket_module.__name__, level="WARNING"):
            await self.handler._handle_message(
                {"type": "error", "id": "first"}, "old-token", "guid"
            )
        retry = self.handler._retry_tasks["FIRSTVIN"]
        resume = await self.next_sleep(5)
        self.assertNotIn("FIRSTVIN", self.handler._subscriptions)
        self.assertEqual(self.handler._subscriptions["SECONDVIN"], "second")
        resume.set()
        await retry

        sent = self.socket.send_json.call_args.args[0]
        self.assertEqual(sent["type"], "start")
        self.assertEqual(
            sent["payload"]["extensions"]["authorization"]["Authorization"], "Bearer fresh-token"
        )
        self.assertEqual(json.loads(sent["payload"]["data"])["variables"], {"vin": "FIRSTVIN"})
        self.assertIn("actualChargingRate", json.loads(sent["payload"]["data"])["query"])
        self.assertNotEqual(sent["id"], "first")
        self.socket.close.assert_not_awaited()
        self.assertEqual(self.handler._subscriptions["SECONDVIN"], "second")

        await self.next_sleep(30)
        timeout = self.handler._retry_tasks["FIRSTVIN"]
        await self.handler._handle_message(
            {"type": "start_ack", "id": sent["id"]}, "old-token", "guid"
        )
        await asyncio.gather(timeout, return_exceptions=True)
        self.assertTrue(timeout.cancelled())
        self.assertNotIn("FIRSTVIN", self.handler._retry_tasks)
        self.client.graphql_confirm_subscription.assert_awaited_once_with("FIRSTVIN", None, "US")

    async def reject_token(self, vin, delay):
        """Toyota refuses the vehicle's subscription for its token; run the retry that follows."""
        rejection = {"errorType": "APPSYNC-AUTH-403", "message": "Unauthorized"}
        with self.assertLogs(websocket_module.__name__, level="WARNING"):
            await self.handler._handle_message(
                {
                    "type": "error",
                    "id": self.handler._subscriptions[vin],
                    "payload": {"errors": [rejection]},
                },
                "connection-token",
                "guid",
            )
        retry = self.handler._retry_tasks[vin]
        (await self.next_sleep(delay)).set()
        await retry
        await self.next_sleep(30)

    async def test_rejected_token_is_refreshed_before_the_subscription_is_retried(self):
        self.auth.check_tokens = AsyncMock()
        # A connection outlives its first token, so the subscription sent a later one.
        self.handler._subscription_tokens["FIRSTVIN"] = "rotated-token"
        await self.reject_token("FIRSTVIN", 5)

        self.auth.check_tokens.assert_awaited_once_with(rejected_token="rotated-token")
        sent = self.socket.send_json.call_args.args[0]
        self.assertEqual(
            sent["payload"]["extensions"]["authorization"]["Authorization"], "Bearer fresh-token"
        )
        self.assertEqual(self.handler._subscriptions["SECONDVIN"], "second")
        self.socket.close.assert_not_awaited()

    async def test_vehicle_toyota_keeps_refusing_refreshes_the_sign_in_once(self):
        self.auth.check_tokens = AsyncMock()
        self.handler._subscription_tokens = {"FIRSTVIN": "token", "SECONDVIN": "token"}
        for delay in (5, 10, 20):
            await self.reject_token("FIRSTVIN", delay)
        self.auth.check_tokens.assert_awaited_once_with(rejected_token="token")

        # Another vehicle's rejection is still answered.
        await self.reject_token("SECONDVIN", 5)
        self.assertEqual(2, self.auth.check_tokens.await_count)

        # Once Toyota accepts the vehicle, a later rejection is answered again.
        await self.handler._handle_message(
            {"type": "start_ack", "id": self.handler._subscriptions["FIRSTVIN"]}, "token", "guid"
        )
        await self.reject_token("FIRSTVIN", 40)
        self.assertEqual(3, self.auth.check_tokens.await_count)
        self.auth.check_tokens.assert_awaited_with(rejected_token="fresh-token")

    async def test_refused_connection_refreshes_the_sign_in_once(self):
        rejection = {"errorType": "APPSYNC-AUTH-403", "message": "Unauthorized"}
        refusal = types.SimpleNamespace(
            type=aiohttp.WSMsgType.TEXT,
            data=json.dumps({"type": "connection_error", "payload": {"errors": [rejection]}}),
        )
        for refused in ("handshake", "connection"):
            with self.subTest(refused):
                self.auth.check_tokens = AsyncMock()
                handler = ToyotaWebSocketHandler(self.client)
                self.addAsyncCleanup(handler.stop)

                async def connect(url, refused=refused, **kwargs):
                    if refused == "connection":
                        return AsyncMock(closed=False, receive=AsyncMock(return_value=refusal))
                    info = aiohttp.RequestInfo(
                        URL(url), "GET", CIMultiDictProxy(CIMultiDict()), URL(url)
                    )
                    raise aiohttp.WSServerHandshakeError(info, (), status=401)

                session = MagicMock(closed=False, close=AsyncMock())
                session.ws_connect = AsyncMock(side_effect=connect)
                with (
                    patch.object(websocket_module.aiohttp, "ClientSession", return_value=session),
                    self.assertLogs(websocket_module.__name__, level="DEBUG"),
                ):
                    await handler.start({"FIRSTVIN": {"region": "US"}})
                    (await self.next_sleep(5)).set()
                    # Refused again with the new token, so it is not the sign-in.
                    await self.next_sleep(10)
                    self.auth.check_tokens.assert_awaited_once_with(rejected_token="fresh-token")
                    await handler.stop()

        # An accepted connection ends the run of refusals.
        handler = ToyotaWebSocketHandler(self.client)
        handler._refreshed.add(None)
        await handler._handle_message({"type": "connection_ack"}, "fresh-token", "guid")
        self.assertEqual(set(), handler._refreshed)

    async def test_repeated_rejections_back_off_without_reconnecting_other_car(self):
        with self.assertLogs(websocket_module.__name__, level="WARNING"):
            for delay in (5, 10, 20, 40, 80, 160, 300, 300):
                await self.handler._handle_message(
                    {
                        "type": "error",
                        "id": self.handler._subscriptions["FIRSTVIN"],
                        "payload": {"errors": [SCHEMA_ERROR]},
                    },
                    "token",
                    "guid",
                )
                retry = self.handler._retry_tasks["FIRSTVIN"]
                resume = await self.next_sleep(delay)
                resume.set()
                await retry
                await self.next_sleep(30)
        self.assertEqual(self.handler._subscriptions["SECONDVIN"], "second")
        self.socket.close.assert_not_awaited()

    async def test_unexpected_completion_retries_but_retired_messages_are_ignored(self):
        with self.assertLogs(websocket_module.__name__, level="WARNING"):
            await self.handler._handle_message({"type": "complete", "id": "first"}, "token", "guid")
        retry = self.handler._retry_tasks["FIRSTVIN"]
        await self.next_sleep(5)
        await self.handler._handle_message({"type": "complete", "id": "first"}, "token", "guid")
        await self.handler._handle_message(
            {
                "type": "data",
                "id": "first",
                "payload": {"data": {"onVehicleStatusUpdated": {"vin": "FIRSTVIN"}}},
            },
            "token",
            "guid",
        )
        self.assertIs(self.handler._retry_tasks["FIRSTVIN"], retry)
        self.assertEqual(self.received, [])

    async def test_missing_subscription_ack_stops_attempt_and_retries(self):
        self.handler._subscriptions.pop("FIRSTVIN")
        await self.handler._subscribe_vin("FIRSTVIN", "token", "guid")
        sub_id = self.handler._subscriptions["FIRSTVIN"]
        timeout = self.handler._retry_tasks["FIRSTVIN"]
        resume = await self.next_sleep(30)
        resume.set()
        await timeout
        self.socket.send_json.assert_awaited_with({"id": sub_id, "type": "stop"})
        self.assertNotIn("FIRSTVIN", self.handler._subscriptions)
        await self.next_sleep(5)

    async def test_removing_car_cancels_retry_and_ignores_late_push(self):
        with self.assertLogs(websocket_module.__name__, level="WARNING"):
            await self.handler._handle_message({"type": "error", "id": "first"}, "token", "guid")
        retry = self.handler._retry_tasks["FIRSTVIN"]
        await self.next_sleep(5)
        self.handler._cached_status["FIRSTVIN"] = {"vin": "FIRSTVIN"}

        await self.handler.update_vehicle_contexts({"SECONDVIN": {"region": "CA"}})
        await asyncio.gather(retry, return_exceptions=True)
        await self.handler._handle_message(
            {
                "type": "data",
                "id": "first",
                "payload": {"data": {"onVehicleStatusUpdated": {"vin": "FIRSTVIN"}}},
            },
            "token",
            "guid",
        )

        self.assertTrue(retry.cancelled())
        self.assertEqual(self.handler._subscriptions, {"SECONDVIN": "second"})
        self.assertIsNone(self.handler.get_cached_status("FIRSTVIN"))
        self.assertEqual(self.received, [])

    async def test_removing_car_survives_the_connection_dropping_during_the_stop(self):
        async def drop(frame):
            # The listen loop clears the connection while the stop is still being sent.
            self.handler._ws = None
            raise ConnectionResetError

        self.socket.send_json.side_effect = drop
        await self.handler.update_vehicle_contexts({"SECONDVIN": {"region": "CA"}})

        self.socket.close.assert_awaited_once()
        self.assertEqual(self.handler._subscriptions, {"SECONDVIN": "second"})

    async def test_changed_region_resubscribes_and_added_car_joins_existing_connection(self):
        await self.handler.update_vehicle_contexts(
            {
                "FIRSTVIN": {"region": "CA", "backdoor_type": "trunk"},
                "SECONDVIN": {"region": "CA"},
                "THIRDVIN": {"region": "US"},
            }
        )
        self.socket.send_json.assert_awaited_once_with({"type": "stop", "id": "first"})
        retries = list(self.handler._retry_tasks.values())
        for _ in range(2):
            resume = await self.next_sleep(0)
            resume.set()
        await asyncio.gather(*retries)
        starts = [
            call.args[0]
            for call in self.socket.send_json.call_args_list
            if call.args[0]["type"] == "start"
        ]
        regions = {
            json.loads(start["payload"]["data"])["variables"]["vin"]: start["payload"][
                "extensions"
            ]["authorization"]["x-region"]
            for start in starts
        }
        self.assertEqual(regions, {"FIRSTVIN": "CA", "THIRDVIN": "US"})
        self.assertEqual(self.handler._subscriptions["SECONDVIN"], "second")
        self.socket.close.assert_not_awaited()

    async def test_empty_vehicle_list_disconnects_and_later_vehicle_restarts(self):
        await self.handler.update_vehicle_contexts({})
        self.socket.close.assert_awaited_once()
        self.assertIsNone(self.handler._task)
        self.assertFalse(self.handler.is_connected)
        self.assertTrue(self.handler._running)
        with patch.object(self.handler, "_run_loop", AsyncMock()) as run:
            await self.handler.update_vehicle_contexts({"NEWVIN": {"region": "US"}})
            await self.handler._task
        run.assert_awaited_once()

    async def test_stop_cancels_pending_retry(self):
        with self.assertLogs(websocket_module.__name__, level="WARNING"):
            await self.handler._handle_message({"type": "error", "id": "first"}, "token", "guid")
        retry = self.handler._retry_tasks["FIRSTVIN"]
        await self.next_sleep(5)
        await self.handler.stop()
        self.assertTrue(retry.cancelled())
        self.assertEqual(self.handler._retry_tasks, {})
        self.socket.send_json.assert_not_awaited()

    async def test_connection_errors_do_not_log_authentication_query(self):
        for error_type in (aiohttp.WSServerHandshakeError, ConnectionError):
            with self.subTest(error=error_type.__name__):
                handler = ToyotaWebSocketHandler(self.client)
                self.addAsyncCleanup(handler.stop)

                async def reject(url, **kwargs):
                    if error_type is ConnectionError:
                        raise ConnectionError(f"Connection failed for {url}")
                    info = aiohttp.RequestInfo(
                        URL(url), "GET", CIMultiDictProxy(CIMultiDict()), URL(url)
                    )
                    raise aiohttp.WSServerHandshakeError(
                        info, (), status=500, message="Invalid response status"
                    )

                session = MagicMock(closed=False)
                session.ws_connect = AsyncMock(side_effect=reject)
                session.close = AsyncMock()
                with (
                    patch.object(websocket_module.aiohttp, "ClientSession", return_value=session),
                    self.assertLogs(websocket_module.__name__, level="DEBUG") as logs,
                ):
                    await handler.start({"FIRSTVIN": {"region": "US"}})
                    await self.next_sleep(5)
                    await handler.stop()

                url = session.ws_connect.call_args.args[0]
                encoded_headers = parse_qs(urlparse(url).query)["header"][0]
                headers = json.loads(base64.b64decode(encoded_headers))
                self.assertEqual(headers["Authorization"], "Bearer fresh-token")
                output = "\n".join(logs.output)
                for private in (
                    url,
                    encoded_headers,
                    "header=",
                    "fresh-token",
                    "guid",
                    "FIRSTVIN",
                    "device",
                ):
                    self.assertNotIn(private, output)
                self.assertIn(error_type.__name__, output)
                if error_type is aiohttp.WSServerHandshakeError:
                    self.assertIn("500", output)
                session.close.assert_awaited_once()
                self.assertIsNone(handler._task)
                self.assertFalse(handler.is_connected)
                self.assertEqual(handler._subscriptions, {})
                self.assertEqual(handler._retry_tasks, {})

    async def test_disconnected_socket_cancels_subscription_retries(self):
        frames = iter(("connection_ack", "start_ack", "start_ack", "error", "close"))
        pending = []

        async def receive():
            frame = next(frames)
            if frame == "close":
                pending.extend(self.handler._retry_tasks.values())
                return types.SimpleNamespace(type=websocket_module.aiohttp.WSMsgType.CLOSED)
            body = {"type": frame}
            if frame == "start_ack":
                vin = (
                    "FIRSTVIN"
                    if self.client.graphql_confirm_subscription.await_count == 0
                    else "SECONDVIN"
                )
                body["id"] = self.handler._subscriptions[vin]
            elif frame == "error":
                body["id"] = self.handler._subscriptions["FIRSTVIN"]
            return types.SimpleNamespace(
                type=websocket_module.aiohttp.WSMsgType.TEXT, data=json.dumps(body)
            )

        self.socket.receive.side_effect = receive
        session = MagicMock()
        session.closed = False
        session.ws_connect = AsyncMock(return_value=self.socket)
        session.close = AsyncMock()
        with (
            patch.object(websocket_module.aiohttp, "ClientSession", return_value=session),
            self.assertLogs(websocket_module.__name__, level="WARNING"),
        ):
            await self.handler._connect_and_listen()

        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0].cancelled())
        self.assertEqual(self.handler._retry_tasks, {})
        self.assertEqual(self.handler._subscriptions, {})
        self.assertFalse(self.handler.is_connected)
        self.socket.close.assert_awaited_once()
        session.close.assert_awaited_once()

    async def test_connection_scoped_errors_close_and_retire_the_connection(self):
        for error in (
            {"type": "error"},
            {"type": "error", "id": None},
            {"type": "connection_error"},
        ):
            with self.subTest(error=error):
                self.socket.reset_mock()
                self.socket.receive.side_effect = [
                    types.SimpleNamespace(
                        type=websocket_module.aiohttp.WSMsgType.TEXT, data=json.dumps(frame)
                    )
                    for frame in ({"type": "connection_ack"}, error)
                ]
                session = MagicMock(closed=False)
                session.ws_connect = AsyncMock(return_value=self.socket)
                session.close = AsyncMock()
                with (
                    patch.object(websocket_module.aiohttp, "ClientSession", return_value=session),
                    self.assertLogs(websocket_module.__name__, level="WARNING"),
                    self.assertRaises(ConnectionError),
                ):
                    await self.handler._connect_and_listen()
                self.assertFalse(self.handler._ready)
                self.assertFalse(self.handler.is_connected)
                self.assertEqual({}, self.handler._subscriptions)
                self.assertEqual({}, self.handler._retry_tasks)
                self.socket.close.assert_awaited_once()
                session.close.assert_awaited_once()

    async def test_subscription_requests_electric_tire_trip_and_engine_fields(self):
        await self.handler._subscribe_vin("FIRSTVIN", "token", "guid")
        sent = self.socket.send_json.call_args.args[0]
        query = json.loads(sent["payload"]["data"])["query"]
        for field in (
            "electric {",
            "tires {",
            "tripdetails {",
            "engine { running lastUpdateDateTime status",
        ):
            self.assertIn(field, query)

    async def test_websocket_url_percent_encodes_base64_characters(self):
        # Token crafted to include +, /, and = in the base64-encoded JSON header.
        self.auth.get_access_token = AsyncMock(return_value="??>>>???>>>")
        self.socket.receive.return_value = types.SimpleNamespace(
            type=websocket_module.aiohttp.WSMsgType.CLOSED
        )
        session = MagicMock(closed=False)
        session.ws_connect = AsyncMock(return_value=self.socket)
        session.close = AsyncMock()
        with patch.object(websocket_module.aiohttp, "ClientSession", return_value=session):
            await self.handler._connect_and_listen()

        url = session.ws_connect.call_args.args[0]
        raw_query = urlparse(url).query
        self.assertNotIn("+", raw_query)
        self.assertNotIn("/", raw_query)
        self.assertIn("%3D", raw_query)
        decoded = json.loads(base64.b64decode(parse_qs(raw_query)["header"][0]))
        self.assertEqual("Bearer ??>>>???>>>", decoded["Authorization"])

    async def test_websocket_stops_without_retrying_on_auth_error(self):
        errors = []
        self.auth.get_access_token = AsyncMock(side_effect=TokenExpired("expired"))
        handler = ToyotaWebSocketHandler(self.client, auth_error_callback=errors.append)
        self.addAsyncCleanup(handler.stop)

        await handler.start({"FIRSTVIN": {"region": "US"}})
        await asyncio.wait_for(handler._task, timeout=1)

        self.assertFalse(handler._running)
        self.assertEqual(1, len(errors))
        self.assertIsInstance(errors[0], TokenExpired)
        self.assertTrue(self.sleeps.empty())

    async def test_subscription_retry_stops_handler_on_auth_error(self):
        errors = []
        self.handler._auth_error_callback = errors.append
        self.auth.get_access_token = AsyncMock(side_effect=TokenExpired("expired"))
        with self.assertLogs(websocket_module.__name__, level="WARNING"):
            await self.handler._handle_message({"type": "error", "id": "first"}, "token", "guid")
        retry = self.handler._retry_tasks["FIRSTVIN"]
        resume = await self.next_sleep(5)
        resume.set()
        await retry

        self.assertFalse(self.handler._running)
        self.assertEqual(1, len(errors))
        self.assertIsInstance(errors[0], TokenExpired)
        self.socket.close.assert_awaited_once()
        self.assertEqual({}, self.handler._retry_tasks)

    async def test_shared_client_session_is_reused_without_closing(self):
        shared = MagicMock(closed=False)
        shared.ws_connect = AsyncMock(return_value=self.socket)
        shared.close = AsyncMock()
        self.socket.receive.return_value = types.SimpleNamespace(
            type=websocket_module.aiohttp.WSMsgType.CLOSED
        )
        self.client._session = shared

        await self.handler._connect_and_listen()

        shared.ws_connect.assert_awaited_once()
        shared.close.assert_not_awaited()
        self.socket.close.assert_awaited_once()
