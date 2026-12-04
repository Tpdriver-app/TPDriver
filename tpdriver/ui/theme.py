"""Giao diện Sáng / Tối / Theo hệ thống (cùng bảng màu với bản demo TP Driver)."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

DARK = {
    "window": "#1A1A1D", "base": "#141417", "alt": "#202024", "text": "#EDEDEF", "muted": "#A1A1A8",
    "button": "#26262B", "mid": "#3A3A42", "accent": "#5B9DFF", "on_accent": "#0B1424", "link": "#8AB8FF",
    "tooltip": "#2C2C32",
}
LIGHT = {
    "window": "#F6F7F9", "base": "#FFFFFF", "alt": "#F0F2F5", "text": "#17181B", "muted": "#5F636B",
    "button": "#F0F2F5", "mid": "#CDD1D9", "accent": "#2F6FE0", "on_accent": "#FFFFFF", "link": "#1F5BC6",
    "tooltip": "#FFFFFF",
}

MODES = [("system", "Theo hệ thống"), ("light", "Sáng"), ("dark", "Tối")]


def system_is_dark(app: QApplication) -> bool:
    try:  # Qt 6.5+
        return app.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except AttributeError:
        return False


def resolve(app: QApplication, mode: str) -> str:
    if mode in ("light", "dark"):
        return mode
    return "dark" if system_is_dark(app) else "light"


def apply_theme(app: QApplication, mode: str) -> str:
    """Áp dụng giao diện, trả về 'light' hoặc 'dark' thực tế đang dùng."""
    actual = resolve(app, mode)
    c = DARK if actual == "dark" else LIGHT
    app.setStyle("Fusion")  # Fusion tô màu giống nhau trên Windows & macOS
    p = QPalette()
    R = QPalette.ColorRole
    for role, key in ((R.Window, "window"), (R.Base, "base"), (R.AlternateBase, "alt"), (R.Button, "button"),
                      (R.ToolTipBase, "tooltip")):
        p.setColor(role, QColor(c[key]))
    for role in (R.WindowText, R.Text, R.ButtonText, R.ToolTipText, R.BrightText):
        p.setColor(role, QColor(c["text"]))
    p.setColor(R.PlaceholderText, QColor(c["muted"]))
    p.setColor(R.Mid, QColor(c["mid"]))
    p.setColor(R.Highlight, QColor(c["accent"]))
    p.setColor(R.HighlightedText, QColor(c["on_accent"]))
    p.setColor(R.Link, QColor(c["link"]))
    disabled = QColor(c["muted"])
    for role in (R.WindowText, R.Text, R.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, role, disabled)
    app.setPalette(p)
    app.setStyleSheet(
        f"QProgressBar{{border:1px solid {c['mid']};border-radius:4px;text-align:center;background:{c['alt']}}}"
        f"QProgressBar::chunk{{background:{c['accent']};border-radius:3px}}"
        f"QToolTip{{color:{c['text']};background:{c['tooltip']};border:1px solid {c['mid']}}}"
    )
    return actual
