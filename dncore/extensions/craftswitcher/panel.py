import asyncio
import json
import re
from contextlib import suppress
from dataclasses import dataclass, field
from logging import getLogger
from secrets import compare_digest
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ValidationError

from .publicapi.handlers.common import get_authorized_user, get_authorized_user_ws

if TYPE_CHECKING:
    from .config import PanelConfig
    from .craftswitcher import CraftSwitcher

log = getLogger(__name__)
NODE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
POWER_ACTIONS = ("start", "stop", "restart")


class NodeServer(BaseModel):
    id: str
    name: str
    state: str
    loaded: bool


class ConsoleInput(BaseModel):
    data: str


@dataclass
class NodeConnection:
    socket: WebSocket
    requests: dict[str, asyncio.Future] = field(default_factory=dict)
    servers: list[NodeServer] = field(default_factory=list)

    async def execute(self, server_id: str, action: str, data: str | None = None):
        request_id = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.requests[request_id] = future
        try:
            await self.socket.send_json(dict(type="command", id=request_id, server=server_id, action=action, data=data))
            response = await asyncio.wait_for(future, 30)
        except asyncio.TimeoutError as exc:
            raise HTTPException(504, "Node operation timed out") from exc
        except (OSError, RuntimeError, WebSocketDisconnect) as exc:
            raise HTTPException(503, "Node disconnected") from exc
        finally:
            self.requests.pop(request_id, None)

        if response is None:
            raise HTTPException(503, "Node disconnected")
        if response.get("ok") is not True:
            raise HTTPException(409, "The node could not perform this operation")


class CentralPanel:
    def __init__(self, config: "PanelConfig"):
        self.config = config
        self.connections: dict[str, NodeConnection] = {}
        self.inventory: dict[str, list[NodeServer]] = {}
        self.consoles: dict[tuple[str, str], set[asyncio.Queue]] = {}
        self.router = APIRouter(prefix="/api/panel")
        self.router.add_api_route("/nodes", self.nodes, dependencies=[Depends(get_authorized_user)])
        self.router.add_api_route(
            "/nodes/{node_id}/servers/{server_id}/power/{action}", self.power, methods=["POST"],
            dependencies=[Depends(get_authorized_user)],
        )
        self.router.add_api_websocket_route("/daemon", self.connect_daemon)
        self.router.add_api_websocket_route(
            "/nodes/{node_id}/servers/{server_id}/console", self.console,
            dependencies=[Depends(get_authorized_user_ws)],
        )

    def allows_origin(self, request: Request | WebSocket):
        origin = request.headers.get("origin")
        scheme = "https" if request.url.scheme in ("https", "wss") else "http"
        same_origin = f"{scheme}://{request.url.netloc}"
        return not origin or origin in (same_origin, self.config.client_origin)

    async def nodes(self):
        return [
            dict(id=node_id, online=node_id in self.connections, servers=self.inventory.get(node_id, []))
            for node_id in self.config.nodes
        ]

    def get_connection(self, node_id: str, server_id: str):
        connection = self.connections.get(node_id)
        if connection is None:
            raise HTTPException(503, "Node is offline")
        if not any(server.id == server_id and server.loaded for server in connection.servers):
            raise HTTPException(404, "Server is unavailable")
        return connection

    async def power(self, request: Request, node_id: str, server_id: str, action: str):
        if not self.allows_origin(request):
            raise HTTPException(403, "Client origin is not allowed")
        if action not in POWER_ACTIONS:
            raise HTTPException(404, "Unknown power operation")
        await self.get_connection(node_id, server_id).execute(server_id, action)
        return dict(result=True)

    def publish_console(self, key: tuple[str, str], message: dict):
        for queue in self.consoles.get(key, ()):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(message)

    async def connect_daemon(self, socket: WebSocket):
        node_id = socket.headers.get("x-swi-node", "")
        token = self.config.nodes.get(node_id, "")
        supplied = socket.headers.get("authorization", "")
        if (not NODE_ID.fullmatch(node_id) or not token.strip()
                or not compare_digest(supplied.encode(), f"Bearer {token}".encode())
                or node_id in self.connections):
            await socket.close(code=1008)
            return

        connection = NodeConnection(socket)
        self.connections[node_id] = connection
        try:
            await socket.accept()
            async for message in socket.iter_json():
                if not isinstance(message, dict):
                    break
                message_type = message.get("type")
                if message_type == "inventory":
                    servers = [NodeServer.model_validate(server) for server in message["servers"]]
                    connection.servers = servers
                    self.inventory[node_id] = servers
                elif message_type == "result":
                    future = connection.requests.get(message.get("id"))
                    if future and not future.done():
                        future.set_result(message)
                elif message_type == "output":
                    server_id, data = message.get("server"), message.get("data")
                    if isinstance(server_id, str) and isinstance(data, str):
                        self.publish_console((node_id, server_id), dict(type="output", data=data))
        except (WebSocketDisconnect, ValueError, TypeError, KeyError):
            pass
        finally:
            with suppress(OSError, RuntimeError, WebSocketDisconnect):
                await socket.close()
            del self.connections[node_id]
            for future in connection.requests.values():
                if not future.done():
                    future.set_result(None)
            for key in self.consoles:
                if key[0] == node_id:
                    self.publish_console(key, dict(type="offline"))

    async def console(self, socket: WebSocket, node_id: str, server_id: str):
        if not self.allows_origin(socket):
            await socket.close(code=1008)
            return
        try:
            connection = self.get_connection(node_id, server_id)
        except HTTPException:
            await socket.close(code=1008)
            return

        key = (node_id, server_id)
        queue = asyncio.Queue(maxsize=128)
        await socket.accept()
        self.consoles.setdefault(key, set()).add(queue)
        if self.connections.get(node_id) is not connection:
            queue.put_nowait(dict(type="offline"))

        async def send_output():
            while True:
                message = await queue.get()
                await socket.send_json(message)
                if message["type"] == "offline":
                    await socket.close(code=1012)
                    return

        async def receive_input():
            async for message in socket.iter_json():
                try:
                    console_input = ConsoleInput.model_validate(message)
                    if len(console_input.data) > 4096:
                        raise HTTPException(400, "Console input is too long")
                    await self.get_connection(node_id, server_id).execute(server_id, "console", console_input.data)
                except (HTTPException, ValidationError):
                    if not queue.full():
                        queue.put_nowait(dict(type="error", data="コンソール入力を送信できませんでした"))

        tasks = [asyncio.create_task(send_output()), asyncio.create_task(receive_input())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            listeners = self.consoles[key]
            listeners.remove(queue)
            if not listeners:
                del self.consoles[key]

    async def close(self):
        for connection in list(self.connections.values()):
            with suppress(OSError, RuntimeError, WebSocketDisconnect):
                await connection.socket.close(code=1012)


class Daemon:
    def __init__(self, switcher: "CraftSwitcher"):
        self.switcher = switcher
        self.config = switcher.config.panel
        self.output: asyncio.Queue | None = None
        self.task: asyncio.Task | None = None
        self.operations: dict[str, asyncio.Task] = {}

    def start(self):
        try:
            url = urlsplit(self.config.daemon_url)
        except ValueError:
            log.error("Invalid SWI2 daemon URL")
            return
        secure = url.scheme == "wss" or (url.scheme == "ws" and url.hostname in ("localhost", "127.0.0.1", "::1"))
        if (not secure or not url.hostname or url.username is not None or url.fragment
                or not NODE_ID.fullmatch(self.config.daemon_node) or not self.config.daemon_token.strip()):
            log.error("SWI2 daemon requires a WSS endpoint, a node ID and a node token")
            return
        self.task = asyncio.create_task(self.run())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        for task in list(self.operations.values()):
            task.cancel()
        await asyncio.gather(*self.operations.values(), return_exceptions=True)

    def publish_output(self, server_id: str, data: str):
        if self.output is not None:
            if self.output.full():
                self.output.get_nowait()
            self.output.put_nowait(dict(type="output", server=server_id, data=data))

    def inventory(self):
        return [
            NodeServer(
                id=server_id,
                name=(server.config.name or server_id) if server else server_id,
                state=server.state.value if server else "unknown",
                loaded=server is not None,
            ).model_dump()
            for server_id, server in self.switcher.servers.items()
        ]

    async def send_events(self, socket: aiohttp.ClientWebSocketResponse):
        while True:
            await socket.send_json(dict(type="inventory", servers=self.inventory()))
            deadline = asyncio.get_running_loop().time() + 2
            while (remaining := deadline - asyncio.get_running_loop().time()) > 0:
                try:
                    message = await asyncio.wait_for(self.output.get(), remaining)
                except asyncio.TimeoutError:
                    break
                await socket.send_json(message)

    async def run(self):
        headers = {"X-SWI-Node": self.config.daemon_node, "Authorization": f"Bearer {self.config.daemon_token}"}
        trace = aiohttp.TraceConfig()

        async def reject_redirect(_session, _context, _params):
            raise aiohttp.ClientConnectionError("Daemon endpoint redirected")

        trace.on_request_redirect.append(reject_redirect)
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout, trace_configs=[trace]) as session:
            while True:
                try:
                    async with session.ws_connect(self.config.daemon_url, headers=headers, heartbeat=20) as socket:
                        self.output = asyncio.Queue(maxsize=256)
                        tasks = [asyncio.create_task(self.send_events(socket)), asyncio.create_task(self.receive(socket))]
                        try:
                            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        finally:
                            for task in tasks:
                                task.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                            self.output = None
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    log.warning("SWI2 daemon connection failed (%s); retrying", type(exc).__name__)
                await asyncio.sleep(5)

    async def receive(self, socket: aiohttp.ClientWebSocketResponse):
        async for message in socket:
            if message.type != aiohttp.WSMsgType.TEXT:
                break
            command = json.loads(message.data)
            if not isinstance(command, dict) or command.get("type") != "command":
                continue
            server_id = command.get("server")
            if not isinstance(server_id, str):
                continue
            if server_id in self.operations:
                await socket.send_json(dict(type="result", id=command.get("id"), ok=False))
                continue
            self.operations[server_id] = asyncio.create_task(self.execute(socket, server_id, command))

    async def execute(self, socket: aiohttp.ClientWebSocketResponse, server_id: str, command: dict):
        try:
            success = False
            server = self.switcher.servers.get(server_id)
            action = command.get("action")
            if server and action in POWER_ACTIONS:
                await getattr(server, action)()
                success = True
            elif server and action == "console" and server.state.is_running and server.wrapper:
                data = command.get("data")
                if isinstance(data, str) and len(data) <= 4096:
                    server.wrapper.write(data)
                    success = True
        except Exception:
            log.exception("SWI2 daemon could not perform a server operation")
        finally:
            self.operations.pop(server_id, None)
        if not socket.closed:
            with suppress(aiohttp.ClientError, OSError, RuntimeError):
                await socket.send_json(dict(type="result", id=command.get("id"), ok=success))
