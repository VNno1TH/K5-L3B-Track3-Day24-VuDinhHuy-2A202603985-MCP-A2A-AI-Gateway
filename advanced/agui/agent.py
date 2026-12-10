"""AG-UI backend: streams a real `solve_case` run as AG-UI events and answers follow-ups.

`solve_case` is not modified. A gateway wrapper turns every MCP call into TOOL_CALL_* events and
a trace wrapper turns every trace event into STEP_* / STATE_DELTA events. Nothing here sends
prompts, keys or raw tool data to the frontend: TOOL_CALL_RESULT carries only
{evidence_ref, domain, found, retries}.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

from ag_ui.core import (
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

from student_agent.cases import CASE_ID_PATTERN
from student_agent.resilience import GatewayError, ToolOutcome
from student_agent.trace import TraceWriter

Solver = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]
GatewayFactory = Callable[[], AbstractAsyncContextManager[Any]]
_DONE = object()


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class AttemptCounter:
    """Wraps the raw evidence source and counts server attempts per (case, tool, args).

    Lets ObservingGateway report how many retries *this* call needed, even when several calls
    run in parallel (the shared retry counter of ResilientGateway cannot tell them apart).
    """

    def __init__(self, source: Any) -> None:
        self._source = source
        self._attempts: dict[str, int] = {}

    @staticmethod
    def _key(case_id: str, tool_name: str, args: dict[str, Any]) -> str:
        return json.dumps([case_id, tool_name, sorted(args.items())])

    async def list_tools(self) -> list[str]:
        return await self._source.list_tools()

    async def call(self, tool_name: str, *, case_id: str, **args: str) -> dict[str, Any]:
        key = self._key(case_id, tool_name, args)
        self._attempts[key] = self._attempts.get(key, 0) + 1
        return await self._source.call(tool_name, case_id=case_id, **args)

    def attempts(self, case_id: str, tool_name: str, args: dict[str, Any]) -> int:
        return self._attempts.get(self._key(case_id, tool_name, args), 0)


class ObservingGateway:
    """Same call()/try_call() interface as ResilientGateway; reports each call to a queue."""

    def __init__(self, inner: Any, queue: asyncio.Queue[Any]) -> None:
        self._inner = inner
        self._queue = queue

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    def _retries(self, case_id: str, tool_name: str, args: dict[str, Any]) -> int:
        counter = getattr(self._inner, "attempt_counter", None)
        if counter is not None:
            return max(0, counter.attempts(case_id, tool_name, args) - 1)
        return 0

    async def call(self, tool_name: str, *, case_id: str, **args: str) -> dict[str, Any]:
        call_id = _id("tc")
        self._queue.put_nowait(ToolCallStartEvent(tool_call_id=call_id, tool_call_name=tool_name))
        self._queue.put_nowait(ToolCallArgsEvent(tool_call_id=call_id, delta=json.dumps(args)))
        self._queue.put_nowait(ToolCallEndEvent(tool_call_id=call_id))
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **args)
        except GatewayError as exc:
            summary = {
                "error": exc.kind.value if hasattr(exc.kind, "value") else str(exc.kind),
                "retries": self._retries(case_id, tool_name, args),
            }
            self._queue.put_nowait(
                ToolCallResultEvent(
                    message_id=_id("msg"), tool_call_id=call_id, content=json.dumps(summary)
                )
            )
            raise
        summary = {
            "evidence_ref": evidence["evidence_ref"],
            "domain": evidence.get("domain"),
            "found": evidence.get("data", {}).get("found", True),
            "retries": self._retries(case_id, tool_name, args),
        }
        self._queue.put_nowait(
            ToolCallResultEvent(
                message_id=_id("msg"), tool_call_id=call_id, content=json.dumps(summary)
            )
        )
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **args: str) -> ToolOutcome:
        try:
            evidence = await self.call(tool_name, case_id=case_id, **args)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), "")
        return ToolOutcome(True, evidence, None, None, "")


class ObservingTrace:
    """Writes the trace as usual (to the demo trace file), then mirrors it as AG-UI events."""

    def __init__(self, inner: TraceWriter, queue: asyncio.Queue[Any]) -> None:
        self._inner = inner
        self._queue = queue
        self._open: list[str] = []

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        kind = event["event_type"]
        if kind == "task_assigned" and event.get("target"):
            self._open.append(event["target"])
            self._queue.put_nowait(StepStartedEvent(step_name=event["target"]))
        elif kind in ("handoff", "verification_completed") and event["actor"] in self._open:
            self._open.remove(event["actor"])
            self._queue.put_nowait(StepFinishedEvent(step_name=event["actor"]))
        entry = {k: event[k] for k in ("event_type", "actor", "occurred_at") if k in event}
        for key in ("target", "decision_code", "tool_name"):
            if key in event:
                entry[key] = event[key]
        self._queue.put_nowait(
            StateDeltaEvent(delta=[{"op": "add", "path": "/timeline/-", "value": entry}])
        )
        return event

    def close_open_steps(self) -> None:
        for name in list(self._open):
            self._queue.put_nowait(StepFinishedEvent(step_name=name))
        self._open.clear()


def _text(message_id: str, text: str) -> list[Any]:
    return [
        TextMessageStartEvent(message_id=message_id, role="assistant"),
        TextMessageContentEvent(message_id=message_id, delta=text),
        TextMessageEndEvent(message_id=message_id),
    ]


def summarize(output: dict[str, Any]) -> str:
    a = output["assessment"]
    fin = output["financial_resolution"]
    return (
        f"{output['case_id']}: {a['primary_issue']} ({a['case_status']}, confidence "
        f"{a['confidence']}). Recommended refund {fin['recommended_refund_brl']} BRL. "
        f"{len(output['evidence_refs'])} evidence refs cited."
    )


def answer_question(question: str, output: dict[str, Any]) -> str:
    """Rule-based answers drawn only from the finished output (no LLM, no new data)."""
    q = question.lower()
    fin = output["financial_resolution"]
    a = output["assessment"]
    if re.search(r"refund|hoàn|bao nhiêu|how much|amount", q):
        lines = "; ".join(
            f"{x['amount_brl']} BRL ({x['reason_code']}, {x['entity_id']})"
            for x in fin["refund_lines"]
        )
        return f"Recommended refund: {fin['recommended_refund_brl']} BRL." + (
            f" Lines: {lines}." if lines else ""
        )
    if re.search(r"responsib|ai chịu|trách nhiệm|who|fault", q):
        parties = ", ".join(
            f"{p['party_type']}" + (f" {p['party_id']}" if p["party_id"] else "")
            for p in output["root_cause_analysis"]["responsible_parties"]
        )
        return f"Responsible: {parties}."
    if re.search(r"evidence|bằng chứng|proof|ref", q):
        refs = output["evidence_refs"]
        return f"{len(refs)} evidence refs: " + (", ".join(refs) if refs else "none") + "."
    if re.search(r"confiden|tin cậy|chắc", q):
        return f"Confidence {a['confidence']} for {a['primary_issue']}."
    if re.search(r"conflict|xung đột", q):
        c = output["data_conflicts"]
        return (
            "Data conflicts: "
            + ("; ".join(f"{x['field']} → {x['selected_source']}" for x in c) if c else "none")
            + "."
        )
    if re.search(r"why|issue|vấn đề|kết luận|what", q):
        causes = ", ".join(c["cause_code"] for c in output["root_cause_analysis"]["ranked_causes"])
        return f"{a['primary_issue']} ({a['case_status']}). Causes: {causes or 'none'}."
    return (
        "I can answer about the refund, who is responsible, the evidence, "
        "the confidence or data conflicts."
    )


class AguiAgent:
    def __init__(
        self,
        root: Path,
        solver: Solver,
        gateway_factory: GatewayFactory,
        trace_path: Path | None = None,
        contracts: Any = None,
    ) -> None:
        self.root = root
        self.solver = solver
        self.gateway_factory = gateway_factory
        self.trace_path = trace_path or root / "traces" / "agui-trace.jsonl"
        self.contracts = contracts
        self.threads: dict[str, dict[str, Any]] = {}

    def _load_case(self, case_id: str) -> dict[str, Any]:
        if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError("invalid case_id")
        path = self.root / "inputs" / f"{case_id}.json"
        if not path.is_file():
            raise ValueError(f"unknown case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    async def run(self, run_input: RunAgentInput) -> AsyncIterator[Any]:
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
        props = run_input.forwarded_props or {}
        try:
            if props.get("action") == "investigate":
                async for event in self._investigate(run_input, str(props.get("case_id", ""))):
                    yield event
            else:
                for event in self._chat(run_input):
                    yield event
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # NotImplementedError included: never leave the stream hanging
            yield RunErrorEvent(message=f"{type(exc).__name__}: {exc}"[:300], code="AGENT_ERROR")
            return
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

    def _chat(self, run_input: RunAgentInput) -> list[Any]:
        state = self.threads.get(run_input.thread_id)
        user = [m for m in run_input.messages if getattr(m, "role", "") == "user"]
        question = str(getattr(user[-1], "content", "")) if user else ""
        if not state or not state.get("output"):
            reply = "No investigation has finished in this thread yet. Investigate a case first."
        else:
            reply = answer_question(question, state["output"])
        return _text(_id("msg"), reply)

    async def _investigate(self, run_input: RunAgentInput, case_id: str) -> AsyncIterator[Any]:
        case = self._load_case(case_id)
        state: dict[str, Any] = {
            "case_id": case_id,
            "status": "running",
            "timeline": [],
            "output": None,
        }
        self.threads[run_input.thread_id] = state
        yield StateSnapshotEvent(snapshot=json.loads(json.dumps(state)))
        queue: asyncio.Queue[Any] = asyncio.Queue()

        async def work() -> None:
            try:
                if self.contracts is None:
                    from student_agent.contracts import Contracts

                    contracts = Contracts(self.root / "contracts" / "schemas")
                else:
                    contracts = self.contracts
                trace = ObservingTrace(TraceWriter(self.trace_path, contracts), queue)
                async with self.gateway_factory() as gateway:
                    observed = ObservingGateway(gateway, queue)
                    trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                    output = await self.solver(case, observed, trace)
                    trace.close_open_steps()
                    trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
                await queue.put(("output", output))
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                await queue.put(("error", exc))
            finally:
                await queue.put(_DONE)

        task = asyncio.create_task(work())
        try:
            while True:
                item = await queue.get()
                if item is _DONE:
                    break
                if isinstance(item, tuple) and item[0] == "error":
                    raise item[1]
                if isinstance(item, tuple) and item[0] == "output":
                    output = item[1]
                    state["output"] = output
                    state["status"] = "done"
                    yield StateDeltaEvent(
                        delta=[
                            {"op": "replace", "path": "/output", "value": output},
                            {"op": "replace", "path": "/status", "value": "done"},
                        ]
                    )
                    for event in _text(_id("msg"), summarize(output)):
                        yield event
                    continue
                if isinstance(item, StateDeltaEvent):
                    state["timeline"].extend(
                        op["value"] for op in item.model_dump()["delta"] if op["op"] == "add"
                    )
                yield item
        finally:
            # The client went away or the run failed: do not leave the investigation running.
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
