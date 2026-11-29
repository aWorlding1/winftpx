# -*- coding: utf-8 -*-
"""Qt dialogs: device editor, prefix manager, runtime settings, history,
error details. All dialogs are plain QDialogs — no ctypes, no Win32."""
from __future__ import annotations

import csv
import datetime
import threading
import uuid
from typing import List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QListWidget,
    QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QLineEdit, QMessageBox,
)

from ..config import DEFAULT_PORT
from ..models import Device
from ..utils import format_size

CONFLICT_CHOICES = [("rename", "重命名（推荐）"),
                    ("overwrite", "覆盖"),
                    ("skip", "跳过")]


def is_valid_ip_prefix(prefix: str) -> bool:
    """e.g. 192.168.101. / 192.168. / 10. — 1-3 numeric octets, trailing dot."""
    if not prefix.endswith("."):
        return False
    parts = prefix[:-1].split(".")
    if not 1 <= len(parts) <= 3:
        return False
    return all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


def show_error_details(parent, title: str, short: str, full: str) -> None:
    """Full error text, copyable. This is the fix for v1's clipped error:
    the queue table only ever showed the first ~20 characters of
    'can only concatenate…' and there was nowhere to see the rest."""
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.resize(560, 320)
    layout = QVBoxLayout(dlg)
    layout.addWidget(QLabel(short or "传输失败"))
    text = QPlainTextEdit(dlg)
    text.setReadOnly(True)
    text.setPlainText(full or short or "")
    layout.addWidget(text)
    row = QHBoxLayout()
    copy_btn = QPushButton("复制完整错误")
    copy_btn.clicked.connect(lambda: _copy(full or short or ""))
    close_btn = QPushButton("关闭")
    close_btn.clicked.connect(dlg.accept)
    row.addWidget(copy_btn)
    row.addStretch()
    row.addWidget(close_btn)
    layout.addLayout(row)
    dlg.exec()


def _copy(text: str) -> None:
    QApplication.clipboard().setText(text)


class ClickableLabel(QLabel):
    """A label that emits ``clicked`` (v5 M5: '加载失败，点我重试')."""
    clicked = Signal()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class DeviceDialog(QDialog):
    def __init__(self, parent, device: Optional[Device], presets: List[str]):
        super().__init__(parent)
        self.setWindowTitle("编辑设备" if device else "添加设备")
        self.device = device
        self.presets = list(presets)
        # Default so build_device() never misses result_prefix, even if
        # _on_save is bypassed (v2 only set it inside _on_save).
        self.result_prefix = device.prefix if device else (
            presets[0] if presets else "192.168.101.")
        layout = QFormLayout(self)
        self.name_edit = QLineEdit(device.name if device else "")
        self.name_edit.setPlaceholderText("可选，留空自动识别")
        layout.addRow("设备名称：", self.name_edit)
        self.prefix_combo = QComboBox()
        self.prefix_combo.setEditable(True)
        self.prefix_combo.addItems(self.presets)
        self.prefix_combo.setCurrentText(self.result_prefix)
        layout.addRow("IP 前缀：", self.prefix_combo)
        self.suffix_edit = QLineEdit(device.host_suffix if device else "")
        self.suffix_edit.setPlaceholderText("0–255，例如 10")
        layout.addRow("IP 最后一段：", self.suffix_edit)
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(device.port if device else DEFAULT_PORT)
        layout.addRow("端口：", self.port_spin)
        # v5 M1: FTP account login. Empty username = anonymous login
        # (the old behaviour). The password is masked and never logged;
        # the fields are read with getattr so the dialog also works
        # before the core Device gains the fields.
        self.username_edit = QLineEdit(
            getattr(device, "username", "") or "" if device else "")
        self.username_edit.setPlaceholderText("留空为匿名登录")
        layout.addRow("用户名：", self.username_edit)
        self.password_edit = QLineEdit(
            getattr(device, "password", "") or "" if device else "")
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setPlaceholderText("留空为无密码")
        layout.addRow("密码：", self.password_edit)
        self.enabled_check = QCheckBox("启用此设备")
        self.enabled_check.setChecked(device.enabled if device else True)
        layout.addRow(self.enabled_check)
        buttons = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self._on_save)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def _on_save(self):
        prefix = self.prefix_combo.currentText().strip()
        suffix = self.suffix_edit.text().strip()
        if not prefix:
            QMessageBox.warning(self, "输入错误", "IP 前缀不能为空。")
            return
        if not is_valid_ip_prefix(prefix):
            QMessageBox.warning(
                self, "输入错误",
                "IP 前缀格式不对，应为 1–3 段数字加末尾的点，例如 192.168.101.。")
            return
        if not suffix.isdigit() or not (0 <= int(suffix) <= 255):
            QMessageBox.warning(self, "输入错误", "IP 最后一段必须是 0–255 的数字。")
            return
        self.result_prefix = prefix
        self.accept()

    def build_device(self) -> Device:
        if self.device:
            d = self.device
            d.name = self.name_edit.text().strip()
            d.prefix = self.result_prefix
            d.host_suffix = self.suffix_edit.text().strip()
            d.port = self.port_spin.value()
            d.enabled = self.enabled_check.isChecked()
            # v5 M1: setattr, not kwargs — Device has no such fields
            # until the core v5 work lands; the in-memory device still
            # carries the credentials for the FTP layer to use.
            # (Persisting them needs the core config.py update.)
            setattr(d, "username", self.username_edit.text().strip())
            setattr(d, "password", self.password_edit.text())
            return d
        d = Device(
            id="device_" + uuid.uuid4().hex[:10],
            host_suffix=self.suffix_edit.text().strip(),
            name=self.name_edit.text().strip(),
            prefix=self.result_prefix,
            port=self.port_spin.value(),
            enabled=self.enabled_check.isChecked())
        setattr(d, "username", self.username_edit.text().strip())
        setattr(d, "password", self.password_edit.text())
        return d


class LanScanDialog(QDialog):
    """Scan the local /24 for FTP servers (v4, reworked in v5).

    v5 U3: the dialog does NOT auto-scan on open — there is a
    "开始扫描" button, so the user can edit the prefix first; an
    invalid prefix only warns and can be fixed and retried. After a
    finished scan the prefix can be changed and the scan re-run.
    v5 M4: the real ``on_progress`` callback is wired directly (the
    v4 inspect probe is gone); only a core that predates it falls
    back to a busy bar, and that path is marked legacy.
    The scan runs in a worker thread; results arrive through Qt
    signals, so the parent's on_found / on_finished callbacks always
    run on the GUI thread. Cancel sets the stop event; the dialog
    closes itself once the worker reports back (the worker holds a
    bound method on this dialog, so it must not be destroyed
    mid-scan — closeEvent defers the close until the scan ends).
    """
    found = Signal(object)
    progressed = Signal(int, int)
    scan_finished = Signal(int, bool)

    def __init__(self, parent, default_prefix: str, scan_fn,
                 on_found, on_finished):
        super().__init__(parent)
        self.setWindowTitle("扫描局域网 FTP")
        self.resize(440, 380)
        self._scan_fn = scan_fn
        self._on_found = on_found
        self._on_finished = on_finished
        self._prefix = default_prefix
        self._stop = threading.Event()
        self._found_count = 0
        self._scanned = 0
        self._total = 255
        self._cancelled = False
        self._done = False
        self._error = ""
        self._legacy_progress = False

        layout = QVBoxLayout(self)
        form = QHBoxLayout()
        form.addWidget(QLabel("网段前缀："))
        self.prefix_edit = QLineEdit(default_prefix)
        self.prefix_edit.setPlaceholderText("例如 192.168.101.")
        form.addWidget(self.prefix_edit, 1)
        layout.addLayout(form)
        self.progress = QProgressBar()
        self.progress.setRange(0, 255)
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        self.status_label = QLabel("修改网段前缀后，点“开始扫描”。")
        layout.addWidget(self.status_label)
        layout.addWidget(QLabel("已发现的设备："))
        self.found_list = QListWidget()
        layout.addWidget(self.found_list, 1)
        row = QHBoxLayout()
        self.start_btn = QPushButton("开始扫描")
        self.start_btn.clicked.connect(self.start)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self._cancel)
        self.close_btn = QPushButton("关闭")
        self.close_btn.clicked.connect(self.accept)
        row.addStretch()
        row.addWidget(self.start_btn)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.close_btn)
        layout.addLayout(row)
        self.found.connect(self._handle_found)
        self.progressed.connect(self._handle_progress)
        self.scan_finished.connect(self._handle_finished)

    def start(self):
        if self._done:
            # Re-scan after a finished scan: reset all state first.
            self._reset_for_rescan()
        elif self._stop.is_set():
            return  # already stopping
        prefix = self.prefix_edit.text().strip() or self._prefix
        # A /24 scan needs exactly 3 octets; anything else would
        # probe nonsense hostnames. Invalid: warn and let the user
        # fix the prefix and press 开始扫描 again (v5 U3).
        if not is_valid_ip_prefix(prefix) or prefix.count(".") != 3:
            QMessageBox.warning(
                self, "网段前缀不对",
                "网段前缀应为 3 段数字加末尾的点，例如 192.168.101.。\n"
                "请改好前缀后再点“开始扫描”。")
            return
        self._prefix = prefix
        self.prefix_edit.setEnabled(False)
        self.start_btn.setEnabled(False)
        self._update_status()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        kwargs = dict(prefix=self._prefix, ports=(2121, 21), timeout=0.5,
                      max_workers=64, on_found=self._emit_found,
                      on_progress=self._emit_progress,
                      stop_event=self._stop)
        try:
            results = self._scan_fn(**kwargs)
            count = len(results) if results is not None else self._found_count
        except TypeError as exc:
            # Legacy core predating the v5 on_progress contract:
            # retry without it (progress bar stays busy, final count
            # is still reported). Any other TypeError is a real bug.
            if "on_progress" not in str(exc):
                self._error = str(exc)
                count = self._found_count
            else:
                self._legacy_progress = True
                self.progressed.emit(-1, 255)
                kwargs.pop("on_progress", None)
                try:
                    results = self._scan_fn(**kwargs)
                    count = len(results) if results is not None \
                        else self._found_count
                except Exception as exc2:
                    self._error = str(exc2)
                    count = self._found_count
        except Exception as exc:
            self._error = str(exc)
            count = self._found_count
        # P1-1: the dialog may already be gone if the main window
        # closed mid-scan — never let the final emit raise in the
        # worker thread.
        try:
            self.scan_finished.emit(count, self._cancelled)
        except RuntimeError:
            pass

    def stop_scan(self):
        """Public stop (v5 P1-1): the main window calls this on close
        so the worker finishes before the dialog is destroyed."""
        self._cancel()

    def _emit_found(self, server):
        self.found.emit(server)

    def _emit_progress(self, scanned: int, total: int):
        self.progressed.emit(int(scanned), int(total))

    def _handle_found(self, server):
        self._found_count += 1
        host = getattr(server, "host", "")
        port = getattr(server, "port", "")
        banner = getattr(server, "banner", "") or ""
        label = f"{host}:{port}" + (f" — {banner}" if banner else "")
        self.found_list.addItem(label)
        self._update_status()
        self._on_found(server, self._prefix)

    def _handle_progress(self, scanned: int, total: int):
        if scanned < 0:
            # Legacy core without on_progress: busy bar.
            self.progress.setRange(0, 0)
            self._update_status()
            return
        self._scanned = max(0, scanned)
        self._total = max(1, total)
        self.progress.setRange(0, self._total)
        self.progress.setValue(min(self._scanned, self._total))
        self._update_status()

    def _update_status(self):
        if self._done:
            self.status_label.setText(
                f"已扫 {self._total}/{self._total} · 已发现 {self._found_count} 台")
        elif self._scanned:
            self.status_label.setText(
                f"已扫 {self._scanned}/{self._total} · 已发现 {self._found_count} 台")
        else:
            self.status_label.setText(
                f"正在扫描 {self._prefix} · 已发现 {self._found_count} 台")

    def _handle_finished(self, count: int, cancelled: bool):
        self._done = True
        self.progress.setRange(0, self._total)
        self.progress.setValue(self._total)
        self.cancel_btn.setEnabled(False)
        self.close_btn.setEnabled(True)
        # Allow changing the prefix and scanning again without
        # reopening the dialog (Tk parity, v5 U3).
        self.prefix_edit.setEnabled(True)
        self.start_btn.setEnabled(True)
        self.start_btn.setText("再次扫描")
        if self._error:
            self.status_label.setText(f"扫描失败：{self._error}")
        else:
            self._update_status()
        self._on_finished(count, cancelled)
        if cancelled:
            self.accept()

    def _reset_for_rescan(self):
        self._stop.clear()
        self._found_count = 0
        self._scanned = 0
        self._total = 255
        self._cancelled = False
        self._done = False
        self._error = ""
        self._legacy_progress = False
        self.found_list.clear()
        self.progress.setRange(0, 255)
        self.progress.setValue(0)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setText("取消")
        self.close_btn.setEnabled(False)
        self.status_label.setText("修改网段前缀后，点“开始扫描”。")

    def _cancel(self):
        if self._done:
            return
        self._cancelled = True
        self._stop.set()
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setText("正在停止…")
        self.status_label.setText("正在停止扫描…")

    def closeEvent(self, event):
        if not self._done:
            self._cancel()
            event.ignore()
            return
        super().closeEvent(event)


class PrefixDialog(QDialog):
    def __init__(self, parent, presets: List[str]):
        super().__init__(parent)
        self.setWindowTitle("管理 IP 前缀套餐")
        self.resize(380, 320)
        self.presets = list(presets)
        layout = QVBoxLayout(self)
        self.list_widget = QListWidget()
        self.list_widget.addItems(self.presets)
        layout.addWidget(self.list_widget)
        row = QHBoxLayout()
        self.entry = QLineEdit()
        self.entry.setPlaceholderText("例如 192.168.1.")
        add_btn = QPushButton("添加")
        add_btn.clicked.connect(self._add)
        remove_btn = QPushButton("删除选中")
        remove_btn.clicked.connect(self._remove)
        row.addWidget(self.entry)
        row.addWidget(add_btn)
        row.addWidget(remove_btn)
        layout.addLayout(row)
        # Ok|Cancel: changes apply only on Accepted (v2 used Close and
        # the caller applied the list unconditionally).
        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _add(self):
        prefix = self.entry.text().strip()
        if not prefix:
            return
        if not is_valid_ip_prefix(prefix):
            QMessageBox.warning(
                self, "格式不对",
                "IP 前缀应为 1–3 段数字加末尾的点，例如 192.168.1.。")
            return
        if prefix not in self.presets:
            self.presets.append(prefix)
            self.list_widget.addItem(prefix)
            self.entry.clear()

    def _remove(self):
        row = self.list_widget.currentRow()
        if row < 0:
            return
        if len(self.presets) <= 1:
            QMessageBox.warning(self, "不能删除", "至少要保留一个前缀套餐。")
            return
        self.presets.pop(row)
        self.list_widget.takeItem(row)


class RuntimeSettingsDialog(QDialog):
    def __init__(self, parent, runtime: dict, reduce_motion: bool = False,
                 conflict_policy: str = "rename", speed_limit_kbps: int = 0,
                 retry_download_attempts: int = 3,
                 retry_upload_attempts: int = 2,
                 retry_backoff_seconds: float = 0.5,
                 follow_system_theme: bool = False):
        super().__init__(parent)
        self.setWindowTitle("运行性能设置")
        layout = QFormLayout(self)
        layout.addRow(QLabel("高级参数适用于稳定的局域网环境；建议先保留默认值。"))
        self.parallel_spin = QSpinBox(); self.parallel_spin.setRange(1, 8)
        self.parallel_spin.setValue(runtime["max_parallel_transfers"])
        layout.addRow("最大并行传输 (1–8)：", self.parallel_spin)
        self.interval_spin = QSpinBox(); self.interval_spin.setRange(60, 1000)
        self.interval_spin.setValue(runtime["progress_ui_interval_ms"])
        layout.addRow("界面刷新间隔毫秒 (60–1000)：", self.interval_spin)
        self.flush_spin = QSpinBox(); self.flush_spin.setRange(100, 5000)
        self.flush_spin.setValue(runtime["history_flush_delay_ms"])
        layout.addRow("历史批量保存毫秒 (100–5000)：", self.flush_spin)
        self.ttl_spin = QSpinBox(); self.ttl_spin.setRange(1, 120)
        self.ttl_spin.setValue(int(runtime["connection_health_ttl_seconds"]))
        layout.addRow("连接健康 TTL 秒 (1–120)：", self.ttl_spin)
        self.conflict_combo = QComboBox()
        for value, label in CONFLICT_CHOICES:
            self.conflict_combo.addItem(label, value)
        index = self.conflict_combo.findData(conflict_policy)
        self.conflict_combo.setCurrentIndex(index if index >= 0 else 0)
        layout.addRow("同名文件冲突：", self.conflict_combo)
        # v5 M10: global speed limit, 0 = unlimited.
        self.speed_spin = QSpinBox()
        self.speed_spin.setRange(0, 102400)
        self.speed_spin.setValue(max(0, int(speed_limit_kbps or 0)))
        self.speed_spin.setSuffix(" KB/s")
        layout.addRow("限速 (0 = 不限)：", self.speed_spin)
        # v5 S7: retry policy, aligned with the core config model —
        # TOTAL attempts (1 = no retry), split by direction, plus the
        # base backoff. The engine picks them up via
        # set_retry_settings() once the core v5 work lands; until
        # then the values are only persisted in settings.
        self.retry_dl_spin = QSpinBox(); self.retry_dl_spin.setRange(1, 5)
        self.retry_dl_spin.setValue(
            max(1, min(5, int(retry_download_attempts or 3))))
        layout.addRow("下载总尝试次数 (1 = 不重试)：", self.retry_dl_spin)
        self.retry_ul_spin = QSpinBox(); self.retry_ul_spin.setRange(1, 5)
        self.retry_ul_spin.setValue(
            max(1, min(5, int(retry_upload_attempts or 2))))
        layout.addRow("上传总尝试次数 (1 = 不重试)：", self.retry_ul_spin)
        self.backoff_spin = QDoubleSpinBox()
        self.backoff_spin.setRange(0.0, 10.0)
        self.backoff_spin.setSingleStep(0.5)
        self.backoff_spin.setValue(max(0.0, float(retry_backoff_seconds or 0.0)))
        self.backoff_spin.setSuffix(" 秒")
        layout.addRow("重试退避间隔 (0–10 秒)：", self.backoff_spin)
        self.reduce_check = QCheckBox("减少动态效果")
        self.reduce_check.setChecked(bool(reduce_motion))
        layout.addRow(self.reduce_check)
        # v5 S10: follow the OS light/dark setting when available.
        self.follow_theme_check = QCheckBox("跟随系统主题")
        self.follow_theme_check.setChecked(bool(follow_system_theme))
        layout.addRow(self.follow_theme_check)
        buttons = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def values(self) -> dict:
        return {
            "max_parallel_transfers": self.parallel_spin.value(),
            "progress_ui_interval_ms": self.interval_spin.value(),
            "history_flush_delay_ms": self.flush_spin.value(),
            "connection_health_ttl_seconds": float(self.ttl_spin.value()),
        }

    def reduce_motion(self) -> bool:
        return self.reduce_check.isChecked()

    def conflict_policy(self) -> str:
        value = self.conflict_combo.currentData()
        return value if value in ("rename", "overwrite", "skip") else "rename"

    def speed_limit_kbps(self) -> int:
        return int(self.speed_spin.value())

    def retry_download_attempts(self) -> int:
        return int(self.retry_dl_spin.value())

    def retry_upload_attempts(self) -> int:
        return int(self.retry_ul_spin.value())

    def retry_backoff_seconds(self) -> float:
        return float(self.backoff_spin.value())

    def follow_system_theme(self) -> bool:
        return bool(self.follow_theme_check.isChecked())


class HistoryDialog(QDialog):
    def __init__(self, parent, title: str, records, on_clear):
        super().__init__(parent)
        self.setWindowTitle("传输历史记录")
        self.resize(900, 500)
        self._records = list(records)
        self._on_clear = on_clear
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(title))
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["时间", "方向", "设备", "文件名", "大小", "状态", "错误信息"])
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        for rec in self._records:
            dt = datetime.datetime.fromtimestamp(rec.timestamp).strftime("%Y-%m-%d %H:%M:%S")
            row = self.table.rowCount()
            self.table.insertRow(row)
            vals = [dt, "上传" if rec.direction == "upload" else "下载",
                    rec.device_name, rec.file_name, format_size(rec.size),
                    rec.status, rec.error]
            for col, val in enumerate(vals):
                item = QTableWidgetItem(str(val))
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                if col == 6:
                    item.setToolTip(rec.error)  # full text, never clipped
                self.table.setItem(row, col, item)
        layout.addWidget(self.table)
        row = QHBoxLayout()
        clear_btn = QPushButton("清空历史")
        clear_btn.clicked.connect(self._clear)
        export_btn = QPushButton("导出 CSV")
        export_btn.clicked.connect(self._export)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        row.addWidget(clear_btn); row.addWidget(export_btn)
        row.addStretch(); row.addWidget(close_btn)
        layout.addLayout(row)

    def _clear(self):
        if QMessageBox.question(self, "清空历史", "确定要清空所有传输历史记录吗？") \
                == QMessageBox.Yes:
            self._on_clear()
            self._records = []  # v2 forgot this: export after clear re-exported deleted records
            self.table.setRowCount(0)

    def _export(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "导出历史记录",
            f"transfer_history_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
            "CSV 文件 (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(["时间", "方向", "设备", "文件名", "大小", "状态", "错误信息"])
                for rec in self._records:
                    dt = datetime.datetime.fromtimestamp(rec.timestamp).strftime("%Y-%m-%d %H:%M:%S")
                    writer.writerow([dt, "上传" if rec.direction == "upload" else "下载",
                                     rec.device_name, rec.file_name,
                                     format_size(rec.size), rec.status, rec.error])
            QMessageBox.information(self, "导出成功", f"已导出到：{path}")
        except Exception as exc:
            QMessageBox.critical(self, "导出失败", str(exc))
