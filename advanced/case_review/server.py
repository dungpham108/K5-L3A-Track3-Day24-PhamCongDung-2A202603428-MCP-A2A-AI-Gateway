"""MCP server `case-review`: a person reviews the agents' results in an MCP Apps UI.

Reads outputs/ and traces/ only; the single file it writes is review/flags.jsonl. It never talks
to the Evidence Gateway and never creates or changes an evidence ref.

    python advanced/case_review/server.py            # http://127.0.0.1:3001/mcp
"""

from __future__ import annotations

import argparse
import json
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

ROOT = Path(__file__).resolve().parents[2]
UI_URI = "ui://case-review/review.html"
REASON_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
# Only these trace fields reach the UI (no free-form attributes).
TIMELINE_FIELDS = ("occurred_at", "actor", "event_type", "target", "decision_code", "tool_name",
                   "evidence_refs")


class ReviewStore:
    def __init__(self, root: Path) -> None:
        self.outputs = root / "outputs"
        self.trace = root / "traces" / "trace.jsonl"
        self.flags = root / "review" / "flags.jsonl"
        self._lock = threading.Lock()

    def case_ids(self) -> list[str]:
        return sorted(p.stem for p in self.outputs.glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    def output(self, case_id: str) -> dict[str, Any]:
        # fullmatch first: a value such as "../secrets" must never become a path.
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ToolError("invalid case_id")
        path = self.outputs / f"{case_id}.json"
        if not path.is_file():
            raise ToolError(f"no output for case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    def timeline(self, case_id: str) -> list[dict[str, Any]]:
        if not self.trace.is_file():
            return []
        events = (json.loads(line) for line in
                  self.trace.read_text(encoding="utf-8").splitlines() if line.strip())
        return [{k: e[k] for k in TIMELINE_FIELDS if k in e}
                for e in events if e.get("case_id") == case_id]

    def flagged(self) -> list[dict[str, Any]]:
        if not self.flags.is_file():
            return []
        return [json.loads(line) for line in
                self.flags.read_text(encoding="utf-8").splitlines() if line.strip()]

    def review(self, case_id: str) -> dict[str, Any]:
        output, timeline = self.output(case_id), self.timeline(case_id)
        consumers: dict[str, list[str]] = {}
        for event in timeline:
            if event["event_type"] == "tool_result_consumed":
                for ref in event.get("evidence_refs", []):
                    agents = consumers.setdefault(ref, [])
                    if event["actor"] not in agents:
                        agents.append(event["actor"])
        return {
            "case_id": case_id,
            "assessment": output["assessment"],
            "financial_resolution": output["financial_resolution"],
            "responsible_parties": output["root_cause_analysis"]["responsible_parties"],
            "data_conflicts": output["data_conflicts"],
            "resolution_actions": output["resolution_actions"],
            "timeline": timeline,
            "evidence": [{"evidence_ref": ref, "consumed_by": consumers.get(ref, []),
                          "linked": ref in consumers} for ref in output["evidence_refs"]],
            "flags": [f["reason_code"] for f in self.flagged() if f["case_id"] == case_id],
        }

    def flag(self, case_id: str, reason_code: str) -> bool:
        """True when a new line was written, False when this flag already existed."""
        self.output(case_id)  # validates the id and that the case exists
        if not REASON_PATTERN.fullmatch(reason_code):
            raise ToolError("invalid reason_code")
        with self._lock:
            if any(f["case_id"] == case_id and f["reason_code"] == reason_code
                   for f in self.flagged()):
                return False
            self.flags.parent.mkdir(parents=True, exist_ok=True)
            record = {"at": datetime.now(UTC).isoformat(), "case_id": case_id,
                      "reason_code": reason_code}
            with self.flags.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record) + "\n")
            return True


def _result(text: str, data: dict[str, Any]) -> CallToolResult:
    """Readable text for hosts without Apps, structured data for the UI."""
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=data)


def summary_text(review: dict[str, Any]) -> str:
    a, money = review["assessment"], review["financial_resolution"]
    parties = ", ".join(p["party_type"] for p in review["responsible_parties"]) or "none"
    unlinked = [e["evidence_ref"] for e in review["evidence"] if not e["linked"]]
    return (f"{review['case_id']}: {a['primary_issue']} ({a['case_status']}, confidence "
            f"{a['confidence']}). Refund {money['recommended_refund_brl']:.2f} BRL. "
            f"Responsible: {parties}. Evidence: {len(review['evidence'])} refs, "
            f"{len(unlinked)} unlinked{': ' + ', '.join(unlinked) if unlinked else ''}. "
            f"Conflicts: {len(review['data_conflicts'])}. Flags: {review['flags'] or 'none'}.")


def build_server(root: Path = ROOT) -> MCPServer:
    store = ReviewStore(root)
    apps = Apps()

    @apps.tool(resource_uri=UI_URI, description="Review one resolved case in an interactive view.")
    def review_case(case_id: str) -> CallToolResult:
        review = store.review(case_id)
        return _result(summary_text(review), review)

    @apps.tool(resource_uri=UI_URI, visibility=["app"],
               description="Flag a case for another look. Called by the review UI only.")
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        created = store.flag(case_id, reason_code)
        return _result(f"{case_id} {'flagged' if created else 'already flagged'}: {reason_code}",
                       {"case_id": case_id, "reason_code": reason_code, "created": created})

    html = Path(__file__).with_name("review.html").read_text(encoding="utf-8")
    apps.add_html_resource(UI_URI, html, name="case-review", title="Case review")
    server = MCPServer("case-review", extensions=[apps],
                       instructions="Read-only review of resolved cases.")

    @server.tool(description="List the resolved cases.")
    def list_cases() -> CallToolResult:
        ids = store.case_ids()
        return _result(f"{len(ids)} cases: {', '.join(ids)}", {"case_ids": ids})

    @server.tool(description="List the cases a reviewer flagged.")
    def list_flagged() -> CallToolResult:
        flags = store.flagged()
        lines = [f"{f['case_id']}: {f['reason_code']}" for f in flags]
        return _result("\n".join(lines) or "No flagged cases.", {"flagged": flags})

    return server


def main() -> None:
    import uvicorn
    from starlette.middleware.cors import CORSMiddleware

    args = argparse.ArgumentParser(description="MCP Apps server for reviewing cases")
    args.add_argument("--port", type=int, default=3001)
    args.add_argument("--origin", default="http://localhost:8080",
                      help="browser origin of the MCP Apps host that may call this server")
    options = args.parse_args()
    app = build_server().streamable_http_app(stateless_http=True, json_response=True)
    app.add_middleware(CORSMiddleware, allow_origins=[options.origin], allow_methods=["*"],
                       allow_headers=["*"], expose_headers=["mcp-session-id"])
    print(f"case-review: http://127.0.0.1:{options.port}/mcp (host origin {options.origin})")
    uvicorn.run(app, host="127.0.0.1", port=options.port, log_level="warning")


if __name__ == "__main__":
    main()
