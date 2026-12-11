# Báo cáo Day 24 · Track 3 · Phạm Công Dũng · 2A202603428

Fork: https://github.com/dungpham108/K5-L3A-Track3-Day24-PhamCongDung-2A202603428-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `07cd7b7` (11/12/2026 21:51:10 +07:00, trước lần chạy `fault=0` lúc 14:51:34Z = 21:51:34 +07:00)

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server không tiêm lỗi, gọi local nên không timeout: cả 352 request (đo ở lần chạy `dev`) đều thành công ngay lần đầu. |
| `fault=0.05` | khoảng 18 (12–26) | 0 | Mỗi request retry lần 1 với xác suất p, lần 2 với p²: 352 × (0,05 + 0,0025) ≈ 18,5. Chỉ fallback khi 3 lần liên tiếp đều lỗi: 352 × 0,05³ ≈ 0,04 request. |
| `fault=0.2` | khoảng 84 (68–100) | khoảng 3 (0–6) | 352 × (0,2 + 0,04) ≈ 84,5 retry; 352 × 0,2³ ≈ 2,8 request hết 3 lần thử. Một request hỏng làm hỏng cả case vì `solve_case` dùng `gateway.call()`. |

Giả định của dự đoán: lỗi độc lập giữa các lời gọi, `max_attempts = 3`, 100 case, trung bình 3,52 request/case.

### Đối chiếu sau khi chạy

| Điều kiện | `retries` dự đoán → đo | `fallback_cases` dự đoán → đo |
|---|---|---|
| `fault=0` | 0 → 0 | 0 → 0 |
| `fault=0.05` | khoảng 18 (12–26) → 18 | 0 → **1 (sai)** |
| `fault=0.2` | khoảng 84 (68–100) → 77 | khoảng 3 (0–6) → 2 |

- Sai ở `fault=0.05`: tôi làm tròn kỳ vọng 0,04 request hỏng thành 0. Request `get_policy` của `L3A_MOCK_024` lỗi cả 3 lần thử. Xác suất có ít nhất một request như vậy là 1 − (1 − 0,05³)^352 ≈ 4,3 %: hiếm nhưng không bằng 0. Retry làm fallback hiếm đi chứ không loại bỏ.
- Ở `fault=0.2`, 77 retry thấp hơn kỳ vọng 84,5, nằm trong khoảng dự đoán. Đây là dao động ngẫu nhiên; tôi chỉ chạy mỗi điều kiện 1 lần nên không ước lượng được độ phân tán.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv`. Mỗi điều kiện 1 lần chạy, 100 case, `max_attempts = 3`.

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `326494ce0ec5` | 352 | 352 | 0 | 0 | 0 |
| `fault=0.05` | `326494ce0ec5` | 352 | 370 | 18 | 1 | 1 |
| `fault=0.2` | `326494ce0ec5` | 351 | 428 | 77 | 2 | 2 |

Giải thích bằng số:

- **Retry che được lỗi tới mức nào?** Trong 3 điều kiện đã đo, chỉ `fault=0` có `fallback_cases` = 0. Đếm theo request trong audit log của server: ở `fault=0.05`, 17 request gặp lỗi ít nhất một lần, retry cứu 16 (94 %); ở `fault=0.2`, 63 request gặp lỗi, retry cứu 61 (97 %). Fallback đã xuất hiện từ `fault=0.05`; lý thuyết thì số request hỏng tăng theo p³, từ 352 × 0,05³ ≈ 0,04 lên 352 × 0,2³ ≈ 2,8.
- **Vì sao `server_calls` > `requests`?** `requests` đếm lời gọi của agent, `server_calls` đếm mọi lần thử. Vì `cache_hits` = 0 nên `server_calls` = `requests` + `retries`: `fault=0.05` là 352 + 18 = 370 (hơn 5,1 %), `fault=0.2` là 351 + 77 = 428 (hơn 21,9 %).
- **Vì sao `requests` ở `fault=0.2` là 351, không phải 352?** `L3A_MOCK_043` hỏng ở `get_payments`, nên lời gọi `get_policy` phía sau không diễn ra.
- **Case fallback ở `fault=0.2`**: `L3A_MOCK_009` (hỏng ở `get_policy`) và `L3A_MOCK_043` (hỏng ở `get_payments`). So với lần chạy `final` (`fault=0`): `L3A_MOCK_009` đổi từ `payment_mismatch`, hoàn 10,86 BRL, thành `insufficient_evidence`, 0 BRL; `L3A_MOCK_043` đổi từ `unavailable_order_paid`, hoàn 61,19 BRL, thành `insufficient_evidence`, 0 BRL. Output fallback của CLI cũng không trích ref nào. Hệ không đoán bừa, nhưng khách không được hoàn ngay.

Đường đi của một lỗi 503: server trả tool error → `EvidenceGateway.call` raise `RuntimeError` → `classify()` thấy "503"/"unavailable" nên xếp `transient` → `_call_with_retry` thử tối đa 3 lần, có backoff → hết lượt thì `GatewayError` → `solve_case` không bắt → CLI ghi output fallback và event `FALLBACK_TOOL_TRANSIENT`.

## 2. Naive so với resilient (`day24 simulate`)

Điều kiện: giả lập offline, mỗi kịch bản chạy 1 lần cho mỗi chế độ.

| Kịch bản | Naive | Lời gọi (naive) | Resilient | Lời gọi (resilient) | Retry | Dedup | LLM |
|---|---|---|---|---|---|---|---|
| `happy_path` | OK | 4 | OK | 4 | 0 | 0 | - |
| `transient_timeout` | CRASH | 2 | OK | 3 | 1 | 0 | - |
| `server_503_twice` | CRASH | 1 | OK | 4 | 2 | 0 | - |
| `hung_call` | OK | 2 | OK | 3 | 1 | 0 | - |
| `full_outage` | CRASH | 2 | FALLBACK | 4 | 2 | 0 | - |
| `not_found` | CRASH | 1 | FALLBACK | 1 | 0 | 0 | - |
| `bad_response` | CRASH | 2 | FALLBACK | 2 | 0 | 0 | - |
| `duplicate_calls` | OK | 5 | OK | 2 | 0 | 3 | - |
| `llm_primary_down` | CRASH | 1 | OK | 1 | 0 | 0 | secondary |
| `llm_bad_json` | CRASH | 1 | OK | 1 | 0 | 0 | secondary |
| `llm_all_down` | CRASH | 1 | FALLBACK | 1 | 0 | 0 | rule_fallback |

Trên 11 kịch bản: naive CRASH 8, resilient CRASH 0 (7 OK, 4 FALLBACK).

- **Naive crash**: `server_503_twice`. Naive dừng ở lỗi 503 đầu tiên (1 lời gọi). Resilient: `classify()` xếp lỗi là `transient`, `_call_with_retry` thử lại 2 lần và xong với 4 lời gọi.
- **Naive gọi trùng**: `duplicate_calls`. Naive gọi server 5 lần, resilient 2 lần, bớt 3. Ba lời gọi `get_order` song song có cùng `idempotency_key` nên dùng chung một future trong `_inflight`, lời gọi tuần tự sau lấy từ cache `_results`.

## 3. Phân tích 3 case

Ref lấy từ lần chạy `final` (`fault=0`).

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- **Khách nói**: đã trả tiền cho đơn `17730abf...` và không nhận được phản hồi.
- **Agent và evidence**: order-agent gọi `get_order`, nhận `found=false` (`ev_MOCK_vAUQFlFCbDMKMCaGQmWU9yPMcf84wbsg`), handoff `ORDER_NOT_FOUND`. Coordinator dừng, không gọi thêm tool.
- **Kết luận**: `insufficient_evidence`, `needs_investigation`, hoàn 0 BRL, hành động `REQUEST_VALID_ORDER_ID`, confidence 0,5.
- **Vì sao không phải `unsupported_claim`**: loại đó cần evidence nói ngược lời khách, ví dụ hãng vận chuyển ghi đã giao đúng hạn. Ở đây không có đơn để đối chiếu, nên không biết khách đúng hay sai. Confidence 0,5 cao hơn mức 0,2 của fallback vì chính nguồn dữ liệu xác nhận đơn vắng mặt, chứ không phải mất kết nối.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_022`

- **Khách nói**: đơn giao trễ 11 ngày. **Evidence**: hẹn 12/05/2017, hãng vận chuyển giao 18/05/2017, tức trễ 6 ngày. Lời khách phóng đại nhưng đơn trễ thật.
- **Xung đột**: order ghi giao 17/05/2017 09:30:02 (`ev_MOCK_Qo4wLC7vQhf7qWvoeGOv_P5iohDa0Yif`), shipment ghi 18/05/2017 18:30:02 (`ev_MOCK_XrrtN7waVLfSEiOu4Brde8UeyrBgZY1Y`). Policy-agent gọi `get_policy("data_sources")` (`ev_MOCK_9AoMMsQVT6zvZ0HlJ2resfzMpj5CAY7N`): dữ liệu hãng vận chuyển được tin, nên `selected_source = shipment`. Cả hai ngày đều sau ngày hẹn nên xung đột không đổi kết luận.
- **Bên chịu trách nhiệm**: seller bàn giao 04/05/2017 11:36:47, sau `shipping_limit_date` 26/04/2017 21:01:54 (`ev_MOCK_eMqnmiYgsatiPR734jY1F-B8LvCwr19X`), nên là `late_delivery_seller`. Đơn có 2 seller cùng hạn chót nên cả hai được nêu.
- **Tiền hoàn**: policy `late_delivery` (`ev_MOCK_z7XulOVTcgR1Td9g5-2ytsrdAUB5A34x`) hoàn toàn bộ freight: 19,21 + 13,44 = 32,65 BRL. Confidence 0,95.

### 3.3 Một case không chắc: `L3A_MOCK_024`

- **Khách nói**: số tiền bị trừ không khớp hàng đã mua.
- **Evidence**: `get_order_items` (`ev_MOCK_O3g5wBEWdjK8Ah-qiFZNcKBTCtdrPrDd`) 73,90 + 11,62 = 85,52 BRL; `get_payments` (`ev_MOCK_tKBfCm_TiolojoUXyz1_FxRehBfd_nAm`) thu một lần 121,47 BRL. Policy `payments` (`ev_MOCK_uNRUWSX3E8HzMfWfWvTAG7TTimueiM41`): hoàn phần chênh. Kết luận `payment_mismatch`, hoàn 35,95 BRL, confidence 0,98.
- **Không chắc ở đâu**: loại vấn đề và số tiền thì rõ, nhưng **bên chịu trách nhiệm** thì không. Output ghi `payment_provider`, trong khi không evidence hay policy nào nói sàn gửi sai số tiền hay cổng thanh toán thu sai. Đây là lựa chọn của tôi, áp cho cả 9 case `payment_mismatch`; nếu đáp án là `platform` thì cả 9 sai ở field này. Confidence 0,98 chỉ nói về `primary_issue`.
- **Sẽ sửa thế nào**: cần số tiền sàn yêu cầu cổng thu (log yêu cầu thanh toán). Yêu cầu 85,52 mà thu 121,47 là lỗi cổng; yêu cầu 121,47 là lỗi sàn. Khi chưa có, có thể đổi `party_type` thành `unknown`.
- Case này cũng là case duy nhất fallback ở `fault=0.05` (`get_policy` lỗi 3 lần), dù trước đó đã có đủ số liệu để tính 35,95 BRL. Cải tiến: dùng `try_call` ở bước policy để giữ các ref đã nhận.

## 4. Giới hạn

Bài là **mô phỏng**; các kết quả trên không suy ra được cho hệ chăm sóc khách hàng thật.

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | 100 case chia rất đều: lần chạy `final` ra 9 case mỗi loại, riêng `canceled_order_paid` 10; tiền trùng khớp đúng từng cent. Luật so sánh tuyệt đối (`paid == expected`) chạy được ở đây nhưng sẽ báo sai khi có voucher giảm giá, hoàn một phần hay chênh lệch làm tròn. |
| Lời khiếu nại sinh từ mẫu câu | Regex của `is_delivery_claim` viết sau khi xem 100 câu mẫu tiếng Anh nên định tuyến đúng các câu đó. Với tiếng Việt, câu mơ hồ hoặc một tin nhắn hai vấn đề, nó sẽ gọi sai agent; tôi không có số đo nào cho trường hợp này. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi độc lập, cùng một kiểu 503 nên 3 lần thử cứu 97 % request gặp lỗi ở `fault=0.2`. Sự cố thật thường kéo dài và dồn cụm: cả 3 lần thử cùng rơi vào lúc hỏng, giống kịch bản `full_outage`, và retry gần như vô ích. |
| Chấm bằng scorer so với đáp án có sẵn | Tôi không thấy đáp án nên "0 fallback" và "verify PASS" không có nghĩa là đúng nghiệp vụ. Các field mà policy không quy định, như `responsible_parties` ở 3.3, là lựa chọn của tôi; điểm scorer đo mức khớp đáp án, không đo khách có hài lòng hay không. |

## 5. Ghi nhận hỗ trợ

- **AI**: Claude Code (Claude Opus 5.5) viết `src/student_agent/workflow.py`, `ARCHITECTURE.md`, phần bonus trong `advanced/`, dự đoán ở mục 0 và bản thảo báo cáo này; chạy các thí nghiệm. Toàn bộ số đo do `day24 run` và `day24 simulate` trên máy tôi sinh ra.
- **Tài liệu**: README, `docs/GUIDE.md`, `docs/resilience.md`, `docs/mock-server.md`, RUBRIC, RULES của repo; nội dung policy lấy qua `get_policy`.
- **Người đã trao đổi**: không ghi nhận ai trong quá trình làm cùng AI.

## 6. Bonus

Làm cả hai bài, trong `advanced/`; cách chạy và trả lời câu hỏi thảo luận ở [advanced/README.md](../../advanced/README.md). Test: `pytest -q advanced`, 25 test đạt. `workflow.py` không đổi.

### 6.1 MCP Apps (`advanced/case_review/`)

Server `case-review` có `review_case` gắn giao diện `ui://case-review/review.html` và `flag_case` chỉ UI gọi được. Test bằng client in-process: metadata của tool, MIME, phát hiện ref không liên kết, chặn `../secrets`, đánh dấu 2 lần chỉ ghi 1 dòng.

Demo: duyệt 3 case (`L3A_MOCK_007`, `L3A_MOCK_022`, `L3A_MOCK_024`) và đánh dấu `L3A_MOCK_024` là `RESPONSIBILITY_UNCLEAR`. Host demo là trang tối thiểu tự viết theo giao thức; chưa thử với `basic-host` của ext-apps. Chạy thật mới lộ một lỗi mà test không thấy: iframe sandbox chặn submit form, nên nút đánh dấu được đổi sang sự kiện click.

![Duyệt case L3A_MOCK_024 trong host demo](../../advanced/screenshots/mcp-apps-L3A_MOCK_024.png)

### 6.2 AG-UI (`advanced/agui_app/`)

Chạy chính `solve_case` và stream qua SSE; test thứ tự sự kiện, dựng lại state từ JSON Patch, chat cùng thread, `RUN_ERROR`, huỷ khi đóng tab.

Demo với `--fault-rate 0.05`, case `L3A_MOCK_013`: `get_payments` lỗi, được retry 1 lần và vẫn ra `duplicate_charge`.

![Timeline và chat của L3A_MOCK_013](../../advanced/screenshots/agui.png)
