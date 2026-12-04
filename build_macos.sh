#!/bin/bash
# === Đóng gói TP Driver cho macOS ===
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt pyinstaller

EXTRA=()
if [ -f assets/client_secret.json ]; then
  EXTRA=(--add-data "assets/client_secret.json:assets")
  echo "✅ Đã gắn chìa khoá Google: người dùng cài xong chỉ việc bấm Đăng nhập."
else
  echo "⚠ Chưa có assets/client_secret.json – người dùng sẽ phải tự chọn file khi mở app. Xem README."
fi

pyinstaller --noconfirm --clean --windowed --name "TP Driver" --icon assets/icon.icns \
  --add-data "assets/icon.png:assets" "${EXTRA[@]}" run.py
# --- Tạo file DMG: mở ra thấy app + lối tắt Applications để kéo thả cài đặt ---
STAGE="build/dmg"
rm -rf "$STAGE" && mkdir -p "$STAGE"
cp -R "dist/TP Driver.app" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
rm -f "dist/TP Driver.dmg"
hdiutil create -volname "TP Driver" -srcfolder "$STAGE" -ov -format UDZO "dist/TP Driver.dmg"
echo
echo "✅ Xong! File cài đặt: dist/TP Driver.dmg"
echo "   Người dùng mở DMG, kéo TP Driver vào Applications; lần đầu: chuột phải → Mở."
