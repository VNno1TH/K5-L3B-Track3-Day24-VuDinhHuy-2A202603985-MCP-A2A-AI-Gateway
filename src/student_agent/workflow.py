from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .resilience import ResilientGateway
from .trace import TraceWriter

EPS = 0.011


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("T", " ").replace("Z", ""))


def _money(value: float) -> float:
    return round(value + 1e-9, 2)


@dataclass
class Ctx:
    """Per-case state shared by the agents. Evidence is only ever stored from gateway results."""

    case: dict[str, Any]
    gateway: ResilientGateway
    trace: TraceWriter
    order_id: str | None
    refs: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    @property
    def cid(self) -> str:
        return self.case["case_id"]

    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(
            case_id=self.cid,
            event_type="task_assigned",
            actor="coordinator",
            target=agent,
            decision_code=code,
        )

    def handoff(self, agent: str, code: str) -> None:
        self.trace.emit(
            case_id=self.cid,
            event_type="handoff",
            actor=agent,
            target="coordinator",
            decision_code=code,
        )

    async def fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any] | None:
        """Call one MCP tool on behalf of `agent`; None when the source stays unreachable."""
        outcome = await self.gateway.try_call(tool, case_id=self.cid, **args)
        if not outcome.ok or outcome.evidence is None:
            self.missing.append(tool)
            return None
        evidence = outcome.evidence
        ref = evidence["evidence_ref"]
        if ref not in self.refs:
            self.refs.append(ref)
        self.trace.emit(
            case_id=self.cid,
            event_type="tool_result_consumed",
            actor=agent,
            tool_name=tool,
            evidence_refs=[ref],
        )
        return evidence


# --------------------------------------------------------------------------- agents


async def order_agent(ctx: Ctx, *, want_items: bool) -> dict[str, Any]:
    ctx.assign("order-agent", "LOOKUP_ORDER")
    order_ev = await ctx.fetch("order-agent", "get_order", order_id=ctx.order_id or "")
    result: dict[str, Any] = {"order_ev": order_ev, "order": None, "items": [], "items_ev": None}
    if order_ev is not None and order_ev["data"].get("found", True):
        result["order"] = order_ev["data"]
        if want_items:
            items_ev = await ctx.fetch("order-agent", "get_order_items", order_id=ctx.order_id or "")
            result["items_ev"] = items_ev
            if items_ev is not None:
                result["items"] = items_ev["data"].get("items", [])
        ctx.handoff("order-agent", "ORDER_FOUND")
    else:
        ctx.handoff("order-agent", "ORDER_NOT_FOUND" if order_ev else "ORDER_UNREACHABLE")
    return result


async def payment_agent(ctx: Ctx) -> list[dict[str, Any]] | None:
    ctx.assign("payment-agent", "CHECK_PAYMENTS")
    ev = await ctx.fetch("payment-agent", "get_payments", order_id=ctx.order_id or "")
    if ev is None:
        ctx.handoff("payment-agent", "PAYMENTS_UNREACHABLE")
        return None
    payments = [p for p in ev["data"].get("payments", []) if p.get("status") == "captured"]
    ctx.handoff("payment-agent", "PAYMENTS_READ")
    return payments


async def shipment_agent(ctx: Ctx) -> dict[str, Any] | None:
    ctx.assign("shipment-agent", "CHECK_SHIPMENT")
    ev = await ctx.fetch("shipment-agent", "get_shipment", order_id=ctx.order_id or "")
    if ev is None:
        ctx.handoff("shipment-agent", "SHIPMENT_UNREACHABLE")
        return None
    ctx.handoff("shipment-agent", "SHIPMENT_READ" if ev["data"].get("found", True) else "NO_SHIPMENT")
    return ev["data"] if ev["data"].get("found", True) else {}


async def refund_agent(ctx: Ctx) -> list[dict[str, Any]] | None:
    ctx.assign("refund-agent", "CHECK_REFUNDS")
    ev = await ctx.fetch("refund-agent", "get_refunds", order_id=ctx.order_id or "")
    if ev is None:
        ctx.handoff("refund-agent", "REFUNDS_UNREACHABLE")
        return None
    ctx.handoff("refund-agent", "REFUNDS_READ")
    return ev["data"].get("refunds", [])


async def policy_agent(ctx: Ctx, topic: str, code: str) -> dict[str, Any] | None:
    ctx.assign("policy-agent", f"LOOKUP_POLICY_{topic.upper()}")
    ev = await ctx.fetch("policy-agent", "get_policy", topic=topic)
    if ev is None:
        ctx.handoff("policy-agent", "POLICY_UNREACHABLE")
        return None
    ctx.trace.emit(
        case_id=ctx.cid,
        event_type="policy_decided",
        actor="policy-agent",
        decision_code=code,
        evidence_refs=[ev["evidence_ref"]],
    )
    ctx.handoff("policy-agent", "POLICY_APPLIED")
    return ev["data"]


# --------------------------------------------------------------------------- output


def _draft(
    ctx: Ctx,
    issue: str,
    status: str,
    confidence: float,
    *,
    causes: list[str],
    parties: list[tuple[str, str | None]],
    lines: list[tuple[str, float, str | None]] | None = None,
    actions: list[str] | None = None,
    entities: dict[str, list[str]] | None = None,
    conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    lines = lines or []
    ent = {"order_ids": [], "item_ids": [], "seller_ids": [], "payment_references": [], "shipment_ids": []}
    ent.update(entities or {})
    for key, values in ent.items():
        ent[key] = list(dict.fromkeys(v for v in values if v))
    return {
        "schema_version": "day24-l3a-output-v2",
        "case_id": ctx.cid,
        "assessment": {"primary_issue": issue, "case_status": status, "confidence": confidence},
        "affected_entities": ent,
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": c, "rank": i + 1} for i, c in enumerate(causes)],
            "responsible_parties": [{"party_type": t, "party_id": i} for t, i in parties],
        },
        "evidence_refs": list(ctx.refs),
        "data_conflicts": conflicts or [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _money(sum(a for _, a, _ in lines)),
            "refund_lines": [
                {"reason_code": r, "amount_brl": _money(a), "entity_id": e} for r, a, e in lines
            ],
        },
        "resolution_actions": actions or [],
    }


def _degraded(ctx: Ctx, why: str, entities: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Some source stayed unreachable: keep the evidence we have, do not guess the rest."""
    out = _draft(
        ctx,
        "insufficient_evidence",
        "needs_investigation",
        0.3,
        causes=[why],
        parties=[("unknown", None)],
        actions=["ESCALATE_FOR_MANUAL_REVIEW"],
        entities=entities or {"order_ids": [ctx.order_id or ""]},
    )
    return out


# --------------------------------------------------------------------------- verifier


def verify(ctx: Ctx, out: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Cross-check the draft. A failed check downgrades the conclusion, it never patches it."""
    a = out["assessment"]
    fin = out["financial_resolution"]
    problem: str | None = None
    if abs(sum(line["amount_brl"] for line in fin["refund_lines"]) - fin["recommended_refund_brl"]) > EPS:
        problem = "REFUND_LINES_TOTAL_MISMATCH"
    elif not set(out["evidence_refs"]) <= set(ctx.refs):
        problem = "EVIDENCE_REF_NOT_FROM_CASE"
    elif not out["evidence_refs"]:
        problem = "NO_EVIDENCE_CITED"
    elif a["case_status"] == "no_action" and fin["recommended_refund_brl"] > 0:
        problem = "NO_ACTION_WITH_REFUND"
    elif a["case_status"] == "action_required" and not out["resolution_actions"]:
        problem = "ACTION_REQUIRED_WITHOUT_ACTION"
    elif a["primary_issue"] == "insufficient_evidence" and (
        a["confidence"] > 0.5 or fin["recommended_refund_brl"] > 0
    ):
        problem = "INSUFFICIENT_EVIDENCE_OVERCONFIDENT"
    elif not 0 <= a["confidence"] <= 1:
        problem = "CONFIDENCE_OUT_OF_RANGE"
    elif ctx.order_id and ctx.order_id not in out["affected_entities"]["order_ids"]:
        problem = "ORDER_NOT_IN_ENTITIES"
    if problem is None:
        return out, "PASS"
    downgraded = _degraded(ctx, problem)
    downgraded["evidence_refs"] = [r for r in ctx.refs]
    return downgraded, problem


# --------------------------------------------------------------------------- coordinator


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    ids = case.get("referenced_order_ids") or []
    ctx = Ctx(case, gateway, trace, ids[0] if ids else None)

    if ctx.order_id is None:
        # Nothing to look up: no evidence can be cited, so the cheapest honest answer is
        # to let the CLI write its insufficient_evidence fallback.
        raise ValueError("case references no order")

    out = await _investigate(ctx)
    out, verdict = verify(ctx, out)
    ctx.assign("verifier", "VERIFY_DRAFT")
    trace.emit(
        case_id=ctx.cid,
        event_type="verification_completed",
        actor="verifier",
        decision_code=verdict,
        evidence_refs=list(out["evidence_refs"]),
    )
    return out


async def _investigate(ctx: Ctx) -> dict[str, Any]:
    oid = ctx.order_id or ""
    # The order decides which specialists are needed; unneeded tools are not called.
    first = await order_agent(ctx, want_items=False)
    order = first["order"]
    if order is None:
        if first["order_ev"] is None:
            return _degraded(ctx, "ORDER_SOURCE_UNREACHABLE")
        return _draft(
            ctx,
            "insufficient_evidence",
            "needs_investigation",
            0.5,
            causes=["ORDER_NOT_FOUND"],
            parties=[("unknown", None)],
            actions=["REQUEST_ORDER_DETAILS_FROM_CUSTOMER"],
            entities={"order_ids": [oid]},
        )

    status = order.get("order_status")
    if status in ("canceled", "unavailable"):
        return await _paid_but_not_fulfilled(ctx, status)
    return await _delivered_flow(ctx, order)


async def _paid_but_not_fulfilled(ctx: Ctx, status: str) -> dict[str, Any]:
    oid = ctx.order_id or ""
    payments, refunds = await asyncio.gather(payment_agent(ctx), refund_agent(ctx))
    ents = {"order_ids": [oid]}
    if payments is None or refunds is None:
        return _degraded(ctx, "SOURCE_UNREACHABLE", ents)
    if status == "unavailable":
        items = await ctx.fetch("order-agent", "get_order_items", order_id=oid)
        if items is None:
            return _degraded(ctx, "SOURCE_UNREACHABLE", ents)
    paid = _money(sum(p["payment_value"] for p in payments))
    ents["payment_references"] = [p["payment_reference"] for p in payments]
    open_refunds = [r for r in refunds if r["status"] in ("pending", "failed")]

    if open_refunds:
        refund = open_refunds[0]
        ents["payment_references"] = [refund["payment_reference"]]
        policy = await policy_agent(ctx, "refund_sla", "APPLY_REFUND_SLA")
        if policy is None:
            return _degraded(ctx, "POLICY_UNREACHABLE", ents)
        if refund["status"] == "pending":
            return _draft(
                ctx,
                "refund_pending",
                "no_action",
                0.9,
                causes=["REFUND_PENDING_WITHIN_SLA"],
                parties=[("platform", None)],
                actions=["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"],
                entities=ents,
            )
        return _draft(
            ctx,
            "refund_failed",
            "action_required",
            0.9,
            causes=["REFUND_FAILED_AT_PAYMENT_PROVIDER"],
            parties=[("payment_provider", None)],
            lines=[("REFUND_REISSUE", refund["amount"], refund["refund_id"])],
            actions=["REISSUE_FULL_REFUND"],
            entities=ents,
        )

    policy = await policy_agent(ctx, "refund", "APPLY_REFUND_POLICY")
    if policy is None:
        return _degraded(ctx, "POLICY_UNREACHABLE", ents)
    issue = "canceled_order_paid" if status == "canceled" else "unavailable_order_paid"
    cause = "ORDER_CANCELED_AFTER_PAYMENT" if status == "canceled" else "ORDER_UNAVAILABLE_AFTER_PAYMENT"
    return _draft(
        ctx,
        issue,
        "action_required",
        0.92,
        causes=[cause],
        parties=[("platform", None)],
        lines=[("REFUND_CAPTURED_AMOUNT", paid, oid)],
        actions=["ISSUE_FULL_REFUND"],
        entities=ents,
    )


def _payment_verdict(
    payments: list[dict[str, Any]], items: list[dict[str, Any]]
) -> tuple[str, float, dict[str, Any] | None]:
    """Return (kind, amount, payment) with kind in duplicate / mismatch / split / ok."""
    expected = _money(sum(i["price"] + i["freight_value"] for i in items))
    paid = _money(sum(p["payment_value"] for p in payments))
    seen: dict[tuple[str, float], dict[str, Any]] = {}
    for p in payments:
        key = (p["authorization_id"], p["payment_value"])
        if key in seen:
            return "duplicate", p["payment_value"], p
        seen[key] = p
    if paid > expected + EPS:
        return "mismatch", _money(paid - expected), payments[-1]
    if len(payments) > 1 and abs(paid - expected) <= EPS:
        return "split", 0.0, None
    return "ok", 0.0, None


async def _delivered_flow(ctx: Ctx, order: dict[str, Any]) -> dict[str, Any]:
    oid = ctx.order_id or ""
    items_ev, payments, shipment = await asyncio.gather(
        ctx.fetch("order-agent", "get_order_items", order_id=oid), payment_agent(ctx), shipment_agent(ctx)
    )
    ents: dict[str, list[str]] = {"order_ids": [oid]}
    if items_ev is None or payments is None or shipment is None:
        return _degraded(ctx, "SOURCE_UNREACHABLE", ents)
    items = items_ev["data"].get("items", [])
    ents["item_ids"] = [i["item_id"] for i in items]
    ents["seller_ids"] = [i["seller_id"] for i in items]
    ents["payment_references"] = [p["payment_reference"] for p in payments]
    ents["shipment_ids"] = [shipment.get("shipment_id", "")]
    seller = ents["seller_ids"][0] if ents["seller_ids"] else None

    kind, amount, dup = _payment_verdict(payments, items)
    if kind != "ok":
        policy = await policy_agent(ctx, "payments", "APPLY_PAYMENT_POLICY")
        if policy is None:
            return _degraded(ctx, "POLICY_UNREACHABLE", ents)
        if kind == "split":
            return _draft(
                ctx, "valid_split_payment", "no_action", 0.9,
                causes=["SPLIT_PAYMENT_SUM_MATCHES_ORDER_TOTAL"],
                parties=[("unknown", None)], entities=ents,
            )
        assert dup is not None
        if kind == "duplicate":
            ents["payment_references"] = [dup["payment_reference"]]
            return _draft(
                ctx, "duplicate_charge", "action_required", 0.93,
                causes=["DUPLICATE_CAPTURE_SAME_AUTHORIZATION"],
                parties=[("payment_provider", None)],
                lines=[("REFUND_DUPLICATE_CAPTURE", amount, dup["payment_reference"])],
                actions=["REFUND_DUPLICATE_CAPTURE"], entities=ents,
            )
        return _draft(
            ctx, "payment_mismatch", "action_required", 0.9,
            causes=["CAPTURED_TOTAL_ABOVE_ORDER_TOTAL"],
            parties=[("platform", None)],
            lines=[("REFUND_OVERCHARGE", amount, dup["payment_reference"])],
            actions=["REFUND_OVERCHARGE_DIFFERENCE"], entities=ents,
        )

    # Delivery: carrier tracking (shipment) is authoritative over the order record, but only
    # when the two disagree do we need the data_sources policy to justify the choice.
    conflicts: list[dict[str, Any]] = []
    ship_delivered = _dt(shipment.get("delivered_at"))
    order_delivered = _dt(order.get("order_delivered_customer_date"))
    delivered = ship_delivered or order_delivered
    if ship_delivered and order_delivered and ship_delivered != order_delivered:
        sources = await policy_agent(ctx, "data_sources", "APPLY_SOURCE_PRECEDENCE")
        if sources is None:
            return _degraded(ctx, "POLICY_UNREACHABLE", ents)
        conflicts.append(
            {
                "field": "delivered_at",
                "sources": ["order", "shipment"],
                "selected_source": "shipment",
                "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE",
            }
        )
    estimated = _dt(shipment.get("estimated_delivery_date") or order.get("order_estimated_delivery_date"))
    policy = await policy_agent(ctx, "late_delivery", "APPLY_LATE_DELIVERY_POLICY")
    if policy is None:
        return _degraded(ctx, "POLICY_UNREACHABLE", ents)

    late = bool(delivered and estimated and delivered.date() > estimated.date())
    if not late:
        return _draft(
            ctx, "unsupported_claim", "no_action", 0.88,
            causes=["DELIVERED_ON_TIME_PER_CARRIER_TRACKING"],
            parties=[("customer", None)], entities=ents, conflicts=conflicts,
        )

    handed = _dt(shipment.get("handed_to_carrier_at"))
    limits = [d for d in (_dt(i.get("shipping_limit_date")) for i in items) if d]
    freight = _money(sum(i["freight_value"] for i in items))
    if handed and limits and handed > max(limits):
        issue, cause, party = "late_delivery_seller", "SELLER_HANDED_TO_CARRIER_LATE", ("seller", seller)
    else:
        issue, cause = "late_delivery_logistics", "CARRIER_DELIVERED_LATE"
        party = ("logistics_provider", shipment.get("carrier_id"))
    return _draft(
        ctx, issue, "action_required", 0.92,
        causes=[cause], parties=[party],
        lines=[("REFUND_FREIGHT_LATE_DELIVERY", freight, oid)],
        actions=["REFUND_FREIGHT"], entities=ents, conflicts=conflicts,
    )
