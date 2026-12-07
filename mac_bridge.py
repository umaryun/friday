"""Server side of the link to the Mac. The Mac agent dials in over a WebSocket, so the Mac
needs no public address. While it is connected, its tools are offered to the model."""
import asyncio
import json
import uuid

from fastapi import WebSocket

import cloud_tools



class MacBridge:
    def __init__(self):
        self.ws: WebSocket | None = None
        self.tools: list[dict] = []
        self.pending: dict[str, asyncio.Future] = {}

    @property
    def online(self) -> bool:
        return self.ws is not None

    def has(self, name: str) -> bool:
        return self.online and any(t["name"] == name for t in self.tools)

    async def serve(self, ws: WebSocket):
        """Run for as long as the Mac stays connected."""
        hello = await ws.receive_json()
        self.ws, self.tools = ws, hello.get("tools", [])
        print(f"Mac connected with {len(self.tools)} tools")
        try:
            while True:
                msg = await ws.receive_json()
                if msg.get("type") == "result" and msg["id"] in self.pending:
                    self.pending.pop(msg["id"]).set_result(msg)
                elif msg.get("type") == "notify":
                    await asyncio.to_thread(cloud_tools.notify, msg["message"], msg.get("title", "Jarvis"))
        finally:
            if self.ws is ws:
                self.ws, self.tools = None, []
            for fut in self.pending.values():
                fut.set_result({"result": "The Mac disconnected before finishing.", "is_error": True})
            self.pending.clear()
            print("Mac disconnected")

    async def call(self, name: str, args: dict, timeout: float = 90) -> str:
        if not self.online:
            return "The Mac is offline (closed or asleep), so this can't be done right now."
        call_id = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        self.pending[call_id] = fut
        await self.ws.send_text(json.dumps({"type": "call", "id": call_id, "tool": name, "args": args}))
        try:
            msg = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self.pending.pop(call_id, None)
            return "The Mac took too long to answer."
        return str(msg.get("result"))


mac = MacBridge()
