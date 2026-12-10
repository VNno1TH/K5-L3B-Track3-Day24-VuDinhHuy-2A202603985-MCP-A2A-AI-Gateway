"""Minimal MCP Apps host for the demo (not the ext-apps basic-host).

Serves host.html, which embeds the `ui://case-review/review.html` resource in a sandboxed iframe
and speaks the View<->Host JSON-RPC over postMessage. Tool calls from the iframe are forwarded to a
real `case-review` server through an in-process MCP client.

Run: python -m advanced.case_review.host_demo [--port 8004]
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from .server import UI_URI, create_server

HOST_HTML = Path(__file__).with_name("host.html")


def create_app(root: Path | None = None) -> Starlette:
    server = create_server(root)

    async def index(_: Request) -> Response:
        return FileResponse(HOST_HTML)

    async def resource(_: Request) -> Response:
        async with Client(server) as client:
            content = (await client.read_resource(UI_URI)).contents[0]
        return JSONResponse({"mimeType": content.mime_type, "text": content.text})

    async def call(request: Request) -> Response:
        body: dict[str, Any] = await request.json()
        async with Client(server) as client:
            result = await client.call_tool(str(body["name"]), body.get("arguments", {}))
        return JSONResponse(
            {
                "isError": bool(result.is_error),
                "content": [c.model_dump() for c in result.content],
                "structuredContent": result.structured_content,
            }
        )

    async def cases(_: Request) -> Response:
        async with Client(server) as client:
            listed = await client.call_tool("list_cases", {})
        return JSONResponse(listed.structured_content)

    return Starlette(
        routes=[
            Route("/", index),
            Route("/resource", resource),
            Route("/cases", cases),
            Route("/call", call, methods=["POST"]),
        ]
    )


if __name__ == "__main__":
    import uvicorn

    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8004
    uvicorn.run(create_app(), host="127.0.0.1", port=port)
