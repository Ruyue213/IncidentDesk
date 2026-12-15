"""Optional local MCP peer. Only stateless JSON responses and one numerical field."""

import math

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .bridge import BridgeError, Options


class _BoundTransport(httpx.AsyncHTTPTransport):
    """Enforce the operator-approved endpoint even when SDK redirect rules differ."""

    def __init__(self, port):
        super().__init__(trust_env=False)
        self.url = httpx.URL(f"http://127.0.0.1:{port}/mcp")

    async def handle_async_request(self, request):
        if request.url != self.url or request.method != "POST":
            raise BridgeError("Unexpected MCP endpoint")
        request.headers["accept-encoding"] = "identity"
        response = await super().handle_async_request(request)
        try:
            if (
                response.status_code not in {200, 202}
                or "mcp-session-id" in response.headers
                or response.headers.get("content-encoding", "identity") != "identity"
                or (
                    response.status_code == 200
                    and response.headers.get("content-type", "").split(";")[0] != "application/json"
                )
            ):
                raise BridgeError("Expected a stateless JSON MCP peer")
            raw = bytearray()
            async for block in response.aiter_raw():
                if len(raw) + len(block) > 128 * 1024:
                    raise BridgeError("MCP response exceeds the size limit")
                raw.extend(block)
            # Drop cookies, redirects, session identifiers and other untrusted metadata.
            return httpx.Response(
                response.status_code,
                headers={"Content-Type": "application/json"},
                content=bytes(raw),
            )
        finally:
            await response.aclose()


async def read_observation(options: Options) -> float:
    """The operator must trust the adapter. Annotations alone cannot prove read-only behavior."""
    transport = _BoundTransport(options.peer_port)
    async with (
        httpx.AsyncClient(transport=transport, timeout=4, trust_env=False) as client,
        streamable_http_client(str(transport.url), http_client=client) as (reader, writer, _),
        ClientSession(reader, writer) as peer,
    ):
        await peer.initialize()
        offered = await peer.list_tools()
        matched = [t for t in offered.tools if t.name == options.peer_tool]
        if offered.nextCursor or len(matched) != 1:
            raise BridgeError("MCP tool absent or ambiguous")
        tool = matched[0]
        if (
            not tool.annotations
            or tool.annotations.readOnlyHint is not True
            or tool.annotations.destructiveHint is True
            or tool.inputSchema.get("type") != "object"
            or tool.inputSchema.get("properties")
            or tool.inputSchema.get("required")
        ):
            raise BridgeError("Expected a read-only tool with no parameters")
        response = await peer.call_tool(tool.name, {})
        if response.isError or not response.structuredContent:
            raise BridgeError("MCP peer did not return a structured result")
        value = response.structuredContent.get(options.peer_field)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise BridgeError("Expected a finite numerical observation")
        return value
