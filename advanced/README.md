# Bonus: MCP Apps + AG-UI

Cài thêm: `python -m pip install -e ".[dev,advanced]"`. Chạy từ thư mục gốc repo (cần `outputs/`, `traces/`
từ `day24 run`).

## 1. MCP Apps: `case-review` (`advanced/case_review/`)

Server chỉ đọc `outputs/` và `traces/`, không gọi Evidence Gateway. Ghi duy nhất `review/flags.jsonl`.

```sh
python -m advanced.case_review.server            # stdio
python -m advanced.case_review.server --http 8002 # streamable HTTP
```

| Tool | Ai thấy | Việc |
|---|---|---|
| `review_case(case_id)` | model + UI (`ui://case-review/review.html`) | kết luận, refund, timeline trace, mỗi `evidence_ref` do agent nào dùng (hoặc `NOT LINKED`) |
| `flag_case(case_id, reason_code)` | chỉ UI (`visibility=["app"]`) | ghi `review/flags.jsonl`, idempotent theo `(case_id, reason_code)` |
| `list_cases()`, `list_flagged()` | model | liệt kê |

`case_id` kiểm bằng `CASE_ID_PATTERN` (`../secrets` bị từ chối), `reason_code` theo `^[A-Z][A-Z0-9_]{2,79}$`.
Chạy trong host chính thức: `git clone https://github.com/modelcontextprotocol/ext-apps`, vào `examples/basic-host`, `npm install`, build bằng `INPUT=index.html npx vite build` và `INPUT=sandbox.html npx vite build`, `npx tsx serve.ts`, chạy server với `--http 3001`, mở `http://localhost:8080`. Host tối giản của repo này: `python -m advanced.case_review.host_demo`.

UI là HTML thuần, chỉ nhận message từ `window.parent`, render bằng `textContent`.

## 2. AG-UI: timeline điều tra và chat (`advanced/agui/`)

```sh
day24 mock-server --fault-rate 0.05      # terminal 1 (hoặc không lỗi)
python -m advanced.agui.app --port 8003  # terminal 2, rồi mở http://127.0.0.1:8003
```

`POST /agent` nhận `RunAgentInput` và trả SSE. `forwardedProps = {"action": "investigate", "case_id": ...}`
chạy chính `solve_case` (không sửa) qua `ObservingGateway` / `ObservingTrace`; mọi message khác
trong cùng `threadId` là câu hỏi tiếp, trả lời bằng luật chỉ từ output đã có. Trace của demo ghi vào
`traces/agui-trace.jsonl`, không lẫn vào `traces/trace.jsonl`.

## Test

```sh
python -m pytest advanced/tests -q
```
