from __future__ import annotations

import asyncio
import functools
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from advanced.agui.agent import AguiAgent, AttemptCounter
from ag_ui.core import RunAgentInput

from student_agent.contracts import Contracts
from student_agent.resilience import ResilientGateway, RetryPolicy
from student_agent.workflow import solve_case

ROOT = Path(__file__).resolve().parents[2]
CASE = "L3A_MOCK_001"
ORDER = "o" * 32


def sync(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        return asyncio.run(fn(*a, **k))

    return wrapper


class FakeSource:
    """Evidence source for a canceled order; optionally fails the first call of each tool."""

    def __init__(self, flaky: bool = False) -> None:
        self.flaky = flaky
        self.seen: set[str] = set()
        self.n = 0

    async def list_tools(self) -> list[str]:
        return []

    async def call(self, tool_name: str, *, case_id: str, **args: str) -> dict[str, Any]:
        if self.flaky and tool_name not in self.seen:
            self.seen.add(tool_name)
            raise RuntimeError("503 service unavailable, try again")
        self.n += 1
        data: dict[str, Any] = {
            "get_order": {"order_id": ORDER, "order_status": "canceled"},
            "get_payments": {
                "found": True,
                "payments": [
                    {
                        "payment_reference": "pay_1",
                        "authorization_id": "auth_1",
                        "payment_value": 50.0,
                        "status": "captured",
                    }
                ],
            },
            "get_refunds": {"found": True, "refunds": []},
            "get_policy": {"topic": args.get("topic", "")},
        }[tool_name]
        return {
            "schema_version": "day24-mcp-evidence-v1",
            "evidence_ref": f"ev_MOCK_{'x' * 20}{self.n:04d}",
            "domain": "order",
            "data": data,
        }


def make_root(tmp_path: Path) -> Path:
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / f"{CASE}.json").write_text(
        json.dumps({"case_id": CASE, "referenced_order_ids": [ORDER], "customer_message": "x"})
    )
    return tmp_path


def make_agent(tmp_path: Path, solver: Any = solve_case, flaky: bool = False) -> AguiAgent:
    @asynccontextmanager
    async def factory():
        counter = AttemptCounter(FakeSource(flaky))
        gateway = ResilientGateway(counter, RetryPolicy(base_delay=0.0, jitter=0.0))
        gateway.attempt_counter = counter
        yield gateway

    return AguiAgent(
        make_root(tmp_path),
        solver,
        factory,
        tmp_path / "agui-trace.jsonl",
        Contracts(ROOT / "contracts" / "schemas"),
    )


def run_input(thread: str, **kw: Any) -> RunAgentInput:
    return RunAgentInput(
        thread_id=thread,
        run_id="r1",
        state={},
        messages=kw.pop("messages", []),
        tools=[],
        context=[],
        forwarded_props=kw.pop("forwarded_props", {}),
    )


async def collect(agent: AguiAgent, inp: RunAgentInput) -> list[Any]:
    return [e async for e in agent.run(inp)]


def investigate(agent: AguiAgent, thread: str = "t1") -> list[Any]:
    return asyncio.run(
        collect(
            agent, run_input(thread, forwarded_props={"action": "investigate", "case_id": CASE})
        )
    )


def kinds(events: list[Any]) -> list[str]:
    return [e.type.value for e in events]


def test_event_order_rules(tmp_path: Path) -> None:
    events = investigate(make_agent(tmp_path))
    k = kinds(events)
    assert k[0] == "RUN_STARTED" and k[-1] == "RUN_FINISHED" and "RUN_ERROR" not in k
    # text message: START -> CONTENT+ -> END with one messageId
    start = next(e for e in events if e.type.value == "TEXT_MESSAGE_START")
    ids = {e.message_id for e in events if e.type.value.startswith("TEXT_MESSAGE")}
    assert ids == {start.message_id}
    assert (
        k.index("TEXT_MESSAGE_START")
        < k.index("TEXT_MESSAGE_CONTENT")
        < k.index("TEXT_MESSAGE_END")
    )
    # every tool call has START, ARGS, END, RESULT in that order
    tool_ids = {e.tool_call_id for e in events if e.type.value == "TOOL_CALL_START"}
    assert tool_ids
    for tid in tool_ids:
        seq = [e.type.value for e in events if getattr(e, "tool_call_id", None) == tid]
        assert seq == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"]
    # steps match by name
    started = sorted(e.step_name for e in events if e.type.value == "STEP_STARTED")
    finished = sorted(e.step_name for e in events if e.type.value == "STEP_FINISHED")
    assert started == finished and started
    # tool results carry a summary only, never the raw data
    for e in events:
        if e.type.value == "TOOL_CALL_RESULT":
            assert set(json.loads(e.content)) <= {
                "evidence_ref",
                "domain",
                "found",
                "retries",
                "error",
            }


def apply(state: dict[str, Any], ops: list[dict[str, Any]]) -> None:
    for op in ops:
        *parents, key = op["path"].split("/")[1:]
        node = state
        for p in parents:
            node = node[p]
        if op["op"] == "add" and key == "-":
            node.append(op["value"])
        else:
            node[key] = op["value"]


def test_state_reconstruction(tmp_path: Path) -> None:
    events = investigate(make_agent(tmp_path))
    state: dict[str, Any] = {}
    for e in events:
        if e.type.value == "STATE_SNAPSHOT":
            state = json.loads(json.dumps(e.snapshot))
        elif e.type.value == "STATE_DELTA":
            apply(state, [op.model_dump() for op in e.delta])
    assert state["status"] == "done"
    assert state["output"]["case_id"] == CASE
    types = {t["event_type"] for t in state["timeline"]}
    assert {
        "case_received",
        "task_assigned",
        "handoff",
        "verification_completed",
        "case_finalized",
    } <= types


def test_follow_up_question_uses_existing_output(tmp_path: Path) -> None:
    agent = make_agent(tmp_path)
    investigate(agent, "t2")
    events = asyncio.run(
        collect(
            agent,
            run_input(
                "t2", messages=[{"id": "m1", "role": "user", "content": "How much is the refund?"}]
            ),
        )
    )
    text = "".join(e.delta for e in events if e.type.value == "TEXT_MESSAGE_CONTENT")
    assert "50.0 BRL" in text
    fresh = asyncio.run(
        collect(
            agent,
            run_input(
                "other",
                messages=[{"id": "m1", "role": "user", "content": "How much is the refund?"}],
            ),
        )
    )
    assert "No investigation" in "".join(
        e.delta for e in fresh if e.type.value == "TEXT_MESSAGE_CONTENT"
    )


def test_solver_error_becomes_run_error(tmp_path: Path) -> None:
    async def broken(case: Any, gateway: Any, trace: Any) -> dict[str, Any]:
        raise NotImplementedError("not written yet")

    k = kinds(investigate(make_agent(tmp_path, broken)))
    assert k[0] == "RUN_STARTED" and k[-1] == "RUN_ERROR" and "RUN_FINISHED" not in k


def test_unknown_case_becomes_run_error(tmp_path: Path) -> None:
    agent = make_agent(tmp_path)
    events = asyncio.run(
        collect(agent, run_input("t", forwarded_props={"action": "investigate", "case_id": "../x"}))
    )
    assert kinds(events)[-1] == "RUN_ERROR"


def test_retried_tool_call_is_visible_and_run_finishes(tmp_path: Path) -> None:
    events = investigate(make_agent(tmp_path, flaky=True))
    results = [json.loads(e.content) for e in events if e.type.value == "TOOL_CALL_RESULT"]
    # FakeSource fails the first attempt of every tool: each call retried exactly once,
    # even though several run in parallel.
    assert results and all(r["retries"] == 1 for r in results)
    assert kinds(events)[-1] == "RUN_FINISHED"
