# Danh sách API máy chủ AI mà BE đang gọi

> Cập nhật 07/12/2026. Lấy trực tiếp từ code BE: `AiServerAdminClient.cs`, `AiServerAdminClient.Pending.cs` và các controller trong `Zero.Web.Mvc/Areas/Dms/Controllers/Ai`.
> Gốc URL: `AiServer:BaseUrl` (server hiện tại `http://192.168.1.171:8080`). API chính thức: `API chính thức theo chức năng.docx` + `{BaseUrl}/openapi.json`. Đối chiếu chi tiết: [Doi_chieu_API_AI_chinh_thuc.md](Doi_chieu_API_AI_chinh_thuc.md).

## 1. Header chung

| Header | Giá trị | Ghi chú |
|---|---|---|
| `X-Access-Token` | `AiServer:AccessToken` | Bắt buộc cho API nghiệp vụ |
| `X-Api-Key` | `AiServer:AdminApiKey` (thiếu thì dùng AccessToken) | Chỉ cho `/api/admin/*` |
| `X-User-Id` | Id người dùng đang đăng nhập (`AbpUsers.Id`) | AI dùng để kiểm quyền; thiếu → 403 |
| `X-Tenant-Id` | Id đơn vị | Dự phòng, AI suy tenant từ user |
| `X-Erp-Task-Id` | `AI_Tasks.Id` đang chạy | Chỉ gửi khi thao tác chạy theo tác vụ nền |

Định danh tài liệu gửi AI: `doc_id = "sql:{AI_KnowledgeDocuments.Id}"`. Danh sách `filters.doc_ids` là tài liệu BE đã tính quyền, **không được rỗng**.

## 2. Danh sách API theo chức năng

### 2.1. Quản trị mô hình và Agent (UC 7, 8)

| Method | Endpoint | Chức năng | Nơi gọi trong BE |
|---|---|---|---|
| POST | `/api/admin/models/test` | Chạy thử mô hình | `AiModelAppService` |
| POST | `/api/admin/agents/{code}/test` | Chạy thử Agent | `AiAgentConfigAppService` |
| PUT | `/api/admin/agents/{code}/config` | Đẩy cấu hình Agent (model, prompt, tham số) | `AiAgentConfigManager` |
| GET | `/api/admin/agents/{code}/config` | Đọc cấu hình đang áp dụng phía AI để đối chiếu | `AiAgentConfigManager` |
| GET | `/api/admin/agents` | Danh sách Agent (dự phòng khi đọc từng Agent lỗi) | `AiAgentConfigManager` |
| GET | `/health` | Kiểm tra trạng thái máy chủ AI | `AiMonitorManager`, `AiDashboardAppService` |

### 2.2. Kho tri thức: nạp, gỡ, trích xuất (UC 13–17, 26)

| Method | Endpoint | Chức năng | Nơi gọi trong BE |
|---|---|---|---|
| POST | `/api/documents/upload` | Nạp tài liệu vào chỉ mục. Multipart: `file`, `erp_doc_id`, `version_no`, `partition_id`, `doc_type`, `force_reingest=true`. Quyền phía AI: `Ai.ReportSummary.Create` | `AiKnowledgeStoreManager` (lập chỉ mục kho), `AiChatbotController` (tệp đính kèm chat sau khi tạo bản ghi kho cá nhân) |
| DELETE | `/api/documents/{doc_id}` | Gỡ tài liệu khỏi chỉ mục | `AiKnowledgeStoreManager` |
| POST | `/api/ocr/extract` | Trích xuất văn bản PDF / ảnh (`che_do=auto`) | `AiKnowledgeImportManager` |
| POST | `/api/ocr/extract/stream` | OCR có tiến trình (SSE) | `OcrController` (đang ẩn) |
| GET | `/api/ocr/status` | Trạng thái dịch vụ OCR | `OcrController` (đang ẩn) |
| — | (chưa có API) | Gợi ý metadata (UC 14), BE đang giả lập | `AiKnowledgeQualityManager` |

> Đang thống nhất (07/12): AI đọc file trực tiếp từ MinIO theo `object_key`; BE gửi sự kiện `upsert` / `delete` kèm thông tin user + file thay cho gửi nội dung file.

### 2.3. Chat và tra cứu (UC 18, 27, 28, 31)

| Method | Endpoint | Chức năng | Nơi gọi trong BE |
|---|---|---|---|
| POST | `/api/chat/conversations` | Tạo hội thoại phía AI, trả `conversation_id` | `AiChatSessionManager`, `AiDocumentAnalysisManager` |
| POST | `/api/chat/qa/stream` | Hỏi đáp có trích dẫn, stream (SSE), lọc theo `filters.doc_ids` | `AiChatbotController` |
| POST | `/api/chat/qa` | Hỏi đáp có trích dẫn, không stream | `AiDocumentAnalysisManager` |
| DELETE | `/api/chat/history/{conversation_id}` | Xóa lịch sử hội thoại phía AI | `AiChatSessionManager` |
| POST | `/api/chat/search` | Tìm kiếm lai (`top_n` ≤ 50) trong `doc_ids` | `AiChatSessionManager`, `AiDocumentSearchManager`, `AiKnowledgeLifecycleManager` |
| POST | `/api/documents/search` | Tìm kiếm tài liệu (`limit` ≤ 50) trong `doc_ids` | `AiDocumentSearchManager` |
| POST | `/api/agent/chat/stream` | Chat Agent tự do (stream) | `AiChatbotController`, `SlideController` |
| POST | `/api/agent/chat` | Chat Agent tự do (không stream) | `AiChatbotAppService`, `ReportSummaryAppService` (dự phòng) |
| POST | `/api/agent/upload` | Tải tệp đính kèm lấy `file_id`, luôn gửi `ingest=false` (không nạp kho) | `AiChatbotController`, `AiTemplateManager`, `AiReportTemplateAppService`, `AiReportAggregationAppService` |

### 2.4. Xử lý văn bản (UC 30–33)

| Method | Endpoint | Chức năng | Nơi gọi trong BE |
|---|---|---|---|
| GET | `/api/documents/rule-sets` | Danh sách bộ quy tắc soát | `AiReportTemplateAppService` |
| POST | `/api/documents/review` | Soát / phân tích văn bản (multipart, `rule_set`) | `AiDocumentWorkController` |
| POST | `/api/documents/summarize` | Tóm tắt tệp (sau `/api/agent/upload`) | `AiDocumentAnalysisManager` |
| POST | `/api/documents/analyze` | Phân tích một tài liệu trong kho (bật/tắt qua `AiServer:Features`) | `AiDocumentAnalysisManager` |
| POST | `/api/document-routings/suggest-file` | Gợi ý phân luồng văn bản đến | `AiDocumentWorkController` |
| POST | `/api/documents/giao-viec` | Soạn công văn / quyết định giao nhiệm vụ | `AiDocumentWorkController` |

### 2.5. Mẫu báo cáo, soạn thảo, tổng hợp (UC 34–38)

| Method | Endpoint | Chức năng | Nơi gọi trong BE |
|---|---|---|---|
| GET | `/api/reports/templates` | Mẫu báo cáo cấu hình phía AI | `AiReportTemplateAppService` |
| POST | `/api/reports/templates/analyze` | Phân tích file mẫu báo cáo | `AiTemplateManager` |
| POST | `/api/reports/templates/confirm` | Xác nhận ánh xạ mẫu báo cáo | `AiReportTemplateAppService` |
| GET | `/api/reports/templates/{template_id}/versions/{version_no}` | Cấu hình phiên bản mẫu | `ReportDraftingController` |
| POST | `/api/templates/scan` | Quét file mẫu (slide / văn bản) | `AiTemplateManager` |
| POST | `/api/templates/confirm` | Xác nhận mẫu sau khi quét | `AiReportTemplateAppService` |
| POST | `/api/reports/draft/outline` | Soạn dàn ý báo cáo | `AiDraftAppService` |
| POST | `/api/reports/draft` | Soạn nội dung báo cáo | `AiDraftAppService` |
| POST | `/api/reports/aggregate` | Tổng hợp báo cáo đa nguồn | `AiReportAggregationAppService`, `AiStatisticsAppService`, `ReportSummaryAppService` |

> Phía AI đã triển khai local Modules E/F (08/12), chưa deploy/nghiệm thu BE: `/api/reports/aggregate` chạy đồng bộ; chạy nền bằng `POST /api/tasks` kind Aggregate, BE polling rồi tự ghi DB và kéo DOCX. `task_id` AI khác `erp_task_id` BE. Khi thiếu thông tin: `Cancelled` + `stage=needs_input`, không xuất file. Contract/giới hạn đầy đủ tại [kế hoạch Modules E/F](KE-HOACH-TICH-HOP-KHO-BE-VA-TONG-HOP-BAO-CAO.md#6-module-e--tổng-hợp-báo-cáo-từ-file-kho-và-db). Đây là thay đổi phía AI, chưa khẳng định caller BE đã chuyển.

### 2.6. Slide và sơ đồ tư duy

| Method | Endpoint | Chức năng | Nơi gọi trong BE |
|---|---|---|---|
| POST | `/api/presentations/create` | Tạo dàn ý / slide | `AiSlideOutlineAppService`, `SlideAppService` |
| GET | `/api/mindmap/sources` | Nguồn dựng sơ đồ tư duy | `MindMapController` |
| POST | `/api/mindmap/generate` | Dựng sơ đồ tư duy | `MindMapController` |
| POST | `/api/mindmap/{doc_id}/section` | Mở rộng một nhánh | `MindMapController` |
| DELETE | `/api/mindmap/{doc_id}` | Xóa sơ đồ phía AI | `MindMapController` |

### 2.7. Tải tệp AI sinh ra

BE chỉ nhận đường dẫn bắt đầu bằng `/api/` và chứa `/download/` (`AiServerAdminClient.DownloadAsync`):

| Endpoint | Tệp |
|---|---|
| `/api/agent/download/{name}` | Tệp do Agent sinh |
| `/api/documents/download/{name}` | Văn bản soát / giao việc |
| `/api/reports/download/{name}` | Báo cáo soạn / tổng hợp |
| `/api/presentations/download/{name}` | File slide |

## 3. Vấn đề còn tồn (07/12/2026)

| API | Vấn đề | Phía xử lý |
|---|---|---|
| `/api/presentations/create` (nguồn CSDL) | Trả 502 | AI |
| `/api/reports/aggregate` | "Tài khoản chưa được cấp bảng/cột ERP phù hợp trong chính sách truy vấn" | AI (chính sách truy vấn) |
| `/api/chat/qa*`, `/api/agent/chat*` | Câu trả lời lẫn phần suy nghĩ của Qwen; model `Qwen/Qwen3.5-4B` cấu hình sai | AI |
| `/api/documents/upload` | Người nạp/duyệt kho phải có `Ai.ReportSummary.Create` | Cấu hình vai trò phía BE |
| Gợi ý metadata (UC 14) | Chưa có API, BE giả lập | AI |
