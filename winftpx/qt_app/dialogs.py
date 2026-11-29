# -*- coding: utf-8 -*-
"""Qt dialogs: device editor, prefix manager, runtime settings, history,
error details, batch rename, remote move, trash, remote search.
All dialogs are plain QDialogs — no ctypes, no Win32."""
from __future__ import annotations

import csv
import datetime
import threading
import uuid
from dataclasses import replace as _dc_replace
from pathlib import Path
from typing import Callable, List, Optional

from PySide6.QtCore import Qt, QSettings, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem,
    QPlainTextEdit, QProgressBar, QPushButton, QSpinBox,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
    QLineEdit, QMessageBox,
)

from ..config import DEFAULT_PORT
from ..models import Device
from ..utils import format_size, rename_with_rule
CONFLICT_CHOICES = [("rename", "重命名（推荐）"),
                    ("overwrite", "覆盖"),
                    ("skip", "跳过"),
                    # v7 B-M6: only overwrite when the local file is
                    # newer (mtime compare). The core falls back to
                    # rename — with a notice — when the remote mtime
                    # cannot be read; the UI shows that fallback in
                    # the queue row (skip_reason "已是最新" / rename).
                    ("newer", "仅更新较新（较新的才覆盖）")]


def is_valid_ip_prefix(prefix: str) -> bool:
    """e.g. 192.168.101. / 192.168. / 10. — 1-3 numeric octets, trailing dot."""
    if not prefix.endswith("."):
        return False
    parts = prefix[:-1].split(".")
    if not 1 <= len(parts) <= 3:
        return False
    return all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


def probe_ftp_ports(host: str, ports=(2121, 21), timeout: float = 2.0):
    """v8 B-M7: try each port in order; return (port, details) where
    port is the first that answers with a 220 greeting, or None when
    none does. Prefers the core's lan_scan.probe_ftp_port when it
    has landed; otherwise a plain socket connect + greeting read.
    details lists every port tried and what it said, for the dialog.
    """
    import socket as _socket
    details = []
    probe_fn = None
    try:
        from ..lan_scan import probe_ftp_port as _core_probe
        probe_fn = _core_probe
    except Exception:
        probe_fn = None
    for port in ports:
        try:
            port = int(port)
        except (TypeError, ValueError):
            continue
        if probe_fn is not None:
            try:
                ok, msg = probe_fn(host, port, timeout=timeout)
            except TypeError:
                ok, msg = probe_fn(host, port)
            except Exception as exc:
                ok, msg = False, str(exc)
            details.append(f"{port}：{msg or ('220' if ok else '无响应')}")
            if ok:
                return port, details
            continue
        try:
            with _socket.create_connection((host, port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                greeting = sock.recv(256).decode("utf-8", "replace").strip()
            if greeting.startswith("220"):
                details.append(f"{port}：{greeting}")
                return port, details
            details.append(f"{port}：{greeting or '无 220 问候'}")
        except Exception as exc:
            details.append(f"{port}：{exc}")
    return None, details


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
    # v8 B-M7: the port probe runs in a worker thread and reports
    # back here (port, or -1 when nothing answered).
    probe_finished = Signal(int, str)

    def __init__(self, parent, device: Optional[Device], presets: List[str]):
        super().__init__(parent)
        self.setWindowTitle("编辑设备" if device else "添加设备")
        self.device = device
        self.presets = list(presets)
        self.probe_finished.connect(self._on_probe_finished)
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
        self.suffix_edit.setPlaceholderText("1–255，例如 10")
        layout.addRow("IP 最后一段：", self.suffix_edit)
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(device.port if device else DEFAULT_PORT)
        layout.addRow("端口：", self.port_spin)
        # v8 B-M7: probe which port answers (2121, then 21) so the
        # user does not have to guess. Runs in a worker thread —
        # the dialog never blocks on a dead host.
        probe_row = QHBoxLayout()
        self.probe_btn = QPushButton("探测端口")
        self.probe_btn.clicked.connect(self._on_probe_ports)
        probe_row.addWidget(self.probe_btn)
        self.probe_label = QLabel("")
        self.probe_label.setWordWrap(True)
        probe_row.addWidget(self.probe_label, 1)
        layout.addRow(probe_row)
        # v7 integration (S2, Qt side; Tk already had it): per-device
        # speed limit, 0 = follow the global limit. Read with
        # getattr like the other v6/v7 fields so the dialog also
        # works before the core Device gains the field.
        self.speed_spin = QSpinBox()
        self.speed_spin.setRange(0, 102400)
        self.speed_spin.setValue(max(0, int(
            getattr(device, "speed_limit_kbps", 0) or 0)) if device else 0)
        self.speed_spin.setSuffix(" KB/s")
        layout.addRow("本设备限速 (0 = 跟随全局)：", self.speed_spin)
        # v6 S3: group / pin / note. Read with getattr so the dialog
        # also works before the core Device gains the fields; the
        # values are persisted once the core config.py writes them.
        self.group_edit = QLineEdit(
            getattr(device, "group", "") or "" if device else "")
        self.group_edit.setPlaceholderText("可选，例如 主力机")
        layout.addRow("分组：", self.group_edit)
        self.note_edit = QLineEdit(
            getattr(device, "note", "") or "" if device else "")
        self.note_edit.setPlaceholderText("可选，备注用途")
        layout.addRow("备注：", self.note_edit)
        self.pinned_check = QCheckBox("置顶此设备")
        self.pinned_check.setChecked(
            bool(getattr(device, "pinned", False)) if device else False)
        layout.addRow(self.pinned_check)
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

    def _on_probe_ports(self):
        """v8 B-M7: try 2121 then 21 on the entered IP, in a worker
        thread; the first port that answers with 220 wins."""
        prefix = self.prefix_combo.currentText().strip()
        suffix = self.suffix_edit.text().strip()
        if not prefix or not suffix.isdigit():
            self.probe_label.setText("请先填好 IP 前缀和最后一段。")
            return
        host = prefix + suffix
        self.probe_btn.setEnabled(False)
        self.probe_label.setText("正在探测 2121、21……")

        def _run():
            try:
                port, details = probe_ftp_ports(host, ports=(2121, 21))
            except Exception as exc:
                port, details = None, [str(exc)]
            try:
                self.probe_finished.emit(
                    int(port) if port else -1, "；".join(details))
            except RuntimeError:
                pass  # dialog already gone

        threading.Thread(target=_run, daemon=True).start()

    def _on_probe_finished(self, port: int, details: str):
        self.probe_btn.setEnabled(True)
        if port and port > 0:
            self.port_spin.setValue(port)
            self.probe_label.setText(f"端口 {port} 可用，已填入。")
        else:
            self.probe_label.setText(f"两个端口都不通：{details}")

    def _validate_values(self) -> Optional[str]:
        """Validate the entered values by trial-constructing a Device
        (v6 P1-6: suffix 0 and bad prefixes used to fail silently —
        new devices raised in build_device with no message, edits
        bypassed __post_init__ entirely). Returns an error string,
        or None when the values build a legal Device."""
        prefix = self.prefix_combo.currentText().strip()
        suffix = self.suffix_edit.text().strip()
        if not prefix:
            return "IP 前缀不能为空。"
        if not is_valid_ip_prefix(prefix):
            return "IP 前缀格式不对，应为 1–3 段数字加末尾的点，例如 192.168.101.。"
        if not suffix.isdigit() or not (1 <= int(suffix) <= 255):
            return "IP 最后一段必须是 1–255 的数字（0 是网络地址，不能用）。"
        try:
            if self.device is not None:
                _dc_replace(self.device, prefix=prefix,
                            host_suffix=suffix,
                            port=self.port_spin.value())
            else:
                Device(id="device_validate",
                       host_suffix=suffix, prefix=prefix,
                       port=self.port_spin.value())
        except ValueError as exc:
            return str(exc)
        return None

    def _on_save(self):
        error = self._validate_values()
        if error:
            QMessageBox.warning(self, "输入错误", error)
            return
        self.result_prefix = self.prefix_combo.currentText().strip()
        self.accept()

    def build_device(self) -> Device:
        # _on_save already validated, so this cannot raise for values
        # the dialog accepted; the try/except is a last line of
        # defence (e.g. a caller that bypasses _on_save).
        try:
            if self.device:
                d = self.device
                validated = _dc_replace(
                    d, name=self.name_edit.text().strip(),
                    prefix=self.result_prefix,
                    host_suffix=self.suffix_edit.text().strip(),
                    port=self.port_spin.value(),
                    enabled=self.enabled_check.isChecked())
                d.name = validated.name
                d.prefix = validated.prefix
                d.host_suffix = validated.host_suffix
                d.port = validated.port
                d.enabled = validated.enabled
                setattr(d, "username", self.username_edit.text().strip())
                setattr(d, "password", self.password_edit.text())
                setattr(d, "group", self.group_edit.text().strip())
                setattr(d, "note", self.note_edit.text().strip())
                setattr(d, "pinned", bool(self.pinned_check.isChecked()))
                setattr(d, "speed_limit_kbps", int(self.speed_spin.value()))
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
            setattr(d, "group", self.group_edit.text().strip())
            setattr(d, "note", self.note_edit.text().strip())
            setattr(d, "pinned", bool(self.pinned_check.isChecked()))
            setattr(d, "speed_limit_kbps", int(self.speed_spin.value()))
            return d
        except ValueError as exc:
            raise ValueError(str(exc)) from None


class LanScanDialog(QDialog):
    """Scan the local /24 for FTP servers (v4, reworked in v5).

    v5 U3: the dialog does NOT auto-scan on open — there is a
    "开始扫描" button, so the user can edit the prefix first; an
    invalid prefix only warns and can be fixed and retried. After a
    finished scan the prefix can be changed and the scan re-run.
    The real ``on_progress`` callback is wired directly; the core
    has provided it since v5.
    The scan runs in a worker thread; results arrive through Qt
    signals, so the parent's on_found / on_finished callbacks always
    run on the GUI thread. Cancel sets the stop event; the dialog
    closes itself once the worker reports back (the worker holds a
    bound method on this dialog, so it must not be destroyed
    mid-scan — closeEvent defers the close until the scan ends).

    v7 C-S5/C-S6: the remembered prefixes are a checklist — every
    checked one is scanned in the same run, one after another —
    and the port list is editable (default 2121, 21) and remembered.
    """
    found = Signal(object, str)
    progressed = Signal(int, int)
    scan_finished = Signal(int, bool)

    def __init__(self, parent, default_prefix: str, scan_fn,
                 on_found, on_finished, recent_prefixes=None,
                 default_ports=None, known_keys=None):
        super().__init__(parent)
        self.setWindowTitle("扫描局域网 FTP")
        self.resize(440, 460)
        self._scan_fn = scan_fn
        self._on_found = on_found
        self._on_finished = on_finished
        self._prefix = default_prefix
        # v8 B-M5/S7: (host, port) pairs already in the device list
        # before this scan — found servers NOT in the set are marked
        # "新发现", known ones "已在列表中".
        self._known_keys = {(str(h), int(p)) for h, p in (known_keys or [])}
        self._stop = threading.Event()
        self._found_count = 0
        self._scanned = 0
        self._total = 255
        self._cancelled = False
        self._done = False
        self._error = ""
        # v7 C-S5: the prefixes this run will scan (primary first).
        self._scan_prefixes = [default_prefix]
        self._current_prefix = default_prefix
        # v7 C-S6: remembered port list ("2121, 21").
        self._settings = QSettings("WinFTPx", "WinFTPx")
        if default_ports:
            ports_text = ", ".join(str(p) for p in default_ports)
        else:
            try:
                ports_text = str(
                    self._settings.value("scanPorts", "2121, 21") or "2121, 21")
            except Exception:
                ports_text = "2121, 21"

        layout = QVBoxLayout(self)
        form = QHBoxLayout()
        form.addWidget(QLabel("网段前缀："))
        self.prefix_edit = QLineEdit(default_prefix)
        self.prefix_edit.setPlaceholderText("例如 192.168.101.")
        form.addWidget(self.prefix_edit, 1)
        layout.addLayout(form)
        # v7 C-S6: custom port list, remembered between runs.
        ports_row = QHBoxLayout()
        ports_row.addWidget(QLabel("端口："))
        self.ports_edit = QLineEdit(ports_text)
        self.ports_edit.setPlaceholderText("例如 2121, 21")
        ports_row.addWidget(self.ports_edit, 1)
        layout.addLayout(ports_row)
        # v7 C-S5: remembered prefixes as a checklist — every checked
        # one is scanned in the same run, after the primary prefix.
        # (v6's "最近用过" combo is replaced by this: one control
        # instead of two that fought over the same prefix.)
        recent = []
        for p in (recent_prefixes or []):
            if p and p not in recent:
                recent.append(p)
        self.prefix_list = QListWidget()
        if recent:
            layout.addWidget(QLabel("记住的网段（勾选后一趟全扫）："))
            for p in recent:
                item = QListWidgetItem(p)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(
                    Qt.Checked if p == default_prefix else Qt.Unchecked)
                self.prefix_list.addItem(item)
            layout.addWidget(self.prefix_list)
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

    def scanned_prefixes(self) -> List[str]:
        """The prefixes the last (or current) run scans."""
        return list(self._scan_prefixes)

    def _checked_prefixes(self) -> List[str]:
        checked = []
        for row in range(self.prefix_list.count()):
            item = self.prefix_list.item(row)
            if item.checkState() == Qt.Checked and item.text():
                checked.append(item.text())
        return checked

    @staticmethod
    def _parse_ports(text: str) -> Optional[List[int]]:
        ports = []
        for part in str(text or "").replace("，", ",").split(","):
            part = part.strip()
            if not part:
                continue
            try:
                port = int(part)
            except ValueError:
                return None
            if not 1 <= port <= 65535 or port in ports:
                return None
            ports.append(port)
        return ports or None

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
        ports = self._parse_ports(self.ports_edit.text())
        if not ports:
            QMessageBox.warning(
                self, "端口不对",
                "端口应为 1–65535 的数字，用逗号分隔，例如 2121, 21。")
            return
        self._prefix = prefix
        # v7 C-S5: primary prefix first, then every checked
        # remembered prefix (deduped) — one run, one progress bar.
        prefixes = [prefix]
        for p in self._checked_prefixes():
            if p not in prefixes:
                prefixes.append(p)
        self._scan_prefixes = prefixes
        self._scan_ports = ports
        self._total = 255 * len(prefixes)
        try:
            self._settings.setValue(
                "scanPorts", ", ".join(str(p) for p in ports))
        except Exception:
            pass
        self.prefix_edit.setEnabled(False)
        self.ports_edit.setEnabled(False)
        self.prefix_list.setEnabled(False)
        self.start_btn.setEnabled(False)
        self._update_status()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        total = 255 * len(self._scan_prefixes)
        found_count = 0
        try:
            for index, prefix in enumerate(self._scan_prefixes):
                if self._stop.is_set():
                    break
                self._current_prefix = prefix
                offset = index * 255

                def _progress(done, _total, _off=offset, _all=total):
                    self._emit_progress(_off + done, _all)

                results = self._scan_fn(
                    prefix=prefix, ports=tuple(self._scan_ports),
                    timeout=0.5, max_workers=64,
                    on_found=lambda s, p=prefix: self._emit_found(s, p),
                    on_progress=_progress, stop_event=self._stop)
                if results is not None:
                    found_count += len(results)
        except Exception as exc:
            self._error = str(exc)
            found_count = self._found_count
        # P1-1: the dialog may already be gone if the main window
        # closed mid-scan — never let the final emit raise in the
        # worker thread.
        try:
            self.scan_finished.emit(found_count, self._cancelled)
        except RuntimeError:
            pass

    def stop_scan(self):
        """Public stop (v5 P1-1): the main window calls this on close
        so the worker finishes before the dialog is destroyed."""
        self._cancel()

    def _emit_found(self, server, prefix: str):
        self.found.emit(server, prefix)

    def _emit_progress(self, scanned: int, total: int):
        self.progressed.emit(int(scanned), int(total))

    def _handle_found(self, server, prefix: str):
        self._found_count += 1
        host = getattr(server, "host", "")
        port = getattr(server, "port", "")
        banner = getattr(server, "banner", "") or ""
        label = f"{host}:{port}" + (f" — {banner}" if banner else "")
        # v8 B-M5/S7: new faces stand out in the scan results.
        try:
            key = (str(host), int(port))
        except (TypeError, ValueError):
            key = None
        if key is not None:
            label += ("（已在列表中）" if key in self._known_keys
                      else "（新发现）")
        self.found_list.addItem(label)
        self._update_status()
        self._on_found(server, prefix)

    def _handle_progress(self, scanned: int, total: int):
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
                f"正在扫描 {self._current_prefix} · "
                f"已扫 {self._scanned}/{self._total} · 已发现 {self._found_count} 台")
        else:
            self.status_label.setText(
                f"正在扫描 {self._current_prefix} · 已发现 {self._found_count} 台")

    def _handle_finished(self, count: int, cancelled: bool):
        self._done = True
        self.progress.setRange(0, self._total)
        self.progress.setValue(self._total)
        self.cancel_btn.setEnabled(False)
        self.close_btn.setEnabled(True)
        # Allow changing the prefix and scanning again without
        # reopening the dialog (Tk parity, v5 U3).
        self.prefix_edit.setEnabled(True)
        self.ports_edit.setEnabled(True)
        self.prefix_list.setEnabled(True)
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
                 follow_system_theme: bool = False,
                 temp_max_age_days: int = 7,
                 trash_max_age_days: int = 30,
                 trash_max_total_mb: int = 2048,
                 stall_timeout_seconds: int = 30,
                 completion_sound: bool = False):
        super().__init__(parent)
        self.setWindowTitle("运行性能设置")
        # v8 C-S6: three tabs — 传输 / 回收站 / 界面 — instead of one
        # long scrolling form. Every field from before is still here
        # (same widgets, same accessors); only the layout changed.
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("高级参数适用于稳定的局域网环境；建议先保留默认值。"))
        tabs = QTabWidget(self)
        transfer_tab = QWidget()
        transfer_form = QFormLayout(transfer_tab)
        trash_tab = QWidget()
        trash_form = QFormLayout(trash_tab)
        ui_tab = QWidget()
        ui_form = QFormLayout(ui_tab)
        tabs.addTab(transfer_tab, "传输")
        tabs.addTab(trash_tab, "回收站")
        tabs.addTab(ui_tab, "界面")
        layout.addWidget(tabs, 1)
        # Local alias so the row-building code below reads unchanged.
        layout_add = transfer_form.addRow
        self.parallel_spin = QSpinBox(); self.parallel_spin.setRange(1, 8)
        self.parallel_spin.setValue(runtime["max_parallel_transfers"])
        layout_add("最大并行传输 (1–8)：", self.parallel_spin)
        self.interval_spin = QSpinBox(); self.interval_spin.setRange(60, 1000)
        self.interval_spin.setValue(runtime["progress_ui_interval_ms"])
        layout_add("界面刷新间隔毫秒 (60–1000)：", self.interval_spin)
        self.flush_spin = QSpinBox(); self.flush_spin.setRange(100, 5000)
        self.flush_spin.setValue(runtime["history_flush_delay_ms"])
        layout_add("历史批量保存毫秒 (100–5000)：", self.flush_spin)
        self.ttl_spin = QSpinBox(); self.ttl_spin.setRange(1, 120)
        self.ttl_spin.setValue(int(runtime["connection_health_ttl_seconds"]))
        layout_add("连接健康 TTL 秒 (1–120)：", self.ttl_spin)
        self.conflict_combo = QComboBox()
        for value, label in CONFLICT_CHOICES:
            self.conflict_combo.addItem(label, value)
        index = self.conflict_combo.findData(conflict_policy)
        self.conflict_combo.setCurrentIndex(index if index >= 0 else 0)
        layout_add("同名文件冲突：", self.conflict_combo)
        # v5 M10: global speed limit, 0 = unlimited.
        self.speed_spin = QSpinBox()
        self.speed_spin.setRange(0, 102400)
        self.speed_spin.setValue(max(0, int(speed_limit_kbps or 0)))
        self.speed_spin.setSuffix(" KB/s")
        layout_add("限速 (0 = 不限)：", self.speed_spin)
        # v5 S7: retry policy, aligned with the core config model —
        # TOTAL attempts (1 = no retry), split by direction, plus the
        # base backoff. Values are persisted in settings and pushed
        # to the engine via set_retry_settings().
        self.retry_dl_spin = QSpinBox(); self.retry_dl_spin.setRange(1, 5)
        self.retry_dl_spin.setValue(
            max(1, min(5, int(retry_download_attempts or 3))))
        layout_add("下载总尝试次数 (1 = 不重试)：", self.retry_dl_spin)
        self.retry_ul_spin = QSpinBox(); self.retry_ul_spin.setRange(1, 5)
        self.retry_ul_spin.setValue(
            max(1, min(5, int(retry_upload_attempts or 2))))
        layout_add("上传总尝试次数 (1 = 不重试)：", self.retry_ul_spin)
        self.backoff_spin = QDoubleSpinBox()
        # v6: the core clamps the backoff to >= 0.1 s, so 0.0 was a
        # lie in the UI — the floor is 0.1 here too.
        self.backoff_spin.setRange(0.1, 10.0)
        self.backoff_spin.setSingleStep(0.5)
        self.backoff_spin.setValue(max(0.1, float(retry_backoff_seconds or 0.5)))
        self.backoff_spin.setSuffix(" 秒")
        layout_add("重试退避间隔 (0.1–10 秒)：", self.backoff_spin)
        # v7 D-P2-7: temp expiry (core v6 M1, 1–365) plus the stall
        # watchdog timeout (core v7 M1). Ranges match the core's own
        # clamps: temp 1–365, stall 1–600 (v8 U-P2-1 — the old 5–300
        # silently rewrote a hand-set 600 or 1–4 on save).
        self.temp_spin = QSpinBox()
        self.temp_spin.setRange(1, 365)
        self.temp_spin.setValue(max(1, min(365, int(temp_max_age_days or 7))))
        self.temp_spin.setSuffix(" 天")
        layout_add("临时文件保留天数 (1–365)：", self.temp_spin)
        self.stall_spin = QSpinBox()
        self.stall_spin.setRange(1, 600)
        self.stall_spin.setValue(
            max(1, min(600, int(stall_timeout_seconds or 30))))
        self.stall_spin.setSuffix(" 秒")
        layout_add("传输停滞超时 (1–600 秒)：", self.stall_spin)
        # v7 D-P2-7: trash caps (core v7 M5). 0 = no expiry / no cap.
        self.trash_age_spin = QSpinBox()
        self.trash_age_spin.setRange(0, 365)
        self.trash_age_spin.setValue(max(0, min(365, int(trash_max_age_days or 0))))
        self.trash_age_spin.setSuffix(" 天")
        trash_form.addRow("回收站备份保留天数 (0 = 不过期)：", self.trash_age_spin)
        self.trash_total_spin = QSpinBox()
        self.trash_total_spin.setRange(0, 102400)
        self.trash_total_spin.setValue(
            max(0, min(102400, int(trash_max_total_mb or 0))))
        self.trash_total_spin.setSuffix(" MB")
        trash_form.addRow("回收站总容量上限 (0 = 不限)：", self.trash_total_spin)
        self.reduce_check = QCheckBox("减少动态效果")
        self.reduce_check.setChecked(bool(reduce_motion))
        ui_form.addRow(self.reduce_check)
        # v5 S10: follow the OS light/dark setting when available.
        self.follow_theme_check = QCheckBox("跟随系统主题")
        self.follow_theme_check.setChecked(bool(follow_system_theme))
        ui_form.addRow(self.follow_theme_check)
        # v8 C-S5: a short beep when a batch finishes (off by
        # default; the VM can only verify the trigger, not the sound).
        self.sound_check = QCheckBox("传输完成时提示音")
        self.sound_check.setChecked(bool(completion_sound))
        ui_form.addRow(self.sound_check)
        buttons = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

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
        return value if value in ("rename", "overwrite", "skip", "newer") \
            else "rename"

    def temp_max_age_days(self) -> int:
        return int(self.temp_spin.value())

    def trash_max_age_days(self) -> int:
        return int(self.trash_age_spin.value())

    def trash_max_total_bytes(self) -> int:
        return int(self.trash_total_spin.value()) * 1024 * 1024

    def stall_timeout_seconds(self) -> int:
        return int(self.stall_spin.value())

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

    def completion_sound(self) -> bool:
        """v8 C-S5: beep when a batch finishes (default off)."""
        return bool(self.sound_check.isChecked())


class HistoryDialog(QDialog):
    def __init__(self, parent, title: str, records, on_clear,
                 on_open_folder: Optional[Callable] = None):
        super().__init__(parent)
        self.setWindowTitle("传输历史记录")
        self.resize(900, 500)
        self._records = list(records)
        self._on_clear = on_clear
        # v6 M10: open the folder a downloaded file landed in.
        self._on_open_folder = on_open_folder
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(title))
        # v7 B-M8: search by file name + result filter + device
        # filter. The table shows the filtered view; export and the
        # context menu still use the full record list / shown rows.
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("搜索"))
        self.search_entry = QLineEdit()
        self.search_entry.setPlaceholderText("按文件名过滤…")
        self.search_entry.textChanged.connect(self._apply_filter)
        filter_row.addWidget(self.search_entry, 1)
        filter_row.addWidget(QLabel("结果"))
        self.status_combo = QComboBox()
        for label, value in [("全部", None), ("成功", "完成"),
                             ("失败", "失败"), ("跳过", "已跳过")]:
            self.status_combo.addItem(label, value)
        self.status_combo.currentIndexChanged.connect(self._apply_filter)
        filter_row.addWidget(self.status_combo)
        filter_row.addWidget(QLabel("设备"))
        self.device_combo = QComboBox()
        self.device_combo.currentIndexChanged.connect(self._apply_filter)
        filter_row.addWidget(self.device_combo)
        layout.addLayout(filter_row)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["时间", "方向", "设备", "文件名", "大小", "状态", "错误信息"])
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self._shown_records = []
        self._refresh_device_combo()
        self._apply_filter()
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

    def _context_menu(self, pos):
        if self._on_open_folder is None:
            return
        item = self.table.itemAt(pos)
        if item is None:
            return
        # The table shows the FILTERED view: map the row through
        # _shown_records, not the full list.
        if not 0 <= item.row() < len(self._shown_records):
            return
        rec = self._shown_records[item.row()]
        # Only downloads have a known local folder (LOCAL_ROOT);
        # an upload's local path was never recorded in history.
        if rec.direction != "download":
            return
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        menu.addAction("打开所在文件夹",
                       lambda: self._on_open_folder(rec))
        menu.exec(self.table.mapToGlobal(pos))

    def _clear(self):
        if QMessageBox.question(self, "清空历史", "确定要清空所有传输历史记录吗？") \
                == QMessageBox.Yes:
            self._on_clear()
            self._records = []  # v2 forgot this: export after clear re-exported deleted records
            self._refresh_device_combo()
            self._apply_filter()

    def _refresh_device_combo(self):
        """Device filter options from the distinct device names in
        the records (plus 全部设备)."""
        self.device_combo.blockSignals(True)
        try:
            current = self.device_combo.currentData()
            self.device_combo.clear()
            self.device_combo.addItem("全部设备", None)
            for name in sorted({r.device_name for r in self._records if r.device_name}):
                self.device_combo.addItem(name, name)
            index = self.device_combo.findData(current)
            self.device_combo.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.device_combo.blockSignals(False)

    def _apply_filter(self):
        """Rebuild the table from the search text + status + device
        filters. The full record list is untouched (export still
        exports everything)."""
        query = self.search_entry.text().strip().lower()
        status = self.status_combo.currentData()
        device = self.device_combo.currentData()
        shown = []
        for rec in self._records:
            if query and query not in (rec.file_name or "").lower():
                continue
            if status is not None and rec.status != status:
                continue
            if device is not None and rec.device_name != device:
                continue
            shown.append(rec)
        self._populate(shown)

    def _populate(self, records):
        self._shown_records = list(records)
        self.table.setRowCount(0)
        for rec in self._shown_records:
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


class BatchRenameDialog(QDialog):
    """v6 M4: rename several remote files at once.

    Rules combine: find/replace, add prefix, add suffix, numbering.
    The preview table updates live. ``pairs()`` returns
    [(old_name, new_name)] for the entries whose new name differs.
    """

    def __init__(self, parent, names: List[str]):
        super().__init__(parent)
        self.setWindowTitle("批量重命名")
        self.resize(640, 460)
        self._names = list(names)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.find_edit = QLineEdit()
        self.find_edit.setPlaceholderText("要替换的文字（留空不替换）")
        self.find_edit.textChanged.connect(self._refresh_preview)
        form.addRow("查找：", self.find_edit)
        self.replace_edit = QLineEdit()
        self.replace_edit.setPlaceholderText("替换为")
        self.replace_edit.textChanged.connect(self._refresh_preview)
        form.addRow("替换为：", self.replace_edit)
        self.prefix_edit = QLineEdit()
        self.prefix_edit.setPlaceholderText("加在名称前面")
        self.prefix_edit.textChanged.connect(self._refresh_preview)
        form.addRow("加前缀：", self.prefix_edit)
        self.suffix_edit = QLineEdit()
        self.suffix_edit.setPlaceholderText("加在扩展名前面")
        self.suffix_edit.textChanged.connect(self._refresh_preview)
        form.addRow("加后缀：", self.suffix_edit)
        num_row = QHBoxLayout()
        self.number_check = QCheckBox("编号")
        self.number_check.toggled.connect(self._refresh_preview)
        self.number_spin = QSpinBox()
        self.number_spin.setRange(0, 9999)
        self.number_spin.setValue(1)
        self.number_spin.valueChanged.connect(self._refresh_preview)
        self.digits_spin = QSpinBox()
        self.digits_spin.setRange(1, 4)
        self.digits_spin.setValue(2)
        self.digits_spin.valueChanged.connect(self._refresh_preview)
        num_row.addWidget(self.number_check)
        num_row.addWidget(QLabel("从"))
        num_row.addWidget(self.number_spin)
        num_row.addWidget(QLabel("开始，位数"))
        num_row.addWidget(self.digits_spin)
        num_row.addStretch()
        form.addRow("", num_row)
        layout.addLayout(form)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["原名称", "新名称"])
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table, 1)
        self.hint_label = QLabel("")
        layout.addWidget(self.hint_label)
        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh_preview()

    def _rule(self, index: int):
        return dict(
            prefix=self.prefix_edit.text(),
            suffix=self.suffix_edit.text(),
            find=self.find_edit.text(),
            replace=self.replace_edit.text(),
            index=(self.number_spin.value() + index
                   if self.number_check.isChecked() else None),
            digits=self.digits_spin.value())

    def _refresh_preview(self):
        self.table.setRowCount(0)
        changed = 0
        for i, name in enumerate(self._names):
            new = rename_with_rule(name, **self._rule(i))
            if new != name:
                changed += 1
            row = self.table.rowCount()
            self.table.insertRow(row)
            for col, val in enumerate((name, new)):
                item = QTableWidgetItem(val)
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.table.setItem(row, col, item)
        self.hint_label.setText(
            f"共 {len(self._names)} 项，其中 {changed} 项名称会变。"
            "重命名失败的逐个提示，不中断整批。")

    def pairs(self) -> List[tuple]:
        out = []
        for i, name in enumerate(self._names):
            new = rename_with_rule(name, **self._rule(i))
            if new != name:
                out.append((name, new))
        return out


class MoveRemoteDialog(QDialog):
    """v6 M5: move remote files into another folder on the phone.

    The target is a directory relative to REMOTE_ROOT ("" = root).
    ``target_dir()`` returns that relative path.
    """

    def __init__(self, parent, current_rel_dir: str, subdirs: List[str],
                 names: List[str]):
        super().__init__(parent)
        self.setWindowTitle("移动到文件夹")
        self.resize(420, 220)
        self._current_rel_dir = (current_rel_dir or "").strip("/")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            f"将 {len(names)} 个项目移动到："))
        self.target_combo = QComboBox()
        self.target_combo.setEditable(True)
        candidates = ["（根目录）"]
        for sub in subdirs:
            rel = f"{current_rel_dir}/{sub}" if current_rel_dir else sub
            candidates.append(rel)
        self.target_combo.addItems(candidates)
        layout.addWidget(self.target_combo)
        layout.addWidget(QLabel(
            "也可以直接输入目标文件夹路径（相对远程根目录，例如 照片/2026）。"
            "目标文件夹不存在时会先创建。"))
        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self):
        # v7 D-P2-4: moving into the folder the files are already in
        # is a no-op — catch it here, before the dialog confirms,
        # instead of submitting a batch that does nothing.
        if self.target_dir() == self._current_rel_dir:
            QMessageBox.warning(self, "无需移动", "目标文件夹就是当前文件夹，无需移动。")
            return
        super().accept()

    def target_dir(self) -> str:
        text = self.target_combo.currentText().strip().strip("/")
        if text in ("", "（根目录）"):
            return ""
        return text


class TrashDialog(QDialog):
    """v6 M8: the recycle bin — files deleted from the phone were
    backed up locally first. ``entries`` are the dicts returned by
    engine.list_trash(): trash_id, device_id, device_name,
    created_at (epoch), file_count, total_size. The caller refreshes
    the table via set_entries() after a restore/delete."""

    def __init__(self, parent, entries, on_restore, on_delete, on_clear_all):
        super().__init__(parent)
        self.setWindowTitle("回收站")
        self.resize(680, 420)
        self._on_restore = on_restore
        self._on_delete = on_delete
        self._on_clear_all = on_clear_all
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "删除远程文件前会先备份到本地回收站，删错了可以在这里还原。"))
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            ["备份时间", "设备", "文件数", "大小"])
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table, 1)
        row = QHBoxLayout()
        restore_btn = QPushButton("还原所选")
        restore_btn.clicked.connect(self._restore_selected)
        delete_btn = QPushButton("删除所选备份")
        delete_btn.clicked.connect(self._delete_selected)
        clear_btn = QPushButton("清空回收站")
        clear_btn.clicked.connect(self._clear_all)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        row.addWidget(restore_btn)
        row.addWidget(delete_btn)
        row.addWidget(clear_btn)
        row.addStretch()
        row.addWidget(close_btn)
        layout.addLayout(row)
        self.set_entries(entries)

    def set_entries(self, entries):
        self._entries = list(entries)
        self.table.setRowCount(0)
        for entry in self._entries:
            row = self.table.rowCount()
            self.table.insertRow(row)
            created = entry.get("created_at") or 0
            try:
                created_text = datetime.datetime.fromtimestamp(
                    float(created)).strftime("%Y-%m-%d %H:%M")
            except (TypeError, ValueError, OverflowError):
                created_text = str(entry.get("created", ""))
            vals = [created_text,
                    str(entry.get("device_name", "")),
                    str(entry.get("file_count",
                                  len(entry.get("files") or []))),
                    format_size(int(entry.get("total_size") or 0))]
            for col, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                item.setData(Qt.UserRole, entry.get("trash_id"))
                self.table.setItem(row, col, item)

    def _selected_id(self):
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        return item.data(Qt.UserRole) if item is not None else None

    def _restore_selected(self):
        trash_id = self._selected_id()
        if not trash_id:
            # v7 D-P2-10: silent no-op buttons are a dead end — say so.
            QMessageBox.information(self, "没有选择", "请先选择一条备份")
            return
        self._on_restore(trash_id)

    def _delete_selected(self):
        trash_id = self._selected_id()
        if not trash_id:
            QMessageBox.information(self, "没有选择", "请先选择一条备份")
            return
        if QMessageBox.question(
                self, "删除备份",
                "确定删除这份备份吗？删除后无法再还原。") == QMessageBox.Yes:
            self._on_delete(trash_id)

    def _clear_all(self):
        if QMessageBox.question(
                self, "清空回收站",
                "确定清空回收站吗？所有备份都会删除，无法再还原。") \
                == QMessageBox.Yes:
            self._on_clear_all()


class RemoteSearchDialog(QDialog):
    """v6 M6: results of a recursive remote search. ``results`` are
    RemoteFile objects (rel_path points at the real location).
    Double-click a row to open its folder in the main window."""

    def __init__(self, parent, query: str, results, truncated: bool,
                 on_download, on_open_folder):
        super().__init__(parent)
        self.setWindowTitle(f"远程搜索：{query}")
        self.resize(720, 440)
        self._results = list(results)
        self._on_download = on_download
        self._on_open_folder = on_open_folder
        layout = QVBoxLayout(self)
        note = f"找到 {len(results)} 项"
        if truncated:
            note += "（结果可能不全：已达到递归列出上限）"
        layout.addWidget(QLabel(note))
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            ["名称", "所在文件夹", "大小", "修改时间"])
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.cellDoubleClicked.connect(self._open_selected_folder)
        for entry in self._results:
            row = self.table.rowCount()
            self.table.insertRow(row)
            rel = getattr(entry, "rel_path", "") or entry.name
            folder = rel.rsplit("/", 1)[0] if "/" in rel else "（根目录）"
            from ..utils import format_remote_time
            vals = [entry.name, folder,
                    format_size(entry.size) if not entry.is_dir else "",
                    format_remote_time(entry.modified)]
            for col, val in enumerate(vals):
                item = QTableWidgetItem(str(val))
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.table.setItem(row, col, item)
        layout.addWidget(self.table, 1)
        row = QHBoxLayout()
        dl_btn = QPushButton("下载所选")
        dl_btn.clicked.connect(self._download_selected)
        open_btn = QPushButton("打开所在文件夹")
        open_btn.clicked.connect(self._open_selected_folder)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        row.addWidget(dl_btn)
        row.addWidget(open_btn)
        row.addStretch()
        row.addWidget(close_btn)
        layout.addLayout(row)

    def _selected(self):
        rows = {item.row() for item in self.table.selectedItems()}
        return [self._results[r] for r in sorted(rows)
                if 0 <= r < len(self._results)]

    def _download_selected(self):
        selected = self._selected()
        if selected:
            self._on_download(selected)

    def _open_selected_folder(self, *args):
        selected = self._selected()
        if selected:
            self._on_open_folder(selected[0])


class ImagePreviewDialog(QDialog):
    """v7 C-S1: remote large-image preview (Qt only).

    Shows the full-size image downloaded through the thumbnail
    chain (the caller downloads it into the preview cache first
    and passes the local path). "下载原图" hands the entry back to
    the main window's normal download path.
    """

    def __init__(self, parent, title: str, image_path,
                 on_download=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(900, 700)
        self._on_download = on_download
        layout = QVBoxLayout(self)
        self.label = QLabel("正在加载图片……")
        self.label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.label, 1)
        pix = QPixmap(str(image_path))
        if pix.isNull():
            self.label.setText("图片无法显示（文件可能已损坏）。")
        else:
            scaled = pix.scaled(880, 620, Qt.KeepAspectRatio,
                                Qt.SmoothTransformation)
            self.label.setPixmap(scaled)
        row = QHBoxLayout()
        if on_download is not None:
            dl_btn = QPushButton("下载原图")
            dl_btn.clicked.connect(self._download)
            row.addWidget(dl_btn)
        row.addStretch()
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        row.addWidget(close_btn)
        layout.addLayout(row)

    def _download(self):
        if self._on_download is not None:
            self._on_download()
        self.accept()


class LogViewerDialog(QDialog):
    """v7 C-S4: in-app log viewer — the tail of logs/winftpx.log,
    filterable by level, copyable. Reads at most the last 256 KB
    (500 lines) so a 2 MB rotated log never freezes the dialog."""

    MAX_BYTES = 256 * 1024
    MAX_LINES = 500

    def __init__(self, parent, log_path):
        super().__init__(parent)
        self.setWindowTitle("诊断日志")
        self.resize(900, 560)
        self._log_path = Path(log_path)
        self._lines: List[str] = []
        layout = QVBoxLayout(self)
        row = QHBoxLayout()
        row.addWidget(QLabel("级别"))
        self.level_combo = QComboBox()
        self.level_combo.addItems(
            ["全部", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
        self.level_combo.currentIndexChanged.connect(self._apply_filter)
        row.addWidget(self.level_combo)
        refresh_btn = QPushButton("刷新")
        refresh_btn.clicked.connect(self._load)
        row.addWidget(refresh_btn)
        copy_btn = QPushButton("复制")
        copy_btn.clicked.connect(
            lambda: _copy(self.text.toPlainText()))
        row.addWidget(copy_btn)
        row.addStretch()
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        row.addWidget(close_btn)
        layout.addLayout(row)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        layout.addWidget(self.text, 1)
        self._load()

    def _load(self):
        self._lines = []
        try:
            with open(self._log_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - self.MAX_BYTES))
                data = f.read().decode("utf-8", "replace")
            self._lines = data.splitlines()[-self.MAX_LINES:]
        except OSError:
            self._lines = []
        self._apply_filter()

    def _apply_filter(self):
        level = self.level_combo.currentText()
        if level == "全部":
            shown = self._lines
        else:
            # Log lines look like "2026-11-29 20:00:00.123 INFO ...".
            shown = [ln for ln in self._lines if f" {level} " in ln]
        if shown:
            self.text.setPlainText("\n".join(shown))
        elif self._lines:
            self.text.setPlainText("(没有符合条件的日志)")
        else:
            self.text.setPlainText("(日志文件不存在或为空)")
