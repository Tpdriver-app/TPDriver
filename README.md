# TP Driver – Tải & quản lý Google Drive tốc độ cao (Windows & macOS)

Tải thư mục ảnh/video nặng từ link Google Drive **nguyên cấu trúc, không nén ZIP, không sót file**, chép album lên Drive và **tự copy link gửi khách**.

## Tính năng

| | |
|---|---|
| 🔗 **Tải từ link** | Dán 1 hoặc nhiều link (cả đoạn tin nhắn Zalo cũng được). App quét trước tên, số file, dung lượng, báo link lỗi/không có quyền; chọn nơi lưu (có danh sách thư mục dùng gần đây). Vừa copy link ở chỗ khác rồi quay lại app → thanh xanh hỏi "Tải về máy?". |
| 📁 **Nguyên cấu trúc, không sót** | Không ZIP, không chia nhỏ. File trùng tên tự đánh số `ảnh (1).jpg`. Kiểm tra **kích thước + MD5** từng file, sai tự tải lại. Giữ thư mục rỗng, ngày sửa gốc, đường dẫn dài. |
| 🔁 **Tải nối (Resume)** | Tạm dừng, rớt mạng, tắt app/máy → mở lại tự tải tiếp đúng chỗ dở. |
| ⚡ **Đa luồng, tối ưu tốc độ** | 8 file song song, video lớn chia 4 luồng, file lớn chạy trước. Chế độ *Tự động* chừa ~15% băng thông cho app khác. |
| ⬆️ **Chép sang Drive** | Tích chọn thư mục ở khung Máy tính → *Chép sang Drive*, hoặc kéo thả / Ctrl+C → Ctrl+V. Không tạo bản trùng khi chép lại. **Xong là tự copy link chia sẻ** – dán gửi khách luôn. |
| 🔔 **Thông báo khi xong** | Thông báo Windows/macOS + tiếng "ting"; bấm vào để mở thư mục / copy lại link. |
| ⏸ **Điều khiển nhanh** | Nút ⏸ ▶ ✖ 📂 🔗 ngay trên từng dòng hàng đợi. Huỷ/tạm dừng dừng ngay (< 0,2 giây). Tự tắt máy khi tải xong. |
| 🗂 **Explorer 2 khung** | Máy tính \| Drive cùng kiểu lưới thumbnail (hoặc danh sách), kéo chỉnh độ rộng/cao, app nhớ lại. Xoá vào thùng rác có **Hoàn tác**. |
| 👥 **Nhiều tài khoản** | Thêm/đổi/đăng xuất tài khoản Google ngay trên thanh trên cùng; lượt tải đang chạy không bị ảnh hưởng. |
| 🌗 **Sáng / Tối** | Nút ☀️/🌙, hoặc *Cài đặt → Giao diện → Theo hệ thống*. |

---

## A. Dành cho NGƯỜI DÙNG (người được chia sẻ app)

1. Windows: giải nén `TP Driver - Windows.zip` · macOS: mở `TP Driver.dmg`.
2. Mở app:
   - **Windows:** mở `TP Driver.exe`. Nếu hiện *"Windows protected your PC"* → **More info → Run anyway**.
   - **macOS:** mở `TP Driver.dmg`, kéo `TP Driver` vào *Applications*. Lần đầu: **chuột phải → Mở → Mở**.
3. Bấm **Đăng nhập bằng Google** → chọn tài khoản → **Cho phép**.
   Nếu Google báo *"Google chưa xác minh ứng dụng này"* → bấm **Nâng cao → Đi tới TP Driver**.
4. Xong – dùng thôi.

---

## B. Dành cho CHỦ APP – làm 1 lần trước khi chia sẻ (~10 phút)

Mục đích: tạo "chìa khoá" Google gắn sẵn vào app, để người khác cài xong chỉ việc bấm đăng nhập.

### B1. Tạo chìa khoá Google
1. Vào <https://console.cloud.google.com/> → **Create project** (đặt tên *TP Driver*).
2. **APIs & Services → Library** → tìm **Google Drive API** → **Enable**.
3. **Google Auth Platform → Branding**: App name *TP Driver*, email hỗ trợ, logo (tuỳ chọn).
4. **Audience**: User type **External** → bấm **Publish app** (chuyển sang *In production*).
   ⚠ Bắt buộc bấm Publish – nếu để *Testing*, chỉ người được thêm tay mới đăng nhập được và phải đăng nhập lại mỗi 7 ngày.
5. **Clients → Create client** → Application type **Desktop app** → **Create** → **Download JSON**.
6. Đổi tên file vừa tải thành **`client_secret.json`** và chép vào thư mục **`assets/`** của mã nguồn này.

### B2. Đóng gói & chia sẻ
Cần **Python 3.10+** (Windows: python.org, tick *Add Python to PATH*; macOS: python.org hoặc `brew install python`).

- **Windows:** bấm đúp `build_windows.bat` → được `dist\TP Driver - Windows.zip`.
- **macOS:** chạy `./build_macos.sh` → được `dist/TP Driver.dmg`.
  (App cho macOS phải build trên máy Mac; cho Windows build trên máy Windows.)

Gửi file `.zip` cho mọi người (Zalo, Drive…). Muốn chạy thử không cần đóng gói: `run_dev.bat` / `run_dev.command`.

### B3. Giới hạn cần biết của Google
- App chưa qua xét duyệt của Google nên: người dùng thấy màn hình cảnh báo *"chưa xác minh"* (bấm Nâng cao → Đi tới), và **tối đa 100 tài khoản** đăng nhập. Muốn bỏ 2 giới hạn này phải gửi Google xét duyệt (quyền Drive đầy đủ – quy trình lâu, cần chính sách bảo mật, video demo…).
- Mọi người dùng chung hạn mức API của dự án Google Cloud của chủ app (rất rộng, dùng bình thường không chạm tới; xem ở *APIs & Services → Quotas*).
- `client_secret.json` của app desktop không phải mật khẩu, nhưng đừng đăng công khai lên mạng.

---

## Phím tắt

| Khung Drive | | Khung Máy tính | |
|---|---|---|---|
| Ctrl+C / Ctrl+V | Copy mục Drive / Dán để tải lên | Ctrl+C / Ctrl+V | Copy file / Dán để tải về |
| Ctrl+L | Lấy link chia sẻ | Backspace | Lên thư mục cha |
| Delete · F2 · F5 | Xoá (có Hoàn tác) · Đổi tên · Làm mới | | |
| Ctrl+Shift+V | Dán link & tải ngay (cả cửa sổ) | | |

## Lưu ý
- **"Vượt hạn mức tải" (downloadQuotaExceeded):** file chia sẻ bị quá nhiều người tải → Google khoá ~24h. Cách né: tạo bản sao vào Drive của mình rồi tải bản sao.
- Google Docs/Sheets/Slides được xuất ra Word/Excel/PowerPoint (đổi sang PDF trong Cài đặt).
- Dữ liệu app (tài khoản, cài đặt, hàng đợi, cache thumbnail): Windows `%APPDATA%\TP Driver` · macOS `~/Library/Application Support/TP Driver`. Token đăng nhập chỉ nằm trên máy người dùng; app gọi thẳng Google, không qua server nào khác.

## Cấu trúc mã nguồn
```
tpdriver/
  auth.py        Đăng nhập Google (OAuth PKCE), nhiều tài khoản, chìa khoá gắn sẵn
  drive.py       Gọi Drive API v3, tự thử lại khi lỗi mạng/429/5xx, quét link
  transfers.py   Engine tải xuống/tải lên: đa luồng, resume, MD5, hàng đợi
  ratelimit.py   Giới hạn & tự tối ưu băng thông
  fsutil.py      Tên file an toàn, đánh số trùng tên, đường dẫn dài Windows
  ui/            Giao diện PySide6
assets/          Logo/icon (+ client_secret.json của chủ app khi build)
tests/           Server Drive giả lập + kiểm thử engine: python tests/test_engine.py
```
