"""MCP Apps: in-process client against the case-review server."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from case_review.server import UI_URI, build_server
from mcp import Client

from student_agent.fallback import insufficient_evidence_output

LINKED, UNLINKED = "ev_TEST_" + "a" * 24, "ev_TEST_" + "b" * 24
CASE = "CASE_A"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    output = insufficient_evidence_output(CASE, reason="TEST", evidence_refs=[LINKED, UNLINKED])
    (tmp_path / "outputs" / f"{CASE}.json").write_text(json.dumps(output), encoding="utf-8")
    (tmp_path / "secrets.json").write_text('{"secret": 1}', encoding="utf-8")
    events = [
        {"case_id": CASE, "event_type": "case_received", "actor": "coordinator",
         "occurred_at": "2026-12-11T00:00:00Z"},
        {"case_id": CASE, "event_type": "tool_result_consumed", "actor": "order-agent",
         "occurred_at": "2026-12-11T00:00:01Z", "evidence_refs": [LINKED],
         "attributes": {"hidden": "x"}},
        # Same ref, another case: must not count as linked, must not appear in the timeline.
        {"case_id": "CASE_B", "event_type": "tool_result_consumed", "actor": "order-agent",
         "occurred_at": "2026-12-11T00:00:02Z", "evidence_refs": [UNLINKED]},
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "\n".join(map(json.dumps, events)), encoding="utf-8")
    return tmp_path


def call(root: Path, tool: str, **args: Any) -> Any:
    async def go() -> Any:
        async with Client(build_server(root)) as client:
            return await client.call_tool(tool, args)
    return asyncio.run(go())


def test_tools_declare_ui_and_visibility(root: Path) -> None:
    async def go() -> Any:
        async with Client(build_server(root)) as client:
            return (await client.list_tools()).tools
    tools = {t.name: t for t in asyncio.run(go())}
    assert set(tools) == {"review_case", "flag_case", "list_cases", "list_flagged"}
    assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
    assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]


def test_ui_resource_is_self_contained_html(root: Path) -> None:
    async def go() -> Any:
        async with Client(build_server(root)) as client:
            return (await client.read_resource(UI_URI)).contents[0]
    content = asyncio.run(go())
    assert content.mime_type == "text/html;profile=mcp-app"
    assert "ui/initialize" in content.text
    for banned in ("http://", "https://", "innerHTML", "src="):
        assert banned not in content.text


def test_review_finds_unlinked_evidence(root: Path) -> None:
    result = call(root, "review_case", case_id=CASE)
    data = result.structured_content
    assert {e["evidence_ref"]: e["linked"] for e in data["evidence"]} == {
        LINKED: True, UNLINKED: False}
    assert data["evidence"][0]["consumed_by"] == ["order-agent"]
    assert [e["event_type"] for e in data["timeline"]] == ["case_received", "tool_result_consumed"]
    assert "attributes" not in data["timeline"][1]
    assert UNLINKED in result.content[0].text  # text-only hosts see it too


@pytest.mark.parametrize("case_id", ["../secrets", "..\\secrets", "CASE_A/../x", "", "CASE_A\n"])
def test_path_traversal_is_rejected(root: Path, case_id: str) -> None:
    for tool, extra in (("review_case", {}), ("flag_case", {"reason_code": "BAD_PATH"})):
        result = call(root, tool, case_id=case_id, **extra)
        assert result.is_error
        assert "invalid case_id" in result.content[0].text
    assert not (root / "review").exists()


def test_flag_is_idempotent_and_leaves_outputs_alone(root: Path) -> None:
    before = (root / "outputs" / f"{CASE}.json").read_bytes()
    created = [call(root, "flag_case", case_id=CASE, reason_code="REFUND_AMOUNT_CHECK")
               .structured_content["created"] for _ in range(2)]
    assert created == [True, False]
    assert len((root / "review" / "flags.jsonl").read_text().splitlines()) == 1
    assert (root / "outputs" / f"{CASE}.json").read_bytes() == before
    flagged = call(root, "list_flagged").structured_content["flagged"]
    assert flagged[0]["case_id"] == CASE


@pytest.mark.parametrize("reason", ["bad", "A", "HAS SPACE", "X" * 81])
def test_reason_code_is_validated(root: Path, reason: str) -> None:
    assert call(root, "flag_case", case_id=CASE, reason_code=reason).is_error


def test_demo_host_enforces_visibility(root: Path) -> None:
    import httpx2
    from case_review.demo_host import build_app

    async def go() -> list[Any]:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=build_app(root)),
                                      base_url="http://host") as http:
            flag = {"name": "flag_case",
                    "arguments": {"case_id": CASE, "reason_code": "REFUND_AMOUNT_CHECK"}}
            return [await http.post("/call", json={**flag, "by": "model"}),
                    await http.post("/call", json={**flag, "by": "app"}),
                    await http.post("/call", json={"name": "review_case", "by": "model",
                                                   "arguments": {"case_id": CASE}})]

    as_model, as_app, review = asyncio.run(go())
    assert as_model.status_code == 403  # flag_case is for the view only
    assert as_app.json()["result"]["structuredContent"]["created"] is True
    assert review.json()["html"].startswith("<!DOCTYPE html>")
