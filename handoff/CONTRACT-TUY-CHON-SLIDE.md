# Tùy chọn tạo slide

Trạng thái: đã có code và test local, chưa triển khai dịch vụ.

## Đọc danh sách

`GET /api/presentations/options`

Header: `X-Access-Token`, `X-User-Id`, `X-Tenant-Id`.
Cần quyền `Ai.Slide.Create`.

```json
{
  "templates": [{"id":"modern","label":"Hiện đại","description":"Bố cục sáng, phù hợp báo cáo."}],
  "themes": [{"id":"corporate","label":"Xanh doanh nghiệp (Sáng)","colors":["#1D4ED8","#F5F8FE","#F59E0B"]}],
  "fonts": [{"id":"","label":"Theo mẫu thiết kế"},{"id":"Times New Roman","label":"Times New Roman"}],
  "defaults": {"template":"modern","theme":"corporate","font":"Times New Roman"}
}
```

Ví dụ rút gọn. Response thực tế gồm 4 template, 5 theme, font được hỗ trợ và mặc định theo cấu hình AI. `description` và `colors` tùy chọn; `colors` dùng hiển thị ô màu.

## Tạo slide

`POST /api/presentations/create`: giữ các trường và header hiện có; thêm `template`, `theme`, `font` bằng đúng `id` trong danh sách trên. Áp dụng cả nguồn CSDL và tài liệu.

BE chỉ gửi trường đã chọn. Không gửi (hoặc null) thì AI dùng `defaults`. Riêng `font: ""` giữ font mẫu, không tương đương bỏ trường. Font trong PPTX không được nhúng tự động.

ID tối đa 100 ký tự, chỉ gồm chữ ASCII, số, dấu cách, `_`, `.`, `-`. ID rỗng chỉ hợp lệ với lựa chọn font theo mẫu.

ID không hợp lệ/không có trong danh mục trả HTTP 422:

```json
{"error":{"code":"INVALID_REQUEST","message":"Mẫu slide không được hỗ trợ. Hãy chọn ID từ GET /api/presentations/options","requestId":"..."}}
```

BE hiển thị nguyên văn `error.message`. GET options không gọi model hoặc Internet. Không thay đổi phân quyền dữ liệu, kiểm chứng nguồn và cơ chế tác vụ đã thống nhất.
