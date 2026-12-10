# Architecture Record · Day 24 · Track 3

Tài liệu mô tả thiết kế của `solve_case` trong `src/student_agent/workflow.py`, không ghi prompt hay chain-of-thought.

## 1. System overview

```text
inputs/<case_id>.json
        │
   Coordinator (solve_case)  ── task_assigned ──►  order-agent ─ get_order, get_order_items
        │                                          payment-agent ─ get_payments
        │  ◄── handoff + evidence_ref ───────────  shipment-agent ─ get_shipment
        │                                          refund-agent ─ get_refunds
        │                                          policy-agent ─ get_policy(topic)
        ▼
   draft output ──► Verifier (không gọi tool) ──► PASS, hoặc hạ cấp thành needs_investigation
        │
        ▼
 outputs/<case_id>.json + traces/*.jsonl      (mọi lời gọi tool đi qua ResilientGateway → MCP)
```

Coordinator đọc `referenced_order_ids` và gọi order-agent trước. Kết quả `order_status` quyết định
những agent nào được gọi, nên không có lời gọi thừa (điểm efficiency):

| Trạng thái đơn | Agent được gọi |
| --- | --- |
| không tìm thấy (`found=false`) | chỉ order-agent, chốt `insufficient_evidence` |
| `canceled` | payment, refund, policy (`refund_sla` nếu có refund treo/lỗi, `refund` nếu chưa có refund) |
| `unavailable` | payment, refund, order-items, policy `refund` |
| các trạng thái còn lại (đã giao) | order-items, payment, shipment, policy (`payments` nếu thanh toán bất thường, `late_delivery`, và `data_sources` khi hai nguồn lệch ngày giao) |

Lời khách chỉ dùng để lấy `order_id` (qua `referenced_order_ids`). Loại vấn đề được suy ra từ
evidence chứ không từ lời khách, vì lời khách có thể sai hoặc phóng đại. Không dùng LLM, chỉ dùng luật.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | case, `referenced_order_ids` | Chọn agent theo trạng thái đơn, giao việc (`task_assigned`), ghép draft | Draft output gửi cho verifier |
| Order/item | `order_id` | `get_order`, `get_order_items`. Báo đơn có tồn tại không, trạng thái, item, seller | `ORDER_FOUND` / `ORDER_NOT_FOUND` / `ORDER_UNREACHABLE` |
| Payment | `order_id` | Chỉ `get_payments`. Chỉ giữ các lần `captured` | `PAYMENTS_READ` / `PAYMENTS_UNREACHABLE` |
| Shipment | `order_id` | Chỉ `get_shipment`. Ngày bàn giao, ngày giao, hạn hẹn | `SHIPMENT_READ` / `NO_SHIPMENT` / `SHIPMENT_UNREACHABLE` |
| Refund | `order_id` | Chỉ `get_refunds`. Trạng thái `pending` / `failed` | `REFUNDS_READ` / `REFUNDS_UNREACHABLE` |
| Policy | `topic` | Chỉ `get_policy`. Ghi `policy_decided` | `POLICY_APPLIED` / `POLICY_UNREACHABLE` |
| Verifier | draft output + danh sách ref đã nhận | Không gọi tool. Kiểm các invariant ở mục 6 | `verification_completed` với `PASS` hoặc mã lý do hạ cấp |

Mỗi agent chỉ gọi tool của miền mình (cột Trách nhiệm). Quy ước này nằm trong code của từng hàm
agent; gateway không ép.

## 3. Giao tiếp giữa các agent

- **Envelope:** `Ctx` giữ `case_id`, `order_id`, danh sách `refs` và danh sách tool lỗi. Mọi hàm
  agent nhận `Ctx` và trả dữ liệu đã trích (không trả nguyên evidence). Mọi event trace và mọi lời gọi
  tool đều mang đúng `case_id` của `Ctx`, nên không có evidence chéo case.
- **Giao việc:** coordinator ghi `task_assigned` với `target` và `decision_code` (ví dụ
  `CHECK_PAYMENTS`); agent ghi `handoff` về coordinator khi xong.
- **Handoff:** mỗi agent luôn kết thúc bằng đúng một `handoff`, kể cả khi nguồn lỗi (mã `*_UNREACHABLE`).
  Coordinator đọc kết quả, không có agent nào gọi agent khác, nên không có vòng lặp.
- **Song song:** payment/refund (nhánh canceled) và items/payment/shipment (nhánh đã giao) chạy
  bằng `asyncio.gather`. Các lời gọi độc lập nên không cần chờ nhau.
- **Timeout:** do `ResilientGateway` lo (60 giây mỗi lần gọi, tối đa 3 lần).

## 4. Evidence lifecycle

1. Gateway kiểm evidence theo schema `day24-mcp-evidence-v1` ngay khi nhận (`mcp_gateway.py`).
2. `Ctx.fetch` là cửa duy nhất để gọi tool. Nó lưu `evidence_ref` vào `ctx.refs` và ghi
   `tool_result_consumed` với đúng ref đó.
3. Output chỉ trích `ctx.refs`; verifier kiểm `evidence_refs ⊆ ctx.refs`. Vì mọi tool đã gọi đều
   được dùng để kết luận nên không có ref nào bị trích mà thiếu `tool_result_consumed`.
4. `found=false` vẫn là evidence: ref của `get_order` được trích cho `insufficient_evidence`.
5. `gateway.forget_case` do CLI gọi sau mỗi case, nên cache idempotency không sống qua case khác.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc | Không trace prompt; ghi `provider` vào attributes nếu cần |
| Source conflict (ngày giao ở `order` khác `shipment`) | Không | Gọi `get_policy(data_sources)`: carrier tracking (shipment) thắng. Dùng ngày của shipment và ghi `data_conflicts` (`field=delivered_at`, `selected_source=shipment`, `resolution_code=CARRIER_TRACKING_AUTHORITATIVE`) | `policy_decided` `APPLY_SOURCE_PRECEDENCE` |
| Invalid specialist result (draft vi phạm invariant) | Không | Verifier hạ cấp thành `insufficient_evidence` / `needs_investigation`, confidence 0,3, hoàn 0 BRL; không sửa draft | `verification_completed` với mã lý do (ví dụ `REFUND_LINES_TOTAL_MISMATCH`) |
| Một tool không lấy được sau 3 lần (`try_call` không ok) | Có, trong gateway | Agent không đoán phần thiếu: case thành `needs_investigation`, giữ các ref đã nhận | `handoff` `*_UNREACHABLE` |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

Retry phải có giới hạn và idempotent. Không chuyển missing evidence thành dữ liệu phỏng đoán.

## 6. Verification invariants

Verifier (`verify()` trong `workflow.py`) kiểm theo thứ tự; vi phạm đầu tiên quyết định mã lý do:

1. Tổng `refund_lines[].amount_brl` bằng `recommended_refund_brl` (sai số 0,011).
2. Mọi `evidence_ref` trong output là ref đã nhận trong case này, và có ít nhất một ref.
3. `no_action` thì không có tiền hoàn.
4. `action_required` thì có ít nhất một `resolution_actions`.
5. `insufficient_evidence` thì confidence ≤ 0,5 và hoàn 0.
6. `confidence` trong [0, 1].
7. `order_id` của case có trong `affected_entities.order_ids`.

Schema do `day24 validate` kiểm sau mỗi lần chạy. Kiểm tra mức entity và responsibility dựa trên
cách dựng draft: mỗi nhánh tự lấy `seller_id` và `carrier_id` từ evidence, không từ lời khách.
Kiểm không qua thì hạ cấp, không sửa.

## 7. Reproducibility

- Không dùng LLM, không có yếu tố ngẫu nhiên trong `solve_case` (jitter của retry chỉ ảnh hưởng thời gian chờ). Cùng dữ liệu thì cùng output.
- Dependency: `pyproject.toml` (Python 3.11+; đã chạy trên 3.14). Không có dependency thêm ngoài repo.
- Chạy: `day24 mock-server` (terminal riêng), rồi `day24 run --note "final"`, `day24 validate`, `day24 package`, `day24 verify --mssv 2A202603985`.
- Tài nguyên: 100 case chạy trong khoảng 20 giây với server local không lỗi, khoảng 442 lời gọi MCP. Không cần GPU. Concurrency: tối đa 3 lời gọi song song trong một case, các case chạy tuần tự (CLI).
- Không ghi API key vào tài liệu; key nằm trong `.env` (không commit).
