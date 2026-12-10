"""MCP Apps server `case-review`: a human review screen over outputs/ and traces/.

Read-only on outputs/ and traces/. It never calls the Evidence Gateway and never creates
an `ev_...` reference. The only thing it writes is review/flags.jsonl.

Run (stdio):            python -m advanced.case_review.server
Run (streamable HTTP):  python -m advanced.case_review.server --http 8002
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

REASON_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
UI_URI = "ui://case-review/review.html"
HTML_PATH = Path(__file__).with_name("review.html")


def _case_id(value: str) -> str:
    if not isinstance(value, str) or not CASE_ID_PATTERN.fullmatch(value):
        raise ValueError("invalid case_id")
    return value


def load_output(root: Path, case_id: str) -> dict[str, Any]:
    path = root / "outputs" / f"{_case_id(case_id)}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"no output for {case_id}") from None


def load_timeline(root: Path, case_id: str) -> list[dict[str, Any]]:
    path = root / "traces" / "trace.jsonl"
    events: list[dict[str, Any]] = []
    if not path.is_file():
        return events
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("case_id") == case_id:
            events.append(event)
    return events


def link_evidence(output: dict[str, Any], timeline: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """For every cited ref, the agents that consumed it; empty list means 'not linked'."""
    consumers: dict[str, list[str]] = {}
    for event in timeline:
        if event.get("event_type") != "tool_result_consumed":
            continue
        for ref in event.get("evidence_refs", []):
            actors = consumers.setdefault(ref, [])
            if event["actor"] not in actors:
                actors.append(event["actor"])
    return [
        {"evidence_ref": ref, "consumed_by": consumers.get(ref, []), "linked": ref in consumers}
        for ref in output.get("evidence_refs", [])
    ]


def build_review(root: Path, case_id: str) -> dict[str, Any]:
    output = load_output(root, case_id)
    timeline = load_timeline(root, case_id)
    evidence = link_evidence(output, timeline)
    return {
        "case_id": case_id,
        "assessment": output["assessment"],
        "recommended_refund_brl": output["financial_resolution"]["recommended_refund_brl"],
        "refund_lines": output["financial_resolution"]["refund_lines"],
        "responsible_parties": output["root_cause_analysis"]["responsible_parties"],
        "data_conflicts": output["data_conflicts"],
        "resolution_actions": output["resolution_actions"],
        "timeline": [
            {
                "actor": e["actor"],
                "event_type": e["event_type"],
                "decision_code": e.get("decision_code"),
                "target": e.get("target"),
                "occurred_at": e["occurred_at"],
            }
            for e in timeline
        ],
        "evidence": evidence,
        "unlinked_evidence": [e["evidence_ref"] for e in evidence if not e["linked"]],
        "flags": [f for f in read_flags(root) if f["case_id"] == case_id],
    }


def read_flags(root: Path) -> list[dict[str, Any]]:
    path = root / "review" / "flags.jsonl"
    if not path.is_file():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def add_flag(root: Path, case_id: str, reason_code: str) -> tuple[dict[str, Any], bool]:
    """Idempotent on (case_id, reason_code). Returns (flag, created)."""
    case_id = _case_id(case_id)
    if not isinstance(reason_code, str) or not REASON_PATTERN.fullmatch(reason_code):
        raise ValueError("invalid reason_code")
    load_output(root, case_id)  # only existing cases can be flagged
    for flag in read_flags(root):
        if flag["case_id"] == case_id and flag["reason_code"] == reason_code:
            return flag, False
    flag = {"case_id": case_id, "reason_code": reason_code}
    path = root / "review" / "flags.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(flag) + "\n")
    return flag, True


def create_server(root: Path | None = None) -> MCPServer:
    base = (root or Path.cwd()).resolve()
    apps = Apps()

    def review_text(review: dict[str, Any]) -> str:
        a = review["assessment"]
        text = (
            f"{review['case_id']}: {a['primary_issue']} ({a['case_status']}, confidence "
            f"{a['confidence']}); refund {review['recommended_refund_brl']} BRL; "
            f"{len(review['timeline'])} trace events; {len(review['evidence'])} evidence refs"
        )
        if review["unlinked_evidence"]:
            text += f"; UNLINKED refs: {', '.join(review['unlinked_evidence'])}"
        return text

    @apps.tool(
        resource_uri=UI_URI,
        name="review_case",
        description="Show one case: conclusion, refund, trace timeline, evidence consumers.",
    )
    def review_case(case_id: str) -> CallToolResult:
        review = build_review(base, case_id)
        return CallToolResult(
            content=[TextContent(type="text", text=review_text(review))], structured_content=review
        )

    @apps.tool(
        resource_uri=UI_URI,
        visibility=["app"],
        name="flag_case",
        description="Mark a case for a second look. Idempotent per (case_id, reason_code).",
    )
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        flag, created = add_flag(base, case_id, reason_code)
        verb = "flagged" if created else "already flagged"
        text = f"{verb}: {flag['case_id']} {flag['reason_code']}"
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content={**flag, "created": created},
        )

    apps.add_html_resource(UI_URI, HTML_PATH.read_text(encoding="utf-8"), name="case-review")
    server = MCPServer("case-review", extensions=[apps])

    @server.tool(name="list_cases", description="List the case ids that have an output.")
    def list_cases() -> dict[str, Any]:
        return {"case_ids": sorted(p.stem for p in (base / "outputs").glob("*.json"))}

    @server.tool(name="list_flagged", description="List cases flagged for a second look.")
    def list_flagged() -> dict[str, Any]:
        return {"flags": read_flags(base)}

    return server


def http_app(root: Path | None = None, origins: list[str] | None = None):  # type: ignore[no-untyped-def]
    """Streamable HTTP app with CORS for a browser host (e.g. ext-apps basic-host on :8080)."""
    from starlette.middleware.cors import CORSMiddleware

    app = create_server(root).streamable_http_app()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins or ["http://localhost:8080", "http://127.0.0.1:8080"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["mcp-session-id"],
    )
    return app


if __name__ == "__main__":
    if "--http" in sys.argv:
        import uvicorn

        port = int(sys.argv[sys.argv.index("--http") + 1])
        uvicorn.run(http_app(), host="127.0.0.1", port=port)
    else:
        create_server().run()
