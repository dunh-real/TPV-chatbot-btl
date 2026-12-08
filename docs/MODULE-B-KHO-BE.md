# Module B — Contract ingest và vận hành kho BE

Cập nhật 08/12/2026. Đây là contract code đã triển khai ở nhánh local và môi trường test yuu; cần BE cập nhật caller để sử dụng. Không phải tất cả workflow cũ đã chuyển PostgreSQL (Text-to-SQL và tác vụ báo cáo vẫn thuộc D/F).

## Cấu hình

Bật riêng `KNOWLEDGE_SYNC_ENABLED=true`. Cấu hình mẫu không chứa credentials nằm trong `backend/.env.example`:

```dotenv
KNOWLEDGE_COLLECTION=tpv_knowledge
KNOWLEDGE_STATE_PATH=./data/knowledge_sync.sqlite3
KNOWLEDGE_DATABASE_URL=postgresql+psycopg://<user>:<password>@<host>:5432/<database>
KNOWLEDGE_WORKER_ENABLED=true
KNOWLEDGE_MAX_FILE_BYTES=52428800
KNOWLEDGE_PREFIX=knowledge/
KNOWLEDGE_JOB_ATTEMPTS=3
```

`KNOWLEDGE_DATABASE_URL` phải là account chỉ đọc của BE, fallback ERP_DATABASE_URL chỉ khi đó là PostgreSQL. Mọi kết nối của module chạy transaction READ ONLY và statement_timeout 10 giây; không tạo bảng hoặc ghi trạng thái trên DB BE. Thông tin tài khoản và quyền chức năng được đọc từ các bảng ABP trong đúng tenant. Role trong request không cấp quyền.

Endpoint MinIO dev/test được người dùng chốt là **s3.tpvtech.vn**. Dùng MINIO_* và/hoặc BE_MINIO_* hiện có, bucket được cho phép và prefix knowledge/. Không tự suy ra đường file từ partition: BE cấp bucket/object_key. Không commit secret.

Collection kho BE phải khác collection cũ/kho pháp luật/conversation. RAG và tổng hợp dùng chung collection BE. Khi bật chế độ mới, các endpoint ingest di sản không được ghi vào collection này; file tạm dùng agent/upload ingest=false.

Job và manifest nằm trong SQLite nội bộ AI, không phải DB nghiệp vụ BE. Cần ổ đĩa bền vững, backup file SQLite cùng WAL hoặc dùng SQLite backup API. Một máy chủ, chung filesystem: file lock serializes worker giữa các process; không hỗ trợ nhiều host với các file manifest riêng. Không đặt state trên NFS rồi coi là queue phân tán. Không có API xoá event history/tombstone, tránh làm mất bảo vệ chống sự kiện cũ.

## Headers và ID

API nghiệp vụ dùng X-Access-Token, X-User-Id, X-Tenant-Id. Nạp/gỡ/job yêu cầu quyền chức năng **Ai.ReportSummary.Create**. Người dùng không cần Admin để gỡ trong chế độ mới; BE phải kiểm quyền người thao tác với tài liệu trước khi gửi.

`doc_id = sql:{AI_KnowledgeDocuments.Id}`. Chunk lưu erp_doc_id số nguyên + tenant_id, không cần ghi AiServerDocId. Point ID nội bộ duy nhất theo tài liệu/tenant/thế hệ/chunk; BE không phải lưu nó.

Mỗi phiên bản nghiệp vụ mới có doc_id mới, bản cũ được BE gửi delete Expired. AI không tự xử lý ReplacedByDocId/version chain. Revision là thứ tự **sự kiện trên cùng tenant + doc_id**, khác VersionNo; mỗi thay đổi metadata hoặc delete phải tăng revision.

## Upsert

`POST /api/documents/upload`, Content-Type application/json:

```json
{
  "event_id": "9c5f6331-fc5c-4d77-8789-731e987abb22",
  "revision": 1,
  "doc_id": "sql:17",
  "tenant_id": 2,
  "user_id": 3,
  "bucket": "btl-ai",
  "object_key": "knowledge/2/17/report.docx",
  "file_name": "report.docx",
  "file_size": 31210,
  "sha256": "<64 ký tự hex SHA-256 thực tế>",
  "partition_id": 7,
  "partition_type": "Personal",
  "folder_id": null,
  "title": "Báo cáo tháng",
  "lifecycle_status": "Effective",
  "approval_status": "Approved"
}
```

Hash ví dụ là placeholder, phải thay bằng hash thực. Metadata khác được hỗ trợ: file_ext, owner_user_id, user_group_id, doc_code, issuing_agency, issued_date, document_type, field, security_level, access_level, effective_from/to, keywords, version_group_id/no, created_by/time và time. OpenAPI mô tả trường bắt buộc/kiểu chính xác. Không gửi thêm thuộc tính ngoài schema; tên thời điểm hiện triển khai là `time` (ISO 8601), không tự coi occurred_at là alias.

Trước ACK, AI kiểm:

1. Header/body khớp và tài khoản có quyền chức năng.
2. ID/revision/event_id, prefix, định dạng, dung lượng.
3. Bản ghi PostgreSQL cùng tenant, chưa xoá, LifecycleStatus=Effective, ApprovalStatus=NotRequired/Approved.
4. Bucket/object key, partition và folder khớp bản ghi BE; checksum khớp khi DB có lưu hash.

Worker tải và kiểm size/hash thực, convert/OCR/chunk/embedding, kiểm lại trạng thái DB trước công bố. File mới/nội dung đổi tạo generation mới; chỉ đổi manifest active sau khi ghi đủ. Bộ dở dang không xuất hiện khi retrieval đọc theo manifest.

Metadata-only có cùng hash/cấu hình chunk/embedding thì clone vector sang generation mới và cập nhật metadata, không gọi embedding. Chuyển kho/thư mục/độ mật vẫn phải gửi event mới. Sau công bố dọn thế hệ cũ.

Response HTTP 202:

```json
{
  "job_id": "<uuid>",
  "doc_id": "sql:17",
  "status": "queued",
  "revision": 1,
  "chunk_count": 0,
  "attempts": 0,
  "error_code": null,
  "message": null
}
```

Cùng tenant + event_id + cùng payload/người thao tác trả cùng job, không enqueue lại. Event ID đổi nội dung hoặc revision <= revision đã nhận trả 409. Retry một event đã hoàn tất không làm sống lại tài liệu bị delete sau đó. Muốn xử lý lại job đã failed sau khi khắc phục nguồn, BE gửi sự kiện mới với revision mới; không có endpoint manual retry job ở bản này.

## Poll job

`GET /api/documents/jobs/{job_id}`, cùng headers và người gửi job. Job khác tenant/người dùng trả 404 để không lộ tồn tại. Không có quyền chức năng trả 403.

Trạng thái: queued, processing, indexed, deleted, failed. Khi indexed có chunk_count. Khi lỗi có error_code/message an toàn; log nội bộ tra theo job_id. Poll gợi ý 2–5 giây và backoff; schema không cam kết thời gian hoàn tất OCR/model.

Lỗi tạm thời được thử tối đa KNOWLEDGE_JOB_ATTEMPTS. Lỗi nguồn không tồn tại hoặc AccessDenied thất bại rõ, không giả thành thành công/0 chunk. Sự kiện cũ bị sự kiện mới thay thế có error_code SUPERSEDED.

Worker restart sẽ lấy lại job processing bị bỏ dở khi có được file lock. Một worker còn sống giữ lock thì worker khác không được tự lấy lại job đó. Khi phát hiện sự kiện mới trước công bố, worker cũ không đổi được manifest.

## Delete

`DELETE /api/documents/sql:17`, JSON body:

```json
{
  "event_id": "c7283db2-a93c-4fdd-9ab3-f8a44f972551",
  "revision": 2,
  "reason": "Expired",
  "time": "2026-12-08T08:00:00+07:00"
}
```

Reason: Deleted/Expired/Archived/Removed. Có thể gửi doc_id trong body nhưng phải khớp path. Header/body user/tenant vẫn phải khớp nếu body có gửi.

ACK 202 trả job như upsert. Manifest đóng truy hồi tài liệu ngay khi nhận delete; worker gỡ tất cả generation bằng tenant + erp_doc_id. Không đọc row tài liệu còn tồn tại để gỡ; BE có thể đã soft-delete. Không xoá file MinIO hay sửa row DB. Gửi delete nhiều lần với revision tăng vẫn an toàn; gửi lại cùng event trả cùng job.

## Bootstrap, chuyển dữ liệu cũ và đối soát

Chạy tại thư mục backend, với cấu hình module đúng. Mặc định dry-run:

```bash
python -m scripts.sync_knowledge --tenant 2 --user 3
```

Chỉ đọc bảng tài liệu đủ điều kiện, không quét bucket. Có --after, --page-size và checkpoint để tiếp tục. Schema phân loại được ánh xạ từ AI_Categories; mapping không hợp lệ phải sửa manifest BE, không tự đoán.

Để enqueue cần --apply và **--revision do BE phối hợp cấp**; không tự sinh sequence làm sự kiện BE sau đó thành stale:

```bash
python -m scripts.sync_knowledge --tenant 2 --user 3 --apply --revision <revision-da-phoi-hop>
```

Reingest vào collection mới là phương án chuyển ID được hỗ trợ; không cần giữ AiServerDocId. Không tự migrate/xoá kho luật hoặc thay toàn bộ dữ liệu cũ. Backfill trực tiếp từ hash mapping cũ chưa tự thực hiện trên production.

`--reconcile` yêu cầu quét từ đầu (--after 0), kiểm lại DB từng tài liệu đang index để tìm tài liệu không còn đủ điều kiện và enqueue Removed. `--gc --apply` dọn generation cũ/chưa công bố dưới file lock; giữ generation active. Không chạy cleanup trên collection không thuộc cấu hình kho BE.

## Trạng thái test và giới hạn môi trường

- Local: **254 test passed** trên 13 file (Module A/B và hồi quy); Linux yuu: **80 test A/B passed**. Test dùng SQLite nội bộ và Qdrant memory, không ghi DB BE.
- Code được đưa lên `/home/abc/yuu_workspace/chatbot/TPV-chatbot-btl`; backup code trước thay đổi: `/tmp/tpv-yuu-before-module-b-20261208.tar.gz`.
- API thử riêng trên **127.0.0.1:18082**, cấu hình `.env.module-b` quyền 600, collection `tpv_knowledge_yuu_dev`, state `/tmp/tpv-module-b-yuu/state.sqlite3`. Đây là môi trường thử, state trong /tmp không dùng cho production. `.env` gốc và dịch vụ kien không đổi.
- PostgreSQL thực xác nhận READ ONLY, đọc quyền và manifest; tenant 2 có 3 tài liệu đủ điều kiện và 1 đang Pending (không được ingest).
- Bootstrap dry-run đọc đủ 3 tài liệu, checkpoint 24, không enqueue hàng loạt. API thật đã ACK 202/poll job; nguồn thiếu trả failed/NO_CONTEXT sau một lần, DELETE trả 202 và hoàn tất deleted. Token sai trả 401 và OpenAPI có schema JSON/job. Các file sql:6, sql:17, sql:24 không tồn tại trên s3.tpvtech.vn (NoSuchKey); chưa nghiệm thu end-to-end với tài liệu BE thật.
- Fixture độc lập đã dùng MinIO thật, embedding CPU thật, Qdrant thật để kiểm ingest, đọc ID BE, metadata-only không embedding, chặn chéo tenant và delete sạch chunk. **Riêng kiểm điều kiện DB của ID fixture được stub trong script test biệt lập**; API triển khai không có bypass này.
- Collection fixture `tpv_module_b_fixture_4a74d97e1d5d` đã được dọn. File test `btl-ai/knowledge/_ai_module_b_test/4a74d97e1d5d.txt` còn chờ quản trị MinIO dọn vì DELETE trả AccessDenied. Đây là text kiểm thử, không phải file BE.

Để nghiệm thu với BE cần tài liệu Effective có file thực trên MinIO dev/test, xác nhận event_id/revision/schema/job polling và trách nhiệm ghi IndexStatus. Không coi health DB thành công là Text-to-SQL PostgreSQL đã hoàn tất.
