"""Starlette app: POST /agent (AG-UI over SSE), GET /cases, GET / (the two-pane UI).

Run: python -m advanced.agui.app [--port 8003]   (needs `day24 mock-server` running)
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path

from ag_ui.core import RunAgentInput
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import ResilientGateway
from student_agent.workflow import solve_case

from .agent import AguiAgent, AttemptCounter

INDEX = Path(__file__).with_name("index.html")


def create_app(agent: AguiAgent) -> Starlette:
    encoder = EventEncoder()

    async def run_agent(request: Request) -> Response:
        try:
            run_input = RunAgentInput.model_validate(await request.json())
        except Exception:
            return JSONResponse({"error": "invalid RunAgentInput"}, status_code=400)

        async def stream() -> AsyncIterator[str]:
            async for event in agent.run(run_input):
                yield encoder.encode(event)

        return StreamingResponse(stream(), media_type=encoder.get_content_type())

    async def cases(_: Request) -> Response:
        return JSONResponse(
            {"case_ids": sorted(p.stem for p in (agent.root / "inputs").glob("*.json"))}
        )

    async def index(_: Request) -> Response:
        return FileResponse(INDEX)

    return Starlette(
        routes=[
            Route("/", index),
            Route("/cases", cases),
            Route("/agent", run_agent, methods=["POST"]),
        ]
    )


def build_default_app(root: Path | None = None) -> Starlette:
    base = (root or Path.cwd()).resolve()
    settings = Settings.load(base)
    contracts = Contracts(base / "contracts" / "schemas")

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def gateway_factory():  # type: ignore[no-untyped-def]
        async with connect_gateway(settings.mcp_endpoint, settings.team_api_key, contracts) as raw:
            counter = AttemptCounter(raw)
            gateway = ResilientGateway(counter)
            gateway.attempt_counter = counter  # type: ignore[attr-defined]
            yield gateway

    return create_app(AguiAgent(base, solve_case, gateway_factory, contracts=contracts))


if __name__ == "__main__":
    import uvicorn

    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8003
    uvicorn.run(build_default_app(), host="127.0.0.1", port=port)
