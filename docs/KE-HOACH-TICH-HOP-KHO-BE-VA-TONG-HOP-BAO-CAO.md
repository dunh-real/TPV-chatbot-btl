# Kế hoạch tích hợp kho tri thức BE và tổng hợp báo cáo nhiều nguồn

Cập nhật: 07/12/2026 (Asia/Ho_Chi_Minh), bổ sung contract API và trao đổi BE mới nhất về dùng chung kho RAG/báo cáo.

Tài liệu này tổng hợp các trao đổi với BE và kết quả đọc code local. Đây là kế hoạch triển khai, không phải mô tả tính năng đã hoàn thành. Tên endpoint/file mới bên dưới là đề xuất cho tới khi hai bên chốt contract.

## 1. Phạm vi và nguồn đối chiếu

- Code local: `TPV-chatbot-btl`, commit `5d3a964` tại thời điểm rà soát.
- Tài liệu CSDL: `/Users/binhphuccompany/Documents/TPV/chatbot/Mo_ta_CSDL_AI_Dms.md`, cập nhật 07/12/2026, mô tả PostgreSQL 17.
- Các trao đổi BE về whitelist tài liệu, MinIO, sự kiện upsert/delete, truy vấn DB chỉ đọc, tác vụ nền và DOCX.
- [Danh sách API BE đang gọi](Danh_sach_API_BE_goi_AI.md): nguồn đối chiếu endpoint và hành vi caller hiện tại. Trao đổi mới nhất được ưu tiên khi khác phần mô tả API cũ trong danh sách này.
- Đã đối chiếu bản server `/home/abc/kien_workspace/TPV-chatbot-btl`: cây Git giống local dù commit khác. Bản `/home/abc/yuu_workspace/chatbot/TPV-chatbot-btl` khác và thiếu một số module. Phải xác định đúng thư mục/dịch vụ chạy trước khi triển khai.
- Đã thử từ server bằng account read-only BE cung cấp: TCP và đăng nhập PostgreSQL thành công, transaction READ ONLY và SELECT không lấy bản ghi trên `AI_KnowledgeDocuments` thành công. Server trả phiên bản PostgreSQL 19.0 (tài liệu DB ghi 17); cần xác nhận phiên bản đích. Môi trường `.venv` kien chưa có driver PostgreSQL. Kết nối thử không có TLS vì server không nhận SSL negotiation. Chưa chạy thử contract tích hợp mới hoặc xác minh đầy đủ quyền DB. Không ghi credentials vào tài liệu này.

## 2. Các quyết định đã chốt và thứ tự ưu tiên

### 2.1. Lưu trữ

- BE dùng chung bảng `AI_KnowledgeDocuments`; không tạo bảng/schema riêng cho mỗi kho.
- Phân biệt kho bằng `PartitionId`, tenant bằng `TenantId`. Kho cá nhân có `OwnerUserId`, kho nhóm có `UserGroupId` trên cấu trúc kho liên quan.
- File dùng chung bucket MinIO `btl-ai`, object key có đường dẫn kho, ví dụ `knowledge/2/25/Ten-<guid>.docx`. Không suy diễn vị trí các thành phần ID nếu BE chưa xác nhận.
- BE quản lý bản ghi và vòng đời tài liệu. MinIO là nơi chứa file, không phải nguồn quyết định quyền nghiệp vụ.
- AI đọc file gốc từ MinIO để ingest theo sự kiện BE. Không quét toàn bucket vì còn có mẫu báo cáo, slide, backup.
- Người dùng tải file qua API BE có kiểm quyền; thông tin xác thực MinIO chỉ dành cho dịch vụ được cấp quyền.

### 2.2. Điều kiện tài liệu được lập chỉ mục

Quy tắc mới nhất: **chỉ tài liệu có `LifecycleStatus = 'Effective'` được ingest vào kho BE**. Quy tắc này thay thế điều kiện cũ `LifecycleStatus <> 'Draft'`.

Khi bootstrap/đối soát từ DB, kết hợp các điều kiện đã trao đổi:

```sql
SELECT <danh sách cột cần thiết>
FROM "AI_KnowledgeDocuments"
WHERE "TenantId" = :tenant_id
  AND "IsDeleted" = false
  AND "LifecycleStatus" = 'Effective'
  AND "ApprovalStatus" IN ('NotRequired', 'Approved');
```

BE đã chốt mỗi phiên bản có một `doc_id` mới; bản cũ được gửi delete với reason `Expired`. AI không tự xử lý chuỗi version hoặc `ReplacedByDocId`. SQL trên là manifest bootstrap/đối soát, không dùng để suy diễn quan hệ thay thế.

Cần xác nhận chính xác chữ hoa/thường enum trong DB và payload. Không tự dùng chuỗi lowercase `effective` nếu BE lưu `Effective`.

BE gửi upsert khi tài liệu được tra cứu: kho cá nhân/nhóm sau upload, kho chung sau duyệt; gửi lại khi sửa metadata, độ mật, chuyển thư mục/kho. Phải chốt rằng các thời điểm này đã chuyển tài liệu sang `Effective`; không mặc định mọi file mới upload đều đủ điều kiện.

### 2.3. Phân quyền truy hồi

- Chat/RAG: BE gửi whitelist tại `filters.doc_ids`. Tổng hợp báo cáo: JSON BE gửi `doc_ids` ở cấp cao nhất. Chuẩn hoá cả hai về cùng một phạm vi nội bộ, không âm thầm bỏ qua trường nào.
- Khi user chọn tài liệu cụ thể, BE chỉ gửi đúng danh sách đó. Với tệp đính kèm riêng, BE có thể không gửi doc_ids; lúc đó không được mở rộng ra toàn kho.
- ID công khai hiện đã được BE mô tả là chuỗi `sql:{Id}`, với `Id` thuộc `AI_KnowledgeDocuments`.
- AI chỉ tìm/đọc tài liệu kho BE thuộc whitelist; role chỉ dùng hiểu ngữ cảnh, không dùng cấp quyền.
- Không lưu danh sách user/role/group được đọc vào chunk. Metadata chủ sở hữu/loại kho là thông tin mô tả, không phải ACL.
- Đổi quyền không cần cập nhật vector. Đổi metadata tài liệu, độ mật hoặc chuyển kho cần đồng bộ payload theo upsert.
- Danh sách API BE quy định whitelist RAG không được rỗng. Đề xuất trả lỗi validation nếu RAG yêu cầu kho nhưng thiếu/rỗng whitelist; ở tầng truy hồi, danh sách rỗng luôn đóng quyền và không gửi search toàn kho. Không được hiểu `[]` là toàn kho.
- Whitelist thiếu phải được xử lý rõ: đề xuất từ chối khi request bật nguồn kho BE; nếu chỉ dùng file/DB thì không tự mở nguồn kho.
- Giới hạn này phải áp dụng ở tầng truy hồi dùng chung, không chỉ prompt hoặc tham số tool do model chọn.

### 2.4. Collection

- Một collection riêng cho toàn bộ kho tài liệu BE; đề xuất cấu hình `QDRANT_KNOWLEDGE_COLLECTION=tpv_knowledge`. **RAG và tổng hợp báo cáo dùng chung collection này**, cùng tài liệu/chunk/embedding/metadata. Không tạo collection kho lâu dài riêng cho báo cáo và không ingest hai lần theo tính năng.
- Kho pháp luật chung dùng collection riêng. Không phân collection theo tenant, người dùng, nhóm hoặc partition.
- File đính kèm tạm cho báo cáo dùng chỉ mục nguồn tạm riêng nếu cần, không tự nhập vào kho BE.
- Conversation memory không dùng chung collection với nội dung tài liệu.
- Không đổi tên cấu hình collection hiện tại rồi coi đã di chuyển dữ liệu; phải bootstrap/migrate và kiểm tra dữ liệu thực tế.

## 3. Kiến trúc đích

```text
BE lưu tài liệu + file MinIO
  -> upsert/delete có xác thực
  -> hàng đợi đồng bộ của AI
  -> tải file / cập nhật metadata / gỡ chunk
  -> collection kho BE

BE gửi chat + doc_ids + file_ids + tenant + task ID
  -> kiểm tra contract và phạm vi truy cập
  -> lập kế hoạch thu thập bằng chứng
       - đọc file đính kèm
       - search kho BE trong whitelist
       - search kho pháp luật riêng nếu được bật/được phép
       - truy vấn PostgreSQL nghiệp vụ có kiểm soát
  -> hợp nhất bằng chứng và tính toán có nguồn
  -> dựng câu trả lời + DOCX từ cùng nội dung
  -> kiểm tra -> trả kết quả/tiến độ cho BE
```

## 4. Module A — Hợp đồng HTTP và ngữ cảnh request

### Hiện trạng

- Đã có kiểm tra `X-Access-Token`, request ID và middleware giữ một số metadata filter.
- Chat nhận `filters.doc_ids`; API agent dùng trường `doc_ids` khác vị trí.
- `AggregateRequest` hiện chỉ có `request` và `inputs`, chưa có contract whitelist/file/hội thoại đồng nhất.
- Một số luồng yêu cầu danh tính/quyền đọc từ ERP; chưa phù hợp hoàn toàn với mô hình BE quyết quyền tài liệu.

### Việc phải làm

- [ ] Chuẩn hoá headers: `X-User-Id`, `X-Tenant-Id`, `X-Access-Token`; `X-Erp-Task-Id` cho tác vụ theo BE. Không đưa token vào log.
- [ ] Xác thực service-to-service trước khi tin user/tenant/whitelist BE gửi; chặn truy cập giả lập trực tiếp từ client.
- [ ] Phân biệt người thao tác (`user_id`) với người tạo (`created_by`) và chủ kho (`owner_user_id`).
- [ ] Chuẩn hoá ID `sql:{Id}` ở API; parse sang `erp_doc_id` số nguyên khi xây filter, không buộc BE biết `AiServerDocId` nội bộ.
- [ ] Giữ whitelist và tenant bất biến trong request; model chỉ được thu hẹp, không được mở rộng.
- [ ] Tách whitelist quyền khỏi danh sách tài liệu người dùng chọn thêm. Phạm vi cuối là giao của hai danh sách nếu có lựa chọn.
- [ ] JSON cho request nghiệp vụ; multipart cho file đính kèm. Riêng `/api/documents/upload` giữ endpoint nhưng thêm object_key thay file: media type/envelope mới còn cần chốt, không tự đổi thành JSON rồi làm hỏng caller multipart cũ. SSE cho stream.
- [ ] Header quản trị dùng `X-Api-Key`; nghiệp vụ dùng `X-Access-Token`. Giữ đường dẫn BE đang gọi, không bắt BE chuyển sang endpoint sự kiện mới.
- [ ] Danh sách API cũ mô tả tenant suy từ user, header tenant dự phòng. Thiết kế SQL mới bắt buộc tenant theo header: cần thống nhất xử lý thiếu/xung đột giữa header, body và danh tính đã xác thực; không tự chọn một giá trị khi mâu thuẫn.
- [ ] Với tác vụ nền, không giả định ContextVar của HTTP tự tồn tại tới worker. Thiết kế rõ cách mang tenant, user, task ID và phạm vi tới worker.

### File sửa

`backend/app/api/integration.py`, `core/runtime.py`, `core/context.py`, `api/identity.py`, `schemas/chat.py`, `schemas/agent.py`, `schemas/reports.py`, `api/chat.py`, `api/agent.py`, `api/reports.py`.

## 5. Module B — Ingest và đồng bộ kho tri thức BE

### Hiện trạng

- Có pipeline convert/OCR, chia chunk, embedding và upsert Qdrant.
- Có API upload và ingest object MinIO; `ObjectStorage` đã có khả năng đọc bucket BE.
- Có liên kết ERP document/version nhưng đang gắn với SQL repository và quyền do AI tự tính.
- Collection hiện tại chưa được xác nhận tách đúng kho BE và kho pháp luật.

### Payload BE đã cung cấp

Upsert gồm các nhóm trường sau; kiểu dữ liệu, trường bắt buộc và envelope còn cần chốt:

| Nhóm | Trường | Xử lý phía AI |
|---|---|---|
| Định danh | `doc_id`, `tenant_id`, `user_id` | `doc_id = sql:{Id}`; tenant payload phải khớp header; user là người thao tác |
| Vị trí file | `bucket`, `object_key` | Tải đúng object; chỉ cho bucket/prefix được cấu hình |
| File | `file_name`, `file_ext`, `file_size`, `sha256` | Kiểm tra định dạng, kích thước, checksum trước công bố index |
| Kho | `partition_id`, `partition_type` | Loại kho `Common` / `Group` / `Personal`; metadata mô tả |
| Chủ sở hữu | `owner_user_id`, `user_group_id`, `folder_id` | Không dùng suy ra quyền truy hồi |
| Văn bản | `title`, `doc_code`, `issuing_agency`, `issued_date` | Metadata cho lọc, hiển thị, trích dẫn |
| Phân loại | `document_type`, `field`, `security_level`, `access_level` | Giữ đúng mã BE; không tự suy diễn thứ bậc độ mật |
| Hiệu lực | `effective_from`, `effective_to`, `keywords` | Metadata; quyền/điều kiện tra cứu vẫn theo BE |
| Phiên bản | `version_group_id`, `version_no` | Giữ tham chiếu; BE nói không cần AI xử lý chuỗi phiên bản |
| Audit | `created_by`, `created_time` | Phân biệt với user gửi sự kiện |

Delete gồm: `doc_id`, `tenant_id`, `user_id`, `reason`, `time`. Reason: `Deleted`, `Expired`, `Archived`, `Removed`.

### Quy trình upsert

1. Nhận upsert qua **`POST /api/documents/upload`**; thêm `object_key` thay cho nội dung file, giữ endpoint BE đang gọi. Kiểm tra token, tenant, ID, schema; chỉ chấp nhận tài liệu đủ điều kiện `Effective` theo contract đã chốt. Quyền chức năng nạp giữ **`Ai.ReportSummary.Create`**; BE cấp quyền này cho vai trò quản lý kho. Quyền chức năng này không thay thế whitelist đọc tài liệu.
2. Ghi nhận/nhận diện sự kiện để xử lý lặp an toàn. Không đưa việc tải/OCR dài vào request nếu BE cần ACK nhanh.
3. Nếu nội dung/checksum và cấu hình embedding/chunking không đổi: cập nhật payload metadata toàn bộ chunk, không tính embedding lại.
4. Nếu file mới/nội dung đổi: tải file tạm, kiểm checksum, convert/OCR, chia chunk, embedding và ghi một thế hệ chỉ mục mới.
5. Chỉ công bố bộ chunk hoàn chỉnh sau khi ghi thành công; dọn bộ cũ sau khi đổi thế hệ. Không trộn chunk hai nội dung trong kết quả.
6. Báo trạng thái thành công/thất bại theo cơ chế BE thống nhất; retry có giới hạn, không làm mất bản index hợp lệ do lỗi tải file nhất thời.

Lưu ý: Qdrant không tự cung cấp transaction nhiều thao tác cho toàn bộ vòng đời này. Cần thiết kế manifest/thế hệ đang active hoặc cơ chế tương đương để retrieval không đọc trạng thái ghi dở.

### Quy trình delete

- [ ] Nhận gỡ qua **`DELETE /api/documents/{doc_id}`**; `doc_id` dạng `sql:{Id}`. Xoá bằng filter bắt buộc `tenant_id + erp_doc_id` trong collection kho BE; xoá tất cả chunk/thế hệ của tài liệu. Chốt reason/time ở DELETE body hay kênh khác và kiểm tra client/proxy hỗ trợ; không tự đổi method.
- [ ] Không yêu cầu bản ghi SQL còn đọc được sau khi BE đã xoá mềm.
- [ ] Gọi delete nhiều lần vẫn thành công nếu tài liệu đã vắng mặt.
- [ ] Chặn ingest đang chạy hoặc sự kiện upsert cũ đưa tài liệu đã xoá trở lại.
- [ ] Xoá cache/chỉ mục phụ liên quan; không xoá file gốc MinIO vì BE quản lý vòng đời file.
- [ ] Không ảnh hưởng collection pháp luật, conversation hoặc tài liệu tenant khác.

Mỗi bản mới là một `doc_id` mới; bản cũ BE gỡ bằng delete reason `Expired`. AI không cần tìm version trước, xử lý `ReplacedByDocId` hay quyết định phiên bản hiện hành. `version_group_id`/`version_no` chỉ lưu tham chiếu. Thế hệ index nội bộ ở trên là cơ chế chống ghi dở cho cùng tài liệu, không phải quản lý phiên bản nghiệp vụ.

`version_no` BE chỉ yêu cầu lưu tham chiếu. Chống sự kiện đảo thứ tự cần thêm `event_id`/revision/thời gian có quy tắc so sánh hoặc đọc lại trạng thái chuẩn từ BE; không tự gán semantics thứ tự cho `version_group_id`.

### Bootstrap và đối soát

- [ ] Nạp ban đầu từ bảng theo điều kiện mục 2.2, theo từng tenant, có phân trang và checkpoint.
- [ ] Không quét bucket; chỉ tải object thuộc các dòng đủ điều kiện.
- [ ] Đối soát định kỳ để phát hiện tài liệu bị xoá/thu hồi nhưng lỡ sự kiện. Chỉ đọc manifest hợp lệ chưa đủ: phải so với các ID đang index hoặc lấy danh sách tombstone/thay đổi.
- [ ] Thống kê số tài liệu đủ điều kiện, đã index, lỗi, thiếu object và chunk mồ côi.

### Metadata chuẩn trên mỗi chunk

Tối thiểu: `erp_doc_id`, `tenant_id`, `partition_id`, `folder_id`, `document_type`, `security_level`, `version_no`, `chunk_index`, nguồn/trang/mục nếu parser có, checksum và định danh thế hệ index.

Có thể lưu thêm metadata BE cung cấp để hiển thị/giải thích nguồn. Không lưu ACL user/role, token hoặc MinIO secret. `doc_type` hiện có có thể là đuôi file; phải tách `file_ext` khỏi `document_type` nghiệp vụ.

### File sửa/thêm

- Sửa: `api/documents.py`, `schemas/documents.py`, `rag/ingestion.py`, `rag/vectorstore.py`, `services/vector_metadata.py`, `services/ai_documents.py`, `services/object_storage.py`, `core/config.py`.
- Thêm đề xuất: `services/knowledge_sync.py`, schema sự kiện tương ứng, script bootstrap/đối soát trong `backend/scripts/`. Handler sự kiện đặt trong `api/documents.py` hoặc module nội bộ được router hiện tại gọi; **không cần thêm public endpoint `knowledge_events`**.
- Tái sử dụng converter/OCR/chunker/embedding; không viết lại nếu đáp ứng định dạng BE gửi.

## 6. Module C — Quyền và truy hồi Qdrant

### Hiện trạng cần sửa

- `build_filter()` bỏ qua `doc_ids=[]`, gây sai nghĩa whitelist rỗng.
- `services/ai_documents.py` đang đọc `repo.document_ids()` để tự tính quyền SQL.
- Có nhánh OR cho kho pháp luật chung; phải tách collection và policy để không mở rộng kho BE ngoài whitelist.
- `toolloop.py` chỉ ép phạm vi cho một số tool; cần hàng rào dùng chung cho cả đọc tài liệu và mở rộng chunk.
- `metadata_filter_required` hiện mặc định false; không dùng cờ chuyển tiếp này để bỏ tenant trong luồng kho BE mới.

### Việc phải làm

- [ ] Tạo một hàm/service xây phạm vi bắt buộc: collection kho BE + tenant header + whitelist ERP document IDs.
- [ ] Áp dụng trước search dense, lexical, BM25, rerank candidate fetch, document search, đọc nguyên văn, lấy metadata, lấy chunk kề và mở rộng parent.
- [ ] Mọi filter do model/người dùng chọn chỉ được AND thêm; không OR để mở quyền.
- [ ] Cùng ID ở tenant khác không được khớp. Không bỏ tenant chỉ vì ID hiện tại có vẻ duy nhất.
- [ ] Kho pháp luật có tool/store riêng và quy tắc quyền riêng; thiếu quyền kho BE không đồng nghĩa tự được tìm mọi nguồn khác.
- [ ] Chuyển/xoá tài liệu hoặc đổi quyền phải rà soát cache, bộ nhớ hội thoại và trích dẫn cũ. Whitelist search mới không tự xoá nội dung đã lưu trong history; cần chốt phạm vi bảo đảm khi thu hồi quyền.
- [ ] Với thông tin định lượng, không cộng các chunk top-k rồi coi là tổng toàn kho. Cần truy vấn nguồn đầy đủ hoặc ghi rõ phạm vi mẫu/tài liệu đã thu thập.

### File sửa/thêm

Sửa `rag/vectorstore.py`, `rag/retrieval.py`, `tools/rag.py`, `services/document_search.py`, `services/ai_documents.py`, `services/vector_metadata.py`, `agents/nodes/qa.py`, `agents/nodes/toolloop.py`, các đường đọc tài liệu/mindmap liên quan.

Thêm đề xuất `services/retrieval_scope.py`. Bỏ phụ thuộc tính ACL ở `services/partition_access.py` trong chế độ tích hợp mới; chỉ xoá file khi không còn caller ở workflow khác.

## 7. Module D — Text-to-SQL PostgreSQL

### Hiện trạng

Code hiện dùng engine discovery, SQL policy, catalogue và thực thi có kiểm soát nhưng nhiều chỗ phụ thuộc SQL Server: sinh T-SQL, metadata SQL Server, driver MSSQL. `ai_session.py` còn bắt buộc `mssql+aioodbc`.

BE sẽ cấp account PostgreSQL chỉ đọc. Không thử kết nối bằng account quản trị hoặc dùng account read-only để chạy các đường ghi nghiệp vụ AI đang có.

### Việc phải làm

- [ ] Hỗ trợ driver PostgreSQL và dialect parser/generator/executor nhất quán; xử lý tên bảng/cột có dấu ngoặc kép và phân biệt hoa thường.
- [ ] Discovery lấy schema/quan hệ/catalog từ PostgreSQL và mô tả nghiệp vụ BE cung cấp.
- [ ] Dùng danh sách bảng/cột được phép, chặn cả truy vấn trực tiếp và qua JOIN, subquery, CTE, `SELECT *` tới cột cấm.
- [ ] Chặn dữ liệu cá nhân nhạy cảm trong `Hrm_EmployeeProfile` và các bảng khác theo danh mục BE xác nhận; không chỉ dựa vào prompt.
- [ ] Ép `TenantId = X-Tenant-Id` trên mọi bảng vật lý có cột này, kể cả lookup/discovery và truy vấn phụ. Không thêm điều kiện cuối câu một cách cơ học làm sai JOIN.
- [ ] Bảng không có TenantId chỉ được mở theo policy riêng; không coi mặc định là dữ liệu công khai.
- [ ] Chốt host tenant NULL: không diễn giải thiếu header thành quyền đọc mọi tenant.
- [ ] Parameter binding cho tenant/giá trị; model không được thay tenant, cấu hình kết nối hoặc policy.
- [ ] Chỉ cho một truy vấn đọc hợp lệ, chặn DML trong CTE, nhiều statement, DDL, gọi hàm nguy hiểm và tác vụ ngoài phạm vi đọc dữ liệu.
- [ ] Transaction PostgreSQL READ ONLY + statement timeout; account DB cũng chỉ có quyền đọc. Có giới hạn dòng, thời gian và số lần sửa SQL.
- [ ] Truy vấn lỗi/rỗng phải trả trạng thái đúng; không suy ra 0 từ không có dữ liệu.
- [ ] Kết quả bị cắt không dùng lập báo cáo đầy đủ; yêu cầu SQL tổng hợp hoặc thu hẹp phạm vi.
- [ ] Trả `query_id`, bảng/cột đã dùng, điều kiện nghiệp vụ/tenant, số dòng, cảnh báo và SQL chuẩn hoá nếu contract cho phép. Không đưa credentials hoặc giá trị nhạy cảm vào kết quả/log.
- [ ] Quyền tài liệu không thay thế policy DB nghiệp vụ. Role BE gửi không được tự mở quyền đọc bảng/cột.

### File sửa

`services/erp_discovery.py`, `services/erp_sql_catalog.py`, `services/erp_sql_policy.py`, các module trong `services/text2sql/`, `db/erp_session.py`, `db/ai_session.py`, `db/ai_repository.py`, `db/erp_auth.py`, `db/ai_models.py`, `schemas/erp.py`, `tools/data.py`, cấu hình và dependency driver.

Rà soát thêm tất cả SQL đặc thù MSSQL ở service/repository: `sp_getapplock`, `json_value`, `isjson`, system views, cú pháp hạn dòng và hàm thời gian. Reflection bảng không tự giải quyết được các SQL viết tay này.

## 8. Module E — Tổng hợp báo cáo từ file và nhiều nguồn

### Yêu cầu đầu vào/đầu ra

Input: câu chat, lịch sử cần thiết, không/có một hoặc nhiều file đính kèm, whitelist tài liệu, tenant/user, task ID và thông tin mẫu/thể thức nếu có. Endpoint giữ `POST /api/reports/aggregate`.

Ví dụ JSON BE đã gửi (contract đầu vào, chưa phải schema hiện tại đã hỗ trợ):

```json
{
  "request": "Tổng hợp kết quả công tác tháng 11/2026",
  "user_id": 11,
  "tenant_id": 2,
  "roles": ["Quản lý dữ liệu"],
  "doc_ids": ["sql:17", "sql:25", "sql:103"]
}
```

Giữ tên `roles` dạng mảng theo ví dụ, không dùng nó tự quyết quyền. Headers vẫn đi kèm như contract chung; kiểm tra khớp user/tenant với body. Khi user chọn tài liệu kho, danh sách doc_ids đã là danh sách được BE thu hẹp. Khi chỉ đính kèm file, BE có thể bỏ doc_ids: chỉ dùng file đã cấp quyền và các nguồn khác được phép, không tự search kho. Tên trường file ID/số lượng file còn cần chốt; không coi ví dụ trên là đã có trường file.

Output: câu trả lời tổng hợp, các mục/bảng báo cáo, nguồn tài liệu + đoạn trích, provenance truy vấn DB, cảnh báo/thiếu dữ liệu, kết quả kiểm tra và file DOCX cho BE.

### Hiện trạng

- `report.py` mặc định gọi một truy vấn ERP từ câu hỏi gốc, rồi dựng bảng Word từ `data.queries`.
- Nhánh tài liệu cũ chủ yếu đọc bảng kiểm kê thiết bị trong báo cáo đơn vị; không phải tổng hợp tự do nhiều tài liệu.
- Có code biểu đồ/đối chiếu nhân sự, thiết bị nhưng nhánh ERP mới không tạo dữ liệu đầu vào tương ứng.
- `toolloop.py` đã có vòng chọn công cụ nhưng chưa phải pipeline thu thập bằng chứng và xuất báo cáo nhiều nguồn. Tool `generate_docx` hiện đánh dấu side effect và bị dừng chờ duyệt trong vòng lặp; không ghép nguyên vòng lặp rồi kỳ vọng nó tự xuất file.

### Pipeline cần xây

1. **Chuẩn hoá yêu cầu:** chủ đề, kỳ, phạm vi, tiêu chí, tài liệu được phép, tệp đính kèm. Nếu thiếu thông tin quyết định thì yêu cầu bổ sung; giả định phải được ghi lại và truyền tới truy vấn.
2. **Lập kế hoạch nguồn:** model chọn công cụ trong danh sách đã được code giới hạn. Kho chung/nhóm/cá nhân là metadata của nguồn được phép, không phải lý do mở whitelist.
3. **Đọc file đính kèm:** parse nội dung và bảng; giữ file ID, trang/mục, đoạn trích. Nếu file đủ bằng chứng thì có thể không cần truy vấn nguồn khác.
4. **Tìm kho:** tìm nội dung liên quan trong whitelist. Với yêu cầu tổng hợp nhiều báo cáo, có chiến lược thu thập đủ tài liệu thay vì chỉ dùng vài chunk top-k.
5. **Truy vấn DB:** dùng công cụ PostgreSQL có policy cho các chỉ tiêu cần dữ liệu cấu trúc/tổng toàn bộ.
6. **Hợp nhất:** khử trùng theo tài liệu/phiên bản/nội dung; phân biệt kỳ, đơn vị đo và phạm vi; không cộng đôi cùng dữ liệu đến từ file và DB.
7. **Tính toán:** dùng code/SQL cho tổng, chênh lệch, tỷ lệ; lưu nguồn toán hạng. Không yêu cầu model tự bịa phép tính rồi kiểm bằng việc con số có xuất hiện đâu đó trong nguồn.
8. **Viết báo cáo:** kết luận có bằng chứng, nêu mâu thuẫn và phần thiếu. Không mặc định CSDL luôn đúng hơn tài liệu; áp quy tắc ưu tiên nguồn BE/nghiệp vụ thống nhất.
9. **Kiểm tra:** đối chiếu số, citation, phạm vi, dữ liệu bị cắt, độ đầy đủ; lỗi thì sửa giới hạn số lượt hoặc trả thiếu dữ liệu rõ ràng.
10. **Xuất DOCX:** dựng từ chính nội dung cuối đã kiểm tra. Xuất file là bước tất định được workflow cho phép, không phụ thuộc model tự gọi tool ghi.
11. **Bàn giao:** câu trả lời và file cùng provenance; cập nhật task tiến độ/kết quả.

### File đính kèm

- [ ] Dùng **`POST /api/agent/upload` với `ingest=false`** (BE đang gọi) để nhận `file_id`, request tổng hợp sau dùng JSON; chốt contract nhiều file. Giữ khác biệt với đường chat tạo bản ghi kho cá nhân rồi gọi `/api/documents/upload`: đường đó là ingest lâu dài do BE quản lý.
- [ ] Kiểm quyền file theo tenant/user, giới hạn kích thước/định dạng, OCR khi cần.
- [ ] Tái sử dụng `services/report_sources.py` nếu cần retrieval cho file dài. Chỉ mục nguồn tạm hiện đã tách collection và có TTL.
- [ ] Không đồng nhất file đính kèm với tài liệu kho đã được duyệt. Muốn lưu lâu dài vào kho phải qua vòng đời BE.
- [ ] Không tự upload lại vào kho BE hoặc tạo bản ghi tài liệu vì người dùng đính kèm để làm báo cáo.

### File sửa/thêm

- Sửa: `schemas/reports.py`, `api/reports.py`, `agents/state.py`, `agents/graph.py`, `agents/nodes/report.py`, `agents/nodes/toolloop.py`, `agents/prompts.py`, `tools/registry.py`, `tools/rag.py`, `tools/data.py`.
- Tái sử dụng và điều chỉnh: `services/report_sources.py`, `services/session_files.py`, `documents/parser.py`, `documents/verify.py`, `documents/docx_builder.py`, `agents/references.py`.
- Thêm đề xuất: `agents/nodes/report_research.py` để thu thập bằng chứng và schema evidence/provenance có cấu trúc.
- Rà soát `agents/planner.py`: planner nghiệp vụ hiện không thay thế planner chọn nguồn bên trong báo cáo.
- Nếu giữ giao diện local: sửa `frontend/js/app.js` và `frontend/js/api.js` để không ép nguồn `csdl`, hỗ trợ file/whitelist theo contract.

## 9. Module F — Tác vụ nền, tiến độ, file kết quả

### Việc phải làm

- [ ] Gắn mỗi lượt với `X-Erp-Task-Id`; kiểm task thuộc đúng tenant/user và đúng loại nghiệp vụ theo contract BE.
- [ ] Có các giai đoạn tiến độ: nhận yêu cầu, đọc file, tìm nguồn, truy vấn, tổng hợp, kiểm tra, xuất file, hoàn tất/lỗi.
- [ ] Chốt BE gọi polling hay AI callback. SSE là kênh stream khi kết nối còn mở, không thay thế trạng thái bền vững của job nền.
- [ ] Chốt nơi lưu job/lease/retry. Account PostgreSQL chỉ đọc không đáp ứng hàng đợi và các đường ghi SQL hiện tại.
- [ ] Không giữ transaction DB đọc suốt thời gian chờ LLM hoặc OCR.
- [ ] Theo client BE hiện tại, **BE kéo file từ AI**. Trả `download_url` dạng **`/api/reports/download/{name}`** cho báo cáo; đường dẫn phải bắt đầu `/api/` và chứa `/download/`. BE `DownloadAsync` đang kiểm tra quy tắc này. Không trả local `output_path`, `minio:` hoặc URL tuỳ ý thay download_url. Kiểm quyền tải và thời hạn file vẫn phải chốt. Không cần xây API upload DOCX về BE nếu không có yêu cầu mới.
- [ ] Chốt thời hạn file, giới hạn tải và nơi BE lưu lâu dài; người dùng nhận file qua BE có kiểm quyền.
- [ ] Trả nguồn tài liệu với `doc_id`, chunk/trang/mục nếu có, đoạn trích; nguồn file đính kèm với `file_id`; nguồn SQL với query ID, bảng, điều kiện, cảnh báo.
- [ ] Chốt thu hồi quyền trong khi job đang chạy: whitelist snapshot tại lúc hỏi hay phải xin lại trước khi trả kết quả. Không coi job cũ tự cập nhật quyền.

### File sửa/thêm

`services/task_queue.py`, `services/tasks.py`, `services/erp_tasks.py`, `services/ai_outputs.py`, `agents/progress.py`, `api/tasks.py`, `api/files.py`, `api/reports.py`, `schemas/tasks.py`, `schemas/reports.py`.

Thêm `services/be_client.py` nếu cần gọi API tiến độ/kết quả BE. Không tự cho rằng callback hoặc API ghi đã tồn tại.

## 10. Giữ lại, thay thế và dọn code cũ

| Thành phần | Hướng xử lý |
|---|---|
| Converter, OCR, chunking, embedding, reranker | Giữ, điều chỉnh metadata và routing collection |
| DOCX builder, references, kiểm số | Giữ, mở rộng kiểm provenance và phép tính |
| ObjectStorage đọc MinIO | Giữ, xác thực bucket/prefix và xử lý FileUrl theo contract |
| Collection pháp luật và versioning luật | Giữ riêng, không xoá khi bootstrap kho BE |
| `partition_access.py` và SQL ACL trong `ai_documents.py` | Bỏ khỏi luồng kho BE mới; xoá sau khi không còn caller |
| Nhánh báo cáo cố định nhân sự/thiết bị | Thay trong workflow tổng hợp mới; giữ chức năng chuyên biệt nếu còn được dùng |
| AI tự tạo/sửa bản ghi tài liệu, task, kết quả trong SQL | Rà soát, chuyển theo trách nhiệm hai bên; account mới chỉ đọc |
| `doc_id=[]` nghĩa không lọc | Bỏ semantics này ở whitelist quyền |
| OR kho luật vào filter kho BE | Thay bằng tool/store riêng và policy nguồn rõ ràng |
| Driver và SQL MSSQL | Thay ở các đường chuyển PostgreSQL; không xoá hỗ trợ cũ nếu vẫn có deployment cần dùng |

Không xoá bucket, collection cũ, dữ liệu hoặc script vận hành trước khi xác nhận migration và rollback.

## 11. Kiểm thử và tiêu chí nghiệm thu

### Ingest/đồng bộ

- [ ] Effective + đủ điều kiện được nạp; Draft/Expired/Archived/chưa duyệt không được nạp.
- [ ] Mẫu, slide, backup cùng bucket không lọt vào collection kho BE.
- [ ] Gửi upsert trùng không tăng số chunk vô hạn.
- [ ] Sửa metadata/chuyển folder/kho cập nhật mọi chunk, không embed lại khi nội dung không đổi.
- [ ] Nội dung đổi không trộn chunk cũ/mới; checksum sai và file tải lỗi không công bố index hỏng.
- [ ] Delete lặp, delete khi row SQL đã xoá mềm, delete trong lúc ingest và upsert cũ tới sau delete đều có hành vi được quy định.

### Quyền

- [ ] Whitelist A không trả B; whitelist rỗng không trả tài liệu kho BE.
- [ ] Cùng doc ID khác tenant không truy cập chéo.
- [ ] Tool đọc trực tiếp, metadata, chunk kề và mở rộng parent không vượt whitelist.
- [ ] Model tự truyền danh sách rộng hơn vẫn bị giới hạn.
- [ ] Đổi quyền và gửi whitelist mới có hiệu lực mà không cập nhật Qdrant.
- [ ] Kho luật không bị lẫn vào kho BE; history/cache tuân theo chính sách thu hồi quyền đã chốt.

### PostgreSQL

- [ ] JOIN/CTE/subquery/lookup đều áp tenant đúng; câu hỏi yêu cầu tenant khác không đổi được phạm vi.
- [ ] Cột nhạy cảm bị chặn cả qua alias, wildcard và truy vấn lồng nhau.
- [ ] DML/DDL/multiple statements bị chặn; transaction READ ONLY và timeout có hiệu lực.
- [ ] Dữ liệu rỗng, lỗi và bị cắt được phân biệt; số liệu tổng hợp có phạm vi rõ.

### Báo cáo

- [ ] Chỉ file đủ dữ liệu: không cần ép gọi DB/kho.
- [ ] Không file: dùng kho/DB theo yêu cầu và quyền.
- [ ] Nhiều nguồn: không cộng trùng; nêu chênh lệch kỳ/đơn vị/phạm vi.
- [ ] Top-k chunk không được trình bày như thống kê toàn bộ kho.
- [ ] Final answer và DOCX cùng số liệu, nguồn truy ngược được.
- [ ] Task có tiến độ, lỗi rõ; BE nhận/tải được DOCX thực tế.

File test đề xuất: `test_knowledge_events.py`, `test_knowledge_sync.py`, `test_retrieval_scope.py`, `test_postgres_policy.py`, `test_report_research.py`, `test_report_delivery.py`; cập nhật test hiện có cho mapping/contract/ingest/report/toolloop. Không chỉ sửa mock để test pass; cần integration test với PostgreSQL/Qdrant/MinIO thử nghiệm khi có môi trường.

## 12. Các câu hỏi còn cần BE xác nhận

1. Phương án AI đề xuất ở mục 15: JSON object_key, HTTP 202 và polling theo job_id. Cần BE xác nhận contract chi tiết và lịch chuyển caller multipart cũ. Payload chưa có LifecycleStatus/ApprovalStatus: BE bảo đảm chỉ gửi Effective hay AI đọc lại DB?
2. Tài liệu Effective chuyển về Draft/thu hồi duyệt có gửi delete không, reason nào? Kho cá nhân/nhóm upload xong có luôn Effective không?
3. Đã chốt bản mới có doc_id mới và delete bản cũ. Còn cần event_id/revision cho sửa metadata cùng doc_id, thứ tự upsert/delete và cách retry. Reason/time của DELETE đặt ở đâu, timezone nào?
4. Có API replay/đối soát sự kiện không? Bootstrap theo tenant phân trang thế nào?
5. RAG dùng filters.doc_ids không rỗng; báo cáo dùng doc_ids cấp cao nhất, file-only có thể thiếu. Cần chốt mã lỗi thiếu/rỗng, giới hạn danh sách và cách xử lý xung đột nếu caller gửi cả hai vị trí.
6. User/tenant header và body phải đối chiếu thế nào? Tenant theo header bắt buộc hay còn suy từ user như tài liệu API cũ? Dữ liệu host NULL xử lý thế nào? Chat gửi role hay roles, dạng gì (báo cáo đã có ví dụ roles mảng)?
7. Schema metadata chi tiết: kiểu ID, checksum, ngày giờ, mã phân loại, field bắt buộc/null. Với file đính kèm, báo cáo nhận file_id/file_ids ở trường nào, có hỗ trợ nhiều file không?
8. Account DB đã kết nối được; còn cần allowlist bảng/cột, PII, timeout, bảng không TenantId, phiên bản PostgreSQL đích và kế hoạch TLS.
9. X-Erp-Task-Id đã chốt; còn API cập nhật tiến độ/lỗi/trạng thái và bên ghi task, summary, index status, phiên bản kết quả, nguồn. Account DB chỉ đọc không ghi được các bảng này.
10. BE đã có cơ chế kéo DOCX từ /api/.../download/; còn cần response field chính thức, retention, xác thực tải và trạng thái đã nhận. Polling/callback cho job nền và SSE sự kiện ra sao?
11. Quyền thu hồi trong job đang chạy/history/câu trả lời đã lưu áp dụng tới đâu? Có xin lại whitelist trước bàn giao không?
12. Kho pháp luật tách khỏi kho BE; nguồn này có được dùng tự động trong báo cáo hay cần quyền/cờ riêng? Quy tắc ưu tiên DB so với tài liệu đã ký là gì?

## 13. Thứ tự triển khai và bàn giao

### Giai đoạn 1 — Contract và nền tảng

Chốt các câu hỏi chặn triển khai; nhận account read-only và danh sách policy; cố định payload/header/ID/tenant. Xác định bản code/dịch vụ server đích và cấu hình collection.

### Giai đoạn 2 — Kho BE và hàng rào quyền

Tạo collection riêng, chuẩn hoá metadata, whitelist bắt buộc dùng chung. Thêm upsert/delete, bootstrap và đối soát. Chạy test tenant/rỗng/xoá/đảo sự kiện trước khi đưa vào hỏi đáp.

### Giai đoạn 3 — PostgreSQL

Chuyển dialect/driver/discovery/policy; kiểm READ ONLY, tenant, PII, timeout bằng môi trường thử nghiệm. Tách các đường ghi nghiệp vụ hiện có khỏi account chỉ đọc.

### Giai đoạn 4 — Tổng hợp nhiều nguồn

Thêm file đính kèm, planner chọn nguồn và evidence có cấu trúc; tính toán có nguồn, kiểm nội dung và dựng DOCX từ final answer.

### Giai đoạn 5 — Tác vụ và triển khai

Hoàn thiện tiến độ/kết quả BE, retry và đường download DOCX tương thích client BE. Bootstrap dữ liệu thử, nghiệm thu end-to-end, chuyển cấu hình có rollback. Chỉ dọn luồng ACL/collection cũ sau khi không còn phụ thuộc.

Đầu ra bàn giao: contract API có ví dụ, file cấu hình mẫu không chứa secret, hướng dẫn bootstrap/đối soát, ma trận test, danh sách thay đổi code, hướng dẫn vận hành và rollback. Không kèm khoá truy cập hoặc mật khẩu thực tế.

## 14. Đối chiếu API BE đang gọi và thay đổi tương thích

Nguồn: [Danh_sach_API_BE_goi_AI.md](Danh_sach_API_BE_goi_AI.md) và các ảnh trao đổi BE được cung cấp trong hội thoại. Danh sách API phản ánh caller hiện tại; media type/object_key và schema tổng hợp mới phải được cập nhật trong OpenAPI sau khi triển khai, không coi đã hỗ trợ chỉ vì giữ nguyên URL.

| Endpoint hiện có | Việc triển khai / tương thích |
|---|---|
| `POST /api/documents/upload` | Giữ URL. Thêm upsert theo object_key + metadata, AI tải MinIO. Nạp dùng quyền chức năng `Ai.ReportSummary.Create`, BE cấp cho quản lý kho. Rà soát dependency hiện tại ở code AI cho khớp; không nhầm quyền chức năng nạp với ACL đọc. |
| `DELETE /api/documents/{doc_id}` | Giữ URL. Nhận ID sql, tenant/user và reason/time theo contract mới. Chỉ gỡ index phía AI, không tự xoá bản ghi/file BE. |
| `POST /api/chat/qa`, `/api/chat/qa/stream` | Giữ whitelist ở filters.doc_ids, citation và SSE. Chỉ tìm trong danh sách BE gửi; chọn tài liệu cụ thể thì không mở rộng ra kho khác. |
| `POST /api/chat/search`, `/api/documents/search` | Áp cùng phạm vi tenant/whitelist. Giữ giới hạn hiện BE mô tả: top_n/limit không quá 50. |
| `POST /api/agent/chat`, `/api/agent/chat/stream` | Chuẩn hoá doc_ids và giới hạn mọi tool. Đường dự phòng từ ReportSummaryAppService không được bỏ whitelist hoặc trả kết quả khác contract. |
| `POST /api/agent/upload` | Giữ multipart, ingest=false và trả file_id. File tạm không tự trở thành tài liệu kho. |
| `POST /api/reports/aggregate` | Mở rộng schema theo JSON request/user_id/tenant_id/roles/doc_ids, thêm file theo trường đã chốt; tự chọn nguồn và trả DOCX + provenance; nhận X-Erp-Task-Id. |
| `GET /api/reports/download/{name}` | Trả file cho BE kéo qua DownloadAsync, có xác thực/phạm vi; đường dẫn tương đối /api/.../download/ được client chấp nhận. |
| `POST /api/chat/conversations`, `DELETE /api/chat/history/{conversation_id}` | Giữ ownership hội thoại; rà soát nội dung history khi đổi/thu hồi quyền. |
| `/api/admin/*`, `/health` | Giữ quản trị model/Agent và health; không trộn X-Api-Key quản trị với X-Access-Token nghiệp vụ. |
| API soát/tóm tắt/mindmap/slide/mẫu hiện có | Giữ hoạt động; kiểm tra caller chung khi đổi repository, dialect, ID và routing collection. Không đổi toàn bộ API ngoài phạm vi mà thiếu kiểm thử hồi quy. |

### Việc tồn từ phía BE cần đưa vào backlog

- [ ] `/api/reports/aggregate` đang báo chưa được cấp bảng/cột ERP: sửa theo policy PostgreSQL đã chốt; không chữa bằng mở tất cả bảng/cột hoặc tắt tenant filter.
- [ ] `/api/presentations/create` nguồn CSDL từng trả 502: kiểm thử hồi quy sau khi chuyển DB/policy, xác minh lỗi còn tái hiện trước khi sửa.
- [ ] Chat QA/agent từng lẫn suy nghĩ của Qwen và model cấu hình sai: tách reasoning khỏi final answer/SSE/DOCX; đồng bộ model Agent BE với model thực sự phục vụ. Server đã thử model Qwen3.6 thành công không chứng minh cấu hình mọi Agent đã đồng bộ.
- [ ] Quyền nạp `Ai.ReportSummary.Create`: kiểm tra code endpoint thực tế và cấu hình role BE cùng lúc; không chỉ thay tài liệu.
- [ ] Gợi ý metadata UC14 chưa có API, BE đang giả lập: backlog riêng, không coi là điều kiện để ingest/RAG/tổng hợp mới chạy được trừ khi hai bên thay đổi phạm vi.

### Kiểm thử contract bổ sung theo trao đổi mới

- [ ] Gửi đúng JSON mẫu tổng hợp tại mục 8: trường roles/doc_ids không bị Pydantic âm thầm bỏ qua, tool chỉ thấy tài liệu được cấp.
- [ ] RAG và tổng hợp truy cập cùng tài liệu/chunk trên cùng collection BE; upsert/delete một lần có hiệu lực ở cả hai tính năng.
- [ ] Bản mới doc_id B và delete Expired doc_id A: chỉ gỡ A; AI không xử lý ReplacedByDocId và không tự gộp/xoá theo version_group_id.
- [ ] Giữ tương thích caller cũ hoặc triển khai hai bên có phối hợp khi đổi upload từ file sang object_key; không đoán media type mới.
- [ ] RAG whitelist rỗng bị chặn/validation theo contract; file-only thiếu doc_ids không được search toàn kho.
- [ ] Trả download_url đúng mẫu client BE chấp nhận, BE tải được DOCX; không trả chỉ đường dẫn local hoặc URI MinIO.

### Những đề xuất cũ được thay thế

- Không tạo public endpoint sự kiện mới: dùng POST upload và DELETE document hiện có.
- Không xây collection kho riêng cho tổng hợp: dùng chung collection kho BE với RAG. Chỉ mục file đính kèm tạm nếu có vẫn là dữ liệu tạm, không phải kho lâu dài thứ hai.
- Không yêu cầu AI quản lý chuỗi phiên bản nghiệp vụ; chỉ lưu metadata tham chiếu và xử lý sự kiện theo doc_id.
- Không còn câu hỏi lựa chọn push DOCX hay pull ở mức kiến trúc mặc định: giữ BE pull theo DownloadAsync đang có; chỉ thay nếu BE yêu cầu mới.
- Không cần xin lại account DB: đã nhận và thử kết nối thành công; còn triển khai driver/policy và làm rõ quyền thực tế, TLS, phiên bản.

## 15. Bổ sung sau khi trả lời bốn câu hỏi BE

Phần này ghi phương án phía AI đã soạn để trao đổi với BE. Người dùng đã đồng ý hướng dùng ID tài liệu BE trực tiếp. Chưa có bằng chứng BE đã xác nhận toàn bộ schema/job API; các endpoint bổ sung chưa được triển khai. Khi có khác biệt về lựa chọn thiết kế với các mục trước, dùng phương án mới tại đây; những chi tiết chưa chốt vẫn cần xác nhận.

### 15.1. Upsert JSON và file đính kèm multipart

- Giữ `POST /api/documents/upload`, bổ sung luồng **JSON** gồm object_key, bucket và metadata đã thống nhất. AI tải file MinIO; không gửi bytes file trong luồng này.
- Đề xuất thêm event_id và revision tăng theo từng tài liệu để chống trùng/đảo thứ tự; BE và AI cần thống nhất bên sinh, tính đơn điệu và quy tắc retry.
- Giữ `DELETE /api/documents/{doc_id}`; đề xuất JSON body chứa event_id, revision, reason và thời điểm. BE trước đó dùng tên `time`, ví dụ AI từng đề xuất `occurred_at`: phải chốt một tên chính thức trước triển khai, không coi hai trường tự tương đương.
- `/api/agent/upload` vẫn multipart với **ingest=false** cho tệp đính kèm tạm: multipart truyền bytes, ingest=false tắt tự nạp kho. Đây là hai quyết định độc lập.
- Code hiện tại: documents/upload bắt buộc file multipart và ingest đồng bộ; agent/upload lưu file trả file_id, mặc định ingest=true và có thể ingest nền. Vì vậy BE cần gửi rõ ingest=false cho file tạm; JSON object_key là thay đổi cần làm, chưa có sẵn.
- Nếu muốn tệp đính kèm cũng dùng tham chiếu MinIO thay bytes, thiết kế thêm contract riêng; không âm thầm đổi đường agent/upload đang được BE dùng.
- BE quyết định kho, thư mục, bucket/object_key của tài liệu lâu dài. AI đọc đúng tham chiếu BE cấp, không tự chọn partition hoặc đường lưu file gốc.
- Dev/test tiếp tục với endpoint **s3.tpvtech.vn** theo chỉ đạo mới; chốt HTTPS/cổng, credentials và bucket của môi trường này trước khi thử. Không mặc định dùng credentials của 192.168.1.170. Endpoint 192.168.1.170:9000 đã thử từ server AI và bị TCP/HTTP timeout; chưa xác thực được bucket/key ở endpoint đó.

### 15.2. Lập chỉ mục bất đồng bộ

Đề xuất trả HTTP 202 sau khi đã nhận và lưu công việc đủ bền vững để xử lý:

```json
{
  "job_id": "<job-id>",
  "doc_id": "sql:17",
  "status": "queued"
}
```

BE polling **`GET /api/documents/jobs/{job_id}`** (endpoint mới đề xuất). Trạng thái gồm queued, processing, indexed, deleted, failed; indexed trả chunk_count, failed trả error_code/message. Delete cũng có job nếu xử lý nền. BE ghi IndexStatus từ kết quả, AI không ghi DB BE bằng account read-only.

- [ ] Thiết kế nơi lưu job, quyền đọc job theo tenant/user hoặc tài khoản dịch vụ và thời hạn giữ kết quả.
- [ ] Giữ cùng job/kết quả khi nhận event_id trùng, không enqueue vô hạn.
- [ ] Xác định status code, response schema, polling interval và retry khi BE mất kết nối.
- [ ] Tách job ingest khỏi X-Erp-Task-Id của workflow báo cáo; không mặc định hai ID là một.
- [ ] Kiểm tra thứ tự route jobs trước route động `/{doc_id}` để tránh xung đột đường dẫn.

### 15.3. ID BE làm định danh chính, bỏ phụ thuộc AiServerDocId

Hiện tại luồng SQL mapping dùng `sql:{Id}` để đọc bản ghi, lấy mã nội bộ từ AiServerDocId rồi tìm chunk. AI còn có các bước ghi mã/trạng thái vào bảng tài liệu. Account read-only không thực hiện được các bước ghi này.

Thiết kế mới:

```text
BE: AI_KnowledgeDocuments.Id = 17, TenantId = 2
API: doc_id = "sql:17", tenant_id = 2
Qdrant payload mỗi chunk: erp_doc_id = 17, tenant_id = 2
```

- Ingest, whitelist, trích dẫn và delete đều trao đổi bằng `sql:{Id}`; AI parse ID để xây filter có tenant.
- ID point/chunk Qdrant vẫn phải duy nhất, có thể sinh từ tenant + ID tài liệu + thế hệ index + chunk index. Không dùng một point ID sql:17 cho mọi chunk.
- BE không cần lưu mã băm/ID point nội bộ để truy hồi được. Không yêu cầu ghi/cập nhật AiServerDocId trong luồng mới.
- ID nội bộ nếu trả ra chỉ phục vụ chẩn đoán, không phải điều kiện để BE sử dụng ingest/search/delete.
- Mỗi phiên bản nghiệp vụ mới có doc_id riêng. BE gửi delete tài liệu cũ; AI không tự sửa quan hệ version hoặc ReplacedByDocId.

Checklist chuyển đổi dữ liệu và code:

1. Rà soát caller của resolve_ids, public_ids, scoped_id, document_ids và mọi nơi phụ thuộc AiServerDocId trong repository, ingestion, retrieval, metadata, trích dẫn, delete và cache.
2. Đối soát mapping cũ khi còn đọc được AiServerDocId để bổ sung erp_doc_id/tenant_id và metadata chuẩn vào chunk, hoặc ingest lại vào collection kho BE mới. Không cần tính lại embedding nếu chỉ bổ sung payload và giữ collection/model tương thích.
3. Mapping thiếu/trùng phải được thống kê, không tự gán một mã băm cho nhiều tài liệu/tenant. Không áp backfill kho BE vào kho pháp luật.
4. Đảm bảo tài liệu mới không có AiServerDocId vẫn ingest, search, trích dẫn và delete được chỉ bằng ID BE.
5. Kiểm thử whitelist rỗng, tenant khác, tài liệu cũ/mới và xoá sau khi BE đã soft-delete row.
6. Phối hợp lịch chuyển BE/AI, backup và rollback trước khi bỏ đường mapping cũ.
7. Chỉ chuyển toàn hệ thống sang account read-only sau khi xử lý thêm các đường ghi task, output version, summary và index status. Bỏ ghi AiServerDocId chưa đủ để tất cả workflow chạy bằng account read-only.

Không bắt buộc xoá cột AiServerDocId khỏi schema BE; chỉ ngừng phụ thuộc và ngừng ghi trong luồng mới.

### 15.4. Quyền gỡ chỉ mục

Đề xuất đổi dependency DELETE từ Admin-only sang cùng quyền nạp **Ai.ReportSummary.Create**. BE kiểm quyền người thao tác với tài liệu trước khi phát sự kiện; AI kiểm xác thực dịch vụ, quyền chức năng và tenant, không tự tính lại ACL kho.

- [ ] Quản lý dữ liệu/chủ kho cá nhân phải được BE cấp quyền chức năng phù hợp; có tên vai trò hoặc sở hữu kho không tự động cấp quyền gọi API.
- [ ] Sự kiện hết hiệu lực tự động dùng danh tính dịch vụ được cấp quyền, không giả danh user bất kỳ.
- [ ] Tách quyền gỡ chỉ mục khỏi quyền xoá file MinIO/bản ghi BE; API AI chỉ gỡ dữ liệu dẫn xuất.
- [ ] Test delete hợp lệ không cần Admin, request thiếu quyền bị chặn và không thể xoá chéo tenant.

## 16. Triển khai Module A tại local

Đã thêm biên contract HTTP và ngữ cảnh request trong code local (chưa deploy lên server):

- API nghiệp vụ `/api/*` yêu cầu X-Access-Token hợp lệ, X-User-Id số nguyên dương và X-Tenant-Id số nguyên không âm. Không fallback tenant từ `.env` khi gọi API BE. `/api/admin/*` tiếp tục dùng X-Api-Key; health ngoài `/api/` không đổi. Các header đã được khai báo trong OpenAPI của router nghiệp vụ.
- Thiếu/sai token trả 401; token nghiệp vụ chưa cấu hình trả 503. Thiếu/sai định dạng danh tính, task ID hoặc whitelist trả 422. Body user khác header trả 403 PARTITION_DENIED; body tenant khác header trả 403 TENANT_MISMATCH. Lỗi giữ envelope/requestId hiện có.
- `user_id`, `tenant_id`, `roles` được nhận trong schema chat/agent/tổng hợp. Nếu gửi user/tenant trong body phải khớp header; roles chỉ được giữ làm ngữ cảnh, không cấp quyền. Quyền chức năng vẫn qua cơ chế account đã xác minh hiện có; chuyển DB/ACL là phần việc tiếp theo.
- Chuẩn hoá doc_ids dạng sql:{Id}, bỏ phần tử trùng; nhận filters.doc_ids và doc_ids cấp cao nhất. Nếu đồng thời gửi hai nơi với tập ID khác nhau thì từ chối 422, không tự chọn một danh sách.
- RAG QA/QA stream/chat search/document search yêu cầu whitelist không rỗng. Agent/tổng hợp thiếu whitelist có phạm vi kho đóng (vẫn có thể xử lý file/nguồn khác được phép). Không diễn giải danh sách rỗng thành toàn kho.
- Ngữ cảnh quyền bất biến được giữ trong ContextVar, cách ly request đồng thời/SSE và reset khi kết thúc. Lớp restrict dùng chung thêm AND tenant + whitelist để tool không mở rộng phạm vi trong giai đoạn chuyển tiếp. Cơ chế mapping AiServerDocId/SQL ACL cũ vẫn còn và có thể thu hẹp thêm; chưa thay thế Module B/C hoặc hoàn tất migration collection.
- AggregateRequest nhận thêm doc_ids, file_id, history; API chuyển tiếp vào workflow/state cùng user/tenant/roles từ ngữ cảnh đã xác thực. Đây là chuẩn bị đầu vào; chưa có pipeline tự đọc file/chọn nhiều nguồn của Module E.
- Hàng đợi hiện có lưu snapshot đã xác thực trong metadata nội bộ của task, không lưu token, và phục hồi khi worker chạy. Worker kiểm khớp user/tenant với chủ task; task cũ thiếu snapshot không được tự mở kho. Retry giữ snapshot cũ, không mở rộng theo người retry. Chính sách xin lại whitelist khi thu hồi quyền trong job vẫn cần BE chốt.

File chính mới: `backend/app/core/request_context.py`. Test contract mới: `backend/tests/test_integration_contract.py`.

Chạy test tại thư mục backend bằng môi trường có dependencies dev:

```bash
AI_DATABASE_URL='' ERP_DATABASE_URL='' QDRANT_URL='http://127.0.0.1:1' QDRANT_API_KEY='' python -m pytest tests/test_integration_contract.py tests/test_admin_integration.py tests/test_identity.py tests/test_be_contract.py tests/test_uc37.py tests/test_toolloop.py -q
```

Không có thay đổi `.env`, credentials, driver PostgreSQL, endpoint ingest JSON/job mới hoặc triển khai server trong phạm vi Module A. MinIO s3.tpvtech.vn chưa được kiểm tra kết nối ở lượt triển khai Module A.

Kết quả kiểm thử local Module A: **209 passed** trên 11 file test (contract mới, admin integration, identity, BE contract, UC37, toolloop, upload kho, Presenton proxy, OCR, mindmap, giao việc). Có 11 cảnh báo thư viện/deprecation/local Qdrant; không có test failed. Đây là kiểm thử với mock/SQLite/Qdrant local, không phải nghiệm thu với BE, PostgreSQL hoặc MinIO thật. Test chạy trong virtualenv tạm `/tmp/tpv-module-a-venv`, DB URL được vô hiệu hoá và Qdrant trỏ loopback để không dùng dịch vụ thật.
