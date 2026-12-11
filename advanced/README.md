# Bài nâng cao · Day 24 · Track 3

Cài một lần (từ thư mục gốc, trong `.venv`): `python -m pip install -e ".[dev,advanced]"`

Chạy test (25 test, không cần server): `pytest -q advanced`

## 1. MCP Apps: duyệt case (`case_review/`)

Cần có `outputs/` và `traces/` (chạy `day24 run` trước).

```sh
python advanced/case_review/demo_host.py     # mở http://127.0.0.1:8091, gõ mã case
python advanced/case_review/server.py        # MCP server cho host khác: http://127.0.0.1:3001/mcp
```

- `server.py`: tool `review_case`, `flag_case` (chỉ UI gọi được), `list_cases`, `list_flagged`. Chỉ đọc `outputs/`, `traces/`; chỉ ghi `review/flags.jsonl`.
- `review.html`: giao diện, HTML tự chứa, nói chuyện với host qua `postMessage`.
- `demo_host.py`, `demo_host.html`: host MCP Apps tối thiểu tự viết để demo. Chưa thử với `basic-host` của repo ext-apps.

Ảnh: [case 007](screenshots/mcp-apps-L3A_MOCK_007.png), [case 022](screenshots/mcp-apps-L3A_MOCK_022.png), [case 024, đã đánh dấu](screenshots/mcp-apps-L3A_MOCK_024.png).

**Câu hỏi thảo luận**

1. *Vì sao tách khỏi Evidence Gateway?* Gateway cấp `evidence_ref` và ghi audit. Nếu người duyệt dùng chung, mỗi lần xem lại sinh thêm ref và dòng audit không thuộc lần điều tra. Tách ra thì server duyệt không có key và không tạo được bằng chứng.
2. *Khi nào cần người duyệt?* Khi confidence thấp (ví dụ dưới 0,7), có `data_conflicts`, số tiền lớn, hoặc field không có policy làm căn cứ. `L3A_MOCK_024` có confidence 0,98 nhưng bên chịu trách nhiệm vẫn là suy đoán, nên chỉ nhìn confidence là không đủ.
3. *Không được đi qua `postMessage`?* API key, token, nội dung `.env`, prompt, dữ liệu cá nhân của khách. Iframe có thể bị host hoặc tiện ích trình duyệt đọc.

## 2. AG-UI: timeline và chat (`agui_app/`)

```sh
day24 mock-server --fault-rate 0.05          # terminal 1
python advanced/agui_app/server.py           # terminal 2, mở http://127.0.0.1:8090
```

- `agent.py`: `ObservingGateway` và `ObservingTrace` bọc gateway và trace, không sửa `solve_case`. Chat trả lời bằng luật, chỉ từ output của đúng thread đó.
- `server.py`: `POST /agent` trả SSE. Trace của demo ghi vào `traces/agui-trace.jsonl`.
- `index.html`: tự đọc SSE và áp dụng JSON Patch.

Ảnh: [timeline và chat](screenshots/agui.png), chạy với `--fault-rate 0.05`; `get_payments` lỗi một lần rồi thử lại thành công.

**Câu hỏi thảo luận**

1. *Vì sao `TOOL_CALL_RESULT` chỉ mang tóm tắt?* Trình duyệt không cần dữ liệu khách hàng để vẽ timeline; gửi đi thì lộ dữ liệu và luồng nặng hơn. Cần kiểm tra thì dùng `evidence_ref` tra audit.
2. *Khi nào gửi lại snapshot?* Khi bắt đầu một case mới, khi client không chắc còn khớp (kết nối lại, tải lại trang), hoặc khi delta dài hơn cả trạng thái. Ở đây mỗi câu hỏi chat cũng gửi snapshot.
3. *Người dùng đóng tab?* Huỷ lần điều tra để không gọi tool vô ích; `test_closing_the_stream_cancels_the_investigation` kiểm điều này. Với tác vụ dài hoặc tốn kém thì nên để chạy nền và lưu kết quả.
