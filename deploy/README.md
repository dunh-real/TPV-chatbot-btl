# Bộ release và chuyển server TPV

Bộ công cụ dành cho Linux x86_64, Python 3.12+, Docker Engine + Compose hỗ trợ `gpus`, curl. GPU cần driver NVIDIA/NVIDIA Container Toolkit tương thích image vLLM đã thử. Không tự cài driver hoặc đổi firewall trên host.

**Chưa phải một release production đã nghiệm thu.** Scripts/Compose và backup/restore Qdrant đã được kiểm thử fixture. Chưa build/chạy toàn bộ image backend/vLLM với GPU/model thật trong lần này. Không thay server yuu/kien. Cần diễn tập đầy đủ trên server mới trước cutover. Không thêm credentials thật vào repo.

## 1. Kiến trúc và phạm vi

- Backend image chứa code, frontend và policy/semantic đúng commit; dependencies khóa theo backend/uv.lock, uv sync --locked.
- PostgreSQL BE và MinIO BE là nguồn bên ngoài, chỉ đọc; bộ này **không backup/restore DB hoặc bucket BE**.
- Qdrant có storage/snapshot riêng. Restore cùng phiên bản Qdrant nguồn trước, nâng cấp là việc riêng.
- Redis là cache mất được, không phải hàng đợi job. Job B/F dùng SQLite + pinned files trên ổ local bền vững.
- Backend CPU hoặc GPU; tùy chọn profile llm chạy vLLM local. Không chạy cùng lúc hai profile cpu/gpu. Khi CPU + LLM bên ngoài, cấu hình endpoint bên ngoài; không mặc định vllm trong mạng Compose.
- OCR scan cần VLM hỗ trợ ảnh riêng hoặc model đã kiểm đúng khả năng; không giả model text là OCR. Presenton/slide và reverse proxy HTTPS chưa được đóng gói ở Compose mới này. Giữ endpoint ngoài nếu cần, nghiệm thu riêng.
- Không đưa QA luật/mẫu BE chưa chuyển thành tính năng đã hoàn tất chỉ vì deploy chạy. Xem ma trận cuối tài liệu.

## 2. Volume và cấu hình

```text
/srv/tpv/
  config/deploy.env       # Compose, image, URL backup/verify
  config/backend.env      # secrets/runtime backend
  config/qdrant.env       # key Qdrant
  data/                   # mount /srv/backend/data trong container
    uploads/              # có .owners và be_tasks/<tenant>/<user>/...
    output/
    be_artifacts/
    be_tasks.sqlite3
    knowledge_sync.sqlite3
    agent_configs/
    legal/
    mindmaps/
  models/huggingface/      # mount /home/app/.cache/huggingface
  models/llm/              # model snapshot độc lập, đầy đủ config/tokenizer/weights
  qdrant/storage/
  qdrant/snapshots/
  backups/
```

**Đường dẫn container cố định** để retry/file ownership không hỏng khi đổi host. AI DB SQLite không đặt trên NFS, không dùng chung nhiều host. Copy/restore DB cùng inputs/artifacts; không chỉ copy file .sqlite3 lúc worker đang chạy.

Có các wrapper `preflight.sh`, `backup.sh`, `restore.sh`, `start.sh`, `verify.sh`: tham số đầu là deploy.env, sau đó là options của lệnh tương ứng. Dùng `TPV_PYTHON=python3.12` nếu python3 mặc định host cũ hơn 3.12.

Khởi tạo:

```bash
# Chạy từ repo; sửa ví dụ env bằng editor, không source file secrets vào shell.
install -d -m 700 /srv/tpv/config
install -m 600 deploy/env.example /srv/tpv/config/deploy.env
install -m 600 deploy/backend.env.example /srv/tpv/config/backend.env
install -m 600 deploy/qdrant.env.example /srv/tpv/config/qdrant.env
python3 deploy/scripts/tpv.py --env /srv/tpv/config/deploy.env init
```

Điền image tag/digest đã thử (không latest, không placeholder), token khác nhau cho API nghiệp vụ/admin, PostgreSQL URL-encode password và TLS theo BE, MinIO, model path/revision. Qdrant API key phải khớp cả ba file. Không lấy token từ URL, không hardcode vào frontend.

Cấu hình `COMPOSE_PROFILES=cpu` hoặc `gpu`; thêm `,llm` nếu chạy vLLM local. Model phục vụ phải trùng LLM_MODEL và ERP_TEXT2SQL_MODEL; utility/chat overrides nếu có cũng phải được phục vụ. Profile gpu/vllm cùng thấy GPU; cấu hình VRAM phù hợp, không tự giả định mọi GPU đủ cho model FP8. Default LLM max length 32768 chỉ là điểm khởi đầu, đối chiếu model/workload thật.

Chạy init bằng user sở hữu dữ liệu; nếu dùng root thì `chown` data/models theo APP_UID (mặc định 1000) và cấp quyền traverse các thư mục cha cho UID đó. Model được mount read-only và offline; không dựa vào tải internet lúc API khởi động. Qdrant quyền storage theo image dịch vụ, không chown mù toàn /srv cho root/app.

## 3. Model cache và revision

Copy cache HF **đầy đủ**, gồm blobs + snapshots + refs + sparse_linear.pt của BAAI/bge-m3; chỉ copy thư mục snapshots mà bỏ blobs sẽ có symlink hỏng. Ví dụ nguồn native (đổi đường dẫn đúng host):

```bash
rsync -aL --exclude=token --exclude=stored_tokens --exclude=.locks \
  /home/abc/.cache/huggingface/ /srv/tpv/models/huggingface/
```

Với vLLM, materialize một snapshot model đã chốt vào `/srv/tpv/models/llm/`, không để symlink trỏ ra cache ngoài volume. Script backup --models dereference symlink file nội bộ, chặn link ra ngoài model root và directory symlink; bỏ HF token/stored_tokens/.locks. Review cache không chứa file bí mật tự thêm. Model custom remote code phải được vendor/kiểm riêng trước offline.

Giữ nguyên embedding/reranker revision, dimension, sparse head, BM25/chunk settings của collection nguồn. Backup ghi các biến pipeline hiện có; restore từ chối khi target khác. Nếu source dùng tên model repo không pin revision, **không đủ bằng chứng đồng nhất**: kiểm snapshot hash trước khi chuyển; không chỉ đặt cùng tên và tải main mới nhất.

Backup full model lớn và có thể chứa cùng blob nhiều lần sau dereference; ước lượng ổ trống theo kích thước dữ liệu thật + archive + staging + Qdrant snapshot, không chỉ dung lượng file nén. License/model access của môi trường mới do quản trị xác nhận.

## 4. Release có phiên bản

Commit code deploy trước khi build. Script lấy **git archive của commit**, không COPY workspace đang chứa .env/data. Tracked application dirty sẽ bị chặn. `.DS_Store` không làm đổi nội dung release. Không có auto git commit/push.

```bash
python3 deploy/scripts/tpv.py --env /srv/tpv/config/deploy.env release \
  --version tpv-YYYY.MM.DD-01 --output /srv/tpv/releases \
  --python-image 'python:3.12-slim-bookworm@sha256:DIGEST_DA_KIEM_TRA' \
  --uv-image 'ghcr.io/astral-sh/uv:PHIEN_BAN_DA_KIEM_TRA' \
  --save-image
```

Thay các giá trị minh họa; không dùng nguyên placeholders. Release tạo `source.tar`, `backend-image.tar` nếu chọn, `release.json` có commit, lock checksum, image ID và checksum các artifact. Dùng image tag riêng mỗi release; production nên pin digest cả base/build/service images. Script kiểm tag/digest rõ ràng, không chứng minh mọi tag là bất biến: manifest image ID là kiểm tra cuối khi start.

Build BE bỏ cài Microsoft ODBC driver (`INSTALL_MSODBC=0`) nhưng giữ unixodbc cho dependencies legacy. Không mở AI_DATABASE_URL; Compose luôn ép trống và bật KNOWLEDGE_SYNC_ENABLED=true.

Offline: chuyển release + service images đã `docker save` theo đúng manifest; trên target `docker load -i backend-image.tar`, load các service images tương ứng. Không cần Git trên host runtime nếu giải nén source release để lấy scripts/Compose. **Manifest checksum là kiểm tra hỏng file, không phải chữ ký**; truyền qua SSH/kênh tin cậy và xác minh manifest riêng.

## 5. Backup nhất quán

Script backup chỉ tự dừng backend/backend-gpu của **Compose project này**. Nó không dừng process systemd/native, notebook, ingest scripts hoặc backend khác cùng Qdrant. Trước `--quiesced`, operator phải khóa ghi từ tất cả caller/worker liên quan. `--quiesced` là xác nhận công việc đó đã làm, không phải script tự phát hiện mọi writer.

```bash
python3 deploy/scripts/tpv.py --env /srv/tpv/config/deploy.env backup \
  --output /srv/tpv/backups/migration-YYYYMMDD \
  --collections tpv_documents tpv_knowledge tpv_conversations tpv_report_sources \
  --models --quiesced
```

Đổi tên theo source; bỏ collection chưa tồn tại thay vì backup nhầm collection hóa chất/ứng dụng khác. Nếu kho BE/manifest hiện là yuu_dev, phải backup đúng collection đó và giữ tên tương ứng trên target. Snapshot giữ payload markers kho luật, không tự gắn shared_legal/ready lên toàn collection. Chỉ chunk đã xác minh được đọc theo policy C.

Backup tạo:

- `qdrant-<collection>.snapshot`, config vector/sparse, số point exact, version Qdrant.
- `ai-data.tar`: SQLite bằng backup API có integrity_check, file input/artifact/ownership/config AI trên data volume. Không backup thô storage Qdrant đang chạy.
- `models.tar` + file inventory/hash nếu có --models. Nếu bỏ models thì phải chuyển/kiểm cache riêng, không coi bundle có đủ model.
- `backup.json`: checksum/size và pipeline metadata; không copy config secrets riêng.

Bundle vẫn chứa dữ liệu nhạy cảm từ tài liệu/job, có thể có secrets trong agent config hoặc file tự thêm. Lưu thư mục private, mã hóa bằng công cụ tổ chức dùng và chuyển qua SSH; không upload vào Git/public storage. Snapshots mới còn ở thư mục snapshot Qdrant nguồn; quản trị dọn sau khi xác nhận backup, tránh đầy đĩa.

**Backup thành công/thất bại đều không tự bật lại backend**. Source giữ stopped để operator quyết định tiếp tục phục vụ hay cutover. Nếu lỗi, không dùng bundle chưa có backup.json hoàn chỉnh. Bản backup trước khi start/upgrade cũng dùng quy trình này.

## 6. Chuyển từ yuu/kien native lần đầu

Không chạy backup migration trực tiếp với TPV_ROOT trống rồi cho rằng đã chứa dữ liệu native. Trước tiên kiểm kê các đường thực tế trong .env đang chạy: B state có thể nằm `/tmp`, job F/inputs/artifacts có thể nằm trong workspace. Dừng đúng API/worker (không tự dừng production qua script này), tạo bản staging đầy đủ.

`import_legacy.py` hỗ trợ copy nguyên data native vào target trống, đổi **chỉ path fields trong JSON Module F**, tính lại digest idempotency và chuyển Processing thành Failed/MIGRATED_INTERRUPTED. Không sửa câu hỏi/nội dung tài liệu. Cập nhật hash sidecar ownership file upload theo path mới. Không sửa DB BE.

```bash
python3 deploy/scripts/import_legacy.py \
  --source-data /home/abc/yuu_workspace/chatbot/TPV-chatbot-btl/backend/data \
  --target-data /srv/tpv/data \
  --map /home/abc/yuu_workspace/chatbot/TPV-chatbot-btl/backend/data=/srv/backend/data \
  --quiesced
```

Nếu DB state/artifacts nằm ngoài data nguồn, copy đúng file vào tên chuẩn target sau khi backup SQLite nhất quán; nếu source inputs không theo upload_dir trong data, cần map/staging riêng và kiểm thủ công. Script không đoán schema hay tự gom mọi thư mục trên host. Hash sidecar ownership dùng path tuyệt đối: không chỉ đổi tên thư mục rồi bỏ `.owners`. Cache/file cũ thiếu owner cần upload lại, không gán quyền hàng loạt.

Sau import:

```bash
python3 deploy/scripts/tpv.py --env /srv/tpv/config/deploy.env validate_data
```

Lệnh kiểm pinned input/checksum và artifact chưa hết TTL. Báo lỗi nếu còn path native. Các DB SQLite pháp luật/metadata khác giữ nguyên byte; path custom ngoài Module F cần audit riêng, chưa tuyên bố tự migrate mọi schema.

Sau khi AI data đã staging đầy đủ và endpoint Qdrant nguồn cấu hình đúng, tạo backup ở bước 5 để chuyển target khác. Không restore bundle vào chính source có collection cùng tên.

## 7. Restore trên target trống

1. Copy config riêng mode 0600, model nếu không kèm bundle, load images release.
2. `init` thư mục. Chỉ chạy Qdrant/Redis trước (chưa backend):

```bash
docker compose --env-file /srv/tpv/config/deploy.env -f deploy/compose.yaml up -d qdrant redis
python3 deploy/scripts/tpv.py --env /srv/tpv/config/deploy.env restore \
  --backup /srv/tpv/backups/migration-YYYYMMDD
```

`QDRANT_URL` trong deploy.env phải là instance đích, không nguồn. Restore yêu cầu AI data rỗng, model rỗng khi bundle có models và collection đích chưa tồn tại. **Không có cờ force/overwrite**. Dùng instance/volume mới khi diễn tập; không xóa collection production để lách kiểm tra.

Checksum được kiểm trước; tar traversal/symlink/device bị chặn; data/model giải nén staging trước Qdrant restore. Curl upload snapshot streaming qua file config private để API key không nằm trên argv. So vector/sparse và exact point count sau restore. Dung lượng staging cần thêm ổ trống.

Nếu restore Qdrant giữa chừng lỗi, backend vẫn stopped; collection đã restore có thể còn lại. Không tự xóa rollback dữ liệu: kiểm lỗi, dùng instance trống khác hoặc quản trị xóa đúng fixture sau xác nhận. Không retry mù vào cùng đích rồi bật worker.

## 8. Start và verify

```bash
python3 deploy/scripts/tpv.py --env /srv/tpv/config/deploy.env preflight
python3 deploy/scripts/tpv.py --env /srv/tpv/config/deploy.env start \
  --release /srv/tpv/releases/RELEASE/release.json
# Đợi model warmup, rồi:
python3 deploy/scripts/tpv.py --env /srv/tpv/config/deploy.env verify
# Có tạo fixture upload/job, chỉ chạy bằng tài khoản test đã cấp quyền:
python3 deploy/scripts/tpv.py --env /srv/tpv/config/deploy.env verify --smoke --smoke-timeout 600
```

Preflight: config private, image pin, profile không trùng, model local, collection tách biệt, Qdrant keys khớp, Compose valid, GPU hiển thị nếu cần. `start` kiểm image ID/service versions theo manifest, validate data; không tự sửa bí mật/permissions/GPU.

Verify không coi HTTP 200 degraded là thành công: cần database/Qdrant/LLM/embedding/reranker true; kiểm collection/dense dimension, PostgreSQL READ ONLY bằng engine trong container và polling với TEST_USER_ID/TEST_TENANT_ID. Thiếu user test thì incomplete, không in token hoặc dữ liệu DB. Qdrant point count hàng triệu chỉ đếm exact ở backup/restore, không mỗi health request.

`--smoke`: fixture TXT → upload ingest=false → Aggregate nền → polling → DOCX ZIP/checksum → ACK. Nếu LLM trả needs_input/Cancelled hoặc timeout thì **verify thất bại**, không giả pass. Job/input giả được giữ theo retention hiện tại để audit; quản trị dọn theo policy. Không tạo AI_Tasks BE, không tự cấp quyền test user. Script này chưa thay bộ nghiệm thu RAG/ACL nghiệp vụ.

Cần kiểm thủ công/tự động theo fixture BE đã phê duyệt: RAG tài liệu nằm/ngoài whitelist, khác tenant/user, kho luật ready và marker, chỉ tiêu SQL so đối chứng, file scan OCR, nguồn mâu thuẫn, tải file chéo user, restart/retry. Đổi quyền/job snapshot theo contract E/F. BE chỉ chuyển AiServer:BaseUrl sau khi những kiểm tra này đạt.

Mặc định API bind 127.0.0.1; test qua `ssh -N -L 8081:127.0.0.1:8081 USER@SERVER`, UI `/ui/`, docs `/docs`. Public production cần ingress TLS đã quản lý, token, private network; Compose không tự publish DB/Qdrant/vLLM ra internet. Không nhúng token vào URL.

## 9. Rollback và trách nhiệm vận hành

```bash
bash deploy/scripts/rollback.sh /path/previous-deploy.env /path/previous-release.json
```

Rollback chỉ start image/service versions đã kiểm theo release. **Chỉ làm khi schema/state tương thích**. Nếu SQLite/migration không tương thích, restore backup trước nâng cấp vào đích trống, kiểm thử rồi chuyển BE endpoint. Không chạy hai server cùng xử lý một tập sự kiện nhưng giữ hai bản manifest/job độc lập. Source cũ giữ trong cửa sổ rollback; backup cả code/config/state/models đúng thời điểm.

Bộ này không tự copy secrets, mở firewall, restart server nguồn, thay endpoint BE hoặc chạy git push. Chưa áp retention tự xóa toàn bộ pinned input/job; TTL artifact không có nghĩa xóa mọi dữ liệu cá nhân. Cần lịch backup, mã hóa, quota/dung lượng, monitoring và chính sách retention trước production.

## 10. Ma trận release và bằng chứng

| Thành phần | Mức hỗ trợ |
|---|---|
| BE ingest B, whitelist C, PostgreSQL D, E/F | Có code; vẫn cần nghiệm thu với model/schema/ACL thật trên server mới |
| Pháp luật chung | Có tool agent/report với marker; QA luật trực tiếp chưa tự nối như deployment cũ |
| Mẫu BE/luồng ghi legacy | Chưa chuyển đầy đủ; BE mode chặn engine ghi MSSQL |
| GPU/vLLM/embedding/reranker | Có cấu hình deploy, chưa thử build/warmup production GPU trong lần tạo bộ này |
| Backup/restore | Diễn tập Qdrant v1.17.0 thật với collection fixture và file/model giả, không dùng kho luật production |
| Snapshot production khác phiên bản | Phải dùng đúng version nguồn và diễn tập lại, không suy từ fixture v1.17.0 |

Kiểm thử bộ deploy: `python -m pytest deploy/tests -q`. Bật test Qdrant thật bằng hai instance loopback disposable:

```bash
DEPLOY_TEST_QDRANT_SOURCE=http://127.0.0.1:16339 \
DEPLOY_TEST_QDRANT_TARGET=http://127.0.0.1:16340 \
python -m pytest deploy/tests -q
```

Không đặt hai biến này trỏ kho đang phục vụ. Test chỉ tạo/xóa collection `deploy_rehearsal_<uuid>`, không mount volume production. Chi tiết diễn tập ở VALIDATION.md.
