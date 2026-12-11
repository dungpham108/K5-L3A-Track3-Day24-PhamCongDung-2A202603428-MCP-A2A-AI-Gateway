"""Minimal MCP Apps host for the demo: renders the review UI in a sandboxed iframe.

The page plays the host side of the protocol (ui/initialize, tool-result, tools/call); this
process holds the MCP client, connected in-process to the case-review server.

    python advanced/case_review/demo_host.py         # http://127.0.0.1:8091
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from mcp import Client
from mcp.server.apps import APP_MIME_TYPE
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from case_review.server import ROOT, build_server  # noqa: E402

MODEL_VISIBILITY = ["model", "app"]  # the spec's default when a tool declares none


def _visibility(tool: Any) -> list[str]:
    return ((tool.meta or {}).get("ui") or {}).get("visibility", MODEL_VISIBILITY)


def build_app(root: Path = ROOT) -> Starlette:
    server = build_server(root)

    async def page(_: Request) -> Response:
        return FileResponse(Path(__file__).with_name("demo_host.html"))

    async def call(request: Request) -> Response:
        """`by` is who asks: the person ("model") or the rendered view ("app")."""
        if not request.headers.get("content-type", "").startswith("application/json"):
            return JSONResponse({"error": "expected application/json"}, status_code=415)
        try:
            body = json.loads(await request.body())
            name, arguments, by = body["name"], body["arguments"], body["by"]
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "expected name, arguments, by"}, status_code=422)
        async with Client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            if name not in tools or by not in _visibility(tools[name]):
                return JSONResponse({"error": f"{name} is not visible to {by}"}, status_code=403)
            result = await client.call_tool(name, arguments)
            reply = {"result": result.model_dump(by_alias=True, mode="json", exclude_none=True)}
            uri = ((tools[name].meta or {}).get("ui") or {}).get("resourceUri")
            if by == "model" and uri:
                content = (await client.read_resource(uri)).contents[0]
                if content.mime_type == APP_MIME_TYPE:
                    reply["html"] = content.text
        return JSONResponse(reply)

    return Starlette(routes=[Route("/", page), Route("/call", call, methods=["POST"])])


def main() -> None:
    import uvicorn

    args = argparse.ArgumentParser(description="Minimal MCP Apps host for case-review")
    args.add_argument("--port", type=int, default=8091)
    options = args.parse_args()
    print(f"Demo host: http://127.0.0.1:{options.port}")
    uvicorn.run(build_app(), host="127.0.0.1", port=options.port, log_level="warning")


if __name__ == "__main__":
    main()
