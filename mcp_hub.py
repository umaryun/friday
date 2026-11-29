"""Connects Friday to MCP servers listed in mcp_servers.json and offers their tools to the model.

Each entry is either a hosted server ("url" + "headers") or a local one ("command" + "args" + "env").
${VAR} in any value is replaced from .env; a server whose variables are empty is skipped, so you can
list servers before you have their tokens.

Per-server options:
  "read_only": true      only offer tools the server marks as read-only...
  "allow_writes": [...]  ...plus these named write tools
  "exclude": [...]       never offer these tools
  "max_result_chars"     trim long results (keeps the free Gemini tier happy), default 6000
"""
import asyncio
import json
import os
import re

import httpx2
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

import config

CONFIG_FILE = config.ROOT / "mcp_servers.json"
_VAR = re.compile(r"\$\{(\w+)\}")


def _expand(value):
    """Fill ${VAR} from the environment. Returns None if any variable is missing."""
    if isinstance(value, str):
        missing = [v for v in _VAR.findall(value) if not os.getenv(v)]
        return None if missing else _VAR.sub(lambda m: os.environ[m.group(1)], value)
    if isinstance(value, list):
        items = [_expand(v) for v in value]
        return None if any(i is None for i in items) else items
    if isinstance(value, dict):
        items = {k: _expand(v) for k, v in value.items()}
        return None if any(i is None for i in items.values()) else items
    return value


def _clean_schema(schema: dict | None) -> dict:
    schema = dict(schema or {"type": "object", "properties": {}})
    schema.pop("$schema", None)
    return schema


class Server:
    def __init__(self, name: str, spec: dict):
        self.name, self.spec = name, spec
        self.session: ClientSession | None = None
        self.tools: list[dict] = []  # same shape as cloud_tools: name, description, parameters
        self.remote_names: dict[str, str] = {}  # our tool name -> the server's tool name
        self.stop = asyncio.Event()

    def _wanted(self, tool) -> bool:
        if tool.name in self.spec.get("exclude", []):
            return False
        if self.spec.get("read_only"):
            read_only = bool(tool.annotations and tool.annotations.read_only_hint)
            return read_only or tool.name in self.spec.get("allow_writes", [])
        return True

    async def run(self):
        """Keep a connection open, reconnecting with backoff if it drops."""
        delay = 2
        while not self.stop.is_set():
            try:
                await self._connect_once()
                delay = 2
            except Exception as e:
                print(f"MCP {self.name}: {type(e).__name__}: {str(e)[:150]}")
            self.session, self.tools = None, []
            if self.stop.is_set():
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)

    async def _connect_once(self):
        spec = self.spec
        if "url" in spec:
            http = create_mcp_http_client(headers=spec.get("headers"),
                                          timeout=httpx2.Timeout(30, read=120))
            async with http, streamable_http_client(spec["url"], http_client=http) as streams:
                await self._serve(*streams[:2])
        else:
            params = StdioServerParameters(command=spec["command"], args=spec.get("args", []),
                                           env={**os.environ, **spec.get("env", {})})
            async with stdio_client(params) as streams:
                await self._serve(*streams[:2])

    async def _serve(self, read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = (await session.list_tools()).tools
            wanted = [t for t in listed if self._wanted(t)]
            self.remote_names = {f"{self.name}_{t.name}"[:64]: t.name for t in wanted}
            self.tools = [{"name": f"{self.name}_{t.name}"[:64],
                           "description": (t.description or t.title or t.name)[:1000],
                           "parameters": _clean_schema(t.input_schema)} for t in wanted]
            self.session = session
            print(f"MCP {self.name}: connected, {len(self.tools)} of {len(listed)} tools offered")
            await self.stop.wait()

    async def call(self, tool_name: str, args: dict) -> str:
        if not self.session:
            return f"{self.name} is not connected right now."
        result = await asyncio.wait_for(self.session.call_tool(self.remote_names[tool_name], args), 90)
        parts = [c.text for c in (result.content or []) if getattr(c, "text", None)]
        if not parts and result.structured_content:
            parts = [json.dumps(result.structured_content)]
        text = "\n".join(parts) or "Done (no output)."
        limit = int(self.spec.get("max_result_chars", 6000))
        if len(text) > limit:
            text = text[:limit] + "\n…(trimmed)"
        return ("Error: " + text) if result.is_error else text


class Hub:
    def __init__(self):
        self.servers: list[Server] = []
        self.tasks: list[asyncio.Task] = []

    def start(self):
        try:
            entries = json.loads(CONFIG_FILE.read_text())
        except FileNotFoundError:
            return
        for name, raw in entries.items():
            if name.startswith("_") or raw.get("disabled"):
                continue
            spec = _expand(raw)
            if spec is None:
                print(f"MCP {name}: skipped (its token isn't set in .env yet)")
                continue
            server = Server(name, spec)
            self.servers.append(server)
            self.tasks.append(asyncio.create_task(server.run()))

    async def close(self):
        for s in self.servers:
            s.stop.set()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def tools(self) -> list[dict]:
        return [t for s in self.servers for t in s.tools]

    def connected(self) -> list[str]:
        return [s.name for s in self.servers if s.session]

    def _owner(self, tool_name: str) -> Server | None:
        return next((s for s in self.servers if tool_name in s.remote_names), None)

    def has(self, tool_name: str) -> bool:
        return self._owner(tool_name) is not None

    async def call(self, tool_name: str, args: dict) -> str:
        return await self._owner(tool_name).call(tool_name, args)


hub = Hub()
