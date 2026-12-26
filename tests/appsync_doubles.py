"""Stand-ins for Toyota's AppSync requests and sockets."""

import json

import aiohttp

from custom_components.toyota_na.client import ToyotaOneClient


class Auth:
    async def get_access_token(self):
        return "token"

    async def get_guid(self):
        return "guid"

    def get_device_id(self):
        return "device"


class Message:
    type = aiohttp.WSMsgType.TEXT

    def __init__(self, body):
        self.data = json.dumps(body)


class WebSocket:
    def __init__(self):
        self.sent = []
        self.subscription_id = None
        self.stage = 0

    async def send_json(self, value):
        self.sent.append(value)
        if value.get("type") == "start":
            self.subscription_id = value["id"]

    async def receive(self):
        if self.stage == 0:
            body = {"type": "connection_ack"}
        elif self.stage == 1:
            body = {"type": "start_ack", "id": self.subscription_id}
        else:
            request_no = 41 if self.stage == 2 else 42
            body = {
                "type": "data",
                "id": self.subscription_id,
                "payload": {
                    "data": {
                        "onPostRemoteCallback": {
                            "vin": "TESTVIN24",
                            "appRequestNo": request_no,
                            "status": "COMPLETED",
                            "commandEnded": True,
                        }
                    }
                },
            }
        self.stage += 1
        return Message(body)


class SocketContext:
    def __init__(self, websocket):
        self.websocket = websocket

    async def __aenter__(self):
        return self.websocket

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class CallbackWebSocket(WebSocket):
    def __init__(self, callbacks):
        super().__init__()
        self.callbacks = list(callbacks)

    async def receive(self):
        if self.stage < 2:
            return await super().receive()
        return Message(
            {
                "type": "data",
                "id": self.subscription_id,
                "payload": {"data": {"onPostRemoteCallback": self.callbacks.pop(0)}},
            }
        )


class WebSocketSession:
    def __init__(self, websocket):
        self.websocket = websocket
        self.url = None
        self.protocols = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def ws_connect(self, url, protocols, heartbeat):
        self.url = url
        self.protocols = protocols
        return SocketContext(self.websocket)


class CommandClient:
    def __init__(self):
        self.auth = Auth()
        self.command_calls = []

    async def graphql_send_remote_command(self, vin, command, region):
        self.command_calls.append((vin, command, region))
        return {
            "payload": {
                "correlationId": "correlation",
                "requestNo": 42,
            }
        }


class Response:
    def __init__(self, status=200, body=None):
        self.status = status
        self.body = {"data": {"getVehicleStatus": {"vin": "TESTVIN24"}}} if body is None else body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def text(self):
        return json.dumps(self.body)


class HttpSession:
    def __init__(self):
        self.headers = None
        self.payload = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def post(self, url, headers, data):
        self.headers = headers
        self.payload = json.loads(data)
        return Response()


class HttpClient(ToyotaOneClient):
    def __init__(self):
        super().__init__(auth=Auth())
