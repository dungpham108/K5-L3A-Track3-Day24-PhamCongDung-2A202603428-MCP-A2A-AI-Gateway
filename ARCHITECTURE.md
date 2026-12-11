# Architecture Record · Day 24 · Track 3

Code: `src/student_agent/workflow.py`. Không dùng LLM: lời khách chỉ dùng để chọn agent (regex), kết luận lấy từ evidence và policy.

## 1. System overview

```text
inputs/<case_id>.json
  → CLI: case_received
  → Coordinator (investigate)
      → order-agent: get_order
          không tồn tại → insufficient_evidence
          canceled      → refund-agent; không có refund → payment-agent
          unavailable   → order-agent (items) → payment-agent
          còn lại, khách khiếu nại giao hàng → shipment-agent → (nếu trễ) order-agent (items)
          còn lại       → order-agent (items) → payment-agent
      → policy-agent: get_policy(topic của loại vấn đề)
      → build_output (nháp) → verifier → PASS, hoặc hạ cấp insufficient_evidence
  → CLI: ghi outputs/, case_finalized
Mọi lời gọi tool: agent → CaseRun.fetch → ResilientGateway → MCP. Mọi bước ghi vào traces/.
```

## 2. Agent ownership

Quyền gọi tool nằm ở bảng `AGENT_TOOLS`; `CaseRun.fetch` raise `PermissionError` nếu agent gọi tool ngoài phạm vi.

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` | Chọn agent theo trạng thái đơn và lời khách; ghép output. Không gọi tool | `task_assigned` cho từng agent |
| Order/item (`get_order`, `get_order_items`) | `order_id` | Đơn có tồn tại không, trạng thái, item, seller, freight | `ORDER_FOUND` / `ORDER_NOT_FOUND`, `ITEMS_FOUND` / `ITEMS_EMPTY` |
| Payment (`get_payments`) | `order_id`, items | Tổng đã thu; trùng → thu thừa → trả nhiều phần | `Finding` + mã loại vấn đề |
| Shipment (`get_shipment`) | `order_id` | Bản ghi vận chuyển | `SHIPMENT_FOUND` / `SHIPMENT_NOT_FOUND` |
| Refund (`get_refunds`) | `order_id`, `received_at` | Refund gần nhất: failed, pending trong hạn hay quá hạn | `REFUND_FAILED` / `REFUND_PENDING` / `NO_REFUND_RECORD` |
| Policy (`get_policy`) | topic, tên luật | Xác nhận luật tồn tại trong policy | `policy_decided`, `RULE_FOUND` / `RULE_NOT_FOUND` |
| Verifier | output nháp, evidence của case | Kiểm mục 6. Không gọi tool | `verification_completed`: `PASS` hoặc mã lỗi |

`get_seller`, `get_customer`, `get_product` không agent nào được gọi vì không kết luận nào cần.

## 3. Giao tiếp giữa các agent

- **Envelope giao việc**: `CaseRun` (case, `order_id`, evidence đã có). Trace ghi `task_assigned` với `target` và `decision_code`.
- **Envelope trả về**: `Finding(issue, lines, cause)` hoặc dữ liệu thô; trace ghi `handoff` với mã kết quả.
- **Correlation**: mỗi case một `CaseRun` mới; `case_id` đi kèm mọi lời gọi tool và mọi event.
- **Điều kiện handoff**: agent chỉ handoff sau khi đã có evidence. Nếu gateway hết retry, `GatewayError` đi thẳng lên CLI, không có handoff giả.
- **Timeout và vòng lặp**: `call_timeout` 60 s, tối đa 3 lần thử/request. Luồng là chuỗi tuần tự không quay lui, tối đa 5 lời gọi/case, nên không lặp vô hạn.

## 4. Evidence lifecycle

1. `EvidenceGateway` kiểm response theo `mcp-evidence-response-v1`.
2. `fetch` lưu envelope vào `CaseRun.evidence` và emit `tool_result_consumed` kèm ref.
3. `RULES[issue].cites` quy định evidence nào được trích cho từng kết luận, cộng policy đã áp; evidence chỉ để loại trừ (ví dụ refund rỗng của đơn huỷ) có trong trace nhưng không trích vào output.
4. `data.found=false` vẫn được trích: đó là bằng chứng của sự vắng mặt.
5. `CaseRun` bị bỏ khi xong case và CLI gọi `forget_case`, nên evidence không dùng chéo case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 (`503 service unavailable, try again`) | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found (lỗi tool) | Không: cache âm theo idempotency key | Fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Đơn không tồn tại (`found=false`) | Không, đây là evidence hợp lệ | `insufficient_evidence`, confidence 0,5, trích ref | `ORDER_NOT_FOUND`, sau đó `PASS` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Không áp dụng: workflow không gọi LLM | Không áp dụng | Không áp dụng |
| Source conflict (`order` và `shipment` lệch ngày giao) | Không | Hỏi `get_policy("data_sources")`, dùng ngày của carrier, ghi `data_conflicts`, confidence 0,95 | `RESOLVE_SOURCE_CONFLICT`, `DATA_SOURCES_DELIVERY_DATE` |
| Invalid specialist result (verifier không qua, hoặc thiếu luật trong policy) | Không | Hạ cấp `insufficient_evidence`, hoàn 0 BRL, không sửa nháp cho khớp | `verification_completed` với mã invariant (ví dụ `REFUND_SUM_MISMATCH`) |

Kiểm thử offline: `day24 simulate` và `pytest`.

## 6. Verification invariants

Hàm `verify()` trả danh sách mã lỗi; khác rỗng thì hạ cấp:

- **Money**: tổng `refund_lines` bằng `recommended_refund_brl` (tính bằng `Decimal` tới cent); hoàn không vượt tổng đã thu khi có evidence thanh toán.
- **Status/action**: chỉ `action_required` mới có tiền hoàn, và phải có hành động; loại vấn đề cần hoàn thì tiền hoàn > 0, loại khác thì bằng 0.
- **Evidence ownership**: mọi ref trong output nằm trong evidence nhận được ở chính case này, không rỗng.
- **Entity scope**: `order_ids` đúng `order_id` của case và khớp evidence.
- **Responsibility**: bên chịu trách nhiệm là seller thì `party_id` phải nằm trong `seller_ids`.
- **Confidence**: `insufficient_evidence` không quá 0,5.
- **Schema**: CLI kiểm `l3a-output-v2` trước khi ghi file.

## 7. Reproducibility

- Python 3.13; `mcp` 2.3.0, `httpx2` 2.18.1, `jsonschema` 4.26.0, `pytest` 8.4.2 (khoảng phiên bản trong `pyproject.toml`).
- Không model, không LLM, không seed trong workflow; kết luận xác định với cùng evidence. Ngẫu nhiên chỉ có ở lỗi tiêm của server và jitter của retry.
- Tuần tự, 1 case một lúc; CPU, không cần GPU.
- Lệnh: `day24 mock-server` (terminal riêng), `day24 run --note "final"`, `day24 validate`, `day24 package`, `day24 verify --mssv 2A202603428`.
