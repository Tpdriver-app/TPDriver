@echo off
chcp 65001 >nul
REM === Đóng gói TP Driver cho Windows ===
cd /d "%~dp0"
if not exist .venv (
  py -3 -m venv .venv || python -m venv .venv
)
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt pyinstaller

set EXTRA=
if exist assets\client_secret.json (
  set EXTRA=--add-data "assets\client_secret.json;assets"
  echo ✅ Đã gắn chìa khoá Google: người dùng cài xong chỉ việc bấm Đăng nhập.
) else (
  echo ⚠ Chưa có assets\client_secret.json – người dùng sẽ phải tự chọn file khi mở app. Xem README.
)

pyinstaller --noconfirm --clean --windowed --name "TP Driver" --icon assets\icon.ico --add-data "assets\icon.png;assets" %EXTRA% run.py
powershell -NoProfile -Command "Compress-Archive -Force -Path 'dist\TP Driver' -DestinationPath 'dist\TP Driver - Windows.zip'"
echo.
echo ✅ Xong! Gửi file này cho mọi người: dist\TP Driver - Windows.zip
echo    Người dùng giải nén rồi mở "TP Driver.exe".
pause
