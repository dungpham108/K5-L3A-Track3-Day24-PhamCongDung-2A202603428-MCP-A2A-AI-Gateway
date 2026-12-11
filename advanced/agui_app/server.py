"""Web app: investigation timeline + chat over AG-UI.

    python advanced/agui_app/server.py               # http://127.0.0.1:8090
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from ag_ui.core import RunAgentInput
from ag_ui.encoder import EventEncoder
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agui_app.agent import InvestigationAgent  # noqa: E402

from student_agent.cases import load_case_set  # noqa: E402
from student_agent.config import Settings  # noqa: E402
from student_agent.contracts import Contracts  # noqa: E402
from student_agent.mcp_gateway import connect_gateway  # noqa: E402
from student_agent.resilience import ResilientGateway  # noqa: E402
from student_agent.trace import TraceWriter  # noqa: E402
from student_agent.workflow import solve_case  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def build_app(agent: InvestigationAgent) -> Starlette:
    encoder = EventEncoder()

    async def page(_: Request) -> Response:
        return FileResponse(Path(__file__).with_name("index.html"))

    async def cases(_: Request) -> Response:
        return JSONResponse(sorted(agent.cases))

    async def run(request: Request) -> Response:
        # JSON only: a form posted from another site cannot start a run.
        if not request.headers.get("content-type", "").startswith("application/json"):
            return JSONResponse({"error": "expected application/json"}, status_code=415)
        try:
            body = RunAgentInput.model_validate(json.loads(await request.body()))
        except (ValidationError, ValueError):
            return JSONResponse({"error": "invalid RunAgentInput"}, status_code=422)

        async def stream() -> AsyncIterator[str]:
            events = agent.run(body)
            try:
                async for event in events:
                    yield encoder.encode(event)
            finally:
                await events.aclose()  # type: ignore[attr-defined]

        return StreamingResponse(stream(), media_type=encoder.get_content_type(),
                                 headers={"Cache-Control": "no-store"})

    return Starlette(routes=[Route("/", page), Route("/api/cases", cases),
                             Route("/agent", run, methods=["POST"])])


def main() -> None:
    import uvicorn

    args = argparse.ArgumentParser(description="AG-UI investigation app")
    args.add_argument("--port", type=int, default=8090)
    options = args.parse_args()
    settings, contracts = Settings.load(ROOT), Contracts(ROOT / "contracts" / "schemas")

    @asynccontextmanager
    async def gateway() -> AsyncIterator[ResilientGateway]:
        async with connect_gateway(settings.mcp_endpoint, settings.team_api_key,
                                   contracts) as raw:
            yield ResilientGateway(raw)

    agent = InvestigationAgent(
        cases=load_case_set(ROOT).cases, solver=solve_case, gateway=gateway, contracts=contracts,
        # Its own file: the trace of the submission is never touched.
        trace=TraceWriter(ROOT / "traces" / "agui-trace.jsonl", contracts))
    print(f"AG-UI app: http://127.0.0.1:{options.port}")
    uvicorn.run(build_app(agent), host="127.0.0.1", port=options.port, log_level="warning")


if __name__ == "__main__":
    main()
