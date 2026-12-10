# Luồng lưu file hiện tại và đề xuất BE quản lý lưu trữ

Ngày rà soát: 10/12/2026.

Trạng thái: confirm đã sửa bỏ upload và đưa code lên server ngày 10/12; cần restart dịch vụ để nhận code mới. Các thay đổi contract nguồn mẫu trong tài liệu là phương án mở rộng, không phải yêu cầu bắt buộc để sửa lỗi confirm hiện tại. Phân biệt rõ lỗi đã xác nhận và rủi ro tìm thấy trong code. Các payload và mã lỗi ghi là “đề xuất” dưới đây chưa phải contract đang chạy.

## 1. Kết luận cần thống nhất

BE chịu trách nhiệm lưu bền vững file gốc, file mẫu và file kết quả vào MinIO; quản lý đường dẫn, phiên bản, quyền truy cập và bản ghi nghiệp vụ. AI đọc nguồn đã được cấp quyền, xử lý bằng file tạm/cache, trả mapping hoặc file kết quả qua API. AI không dùng tài khoản MinIO BE để ghi và không ghi CSDL nghiệp vụ BE.

“BE chịu trách nhiệm lưu” không có nghĩa AI không được tạo file: AI vẫn tạo DOCX/PPTX và giữ artifact có thời hạn để BE tải. Bản lưu lâu dài do BE quản lý.

Không đổi cơ chế phân quyền đã chốt: quyền tài liệu theo danh sách `doc_ids` do BE cấp; quyền đọc CSDL theo policy và quyền ERP hiện hành. Không dùng việc biết `bucket/object_key`, tên prefix hay checksum để thay cho kiểm quyền.

## 2. Hệ thống lưu trữ đang có

### 2.1. Hai cấu hình MinIO khác nhau trong code

| Nhóm | Giá trị đã kiểm tra | Công dụng hiện tại |
|---|---|---|
| `BE_MINIO_*` | `192.168.1.170:9000`, bucket `btl-ai` | Đọc tài liệu và mẫu thuộc nguồn BE |
| `MINIO_*` | Mặc định code: `localhost:9000`, bucket `tpv-documents` | Nơi `ObjectStorage.upload()` ghi file |

Trên `.env` server đã kiểm tra không có cấu hình endpoint/bucket/tài khoản `MINIO_*`, chỉ có `MINIO_INGEST_BUCKETS`. Vì vậy ứng dụng vẫn lấy các giá trị mặc định trong `backend/app/core/config.py`.

`MINIO_INGEST_BUCKETS` là danh sách bucket được phép đọc, không phải danh sách thư mục và không quyết định đích upload. `BE_MINIO_BUCKETS=["btl-ai"]` cũng không đổi đích ghi của `ObjectStorage.upload()`.

### 2.2. Kho pháp luật cố định, độc lập upload legacy

Nguồn cố định: bucket `btl-ai`, prefix `knowledge/vanbantrunguong/` và `knowledge/vanbandiaphuong/`. Không nhận upload bổ sung từ giao diện test và không dùng sự kiện BE hằng ngày để nạp lại kho này.

Đối soát toàn bộ `tpv_legal_staging` ngày 10/12: 1.103.319 point tổng; 1.103.051 chunk ready thuộc 22.481 tài liệu trỏ đúng bucket/prefix; 268 point chưa xác minh vẫn bị loại. Trong số ready có 1.100.036 chunk trung ương và 3.015 chunk địa phương. Không thay payload/vector vì nguồn đã đúng. Truy vấn thử embedding 1024 chiều trả 5 kết quả, đọc bản gốc MinIO thành công.

Cấu hình đích là `SHARED_LEGAL_COLLECTION=tpv_legal_staging`; chỉ bật tìm kiếm sau đối soát và cần reload dịch vụ để áp dụng. Nguồn pháp luật là tool riêng `search_shared_legal`, không tự trộn vào whitelist tài liệu BE hoặc mọi endpoint ChatQA.

Frontend test dùng `GET /api/documents/upload-policy` để xác định chế độ, chặn multipart cũ trước khi gửi bytes; file tạm vẫn qua `/api/agent/upload`, `ingest=false`. Mindmap chế độ BE chọn tài liệu đã được lập chỉ mục và cấp quyền, không dùng upload legacy để tự tạo tài liệu kho.

### 2.3. Cấu trúc nhìn thấy trên giao diện MinIO

Ảnh người dùng cung cấp cho thấy một bucket PRIVATE, không phải nhiều bucket:

```text
btl-ai/
└── knowledge/
    ├── 2/
    │   ├── 0/
    │   ├── 2/
    │   ├── 3/
    │   ├── 12/
    │   ├── 25/
    │   ├── document-review/
    │   ├── report-drafting/
    │   └── templates/
    ├── vanbandiaphuong/
    └── vanbantrunguong/
```

Đây là các prefix của object key. Ảnh xác nhận tên và vị trí, chưa chứng minh ý nghĩa nghiệp vụ của từng thư mục hoặc quyền tài khoản. Theo trao đổi trước, `2` là tenant; các thư mục số phía dưới phù hợp mô hình partition nhưng cần đối chiếu DB để xác nhận từng mã.

Đặc biệt, `vanbandiaphuong` và `vanbantrunguong` trong ảnh là prefix dưới `btl-ai/knowledge`, không phải hai bucket riêng. Không dùng cấu hình bucket cũ để suy ra vị trí dữ liệu mới.

Không cần tạo bucket riêng cho mẫu hay từng kho. Có thể dùng tiếp `knowledge/{tenant_id}/templates/` và các prefix đang có, sau khi BE xác nhận quy tắc đặt key.

## 3. Lỗi xác nhận mẫu báo cáo đã xác nhận

**Bản sửa hiện tại:** `/api/reports/templates/confirm` chỉ kiểm tra file/mapping và trả `validated`, `file_sha256`, `structure_json`, `fields_json`. Đã bỏ nhánh upload và không còn trả `file_url` do AI tạo. BE dùng tham chiếu file gốc của mình; không bắt buộc đổi payload analyze/confirm chỉ để chữa lỗi này. Luồng dưới đây mô tả nguyên nhân trước bản sửa.

### 3.1. Luồng hiện tại

```text
File DOCX được tiếp nhận vào upload cục bộ AI → file_id
    ↓
POST /api/reports/templates/analyze {file_id}
    → đọc DOCX, tính SHA-256, nhận diện vùng điền, sinh mapping
    ↓
Người dùng/BE xem và sửa mapping
    ↓
POST /api/reports/templates/confirm {file_id, mapping}
    → kiểm tra file, hash, vị trí vùng điền và định nghĩa trường
    → API gọi confirm(..., store_file=True)
    → ObjectStorage.upload(file)
    → dùng MINIO_* mặc định, bucket tpv-documents
    → InvalidAccessKeyId → request thất bại
```

Vị trí code:

- `backend/app/api/reports.py`: `/templates/confirm` luôn truyền `store_file=True`.
- `backend/app/services/template_analyzer.py`: kiểm tra mapping trước, sau đó mới upload nếu `store_file=True`.
- `backend/app/services/object_storage.py`: `upload()` dùng client `MINIO_*`, không dùng `source_client()` của BE.

Hai requestId `5d63433e-a850-4073-bd05-1bb2a8d783a0` và `8c6ece48-bbc2-498c-8b65-26f81cdf26a9` đã qua bước kiểm tra mapping rồi lỗi lưu trữ. Vì vậy gửi lại cùng mapping hay chạy lại seed không giải quyết được nguyên nhân này.

### 3.2. Hệ quả

- Phân tích mẫu vẫn thành công vì đọc file cục bộ không cần ghi MinIO.
- Confirm thất bại trước khi trả kết quả thành công cho BE.
- Đổi tài khoản ghi không đúng cách có thể khiến cùng một file bị sao chép thêm sang kho AI, trong khi BE đã có bản gốc.
- Không được mặc định file đã tồn tại ở prefix `templates/` chỉ từ ảnh; cần kiểm tra đúng object và hash của từng mẫu.

## 4. Các luồng có rủi ro tương tự

### 4.1. Upload tài liệu multipart cũ không có erp_doc_id

Luồng trong `backend/app/api/documents.py`:

```text
POST /api/documents/upload theo nhánh multipart cũ
    → ghi file tạm
    → nếu không có erp_doc_id: ObjectStorage.upload()
    → lưu MinIO mặc định
    → ingest văn bản vào Qdrant
```

Nếu bước ghi MinIO lỗi, ingest không hoàn tất. Handler hiện trả lỗi chung HTTP 502 về lưu/nạp, chưa tách rõ lỗi lưu trữ và lỗi Qdrant.

Đây là nhánh legacy; không đồng nhất với contract JSON upsert đọc `bucket/object_key` do BE gửi. Luồng JSON mới không cần AI ghi lại bản gốc. **Code hiện đã chặn multipart khi `KNOWLEDGE_SYNC_ENABLED=true`, trả HTTP 415 trước bước upload MinIO.** Vì vậy đây không phải đường ghi MinIO đang mở trong chế độ BE. Nhánh này chỉ được thực thi qua endpoint khi tắt chế độ BE.

Frontend test vẫn còn caller multipart tại nút nạp kho tri thức và bước nạp file của mindmap; khi dùng chế độ BE, các caller này sẽ bị từ chối 415 và cần chuyển sang luồng phù hợp.

**Đề xuất:** giữ BE upload trước rồi gửi sự kiện JSON; giữ chặn multipart hiện có trong chế độ BE. Rà caller frontend trước khi gỡ mã legacy. Không ảnh hưởng `/api/agent/upload` dùng nhận file tạm.

### 4.2. File nguồn và kết quả trong workflow legacy

Các điểm còn gọi upload:

| File code | Vai trò |
|---|---|
| `services/task_queue.py` | Upload file nguồn khi tạo/retry tác vụ legacy |
| `services/ai_outputs.py` | Upload nguồn trước workflow và kết quả sau workflow |
| `services/erp_tasks.py` | Lưu nguồn/kết quả trong nhánh tác vụ ERP legacy |
| `services/report_sources.py` | Lưu bản gốc nguồn tổng hợp khi không bật chế độ BE |
| `api/document_routings.py` | Lưu file phân luồng ở nhánh legacy |

Có thể thất bại trước khi gọi model hoặc sau khi đã tạo kết quả, tùy vị trí upload. Không kết luận tất cả đang lỗi trên production: `KNOWLEDGE_SYNC_ENABLED=true` đã chuyển các workflow chính sang nhánh BE, tránh nhiều điểm upload này.

**Đề xuất:** giữ legacy có cấu hình riêng nếu còn người dùng; trong chế độ BE không được rơi lại nhánh ghi MinIO legacy. Không bật/tắt cờ tích hợp để chữa lỗi lưu trữ mà chưa đánh giá các nhánh bị đổi.

### 4.3. Đọc mẫu đã phát hành trỏ sang kho cũ

```text
BE lưu phiên bản mẫu với FileUrl
    → AI đọc AI_ReportTemplate/AI_TemplateVersions theo tenant, quyền và trạng thái
    → ai_templates.materialize()
    → parse FileUrl thành bucket/key
    → tải vào cache upload_dir/ai_templates
    → kiểm tra hash nếu phiên bản có ai_hash
    → dùng mẫu để tạo báo cáo
```

Nếu DB còn `minio://tpv-documents/...`, sửa confirm không tự sửa tham chiếu đó. Nếu cache đã có file, lỗi có thể chỉ lộ khi chuyển server hoặc cache bị xóa.

**Đề xuất:** BE rà từng phiên bản, đối chiếu file thật và hash trước khi cập nhật FileUrl. Không thay chuỗi tên bucket hàng loạt nếu chưa chứng minh object tương ứng tồn tại. Mẫu mới phải có hash; không sửa bytes của phiên bản đã phát hành.

### 4.4. Ghi một endpoint, đọc endpoint khác khi bucket trùng tên

`upload()` luôn ghi bằng `MINIO_*`; `download()/open()` chọn `BE_MINIO_*` nếu tên bucket thuộc `BE_MINIO_BUCKETS`. Tham chiếu `minio://bucket/key` không chứa định danh endpoint.

Nếu cấu hình `MINIO_BUCKET=btl-ai` nhưng endpoint ghi vẫn là localhost, file có thể ghi tại localhost rồi bị đọc từ MinIO BE. Hệ quả là không tìm thấy file hoặc đọc nhầm object cùng key.

**Đề xuất:** không chữa bằng cách đổi riêng tên bucket. Trong chế độ BE chỉ có nguồn lưu bền vững do BE quản lý. Nếu vẫn hỗ trợ nhiều storage, phải có định danh storage rõ ràng và phân giải phía server; không nhận endpoint tùy ý từ request.

### 4.5. Tài khoản có quyền ghi object vẫn không upload được

`ObjectStorage.upload()` hiện gọi `bucket_exists()` rồi `make_bucket()` nếu chưa có, trước khi `fput_object()`.

Tài khoản bị giới hạn quyền có thể ghi object nhưng không được kiểm tra/tạo bucket, nên vẫn thất bại. Đây là rủi ro về quyền S3, khác lỗi `InvalidAccessKeyId` đã xác nhận.

**Đề xuất:** BE cấp phát bucket bằng vận hành; AI không tạo bucket. Với nguồn BE, AI chỉ cần quyền đọc các prefix được cho phép.

### 4.6. Key theo hash chưa tách tenant

AI upload hiện dùng `uploads/{sha256}.{ext}`. Hai tenant có file giống nhau sẽ dùng cùng object key. Điều này chưa chứng minh có lộ dữ liệu vì API vẫn cần kiểm quyền, nhưng gây khó khi quản lý vòng đời, truy vết và xóa file dùng chung.

**Đề xuất:** BE đặt key theo tenant, loại tài nguyên và phiên bản; dùng hash để kiểm toàn vẹn. Nếu BE chủ động deduplicate thì BE phải quản lý tham chiếu trước khi xóa, không xóa chỉ vì một người dùng gỡ tài liệu.

### 4.7. Health xanh nhưng lưu mẫu vẫn lỗi

`/health` hiện kiểm tra các thành phần như Qdrant, model và DB, chưa kiểm tra riêng khả năng đọc nguồn MinIO BE hay cấu hình ghi MinIO legacy. Vì vậy HTTP 200 không chứng minh confirm lưu file được.

**Đề xuất:** có kiểm tra dependency riêng cho storage, không ghi thử vào bucket nghiệp vụ mỗi lần health. Kiểm tra đọc một object kiểm thử đã chỉ định; nếu còn storage ghi riêng, kiểm tra ghi/xóa bằng công cụ vận hành trong prefix chuyên dụng.

## 5. Luồng đề xuất khi BE chịu trách nhiệm lưu file

### 5.1. Tạo và phát hành mẫu

1. BE nhận DOCX, kiểm quyền quản lý mẫu, tạo bản ghi/phiên bản Draft đúng tenant.
2. BE lưu file vào MinIO bằng tài khoản có quyền ghi của BE; lưu bucket, key, tên, kích thước và SHA-256.
3. BE gọi AI phân tích file. AI xác minh danh tính, quyền mẫu và tham chiếu thuộc phiên bản Draft được phép đọc; tải file bằng tài khoản đọc BE.
4. AI trả các vùng điền, mapping dự kiến và câu hỏi. BE cho người dùng duyệt/sửa.
5. BE gọi confirm. AI đọc lại đúng file và kiểm hash, mapping, vị trí vùng điền; không upload file và không ghi DB BE.
6. AI trả mapping đã chuẩn hóa. BE lưu nguyên kết quả vào phiên bản Draft, rồi thực hiện phê duyệt/Published theo nghiệp vụ.
7. Khi soạn báo cáo, BE gửi ID mẫu và phiên bản. AI đọc đúng phiên bản đã công bố từ DB và MinIO, kiểm quyền và hash rồi tạo DOCX.

Nếu thay file sau bước analyze, phải tính hash mới và phân tích lại; không dùng mapping cũ để xác nhận file khác. BE chỉ công bố khi confirm thành công và phiên bản chưa bị người khác thay đổi.

### 5.2. Contract API mẫu — đề xuất thay đổi

Giữ các endpoint sau, mở rộng schema và cơ chế xác thực nguồn; hiện analyze/confirm mới nhận `file_id` cục bộ nên payload dưới đây cần được triển khai cả hai bên.

Header chung: `X-Access-Token`, `X-User-Id`, `X-Tenant-Id`. Quyền phân tích/xác nhận hiện dùng `Ai.ReportDrafting`; nếu BE muốn quyền quản lý mẫu riêng cần chốt thêm, không mặc định tài khoản có quyền soạn được công bố mẫu.

```http
POST /api/reports/templates/analyze
Content-Type: application/json
```

```json
{
  "template_id": 101,
  "template_version": 1,
  "source": {
    "bucket": "btl-ai",
    "object_key": "knowledge/2/templates/101/1/mau.docx",
    "file_name": "mau.docx",
    "file_sha256": "<64 ký tự hex>"
  }
}
```

Đường dẫn minh họa dùng prefix đang có; BE quyết định key thật. Không yêu cầu BE đổi các file hợp lệ sang đúng ví dụ này.

AI phải đối chiếu `template_id/version`, tenant và tham chiếu nguồn với bản ghi Draft của BE. Nếu schema Draft chưa hỗ trợ việc này, hai bên cần thống nhất cơ chế xác nhận nguồn tương đương trước khi nhận `source` từ caller; không chỉ kiểm prefix.

Response analyze giữ các trường hiện có: `file_sha256`, `regions`, `mapping`, `questions`; bổ sung ID mẫu/phiên bản và tham chiếu đã xác minh khi cần. Mapping chứa chính hash của file đã phân tích.

```http
POST /api/reports/templates/confirm
Content-Type: application/json
```

Body: cùng `template_id`, `template_version`, `source` như analyze, cộng `mapping` là object đầy đủ đã được người dùng xác nhận. Hash trong mapping phải trùng hash file thực tế và hash của phiên bản Draft.

Response đề xuất:

```json
{
  "validated": true,
  "template_id": 101,
  "template_version": 1,
  "file_sha256": "<64 ký tự hex>",
  "file_url": "minio://btl-ai/knowledge/2/templates/101/1/mau.docx",
  "structure_json": {"binding": "<object mapping đã chuẩn hóa>"},
  "fields_json": {}
}
```

`binding` trong response thực tế phải là object, không phải chuỗi placeholder trong ví dụ. `file_url` chỉ phản ánh nguồn BE đã lưu/xác minh, không phải file AI vừa upload. Giữ `file_url` giúp giảm thay đổi caller hiện đang lấy trường này từ confirm.

`/templates/preview` cần dùng cùng cơ chế phân giải nguồn mẫu; không chỉ sửa analyze/confirm rồi để preview phụ thuộc duy nhất file_id cục bộ.

### 5.3. File kết quả DOCX/PPTX

```text
BE gửi yêu cầu → AI tạo job và artifact tạm
    → BE polling GET /api/tasks/{id}
    → khi Completed, BE lấy download_url và thông tin artifact
    → BE tải bằng đúng header định danh/quyền
    → kiểm SHA-256, kích thước
    → BE upload vào MinIO và lưu tham chiếu kết quả trong DB
    → người dùng tải qua API BE có kiểm quyền
```

Luồng hiện tại trong `report_delivery.py` đã phù hợp phần AI: giữ nguồn riêng cho job, SQLite trạng thái và artifact có hạn; không cần upload kết quả sang MinIO AI. Download artifact có kiểm tenant, user, quyền và checksum; có header `X-Content-SHA256`.

BE phải tải trước `expires_at`, retry việc tải/lưu khi lỗi và không coi URL AI là nơi lưu vĩnh viễn. Nếu BE lưu MinIO thất bại sau khi AI Completed, BE ghi trạng thái lỗi lưu kết quả riêng và tải lại artifact còn hạn; không tự chạy lại model chỉ để thử upload.

Đề xuất key: `knowledge/{tenant_id}/report-drafting/{erp_task_id}/{version}/{filename}` nếu BE xác nhận prefix đó dùng lưu kết quả. PPTX và các nghiệp vụ khác có thể dùng prefix BE chọn; không ép mọi loại vào report-drafting.

API xác nhận “BE đã lưu artifact” là tùy chọn tương lai, chưa có contract; trước mắt giữ TTL hiện tại và theo dõi tải/lưu phía BE.

### 5.4. File đính kèm tạm và tài liệu kho

- `/api/agent/upload` multipart với `ingest=false`: giữ để nhận file tạm khi caller/giao diện test cần gửi bytes; file_id AI không phải ID tài liệu BE và không phải vị trí lưu lâu dài.
- Với file đã có trong kho BE: dùng doc_id và danh sách doc_ids được phép theo contract từng workflow; AI tải bản gốc theo quyền, không yêu cầu ingest chỉ để phân tích file.
- Với tài liệu cần tìm kiếm lâu dài: BE lưu MinIO rồi gửi JSON upsert tới `/api/documents/upload`; AI đọc nguồn, ingest Qdrant, trả job để BE theo dõi. Delete do BE gửi để gỡ các chunk tương ứng.
- Không coi mọi object dưới `knowledge/` đều là tài liệu cần ingest. Mẫu, file kết quả, bản nháp và prefix pháp luật được quản lý bằng luồng riêng; không quét cả bucket để tự nạp.
- Bản sao cục bộ AI phục vụ parse, cache và retry vẫn cần volume/backup theo bộ deploy; BE sở hữu file lâu dài không tự làm các volume này trở nên không cần thiết.

## 6. Chuẩn hóa lỗi — đề xuất cần bổ sung code

| HTTP | error.code đề xuất | Khi nào | BE xử lý |
|---|---|---|---|
| 403 | PERMISSION_DENIED | Người dùng không có quyền mẫu/tài liệu | Hiện thông báo quyền, không retry |
| 422 | INVALID_REQUEST | Mapping/vị trí vùng điền hoặc tham chiếu không hợp lệ | Cho sửa đầu vào |
| 409 | SOURCE_CHANGED | Hash file khác mapping/phiên bản | Phân tích lại file đúng phiên bản |
| 424 | SOURCE_NOT_FOUND | Bản ghi tham chiếu tới object không tồn tại | BE kiểm tra/lưu lại file nguồn |
| 502 | STORAGE_ACCESS_DENIED | Tài khoản dịch vụ sai hoặc thiếu quyền S3 | Báo vận hành; không đổ lỗi quyền user |
| 502 | STORAGE_UNAVAILABLE | Không kết nối được storage/phản hồi upstream lỗi | Retry có giới hạn |
| 504 | STORAGE_TIMEOUT | Quá thời gian tải nguồn | Retry có giới hạn |

Các mã mới như `SOURCE_CHANGED`, `SOURCE_NOT_FOUND`, `STORAGE_*` chưa có trong danh sách mã hiện tại; phải bổ sung schema/mapping exception và bàn giao BE trước khi dùng. Không giả định đã được hỗ trợ.

Envelope giữ dạng `error.code`, `error.message`, `error.requestId`; message tiếng Việt. Log nội bộ có operation, template/version hoặc task, mã lỗi S3 và requestId; không trả access key, secret, endpoint nội bộ hay traceback cho người dùng.

Phân biệt sai quyền người dùng (403) với tài khoản MinIO của dịch vụ sai: người dùng không thể sửa lỗi `InvalidAccessKeyId` bằng cách chọn lại mapping.

## 7. Phân công thay đổi

| Hạng mục | AI | BE |
|---|---|---|
| Lưu file mẫu gốc | Đọc có kiểm quyền/hash | Upload, chọn key, lưu Draft/phiên bản |
| Analyze/confirm/preview | Hỗ trợ nguồn BE đã xác minh; bỏ upload trong confirm | Gửi đúng ID/phiên bản/nguồn; duyệt mapping |
| Công bố mẫu | Chỉ trả kết quả kiểm tra | Lưu mapping chuẩn hóa, phê duyệt và Published |
| Đọc mẫu phát hành | Đúng tenant/quyền/phiên bản; tải cache và kiểm hash | Giữ file phiên bản bất biến, lưu FileUrl/hash đúng |
| File nguồn kho | Đọc và ingest theo sự kiện | Lưu gốc, tính quyền, gửi upsert/delete |
| DOCX/PPTX kết quả | Tạo artifact tạm và API tải có quyền | Tải, kiểm hash, lưu MinIO/DB và phục vụ người dùng |
| Dọn file | Dọn cache/artifact tạm theo TTL, không xóa file BE | Quản lý retention, tham chiếu và xóa bền vững |
| Storage lỗi | Mã lỗi rõ ràng và log đối soát | Hiển thị đúng lỗi, retry đúng bước và cảnh báo vận hành |

## 8. File AI dự kiến sửa khi triển khai

- `app/schemas/templates.py`: schema nguồn BE, template/version và tương thích file_id nếu cần.
- `app/services/template_analyzer.py`: phân giải nguồn dùng chung; confirm chỉ kiểm tra/trả mapping, không upload.
- `app/api/reports.py`: bỏ `store_file=True`; nối analyze/confirm/preview với nguồn BE.
- `app/services/be_template_repository.py`: bổ sung reader Draft đúng quyền nếu reader hiện tại chỉ phục vụ mẫu Published; không mở Draft cho luồng soạn báo cáo thông thường.
- `app/services/ai_templates.py`: dùng lại cơ chế tải/kiểm hash và giữ điều kiện Published khi soạn báo cáo.
- `app/services/object_storage.py`: giữ reader BE, chuẩn hóa lỗi; tách writer legacy nếu còn dùng và không tự fallback khi thiếu cấu hình.
- `app/core/config.py`: kiểm tra cấu hình theo chế độ, tránh mặc định ghi localhost âm thầm.
- `app/services/integration_errors.py` và schema liên quan: bổ sung/mapping mã lỗi storage đã thống nhất.
- Các điểm upload legacy trong mục 4: kiểm tra caller, chặn sử dụng sai chế độ; không xóa hàng loạt khi chưa xác nhận còn cần legacy.
- `tests/`: test nguồn mẫu, hash, tenant/quyền, lỗi S3, không upload khi confirm, tương thích preview và đọc lại sau khi cache rỗng.
- `deploy/` và env mẫu: ghi rõ nguồn BE chỉ đọc, volume tạm và cấu hình legacy tùy chọn; không ghi secret thật vào Git.

## 9. Chuyển đổi và nghiệm thu

1. BE xác nhận cấu trúc `knowledge/{tenant}/templates/`, schema phiên bản Draft và quyền quản lý mẫu; xác nhận prefix kết quả.
2. Rà 3 mẫu đã seed: file gốc thực tế ở đâu, FileUrl/hash trong Draft là gì; không seed lại mù trước khi sửa contract.
3. Triển khai hỗ trợ contract mới, giữ đường tương thích tạm nếu BE chưa chuyển cùng lúc. Không dùng lại nhánh upload lỗi làm fallback.
4. BE đổi seed để upload vào storage BE trước, analyze → confirm → lưu mapping → Published.
5. Test đầy đủ: mẫu tối giản, báo cáo tháng, sơ kết quý, đột xuất; lấy danh sách/phiên bản rồi soạn DOCX thực tế.
6. Test âm: sai tenant/quyền, object không tồn tại, thiếu quyền S3, sai key dịch vụ, timeout, hash đổi, mapping sai; không trả 500 chung cho các tình huống đã phân loại.
7. Xóa cache kiểm thử hoặc chạy trên môi trường sạch để chứng minh file đọc được từ MinIO thật, không chỉ nhờ cache cũ.
8. Kiểm tra kết quả DOCX/PPTX: BE tải và lưu được, SHA-256 khớp, vẫn tải từ BE khi artifact AI hết hạn.
9. Chỉ gỡ writer/config legacy sau khi xác nhận không còn caller; không thay đổi metadata Qdrant hay collection pháp luật trong đợt sửa mẫu.

### Các điểm cần BE trả lời trước khi chốt triển khai

- Mẫu đã được BE upload trước analyze chưa? Tên bảng/cột và tham chiếu Draft có sẵn cho AI đối chiếu không?
- Prefix `knowledge/2/templates/` và `report-drafting/` đang dùng cho file gì; có quy tắc version/retention nào cần giữ?
- Ai được quản lý/xác nhận/công bố mẫu; giữ `Ai.ReportDrafting` hay thêm quyền riêng?
- BE có thể gửi cùng ID phiên bản, bucket/key và hash xuyên suốt analyze/confirm/preview không?
- BE có tải và lưu kết quả ngay sau Completed, xử lý retry trước TTL hiện hành không?

Tài liệu này không thay đổi logic nghiệp vụ và không cấp thêm quyền ghi cho AI. Mọi thay đổi contract ở mục 5–6 cần được triển khai và kiểm thử trước khi BE chuyển caller.
