# Kế hoạch tích hợp kho BE và tổng hợp báo cáo nhiều nguồn

Cập nhật: 08/12/2026 — Asia/Ho_Chi_Minh.

Đây là kế hoạch công việc hiện hành, tổ chức theo module. Mỗi yêu cầu chỉ được mô tả tại module phụ trách; khi BE thay đổi yêu cầu, sửa ngay mục tương ứng. Không bổ sung các chương theo lịch sử hội thoại. `[x]` là đã làm ở local, chưa đồng nghĩa đã deploy hoặc BE nghiệm thu. `[ ]` là còn phải làm.

## 1. Tổng quan và thứ tự thực hiện

| Module | Phạm vi | Trạng thái | Điều kiện để hoàn tất |
|---|---|---|---|
| A | Contract HTTP, danh tính, ngữ cảnh quyền | Đã triển khai local; sửa lỗi tại `be51cff` | BE kiểm tra contract và nghiệm thu trên môi trường tích hợp |
| B | Ingest, cập nhật, xoá tài liệu và chuyển đổi ID | Đã triển khai code và test trên yuu; chưa nghiệm thu tài liệu BE thật | BE xác nhận contract và cung cấp file manifest thực trên MinIO dev |
| C | Truy hồi kho BE theo whitelist, tách kho pháp luật | Đã triển khai local tại `bdbb670`; chưa deploy C | BE nghiệm thu whitelist, cache/history và policy nguồn luật |
| D | Text-to-SQL PostgreSQL chỉ đọc | Đã triển khai local, kiểm thử PostgreSQL 18 tạm; chưa deploy D | BE xác nhận allowlist/chỉ tiêu, đối chiếu trên PostgreSQL đích |
| E | Tổng hợp báo cáo từ file, kho và DB | Đã triển khai local và nối worker F; chưa deploy | Nghiệm thu với LLM/task/schema/file BE thật; chốt mẫu, nhiều file và định nghĩa chỉ tiêu |
| F | Tác vụ nền, tiến độ, nguồn và giao DOCX | Đã triển khai local; người dùng chọn polling, BE tự ghi DB | BE nghiệm thu contract, retention và snapshot quyền; chưa deploy |

Thứ tự: xác nhận contract A → xây nền job cần cho B → B và C → D → E → hoàn thiện F → nghiệm thu và triển khai. Có thể làm D độc lập với B/C; E chỉ được bật nguồn nào đã sẵn sàng và được phép.

### Kiến trúc đích

```text
BE lưu tài liệu và file MinIO
  → gửi upsert/delete
  → AI đồng bộ collection kho BE

BE gửi yêu cầu + whitelist + file đính kèm nếu có
  → A: xác thực và giữ ngữ cảnh
  → E: lập kế hoạch nguồn
       → C: tìm kho BE trong whitelist
       → D: truy vấn PostgreSQL có policy
       → đọc file đính kèm
       → kho pháp luật riêng nếu được phép
  → hợp nhất bằng chứng → kiểm tra → dựng câu trả lời và DOCX
  → F: cập nhật tiến độ, trả nguồn và đường tải cho BE
```

### Phân công trách nhiệm

| BE | AI |
|---|---|
| Tính quyền đọc và gửi danh sách tài liệu được phép tại lúc hỏi | Chỉ truy hồi trong danh sách đó, không tự cấp quyền từ role |
| Chọn kho/thư mục và tạo bucket/object_key khi lưu tài liệu | Đọc đúng tham chiếu để ingest; không tự chọn đường lưu file gốc |
| Quản lý bản ghi, hiệu lực, phê duyệt, phiên bản và file gốc | Quản lý chunk, embedding, chỉ mục và dữ liệu dẫn xuất |
| Gửi sự kiện khi được tra cứu hoặc bị gỡ | Xử lý sự kiện lặp an toàn, báo kết quả xử lý |
| Ghi trạng thái/kết quả vào DB BE theo contract | Dùng account PostgreSQL chỉ đọc; thay các đường ghi SQL cũ |
| Tải DOCX từ AI, kiểm quyền và phục vụ lại cho người dùng | Cấp đường download đúng contract, có kiểm quyền |

RAG và tổng hợp dùng **cùng collection kho tài liệu BE**. Kho pháp luật có collection riêng. Không tạo collection theo user/tenant/partition, không tạo thêm kho lâu dài chỉ dành cho báo cáo. File đính kèm tạm và conversation memory có thể dùng collection riêng theo vòng đời của chúng.

## 2. Module A — Contract HTTP và ngữ cảnh quyền

### Yêu cầu và hành vi đã triển khai

- [x] API nghiệp vụ `/api/*` xác thực `X-Access-Token`, yêu cầu `X-User-Id` là số nguyên dương và `X-Tenant-Id` là số nguyên không âm. Không dùng tenant `.env` thay cho header bị thiếu.
- [x] `/api/admin/*` dùng `X-Api-Key` riêng. Health ngoài `/api/` giữ hành vi hiện có.
- [x] Nhận `X-Erp-Task-Id` nếu có và kiểm tra là số nguyên dương.
- [x] Nhận body `user_id`, `tenant_id`, `roles`; user/tenant phải khớp header. `roles` là mảng thông tin ngữ cảnh, không cấp quyền.
- [x] Nhận `filters.doc_ids` ở RAG và `doc_ids` cấp cao nhất ở tổng hợp/agent; chuẩn hoá ID `sql:{Id}`, bỏ trùng. Nếu gửi cả hai danh sách khác nhau thì từ chối.
- [x] QA, QA stream, chat search và document search yêu cầu whitelist không rỗng. Agent/tổng hợp thiếu whitelist có phạm vi kho BE đóng; không tự mở toàn kho.
- [x] Giữ ngữ cảnh bất biến, cách ly request đồng thời/SSE và reset khi kết thúc. Model/tool chỉ được thu hẹp phạm vi.
- [x] Nhận diện JSON theo media type, gồm application/json và application/*+json, không bỏ qua kiểm tra danh tính/whitelist khi FastAPI nhận JSON có hậu tố.
- [x] Chuẩn hoá parameters.filters.doc_ids của /api/tasks vào parameters.doc_ids trước schema validation, tránh snapshot có whitelist nhưng workflow nhận danh sách rỗng.
- [x] Snapshot giữ các bộ lọc partition_ids/access_level_ids/security_level_ids, sources/doc_types đã kiểm tra kiểu. Worker phục hồi chúng và áp dụng vào filter; bộ lọc số rỗng vẫn đóng phạm vi, không bị mất khi serialize/restore. Nguồn/loại rỗng giữ semantics tuỳ chọn hiện có. Không lưu trường tuỳ ý hoặc secret trong snapshot.
- [x] Aggregate nhận và chuyển tiếp `doc_ids`, `file_id`, `history`; state giữ user/tenant/roles đã xác thực.
- [x] Hàng đợi hiện có lưu snapshot không chứa token, phục hồi ở worker và kiểm tra khớp chủ task. Retry giữ snapshot cũ; task cũ thiếu snapshot không tự được mở kho.
- [x] Khai báo header nghiệp vụ trong OpenAPI của các router liên quan.

| Tình huống | Phản hồi hiện tại |
|---|---|
| Thiếu/sai token | 401 `UNAUTHORIZED` |
| Token nghiệp vụ chưa cấu hình | 503 `CONFIG_INVALID` |
| Thiếu/sai định dạng user, tenant, task ID, whitelist | 422 `INVALID_REQUEST` |
| Body user khác header | 403 `PARTITION_DENIED` |
| Body tenant hoặc tenant account xác minh khác header | 403 `TENANT_MISMATCH` |

Lỗi giữ envelope và requestId của hệ thống. Các lựa chọn mã lỗi và việc tenant header bắt buộc cần được BE nghiệm thu vì danh sách API cũ coi tenant header là dự phòng.

### Giới hạn hiện tại và việc còn lại

- [ ] BE thử contract mới, cập nhật caller chưa gửi đủ header và thống nhất mã lỗi.
- [ ] Nghiệm thu ngữ cảnh khi chạy với BE và worker thật, không chỉ mock.
- [ ] Hoàn tất thay SQL ACL/mapping cũ ở B/C và các đường ghi DB ở D/F.

A đã thêm AND tenant + whitelist tại lớp restrict dùng chung để giữ phạm vi trong giai đoạn chuyển tiếp. Tuy nhiên mapping `AiServerDocId` và SQL ACL cũ vẫn tồn tại, có thể thu hẹp thêm kết quả. A chưa hoàn tất tách collection, ingest JSON hoặc chọn nguồn báo cáo.

### File liên quan

Tất cả đường dẫn ở các module tính từ `backend/app/`, trừ khi ghi rõ khác.

| Nhóm | File |
|---|---|
| Biên HTTP và ngữ cảnh | `api/integration.py`, `api/identity.py`, `core/request_context.py` (mới), `core/runtime.py`, `core/context.py`, `main.py` |
| Schema và truyền đầu vào | `schemas/chat.py`, `schemas/agent.py`, `schemas/documents.py`, `schemas/reports.py`, `api/reports.py`, `agents/graph.py`, `agents/state.py` |
| Phạm vi chuyển tiếp và worker | `services/ai_documents.py`, `services/ai_outputs.py`, `services/task_queue.py` |
| Test mới | `backend/tests/test_integration_contract.py` |

### Kiểm thử và nghiệm thu

Đã chạy lại **228 test passed** trên 11 file: integration contract, admin integration, identity, BE contract, UC37, toolloop, upload kho, Presenton proxy, OCR, mindmap và giao việc. Có cảnh báo thư viện; không có test failed. Đây là kiểm thử local bằng mock/SQLite/Qdrant local, chưa phải nghiệm thu với BE/PostgreSQL/MinIO thật.

Các tình huống chính: token sai; user/tenant mâu thuẫn; ID lỗi; whitelist thiếu/rỗng; role Admin không mở phạm vi; request đồng thời; SSE; truyền file/history vào aggregate; lưu và phục hồi snapshot worker, JSON +json, whitelist lồng trong task và giữ bộ lọc metadata xuyên suốt HTTP → submit → worker → filter Qdrant.

Chạy nhóm test cốt lõi tại thư mục `backend`, với môi trường đã cài dependencies dev:

```bash
AI_DATABASE_URL='' ERP_DATABASE_URL='' QDRANT_URL='http://127.0.0.1:1' QDRANT_API_KEY='' \
python -m pytest tests/test_integration_contract.py tests/test_admin_integration.py \
  tests/test_identity.py tests/test_be_contract.py tests/test_uc37.py tests/test_toolloop.py -q
```

Môi trường đã dùng: `/tmp/tpv-module-a-venv`. Không thay `.env` hoặc deploy server khi thực hiện A.

## 3. Module B — Ingest, đồng bộ MinIO/Qdrant và ID tài liệu

### Yêu cầu đã thống nhất

- Tất cả kho BE dùng bảng `AI_KnowledgeDocuments`, phân biệt bằng TenantId/PartitionId; không tạo bảng/schema/bucket riêng cho mỗi kho.
- BE chọn đường lưu file; AI nhận bucket/object_key. Bucket trao đổi ban đầu là `btl-ai`, prefix `knowledge/`; phải xác nhận cấu hình môi trường dev/test.
- Chỉ ingest tài liệu `LifecycleStatus = 'Effective'`, chưa xoá và đủ điều kiện phê duyệt. Không ingest mọi file có trong bucket vì còn mẫu, slide và backup.
- BE gửi upsert khi tài liệu được tra cứu, và khi đổi metadata/độ mật/thư mục/kho. BE gửi delete khi Deleted/Expired/Archived/Removed.
- Mỗi phiên bản nghiệp vụ có `doc_id` mới; BE gỡ bản cũ bằng delete reason Expired. AI chỉ giữ version metadata để tham chiếu, không xử lý chuỗi phiên bản hoặc ReplacedByDocId.
- Giữ endpoint `POST /api/documents/upload` và `DELETE /api/documents/{doc_id}`.

### Contract đã triển khai, chờ BE nghiệm thu

| Thao tác | Phương án phía AI |
|---|---|
| Upsert | Giữ POST upload, nhận JSON bucket/object_key + metadata thay nội dung file |
| Delete | Giữ DELETE document, đề xuất JSON body chứa reason, thời điểm và định danh sự kiện |
| ACK | HTTP 202 sau khi lưu công việc đủ bền vững; trả job_id, doc_id, status=queued |
| Theo dõi | Thêm `GET /api/documents/jobs/{job_id}`; trả queued/processing/indexed/deleted/failed, chunk_count khi indexed, error_code/message khi lỗi |
| Chống trùng/đảo thứ tự | Đề xuất event_id + revision tăng trên cùng tài liệu; BE/AI phải chốt cách sinh và retry |
| Quyền chức năng | Mục tiêu nạp/gỡ cùng quyền `Ai.ReportSummary.Create`, không chỉ Admin; BE kiểm quyền tài liệu trước khi gửi |

BE ghi IndexStatus theo kết quả job, AI không ghi bằng account read-only. Job ingest tách khỏi X-Erp-Task-Id của báo cáo. Bản code dùng JSON DELETE body, tên thời điểm `time`; cần BE kiểm tra client/proxy. Các trường event_id và revision hiện bắt buộc. Hướng dẫn request/response và vận hành: [MODULE-B-KHO-BE.md](MODULE-B-KHO-BE.md).

Khi KNOWLEDGE_SYNC_ENABLED=true, POST upload nhận JSON object_key và xử lý bất đồng bộ; multipart upload kho bị từ chối để tránh ghi nhầm collection. Khi tắt cờ, đường multipart di sản vẫn được giữ. File tạm tiếp tục agent/upload ingest=false. Cần phối hợp bật cờ và đổi caller BE.

### Payload và metadata

| Nhóm | Các trường BE cung cấp |
|---|---|
| Định danh/người thao tác | doc_id (`sql:{Id}`), tenant_id, user_id |
| File | bucket, object_key, file_name, file_ext, file_size, sha256 |
| Kho | partition_id, partition_type (Common/Group/Personal), owner_user_id, user_group_id, folder_id |
| Văn bản | title, doc_code, issuing_agency, issued_date |
| Phân loại | document_type, field, security_level, access_level |
| Hiệu lực | effective_from, effective_to, keywords |
| Phiên bản/audit | version_group_id, version_no, created_by, created_time |

Delete dùng doc_id trên path, reason/time trong JSON body, event_id/revision bắt buộc. Tenant/user lấy từ header và đối chiếu body nếu có. OpenAPI và schemas/knowledge.py ghi kiểu/bắt buộc chính xác; BE cần nghiệm thu contract.

Mỗi chunk tối thiểu giữ `erp_doc_id`, `tenant_id`, `partition_id`, `folder_id`, `document_type`, `security_level`, `version_no`, `chunk_index`, checksum, trang/mục nếu parser có và thế hệ index nội bộ nếu cần. Metadata BE khác có thể giữ để hiển thị. Không lưu ACL user/role, token hoặc secret. OwnerUserId khác người thao tác và created_by; không dùng owner/group metadata để tự cấp quyền. Tách `file_ext` khỏi loại văn bản nghiệp vụ.

### Việc phải làm

1. [x] Cấu hình collection kho BE dùng chung RAG/tổng hợp, đề xuất `KNOWLEDGE_COLLECTION=tpv_knowledge`; giữ kho pháp luật và memory riêng.
2. [x] Xác thực payload/header; kiểm bucket/prefix được phép, kích thước, định dạng và checksum file tải từ MinIO.
3. [x] Bổ sung handler JSON, job bền vững, khử trùng, retry và API trạng thái. Không ACK rồi mất job khi process restart.
4. [x] Upsert metadata-only cập nhật mọi chunk, không embed lại nếu checksum và cấu hình chunk/embedding không đổi.
5. [x] Khi nội dung đổi, tạo bộ chunk mới hoàn chỉnh trước khi công bố, rồi dọn bộ cũ. Thiết kế thế hệ index/manifest để không đọc bản ghi dở; Qdrant không tự cung cấp transaction cho cả chuỗi thao tác.
6. [x] Delete bằng `tenant_id + erp_doc_id`, xoá mọi chunk/thế hệ và đóng truy hồi qua manifest; không phụ thuộc bản ghi SQL sau soft-delete. Cache/history ở workflow cũ tiếp tục rà soát trong C.
7. [x] Delete lặp an toàn; chặn job ingest đang chạy hoặc upsert cũ làm sống lại tài liệu đã gỡ. Không xoá file gốc/bản ghi BE.
8. [ ] BE cấp danh tính dịch vụ cho sự kiện tự gỡ. Code đã kiểm quyền chức năng từ PostgreSQL; sở hữu kho/tên role không tự cấp quyền.
9. [x] Bootstrap phân trang theo manifest đủ điều kiện, có checkpoint; đối soát cả tài liệu đã rời manifest hoặc tombstone để dọn sự kiện bị bỏ lỡ. Không quét toàn bucket.

Manifest bootstrap đã chạy dry-run với PostgreSQL thật (3 tài liệu hợp lệ, checkpoint 24), chưa enqueue hàng loạt:

```sql
SELECT <danh sách cột cần thiết>
FROM "AI_KnowledgeDocuments"
WHERE "TenantId" = :tenant_id
  AND "IsDeleted" = false
  AND "LifecycleStatus" = 'Effective'
  AND "ApprovalStatus" IN ('NotRequired', 'Approved');
```

BE cần bảo đảm upsert sau upload/duyệt đúng lúc tài liệu đã Effective, hoặc cung cấp đủ trạng thái để AI kiểm. Không dùng lại điều kiện rộng `LifecycleStatus <> 'Draft'`.

### Chuyển ID và dữ liệu cũ

Đích: BE gửi `sql:17` cùng tenant 2; chunk giữ `erp_doc_id=17`, `tenant_id=2`. Point ID riêng cho từng chunk có thể sinh từ tenant + ID tài liệu + thế hệ + chunk index. Không dùng cùng một point ID sql:17 cho mọi chunk.

- [ ] Rà soát resolve_ids/public_ids/scoped_id/document_ids và mọi caller phụ thuộc AiServerDocId trong ingest, search, metadata, citation, delete, cache.
- [ ] Đọc mapping cũ để backfill metadata hoặc ingest lại vào collection mới. Chỉ bổ sung payload thì không cần embed lại nếu model/collection tương thích.
- [ ] Thống kê mapping thiếu/trùng, không tự gán chéo tài liệu/tenant và không backfill kho BE vào kho luật.
- [x] Test fixture xác nhận ingest/read/delete bằng ID BE không cần AiServerDocId; citation toàn workflow tiếp tục kiểm ở C/E.
- [x] Luồng kho BE mới không ghi/phụ thuộc AiServerDocId; không bắt buộc BE xoá cột. Đường di sản khi tắt cờ vẫn còn.
- [ ] Phối hợp cutover/backup/rollback. Chỉ dùng account read-only cho toàn hệ thống sau khi xử lý thêm các đường ghi task/kết quả ở D/F.

### File liên quan

Đã sửa `api/documents.py`, `api/identity.py`, `main.py`, `rag/vectorstore.py`, `services/ai_documents.py`, `core/config.py`, dependency/lockfile và .env.example. Tái sử dụng converter/chunker/embedding và ObjectStorage; không thay pipeline luật để nạp tài liệu BE.

Đã thêm `schemas/knowledge.py`, `services/knowledge_sync.py`, `services/knowledge_state.py`, `services/knowledge_db.py`, `backend/scripts/sync_knowledge.py`. Job/manifest ghi SQLite nội bộ AI, PostgreSQL chỉ đọc; worker dùng file lock trên một host, không phải queue phân tán. Dùng router hiện tại.

### Kiểm thử và nghiệm thu

Kết quả: **254 test local passed**, **80 test Module A/B trên Linux yuu passed**. Đã có `test_knowledge_events.py` và `test_knowledge_sync.py`: event/job HTTP, idempotency/revision, metadata-only, delete, cross-tenant, restart/lock, retry và generation publication. Fixture thực trên yuu đã qua ingest/embedding/metadata/delete; chưa nghiệm thu với file BE vì object key DB đang thiếu trên MinIO dev.

Đã thử MinIO s3.tpvtech.vn và PostgreSQL thật bằng account chỉ đọc; API test yuu ở 127.0.0.1:18082, collection riêng. Có một file fixture còn chờ dọn do MinIO từ chối DELETE; chi tiết trong tài liệu Module B. Không thay dịch vụ kien.

- [ ] Effective đủ điều kiện được nạp; Draft/Expired/Archived/chưa duyệt và file mẫu/backup không lọt kho.
- [ ] Upsert lặp không tăng chunk vô hạn; metadata-only không embed lại; lỗi tải/checksum/OCR không công bố index hỏng.
- [ ] Bản mới doc_id B và delete Expired A chỉ gỡ A, không tự xử lý version_group_id.
- [ ] Delete sau soft-delete DB, delete khi ingest, sự kiện đảo thứ tự và restart worker đều có kết quả đúng.
- [ ] Gỡ không cần Admin nếu đủ quyền chức năng; thiếu quyền và xoá chéo tenant bị chặn.
- [ ] RAG/tổng hợp cùng thấy thay đổi từ một lần upsert/delete; collection pháp luật không bị ảnh hưởng.

## 4. Module C — Truy hồi kho BE theo whitelist

### Yêu cầu và hiện trạng

Quyền tài liệu do BE tính theo kho, chủ sở hữu, nhóm, folder, độ mật, trạng thái và các quy tắc cấp/chặn. AI nhận whitelist tại thời điểm hỏi; roles chỉ là ngữ cảnh. Đổi quyền không cập nhật vector; đổi metadata hoặc chuyển kho thì BE gửi upsert.

Đã triển khai ở local khi `KNOWLEDGE_SYNC_ENABLED=true`: filter trung tâm tại `services/retrieval_scope.py`, bắt buộc tenant + whitelist + cặp doc_id/generation đang công bố. Không dùng SQL ACL/AiServerDocId hay OR kho luật trong luồng này. Chưa nghiệm thu HTTP đầu cuối với BE hoặc triển khai bản C lên server.

### Việc phải làm

1. [x] Có một nơi xây filter bắt buộc: collection kho BE + tenant + whitelist erp_doc_id, dùng chung RAG và tổng hợp.
2. [x] Áp filter trước dense/lexical/BM25 search, candidate fetch, đọc tài liệu trực tiếp, metadata, chunk kề, parent expansion và mindmap liên quan.
3. [x] Bộ lọc do model/user chọn thêm chỉ được AND; danh sách user chọn phải nằm trong whitelist. Rỗng luôn đóng quyền; không dựa vào hành vi build_filter cũ bỏ qua danh sách rỗng.
4. [x] Bỏ phụ thuộc SQL tính quyền ở luồng kho BE mới; giữ quyền chức năng riêng. Chỉ xoá `partition_access.py` khi không còn caller cần dùng.
5. [x] Tách store/tool kho luật và policy riêng; không OR kho luật vào filter kho BE để mở phạm vi.
6. [x] Rà soát history/cache/citation cũ khi chuyển/xoá/thu hồi quyền. Whitelist mới không tự xoá nội dung đã lưu trong hội thoại.
7. [x] Không coi top-k chunk là toàn bộ dữ liệu cho thống kê; chuyển sang nguồn đầy đủ hoặc nêu phạm vi thực sự đã lấy.

### File liên quan

`rag/vectorstore.py`, `rag/retrieval.py`, `tools/rag.py`, `services/document_search.py`, `services/ai_documents.py`, `services/vector_metadata.py`, `services/partition_access.py`, `agents/nodes/qa.py`, `agents/nodes/toolloop.py`, `api/mindmap.py` và các caller đọc tài liệu.

Đã thêm `services/retrieval_scope.py`. Lịch sử hội thoại, file tạm theo session, cache rewrite và mindmap được gắn với user + tenant + whitelist/metadata selector + generation. Khi phạm vi thay đổi, dữ liệu cache cũ không được dùng lại; nội dung cũ trên đĩa chưa tự xóa vật lý. History dạng text do caller gửi bị bỏ qua trong chế độ BE vì chưa có provenance để kiểm quyền.

Kho luật chỉ mở bằng `SHARED_LEGAL_SEARCH_ENABLED=true` và `SHARED_LEGAL_COLLECTION` riêng, có quyền chức năng `Ai.AiChatbot`; tool `search_shared_legal` chỉ đọc payload đã xác minh `knowledge_scope=shared_legal`, `legal_index_status=ready`, không có `document_id` ERP. Mặc định tắt. Shortcut SQL luật trong RAG BE bị vô hiệu hóa.

Các GET đọc trực tiếp không có whitelist sẽ đóng quyền trong chế độ mới. BE cần dùng luồng truyền doc_ids hiện có; nếu cần GET metadata/full text/mindmap riêng thì phải chốt cơ chế chuyển whitelist tin cậy cho endpoint đó, không tự coi ID trên URL là được phép.

Selector access_level_ids/security_level_ids chỉ khớp khi metadata có ID tương ứng; sự kiện BE hiện gửi mã thì không suy diễn mã thành ID. Cần thống nhất contract nếu BE dùng hai selector này.

### Kiểm thử và nghiệm thu

Đã thêm `backend/tests/test_retrieval_scope.py` với Qdrant in-memory thật (không mock kết quả search), chạy cùng bộ hồi quy A/B, toolloop, API và nguồn đính kèm. Chưa kiểm hiệu năng/index với Qdrant server.

- [x] Whitelist A không trả B, user/role/tool không mở rộng được; thiếu/rỗng không tìm toàn kho.
- [x] Cùng doc ID khác tenant không khớp; kiểm cả read trực tiếp/metadata/chunk mở rộng.
- [x] BE đổi whitelist là truy hồi mới đổi ngay mà không sửa payload Qdrant.
- [x] RAG và tổng hợp dùng đúng một collection BE; kho luật áp policy riêng.
- [x] Cache/history không dùng lại khi thay scope/generation; mindmap cũ không đọc được sau thu hồi.
- [ ] BE xác nhận chính sách bỏ history caller và reset hội thoại/file tạm khi whitelist đổi; nghiệm thu HTTP với dữ liệu thực.

## 5. Module D — Text-to-SQL PostgreSQL chỉ đọc

### Yêu cầu và hiện trạng

Account read-only đã kết nối thành công từ server: login, transaction READ ONLY và SELECT không lấy bản ghi trên AI_KnowledgeDocuments. Kết quả này chưa chứng minh toàn bộ policy bảng/cột hoặc Text-to-SQL đã chạy.

Đã thêm nhánh PostgreSQL cho discovery/catalog/parser/generator/executor và session đọc ERP; giữ nhánh MSSQL cũ. Driver `psycopg[binary]` đã có từ B nên không đổi dependency/lockfile. Whitelist tài liệu không cấp quyền truy vấn dữ liệu nhân sự/nghiệp vụ; roles trong body không quyết định quyền SQL.

Theo xác nhận của người dùng ngày 08/12/2026: giữ allowlist hiện tại, chờ BE xác nhận danh sách mới. PostgreSQL dùng `config/erp_sql_policy.postgres.json` và `config/erp_semantic.postgres.yaml`, không tự cấp quyền từ bảng/cột mới phản chiếu. Chỉ phản chiếu schema `public`; schema khác cần policy rõ ràng trước khi mở.

### Việc phải làm

1. [x] Thêm driver PostgreSQL, thống nhất dialect parser/generator/executor; xử lý quoted identifiers và metadata schema/quan hệ/catalog đúng PostgreSQL.
2. [x] Giữ allowlist nghiệp vụ hiện tại; thêm denylist cột định danh, tài khoản ngân hàng, địa chỉ, thông tin liên hệ/lương và bảng xác thực. Denylist áp dụng sau quyền admin, có hiệu lực với alias/wildcard/CTE. Danh mục PII/chỉ tiêu đầy đủ vẫn chờ BE xác nhận; không coi là đã được BE nghiệm thu.
3. [x] Ép TenantId theo header đã xác thực trên mọi nguồn bảng có cột này, kể cả JOIN/CTE/subquery/lookup. Parameter binding; model không sửa được tenant/policy.
4. [x] Bảng không TenantId và host tenant NULL phải có policy riêng; không coi là công khai hoặc đọc mọi tenant.
5. [x] Kiểm một truy vấn đọc hợp lệ, chặn DML trong CTE, nhiều statement, DDL và hàm nguy hiểm. Chạy transaction READ ONLY, statement timeout, giới hạn dòng và số lần sửa SQL; account DB cũng chỉ đọc.
6. [x] Phân biệt lỗi, rỗng và dữ liệu bị cắt. Không diễn giải rỗng thành 0; không lập báo cáo đầy đủ từ preview bị cắt.
7. [x] Trả query_id, bảng/cột, điều kiện, số dòng và cảnh báo; chỉ trả SQL chuẩn hoá nếu contract cho phép, không lộ credentials/PII qua log/response.
8. [x] Đã rà soát và ghi rõ các đường ghi còn tồn tại ở mục dưới; F đã thêm nhánh job/output AI-local cho chế độ BE và chặn engine ghi cũ; các API nghiệp vụ cũ khác vẫn cần contract riêng. Không dùng account PostgreSQL đọc để cấu hình AI_DATABASE_URL.
9. [x] Giữ quyền bảng/cột theo policy đã xác nhận; roles từ body không tự mở quyền.

### File liên quan

`services/erp_discovery.py`, `services/erp_sql_catalog.py`, `services/erp_sql_policy.py`, `services/text2sql/`, `db/erp_session.py`, `db/ai_session.py`, `db/ai_repository.py`, `db/erp_auth.py`, `db/ai_models.py`, `schemas/erp.py`, `tools/data.py`, `core/config.py`, `backend/pyproject.toml` và lockfile khi đổi dependencies.

### Cách chạy và hành vi hiện tại

- Đặt `ERP_DATABASE_URL=postgresql+psycopg://...` bằng account BE chỉ có SELECT; có thể dùng cùng nguồn PostgreSQL với `KNOWLEDGE_DATABASE_URL`. Không ghi credentials thật vào Git. Restart backend sau khi đổi URL/policy.
- `ERP_POSTGRES_POLICY_FILE` và `ERP_POSTGRES_SEMANTIC_FILE` chọn file mới; MSSQL vẫn dùng hai cấu hình cũ. Quyền chức năng/bảng/cột lấy từ account ERP đã xác minh, không từ roles request.
- Engine PostgreSQL mặc định `default_transaction_read_only=on`; discovery/lookup/executor dùng `SET TRANSACTION READ ONLY`, `statement_timeout` theo `ERP_TEXT2SQL_QUERY_TIMEOUT`, lock timeout tối đa 5 giây; rollback khi kết thúc. Mỗi lần thử SQL có savepoint để phục hồi sau lỗi.
- Mỗi bảng vật lý được bọc bằng SELECT chỉ chứa cột cho phép, WHERE TenantId bind từ principal đã xác thực. Tenant NULL không khớp tenant header; thiếu TenantId bị chặn. Projection dùng đúng quoted identifier trong catalog PostgreSQL. Cả literal của model và tenant đều bind qua tham số.
- Một SELECT/UNION/CTE đọc hợp lệ; cấm DML trong CTE, DDL, nhiều statement, SELECT INTO, khóa FOR UPDATE, table function và hàm ngoài allowlist. Giới hạn dòng +1 để phát hiện cắt; số lần sửa/gọi tool giữ giới hạn cấu hình.
- QueryResult thêm `source_columns`, `conditions`, `result_status=complete|empty|preview` bên cạnh query_id/bảng/số dòng/warnings. Conditions gồm tenant, row policy, WHERE/HAVING/JOIN; giá trị literal được ẩn. Không trả SQL thô hoặc tự bật quyền xem SQL. `complete` nghĩa là không bị cắt dòng, không chứng nhận chỉ tiêu đã đúng nghiệp vụ; empty không tự đổi thành 0.
- Log SQL chỉ giữ query_id, tenant/user, loại lỗi và số lần gọi/sửa; không lưu câu hỏi, SQL, literal, dữ liệu trả về hoặc lỗi driver thô. Chẩn đoán lỗi PostgreSQL trả thông báo an toàn.

### Các đường ghi còn phải chuyển ở Module F

`db/ai_session.py` / `db/ai_repository.py` vẫn là kết nối ghi nghiệp vụ MSSQL cũ, có `sp_getapplock` và `json_value/isjson`. `services/task_queue.py`, `services/erp_tasks.py`, `services/ai_outputs.py`, `api/tasks.py` và các caller repository còn phụ thuộc ghi này. D không port các câu lệnh ghi sang PostgreSQL. F đã thay tracking/job/output bằng kho AI-local và chặn engine ghi cũ khi bật chế độ BE; giữ `AI_DATABASE_URL` trống. Các luồng quản trị mẫu/đọc mẫu legacy chưa có contract vẫn không sẵn sàng, không được mở engine ghi để chạy tạm. System views SQL Server chỉ còn chạy trong nhánh MSSQL của discovery/catalog.


### Kiểm thử và nghiệm thu

Bộ kiểm thử cuối: **502 passed** trên 22 file, gồm policy PostgreSQL, discovery/permissions, định danh, Modules A–C và workflow báo cáo. Có cảnh báo payload index của Qdrant in-memory; không có test failed.

Đã thêm `backend/tests/test_postgres_policy.py`: policy AST và tích hợp PostgreSQL **18** qua container local tạm; không tạo/sửa bảng BE. DB đích từng kiểm tra là 19.0, còn phải đối chiếu trên đích. Khi không có TEST_POSTGRES_URL, phần DB thật được skip rõ ràng.

Lệnh từ thư mục `backend` (DB tạm phải tên `module_d`; fixture tạo/xóa bảng giả):

```bash
TEST_POSTGRES_URL='postgresql+psycopg://USER:PASSWORD@127.0.0.1:15439/module_d' \
AI_DATABASE_URL='' ERP_DATABASE_URL='' ERP_SQL_LOG_DIR=/tmp/tpv-module-d-sql-logs \
python -m pytest tests/test_postgres_policy.py tests/test_erp_discovery.py tests/test_erp_groups.py tests/test_erp_semantic.py -q
```

Không trỏ TEST_POSTGRES_URL vào BE/DB đang phục vụ. Kiểm thử local đã chứng minh READ ONLY/timeout cả engine và session async, phục hồi sau SQL lỗi, chống PII và tenant khác; sinh SQL từ model được giả lập để kiểm thử pipeline, chưa chạy LLM thật với dữ liệu BE.

- [x] JOIN/CTE/subquery/lookup giữ đúng tenant; hỏi tenant khác không đổi phạm vi.
- [x] Cột nhạy cảm bị chặn cả qua alias/wildcard/truy vấn lồng nhau.
- [x] DML/DDL/multiple statements bị chặn; READ ONLY và timeout có hiệu lực thật.
- [ ] Các chỉ tiêu mẫu khớp SQL đối chiếu, có điều kiện/kỳ/đơn vị rõ ràng.
- [ ] Kiểm lại lỗi aggregate chưa được cấp bảng/cột và slide nguồn DB từng trả 502; không sửa bằng mở mọi bảng hoặc tắt policy.

## 6. Module E — Tổng hợp báo cáo từ file, kho và DB

### Contract và điểm vào

Đã triển khai local khi `KNOWLEDGE_SYNC_ENABLED=true`. Giữ `POST /api/reports/aggregate` đồng bộ; nhánh report của agent cũng gọi cùng workflow. Tác vụ nền dùng `POST /api/tasks` với kind Aggregate, worker F chạy đúng hàm này. Khi cờ BE tắt, đồ thị báo cáo cũ vẫn giữ nguyên.

JSON mẫu BE được giữ, thêm file_id tùy chọn:

```json
{
  "request": "Tổng hợp kết quả công tác tháng 11/2026",
  "user_id": 11,
  "tenant_id": 2,
  "roles": ["Quản lý dữ liệu"],
  "doc_ids": ["sql:17", "sql:25", "sql:103"],
  "file_id": ""
}
```

File-only được thiếu doc_ids, khi đó kho đóng. Roles chỉ giúp model hiểu ngữ cảnh; không cấp nguồn SQL, kho hoặc luật. Chỉ hỗ trợ một file_id hiện tại; chưa tự thêm file_ids/multipart vào endpoint tổng hợp. History caller dạng text tiếp tục không đưa vào prompt BE theo C vì thiếu provenance.

### Luồng đã triển khai

1. [x] Xác minh nguồn khả dụng: file đính kèm, whitelist tài liệu, quyền bảng/cột ERP đã xác minh, cờ/quyền kho luật. Planner dùng JSON schema giới hạn, không tự truyền SQL hoặc sửa tenant/whitelist. Đọc trước mô tả/file preview để quyết định, không ép truy vấn DB khi file đủ.
2. [x] Hiểu chủ đề/kỳ/phạm vi, hỏi bổ sung nếu thiếu thông tin quyết định. Không mặc định tháng trước. Kỳ, phạm vi và giả định được code gắn vào câu hỏi thực thi nguồn, đồng thời giữ yêu cầu gốc khi hỏi DB.
3. [x] Nguồn kho dùng cùng collection C. Selector Common/Group/Personal và own_personal chỉ lọc hẹp từ metadata của whitelist. Đọc đầy đủ các chunk của danh sách được chọn nếu cần exhaustive; đối chiếu chunk_count hiện hành. Quá số tài liệu/chunk/characters thì yêu cầu thu hẹp, không âm thầm thay bằng top-k.
4. [x] Tìm kho theo độ liên quan và tìm file dài luôn đánh dấu coverage partial. Yêu cầu rõ “toàn bộ/tất cả/tài liệu đã chọn” không được dùng ranked search thay cho đọc đủ. Phạm vi exhaustive chỉ là danh sách BE cấp, không chứng nhận toàn bộ dữ liệu ngoài whitelist.
5. [x] File ngắn đọc toàn văn qua converter giữ bảng Markdown; PDF scan/ảnh dùng OCR hiện có. Chỉ ghi số trang khi converter có page_offsets, không gán mọi DOCX/TXT thành trang đầu. File dài tái dùng ReportSource theo tenant/user/file, có TTL; BE mode không upload lại file vào MinIO chỉ đọc.
6. [x] Dữ liệu cấu trúc đi qua query_erp/Module D. Chặn preview bị cắt; truy vấn rỗng giữ trạng thái rỗng, không biến thành giá trị bằng không. Bảng được dựng trực tiếp từ toàn bộ QueryResult đã chấp nhận, không để model dựng lại ô/số.
7. [x] Bằng chứng gắn id, nguồn file/doc/query, trang/mục/chunk/row. Fact DB neo đúng query-row-column. Fact văn bản bắt buộc quote nguyên văn chứa nhãn, số, đơn vị, đối tượng và kỳ; neo label → number → unit cùng dòng hoặc đúng cột/row Markdown. Không suy đoán dấu phân cách số mơ hồ.
8. [x] Khử trùng fact cùng chỉ tiêu/đơn vị/đối tượng/kỳ/giá trị; số khác nhau được giữ và đánh dấu mâu thuẫn. Không tự ưu tiên DB hay tài liệu ký. Chưa rõ population của scalar SQL thì dùng nhãn phạm vi được cấp, không mạo nhận là toàn đơn vị.
9. [x] Phép tính khai báo toán hạng bằng fact ID, code dùng Decimal; kiểm trùng, đơn vị/kỳ, xung đột, mẫu số không và nguồn. Không cộng chéo hai query/file cùng population; sum nhiều block chỉ chấp nhận cùng query/cột dữ liệu cấu trúc. Tỷ lệ/ phần trăm làm tròn sáu chữ số thập phân và công khai chính sách. Vẫn cần reviewer/BE đối chiếu định nghĩa nghiệp vụ và population.
10. [x] Model viết prose không chứa số/phép tính; các con số được code dựng từ fact/calculation hoặc đoạn trích nguyên văn có citation. Kiểm citation thực, số không được ghép sang nhãn khác chỉ vì có xuất hiện ở đâu đó. Một lượt review độc lập kiểm nghĩa, phạm vi, mâu thuẫn và độ đủ trước xuất file; không coi model review là chứng minh hình thức tính đúng nghiệp vụ.
11. [x] Tối đa hai vòng nghiên cứu, hai lượt soạn/sửa mỗi vòng và trần source calls. File chưa đủ có thể lập kế hoạch bổ sung DB/kho; không lặp vô hạn. Hết lượt/thiếu nguồn/vượt ngân sách thì hỏi bổ sung và không xuất DOCX giả hoàn tất.
12. [x] final_answer và DOCX dựng từ cùng sections/bảng/nguồn đã kiểm; appendix có doc_id + trích dẫn và query_id + bảng/điều kiện. Không ghép toolloop rồi chờ model gọi tool xuất file. Trả coverage/source_plan/facts/calculations/warnings/validation và nối download_url của F.
13. [x] Không đưa khối think vào nội dung/metadata báo cáo; JSON bị cắt token không được coi là phản hồi hoàn chỉnh. Agent BE không phát event thinking từ reason của planner; nhánh report hiển thị final answer và refs theo schema UI.

### File tạm và giới hạn

- `POST /api/agent/upload` vẫn multipart với **ingest=false**, trả file_id. BE mode chỉ nhận kind upload. Không nạp file đính kèm vào collection tri thức B hay tạo bản ghi tài liệu BE.
- Upload BE có tên UUID riêng và metadata ownership local trong upload_dir/.owners; nguồn của E/F phải đúng user + tenant. F giữ copy immutable để chạy nền/retry. File tạm cũ chưa có ownership cần upload lại; không nhận đoán chủ từ tên hoặc caller tự khai owner.
- Phân loại định dạng theo converter hỗ trợ, giới hạn file 20 MiB, text trích xuất tối đa hai triệu ký tự. OCR/đọc bảng kế thừa chất lượng converter hiện có; chưa tuyên bố nhận diện mọi mẫu scan/bảng phức tạp.
- Mặc định: đọc file ngắn đầy đủ tối đa 18.000 ký tự; tổng bằng chứng 30.000 ký tự/100 block; tối đa 10 tài liệu đọc đủ, 6 source calls; prompt có trần 70.000 ký tự. Cấu hình REPORT_RESEARCH_* ở .env.example. Vượt budget thì hỏi thu hẹp, không cắt dữ liệu mà vẫn ghi complete.
- Báo cáo dùng bố cục DOCX chung. Mẫu BE cụ thể/luồng quản trị mẫu cũ vẫn cần contract đọc/mapping; chọn ma_template chưa hỗ trợ sẽ hỏi bổ sung, không mở lại engine ghi MSSQL hay âm thầm bỏ mẫu.
- Giao diện local đã bỏ nguon_so_lieu=csdl cố định, có upload file không ingest và hiển thị câu hỏi bổ sung/cảnh báo. Whitelist kho vẫn phải do BE cung cấp; UI local không tự sinh ACL hay giả quyền kho cho user.

### Nối vào tác vụ F

```text
BE → POST /api/tasks {kind: Aggregate, parameters: {...}}
   → pin file + snapshot quyền + Queued
   → worker khôi phục user/tenant/quyền
   → E: plan → collect → bind facts → reconcile → compose/review → DOCX
   → F: recheck quyền/task + fence lease → artifact/checksum → Completed
BE → polling detail_url → result.final_answer/sections/sources/download_url
   → tải file → lưu DB/file BE → ACK
```

Nếu cần hỏi thêm: `status=Cancelled`, `stage=needs_input`, `result.missing_input` / `clarification_questions` / `final_answer` được giữ để BE hiển thị; download_url rỗng. Đây là kết thúc lượt cần bổ sung, không phải lỗi server hay tự coi dữ liệu thiếu là không. BE tạo lượt yêu cầu mới sau câu trả lời của user; retry chỉ dành job Failed theo F. Chạy đồng bộ cũng trả các trường hỏi bổ sung qua AggregateResponse.

F vẫn quản lý lease/heartbeat, replay, kiểm quyền bàn giao, retention và ACK; E không ghi PostgreSQL/AI_Tasks. Quyền nguồn trong job tiếp tục theo snapshot của F; BE phải kiểm ACL hiện tại trước giao lại cho user, chưa có callback hỏi lại ACL.

### File liên quan

Mới: `schemas/report_research.py`, `services/report_research.py`, `backend/tests/test_report_research.py`.

Sửa: `agents/graph.py`, `schemas/reports.py`, `services/report_sources.py`, `services/report_delivery.py`, `services/delivery_state.py`, `services/storage.py`, `services/llm.py`, `api/agent.py`, `core/config.py`, `.env.example`, `frontend/index.html`, `frontend/js/app.js` và test agent/F/source. Các test cũ được cập nhật mock cho tham số doc_ids/file_id và chế độ BE; không giảm kiểm quyền để test qua.

### Kiểm thử và nghiệm thu

Đã chạy **669 test passed** trên 31 file, có PostgreSQL 18 local thật và Qdrant in-memory; sau khi bổ sung mục phạm vi nguồn trong DOCX, chạy lại **48 test E/F/nguồn đều pass**. Kiểm node --check frontend/js/app.js và git diff --check đạt. LLM được giả lập, chưa phải test chất lượng prompt với vLLM thật; không chỉnh cấu hình server hoặc đọc/ghi dữ liệu nghiệp vụ BE thật.

- [x] Chỉ file, chỉ kho, chỉ DB, kết hợp file/DB, file chưa đủ cần truy vấn tiếp, lỗi/rỗng/preview, budget exhaustive và phạm vi kho cá nhân.
- [x] Truy vấn PostgreSQL thật loại tenant khác, chạy E trong worker F, tạo DOCX thật, polling và tải bytes ZIP DOCX thành công.
- [x] Citation giả, số không neo nhãn/đơn vị, reviewer bác nội dung, số mâu thuẫn, cộng trùng, đơn vị/kỳ, chia không và không dùng top-k làm tổng đầy đủ.
- [x] Kiểm cùng nội dung sections trong final_answer và Word, nguồn không lộ đường dẫn local, ownership file sai user và tên file dài/trùng.
- [ ] Đánh giá chất lượng nhiều chủ đề với LLM/vLLM thật, OCR/file/schema/TaskType thật của BE, tải/đồng thời và nghiệm thu các chỉ tiêu đã đối chiếu thủ công.
- [ ] BE chốt contract nhiều file/mẫu, nguồn ưu tiên khi mâu thuẫn, nguồn hết quyền giữa job và retention theo F. Chưa deploy E/F lên server.

## 7. Module F — Tác vụ nền, tiến độ và giao DOCX

### Quyết định tích hợp và trách nhiệm

Ngày 08/12/2026 người dùng xác nhận: **dùng polling, BE tự ghi DB**. Không có callback hoặc API upload kết quả về BE được tự dựng thêm.

| Dữ liệu | Bên tạo/ghi |
|---|---|
| AI_Tasks và trạng thái nghiệp vụ BE | BE tạo và ghi; AI chỉ SELECT để xác minh task, tenant, user, TaskType và trạng thái |
| AI_ReportSummaries, OutputVersions, SourceReferences, ExecutionLogs phía BE | BE ghi từ kết quả AI polling; AI không INSERT/UPDATE các bảng này |
| Job, lease, snapshot, retry, tiến độ, manifest/checksum/ACK | AI lưu trong SQLite riêng trên đĩa local bền vững |
| DOCX/PPTX bàn giao tạm | AI giữ bản sao riêng, kiểm quyền tải; BE tải và lưu lâu dài rồi phục vụ user qua API BE |
| Trạng thái ingest/index | Job/manifest của Module B; BE polling rồi tự cập nhật bản ghi của mình |

`KNOWLEDGE_SYNC_ENABLED=true` kích hoạt nhánh F. Nhánh MSSQL cũ được giữ cho deployment chưa chuyển; chế độ BE chặn mở engine/repository ghi MSSQL kể cả còn cấu hình AI_DATABASE_URL cũ. Không port câu lệnh ghi sang PostgreSQL, không nuốt lỗi quyền ghi.

### Hành vi đã triển khai

1. [x] Kiểm quyền chức năng theo account ERP đã xác minh, chủ task theo cả tenant + user. Không mở quyền xem mọi task cho Admin trong chế độ BE. Roles trong body không cấp quyền.
2. [x] Khi có X-Erp-Task-Id: SELECT AI_Tasks để đối chiếu Id/TenantId/UserId/TaskType/IsDeleted; chặn loại sai, task Completed lúc bắt đầu, Cancelled hoặc không còn tồn tại. Kiểm lại trước bàn giao/tải kết quả. Xuất File trực tiếp lấy loại nghiệp vụ thực từ task BE và kiểm đúng quyền đó.
3. [x] Job SQLite bền vững, claim nguyên tử, lease token, heartbeat từ trước bước xác minh account/file; mọi update/finish được fence. Tiến độ không giảm, lưu stage an toàn, không lưu suy luận thô hoặc payload tool trong progress.
4. [x] Worker BE khởi động bằng TASK_WORKER_ENABLED ngay cả AI_DATABASE_URL trống. Snapshot RequestContext không chứa access token được phục hồi cùng principal đã tra lại từ PostgreSQL.
5. [x] File đính kèm được copy riêng theo tenant/user/checksum trước khi ACK nhận job, tránh file upload bị thay sau khi xếp hàng. Worker kiểm checksum trước khi dùng. Nhánh F không upload nguồn/đầu ra vào bucket BE bằng tài khoản MinIO chỉ đọc.
6. [x] Cùng external task ID + payload/snapshot trả cùng job, nội dung khác trả 409. Idempotency nằm trong kho job AI, không dùng AI_Tasks làm hàng đợi.
7. [x] Sau restart/mất lease, job Processing hết lease chuyển Failed/INTERRUPTED; không tự chạy lại thao tác có thể đã có tác dụng phụ. Retry tường minh tạo task_id mới, liên kết retry_of_task_id, lấy giao whitelist và metadata selector cũ/mới; không có whitelist mới thì kho tài liệu đóng. Retry trùng trả cùng job con.
8. [x] Bản xuất được copy sang artifact UUID riêng, lưu SHA-256, size và expires_at; tên output BE có UUID để tránh ghi đè cùng giây. Chỉ công bố sau khi workflow thành công, kiểm lại quyền/task và còn lease.
9. [x] Download qua `/api/reports/download/{name}`; đúng dạng `/api/` + `/download/` mà DownloadAsync của BE dùng. Chặn raw output chưa có manifest, sai user/tenant, thiếu quyền chức năng, file hết hạn/bị xóa hoặc checksum sai. Response `private, no-store`.
10. [x] Nguồn trả trong `result.sources`: query_id + bảng/cột/điều kiện/số dòng/cảnh báo; doc_id + đoạn trích/trang/mục nếu workflow có cung cấp; file_id cho nguồn đính kèm. Lọc đường dẫn nội bộ, bucket/key, token và các metadata nội bộ khỏi kết quả công khai. Module F không tự tạo nguồn mà workflow E chưa truy xuất.
11. [x] Production Text-to-SQL đóng kết nối sau đọc schema/policy; mỗi validate/lookup/execute mở kết nối ngắn riêng. Không giữ transaction đọc trong lúc chờ LLM/OCR. Tham số connection của test vẫn do caller quản lý.
12. [x] Tổng hợp DB mặc định có thể dựng DOCX bố cục chung mà không đọc bảng mẫu MSSQL. Nếu chọn mẫu BE cụ thể, các flow mẫu cũ chưa được coi là đã chuyển; không âm thầm bỏ mẫu được yêu cầu.

### Contract polling và bàn giao

Header nghiệp vụ vẫn là X-Access-Token, X-User-Id, X-Tenant-Id; báo cáo theo task BE gửi thêm X-Erp-Task-Id. **task_id trả từ AI khác erp_task_id của BE**; luôn lưu cả hai, không dùng lẫn.

| API | Chế độ BE |
|---|---|
| POST /api/tasks | 202, nhận kind/parameters, trả task_id, erp_task_id, status, detail_url; dữ liệu nghiệp vụ nằm trong parameters |
| GET /api/tasks/{task_id} | Trạng thái, progress/stage, request_id, retry link, scope_policy; khi hoàn tất có result chứa download_url/artifact/sources |
| GET /api/tasks?erp_task_id={BE_ID} | Tìm lại job của đúng user/tenant khi mất response nhận yêu cầu; hỗ trợ phân trang/status/kind/khoảng thời gian |
| POST /api/tasks/{task_id}/retry | Chỉ job lỗi còn đủ tham số; gửi whitelist/filters hiện tại trong JSON. Snapshot mới không rộng hơn bản cũ |
| GET /api/reports/download/{name} | Tải artifact; thêm X-Content-SHA256 để BE đối chiếu |
| POST /api/tasks/{task_id}/ack | JSON `{ "sha256": "..." }` (hash tùy chọn); ghi nhận BE xác nhận nhận file, hash sai trả 409; không xóa ngay |
| GET /api/tasks/{task_id}/result | Shortcut tải file hoặc JSON; BE DownloadAsync nên dùng download_url phía trên. Không hỗ trợ version_id MSSQL; phiên bản xử lý là task_id/retry_of_task_id |
| GET /api/tasks/{task_id}/source | Bản file đính kèm đã pin, chỉ chủ task có quyền chức năng được tải |
| PATCH /api/tasks/{task_id}/notify; GET /api/tasks/notifications | Cờ/thông báo riêng để polling; không gửi email hoặc callback |
| DELETE /api/tasks/{task_id}/output | Chủ task có Ai.AiTask.Delete; đóng quyền tải ngay, worker dọn vật lý. Task đang chạy trả 409 |
| GET /api/tasks/{task_id}/template | Chưa có contract đọc phiên bản mẫu BE qua AI; trả 404 sau kiểm chủ sở hữu |

Ví dụ tạo job (kèm header đã nêu):

```json
{
  "kind": "Aggregate",
  "parameters": {
    "request": "Tổng hợp kết quả công tác tháng 11/2026",
    "doc_ids": ["sql:17", "sql:25"],
    "file_id": ""
  },
  "notify_on_finish": true
}
```

BE polling theo detail_url (gợi ý 2–5 giây/lần, backoff khi lỗi mạng); khi Completed lấy `result.download_url`, tải/đối chiếu `result.artifact.sha256`, lưu lâu dài, ghi các bảng nghiệp vụ, rồi ACK. Failed có error_code + request_id để truy vết, không có lỗi driver hoặc credentials thô. ACK là xác nhận ứng dụng của BE, không suy từ số lượt HTTP tải.

Các API đồng bộ `/api/reports/aggregate`, `/draft` và workflow có decorator vẫn chạy đồng bộ nhưng ghi job phía AI. Client/SSE ngắt có thể làm job inline Failed/INTERRUPTED; SSE không thay thế polling. Muốn chạy độc lập kết nối client, dùng POST /api/tasks. Chỉ job Queued nền được worker claim; job inline dở không bị chạy lặp tự động.

### Cấu hình, retention và giới hạn vận hành

- `BE_TASK_STATE_PATH=./data/be_tasks.sqlite3`: file mode 0600, WAL; lưu cùng volume local bền vững. Có thể nhiều worker trên một host/chung ổ local; không dùng SQLite/NFS hoặc coi đây là hàng đợi phân tán nhiều host. Backup DB cùng pinned inputs/artifacts; SQLite mất thì không còn bằng chứng quyền tải.
- `BE_TASK_ARTIFACT_DIR=./data/be_artifacts`: thư mục riêng, ngoài output public cũ; default TTL `BE_TASK_ARTIFACT_TTL_SECONDS=604800` (7 ngày), trần mỗi artifact `BE_TASK_MAX_ARTIFACT_BYTES=104857600` (100 MiB). Đây là mặc định cấu hình, chưa phải retention BE đã ký xác nhận.
- Không giới hạn số lần tải trong TTL; lưu số lần yêu cầu tải, không coi là số lần nhận file thành công. ACK không gia hạn TTL. Worker dọn artifact hết hạn/đã xóa và bản sao chưa công bố bị bỏ lại sau crash; khi worker tắt thì download vẫn chặn TTL nhưng chưa dọn vật lý.
- Job metadata, kết quả JSON và pinned inputs hiện giữ để retry; chưa có chính sách tự xóa toàn bộ job/input. BE cần chốt retention riêng trước production, không coi TTL artifact là đã xóa mọi dữ liệu job.
- `scope_policy=request_snapshot`: dùng whitelist tại lúc hỏi cho một lượt chạy. Retry chỉ thu hẹp theo whitelist mới; quyền chức năng/account và task BE được tra lại. AI lưu fingerprint quyền ERP đã xác minh: nếu grant/deny/static-admin thay đổi thì chặn công bố/tải lại kết quả cũ, kể cả còn quyền chức năng báo cáo; retry tường minh dùng snapshot quyền mới. Fingerprint không thay thế ACL tài liệu theo nhóm/kho. AI chưa có API hỏi lại ACL tài liệu trong lúc job đang chạy/tải. BE phải kiểm quyền hiện tại trước khi giao báo cáo cho user; chính sách hủy/redact báo cáo khi quyền nguồn đổi vẫn cần BE xác nhận.
- Module E đã nối vào cùng workflow/worker F ở local; chưa nghiệm thu LLM/dữ liệu BE thật. Các API quản trị mẫu/preview và workflow cần mẫu BE đã công bố còn cần contract đọc/mapping phù hợp; không bật lại engine ghi MSSQL để vượt qua giới hạn này.
- Chưa deploy F lên yuu/kien, chưa test LLM thật hoặc dữ liệu/task thật của BE. Không thay MinIO dev s3.tpvtech.vn hay cấu hình DB/secret server.

### File liên quan

Mới: `services/delivery_state.py`, `services/report_delivery.py`, `backend/tests/test_report_delivery.py`.

Sửa: `api/tasks.py`, `api/files.py`, `api/reports.py`, `api/presentations.py`, `api/documents.py`, `services/ai_outputs.py`, `services/knowledge_db.py`, `services/erp_discovery.py`, `services/storage.py`, `db/ai_session.py`, `agents/graph.py`, node report/drafting, `documents/the_thuc.py`, schemas response/task, `main.py`, `core/config.py`, `.env.example` và test discovery/PostgreSQL. Không thêm be_client.py vì người dùng đã chọn polling.

### Kiểm thử và nghiệm thu

Đã chạy **556 test passed** trên 26 file hồi quy, có PostgreSQL 18 local thật; sau chỉnh cuối về xóa kết quả JSON, chạy lại **19 test Module F đều pass**. Có cảnh báo payload index Qdrant in-memory; không có test failed. LLM được giả lập; DOCX dùng builder thật và đọc lại bằng python-docx, chưa phải nghiệm thu trên BE thật.

- [x] Kiểm thử job/polling/download/ACK với SQLite thật và filesystem tạm; fake repository ghi BE sẽ làm test fail nếu bị gọi.
- [x] Kiểm sai tenant/user/quyền, idempotency, file nguồn bị thay, mất lease/restart/cancel, retry thu hẹp whitelist và bộ lọc giao rỗng.
- [x] Kiểm artifact checksum sai/hết hạn/xóa, không fallback sang raw output; dựng DOCX thật bằng builder, polling và tải đúng bytes.
- [x] Kiểm PostgreSQL local thật: xác minh task chỉ đọc theo chủ/tenant/type/status; không giữ connection khi gọi model ở production path.
- [ ] BE nghiệm thu contract trên task/schema thật, mapping TaskType/Status và polling/ACK; chốt retention và quyền nguồn thay đổi giữa job.
- [ ] Triển khai volume/job worker và chạy đầu cuối với LLM/MinIO/DB của môi trường tích hợp.

## 8. Các điểm cần BE xác nhận trước khi triển khai tiếp

Chỉ giữ những câu hỏi chưa có câu trả lời; khi được xác nhận, cập nhật thẳng module phụ trách và xoá câu hỏi tương ứng ở đây.

| Module | Cần xác nhận |
|---|---|
| A | Nghiệm thu header tenant bắt buộc, đối chiếu body/account và mã lỗi đang triển khai; thống nhất role/roles ở caller chat, giới hạn whitelist và dữ liệu host NULL |
| B | JSON upsert cụ thể và lịch chuyển multipart cũ; kiểu dữ liệu/null/bắt buộc; có thêm lifecycle/approval để AI kiểm hay BE bảo đảm sự kiện chỉ cho tài liệu đủ điều kiện |
| B | Upload kho cá nhân/nhóm có luôn Effective không; chuyển về Draft/thu hồi duyệt có gửi delete không, reason nào |
| B | event_id/revision, cách sinh/thứ tự/retry; DELETE body có được giữ qua client/proxy; tên thời điểm time hay occurred_at, định dạng và timezone |
| B | ACK/job API, retention/quyền đọc job, polling interval, replay sự kiện và bootstrap/đối soát |
| B | Endpoint HTTPS/cổng, account và bucket dev/test s3.tpvtech.vn; không tự dùng credentials của môi trường MinIO khác |
| C | Thu hồi quyền với history/cache/citation cũ; kho pháp luật được dùng tự động hay cần quyền/cờ nguồn riêng |
| D | Allowlist bảng/cột, cấm PII, bảng không TenantId/host; phiên bản PostgreSQL đích, statement timeout và TLS |
| E | Tên trường/mức hỗ trợ nhiều file; quy tắc ưu tiên dữ liệu DB so với tài liệu ký và xử lý số liệu mâu thuẫn |
| F | Đã chọn polling và BE tự ghi DB; còn nghiệm thu schema TaskType/Status, task_id khác erp_task_id, retention artifact/job/input, snapshot quyền và deploy volume/worker |

JSON upsert/job polling/quyền delete ngang quyền nạp đã được triển khai sau cờ KNOWLEDGE_SYNC_ENABLED và test trên yuu. Chưa có xác nhận BE đã chuyển caller hoặc nghiệm thu đầy đủ.

## 9. Môi trường, triển khai và dọn code

### Bằng chứng môi trường đã có

| Hạng mục | Kết quả đã kiểm tra | Việc tiếp theo |
|---|---|---|
| Code server kien | Trước khi làm A, cây Git giống local; backend service chạy từ `/home/abc/kien_workspace/TPV-chatbot-btl` | Chưa deploy A; kiểm lại commit/service trước mỗi lần triển khai |
| Code server yuu | Khác local và thiếu module | Không mặc định dùng làm bản đích |
| PostgreSQL | Login/READ ONLY/SELECT kiểm tra quyền thành công; server trả 19.0, tài liệu ghi 17; lúc thử chưa có TLS và venv kien chưa có driver | Xác nhận phiên bản/TLS/policy, triển khai D |
| MinIO 192.168.1.170:9000 | TCP/HTTP timeout từ server AI, chưa xác thực được bucket/key | Không dùng kết quả này để kết luận credentials sai |
| MinIO dev/test | s3.tpvtech.vn xác thực/đọc/ghi fixture được; 3 file manifest BE trả NoSuchKey | BE cung cấp file thật tương ứng; quản trị dọn file fixture bị từ chối DELETE |

Không ghi mật khẩu/token/secret thật vào tài liệu, ví dụ payload hoặc log test.

### Kế hoạch cutover

1. [ ] Xác định đúng service, working directory, commit và cấu hình môi trường đích.
2. [ ] Chốt contract còn chặn triển khai; kiểm kết nối DB/MinIO bằng account dịch vụ.
3. [ ] Backup manifest/index/mapping, bootstrap collection kho BE và kiểm số lượng tài liệu/chunk; giữ kho luật nguyên vẹn.
4. [ ] Chạy test từng module rồi end-to-end với BE: upsert → RAG → báo cáo từ kho/file/DB → download → delete.
5. [ ] Chuyển caller/config theo lịch, theo dõi lỗi/tiến độ/độ đầy đủ, có rollback.
6. [ ] Chỉ dọn mapping/ACL/collection cũ sau khi không còn caller và đã nghiệm thu.

### Hướng giữ hoặc thay code cũ

| Thành phần | Hướng xử lý |
|---|---|
| Converter/OCR/chunker/embedding/reranker | Tái sử dụng, đổi metadata và routing collection |
| DOCX builder/references/kiểm số | Tái sử dụng, bổ sung kiểm phép tính và bằng chứng |
| ObjectStorage | Tái sử dụng đọc MinIO, kiểm bucket/prefix và môi trường |
| Kho pháp luật và versioning luật | Giữ riêng; không xoá khi chuyển kho BE |
| SQL ACL, partition_access, AiServerDocId | Bỏ phụ thuộc ở luồng mới sau migration; chỉ xoá code khi hết caller |
| Báo cáo cố định nhân sự/thiết bị | Thay trong workflow tổng hợp mới; giữ nghiệp vụ chuyên biệt nếu còn dùng |
| Đường AI ghi tài liệu/task/output vào DB | Chuyển theo phân công BE/AI; không dùng account chỉ đọc để ghi |
| API soát/tóm tắt/mindmap/slide/mẫu | Giữ tương thích, kiểm hồi quy khi đổi DB/ID/collection |

Không xoá bucket/collection/dữ liệu thật trong bước chỉnh code. Gợi ý metadata UC14 chưa có API là backlog riêng, không tự coi là điều kiện bắt buộc của kế hoạch này.

### Hồ sơ bàn giao

- Contract OpenAPI/ví dụ request-response đúng bản triển khai, gồm lỗi và job.
- Cấu hình mẫu không chứa secret, hướng dẫn bootstrap/đối soát và vận hành.
- Kết quả test từng module và end-to-end, danh sách thay đổi, hướng dẫn rollback.
- Xác nhận BE nhận file/nguồn/tiến độ và không còn phụ thuộc các đường ghi DB bị bỏ.

## 10. Nguồn đối chiếu

- [Danh sách API BE đang gọi](Danh_sach_API_BE_goi_AI.md): phản ánh caller BE, có thể chứa hành vi cũ cần chuyển theo contract ở từng module.
- [Mô tả CSDL AI/Dms](../../Mo_ta_CSDL_AI_Dms.md): cập nhật 07/12/2026; cần kiểm lại các khác biệt môi trường thật đã ghi ở mục 9.
- Các payload và trao đổi BE trong hội thoại: Effective-only, sự kiện MinIO, whitelist, phiên bản doc_id mới, kho RAG/báo cáo dùng chung, câu hỏi contract upsert/delete/job và quyền gỡ.
- Code nền rà soát ở `5d3a964`; Module A ở `869104f`, sửa lỗi ở `be51cff`. Module B đang ở working tree và bản test yuu. Trạng thái module phản ánh code đã kiểm tra, không coi phương án trao đổi là tính năng đã hoàn thành.
