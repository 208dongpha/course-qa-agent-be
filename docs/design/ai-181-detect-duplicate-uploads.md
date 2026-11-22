# AI-181 — Nhận diện tài liệu trùng tên khi tải lên

## Hợp đồng API

`POST /api/documents/` trả HTTP 201 cùng mảng `uploaded` theo thứ tự file trong multipart. Hai query parameter `replace` và `force` độc lập. Chỉ `replace=true` yêu cầu tạo phiên bản mới.

| Trường hợp | duplicate | document | error |
|---|---|---|---|
| File mới hoặc Replace thành công | false | Bản vừa tạo, trạng thái pending | null |
| Upload thường, trùng tên trong cùng lớp | true | Bản có version cao nhất, ở bất kỳ trạng thái nào | null |
| File hoặc đích upload không hợp lệ | false | null | Lý do |

## Tra cứu và ghi

1. Kiểm tra quyền trên lớp và tính hợp lệ của syllabus/unit được chỉ định trước khi trả tài liệu.
2. Khóa dòng lớp trên PostgreSQL bằng `SELECT ... FOR UPDATE`. Trong cùng giao dịch, tìm phiên bản mới nhất theo lớp và tên sau khi bỏ khoảng trắng hai đầu và chuyển về chữ thường. Giữ khóa đến khi toàn bộ batch đã xử lý xong việc kiểm tra syllabus và liên kết unit. Request đến sau sẽ nhìn thấy kết quả cuối cùng, kể cả khi batch đầu bị hủy.
3. Với bản trùng, trả ID và metadata hiện có. Giữ nguyên file gốc, trạng thái, liên kết unit và dữ liệu ingestion. Kết quả này không tham gia bước chọn syllabus hoặc liên kết tài liệu trong batch.
4. Với file mới hoặc Replace, kiểm tra phần mở rộng của tên đã trim, dung lượng và định dạng nội dung. Ghi file và bản ghi pending. Replace tăng version và giữ bản indexed cũ phục vụ đến khi bản mới được duyệt và index thành công theo AI-39.

Hai file khác tên có thể có cùng nội dung. Phạm vi tra cứu là một lớp. Thiết kế sử dụng schema hiện có.
