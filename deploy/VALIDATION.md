# Kiểm tra bộ deploy — 08/12/2026

## Kiểm tra lại ngày 09/12/2026

- 15 test đạt, 1 test snapshot/restore Qdrant thật được bỏ qua vì chưa cấp hai endpoint thử nghiệm trong lần chạy này. Ba test bổ sung kiểm tra cấu hình MinIO BE sai định dạng hoặc còn placeholder trước khi khởi động.
- Sáu wrapper shell qua kiểm tra cú pháp; CLI release/backup/restore/import chạy được phần hướng dẫn tham số bằng Python 3.12.
- Compose qua kiểm tra cấu hình CPU và GPU với các giá trị fixture. Chưa build image hay chạy GPU/model thật trong lần kiểm tra lại.

## Đã thực hiện

- 13 test script pass, gồm chống tar path traversal/absolute path/symlink, checksum bị sửa, chặn image không pin, model symlink escape, loại HF credentials, SQLite/file/model roundtrip, migration path/ownership và chặn restore đích có dữ liệu.
- Diễn tập snapshot/restore HTTP/multipart thật trên hai container Qdrant `qdrant/qdrant:v1.17.0` local độc lập, cổng loopback 16339 và 16340. Collection fixture tên UUID được tạo, nạp vector/payload, snapshot, restore và kiểm exact count/config. Không mount hoặc truy cập dữ liệu Qdrant production.
- Cùng diễn tập: volume AI/file fixture và model fixture được backup/checksum/restore; DB SQLite integrity và nội dung được test riêng.
- Compose config được kiểm ở profile cpu; thử cả cấu hình gpu,llm và kiểm entrypoint scripts.

## Chưa thực hiện

- Chưa build image backend với toàn bộ torch/transformers, chưa khởi động GPU/vLLM thực hoặc copy weights production; dung lượng/tài nguyên lớn và chưa có server đích.
- Chưa chuyển `.env`, secrets, kho pháp luật hàng triệu chunk, SQLite hoặc file thật của yuu/kien.
- Chưa chạy smoke report với model thật trong bộ deploy mới. `verify --smoke` cố ý báo fail nếu model trả needs_input, không coi HTTP 200 là đủ.
- Chưa thử restart/upgrade/rollback với schema DB tương lai; rollback chỉ an toàn khi dữ liệu tương thích.
- Chưa có backup production/release image cụ thể: cần commit các file deploy, chọn phiên bản image đúng server nguồn rồi chạy release command để tạo manifest có commit/image ID thực.

Snapshot Qdrant đã được kiểm thật; Docker build/GPU/nghiệp vụ end-to-end còn phải diễn tập trên server đích trước cutover.
