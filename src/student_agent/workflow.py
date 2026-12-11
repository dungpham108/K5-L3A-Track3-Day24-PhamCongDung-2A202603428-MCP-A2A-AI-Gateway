"""L3A multi-agent workflow.

    coordinator -> order-agent -> (refund | shipment | payment agent) -> policy-agent -> verifier

The customer's message only decides WHICH specialist is asked; the conclusion always comes from
MCP evidence and the policy text. Every agent may call only the tools listed in AGENT_TOOLS.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .fallback import insufficient_evidence_output
from .resilience import ResilientGateway
from .trace import TraceWriter

# Least privilege: coordinator and verifier are absent because they never call a tool.
AGENT_TOOLS = {
    "order-agent": {"get_order", "get_order_items"},
    "payment-agent": {"get_payments"},
    "shipment-agent": {"get_shipment"},
    "refund-agent": {"get_refunds"},
    "policy-agent": {"get_policy"},
}

REFUND_ISSUES = {
    "canceled_order_paid", "unavailable_order_paid", "late_delivery_seller",
    "late_delivery_logistics", "payment_mismatch", "duplicate_charge", "refund_failed",
}


@dataclass(frozen=True)
class IssueRule:
    """What one conclusion needs: its policy, the evidence it cites and how it is resolved."""

    topic: str  # get_policy topic
    policy_key: str  # rule that must exist in that policy, otherwise we do not conclude
    cites: tuple[str, ...]  # evidence (by tool) that supports the conclusion
    status: str
    party: str
    cause: str
    actions: tuple[str, ...]


RULES: dict[str, IssueRule] = {
    "canceled_order_paid": IssueRule(
        "refund", "canceled_or_unavailable_after_payment", ("get_order", "get_payments"),
        "action_required", "platform", "ORDER_CANCELED_AFTER_PAYMENT",
        ("ISSUE_FULL_REFUND", "NOTIFY_CUSTOMER")),
    "unavailable_order_paid": IssueRule(
        "refund", "canceled_or_unavailable_after_payment",
        ("get_order", "get_order_items", "get_payments"),
        "action_required", "platform", "ITEM_UNAVAILABLE_AFTER_PAYMENT",
        ("ISSUE_FULL_REFUND", "NOTIFY_CUSTOMER")),
    "late_delivery_seller": IssueRule(
        "late_delivery", "compensation", ("get_order", "get_order_items", "get_shipment"),
        "action_required", "seller", "SELLER_HANDED_OVER_LATE",
        ("REFUND_FREIGHT", "NOTIFY_SELLER")),
    "late_delivery_logistics": IssueRule(
        "late_delivery", "compensation", ("get_order", "get_order_items", "get_shipment"),
        "action_required", "logistics_provider", "CARRIER_DELIVERED_LATE",
        ("REFUND_FREIGHT", "NOTIFY_LOGISTICS_PROVIDER")),
    "duplicate_charge": IssueRule(
        "payments", "duplicate_capture", ("get_order", "get_order_items", "get_payments"),
        "action_required", "payment_provider", "DUPLICATE_CAPTURE",
        ("REFUND_DUPLICATE_CAPTURE", "NOTIFY_PAYMENT_PROVIDER")),
    "payment_mismatch": IssueRule(
        "payments", "overcharge", ("get_order", "get_order_items", "get_payments"),
        "action_required", "payment_provider", "CAPTURED_ABOVE_ORDER_TOTAL",
        ("REFUND_OVERCHARGE", "NOTIFY_PAYMENT_PROVIDER")),
    "valid_split_payment": IssueRule(
        "payments", "split_payment", ("get_order", "get_order_items", "get_payments"),
        "no_action", "customer", "SPLIT_PAYMENT_MATCHES_ORDER_TOTAL",
        ("EXPLAIN_SPLIT_PAYMENT",)),
    "refund_pending": IssueRule(
        "refund_sla", "pending_within_sla", ("get_order", "get_refunds"),
        "no_action", "payment_provider", "REFUND_WITHIN_SLA",
        ("INFORM_EXPECTED_DATE",)),
    "refund_failed": IssueRule(
        "refund_sla", "failed_refund", ("get_order", "get_refunds"),
        "action_required", "payment_provider", "REFUND_FAILED_AT_PROVIDER",
        ("REISSUE_REFUND", "NOTIFY_PAYMENT_PROVIDER")),
    "unsupported_claim": IssueRule(
        "late_delivery", "definition", ("get_order", "get_shipment"),
        "no_action", "customer", "DELIVERED_ON_TIME_PER_CARRIER",
        ("EXPLAIN_DELIVERY_RECORD",)),
}

# --- small helpers ---------------------------------------------------------------------------


def brl(value: Any) -> Decimal:
    """Money as exact cents (floats such as 0.1 + 0.2 must not decide a mismatch)."""
    return Decimal(str(value)).quantize(Decimal("0.01"))


def total(values: Any) -> Decimal:
    return sum((brl(v) for v in values), Decimal("0.00"))


def when(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)


def unique(values: Any) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def is_delivery_claim(message: str) -> bool:
    """Routing only: late / never received complaints go to the shipment agent."""
    return bool(re.search(r"\b(late|arrived|package|never received|promised date)\b",
                          message, re.IGNORECASE))


# --- per-case state --------------------------------------------------------------------------


@dataclass
class Finding:
    """Draft conclusion of a specialist, handed to the coordinator."""

    issue: str
    lines: list[tuple[str, Decimal, str]] = field(default_factory=list)  # reason, BRL, entity
    cause: str | None = None  # overrides the rule's default cause code


@dataclass
class CaseRun:
    case: dict[str, Any]
    gateway: ResilientGateway
    trace: TraceWriter
    order_id: str
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)  # tool -> envelope
    conflicts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def case_id(self) -> str:
        return self.case["case_id"]

    def data(self, tool: str) -> dict[str, Any]:
        return self.evidence.get(tool, {}).get("data", {})

    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.case_id, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.case_id, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code)

    async def fetch(self, agent: str, tool: str, *, slot: str | None = None,
                    **arguments: str) -> dict[str, Any]:
        """Call a tool as ``agent`` and record that the evidence was consumed."""
        if tool not in AGENT_TOOLS.get(agent, ()):
            raise PermissionError(f"{agent} may not call {tool}")
        envelope = await self.gateway.call(tool, case_id=self.case_id, **arguments)
        self.evidence[slot or tool] = envelope
        self.trace.emit(case_id=self.case_id, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[envelope["evidence_ref"]])
        return envelope["data"]


# --- specialist agents -----------------------------------------------------------------------


async def order_agent(run: CaseRun) -> str | None:
    """Order status, or None when the order does not exist in the source system."""
    run.assign("order-agent", "LOOKUP_ORDER")
    order = await run.fetch("order-agent", "get_order", order_id=run.order_id)
    if not order.get("found", True):
        run.handoff("order-agent", "ORDER_NOT_FOUND")
        return None
    run.handoff("order-agent", "ORDER_FOUND")
    return order["order_status"]


async def item_agent(run: CaseRun) -> list[dict[str, Any]]:
    run.assign("order-agent", "LOOKUP_ITEMS")
    items = (await run.fetch("order-agent", "get_order_items", order_id=run.order_id))["items"]
    run.handoff("order-agent", "ITEMS_FOUND" if items else "ITEMS_EMPTY")
    return items


async def refund_agent(run: CaseRun) -> Finding | None:
    """Latest refund of the order; None when no refund was ever requested."""
    run.assign("refund-agent", "CHECK_REFUNDS")
    refunds = (await run.fetch("refund-agent", "get_refunds", order_id=run.order_id))["refunds"]
    finding = None
    if refunds:
        refund = max(refunds, key=lambda r: r["requested_at"])
        if refund["status"] == "failed":
            finding = Finding("refund_failed", [
                ("REISSUE_FAILED_REFUND", brl(refund["amount"]), refund["refund_id"])])
        elif refund["status"] == "pending":
            received, due = when(run.case.get("received_at")), when(refund["expected_by"])
            overdue = bool(received and due and received > due)
            finding = Finding("refund_pending", cause="REFUND_SLA_EXCEEDED" if overdue else None)
        else:
            finding = Finding("insufficient_evidence", cause="REFUND_STATUS_UNRECOGNIZED")
    run.handoff("refund-agent", finding.issue.upper() if finding else "NO_REFUND_RECORD")
    return finding


async def captured_payments(run: CaseRun, task: str) -> list[dict[str, Any]]:
    run.assign("payment-agent", task)
    rows = (await run.fetch("payment-agent", "get_payments", order_id=run.order_id))["payments"]
    return [row for row in rows if row["status"] == "captured"]


async def payment_refund_all(run: CaseRun, issue: str) -> Finding:
    """Canceled/unavailable order: the whole captured amount goes back."""
    paid = total(p["payment_value"] for p in await captured_payments(run, "CHECK_CAPTURED_TOTAL"))
    if paid > 0:
        finding = Finding(issue, [("FULL_REFUND", paid, run.order_id)])
    else:
        finding = Finding("insufficient_evidence", cause="NO_CAPTURED_PAYMENT")
    run.handoff("payment-agent", finding.issue.upper())
    return finding


async def payment_agent(run: CaseRun, items: list[dict[str, Any]]) -> Finding:
    """Duplicate, overcharge or valid split. Order matters: a duplicate is also an overcharge."""
    captures = await captured_payments(run, "RECONCILE_PAYMENTS")
    expected = total(v for i in items for v in (i["price"], i["freight_value"]))
    paid = total(p["payment_value"] for p in captures)
    seen: Counter[tuple[str, Decimal]] = Counter()
    duplicates = []
    for capture in captures:
        key = (capture["authorization_id"], brl(capture["payment_value"]))
        seen[key] += 1
        if seen[key] > 1:
            duplicates.append(capture)
    if not items or not captures:
        finding = Finding("insufficient_evidence", cause="PAYMENT_NOT_RECONCILABLE")
    elif duplicates:
        finding = Finding("duplicate_charge", [
            ("DUPLICATE_CAPTURE", brl(p["payment_value"]), p["payment_reference"])
            for p in duplicates])
    elif paid > expected:
        # With several captures no single one is "the" wrong one: attach it to the order.
        entity = captures[0]["payment_reference"] if len(captures) == 1 else run.order_id
        finding = Finding("payment_mismatch", [("OVERCHARGE", paid - expected, entity)])
    elif paid == expected and len(captures) > 1:
        finding = Finding("valid_split_payment")
    else:  # one exact capture (nothing wrong), or an underpayment: no rule covers it
        finding = Finding("insufficient_evidence", cause="NO_PAYMENT_ANOMALY_FOUND")
    run.handoff("payment-agent", finding.issue.upper())
    return finding


async def shipment_agent(run: CaseRun) -> dict[str, Any]:
    run.assign("shipment-agent", "CHECK_DELIVERY")
    shipment = await run.fetch("shipment-agent", "get_shipment", order_id=run.order_id)
    found = shipment.get("found", True)
    run.handoff("shipment-agent", "SHIPMENT_FOUND" if found else "SHIPMENT_NOT_FOUND")
    return shipment if found else {}


async def resolve_delivery_conflict(run: CaseRun, shipment: dict[str, Any]) -> None:
    """Order record and carrier disagree on the delivery date: ask policy which one to trust."""
    recorded = run.data("get_order").get("order_delivered_customer_date")
    if not shipment or recorded == shipment.get("delivered_at"):
        return
    policy = await policy_agent(run, "data_sources", "delivery_date", "RESOLVE_SOURCE_CONFLICT")
    if policy and "shipment" in policy and "authoritative" in policy:
        run.conflicts.append({
            "field": "delivered_at",
            "sources": ["order", "shipment"],
            "selected_source": "shipment",
            "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE",
        })


async def delivery_finding(run: CaseRun) -> Finding:
    shipment = await shipment_agent(run)
    await resolve_delivery_conflict(run, shipment)
    delivered = when(shipment.get("delivered_at"))
    estimated = when(run.data("get_order").get("order_estimated_delivery_date"))
    if delivered is None or estimated is None:
        return Finding("insufficient_evidence", cause="DELIVERY_DATE_UNKNOWN")
    if delivered.date() <= estimated.date():  # calendar days, as the policy says
        return Finding("unsupported_claim")
    items = await item_agent(run)
    limits = [limit for i in items if (limit := when(i["shipping_limit_date"]))]
    handed = when(shipment.get("handed_to_carrier_at"))
    if not limits or handed is None:
        return Finding("insufficient_evidence", cause="HANDOVER_DATE_UNKNOWN")
    # Responsibility compares exact timestamps, unlike the delivery date above.
    issue = "late_delivery_seller" if handed > max(limits) else "late_delivery_logistics"
    freight = total(i["freight_value"] for i in items)
    lines = [("LATE_DELIVERY_FREIGHT", freight, run.order_id)] if freight > 0 else []
    return Finding(issue, lines)


async def policy_agent(run: CaseRun, topic: str, key: str, task: str) -> str | None:
    """Text of one policy rule; None when the policy has no such rule."""
    run.assign("policy-agent", task)
    policy = await run.fetch("policy-agent", "get_policy", slot=f"policy:{topic}", topic=topic)
    rule = policy.get(key)
    run.trace.emit(case_id=run.case_id, event_type="policy_decided", actor="policy-agent",
                   decision_code=f"{topic}_{key}".upper()[:80] if rule else "RULE_NOT_FOUND",
                   evidence_refs=[run.evidence[f"policy:{topic}"]["evidence_ref"]])
    run.handoff("policy-agent", "RULE_FOUND" if rule else "RULE_NOT_FOUND")
    return rule


# --- coordinator -----------------------------------------------------------------------------


async def investigate(run: CaseRun) -> Finding:
    """Choose the specialists from the order status (evidence) and the claim (routing only)."""
    status = await order_agent(run)
    if status is None:
        return Finding("insufficient_evidence", cause="ORDER_NOT_FOUND")
    if status == "canceled":
        # A refund already in progress must not be paid a second time.
        return await refund_agent(run) or await payment_refund_all(run, "canceled_order_paid")
    if status == "unavailable":
        await item_agent(run)
        return await payment_refund_all(run, "unavailable_order_paid")
    if is_delivery_claim(run.case["customer_message"]):
        return await delivery_finding(run)
    return await payment_agent(run, await item_agent(run))


def responsible_parties(run: CaseRun, party: str) -> list[dict[str, Any]]:
    if party == "seller":
        sellers = unique(i["seller_id"] for i in run.data("get_order_items").get("items", []))
        return [{"party_type": "seller", "party_id": s} for s in sellers[:5]]
    carrier = run.data("get_shipment").get("carrier_id")
    party_id = carrier if party == "logistics_provider" else None
    return [{"party_type": party, "party_id": party_id}]


def build_output(run: CaseRun, finding: Finding) -> dict[str, Any]:
    rule = RULES[finding.issue]
    slots = [*rule.cites, f"policy:{rule.topic}"]
    if run.conflicts:
        slots.append("policy:data_sources")
    items = run.data("get_order_items").get("items", []) if "get_order_items" in rule.cites else []
    if "get_refunds" in rule.cites:
        payments = run.data("get_refunds").get("refunds", [])
    else:
        payments = run.data("get_payments").get("payments", [])
    shipment_id = run.data("get_shipment").get("shipment_id")
    overdue = finding.cause == "REFUND_SLA_EXCEEDED"
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": run.case_id,
        "assessment": {
            "primary_issue": finding.issue,
            "case_status": "needs_investigation" if overdue else rule.status,
            "confidence": 0.7 if overdue else 0.95 if run.conflicts else 0.98,
        },
        "affected_entities": {
            "order_ids": [run.order_id],
            "item_ids": unique(i["item_id"] for i in items)[:20],
            "seller_ids": unique(i["seller_id"] for i in items)[:20],
            "payment_references": unique(p["payment_reference"] for p in payments)[:20],
            "shipment_ids": unique([shipment_id]),
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": finding.cause or rule.cause, "rank": 1}],
            "responsible_parties": responsible_parties(run, rule.party),
        },
        "evidence_refs": unique(run.evidence[s]["evidence_ref"] for s in slots),
        "data_conflicts": run.conflicts,
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": float(total(amount for _, amount, _ in finding.lines)),
            "refund_lines": [
                {"reason_code": reason, "amount_brl": float(amount), "entity_id": entity}
                for reason, amount, entity in finding.lines
            ],
        },
        "resolution_actions": ["ESCALATE_OVERDUE_CASE"] if overdue else list(rule.actions),
    }


def downgraded_output(run: CaseRun, cause: str) -> dict[str, Any]:
    """No safe conclusion: say so, cite what was really received, refund nothing."""
    refs = unique(e["evidence_ref"] for slot, e in run.evidence.items()
                  if not slot.startswith("policy:"))
    output = insufficient_evidence_output(run.case_id, reason=cause, evidence_refs=refs)
    output["affected_entities"]["order_ids"] = unique([run.order_id])
    if cause == "ORDER_NOT_FOUND":
        # Absence is proven by the source itself, so this is surer than an outage fallback (0.2).
        output["assessment"]["confidence"] = 0.5
        output["resolution_actions"] = ["REQUEST_VALID_ORDER_ID"]
    return output


# --- verifier --------------------------------------------------------------------------------


def verify(run: CaseRun, output: dict[str, Any]) -> list[str]:
    """Codes of broken invariants; empty means PASS."""
    problems: list[str] = []

    def require(ok: bool, code: str) -> None:
        if not ok:
            problems.append(code)

    issue = output["assessment"]["primary_issue"]
    status = output["assessment"]["case_status"]
    money = output["financial_resolution"]
    refund = brl(money["recommended_refund_brl"])
    parties = output["root_cause_analysis"]["responsible_parties"]
    entities = output["affected_entities"]

    require(refund == total(x["amount_brl"] for x in money["refund_lines"]), "REFUND_SUM_MISMATCH")
    require(status == "action_required" or refund == 0, "REFUND_WITHOUT_ACTION_STATUS")
    require(status != "action_required" or bool(output["resolution_actions"]), "ACTION_MISSING")
    require((issue in REFUND_ISSUES) == (refund > 0), "REFUND_INCONSISTENT_WITH_ISSUE")
    owned = {e["evidence_ref"] for e in run.evidence.values()}
    require(bool(output["evidence_refs"]) and set(output["evidence_refs"]) <= owned,
            "EVIDENCE_NOT_OWNED")
    require(entities["order_ids"] == [run.order_id]
            and run.data("get_order").get("order_id") == run.order_id, "ORDER_OUT_OF_SCOPE")
    require(bool(parties) and all(
        p["party_id"] in entities["seller_ids"] for p in parties if p["party_type"] == "seller"
    ), "SELLER_NOT_IN_EVIDENCE")
    if issue in REFUND_ISSUES and run.data("get_payments"):
        captured = total(p["payment_value"] for p in run.data("get_payments")["payments"])
        require(refund <= captured, "REFUND_ABOVE_CAPTURED")
    if issue == "insufficient_evidence":
        require(output["assessment"]["confidence"] <= 0.5, "CONFIDENCE_TOO_HIGH")
    return problems


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinator: investigate -> policy -> draft -> verify (downgrade when a check fails)."""
    order_ids = case.get("referenced_order_ids") or []
    run = CaseRun(case, gateway, trace, order_ids[0] if order_ids else "")
    if run.order_id:
        finding = await investigate(run)
    else:
        finding = Finding("insufficient_evidence", cause="NO_ORDER_REFERENCED")

    rule = RULES.get(finding.issue)  # None for insufficient_evidence: no policy applies
    if rule and not await policy_agent(run, rule.topic, rule.policy_key, "APPLY_POLICY"):
        rule, finding = None, Finding("insufficient_evidence", cause="POLICY_RULE_MISSING")
    if rule:
        output = build_output(run, finding)
    else:
        output = downgraded_output(run, finding.cause or "UNDETERMINED")

    run.assign("verifier", "VERIFY_DRAFT")
    problems = verify(run, output) if run.evidence else []
    if problems:
        output = downgraded_output(run, problems[0])
    trace.emit(case_id=run.case_id, event_type="verification_completed", actor="verifier",
               target="coordinator", decision_code=problems[0] if problems else "PASS",
               evidence_refs=output["evidence_refs"][:20])
    return output
