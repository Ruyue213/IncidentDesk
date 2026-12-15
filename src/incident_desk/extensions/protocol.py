"""Optional MCP SDK adapter. Both sides use stdio, with no network listener."""

import asyncio
import json
import sys

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .bridge import MAX_RESULT_BYTES, BridgeError, Options, Workspace

SERVER_NAME = "incidentdesk-local"


async def serve(options: Options) -> None:
    workspace = Workspace(options)
    server = Server(SERVER_NAME)
    permits = asyncio.Semaphore(2)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=name,
                description=handler.__doc__,
                inputSchema=schema.model_json_schema(),
                annotations=types.ToolAnnotations(
                    readOnlyHint=name != "diagnose",
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=name == "diagnose",
                ),
            )
            for name, (schema, handler) in workspace.tools.items()
        ]

    # Validate in Workspace, where the error never echoes input values to the caller.
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict) -> dict:
        if permits.locked():
            raise BridgeError("Busy. Retry later.")
        async with permits:
            return await workspace.call(name, arguments)

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def launch_params(options: Options) -> StdioServerParameters:
    # No shell, custom binaries, inherited Python import path or local provider secrets.
    args = ["-I", "-m", "incident_desk.extensions", "serve"]
    for field, value in options.model_dump(mode="json", exclude_none=True).items():
        args.extend(["--" + field.replace("_", "-"), str(value)])
    return StdioServerParameters(command=sys.executable, args=args, env={})


async def call(options: Options, name: str, arguments: dict) -> dict:
    """Discover the local server's tools and invoke one allowlisted operation."""
    tools = Workspace(options).tools
    if name not in tools:
        raise BridgeError("Tool not enabled")
    tools[name][0].model_validate(arguments)
    async with (
        asyncio.timeout(18),
        stdio_client(launch_params(options)) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        handshake = await session.initialize()
        if handshake.serverInfo.name != SERVER_NAME:
            raise BridgeError("Unexpected MCP peer")
        offered = {tool.name: tool for tool in (await session.list_tools()).tools}
        if set(offered) != set(tools) or not offered[name].annotations:
            raise BridgeError("Unexpected tool catalog")
        if offered[name].annotations.readOnlyHint is not (name != "diagnose"):
            raise BridgeError("Unexpected tool permissions")
        result = await session.call_tool(name, arguments)
    if result.isError or result.structuredContent is None:
        raise BridgeError("MCP tool declined the request")
    if len(json.dumps(result.structuredContent, allow_nan=False).encode()) > MAX_RESULT_BYTES:
        raise BridgeError("MCP result exceeds the size limit")
    return result.structuredContent
