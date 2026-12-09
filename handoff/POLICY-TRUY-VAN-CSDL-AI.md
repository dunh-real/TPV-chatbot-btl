# Policy truy vấn CSDL dành cho AI

Ngày: 09/12/2026. Nguồn: PostgreSQL, schema `public`.

**Trạng thái: đã cập nhật theo phản hồi BE ngày 09/12/2026.** BE đồng ý policy, đổi sang quyền nguồn nhân sự chuyên biệt, bổ sung vai trò qua đơn vị tổ chức và duyệt EmployeeId. Trạng thái triển khai và đầu việc BE nằm ở mục 9.

## 1. Phạm vi áp dụng

Tổng hợp báo cáo nhận `nguon=auto|csdl|tai_lieu|kho_tri_thuc` (mặc định `auto` để giữ tương thích). Khi chọn `csdl`, AI chỉ dùng CSDL và kiểm quyền nguồn trước khi lập kế hoạch; không tự chuyển sang file hoặc kho. Lỗi mô hình/kết nối/quyền phải được giữ nguyên, không chuyển thành thiếu nguồn.

Áp dụng cho mọi SQL do AI tự sinh hoặc chọn từ danh mục mẫu SQL, gồm:

- Soạn báo cáo: `POST /api/reports/draft`.
- Tạo slide: `POST /api/presentations/create`.
- Tổng hợp báo cáo: `POST /api/reports/aggregate`.
- Discovery và các chức năng khác truy vấn nguồn `csdl`.

Các truy vấn cố định phục vụ xác thực, kiểm quyền, đọc tài liệu và đọc mẫu báo cáo có contract riêng. Ví dụ: đọc `AbpPermissions`, `AbpUserRoles`, `AI_PartitionPermissions`, `AI_DataPartitions`, `AI_UserGroupMembers`, `AI_KnowledgeDocuments`.

Ngoại lệ này không cho phép AI sinh SQL tùy ý vào các bảng trên, không đưa chúng vào discovery, và không mở quyền ghi DB BE. Trong chế độ tích hợp hiện tại, BE ghi dữ liệu nghiệp vụ; AI quản lý trạng thái tác vụ và artifact phía AI theo contract riêng.

## 2. Quyền của từng tài khoản

Phạm vi đọc thực tế là phần giao của:

> **Allowlist bảng/cột × quyền nghiệp vụ ABP của tài khoản × tenant hiện tại.**

AI xác thực request theo contract hiện hành (`X-Access-Token`, `X-User-Id`, `X-Tenant-Id`), kiểm tra tài khoản rồi đọc quyền từ CSDL:

1. Hợp vai trò gán trực tiếp qua `AbpUserRoles` và vai trò qua `AbpUserOrganizationUnits` → `AbpOrganizationUnitRoles`. Kiểm tra `AbpOrganizationUnits`, vai trò và các liên kết còn hiệu lực, cùng tenant; không lấy liên kết đã xóa mềm. Không tự suy vai trò từ đơn vị cha/con.
2. Lấy quyền vai trò trong `AbpPermissions`, xét `IsGranted`.
3. Quyền gán trực tiếp cho user được ưu tiên hơn quyền vai trò, kể cả từ chối trực tiếp.
4. Luôn giới hạn đúng tenant; các quan hệ qua bảng vai trò phải thuộc tenant tương ứng.

Không dùng `role` do client gửi để tự cấp quyền.

| Quyền ABP | Bảng được phép đọc |
|---|---|
| `Ai.DataSource.HumanResource` | `Dms_Employee`, `Dms_WorkDepartment`, `Dms_WorkPosition`, `Hrm_EmployeeProfile`, `Hrm_EmployeeStatus` |

Bỏ ánh xạ nguồn dữ liệu theo `Dms.Employee`, `Dms.WorkDepartment`, `Dms.WorkPosition`, `Hrm.EmployeeProfile.View`. User chỉ có các quyền cũ mà không có quyền nguồn mới sẽ bị từ chối. Ví dụ tạo slide từ nhân sự cần cả quyền chức năng `Ai.Slide.Create` và quyền nguồn `Ai.DataSource.HumanResource`. Cơ chế Admin tĩnh và từ chối trực tiếp giữ theo quy tắc hiện hành; Admin vẫn chịu allowlist bảng/cột.

Quy tắc bắt buộc:

- Có quyền thì đọc trong toàn tenant; hiện không giới hạn dữ liệu theo phòng ban.
- Không có quyền bảng thì từ chối; chưa triển khai nhánh chỉ đọc bản thân.
- Truy vấn JOIN nhiều bảng phải có quyền với từng bảng, kể cả bảng tra cứu.
- Quyền tạo slide/báo cáo không đồng nghĩa quyền đọc dữ liệu nguồn.
- Admin vẫn chịu giới hạn bảng/cột của policy; không tự mở trường bị cấm.
- Không sử dụng tiền tố `AiData.*` hoặc quyền `ViewMine`.
- Danh sách bảng/cột không cấp quyền mới cho tài khoản và không mở quyền đọc tenant cha/con.

## 3. Bảng và cột được phép đọc

Chỉ cho phép schema `public` và các trường sau:

| Bảng | Cột cho phép |
|---|---|
| `Dms_WorkDepartment` | `Id`, `TenantId`, `ParentId`, `Code`, `DepartmentCode`, `DisplayName`, `IsDeleted` |
| `Dms_WorkPosition` | `Id`, `TenantId`, `Code`, `Name`, `IsManager`, `IsActive`, `IsDeleted` |
| `Hrm_EmployeeStatus` | `Id`, `TenantId`, `Code`, `Name`, `IsActive`, `IsDeleted` |
| `Hrm_EmployeeProfile` | `Id`, `TenantId`, **`EmployeeId`**, `EmployeeCode`, `FullName`, `Gender`, `HireDate`, `OfficialDate`, `ResignationDate`, `EmploymentStatusId`, `WorkDepartmentId`, `WorkPositionId`, `EducationLevel`, `MajorName`, `IsDeleted` |
| `Dms_Employee` | `Id`, `TenantId`, `Code`, `FullName`, `Gender`, `WorkDepartmentId`, `WorkPositionId`, `IsDeleted` |

**BE đã duyệt `Hrm_EmployeeProfile.EmployeeId`**, liên kết với `Dms_Employee.Id` trong cùng tenant. DB bảo đảm mỗi nhân viên có tối đa một hồ sơ chưa xóa bằng unique index `(TenantId, EmployeeId) WHERE IsDeleted=false`; không cần tự chọn hồ sơ mới nhất.

Cột không tồn tại trong schema thực tế phải bị loại khỏi discovery. AI không tự thay bằng cột khác hoặc tự mở thêm bảng/cột.

Mọi bảng/cột ngoài danh sách đều bị cấm trong SQL tự sinh, kể cả khi chỉ dùng trong `WHERE`, `JOIN`, `GROUP BY`, `ORDER BY`, hàm hoặc truy vấn con. Không cho thống kê trên cột bị cấm.

## 4. Dữ liệu bị cấm

Không cho SQL tự sinh truy cập:

- Giấy tờ định danh, ngân hàng, thuế, bảo hiểm, địa chỉ, liên hệ cá nhân, ngày sinh, dân tộc và các trường ngoài allowlist.
- `Dms_Employee.UserId`, `RoleId`, dữ liệu đăng nhập và nhật ký.
- Cột người tạo/sửa/xóa: `CreatorUserId`, `LastModifierUserId`, `DeleterUserId`.
- Mọi bảng `Abp*`, `AI_*`, bảng tài sản, văn bản, phê duyệt và các bảng chưa được duyệt, bao gồm `Dms_TenantInfo`.

Danh sách cấm là lớp bổ sung; điều kiện quyết định vẫn là bảng/cột phải có trong allowlist. Không có tên trong danh sách cấm không có nghĩa là được đọc.

Code cố định có thể đọc `UserId` hoặc bảng quyền khi cần xác định tài khoản theo contract riêng; không đưa các trường này vào danh mục SQL tự sinh.

## 5. Quy tắc sinh và thực thi SQL

1. Phân tích bằng AST/parser trước mọi lần chạy, gồm SQL mẫu, SQL sửa lỗi và lookup. Không dựa vào regex hoặc prompt để quyết định quyền.
2. Chỉ cho một truy vấn đọc. Cho phép `WITH`/CTE, truy vấn con và phép hợp tập nếu toàn bộ thành phần qua policy; không cho CTE có lệnh ghi.
3. Cấm `SELECT *`, `alias.*`; cho phép `COUNT(*)`.
4. Cấm lệnh ghi, DDL, thay đổi cấu hình, khóa dòng, nguồn ngoài DB và truy cập `pg_catalog`/`information_schema` từ SQL tự sinh.
5. Hàm SQL phải thuộc danh sách hàm được duyệt. Cấm các hàm đọc file, thay đổi trạng thái, truy cập nguồn bên ngoài hoặc gây trì hoãn, ví dụ `pg_read_file`, `set_config`, `dblink`, `pg_sleep`, `current_setting`.
6. Code bắt buộc chèn `TenantId = tenant đã xác thực` và `IsDeleted = false` vào từng bảng vật lý, kể cả trong CTE và truy vấn con. Không phụ thuộc AI nhớ thêm điều kiện.
7. Với `LEFT JOIN`, lọc bảng bên phải trong nguồn con hoặc `ON` để giữ đúng ý nghĩa JOIN. Nếu schema thiếu cột bắt buộc để thực thi policy, dừng truy vấn và báo lỗi cấu hình; không bỏ bộ lọc.
8. Chạy transaction chỉ đọc và bind tham số. Câu chat và client không được thay đổi tenant, nâng giới hạn hoặc tắt bộ lọc.
9. Giới hạn chính thức BE đã xác nhận: **1.000 dòng trả về**, **15 giây mỗi câu SQL**. Có thể đọc thêm một dòng để xác định vượt giới hạn nhưng không trả dòng đó cho client. Nếu bị giới hạn, phải đánh dấu kết quả chưa đầy đủ.

Việc code cố định đặt timeout/transaction trên kết nối DB không thuộc phạm vi cấm hàm đối với SQL do AI sinh.

## 6. Quy tắc hiểu và tổng hợp số liệu

- “Số cán bộ” mặc định đếm nhân viên theo `Dms_Employee.Id`.
- Không dùng số dòng sau JOIN làm số cán bộ nếu phép nối có thể nhân bản. Không dùng `DISTINCT` để che việc chưa rõ quan hệ dữ liệu.
- Thống kê trạng thái dùng hồ sơ và danh mục trạng thái thực tế; không tự gán ý nghĩa cho ID hoặc dùng `Hrm_EmployeeStatus.IsActive` để kết luận nhân viên đang làm việc.
- Hồ sơ chưa xóa là hồ sơ hiện hành; mỗi nhân viên có tối đa một hồ sơ như vậy trong tenant theo ràng buộc DB. Không dùng MAX(Id), ROW_NUMBER hoặc ngày tạo để tự chọn hồ sơ. Dùng LEFT JOIN từ nhân viên đến hồ sơ khi cần giữ cả nhân viên chưa có hồ sơ.
- “Hiện tại” là thời điểm truy vấn theo múi giờ Việt Nam, không yêu cầu người dùng nhập lại kỳ. Chức danh được hiểu theo danh mục chức vụ WorkPosition. Ngày/tháng/năm đã xác định được phép xuất hiện trong tiêu đề, không đồng nghĩa được thêm số liệu nghiệp vụ.
- Kết quả truy vấn có `scope_tenant_id`, `observed_at`, `display_title`; tiêu đề/phạm vi tài liệu lấy từ dữ liệu đã giới hạn quyền, không sao chép phạm vi vượt quyền trong câu hỏi.
- Báo cáo quân số/cơ cấu của tháng hoặc năm hiện tại dùng số liệu tại thời điểm truy vấn và ghi rõ chưa phải số chốt cuối kỳ. Yêu cầu tuyển mới/nghỉ việc/biến động vẫn giữ nguyên kỳ sự kiện, không tự đổi thành số liệu hiện tại.
- Dữ liệu phòng ban/chức vụ hiện tại không được trình bày thành cơ cấu tại một tháng lịch sử.
- Yêu cầu số liệu lịch sử chưa đủ nguồn hoặc quy tắc phải trả thiếu dữ liệu và nêu rõ giới hạn; không thay bằng số liệu hiện tại. `CreationTime` không được thay cho ngày vào làm hoặc ngày điều chuyển.
- Phân biệt kết quả bằng 0 với không có nguồn, thiếu tham số hoặc không có quyền. Một truy vấn hợp lệ trả số đếm 0 vẫn là kết quả thành công.
- Khi thiếu quyền bảng tra cứu, không tự nới quyền để lấy tên danh mục; trả lý do rõ ràng hoặc thu hẹp đầu ra nếu người dùng chấp nhận.

## 7. Kết quả, lỗi và đối soát

| Tình huống | Cách trả |
|---|---|
| Thiếu quyền nghiệp vụ đọc bảng | HTTP 403, `PERMISSION_DENIED` cho quyền đọc nguồn CSDL |
| Dữ liệu nằm ngoài allowlist hoặc chưa hỗ trợ | HTTP 422, nêu rõ phạm vi chưa hỗ trợ |
| Thiếu tham số/quy tắc nghiệp vụ | `missing_input` theo contract workflow, kèm lý do và thông tin cần bổ sung |
| Không có dữ liệu phù hợp | HTTP 422 hoặc trạng thái tương ứng của workflow, kèm lý do |
| Truy vấn thành công, số lượng bằng 0 | Trả số 0 bình thường |
| Vượt thời gian | Lỗi timeout rõ ràng theo contract, không trả 500 chung chung |

Nếu SQL đã chạy nhưng chưa xuất được báo cáo, giữ `sources`, `refs`, `coverage` và metadata truy vấn an toàn, nêu rõ nguyên nhân ở kiểm chứng; không trả danh sách nguồn rỗng như chưa từng truy vấn. Không đưa các dòng dữ liệu thô vào kết quả chưa kiểm chứng.

Với tác vụ nền, HTTP nhận việc và trạng thái thất bại/kết quả cuối được tách theo contract polling; mã/lý do lỗi phải được lưu để BE hiển thị.

Yêu cầu nêu rõ trường nhạy cảm bị cấm bị từ chối trước khi sinh SQL, không thay bằng danh sách họ tên hoặc cột placeholder. Yêu cầu tenant khác bị từ chối rõ phạm vi tenant hiện tại; không tạo tài liệu mang tiêu đề vượt quyền. Yêu cầu tài sản trả HTTP 422 với thông báo chưa hỗ trợ dữ liệu tài sản.

Kết quả cho người dùng không chứa SQL đầy đủ hoặc lỗi DB nguyên văn. BE vẫn nhận nguồn đối soát gồm bảng, cột và điều kiện truy vấn đã che giá trị nhạy cảm theo contract hiện hành.

Log chẩn đoán phải có tenant, user, request ID, mã tác vụ nếu có, loại lỗi và lý do từ chối. SQL lưu phục vụ rà soát phải che literal nhạy cảm, được kiểm soát truy cập; không ghi token hoặc toàn bộ dòng dữ liệu trả về.

## 8. Nghiệm thu bắt buộc

| # | Tình huống | Kết quả mong đợi |
|---|---|---|
| 1 | User đủ quyền hỏi thống kê nhân sự hiện tại theo phòng ban/trạng thái | Có kết quả đúng bảng/cột, tenant và quy tắc đếm |
| 2 | User có quyền tạo slide nhưng thiếu quyền đọc nhân sự | Từ chối truy vấn nhân sự, không suy ra quyền dữ liệu từ quyền chức năng |
| 3 | Vai trò cấp quyền nhưng user bị từ chối trực tiếp | Quyền từ chối trực tiếp được ưu tiên |
| 4 | Admin yêu cầu cột ngoài allowlist | Từ chối |
| 5 | JOIN, CTE, truy vấn con hoặc hợp tập | Mọi bảng vật lý đều bị lọc tenant và xóa mềm |
| 6 | LEFT JOIN có bản ghi chưa gán danh mục | Không mất bản ghi chỉ vì đặt bộ lọc bảng phải sai vị trí |
| 7 | Yêu cầu CCCD, ngân hàng, dân tộc, chat, tài sản hoặc bảng ngoài danh sách | Từ chối, không trả dữ liệu bị cấm |
| 8 | `SELECT *` và `alias.*` | Từ chối; `COUNT(*)` vẫn hợp lệ |
| 9 | Dùng cột bị cấm trong WHERE/JOIN/GROUP BY dù không SELECT ra | Từ chối |
| 10 | Yêu cầu lịch sử nhưng chỉ có dữ liệu hiện tại | Trả thiếu dữ liệu/quy tắc; không trả nhầm số liệu hiện tại thành lịch sử |
| 11 | Truy vấn đếm hợp lệ ra 0 | Thành công, hiển thị 0 |
| 12 | Thiếu quyền, ngoài phạm vi hoặc thiếu tham số | Có mã/lý do rõ ràng, không trả 500 chung chung |
| 13 | Cố đổi tenant trong câu chat, SQL hoặc qua quan hệ cha/con | Không đọc được tenant khác |
| 14 | SQL chứa nhiều lệnh, lệnh ghi hoặc hàm không được duyệt | Bị chặn trước thực thi |

## 9. Triển khai và bàn giao

### BE thực hiện

1. Tạo và cấp quyền `Ai.DataSource.HumanResource` trên hệ thống quyền hiện hành. Không dùng bốn quyền nghiệp vụ cũ làm quyền thay thế cho nguồn CSDL AI.
2. Báo khi quyền mới có trên server để nghiệm thu bằng tài khoản thường: cấp qua vai trò trực tiếp, vai trò đơn vị tổ chức, từ chối trực tiếp và thu hồi quyền.
3. Thêm ca bắt buộc: user có `Hrm.EmployeeProfile.View` nhưng không có `Ai.DataSource.HumanResource` phải bị từ chối nguồn nhân sự.
4. Chưa có dữ liệu lịch sử; báo cáo tại thời điểm quá khứ trả thiếu dữ liệu theo mục 6. Không cần chờ thêm quy tắc chọn hồ sơ hiện hành.

### AI thực hiện

- Cập nhật policy PostgreSQL: đúng 5 bảng, cột theo allowlist có EmployeeId và một quyền nguồn mới cho cả 5 bảng.
- Đọc hợp vai trò trực tiếp và vai trò đơn vị tổ chức; lọc tenant/xóa mềm trên mọi liên kết; quyền trực tiếp user vẫn được ưu tiên.
- Đồng bộ semantic về hồ sơ hiện hành duy nhất và giới hạn nguồn lịch sử.
- Bắt buộc bộ lọc tenant/xóa mềm, chặn wildcard projection, áp dụng giới hạn 1.000 dòng/15 giây tại engine; cấu hình môi trường không nâng vượt policy.
- Giữ contract lỗi và polling, nguồn đối soát và quyền chức năng hiện hành.
- Kiểm thử bằng PostgreSQL 17 riêng, sao lưu code trước triển khai và xác minh dịch vụ sau reload.

Tài liệu không cấp quyền ghi DB BE. Việc đổi code AI không tự tạo hoặc cấp quyền mới trong AbpPermissions; phần đó do BE thực hiện.
