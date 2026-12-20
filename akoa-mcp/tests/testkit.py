import socket
import threading
import time
import json
from contextlib import asynccontextmanager

import httpx

from akoa_mcp.client import AkoaApi
from akoa_mcp.config import Config
from akoa_mcp.server import build_server


class RecordingTransport(httpx.AsyncBaseTransport):
    """Wraps a real transport and remembers every request that left the MCP server."""

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None):
        self.inner = inner or httpx.AsyncHTTPTransport()
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request):
        self.requests.append(request)
        return await self.inner.handle_async_request(request)


@asynccontextmanager
async def session(url: str, token: str | None, **cfg):
    """An in-memory MCP client connected to a server that calls the backend at `url` as `token`."""
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    config = Config(api_url=url, api_token=token, **cfg)
    rec = RecordingTransport()
    server = build_server(AkoaApi(config, transport=rec), config)
    async with connect(server._mcp_server) as client:
        client.recorded = rec.requests
        client.server = server
        yield client


def payload(result) -> dict:
    """The tool's JSON result (structured content if present, else the text block)."""
    if result.structuredContent is not None:
        sc = result.structuredContent
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    return json.loads(result.content[0].text)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Running:
    """A uvicorn server in a background thread."""

    def __init__(self, app, port: int):
        import uvicorn

        self.port = port
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 15
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=10)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


