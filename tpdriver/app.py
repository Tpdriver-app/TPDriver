"""Điểm khởi động TP Driver."""
from __future__ import annotations

import sys


def _app_icon():
    """Logo TP Driver làm biểu tượng cửa sổ (chạy cả khi đã đóng gói bằng PyInstaller)."""
    import os

    from PySide6.QtGui import QIcon
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return QIcon(os.path.join(base, "assets", "icon.png"))


def main() -> int:
    from PySide6.QtWidgets import QApplication, QDialog

    from . import auth
    from .config import APP_NAME
    from .ui.dialogs import LoginDialog
    from .ui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(APP_NAME)
    app.setWindowIcon(_app_icon())
    from .config import Settings
    from .ui.theme import apply_theme
    settings = Settings()
    apply_theme(app, settings.get("theme"))
    try:  # đổi theo hệ điều hành khi chọn "Theo hệ thống" (Qt 6.5+)
        app.styleHints().colorSchemeChanged.connect(
            lambda *_: settings.get("theme") == "system" and apply_theme(app, "system"))
    except AttributeError:
        pass

    # Tài khoản: dùng tài khoản lần trước, chưa có thì hiện màn hình đăng nhập Google
    accounts = auth.list_accounts() if auth.has_client_secret() else []
    email = settings.get("current_account")
    if email not in accounts:
        email = accounts[0] if accounts else ""
    creds = auth.load_account(email) if email else None
    if creds is None:
        dlg = LoginDialog()
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.creds is None:
            return 0
        creds, email = dlg.creds, dlg.email
    w = MainWindow(creds, email)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
