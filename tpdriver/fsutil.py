"""Tiện ích tên file/đường dẫn an toàn cho Windows & macOS."""
from __future__ import annotations

import os
import re
import sys
import unicodedata
from pathlib import Path

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def sanitize_name(name: str) -> str:
    """Đổi tên Drive thành tên file hợp lệ trên mọi hệ điều hành."""
    name = unicodedata.normalize("NFC", name or "")
    name = _ILLEGAL.sub("_", name).strip()
    name = name.rstrip(". ")  # Windows không cho tên kết thúc bằng dấu chấm/khoảng trắng
    if not name:
        name = "_"
    stem = name.split(".")[0].upper()
    if stem in _RESERVED:
        name = "_" + name
    # Giới hạn 200 byte để còn chỗ cho " (12).tpdpart.json"
    while len(name.encode("utf-8")) > 200:
        stem, ext = os.path.splitext(name)
        if len(ext) > 20:
            ext = ""
        stem = stem[:-1]
        name = stem + ext
    return name


def split_ext(name: str) -> tuple[str, str]:
    stem, ext = os.path.splitext(name)
    if not stem:  # ".bashrc"
        return name, ""
    return stem, ext


class NameAllocator:
    """Cấp tên không trùng trong 1 thư mục: 'a.jpg', 'a (1).jpg', 'a (2).jpg'...
    So sánh không phân biệt hoa/thường vì Windows & macOS mặc định như vậy."""

    def __init__(self):
        self._used: set[str] = set()

    @staticmethod
    def _key(name: str) -> str:
        return unicodedata.normalize("NFC", name).casefold()

    def allocate(self, name: str) -> str:
        name = sanitize_name(name)
        if self._key(name) not in self._used:
            self._used.add(self._key(name))
            return name
        stem, ext = split_ext(name)
        i = 1
        while True:
            cand = f"{stem} ({i}){ext}"
            if self._key(cand) not in self._used:
                self._used.add(self._key(cand))
                return cand
            i += 1


def fs(p: Path | str) -> str:
    """Đường dẫn dạng chuỗi; trên Windows thêm tiền tố \\\\?\\ để vượt giới hạn 260 ký tự."""
    s = str(p)
    if sys.platform == "win32":
        s = os.path.abspath(s)
        if len(s) > 240 and not s.startswith("\\\\?\\"):
            s = "\\\\?\\UNC\\" + s[2:] if s.startswith("\\\\") else "\\\\?\\" + s
    return s
