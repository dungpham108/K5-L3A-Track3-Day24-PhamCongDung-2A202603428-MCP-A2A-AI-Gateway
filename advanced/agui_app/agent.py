"""AG-UI backend: run solve_case and stream what it does as AG-UI events.

solve_case is not changed. It receives an ObservingGateway and an ObservingTrace, which do the
real work and also push events into a queue that the SSE generator reads.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager
from typing import Any

from ag_ui.core import (
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)

from student_agent.contracts import Contracts
from student_agent.fallback import emit_fallback_trace, insufficient_evidence_output
from student_agent.resilience import GatewayError, ResilientGateway, ToolOutcome
from student_agent.submission import SECRET_PATTERN
from student_agent.trace import TraceWriter

Emit = Callable[[BaseEvent], None]
Solver = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]
GatewayFactory = Callable[[], AbstractAsyncContextManager[ResilientGateway]]

CASE_IN_TEXT = re.compile(r"\b[A-Z0-9]+_[A-Z0-9_]{2,60}\b")
TIMELINE_FIELDS = ("occurred_at", "event_type", "actor", "target", "decision_code", "tool_name",
                   "evidence_refs")
MAX_THREADS = 100


class UserError(ValueError):
    """A problem the person can fix; its message is safe to show."""


# --- observers -------------------------------------------------------------------------------


class ObservingGateway:
    """Same call()/try_call() as ResilientGateway; every call becomes four TOOL_CALL_* events."""

    def __init__(self, inner: ResilientGateway, emit: Emit) -> None:
        self._inner, self._emit = inner, emit

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        call_id = f"call_{uuid.uuid4().hex}"
        self._emit(ToolCallStartEvent(tool_call_id=call_id, tool_call_name=tool_name))
        self._emit(ToolCallArgsEvent(tool_call_id=call_id, delta=json.dumps(arguments)))
        self._emit(ToolCallEndEvent(tool_call_id=call_id))
        # One case at a time per gateway, so the difference belongs to this call.
        retries = self._inner.stats.retries
        summary: dict[str, Any] = {"error": "cancelled"}
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
            data = evidence["data"]
            # A summary only: the customer's data stays on the server.
            summary = {"evidence_ref": evidence["evidence_ref"], "domain": evidence["domain"],
                       "found": not (isinstance(data, dict) and data.get("found") is False)}
            return evidence
        except GatewayError as exc:
            summary = {"error": str(exc.kind)}
            raise
        except Exception:
            summary = {"error": "internal"}
            raise
        finally:
            summary["retries"] = self._inner.stats.retries - retries
            self._emit(ToolCallResultEvent(
                message_id=f"msg_{uuid.uuid4().hex}", tool_call_id=call_id,
                content=json.dumps(summary)))

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        try:
            evidence = await self.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), exc.idempotency_key)
        return ToolOutcome(True, evidence, None, None, "")

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()


class ObservingTrace:
    """Writes the trace as before, then mirrors each event to STEP_* and STATE_DELTA."""

    def __init__(self, inner: TraceWriter, emit: Emit) -> None:
        self._inner, self._emit = inner, emit
        self._open: list[str] = []

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        kind, actor, target = event["event_type"], event["actor"], event.get("target")
        if kind == "task_assigned" and target and target not in self._open:
            self._open.append(target)
            self._emit(StepStartedEvent(step_name=target))
        entry = {k: event[k] for k in TIMELINE_FIELDS if k in event}
        self._emit(StateDeltaEvent(delta=[{"op": "add", "path": "/timeline/-", "value": entry}]))
        if kind in ("handoff", "verification_completed"):
            self._close(actor)
        return event

    def _close(self, step: str) -> None:
        if step in self._open:
            self._open.remove(step)
            self._emit(StepFinishedEvent(step_name=step))

    def close_all(self) -> None:
        """An error can leave a step open: every STEP_STARTED must get its STEP_FINISHED."""
        for step in list(self._open):
            self._close(step)


# --- chat: answers come only from the output -------------------------------------------------


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFD", text.lower()).replace("đ", "d")
    return "".join(c for c in text if not unicodedata.combining(c))


def _parties(output: dict[str, Any]) -> str:
    parties = output["root_cause_analysis"]["responsible_parties"]
    return ", ".join(p["party_type"] + (f" ({p['party_id']})" if p["party_id"] else "")
                     for p in parties) or "không xác định"


def summarize(output: dict[str, Any]) -> str:
    a = output["assessment"]
    refund = output["financial_resolution"]["recommended_refund_brl"]
    return (f"{output['case_id']}: {a['primary_issue']} ({a['case_status']}). "
            f"Hoàn {refund:.2f} BRL. Bên chịu trách nhiệm: {_parties(output)}.")


def answer(question: str, output: dict[str, Any]) -> str:
    """Rules only, no LLM: with the output as the sole source there is nothing to make up."""
    q, a, money = _plain(question), output["assessment"], output["financial_resolution"]
    if re.search(r"bang chung|evidence|chung cu|\bref\b", q):
        refs = output["evidence_refs"]
        return f"{len(refs)} bằng chứng: " + ", ".join(refs) if refs else "Không có bằng chứng nào."
    if re.search(r"trach nhiem|responsible|loi (cua )?ai", q):
        return f"Bên chịu trách nhiệm: {_parties(output)}."
    if re.search(r"hoan|refund|bao nhieu tien|so tien", q):
        lines = "; ".join(f"{x['reason_code']} {x['amount_brl']:.2f} BRL cho {x['entity_id']}"
                          for x in money["refund_lines"])
        total = f"Đề xuất hoàn {money['recommended_refund_brl']:.2f} BRL"
        return f"{total}: {lines}." if lines else f"{total}."
    if re.search(r"xung dot|mau thuan|conflict", q):
        conflicts = [f"{c['field']}: nguồn {', '.join(c['sources'])}, chọn {c['selected_source']}"
                     for c in output["data_conflicts"]]
        return "; ".join(conflicts) or "Không có xung đột nguồn."
    if re.search(r"tin cay|chac chan|confidence", q):
        return f"Độ tin cậy: {a['confidence']}."
    if re.search(r"lam gi|hanh dong|action|tiep theo", q):
        return "Hành động: " + (", ".join(output["resolution_actions"]) or "không có") + "."
    if re.search(r"vi sao|tai sao|nguyen nhan|why|van de|ket luan", q):
        causes = ", ".join(c["cause_code"]
                           for c in output["root_cause_analysis"]["ranked_causes"])
        return f"Kết luận {a['primary_issue']}, nguyên nhân: {causes}."
    return ("Kết quả điều tra không có thông tin này. Bạn có thể hỏi về tiền hoàn, bên chịu "
            "trách nhiệm, bằng chứng, nguyên nhân, xung đột nguồn, độ tin cậy hoặc hành động.")


# --- the agent -------------------------------------------------------------------------------


def _message(text: str) -> Iterable[BaseEvent]:
    mid = f"msg_{uuid.uuid4().hex}"
    yield TextMessageStartEvent(message_id=mid, role="assistant")
    yield TextMessageContentEvent(message_id=mid, delta=text)
    yield TextMessageEndEvent(message_id=mid)


def error_message(exc: BaseException) -> str:
    # The MCP client wraps errors in task-group exception groups: show the real one.
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    if isinstance(exc, UserError):
        return str(exc)
    return SECRET_PATTERN.sub("[key]", f"{type(exc).__name__}: {exc}")[:300]


def _question(request: RunAgentInput) -> str:
    for message in reversed(request.messages):
        if message.role == "user":
            return message.content if isinstance(message.content, str) else ""
    return ""


class InvestigationAgent:
    def __init__(self, *, cases: dict[str, dict[str, Any]], solver: Solver,
                 gateway: GatewayFactory, trace: TraceWriter, contracts: Contracts) -> None:
        self.cases, self.solver, self.gateway = cases, solver, gateway
        self.trace, self.contracts = trace, contracts
        self.threads: OrderedDict[str, dict[str, Any]] = OrderedDict()  # thread -> final state

    async def run(self, request: RunAgentInput) -> AsyncIterator[BaseEvent]:
        """RUN_STARTED first; then exactly one RUN_FINISHED or RUN_ERROR, always last."""
        yield RunStartedEvent(thread_id=request.thread_id, run_id=request.run_id)
        queue: asyncio.Queue[BaseEvent | None] = asyncio.Queue()

        async def work() -> None:
            try:
                await self._handle(request, queue.put_nowait)
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(work())
        try:
            while (event := await queue.get()) is not None:
                yield event
            await task
        except Exception as exc:
            yield RunErrorEvent(message=error_message(exc), code="RUN_FAILED")
        else:
            yield RunFinishedEvent(thread_id=request.thread_id, run_id=request.run_id)
        finally:
            # The browser went away: stop investigating instead of calling tools for nobody.
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _handle(self, request: RunAgentInput, emit: Emit) -> None:
        question = _question(request)
        props = request.forwarded_props if isinstance(request.forwarded_props, dict) else {}
        state = self.threads.get(request.thread_id)
        case_id = props.get("case_id")
        match = CASE_IN_TEXT.search(question)
        if not case_id and match and not (state and state["case_id"] == match.group()):
            case_id = match.group()
        if case_id:
            await self._investigate(request.thread_id, str(case_id), emit)
            return
        if state:
            emit(StateSnapshotEvent(snapshot=state))
            text = answer(question, state["output"])
        else:
            text = "Hãy chọn hoặc gõ một mã case để bắt đầu điều tra."
        for event in _message(text):
            emit(event)

    async def _investigate(self, thread_id: str, case_id: str, emit: Emit) -> None:
        case = self.cases.get(case_id)
        if case is None:
            raise UserError(f"Không có case {case_id[:64]}.")
        self.threads.pop(thread_id, None)  # never answer from the previous case
        timeline: list[dict[str, Any]] = []

        def record(event: BaseEvent) -> None:
            if isinstance(event, StateDeltaEvent):
                timeline.extend(op["value"] for op in event.model_dump(by_alias=True)["delta"])
            emit(event)

        emit(StateSnapshotEvent(snapshot={"case_id": case_id, "status": "running",
                                          "timeline": [], "output": None}))
        trace = ObservingTrace(self.trace, record)
        try:
            async with self.gateway() as gateway:
                trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                try:
                    output = await self.solver(case, ObservingGateway(gateway, emit), trace)
                except GatewayError as exc:  # same policy as `day24 run`
                    reason = f"TOOL_{exc.kind}"
                    output = insufficient_evidence_output(case_id, reason=reason)
                    trace.close_all()
                    emit_fallback_trace(trace, case_id, reason)  # type: ignore[arg-type]
                self.contracts.validate_output(output, case_id)
                trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
        finally:
            trace.close_all()
        emit(StateDeltaEvent(delta=[
            {"op": "replace", "path": "/output", "value": output},
            {"op": "replace", "path": "/status", "value": "done"}]))
        self.threads[thread_id] = {"case_id": case_id, "status": "done", "timeline": timeline,
                                   "output": output}
        while len(self.threads) > MAX_THREADS:
            self.threads.popitem(last=False)
        for event in _message(summarize(output)):
            emit(event)
