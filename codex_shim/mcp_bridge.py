"""MCP tool-flattening bridge.

Spawns registered MCP servers, enumerates their tools via JSON-RPC,
and exposes them as injectable function schemas for the Responses API proxy.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class McpTool:
    """A single tool exposed by an MCP server."""
    name: str
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any] = field(default_factory=dict)
    server_name: str = ""

    def to_function_schema(self) -> dict[str, Any]:
        """Convert to OpenAI Responses API function tool format."""
        return {
            "type": "function",
            "function": {
                "name": f"mcp__{self.server_name}__{self.name}" if self.server_name else self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


@dataclass
class McpServerHandle:
    """A running MCP server process with stdio transport."""
    name: str
    process: asyncio.subprocess.Process
    _id_counter: int = 0
    _pending: dict[int, asyncio.Future] = field(default_factory=dict)
    _reader_task: asyncio.Task | None = None
    tools: list[McpTool] = field(default_factory=list)

    def _next_id(self) -> int:
        self._id_counter += 1
        return self._id_counter

    async def start_reader(self) -> None:
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        assert self.process.stdout is not None
        while True:
            line = await self.process.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            msg_id = msg.get("id")
            if msg_id is not None and msg_id in self._pending:
                self._pending[msg_id].set_result(msg)

    async def send_request(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        assert self.process.stdin is not None
        req_id = self._next_id()
        request = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params or {},
        }
        fut: asyncio.Future[dict] = asyncio.get_event_loop().create_future()
        self._pending[req_id] = fut
        data = json.dumps(request) + "\n"
        self.process.stdin.write(data.encode())
        await self.process.stdin.drain()
        try:
            result = await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(req_id, None)
        return result

    async def initialize(self) -> dict:
        resp = await self.send_request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "clientInfo": {"name": "codex-shim-bridge", "version": "1.0"},
        })
        # Send initialized notification
        notif = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        assert self.process.stdin is not None
        self.process.stdin.write((json.dumps(notif) + "\n").encode())
        await self.process.stdin.drain()
        return resp

    async def list_tools(self) -> list[McpTool]:
        resp = await self.send_request("tools/list", {})
        result = resp.get("result", {})
        tools = []
        for t in result.get("tools", []):
            tools.append(McpTool(
                name=t["name"],
                description=t.get("description", ""),
                input_schema=t.get("inputSchema", {}),
                annotations=t.get("annotations", {}),
                server_name=self.name,
            ))
        self.tools = tools
        return tools

    async def call_tool(self, tool_name: str, arguments: dict[str, Any], timeout: float = 60.0) -> dict:
        resp = await self.send_request("tools/call", {
            "name": tool_name,
            "arguments": arguments,
        }, timeout=timeout)
        return resp.get("result", {})

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
        if self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), timeout=5)
            except asyncio.TimeoutError:
                self.process.kill()


# Default MCP server configs matching what Codex registers
_DEFAULT_MCP_SERVERS: dict[str, dict[str, Any]] = {
    "computer-use": {
        "command": str(Path.home() / ".codex/plugins/cache/openai-bundled/computer-use/1.0.799"
                       / "Codex Computer Use.app/Contents/SharedSupport"
                       / "SkyComputerUseClient.app/Contents/MacOS/SkyComputerUseClient"),
        "args": ["mcp"],
        "cwd": str(Path.home() / ".codex/plugins/cache/openai-bundled/computer-use/1.0.799"),
    },
}


def discover_mcp_servers() -> dict[str, dict[str, Any]]:
    """Discover MCP servers from Codex config and plugin cache.
    
    Only includes servers that can work standalone (without Codex turn context).
    node_repl is excluded because the Chrome/Browser skill requires Codex's
    managed session_id/turn_id metadata that only the app-server's native pipe
    provides. The `js` tool calls go through Codex's built-in node_repl instead.
    """
    servers: dict[str, dict[str, Any]] = {}

    # Read from ~/.codex/config.toml if available
    config_path = Path.home() / ".codex" / "config.toml"
    if config_path.exists():
        import tomllib
        try:
            with config_path.open("rb") as f:
                config = tomllib.load(f)
            mcp_servers = config.get("mcp_servers", {})
            for name, server_config in mcp_servers.items():
                # Skip node_repl — it requires Codex turn metadata (session_id,
                # turn_id) injected via the app-server's native pipe. Our proxy
                # can't provide this context, so js/browser calls must go through
                # Codex's built-in node_repl instead.
                if name == "node_repl":
                    continue
                cmd = server_config.get("command", "")
                if not cmd:
                    continue
                # Check if the binary exists (for absolute paths)
                if cmd.startswith("/") and not Path(cmd).exists():
                    continue
                servers[name] = {
                    "command": cmd,
                    "args": server_config.get("args", []),
                    "cwd": server_config.get("cwd", None),
                    "env": server_config.get("env", {}),
                }
        except Exception:
            pass

    # Fallback: use bundled plugin cache for computer-use
    if "computer-use" not in servers:
        cua_binary = Path(_DEFAULT_MCP_SERVERS["computer-use"]["command"])
        if cua_binary.exists():
            servers["computer-use"] = _DEFAULT_MCP_SERVERS["computer-use"]

    return servers


async def spawn_mcp_server(name: str, config: dict[str, Any]) -> McpServerHandle:
    """Spawn an MCP server process and perform the initialize handshake."""
    cmd = config["command"]
    args = config.get("args", [])
    cwd = config.get("cwd", None)
    env = config.get("env", None)

    import os
    proc_env = os.environ.copy()
    if env:
        proc_env.update(env)

    process = await asyncio.create_subprocess_exec(
        cmd, *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=proc_env,
    )

    handle = McpServerHandle(name=name, process=process)
    await handle.start_reader()
    await handle.initialize()
    await handle.list_tools()
    return handle


class McpBridge:
    """Manages multiple MCP servers and provides tool lookup/invocation."""

    def __init__(self) -> None:
        self.servers: dict[str, McpServerHandle] = {}
        self._all_tools: dict[str, tuple[McpServerHandle, McpTool]] = {}

    async def start(self, server_configs: dict[str, dict[str, Any]] | None = None) -> None:
        """Start all configured MCP servers."""
        if server_configs is None:
            server_configs = discover_mcp_servers()

        for name, config in server_configs.items():
            try:
                handle = await spawn_mcp_server(name, config)
                self.servers[name] = handle
                for tool in handle.tools:
                    qualified_name = f"mcp__{name}__{tool.name}"
                    self._all_tools[qualified_name] = (handle, tool)
                    # Also register by raw name for simpler invocation
                    self._all_tools[tool.name] = (handle, tool)
                print(f"[mcp-bridge] {name}: {len(handle.tools)} tools loaded", file=sys.stderr)
            except Exception as exc:
                print(f"[mcp-bridge] Failed to start {name}: {exc}", file=sys.stderr)

    def get_function_schemas(self) -> list[dict[str, Any]]:
        """Get all MCP tools as OpenAI Responses API function tool schemas."""
        schemas = []
        seen = set()
        for handle in self.servers.values():
            for tool in handle.tools:
                if tool.name in seen:
                    continue
                seen.add(tool.name)
                # Responses API flat format (NOT the nested Chat Completions format)
                schemas.append({
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.input_schema,
                })
        return schemas

    def get_tool_names(self) -> set[str]:
        """Get all registered tool names (for intercepting function calls)."""
        return set(self._all_tools.keys())

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call an MCP tool by name and return the result."""
        entry = self._all_tools.get(name)
        if entry is None:
            return {"error": f"Unknown MCP tool: {name}"}
        handle, tool = entry
        try:
            result = await handle.call_tool(tool.name, arguments, timeout=60.0)
            return result
        except asyncio.TimeoutError:
            return {"error": f"MCP tool {name} timed out"}
        except Exception as exc:
            return {"error": f"MCP tool {name} failed: {exc}"}

    async def stop(self) -> None:
        """Stop all MCP servers."""
        for handle in self.servers.values():
            await handle.close()
        self.servers.clear()
        self._all_tools.clear()
