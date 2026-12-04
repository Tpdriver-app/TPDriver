"""Khung dưới: hàng đợi tải xuống / tải lên – nút bấm ngay trên từng dòng."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
                               QProgressBar, QPushButton, QStyle, QTableWidget, QTableWidgetItem, QToolButton,
                               QVBoxLayout, QWidget)

from .. import system
from ..drive import human_size
from ..transfers import CANCELLED, DONE, ERROR, PAUSED, PLANNING, QUEUED, RUNNING, TransferManager


def fmt_eta(sec: float | None) -> str:
    if sec is None:
        return ""
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _num(n: int) -> str:
    return f"{n:,}".replace(",", ".")


class TransfersPanel(QWidget):
    COLS = ["", "Tên", "Tiến độ", "Tốc độ", "Trạng thái", ""]
    shutdown_toggled = Signal(bool)
    copy_link_requested = Signal(str)   # job id tải lên đã xong → lấy lại link gửi khách

    def __init__(self, manager: TransferManager, settings, parent=None):
        super().__init__(parent)
        self.manager = manager
        self.settings = settings
        self.rows: dict[str, int] = {}
        self.actions: dict[str, dict[str, QToolButton]] = {}

        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(46)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.cellDoubleClicked.connect(self._show_details)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(2, 220)
        for c in (3, 4):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(5, 150)

        self.lbl_summary = QLabel()
        btn_clear = QPushButton("🧹 Dọn mục đã xong")
        btn_clear.clicked.connect(self.manager.clear_finished)
        btn_cancel_all = QPushButton("⛔ Huỷ tất cả")
        btn_cancel_all.clicked.connect(self._cancel_all)
        self.chk_shutdown = QCheckBox("⏻ Tự tắt máy khi tải xong")
        self.chk_shutdown.setChecked(bool(settings.get("shutdown_when_done")))
        self.chk_shutdown.toggled.connect(self._shutdown_toggled)
        self.lbl_total = QLabel()

        bar = QHBoxLayout()
        title = QLabel("<b>Hàng đợi</b>")
        bar.addWidget(title)
        bar.addWidget(self.lbl_summary)
        bar.addStretch(1)
        bar.addWidget(self.chk_shutdown)
        bar.addWidget(btn_clear)
        bar.addWidget(btn_cancel_all)
        bar2 = QHBoxLayout()
        bar2.addStretch(1)
        bar2.addWidget(self.lbl_total)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 0, 4, 4)
        lay.addLayout(bar)
        lay.addWidget(self.table, 1)
        lay.addLayout(bar2)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(500)

    # ---------- thao tác trên 1 dòng ----------
    def _make_actions(self, job_id: str) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(2, 2, 2, 2)
        h.setSpacing(4)
        h.addStretch(1)
        sp = QStyle.StandardPixmap

        def tb(key, tip, icon, slot):
            b = QToolButton()
            b.setToolTip(tip)
            b.setIcon(self.style().standardIcon(icon))
            b.setAutoRaise(False)
            b.setFixedSize(34, 34)
            b.clicked.connect(slot)
            h.addWidget(b)
            return key, b

        def job():
            return self.manager.get(job_id)

        btns = dict([
            tb("pause", "Tạm dừng (giữ tiến độ)", sp.SP_MediaPause, lambda: job() and self.manager.pause(job())),
            tb("resume", "Tiếp tục / Thử lại file lỗi", sp.SP_MediaPlay, lambda: job() and self.manager.resume(job())),
            tb("open", "Mở thư mục", sp.SP_DirOpenIcon, lambda: job() and system.open_path(job().location())),
            tb("link", "Copy link gửi khách", sp.SP_FileLinkIcon, lambda: self.copy_link_requested.emit(job_id)),
            tb("cancel", "Huỷ ngay", sp.SP_DialogCancelButton, lambda: self._cancel(job_id)),
            tb("remove", "Xoá khỏi danh sách", sp.SP_DialogCloseButton, lambda: job() and self.manager.remove(job())),
        ])
        self.actions[job_id] = btns
        return w

    def _cancel(self, job_id: str):
        j = self.manager.get(job_id)
        if j and QMessageBox.question(self, "Huỷ", f"Huỷ “{j.title}”?\nPhần đang tải dở sẽ bị xoá, "
                                      "file đã tải xong vẫn giữ.") == QMessageBox.StandardButton.Yes:
            self.manager.cancel(j)
            self.refresh()

    def _cancel_all(self):
        if QMessageBox.question(self, "Huỷ tất cả", "Dừng ngay toàn bộ tải xuống/tải lên?") \
                == QMessageBox.StandardButton.Yes:
            self.manager.cancel_all()
            self.refresh()

    def _shutdown_toggled(self, on: bool):
        self.settings.set("shutdown_when_done", on)
        self.shutdown_toggled.emit(on)

    def _show_details(self, row: int, _col: int):
        it = self.table.item(row, 1)
        job = self.manager.get(it.data(Qt.ItemDataRole.UserRole)) if it else None
        if not job:
            return
        text = (f"{job.title}\nNơi lưu: {job.location()}\nTài khoản: {job.account or '—'}\n"
                f"Trạng thái: {job.message}\nFile: {job.files_done}/{job.files_total} (lỗi {job.files_failed})\n\n")
        errs = job.errors[-30:]
        text += "Lỗi / ghi chú gần nhất:\n" + ("\n".join(errs) if errs else "(không có)")
        QMessageBox.information(self, "Chi tiết", text)

    # ---------- cập nhật ----------
    def refresh(self):
        snaps = self.manager.snapshot()
        live_ids = {s["id"] for s in snaps}
        for jid in [k for k in self.rows if k not in live_ids]:
            self.table.removeRow(self.rows.pop(jid))
            self.actions.pop(jid, None)
            self._reindex()
        for s in snaps:
            row = self.rows.get(s["id"])
            if row is None:
                row = self.table.rowCount()
                self.table.insertRow(row)
                self.rows[s["id"]] = row
                for c in (0, 1, 3, 4):
                    self.table.setItem(row, c, QTableWidgetItem())
                bar = QProgressBar()
                bar.setRange(0, 1000)
                bar.setTextVisible(True)
                self.table.setCellWidget(row, 2, bar)
                self.table.setCellWidget(row, 5, self._make_actions(s["id"]))
            self._fill(row, s)
        running = sum(1 for s in snaps if s["state"] in (RUNNING, PLANNING))
        done = sum(1 for s in snaps if s["state"] == DONE)
        self.lbl_summary.setText(f"  {running} đang chạy · {done} xong")
        dl, ul = self.manager.total_speed()
        lim = self.manager.dl_limiter.limit
        mode = self.settings.get("bandwidth_mode")
        bw = "Tự động (chừa băng thông cho app khác)" if mode == "auto" else \
            f"Giới hạn {human_size(lim)}/s" if mode == "limit" and lim else "Không giới hạn"
        self.lbl_total.setText(f"⬇ {human_size(dl)}/s   ⬆ {human_size(ul)}/s   ·   Băng thông: {bw}")

    def _reindex(self):
        new = {}
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 1)
            if it:
                new[it.data(Qt.ItemDataRole.UserRole)] = r
        self.rows = new

    def _fill(self, row: int, s: dict):
        down = s["kind"] == "download"
        self.table.item(row, 0).setText("⬇" if down else "⬆")
        name = self.table.item(row, 1)
        sub = f"{human_size(s['done'])} / {human_size(s['total'])} · {_num(s['files_done'])}/{_num(s['files_total'])} file"
        name.setText(f"{s['title'] or '…'}\n{sub}")
        name.setData(Qt.ItemDataRole.UserRole, s["id"])
        name.setToolTip(f"{s['location']}\n{s.get('account') or ''}")
        bar: QProgressBar = self.table.cellWidget(row, 2)
        pct = (s["done"] / s["total"]) if s["total"] else (1.0 if s["state"] == DONE else 0.0)
        bar.setValue(int(min(1.0, pct) * 1000))
        eta = f" · còn {fmt_eta(s['eta'])}" if s["state"] == RUNNING and s["eta"] else ""
        bar.setFormat(f"{pct * 100:.1f}%{eta}".replace(".", ","))
        self.table.item(row, 3).setText(f"{human_size(s['speed'])}/s" if s["state"] == RUNNING else "")
        st = s["state_label"]
        if s["files_failed"]:
            st += f" · {s['files_failed']} lỗi"
        if s["message"] and s["state"] in (PLANNING, PAUSED, ERROR, QUEUED):
            st += f" – {s['message']}"
        item = self.table.item(row, 4)
        item.setText(st)
        item.setToolTip(st)
        # nút hiện theo trạng thái
        b = self.actions.get(s["id"], {})
        state = s["state"]
        vis = {
            "pause": state in (RUNNING, PLANNING, QUEUED),
            "resume": state in (PAUSED, ERROR) or (state == DONE and s["files_failed"] > 0),
            "open": down and state in (DONE, RUNNING, PAUSED),
            "link": (not down) and state == DONE,
            "cancel": state in (RUNNING, PLANNING, QUEUED, PAUSED, ERROR),
            "remove": state in (DONE, CANCELLED),
        }
        for k, btn in b.items():
            btn.setVisible(vis.get(k, False))
