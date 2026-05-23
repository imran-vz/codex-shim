"""Tool-flattening proxy for the Codex ↔ VibeProxy bridge.

Sits between Codex app-server and VibeProxy. Intercepts Responses API
requests to:
1. Inject MCP tool schemas (Computer Use, etc.) as function tools
2. Intercept function_call responses targeting MCP tools
3. Route them to the actual MCP servers via stdio JSON-RPC
4. Return results in Responses API format

Usage:
    codex-shim proxy [--port 8320] [--upstream http://127.0.0.1:8317]
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from typing import Any

from aiohttp import web, ClientSession, ClientTimeout

from .mcp_bridge import McpBridge


class ToolFlatteningProxy:
    """HTTP proxy that injects MCP tools and handles tool call routing."""

    def __init__(
        self,
        upstream_url: str = "http://127.0.0.1:8317",
        listen_port: int = 8320,
        listen_host: str = "127.0.0.1",
    ):
        self.upstream_url = upstream_url.rstrip("/")
        self.listen_port = listen_port
        self.listen_host = listen_host
        self.bridge = McpBridge()
        self._session: ClientSession | None = None
        self._app: web.Application | None = None

    async def start(self) -> None:
        """Start MCP bridge and HTTP server."""
        await self.bridge.start()
        tools = self.bridge.get_function_schemas()
        print(f"[proxy] MCP bridge ready: {len(tools)} tools available", file=sys.stderr)
        for t in tools:
            print(f"  • {t['name']}", file=sys.stderr)

        self._session = ClientSession(timeout=ClientTimeout(total=600))
        self._app = web.Application()
        self._app.router.add_route("*", "/{path:.*}", self._handle_request)

    async def run(self) -> None:
        """Run the proxy server (blocking)."""
        await self.start()
        runner = web.AppRunner(self._app)
        await runner.setup()
        site = web.TCPSite(runner, self.listen_host, self.listen_port)
        await site.start()
        print(
            f"[proxy] Listening on http://{self.listen_host}:{self.listen_port}",
            file=sys.stderr,
        )
        print(
            f"[proxy] Forwarding to {self.upstream_url}",
            file=sys.stderr,
        )
        print(
            f"[proxy] Set model_providers.vibeproxy_shim.base_url = "
            f"\"http://{self.listen_host}:{self.listen_port}/v1\"",
            file=sys.stderr,
        )

        # Keep running
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        finally:
            await self.stop()
            await runner.cleanup()

    async def stop(self) -> None:
        """Clean up resources."""
        await self.bridge.stop()
        if self._session:
            await self._session.close()

    async def _handle_request(self, request: web.Request) -> web.Response:
        """Route all requests, intercepting /v1/responses for tool injection."""
        path = "/" + request.match_info["path"]

        # Only intercept POST /v1/responses (the Responses API)
        if request.method == "POST" and path == "/v1/responses":
            return await self._handle_responses(request)

        # Pass everything else through
        return await self._proxy_pass(request, path)

    async def _handle_responses(self, request: web.Request) -> web.Response:
        """Handle /v1/responses: inject tools, proxy, intercept MCP calls."""
        body = await request.read()
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return await self._forward_raw(request, "/v1/responses", body)

        # Inject MCP tool schemas into the tools array
        mcp_tools = self.bridge.get_function_schemas()
        existing_tools = data.get("tools", [])
        mcp_tool_names = {t["name"] for t in mcp_tools}

        # Don't double-inject (check both flat and nested formats)
        existing_names = set()
        for t in existing_tools:
            if t.get("type") == "function":
                # Flat format: {type, name, ...}
                if "name" in t:
                    existing_names.add(t["name"])
                # Nested format: {type, function: {name, ...}}
                elif "function" in t:
                    existing_names.add(t["function"].get("name", ""))
        new_tools = [t for t in mcp_tools if t["name"] not in existing_names]
        data["tools"] = existing_tools + new_tools

        # Add instructions about available MCP tools
        if mcp_tools:
            tool_list_str = ", ".join(sorted(mcp_tool_names))
            mcp_instructions = (
                f"\n\nYou have access to Computer Use tools for controlling Mac apps: "
                f"{tool_list_str}. "
                f"Call get_app_state first to see the current state before interacting. "
                f"These are regular function tools you can call directly."
            )
            if "instructions" in data and data["instructions"]:
                data["instructions"] += mcp_instructions
            elif "instructions" not in data:
                data["instructions"] = mcp_instructions.strip()

        is_streaming = data.get("stream", False)
        modified_body = json.dumps(data).encode()

        # Forward to upstream
        resp = await self._forward_raw(
            request, "/v1/responses", modified_body, stream=is_streaming
        )

        # For non-streaming responses, check if any function calls target MCP tools
        if not is_streaming and resp.status == 200:
            resp_body = resp.body
            if resp_body:
                return await self._process_response(
                    request, data, json.loads(resp_body), mcp_tool_names
                )

        return resp

    async def _process_response(
        self,
        request: web.Request,
        original_request: dict,
        response: dict,
        mcp_tool_names: set[str],
    ) -> web.Response:
        """Check response for MCP tool calls, execute them, and continue the loop."""
        output = response.get("output", [])
        mcp_calls = []
        other_items = []

        for item in output:
            if item.get("type") == "function_call" and item.get("name") in mcp_tool_names:
                mcp_calls.append(item)
            else:
                other_items.append(item)

        if not mcp_calls:
            # No MCP calls — return response as-is
            return web.json_response(response)

        # Execute MCP tool calls
        tool_outputs = []
        for call in mcp_calls:
            tool_name = call["name"]
            call_id = call.get("call_id", "")
            try:
                arguments = json.loads(call.get("arguments", "{}"))
            except json.JSONDecodeError:
                arguments = {}

            print(f"[proxy] MCP call: {tool_name}({json.dumps(arguments)[:200]})", file=sys.stderr)
            result = await self.bridge.call_tool(tool_name, arguments)

            # Format result content
            content = result.get("content", [])
            output_text = ""
            for c in content:
                if c.get("type") == "text":
                    output_text += c.get("text", "")
                elif c.get("type") == "image":
                    output_text += "[image returned]"

            if not output_text and not content:
                output_text = json.dumps(result)

            tool_outputs.append({
                "type": "function_call_output",
                "call_id": call_id,
                "output": output_text,
            })

        # Build continuation: manually chain the conversation
        # (VibeProxy doesn't support previous_response_id)
        continuation = {
            "model": original_request.get("model"),
            "tools": original_request.get("tools", []),
            "stream": original_request.get("stream", False),
        }
        if original_request.get("instructions"):
            continuation["instructions"] = original_request["instructions"]
        if original_request.get("max_output_tokens"):
            continuation["max_output_tokens"] = original_request["max_output_tokens"]

        # Build full input chain: original input + assistant output + tool results
        prev_input = list(original_request.get("input", []))
        prev_input.extend(output)  # The assistant's response items (including function_calls)
        prev_input.extend(tool_outputs)
        continuation["input"] = prev_input

        # Remove None values
        continuation = {k: v for k, v in continuation.items() if v is not None}

        # Forward continuation to upstream
        cont_body = json.dumps(continuation).encode()
        headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in ("host", "content-length", "transfer-encoding")
        }

        async with self._session.post(
            f"{self.upstream_url}/v1/responses",
            data=cont_body,
            headers=headers,
        ) as upstream_resp:
            resp_data = await upstream_resp.read()

            # Check if the continuation also has MCP calls (recursive)
            if upstream_resp.status == 200:
                try:
                    cont_response = json.loads(resp_data)
                    return await self._process_response(
                        request, continuation, cont_response, mcp_tool_names
                    )
                except json.JSONDecodeError:
                    pass

            return web.Response(
                status=upstream_resp.status,
                body=resp_data,
                content_type=upstream_resp.content_type,
            )

    async def _forward_raw(
        self,
        request: web.Request,
        path: str,
        body: bytes | None = None,
        stream: bool = False,
    ) -> web.Response:
        """Forward a request to upstream and return the response."""
        url = f"{self.upstream_url}{path}"
        headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in ("host", "content-length", "transfer-encoding")
        }

        if body is None:
            body = await request.read()

        async with self._session.request(
            method=request.method,
            url=url,
            data=body if request.method in ("POST", "PUT", "PATCH") else None,
            headers=headers,
            allow_redirects=False,
        ) as upstream_resp:
            resp_body = await upstream_resp.read()
            response_headers = {
                k: v for k, v in upstream_resp.headers.items()
                if k.lower() not in ("transfer-encoding", "content-encoding", "content-length")
            }
            return web.Response(
                status=upstream_resp.status,
                body=resp_body,
                headers=response_headers,
            )

    async def _proxy_pass(self, request: web.Request, path: str) -> web.Response:
        """Simple pass-through proxy for non-responses endpoints."""
        return await self._forward_raw(request, path)


async def run_proxy(
    upstream_url: str = "http://127.0.0.1:8317",
    port: int = 8320,
    host: str = "127.0.0.1",
) -> None:
    """Entry point for the proxy server."""
    proxy = ToolFlatteningProxy(
        upstream_url=upstream_url,
        listen_port=port,
        listen_host=host,
    )
    await proxy.run()
