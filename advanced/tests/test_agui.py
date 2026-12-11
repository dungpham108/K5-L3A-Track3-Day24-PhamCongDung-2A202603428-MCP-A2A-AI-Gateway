"""AG-UI: event order, state patches, chat and errors, on the mock gateway (in process)."""

from __future__ import annotations

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from ag_ui.core import RunAgentInput
from agui_app.agent import InvestigationAgent
from agui_app.server import build_app
from mcp import Client

from evidence_mock.server import EvidenceService, build_server
from evidence_mock.world import WORLD_VERSION, World
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import EvidenceGateway
from student_agent.resilience import ResilientGateway, RetryPolicy
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

ROOT = Path(__file__).resolve().parents[2]
CASE = "TEST_CASE_1"
CASES = {CASE: {"case_id": CASE, "referenced_order_ids": ["o1"], "received_at": None,
                "customer_message": "My order o1 was canceled but I was charged."}}
WORLD = {
    "world_version": WORLD_VERSION,
    "orders": {"o1": {"order_id": "o1", "customer_id": "c1", "order_status": "canceled"}},
    "payments": {"o1": [{"payment_reference": "pay1", "authorization_id": "a1",
                         "payment_value": 12.5, "status": "captured"}]},
    "items": {}, "shipments": {}, "refunds": {}, "sellers": {}, "customers": {}, "products": {},
    "policies": {"refund": {"canceled_or_unavailable_after_payment": "SECRET_POLICY_TEXT"}},
    "case_scopes": {CASE: {"order_ids": ["o1"]}},
}
WORKFLOW_EVENTS = {"case_received", "task_assigned", "handoff", "verification_completed",
                   "case_finalized"}


async def no_sleep(_: float) -> None:
    await asyncio.sleep(0)


def make_agent(tmp: Path, solver: Any = solve_case, fault_rate: float = 0.0,
               attempts: int = 3) -> InvestigationAgent:
    contracts = Contracts(ROOT / "contracts" / "schemas")
    service = EvidenceService(World(WORLD), None, fault_rate=fault_rate, seed=3)

    @asynccontextmanager
    async def gateway() -> Any:
        async with Client(build_server(service)) as client:
            yield ResilientGateway(EvidenceGateway(client, contracts),
                                   RetryPolicy(max_attempts=attempts), sleep=no_sleep)

    return InvestigationAgent(cases=CASES, solver=solver, gateway=gateway, contracts=contracts,
                              trace=TraceWriter(tmp / "agui-trace.jsonl", contracts))


def request(text: str, thread: str = "t1", props: dict[str, Any] | None = None) -> RunAgentInput:
    return RunAgentInput.model_validate({
        "threadId": thread, "runId": "r1", "state": {}, "tools": [], "context": [],
        "messages": [{"id": "m1", "role": "user", "content": text}],
        "forwardedProps": props or {}})


async def events_of(agent: InvestigationAgent, req: RunAgentInput) -> list[dict[str, Any]]:
    return [json.loads(e.model_dump_json(by_alias=True)) async for e in agent.run(req)]


def check_order(events: list[dict[str, Any]]) -> None:
    kinds = [e["type"] for e in events]
    assert kinds[0] == "RUN_STARTED" and kinds.count("RUN_STARTED") == 1
    assert kinds[-1] in ("RUN_FINISHED", "RUN_ERROR")
    assert sum(k in ("RUN_FINISHED", "RUN_ERROR") for k in kinds) == 1
    calls: dict[str, list[str]] = {}
    texts: dict[str, list[str]] = {}
    steps: list[str] = []
    for e in events:
        if e["type"].startswith("TOOL_CALL_"):
            calls.setdefault(e["toolCallId"], []).append(e["type"].removeprefix("TOOL_CALL_"))
        elif e["type"].startswith("TEXT_MESSAGE_"):
            texts.setdefault(e["messageId"], []).append(e["type"].removeprefix("TEXT_MESSAGE_"))
        elif e["type"] == "STEP_STARTED":
            assert e["stepName"] not in steps
            steps.append(e["stepName"])
        elif e["type"] == "STEP_FINISHED":
            steps.remove(e["stepName"])  # raises when it was never started
    assert steps == []
    assert all(c == ["START", "ARGS", "END", "RESULT"] for c in calls.values())
    for t in texts.values():
        assert t[0] == "START" and t[-1] == "END" and len(t) > 2
        assert set(t[1:-1]) == {"CONTENT"}


def final_state(events: list[dict[str, Any]]) -> Any:
    state: Any = None
    for e in events:
        if e["type"] == "STATE_SNAPSHOT":
            state = copy.deepcopy(e["snapshot"])
        elif e["type"] == "STATE_DELTA":
            for op in e["delta"]:
                *parents, last = op["path"].lstrip("/").split("/")
                target = state
                for key in parents:
                    target = target[key]
                if op["op"] == "add" and last == "-":
                    target.append(op["value"])
                else:
                    assert op["op"] == "replace" and last in target
                    target[last] = op["value"]
    return state


def investigate(agent: InvestigationAgent) -> list[dict[str, Any]]:
    return asyncio.run(events_of(agent, request("", props={"case_id": CASE})))


def test_event_order(tmp_path: Path) -> None:
    events = investigate(make_agent(tmp_path))
    check_order(events)
    assert events[-1]["type"] == "RUN_FINISHED"
    kinds = {e["type"] for e in events}
    assert {"TOOL_CALL_RESULT", "STEP_FINISHED", "TEXT_MESSAGE_END", "STATE_DELTA"} <= kinds


def test_state_patches_rebuild_the_result(tmp_path: Path) -> None:
    agent = make_agent(tmp_path)
    state = final_state(investigate(agent))
    assert state["status"] == "done"
    assert state["output"]["case_id"] == CASE
    assert state["output"]["assessment"]["primary_issue"] == "canceled_order_paid"
    assert {e["event_type"] for e in state["timeline"]} >= WORKFLOW_EVENTS
    assert agent.threads["t1"] == state


def test_tool_results_carry_a_summary_only(tmp_path: Path) -> None:
    events = investigate(make_agent(tmp_path))
    results = [json.loads(e["content"]) for e in events if e["type"] == "TOOL_CALL_RESULT"]
    assert results and all(set(r) == {"evidence_ref", "domain", "found", "retries"}
                           for r in results)
    stream = json.dumps(events)
    assert "SECRET_POLICY_TEXT" not in stream and "My order" not in stream


def test_followup_is_answered_from_the_output(tmp_path: Path) -> None:
    agent = make_agent(tmp_path)

    async def go() -> list[list[dict[str, Any]]]:
        await events_of(agent, request(f"điều tra {CASE}"))
        return [await events_of(agent, request(q, thread)) for q, thread in (
            ("Hoàn bao nhiêu?", "t1"), ("Ai chịu trách nhiệm?", "t1"), ("Bằng chứng nào?", "t1"),
            ("Thời tiết hôm nay?", "t1"), ("Hoàn bao nhiêu?", "other-thread"))]

    replies = []
    for events in asyncio.run(go()):
        check_order(events)
        assert not any(e["type"].startswith("TOOL_CALL") for e in events)
        replies.append("".join(e["delta"] for e in events
                               if e["type"] == "TEXT_MESSAGE_CONTENT"))
    output = agent.threads["t1"]["output"]
    assert "12.50 BRL" in replies[0]
    assert "platform" in replies[1]
    assert all(ref in replies[2] for ref in output["evidence_refs"])
    assert "không có thông tin" in replies[3]
    assert "12.50" not in replies[4]  # threads never see each other's result


@pytest.mark.parametrize("error", [NotImplementedError("not written yet"),
                                   RuntimeError("boom sk-team-ABCDEFGH12345678")])
def test_solver_error_becomes_run_error(tmp_path: Path, error: Exception) -> None:
    async def broken(case: Any, gateway: Any, trace: Any) -> Any:
        trace.emit(case_id=CASE, event_type="task_assigned", actor="coordinator", target="x-agent")
        raise error

    agent = make_agent(tmp_path, broken)
    events = investigate(agent)
    check_order(events)
    assert events[-1]["type"] == "RUN_ERROR"
    assert type(error).__name__ in events[-1]["message"]
    assert "sk-team" not in json.dumps(events)
    assert "t1" not in agent.threads


def test_unknown_case_is_run_error(tmp_path: Path) -> None:
    events = asyncio.run(events_of(make_agent(tmp_path), request("xem L3A_NOPE_999")))
    check_order(events)
    assert events[-1]["type"] == "RUN_ERROR" and "L3A_NOPE_999" in events[-1]["message"]


def test_retries_are_visible_and_the_run_still_finishes(tmp_path: Path) -> None:
    events = investigate(make_agent(tmp_path, fault_rate=0.4, attempts=20))
    check_order(events)
    assert events[-1]["type"] == "RUN_FINISHED"
    results = [json.loads(e["content"]) for e in events if e["type"] == "TOOL_CALL_RESULT"]
    assert sum(r["retries"] for r in results) > 0
    assert final_state(events)["output"]["assessment"]["primary_issue"] == "canceled_order_paid"


def test_outage_falls_back_like_the_cli(tmp_path: Path) -> None:
    events = investigate(make_agent(tmp_path, fault_rate=1.0))
    check_order(events)
    state = final_state(events)
    assert events[-1]["type"] == "RUN_FINISHED" and state["status"] == "done"
    assert state["output"]["assessment"]["primary_issue"] == "insufficient_evidence"


def test_closing_the_stream_cancels_the_investigation(tmp_path: Path) -> None:
    cancelled = []

    async def slow(case: Any, gateway: Any, trace: Any) -> Any:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def go() -> None:
        stream = make_agent(tmp_path, slow).run(request("", props={"case_id": CASE}))
        async for event in stream:
            if event.type == "STATE_DELTA":
                await asyncio.sleep(0.05)  # let the solver start
                break
        await stream.aclose()

    asyncio.run(go())
    assert cancelled == [True]


def test_http_endpoint_streams_sse(tmp_path: Path) -> None:
    async def go() -> tuple[Any, ...]:
        transport = httpx2.ASGITransport(app=build_app(make_agent(tmp_path)))
        async with httpx2.AsyncClient(transport=transport, base_url="http://app") as http:
            body = request("", props={"case_id": CASE}).model_dump(by_alias=True, mode="json")
            return (await http.post("/agent", json=body), await http.post("/agent", json={}),
                    await http.post("/agent", data={"a": "b"}))

    ok, invalid, form = asyncio.run(go())
    assert ok.headers["content-type"].startswith("text/event-stream")
    check_order([json.loads(block.removeprefix("data: "))
                 for block in ok.text.strip().split("\n\n")])
    assert (invalid.status_code, form.status_code) == (422, 415)
