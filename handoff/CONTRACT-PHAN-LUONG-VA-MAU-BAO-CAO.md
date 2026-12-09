# Bàn giao phân luồng và đọc mẫu báo cáo

Trạng thái: bản sửa local, chưa triển khai dịch vụ.

Header chung: X-Access-Token, X-User-Id, X-Tenant-Id. X-Erp-Task-Id tùy chọn để đối soát, không phải ID job nội bộ AI.

## Phân luồng

- POST /api/document-routings/suggest: JSON `{"document_id":"sql:69","doc_ids":["sql:69"]}` hoặc `{"ExtractedText":"nội dung"}`. BE kiểm quyền trước khi gửi doc_ids. Không gửi FileUrl tùy ý.
- POST /api/document-routings/suggest-file: multipart trường file. AI xử lý file tạm, không upload vào MinIO BE.
- AI đọc danh mục đơn vị/lĩnh vực từ PostgreSQL đúng tenant và trả RoutingResponse trực tiếp. BE lưu kết quả.
- RoutingId trả chuỗi rỗng vì AI không tạo bản ghi nghiệp vụ BE. ai_task_id chỉ phản ánh X-Erp-Task-Id nếu có.
- GET /{routing_id} và POST /{routing_id}/rerun trả 409 trong chế độ BE. BE tự đọc kết quả đã lưu; chạy lại bằng suggest/suggest-file.

## Mẫu báo cáo

Giữ GET /api/reports/templates, GET /api/reports/templates/{template_id}/versions/{version_no}, POST /api/reports/draft.

AI đọc AI_ReportTemplate, AI_TemplateVersions bằng kết nối ERP PostgreSQL chỉ đọc. Giữ điều kiện IsActive, Published, tenant và UsageScopeJson theo phòng ban/nhóm. File mẫu đọc từ MinIO và kiểm tra hash. Không ghi bảng BE.

BE gửi template_id + template_version khi chọn mẫu. BE lưu kết quả soạn báo cáo và tải DOCX theo response/job hiện có.

## BE cần đối chiếu

- Schema mẫu/phiên bản và các bảng Dms_Employee, AI_UserGroups, AI_UserGroupMembers có đúng cấu trúc hiện tại; tài khoản AI có SELECT.
- Danh mục phân luồng Dms_WorkDepartment và AI_Categories (CategoryType=Field) có dữ liệu đúng tenant, mã không trùng.
- BE không yêu cầu RoutingId do AI sinh, không dùng API đọc/rerun bản ghi legacy.
- Quyền truy vấn dữ liệu báo cáo vẫn do policy SQL kiểm soát riêng; sửa đọc mẫu không tự cấp quyền dữ liệu.

Kiểm thử: 66 test pass. Bản sao kiểm thử đọc DB thật với user 13, tenant 2: danh mục phân luồng đọc thành công; danh sách mẫu hợp lệ trả 0. BE cần kiểm tra dữ liệu công bố/phạm vi mẫu cho tài khoản này. Chưa triển khai dịch vụ.

## Các đường đọc bổ sung

- Tra tài liệu theo mã/ID chỉ tìm trong doc_ids BE cấp quyền, đúng tenant và điều kiện Effective/phê duyệt; vẫn áp dụng bộ lọc kho/độ mật. Không dùng AiServerDocId cũ để nhận diện.
- Sổ báo cáo legacy khi được gọi trong chế độ BE đọc AI_Tasks từ PostgreSQL chỉ đọc, giữ giới hạn tài khoản/tenant. Cần giữ ResultJson với ma_don_vi, params.ky nếu dùng chức năng này. Graph tổng hợp BE hiện tại vẫn dùng report_research, không chuyển sang sổ này.
- Worker, tác vụ, hội thoại, mindmap và ingest giữ nhánh BE riêng. Repository/worker MSSQL chỉ dành cho chế độ legacy, không được bật AI_DATABASE_URL để chữa lỗi của chế độ BE.
- Kiểm thử mở rộng: 97 test pass; hai reader mới chạy SELECT trên DB thật không lỗi. Chưa triển khai dịch vụ.
