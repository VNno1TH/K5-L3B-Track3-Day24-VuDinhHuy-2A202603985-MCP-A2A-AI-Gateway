from __future__ import annotations

import asyncio
import functools
import json
from pathlib import Path

import pytest
from advanced.case_review.server import create_server
from mcp import Client

REF_OK = "ev_MOCK_" + "a" * 24
REF_ORPHAN = "ev_MOCK_" + "b" * 24


def sync(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    output = {
        "schema_version": "day24-l3a-output-v2",
        "case_id": "L3A_MOCK_001",
        "assessment": {
            "primary_issue": "duplicate_charge",
            "case_status": "action_required",
            "confidence": 0.9,
        },
        "root_cause_analysis": {
            "ranked_causes": [],
            "responsible_parties": [{"party_type": "platform", "party_id": None}],
        },
        "evidence_refs": [REF_OK, REF_ORPHAN],
        "data_conflicts": [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": 10.0,
            "refund_lines": [{"reason_code": "X_Y_Z", "amount_brl": 10.0, "entity_id": "o1"}],
        },
        "resolution_actions": ["REFUND"],
    }
    (tmp_path / "outputs" / "L3A_MOCK_001.json").write_text(json.dumps(output))
    events = [
        {
            "case_id": "L3A_MOCK_001",
            "event_type": "task_assigned",
            "actor": "coordinator",
            "target": "payment-agent",
            "decision_code": "CHECK_PAYMENTS",
            "occurred_at": "t1",
        },
        {
            "case_id": "L3A_MOCK_001",
            "event_type": "tool_result_consumed",
            "actor": "payment-agent",
            "evidence_refs": [REF_OK],
            "occurred_at": "t2",
        },
        {"case_id": "OTHER_CASE", "event_type": "handoff", "actor": "x", "occurred_at": "t3"},
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text("\n".join(json.dumps(e) for e in events))
    return tmp_path


@sync
async def test_tools_and_ui_metadata(root: Path) -> None:
    async with Client(create_server(root)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {"review_case", "flag_case", "list_cases", "list_flagged"}
        assert tools["review_case"].meta["ui"]["resourceUri"] == "ui://case-review/review.html"
        assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]
        resource = (await client.read_resource("ui://case-review/review.html")).contents[0]
        assert resource.mime_type == "text/html;profile=mcp-app"
        assert "ui/initialize" in resource.text


@sync
async def test_review_detects_unlinked_evidence(root: Path) -> None:
    async with Client(create_server(root)) as client:
        result = await client.call_tool("review_case", {"case_id": "L3A_MOCK_001"})
        data = result.structured_content
        assert data["unlinked_evidence"] == [REF_ORPHAN]
        linked = {e["evidence_ref"]: e["consumed_by"] for e in data["evidence"]}
        assert linked[REF_OK] == ["payment-agent"]
        assert len(data["timeline"]) == 2  # the other case's event is excluded
        assert "UNLINKED" in result.content[0].text


@pytest.mark.parametrize("bad", ["../secrets", "L3A/../x", "a", "L3A_MOCK_999"])
@sync
async def test_bad_case_id_is_rejected(root: Path, bad: str) -> None:
    async with Client(create_server(root)) as client:
        result = await client.call_tool("review_case", {"case_id": bad})
        assert result.is_error


@sync
async def test_flag_case_is_idempotent_and_does_not_touch_outputs(root: Path) -> None:
    before = (root / "outputs" / "L3A_MOCK_001.json").read_text()
    async with Client(create_server(root)) as client:
        first = await client.call_tool(
            "flag_case", {"case_id": "L3A_MOCK_001", "reason_code": "LOW_CONFIDENCE"}
        )
        second = await client.call_tool(
            "flag_case", {"case_id": "L3A_MOCK_001", "reason_code": "LOW_CONFIDENCE"}
        )
        assert first.structured_content["created"] is True
        assert second.structured_content["created"] is False
        bad = await client.call_tool(
            "flag_case", {"case_id": "L3A_MOCK_001", "reason_code": "bad code"}
        )
        assert bad.is_error
        flagged = await client.call_tool("list_flagged", {})
        assert len(flagged.structured_content["flags"]) == 1
    lines = (root / "review" / "flags.jsonl").read_text().strip().splitlines()
    assert len(lines) == 1
    assert (root / "outputs" / "L3A_MOCK_001.json").read_text() == before
