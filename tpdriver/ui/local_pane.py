"""Khung trái: thư mục trên máy tính (lưới thumbnail / danh sách, có ô tích để chép sang Drive)."""
from __future__ import annotations

import os

from PySide6.QtCore import (QDir, QMimeData, QModelIndex, QObject, QSize, QSortFilterProxyModel, Qt, QThreadPool,
                            QUrl, Signal)
from PySide6.QtGui import QAction, QIcon, QImage, QImageReader, QKeySequence, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QFileDialog, QFileSystemModel,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListView, QMenu, QStackedWidget,
                               QStyle, QToolButton, QTreeView, QVBoxLayout, QWidget)

from .. import system
from .drive_pane import DRIVE_MIME, drive_items_from_mime
from .workers import run_async

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"}


class LocalThumbs(QObject):
    """Đọc thumbnail ảnh trên máy ở thread nền (thu nhỏ ngay khi đọc nên rất nhẹ)."""
    loaded = Signal(str, QImage)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(4)
        self._pending: set[str] = set()
        self._failed: set[str] = set()

    def request(self, path: str) -> None:
        if path in self._pending or path in self._failed:
            return
        self._pending.add(path)

        def job():
            r = QImageReader(path)
            r.setAutoTransform(True)  # xoay đúng chiều theo EXIF
            sz = r.size()
            if sz.isValid():
                r.setScaledSize(sz.scaled(QSize(240, 240), Qt.AspectRatioMode.KeepAspectRatio))
            img = r.read()
            if img.isNull():
                raise ValueError("bad image")
            return img

        def ok(img):
            self._pending.discard(path)
            self.loaded.emit(path, img)

        def fail(_m):
            self._pending.discard(path)
            self._failed.add(path)

        run_async(job, ok, fail, self.pool)


TEMP_SUFFIXES = (".tpdpart", ".tpdpart.json")


class CheckFsModel(QSortFilterProxyModel):
    """Bọc QFileSystemModel: thêm ô tích chọn ở cột Tên, thumbnail cho ảnh, ẩn file tạm đang tải dở."""
    checks_changed = Signal()

    def __init__(self, fs: QFileSystemModel, parent=None):
        super().__init__(parent)
        self.fs = fs
        self.setSourceModel(fs)
        self.checked: set[str] = set()
        self.thumbs = LocalThumbs(self)
        self._icons: dict[str, QIcon] = {}
        self.thumbs.loaded.connect(self._on_thumb)

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:  # noqa: N802
        name = self.fs.fileName(self.fs.index(row, 0, parent))
        return not name.endswith(TEMP_SUFFIXES)

    def sort(self, column, order=Qt.SortOrder.AscendingOrder):
        # để QFileSystemModel tự sắp xếp (thư mục lên trước), proxy giữ nguyên thứ tự
        self.fs.sort(column, order)

    def filePath(self, idx: QModelIndex) -> str:  # noqa: N802
        return self.fs.filePath(self.mapToSource(idx))

    def isDir(self, idx: QModelIndex) -> bool:  # noqa: N802
        return self.fs.isDir(self.mapToSource(idx))

    def index_of(self, path: str) -> QModelIndex:
        return self.mapFromSource(self.fs.index(path))

    def flags(self, idx):
        f = super().flags(idx)
        if idx.isValid() and idx.column() == 0:
            f |= Qt.ItemFlag.ItemIsUserCheckable
        return f

    def data(self, idx, role=Qt.ItemDataRole.DisplayRole):
        if idx.isValid() and idx.column() == 0:
            if role == Qt.ItemDataRole.CheckStateRole:
                return Qt.CheckState.Checked if self.filePath(idx) in self.checked else Qt.CheckState.Unchecked
            if role == Qt.ItemDataRole.DecorationRole:
                path = self.filePath(idx)
                icon = self._icons.get(path)
                if icon is not None:
                    return icon
                if os.path.splitext(path)[1].lower() in IMAGE_EXT:
                    self.thumbs.request(path)
        return super().data(idx, role)

    def setData(self, idx, value, role=Qt.ItemDataRole.EditRole):  # noqa: N802
        if role == Qt.ItemDataRole.CheckStateRole and idx.isValid() and idx.column() == 0:
            on = int(getattr(value, "value", value)) == 2
            self.set_checked(self.filePath(idx), on, idx)
            return True
        return super().setData(idx, value, role)

    def set_checked(self, path: str, on: bool, idx: QModelIndex | None = None) -> None:
        if on:
            self.checked.add(path)
        else:
            self.checked.discard(path)
        if idx is not None:
            self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.CheckStateRole])
        self.checks_changed.emit()

    def clear_checks(self) -> None:
        self.checked.clear()
        self.layoutChanged.emit()
        self.checks_changed.emit()

    def _on_thumb(self, path: str, img) -> None:
        self._icons[path] = QIcon(QPixmap.fromImage(img))
        idx = self.index_of(path)
        if idx.isValid():
            self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])


class _LocalDnd:
    """Nhận mục kéo từ khung Drive → tải về thư mục này (hoặc thư mục được thả lên)."""
    pane: "LocalPane"

    def _setup(self):
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)

    def dragEnterEvent(self, e):  # noqa: N802
        if e.mimeData().hasFormat(DRIVE_MIME):
            e.setDropAction(Qt.DropAction.CopyAction)
            e.accept()
        else:
            e.ignore()

    def dragMoveEvent(self, e):  # noqa: N802
        self.dragEnterEvent(e)

    def dropEvent(self, e):  # noqa: N802
        items = drive_items_from_mime(e.mimeData())
        if not items:
            e.ignore()
            return
        target = self.pane.current_dir()
        idx = self.indexAt(e.position().toPoint())
        if idx.isValid() and self.pane.model.isDir(idx):
            target = self.pane.model.filePath(idx)
        e.setDropAction(Qt.DropAction.CopyAction)
        e.accept()
        self.pane.download_requested.emit(items, target)


class LocalDetails(_LocalDnd, QTreeView):
    def __init__(self, pane):
        super().__init__()
        self.pane = pane
        self._setup()
        self.setRootIsDecorated(False)
        self.setItemsExpandable(False)
        self.setSortingEnabled(True)
        self.setIconSize(QSize(24, 24))
        self.sortByColumn(0, Qt.SortOrder.AscendingOrder)


class LocalGrid(_LocalDnd, QListView):
    """Lưới thumbnail – cùng cỡ ô với khung Drive cho 2 bên gióng nhau."""

    def __init__(self, pane):
        super().__init__()
        self.pane = pane
        self._setup()
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setIconSize(QSize(120, 120))
        self.setGridSize(QSize(146, 170))
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setWordWrap(True)
        self.setUniformItemSizes(True)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)


class LocalPane(QWidget):
    download_requested = Signal(list, str)  # item Drive, thư mục đích
    upload_requested = Signal(list)         # đường dẫn trên máy
    view_toggle_requested = Signal()
    status = Signal(str)

    def __init__(self, start_dir: str, view_mode: str = "grid", parent=None):
        super().__init__(parent)
        os.makedirs(start_dir, exist_ok=True)
        self.fs = QFileSystemModel(self)
        self.fs.setRootPath(QDir.rootPath())
        self.fs.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.AllDirs)
        self.model = CheckFsModel(self.fs, self)
        self.model.checks_changed.connect(self._update_copy_btn)

        self.path_edit = QLineEdit()
        self.path_edit.returnPressed.connect(lambda: self.set_dir(self.path_edit.text()))

        def btn(text, tip, slot, icon=None):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip)
            if icon is not None:
                b.setIcon(self.style().standardIcon(icon))
                b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon if text
                                     else Qt.ToolButtonStyle.ToolButtonIconOnly)
            b.clicked.connect(slot)
            return b

        bar = QHBoxLayout()
        bar.addWidget(btn("Lên", "Thư mục cha (Backspace)", self.go_up, QStyle.StandardPixmap.SP_ArrowUp))
        bar.addWidget(btn("Chọn…", "Chọn thư mục", self.pick_dir, QStyle.StandardPixmap.SP_DirOpenIcon))
        bar.addWidget(btn("", "Mở trong Explorer/Finder", lambda: system.open_path(self.current_dir()),
                          QStyle.StandardPixmap.SP_DirLinkIcon))
        self.btn_view = btn("", "Đổi kiểu xem lưới / danh sách (cả 2 khung)", self.view_toggle_requested.emit,
                            QStyle.StandardPixmap.SP_FileDialogListView)
        bar.addWidget(self.btn_view)
        bar.addStretch(1)
        self.btn_copy = btn("Chép sang Drive →", "Chép các mục đã tích chọn lên thư mục Drive đang mở ở khung phải",
                            self.upload_selected, QStyle.StandardPixmap.SP_ArrowRight)
        self.btn_copy.setStyleSheet("QToolButton{background:palette(highlight);color:palette(highlighted-text);"
                                    "border-radius:5px;padding:5px 10px;font-weight:600}")
        bar.addWidget(self.btn_copy)
        self.chk_all = QCheckBox("Chọn tất cả")
        self.chk_all.clicked.connect(self._toggle_all)

        self.details = LocalDetails(self)
        self.grid = LocalGrid(self)
        for v in (self.details, self.grid):
            v.setModel(self.model)
            v.doubleClicked.connect(self._open_index)
            v.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            v.customContextMenuRequested.connect(self._context_menu)
        hdr = self.details.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in (1, 2, 3):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.details.hideColumn(2)  # cột "Loại"
        self.stack = QStackedWidget()
        self.stack.addWidget(self.grid)
        self.stack.addWidget(self.details)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.addWidget(QLabel("<b>💻 Máy tính</b>"))
        lay.addWidget(self.path_edit)
        lay.addLayout(bar)
        lay.addWidget(self.chk_all)
        lay.addWidget(self.stack, 1)

        def sc(seq, slot):
            a = QAction(self)
            a.setShortcut(QKeySequence(seq))
            a.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            a.triggered.connect(slot)
            self.addAction(a)

        sc(QKeySequence.StandardKey.Copy, self.copy_paths)
        sc(QKeySequence.StandardKey.Paste, self.paste)
        sc("Backspace", self.go_up)
        self.set_view(view_mode)
        self.set_dir(start_dir)

    # ---------- xem ----------
    @property
    def view(self) -> QAbstractItemView:
        return self.stack.currentWidget()

    def set_view(self, mode: str) -> None:
        self.stack.setCurrentWidget(self.details if mode == "list" else self.grid)
        self.btn_view.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_FileDialogListView if mode != "list"
            else QStyle.StandardPixmap.SP_FileDialogContentsView))

    def current_dir(self) -> str:
        return self.model.filePath(self.grid.rootIndex())

    def set_dir(self, path: str):
        if not os.path.isdir(path):
            self.status.emit("Thư mục không tồn tại")
            return
        idx = self.model.index_of(path)
        self.grid.setRootIndex(idx)
        self.details.setRootIndex(idx)
        self.chk_all.setChecked(False)
        self.path_edit.setText(os.path.normpath(path))

    def go_up(self):
        parent = os.path.dirname(os.path.normpath(self.current_dir()))
        if parent and parent != os.path.normpath(self.current_dir()):
            self.set_dir(parent)

    def pick_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Chọn thư mục", self.current_dir())
        if d:
            self.set_dir(d)

    def _open_index(self, idx: QModelIndex):
        path = self.model.filePath(idx)
        if self.model.isDir(idx):
            self.set_dir(path)
        else:
            system.open_path(path)

    # ---------- chọn ----------
    def selected_paths(self) -> list[str]:
        """Mục đã tích; nếu chưa tích mục nào thì lấy mục đang bôi chọn."""
        checked = [p for p in sorted(self.model.checked) if os.path.exists(p)]
        if checked:
            # bỏ mục con nếu thư mục cha của nó cũng được tích (tránh chép 2 lần)
            return [p for p in checked if not any(p != q and p.startswith(q.rstrip("/") + "/") for q in checked)]
        rows = {i.row(): i for i in self.view.selectionModel().selectedIndexes() if i.column() == 0}
        return [self.model.filePath(i) for i in rows.values()]

    def upload_selected(self):
        paths = self.selected_paths()
        if paths:
            self.upload_requested.emit(paths)
            self.model.clear_checks()
            self.chk_all.setChecked(False)
        else:
            self.status.emit("Hãy tích chọn file/thư mục cần chép sang Drive")

    def _toggle_all(self, on: bool):
        root = self.grid.rootIndex()
        for r in range(self.model.rowCount(root)):
            idx = self.model.index(r, 0, root)
            self.model.set_checked(self.model.filePath(idx), on)
        self.model.layoutChanged.emit()

    def _update_copy_btn(self):
        n = len(self.model.checked)
        self.btn_copy.setText(f"Chép sang Drive ({n}) →" if n else "Chép sang Drive →")

    # ---------- clipboard ----------
    def copy_paths(self):
        paths = self.selected_paths()
        if not paths:
            return
        md = QMimeData()
        md.setUrls([QUrl.fromLocalFile(p) for p in paths])
        QApplication.clipboard().setMimeData(md)
        self.status.emit(f"Đã copy {len(paths)} mục – bấm Ctrl+V ở khung Drive để tải lên")

    def paste(self):
        md = QApplication.clipboard().mimeData()
        items = drive_items_from_mime(md)
        if items:
            self.download_requested.emit(items, self.current_dir())
        else:
            self.status.emit("Clipboard không có mục nào từ Google Drive (copy bên khung Drive trước)")

    def _context_menu(self, pos):
        m = QMenu(self)
        if self.selected_paths():
            m.addAction("☁️  Chép sang Drive", self.upload_selected)
            m.addAction("📋  Copy (Ctrl+C)", self.copy_paths)
        m.addAction("📥  Dán để tải về từ Drive (Ctrl+V)", self.paste)
        m.addAction("📂  Mở thư mục này", lambda: system.open_path(self.current_dir()))
        m.exec(self.view.viewport().mapToGlobal(pos))
