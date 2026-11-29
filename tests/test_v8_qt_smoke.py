# -*- coding: utf-8 -*-
"""v8 Qt smoke tests (offscreen).

Covers the v8 Qt items as far as they can be driven headless:
A-U1 disk-space pre-check counts pending downloads + ValueError
caught with a "磁盘空间不足" warning; A-U2 upload/download
re-entrancy guard (double-click 发送 enqueues once); A-U3 stall
range 1-600; A-U4 _save_config_now returns bool + settings dialog
does not claim "已保存" when the save was refused; B-M1 retarget
failed/paused task to another device; B-M2 auto-refresh on
reconnect reloads the current device's listing; B-M3 clean empty
folders; B-M4 device search/filter; B-M5 scan highlights newly
discovered devices; B-M6 IP-changed marker + one-click update;
B-M7 port probe (2121 then 21); B-M8 backup restore offer at
startup; B-M9 remote-list transient retry once; B-M10 queue
export/import; C-S1 paused-temp expiry marker + resume warning;
C-S2 per-device download dir; C-S3 checked-total size label;
C-S4 queue drag reorder; C-S5 completion sound trigger; C-S6
settings dialog tabs; C-S7 scan shows last-seen; C-S9 startup
timings are logged.

Run:
    QT_QPA_PLATFORM=offscreen LD_LIBRARY_PATH=/home/hatch/qtdeb/usr/lib/x86_64-linux-gnu \
        /home/hatch/venv-pyside/bin/python tests/test_v8_qt_smoke.py

Each test uses its own temp dir (no shared ~/windows_ftp).
The FTP layer is the shared FakeFTP; FTPConnection.connect is
patched at class level for the whole run so every connection the
window opens (probes, transfers, listings) hits the fake.

v8 core APIs land in parallel: a test whose core API has not
landed yet exercises the UI-side fallback and says so in its
PASS line instead of skipping (the fallback IS the contract
until the core lands); the runner reports the fallback count.
"""
import contextlib
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog,
                               QInputDialog, QMessageBox)

import winftpx.config as _config
import winftpx.transfer as _transfer
import winftpx.utils as _utils
from fake_ftp import FakeFTP, patch_connection
from winftpx.config import ConfigManager, REMOTE_ROOT
from winftpx.ftp_client import FTPConnection, FTPConnectionManager
from winftpx.history import HistoryManager
from winftpx.models import (Device, LocalFileItem, RemoteFile,
                            TransferTask)
from winftpx.qt_app import main_window as _mw
from winftpx.qt_app.dialogs import (
    DeviceDialog, LanScanDialog, RuntimeSettingsDialog,
    probe_ftp_ports)
from winftpx.qt_app.main_window import MainWindow
from winftpx.transfer import TransferEngine
from winftpx.utils import format_size

APP = QApplication.instance() or QApplication(sys.argv)

_FAKES = {}
_CONNECT_ERRORS = {}
_ORIG_CONNECT = FTPConnection.connect


def _fake_connect(self):
    err = _CONNECT_ERRORS.get(self.device.id)
    if err is not None:
        raise err
    fake = _FAKES.get(self.device.id)
    if fake is None:
        raise ConnectionRefusedError("no fake registered for device")
    self.ftp = fake
    self.server_banner = "Fake FTP"
    self.system_name = "215 UNIX"
    self._touch()
    return True


FTPConnection.connect = _fake_connect

SKIPPED = []
FALLBACKS = []


def _skip(name, reason):
    SKIPPED.append(name)
    print(f"SKIP {name} ({reason})")


def _fallback(name, note):
    FALLBACKS.append(name)
    print(f"  (fallback path: {note})")


def _pump_wait(pred, timeout=15.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        APP.processEvents()
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(interval)
    APP.processEvents()
    try:
        return bool(pred())
    except Exception:
        return False


def _device(device_id="device_001", suffix="10", name="", **kw):
    return Device(device_id, suffix, prefix="192.168.101.",
                  name=name, **kw)


def _make_window(tmp: Path, devices, fakes):
    """Build a MainWindow over a temp data dir; register fakes first.
    Loads the existing devices.json first so a reopen keeps the
    saved settings (a fresh save from defaults would wipe them)."""
    for dev, fake in zip(devices, fakes):
        _FAKES[dev.id] = fake
    devices_path = tmp / "devices.json"
    cfg = ConfigManager(devices_path)
    cfg.load()
    cfg.save(list(devices))
    cfg2 = ConfigManager(devices_path)
    win = MainWindow(cfg2, tmp)
    # Isolation (v8 integration): point the global download dir at a
    # temp folder, or any test that imports a download lands its file
    # in the real ~/windows_ftp (the M10 test did exactly that —
    # down.bin / down (1).bin / down (2).bin across runs).
    (tmp / "dl").mkdir(parents=True, exist_ok=True)
    win._download_dir = str(tmp / "dl")
    APP.processEvents()
    return win, cfg2


def _close_window(win):
    try:
        win.close()
    except Exception:
        pass
    APP.processEvents()


def _add_file(win, tmp: Path, name="up.bin", size=1024, content=None):
    path = tmp / name
    path.write_bytes(content if content is not None else b"x" * size)
    win.add_file_entries([(path, name)])
    APP.processEvents()
    return win.local_files[-1], path


def _toast_texts(win):
    texts = [t for t, _ in win._toast_queue]
    if win.toast_label.text():
        texts.append(win.toast_label.text())
    return texts


def _mock_msgbox(question_answer=QMessageBox.Yes):
    """Patch all QMessageBox popups to record instead of blocking.
    Returns (calls, patcher) where calls maps kind -> [texts].
    Pass question_answer=QMessageBox.No when the test only wants to
    read a confirm dialog's text (answering Yes would run the real
    action — including async work that pops a REAL dialog after the
    patcher stops and hangs offscreen)."""
    calls = {"question": [], "warning": [], "critical": [], "information": []}

    def _record(args):
        # QMessageBox calls arrive as (parent, title, text, ...):
        # record title + text together — the title is where
        # "磁盘空间不足" / "配置保存失败" live, the body holds the
        # numbers, and tests check both.
        return " | ".join(str(a) for a in args[1:]) if len(args) > 1 else ""

    def _question(*args, **kwargs):
        calls["question"].append(_record(args))
        return question_answer

    def _warning(*args, **kwargs):
        calls["warning"].append(_record(args))
        return QMessageBox.Ok

    def _critical(*args, **kwargs):
        calls["critical"].append(_record(args))
        return QMessageBox.Ok

    def _information(*args, **kwargs):
        calls["information"].append(_record(args))
        return QMessageBox.Ok

    patcher = mock.patch.multiple(
        QMessageBox, question=_question, warning=_warning,
        critical=_critical, information=_information)
    patcher.start()
    return calls, patcher


def _seed_paused_queue(tmp: Path, device, fake, size=256 * 1024):
    """Persist a paused upload task to queue.json (the exact shape
    save_queue_to_disk() writes). Returns (local_file_id, task_id,
    local_path)."""
    local = tmp / "seed.bin"
    local.write_bytes(b"s" * size)
    manager = FTPConnectionManager([device])
    conn = patch_connection(FTPConnection(device), fake)
    manager.connections[device.id] = conn
    history = HistoryManager(tmp / "transfer_history.json")
    history.load_event.wait(2.0)
    engine = TransferEngine(manager, history, post_to_ui=lambda fn: fn(),
                            retry_base_seconds=0.1)
    task = TransferTask(task_id="seed-task-001", direction="upload",
                        device_id=device.id, device_name=device.display_name,
                        local_path=str(local),
                        remote_path=REMOTE_ROOT + "seed.bin",
                        size=size, status="已暂停", local_file_id="seed-item-001",
                        local_mtime=local.stat().st_mtime)
    task.paused = True
    engine.tasks[task.task_id] = task
    assert engine.save_queue_to_disk() == 1, "queue.json should hold 1 task"
    engine.shutdown()
    return task.local_file_id, task.task_id, str(local)


def _queue_status_text(win, item):
    for row in range(win.queue_table.rowCount()):
        name_item = win.queue_table.item(row, 1)
        if name_item is not None and name_item.data(Qt.UserRole) == item.id:
            return win.queue_table.item(row, 3).text()
    return None


FREE_1MIB = 1024 * 1024


def _mock_check_free_space_1mib(path, needed):
    return (needed <= FREE_1MIB, FREE_1MIB, max(0, needed - FREE_1MIB))


def _remote_entry(fake, name):
    return RemoteFile(name, len(fake.files[name]), "", False, rel_path=name)


# ---------------------------------------------------------------- A-U1
def test_a_u1_disk_space_second_batch():
    """Adapted from /tmp/v8_qt_m10.py: batch 1 (800 KiB) fits alone
    in the 1 MiB mock disk; batch 2 (500 KiB) fits alone but not
    together with the still-pending batch 1. The pre-check must
    count the pending batch, warn \"磁盘空间不足\", and enqueue
    nothing — and no ValueError may escape download_selected()."""
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["big1.bin"] = b"1" * (800 * 1024)
    fake.files["big2.bin"] = b"2" * (500 * 1024)
    orig_retr = fake.retrbinary

    def slow_retr(cmd, cb, blocksize=8192, rest=None):
        time.sleep(3.0)
        return orig_retr(cmd, cb, blocksize, rest)

    fake.retrbinary = slow_retr
    win, _cfg = _make_window(tmp, [device], [fake])
    calls, patcher = _mock_msgbox()
    try:
        win._download_dir = str(tmp / "dl")
        win.active_device_id = device.id
        win._set_device_checked(device.id, True)
        with mock.patch.object(_utils, "check_free_space",
                               _mock_check_free_space_1mib), \
             mock.patch.object(_transfer, "check_free_space",
                               _mock_check_free_space_1mib):
            # Batch 1: 800 KiB, fits alone.
            win.remote_files = [_remote_entry(fake, "big1.bin")]
            win._rebuild_remote_table()
            APP.processEvents()
            win._set_remote_row_checked("big1.bin", True)
            win.download_selected()
            assert _pump_wait(
                lambda: any(t.status == "传输中"
                            for t in win.engine.tasks.values()),
                timeout=10.0), "batch 1 never started transferring"
            assert win._pending_download_bytes(win._download_dir) == \
                800 * 1024, \
                "pending bytes must count the in-flight batch 1"
            # Batch 2: 500 KiB fits alone, but 800+500 > 1024.
            win.remote_files = [_remote_entry(fake, "big2.bin")]
            win._rebuild_remote_table()
            APP.processEvents()
            win._set_remote_row_checked("big2.bin", True)
            escaped = None
            try:
                win.download_selected()
            except ValueError as exc:
                escaped = str(exc)
            assert escaped is None, \
                f"ValueError escaped download_selected: {escaped}"
            assert any("磁盘空间不足" in w for w in calls["warning"]), \
                f"no 磁盘空间不足 warning shown: {calls}"
            assert not [t for t in win.engine.tasks.values()
                        if "big2" in t.remote_path], \
                "batch 2 must not be enqueued"
    finally:
        patcher.stop()
        fake.retrbinary = orig_retr
        _close_window(win)
    print("PASS A-U1 second stacked download batch warns 磁盘空间不足, "
          "no ValueError escapes, nothing enqueued")


# ---------------------------------------------------------------- A-U2
def test_a_u2_double_click_send():
    """Adapted from /tmp/v8_qt_dblclick.py: two 发送 clicks 100 ms
    apart while a thumbnail RETR is in flight must enqueue exactly
    one task, keep the row linked to it, and never create a
    duplicate \"up (1).bin\" on the phone."""
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["pic.jpg"] = b"\xff\xd8\xff\xe0" + b"J" * 2048
    fake.stor_calls = []
    _orig_stor = fake.storbinary

    def _counting_stor(cmd, fp, *args, **kwargs):
        fake.stor_calls.append(cmd)
        return _orig_stor(cmd, fp, *args, **kwargs)

    fake.storbinary = _counting_stor
    orig_retr = fake.retrbinary

    def slow_retr(cmd, cb, blocksize=8192, rest=None):
        time.sleep(0.8)
        return orig_retr(cmd, cb, blocksize, rest)

    fake.retrbinary = slow_retr
    win, _cfg = _make_window(tmp, [device], [fake])
    calls, patcher = _mock_msgbox()
    try:
        win.active_device_id = device.id
        win._set_device_checked(device.id, True)
        win.show()
        APP.processEvents()
        item, _path = _add_file(win, tmp, "up.bin", size=65536,
                                content=b"u" * 65536)
        item.checked = True
        win._rebuild_queue_table()
        APP.processEvents()
        entry = RemoteFile("pic.jpg", len(fake.files["pic.jpg"]), "",
                           False, rel_path="pic.jpg")
        win._request_thumbnails(device, REMOTE_ROOT, [entry])
        assert _pump_wait(lambda: getattr(win, "_thumb_running", 0) >= 1,
                          timeout=5.0), "thumbnail never started"
        QTimer.singleShot(100, lambda: win.send_btn.click())
        win.send_btn.click()
        APP.processEvents()
        tasks = [t for t in win.engine.tasks.values()
                 if t.local_file_id == item.id]
        assert len(tasks) == 1, \
            f"double-click must enqueue exactly 1 task, got {len(tasks)}"
        assert item.task_ids == [tasks[0].task_id], \
            f"row lost its engine task linkage: {item.task_ids}"
        assert _pump_wait(lambda: item.status == "done", timeout=20.0), \
            f"upload never finished: {item.status}"
        assert fake.files.get("up.bin") == b"u" * 65536, \
            "upload content wrong"
        assert "up (1).bin" not in fake.files, \
            "duplicate up (1).bin created on the phone"
        assert len(fake.stor_calls) == 1, \
            f"STOR called {len(fake.stor_calls)} times, expected 1"
        win._remove_engine_tasks(item)
        assert not [t for t in win.engine.tasks.values()
                    if t.local_file_id == item.id], \
            "row-level remove must delete the engine task"
    finally:
        patcher.stop()
        fake.retrbinary = orig_retr
        fake.storbinary = _orig_stor
        _close_window(win)
    print("PASS A-U2 double-click 发送 enqueues once, row stays linked, "
          "no duplicate file on the phone")


# ---------------------------------------------------------------- A-U3
def test_a_u3_stall_range_1_600():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, cfg = _make_window(tmp, [device], [fake])
    try:
        cfg.settings["stall_timeout_seconds"] = 0
        assert win._trash_settings()[2] == 1, \
            "stall 0 must clamp to 1, not 5"
        cfg.settings["stall_timeout_seconds"] = 9999
        assert win._trash_settings()[2] == 600, \
            "stall 9999 must clamp to 600, not 300"
        cfg.settings["stall_timeout_seconds"] = 30
        assert win._trash_settings()[2] == 30
        dlg = RuntimeSettingsDialog(
            win, dict(cfg.runtime_settings), False, "rename",
            stall_timeout_seconds=600)
        assert dlg.stall_timeout_seconds() == 600, \
            "settings dialog must accept 600 (was capped at 300)"
        dlg2 = RuntimeSettingsDialog(
            win, dict(cfg.runtime_settings), False, "rename",
            stall_timeout_seconds=1)
        assert dlg2.stall_timeout_seconds() == 1, \
            "settings dialog must accept 1"
        dlg.close()
        dlg2.close()
    finally:
        _close_window(win)
    print("PASS A-U3 stall timeout range is 1-600 in _trash_settings "
          "and the settings dialog")


# ---------------------------------------------------------------- A-U4
def test_a_u4_save_config_returns_bool():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, cfg = _make_window(tmp, [device], [fake])
    try:
        assert win._save_config_now() is True, \
            "normal save must return True"
        # Corrupt-guard on: save() refuses to overwrite.
        cfg._loaded_defaults_because_corrupt = True
        try:
            assert win._save_config_now() is False, \
                "refused save must return False, not True"
            # The settings dialog must not claim "已保存" either.
            calls, patcher = _mock_msgbox()
            try:
                class _StubDialog:
                    def __init__(self, *a, **k):
                        pass

                    def exec(self):
                        return QDialog.Accepted

                    def values(self):
                        return dict(cfg.runtime_settings)

                    def reduce_motion(self):
                        return False

                    def conflict_policy(self):
                        return "rename"

                    def speed_limit_kbps(self):
                        return 0

                    def retry_download_attempts(self):
                        return 2

                    def retry_upload_attempts(self):
                        return 2

                    def retry_backoff_seconds(self):
                        return 1.0

                    def temp_max_age_days(self):
                        return 7

                    def trash_max_age_days(self):
                        return 30

                    def trash_max_total_bytes(self):
                        return 0

                    def follow_system_theme(self):
                        return False

                    def stall_timeout_seconds(self):
                        return 30

                    def completion_sound(self):
                        return True

                with mock.patch.object(_mw, "RuntimeSettingsDialog",
                                       _StubDialog):
                    win.show_runtime_settings_dialog()
                assert any("配置保存失败" in w for w in calls["warning"]), \
                    f"settings save failure must warn: {calls}"
                assert "运行性能设置已保存" not in \
                    win.statusBar().currentMessage(), \
                    "must not toast 已保存 when the save was refused"
            finally:
                patcher.stop()
        finally:
            cfg._loaded_defaults_because_corrupt = False
    finally:
        _close_window(win)
    print("PASS A-U4 _save_config_now returns bool; settings dialog "
          "warns instead of claiming 已保存 when the save is refused")


# ---------------------------------------------------------------- B-M1
def test_b_m1_retarget_failed_task():
    tmp = Path(tempfile.mkdtemp())
    dev_a = _device("device_a", "10", name="主力机")
    dev_b = _device("device_b", "20", name="备用机")
    fake_a = FakeFTP()
    fake_b = FakeFTP()
    win, _cfg = _make_window(tmp, [dev_a, dev_b], [fake_a, fake_b])
    calls, patcher = _mock_msgbox()
    try:
        win._set_device_checked(dev_a.id, True)
        win._set_device_checked(dev_b.id, True)
        item, path = _add_file(win, tmp, "up.bin", size=4096)
        task = TransferTask(
            task_id="fail-task-1", direction="upload",
            device_id=dev_a.id, device_name=dev_a.display_name,
            local_path=str(path), remote_path=REMOTE_ROOT + "up.bin",
            size=4096, status="失败", local_file_id=item.id,
            local_mtime=path.stat().st_mtime)
        win.engine.tasks[task.task_id] = task
        item.task_ids = [task.task_id]
        item.device_results = {dev_a.id: "失败"}
        item.status = "failed"
        win._refresh_queue_row(item)
        APP.processEvents()
        # The queue context menu must offer the retarget submenu.
        # (Built, not exec'd — a modal QMenu.exec cannot be driven
        # offscreen and its C++ loop cannot be mocked away.)
        menu = win._build_queue_context_menu(item.id)
        assert menu is not None, "queue context menu must build"
        submenu_titles = [a.menu().title() for a in menu.actions()
                          if a.menu()]
        assert "换一台设备重试" in submenu_titles, \
            f"no 换一台设备重试 submenu: " \
            f"{[a.text() for a in menu.actions()]}"
        submenu = next(a.menu() for a in menu.actions()
                       if a.menu() and a.menu().title() == "换一台设备重试")
        entries = [a.text() for a in submenu.actions()]
        assert any("备用机" in e for e in entries), \
            f"submenu must offer 备用机: {entries}"
        assert not any(e.endswith("改投 主力机") for e in entries), \
            f"submenu must never offer the task's own device: {entries}"
        # Drive the retarget through the menu action itself.
        if not callable(getattr(win.engine, "retarget_task", None)):
            _fallback("B-M1", "core retarget_task not landed — UI fallback")
        action = next(a for a in submenu.actions() if "备用机" in a.text())
        action.trigger()
        APP.processEvents()
        assert task.status == "已转移", \
            f"old task must be marked 已转移, got {task.status}"
        assert _pump_wait(
            lambda: fake_b.files.get("up.bin") == b"x" * 4096,
            timeout=15.0), "retargeted upload never landed on 备用机"
        new_tasks = [t for t in win.engine.tasks.values()
                     if t.local_file_id == item.id
                     and t.device_id == dev_b.id]
        assert new_tasks and new_tasks[0].status == "完成", \
            f"new task must complete on 备用机: {new_tasks}"
        assert item.task_ids == [new_tasks[0].task_id], \
            "row must track the new task, not the retired one"
    finally:
        patcher.stop()
        _close_window(win)
    print("PASS B-M1 failed task retargets to another device via the "
          "queue menu; old task 已转移, file lands on the new device")


# ---------------------------------------------------------------- B-M2
def test_b_m2_auto_refresh_on_reconnect():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        refreshed = []
        win.refresh_active_device = lambda: refreshed.append(1)
        # Case 1: was offline, is the current device -> refresh.
        win._device_was_offline[device.id] = True
        win._on_auto_refresh_ok(device.id)
        assert len(refreshed) == 1, \
            "reconnected current device must refresh its listing"
        # Case 2: was never offline -> no refresh.
        win._device_was_offline[device.id] = False
        win._on_auto_refresh_ok(device.id)
        assert len(refreshed) == 1, \
            "a device that never went offline must not refresh"
        # Case 3: was offline but is NOT the current device.
        win._device_was_offline[device.id] = True
        win.active_device_id = "some-other-device"
        win._on_auto_refresh_ok(device.id)
        assert len(refreshed) == 1, \
            "a reconnected non-current device must not refresh"
    finally:
        _close_window(win)
    print("PASS B-M2 auto-refresh reloads the current device's listing "
          "only when it just came back online")


# ---------------------------------------------------------------- B-M3
def test_b_m3_clean_empty_folders():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.dirs = {"空", "空/子空", "满"}
    fake.files = {"满/file.bin": b"f" * 100}
    win, _cfg = _make_window(tmp, [device], [fake])
    calls, patcher = _mock_msgbox()
    try:
        win.active_device_id = device.id
        conn = win.connections.get(device.id)
        # Subtree-empty (landed core semantics — v8-plan.md said
        # leaf-only, but the core reports a folder that holds no
        # files anywhere below it, deepest first): "空" holds only
        # the empty "空/子空", so both count; "满" holds a file.
        found = win._find_empty_folders(conn, "")
        assert found == ["空/子空", "空"], \
            f"empty folders must be ['空/子空', '空'] (deepest first), got {found}"
        if not callable(getattr(conn, "find_empty_folders", None)):
            _fallback("B-M3", "core find_empty_folders not landed — "
                      "list_recursive fallback")
        # Full flow: confirm Yes, the whole empty chain is deleted,
        # the non-empty folder is untouched.
        win._clean_empty_remote_folders()
        assert _pump_wait(lambda: "空/子空" not in fake.dirs
                          and "空" not in fake.dirs,
                          timeout=10.0), \
            "empty folders were not deleted after confirming"
        assert "满" in fake.dirs, \
            "non-empty folders must never be touched"
        assert fake.files.get("满/file.bin") == b"f" * 100, \
            "files inside non-empty folders must survive"
        assert any("空/子空" in q for q in calls["question"]), \
            f"confirm dialog must list the candidate: {calls}"
    finally:
        patcher.stop()
        _close_window(win)
    print("PASS B-M3 clean empty folders lists subtree-empty candidates "
          "(deepest first), deletes the whole empty chain in one pass, "
          "never touches non-empty folders")


# ---------------------------------------------------------------- B-M4
def test_b_m4_device_search_filter():
    tmp = Path(tempfile.mkdtemp())
    d1 = _device("device_1", "10", name="主力机", note="客厅", group="A组")
    d2 = _device("device_2", "20", name="备用机", note="卧室", group="A组")
    d3 = _device("device_3", "30", name="测试机", note="实验室", group="B组")
    fakes = [FakeFTP(), FakeFTP(), FakeFTP()]
    win, _cfg = _make_window(tmp, [d1, d2, d3], fakes)
    try:
        win._set_device_checked(d1.id, True)
        win._set_device_checked(d2.id, True)
        win.active_device_id = d1.id
        assert hasattr(win, "device_search_entry"), \
            "device search box missing"
        win.device_search_entry.setText("卧室")
        APP.processEvents()
        hidden = {d.id: win.device_widgets[d.id]["item"].isHidden()
                  for d in (d1, d2, d3)}
        assert hidden == {d1.id: True, d2.id: False, d3.id: True}, \
            f"filter 卧室 must show only 备用机: {hidden}"
        # Filtering never changes checks or the active device.
        assert win.device_checked[d1.id] is True
        assert win.device_checked[d2.id] is True
        assert win.active_device_id == d1.id
        win._on_device_search_changed("B组")
        APP.processEvents()
        hidden = {d.id: win.device_widgets[d.id]["item"].isHidden()
                  for d in (d1, d2, d3)}
        assert hidden == {d1.id: True, d2.id: True, d3.id: False}, \
            f"filter B组 must show only 测试机: {hidden}"
        win.device_search_entry.setText("")
        APP.processEvents()
        assert not any(win.device_widgets[d.id]["item"].isHidden()
                       for d in (d1, d2, d3)), \
            "clearing the filter must restore all rows"
    finally:
        _close_window(win)
    print("PASS B-M4 device search filters by name/note/group; checks "
          "and the active device are untouched; clearing restores all")


# ---------------------------------------------------------------- B-M5
def test_b_m5_scan_new_device_highlight():
    # Dialog side: known vs new servers are labelled.
    dlg = LanScanDialog(
        None, "192.168.101.", lambda *a, **k: None,
        lambda s, p: None, lambda *a: None,
        known_keys={("192.168.101.10", 2121)})
    try:
        dlg._handle_found(
            types.SimpleNamespace(host="192.168.101.10", port=2121,
                                  banner=""), "192.168.101.")
        dlg._handle_found(
            types.SimpleNamespace(host="192.168.101.20", port=2121,
                                  banner=""), "192.168.101.")
        items = [dlg.found_list.item(i).text()
                 for i in range(dlg.found_list.count())]
        assert any("192.168.101.10" in t and "已在列表中" in t
                   for t in items), f"known server not labelled: {items}"
        assert any("192.168.101.20" in t and "新发现" in t
                   for t in items), f"new server not labelled: {items}"
    finally:
        dlg.close()
        dlg.deleteLater()
    # Main-window side: a scan-found device is marked 新发现 for
    # the session; an already-known one is not.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win._scan_known_keys = {("192.168.101.10", 2121)}
        win._scan_new_device_ids = set()
        win._on_lan_found(
            types.SimpleNamespace(host="192.168.101.20", port=2121),
            "192.168.101.")
        new_dev = next((d for d in win.devices
                        if d.host == "192.168.101.20"), None)
        assert new_dev is not None, "new server must be added"
        assert new_dev.id in win._scan_new_device_ids, \
            "new device must be in _scan_new_device_ids"
        assert "新发现" in win._device_status_label(new_dev.id), \
            "new device row must show 新发现"
        win._on_lan_found(
            types.SimpleNamespace(host="192.168.101.10", port=2121),
            "192.168.101.")
        assert len([d for d in win.devices
                    if d.host == "192.168.101.10"]) == 1, \
            "known server must not be added twice"
        assert device.id not in win._scan_new_device_ids, \
            "known device must not be marked 新发现"
    finally:
        _close_window(win)
    print("PASS B-M5 scan results mark new devices 新发现 and known "
          "ones 已在列表中, in the dialog and in the device list")


# ---------------------------------------------------------------- B-M6
def test_b_m6_ip_changed_marker():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        # NOTE: _make_window reloads devices from JSON, so the live
        # object is win.devices[0], not the `device` built above.
        wdev = next(d for d in win.devices if d.id == device.id)
        wdev.last_seen_ip = "192.168.101.99"
        win._rebuild_device_list()
        APP.processEvents()
        addr = win.device_widgets[wdev.id]["addr_label"].text()
        assert "IP 已变" in addr and "192.168.101.99" in addr, \
            f"addr label must show IP 已变（上次 192.168.101.99）: {addr!r}"
        if not hasattr(Device, "last_seen_ip"):
            _fallback("B-M6", "core Device has no last_seen_ip field — "
                      "setattr on the instance")
        # One-click update: host switches to the last-seen IP and
        # the marker clears itself.
        win._update_device_ip_from_last_seen(wdev)
        APP.processEvents()
        assert wdev.host == "192.168.101.99", \
            f"host must update to the last-seen IP: {wdev.host}"
        addr = win.device_widgets[wdev.id]["addr_label"].text()
        assert "IP 已变" not in addr, \
            f"marker must clear once host == last_seen_ip: {addr!r}"
    finally:
        _close_window(win)
    print("PASS B-M6 device row shows IP 已变（上次 …） and one-click "
          "update switches the device to its last-seen IP")


# ---------------------------------------------------------------- B-M7
def _tcp_220_server(port):
    """A tiny TCP server that answers one 220 greeting per
    connection, then closes. Returns (thread, stop_event)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(8)
    srv.settimeout(0.2)
    stop = threading.Event()

    def _serve():
        while not stop.is_set():
            try:
                conn, _addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.sendall(b"220 Fake FTP\r\n")
            except OSError:
                pass
            finally:
                conn.close()
        srv.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return thread, stop


def test_b_m7_probe_ports():
    # Helper: the first 220 wins; both dead says so per port.
    srv_thread, srv_stop = _tcp_220_server(0)
    # Bind an ephemeral port first, then rebind the server to it —
    # simpler: ask the OS for a free port, then start the server.
    srv_stop.set()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    _t, stop = _tcp_220_server(free_port)
    try:
        port, details = probe_ftp_ports(
            "127.0.0.1", ports=(free_port, 2121))
        assert port == free_port, \
            f"first 220 port must win, got {port}: {details}"
        assert any("220" in d for d in details), \
            f"details must mention the 220 greeting: {details}"
        port2, details2 = probe_ftp_ports(
            "127.0.0.1", ports=(59991, 59992))
        assert port2 is None, f"both dead must return None: {port2}"
        joined = "；".join(details2)
        assert "59991" in joined and "59992" in joined, \
            f"both-fail details must name both ports: {details2}"
    finally:
        stop.set()
    # Dialog: probe button + result label; a server on 2121 fills
    # the port spinbox in. (2121 is >1024 so an unprivileged bind
    # works; if something else already holds it, skip that part.)
    try:
        _t2121, stop2121 = _tcp_220_server(2121)
        have_2121 = True
    except OSError:
        have_2121 = False
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        dlg = DeviceDialog(win, device, ["127.0.0."])
        try:
            assert dlg.probe_btn.text() == "探测端口", \
                "device dialog must have a 探测端口 button"
            dlg.prefix_combo.setCurrentText("127.0.0.")
            dlg.suffix_edit.setText("1")
            dlg._on_probe_ports()
            if have_2121:
                assert _pump_wait(
                    lambda: "端口 2121 可用" in dlg.probe_label.text(),
                    timeout=10.0), \
                    f"probe must report 2121 usable: " \
                    f"{dlg.probe_label.text()!r}"
                assert dlg.port_spin.value() == 2121, \
                    "probe must fill the port spinbox with 2121"
            else:
                _skip("B-M7 dialog success path",
                      "port 2121 already in use in this VM")
        finally:
            dlg.close()
            dlg.deleteLater()
    finally:
        if have_2121:
            stop2121.set()
        _close_window(win)
    print("PASS B-M7 port probe tries 2121 then 21, first 220 wins, "
          "both-dead names both ports; dialog fills the port in")


# ---------------------------------------------------------------- B-M8
def test_b_m8_backup_restore_offer():
    tmp = Path(tempfile.mkdtemp())
    device = _device("device_bak", "10", name="备份机")
    # A valid backup file (a real ConfigManager save).
    bak_src = tmp / "backup.json"
    cfg_b = ConfigManager(bak_src)
    cfg_b.load()
    cfg_b.save([device])
    shutil.copyfile(bak_src, tmp / "devices.json.bak.1")
    # A corrupt main config.
    (tmp / "devices.json").write_text("{not json", encoding="utf-8")
    calls, patcher = _mock_msgbox()
    try:
        # Do NOT pre-load: MainWindow.__init__ loads once, and a
        # second load would see the isolated file gone, rebuild
        # defaults and clear load_warning.
        win = MainWindow(ConfigManager(tmp / "devices.json"), tmp)
        assert win.config_manager.load_warning, \
            "corrupt config must set load_warning"
        assert (tmp / "devices.json.bak.1").exists()
        # The offer fires after the window is shown (singleShot 0);
        # the load_warning dialog was already mocked away.
        assert _pump_wait(
            lambda: any("备份" in q for q in calls["question"]),
            timeout=5.0), \
            f"backup restore offer must appear: {calls}"
        APP.processEvents()
        assert len(win.devices) == 1 and win.devices[0].name == "备份机", \
            f"devices must be restored from the backup: {win.devices}"
    finally:
        patcher.stop()
        try:
            win.close()
        except Exception:
            pass
        APP.processEvents()
    # No backup -> no offer, no crash.
    tmp2 = Path(tempfile.mkdtemp())
    (tmp2 / "devices.json").write_text("{not json", encoding="utf-8")
    calls2, patcher2 = _mock_msgbox()
    try:
        win2 = MainWindow(ConfigManager(tmp2 / "devices.json"), tmp2)
        APP.processEvents()
        time.sleep(0.3)
        APP.processEvents()
        assert not any("备份" in q for q in calls2["question"]), \
            f"no backup must mean no offer: {calls2}"
    finally:
        patcher2.stop()
        try:
            win2.close()
        except Exception:
            pass
        APP.processEvents()
    # Clean config -> no offer either.
    tmp3 = Path(tempfile.mkdtemp())
    dev3 = _device()
    fake3 = FakeFTP()
    win3, _cfg3 = _make_window(tmp3, [dev3], [fake3])
    calls3, patcher3 = _mock_msgbox()
    try:
        APP.processEvents()
        time.sleep(0.3)
        APP.processEvents()
        assert not any("备份" in q for q in calls3["question"]), \
            f"clean config must not offer a restore: {calls3}"
    finally:
        patcher3.stop()
        _close_window(win3)
    print("PASS B-M8 corrupt config + intact backup offers a restore "
          "after the window shows; no backup or clean config asks nothing")


# ---------------------------------------------------------------- B-M9
def test_b_m9_list_retry_once():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.bin"] = b"a" * 10
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        # Pick an error text the classifier calls transient.
        transient = None
        for candidate in (ConnectionResetError("connection reset by peer"),
                          TimeoutError("timed out"),
                          ConnectionError("连接断开")):
            cat, _hint = win._classify(str(candidate))
            if cat in ("断线", "超时"):
                transient = candidate
                break
        assert transient is not None, "no transient error text found"
        entry = RemoteFile("a.bin", 10, "", False, rel_path="a.bin")
        calls_made = []
        orig_list = win._list_remote_files

        def fail_once(conn, remote_dir):
            calls_made.append(1)
            if len(calls_made) == 1:
                raise transient
            return [entry]

        win._list_remote_files = fail_once
        win._list_remote_worker(device, REMOTE_ROOT)
        assert _pump_wait(
            lambda: any(f.name == "a.bin" for f in win.remote_files),
            timeout=10.0), "transient list failure must be retried once"
        assert len(calls_made) == 2, \
            f"list must be attempted exactly twice, got {len(calls_made)}"
        assert "读取失败" not in win.statusBar().currentMessage(), \
            "a retried-away failure must not show as a failure"
        # Non-transient errors are never retried.
        calls_made.clear()
        win.remote_files = []

        def fail_auth(conn, remote_dir):
            calls_made.append(1)
            raise RuntimeError("认证失败：密码错误")

        win._list_remote_files = fail_auth
        win._list_remote_worker(device, REMOTE_ROOT)
        assert _pump_wait(
            lambda: "读取失败" in win.statusBar().currentMessage(),
            timeout=10.0), "non-transient failure must be shown"
        assert len(calls_made) == 1, \
            f"non-transient failure must not be retried: {len(calls_made)}"
        win._list_remote_files = orig_list
    finally:
        _close_window(win)
    print("PASS B-M9 transient remote-list failure is quietly retried "
          "once; non-transient failure shows at once, never retried")


# ---------------------------------------------------------------- B-M10
def test_b_m10_queue_export_import():
    tmp = Path(tempfile.mkdtemp())
    dev_a = _device("device_a", "10", name="主力机")
    dev_b = _device("device_b", "20", name="备用机")
    fake_a = FakeFTP()
    fake_b = FakeFTP()
    fake_a.files["down.bin"] = b"d" * 2048
    win, _cfg = _make_window(tmp, [dev_a, dev_b], [fake_a, fake_b])
    calls, patcher = _mock_msgbox()
    try:
        win._set_device_checked(dev_a.id, True)
        win._set_device_checked(dev_b.id, True)
        # Seed one waiting upload, one paused upload, one download.
        item1, path1 = _add_file(win, tmp, "exp1.bin", size=1024)
        item2, path2 = _add_file(win, tmp, "exp2.bin", size=2048)
        t1 = TransferTask(
            task_id="exp-task-1", direction="upload",
            device_id=dev_a.id, device_name=dev_a.display_name,
            local_path=str(path1), remote_path=REMOTE_ROOT + "exp1.bin",
            size=1024, status="等待", local_file_id=item1.id,
            local_mtime=path1.stat().st_mtime)
        t2 = TransferTask(
            task_id="exp-task-2", direction="upload",
            device_id=dev_a.id, device_name=dev_a.display_name,
            local_path=str(path2), remote_path=REMOTE_ROOT + "exp2.bin",
            size=2048, status="已暂停", local_file_id=item2.id,
            local_mtime=path2.stat().st_mtime)
        t2.paused = True
        t3 = TransferTask(
            task_id="exp-task-3", direction="download",
            device_id=dev_a.id, device_name=dev_a.display_name,
            local_path=str(tmp / "down.bin"),
            remote_path=REMOTE_ROOT + "down.bin",
            size=2048, status="等待", local_mtime=0)
        for t in (t1, t2, t3):
            win.engine.tasks[t.task_id] = t
        # Export.
        export_path = tmp / "queue-export.json"
        with mock.patch.object(
                QFileDialog, "getSaveFileName",
                return_value=(str(export_path), "JSON 文件 (*.json)")):
            win._export_queue()
        assert export_path.exists(), "export must write the file"
        text = export_path.read_text(encoding="utf-8")
        assert "password" not in text.lower(), \
            "exported queue must never contain a password"
        data = json.loads(text)
        assert data.get("version") == 1 and len(data["tasks"]) == 3, \
            f"export must hold 3 tasks: {data}"
        for rec in data["tasks"]:
            for key in ("local_path", "direction", "target_host",
                        "target_port", "target_dir", "conflict_policy"):
                assert key in rec, f"export record missing {key}: {rec}"
        # Import: matched device + missing file + unmatched host
        # (picker) + download.
        imp1 = tmp / "imp1.bin"
        imp1.write_bytes(b"i" * 512)
        imp3 = tmp / "imp3.bin"
        imp3.write_bytes(b"j" * 512)
        dl_dest = tmp / "dl" / "down.bin"
        dl_dest.parent.mkdir(parents=True, exist_ok=True)
        dl_dest.write_bytes(b"")  # destination must exist to enqueue
        import_data = {"version": 1, "tasks": [
            {"local_path": str(imp1), "direction": "upload",
             "target_host": dev_a.host, "target_port": dev_a.port,
             "target_dir": REMOTE_ROOT + "imp1.bin",
             "conflict_policy": "rename", "is_dir": False, "size": 512},
            {"local_path": str(tmp / "gone.bin"), "direction": "upload",
             "target_host": dev_a.host, "target_port": dev_a.port,
             "target_dir": REMOTE_ROOT + "gone.bin",
             "conflict_policy": "", "is_dir": False, "size": 100},
            {"local_path": str(imp3), "direction": "upload",
             "target_host": "192.168.101.99", "target_port": 2121,
             "target_dir": REMOTE_ROOT + "imp3.bin",
             "conflict_policy": "", "is_dir": False, "size": 512},
            {"local_path": str(dl_dest), "direction": "download",
             "target_host": dev_a.host, "target_port": dev_a.port,
             "target_dir": REMOTE_ROOT + "down.bin",
             "conflict_policy": "", "is_dir": False, "size": 2048},
        ]}
        import_path = tmp / "queue-import.json"
        import_path.write_text(json.dumps(import_data, ensure_ascii=False),
                               encoding="utf-8")
        with mock.patch.object(
                QFileDialog, "getOpenFileName",
                return_value=(str(import_path), "JSON 文件 (*.json)")), \
             mock.patch.object(
                 QInputDialog, "getItem",
                 return_value=(dev_b.display_name, True)):
            win._import_queue()
        assert _pump_wait(
            lambda: any(t.local_path == str(imp1)
                        and t.device_id == dev_a.id
                        for t in win.engine.tasks.values()),
            timeout=10.0), "matched-device upload must be imported"
        assert _pump_wait(
            lambda: any(t.local_path == str(imp3)
                        and t.device_id == dev_b.id
                        for t in win.engine.tasks.values()),
            timeout=10.0), "unmatched device must fall back to the picked device"
        assert any(t.direction == "download"
                   and t.remote_path == REMOTE_ROOT + "down.bin"
                   for t in win.engine.tasks.values()), \
            "download record must be imported"
        attention = [x for x in win.local_files if x.status == "attention"]
        assert any("gone.bin" in x.path for x in attention), \
            f"missing local file must become a 待注意 row: {attention}"
        assert any("待注意" in i for i in calls["information"]), \
            f"import summary must mention 待注意: {calls}"
    finally:
        patcher.stop()
        _close_window(win)
    print("PASS B-M10 queue export/import round-trips (no passwords); "
          "missing files become 待注意 rows; unmatched device asks "
          "the user to pick a checked device")


# ---------------------------------------------------------------- B-M10 (cross-UI)
def test_b_m10_import_tk_format():
    """v8 B-M10 (integration): a manifest written by Tk (kind +
    device_host/device_port + remote_rel_path, upload + download)
    must import into Qt — the two UIs share one format. The upload
    keeps its remote subfolder, and the download lands at the
    recorded destination even though that file does not exist yet
    (a pending download's destination is normally absent)."""
    tmp = Path(tempfile.mkdtemp())
    dev_a = _device("device_a", "10", name="主力机")
    fake_a = FakeFTP()
    fake_a.files["down.bin"] = b"d" * 2048
    win, _cfg = _make_window(tmp, [dev_a], [fake_a])
    calls, patcher = _mock_msgbox()
    try:
        win._set_device_checked(dev_a.id, True)
        imp1 = tmp / "imp1.bin"
        imp1.write_bytes(b"i" * 512)
        manifest = {"version": 1, "kind": "winftpx-queue",
                    "exported_at": "2026-11-29 00:00:00",
                    "tasks": [
                        {"direction": "upload",
                         "local_path": str(imp1),
                         "remote_rel_path": "sub/imp1.bin",
                         "remote_dir": "sub",
                         "device_host": dev_a.host,
                         "device_port": dev_a.port,
                         "conflict_policy": "rename"},
                        {"direction": "download",
                         "local_path": str(tmp / "dl" / "down.bin"),
                         "remote_rel_path": "down.bin",
                         "remote_dir": "",
                         "device_host": dev_a.host,
                         "device_port": dev_a.port,
                         "conflict_policy": "",
                         "is_dir": False, "size": 2048},
                    ]}
        import_path = tmp / "tk-format.json"
        import_path.write_text(json.dumps(manifest, ensure_ascii=False),
                               encoding="utf-8")
        with mock.patch.object(
                QFileDialog, "getOpenFileName",
                return_value=(str(import_path), "JSON 文件 (*.json)")):
            win._import_queue()
        item = next(
            (x for x in win.local_files
             if x.path == str(imp1)), None)
        assert item is not None, "Tk-format upload must be imported"
        assert getattr(item, "remote_rel_path", "") == "sub/imp1.bin", \
            f"imported upload must keep its remote subfolder: {item!r}"
        assert _pump_wait(
            lambda: any(t.direction == "upload"
                        and t.device_id == dev_a.id
                        and t.remote_path == REMOTE_ROOT + "sub/imp1.bin"
                        for t in win.engine.tasks.values()),
            timeout=10.0), "imported upload must reach the engine"
        assert _pump_wait(
            lambda: any(t.direction == "download"
                        and t.remote_path == REMOTE_ROOT + "down.bin"
                        and t.local_path == str(tmp / "dl" / "down.bin")
                        for t in win.engine.tasks.values()),
            timeout=10.0), "imported download must be enqueued at the " \
                            "recorded destination"
        assert _pump_wait(
            lambda: (tmp / "dl" / "down.bin").exists()
            and (tmp / "dl" / "down.bin").read_bytes() == b"d" * 2048,
            timeout=15.0), "imported download must actually land"
        # And this side's export now writes the same canonical format.
        # (Seed a paused task: the live imports finish in milliseconds,
        # so nothing would be left to export by the time we get here.)
        t_paused = TransferTask(
            task_id="exp-paused-1", direction="upload",
            device_id=dev_a.id, device_name=dev_a.display_name,
            local_path=str(imp1), remote_path=REMOTE_ROOT + "sub/imp1.bin",
            size=512, status="已暂停", local_file_id=item.id,
            local_mtime=imp1.stat().st_mtime)
        t_paused.paused = True
        win.engine.tasks[t_paused.task_id] = t_paused
        export_path = tmp / "qt-export.json"
        with mock.patch.object(
                QFileDialog, "getSaveFileName",
                return_value=(str(export_path), "JSON 文件 (*.json)")):
            win._export_queue()
        data = json.loads(export_path.read_text(encoding="utf-8"))
        assert data.get("kind") == "winftpx-queue", data
        assert len(data["tasks"]) == 1, data
        rec = data["tasks"][0]
        assert rec.get("device_host") == dev_a.host, rec
        assert rec.get("remote_rel_path") == "sub/imp1.bin", rec
    finally:
        patcher.stop()
        _close_window(win)
    print("PASS B-M10 Qt imports a Tk-format manifest (upload keeps "
          "its subfolder; download lands at the recorded destination); "
          "Qt export writes the same canonical format")


# ---------------------------------------------------------------- C-S1
def test_c_s1_paused_expiry_marker():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    _item_id, task_id, _path = _seed_paused_queue(tmp, device, fake)
    win, _cfg = _make_window(tmp, [device], [fake])
    calls, patcher = _mock_msgbox(question_answer=QMessageBox.No)
    try:
        item = next((x for x in win.local_files if x.id == _item_id), None)
        assert item is not None, "restored paused row missing"
        assert item.status == "paused", f"restored row must be paused: {item.status}"
        # Simulate 7 days paused (temp_max_age_days = 7, so the
        # breakpoint expires within a day).
        win._paused_since[task_id] = time.time() - 7 * 86400
        win._refresh_queue_row(item)
        APP.processEvents()
        status = _queue_status_text(win, item)
        assert status is not None and "断点将失效" in status, \
            f"paused row near expiry must be marked: {status!r}"
        # Resume asks first; answering No keeps the task paused.
        win._resume_local_file(item.id)
        assert any("断点将失效" in q for q in calls["question"]), \
            f"resume must warn about the expiring breakpoint: {calls}"
        task = win.engine.tasks.get(task_id)
        assert task is not None and task.paused, \
            "answering No must leave the task paused"
        # Answering Yes resumes for real.
        calls["question"].clear()
        patcher.stop()
        calls, patcher = _mock_msgbox(question_answer=QMessageBox.Yes)
        win._resume_local_file(item.id)
        assert _pump_wait(lambda: item.status == "done", timeout=15.0), \
            f"resumed task never finished: {item.status}"
    finally:
        patcher.stop()
        _close_window(win)
    print("PASS C-S1 paused row near temp expiry is marked 断点将失效; "
          "resume warns first and only continues on Yes")


# ---------------------------------------------------------------- C-S2
def test_c_s2_per_device_download_dir():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["down.bin"] = b"d" * 4096
    win, _cfg = _make_window(tmp, [device], [fake])
    calls, patcher = _mock_msgbox()
    try:
        # NOTE: _make_window reloads devices from JSON, so the live
        # object is win.devices[0], not the `device` built above.
        wdev = next(d for d in win.devices if d.id == device.id)
        win._download_dir = str(tmp / "global_dl")
        # Per-device dir wins over the global one.
        wdev.last_download_dir = str(tmp / "per_device_dl")
        assert win._download_dir_for(wdev) == str(tmp / "per_device_dl"), \
            "per-device download dir must win over the global one"
        wdev.last_download_dir = ""
        assert win._download_dir_for(wdev) == str(tmp / "global_dl"), \
            "without a per-device dir the global one must be used"
        # End to end: picking a folder remembers it on the device.
        win.active_device_id = wdev.id
        win.remote_files = [_remote_entry(fake, "down.bin")]
        win._rebuild_remote_table()
        APP.processEvents()
        win._set_remote_row_checked("down.bin", True)
        chosen = tmp / "chosen"
        with mock.patch.object(
                QFileDialog, "getExistingDirectory",
                return_value=str(chosen)):
            win._download_selected_to_dir()
        assert _pump_wait(
            lambda: (chosen / "down.bin").exists(), timeout=15.0), \
            "download to the chosen dir never landed"
        assert getattr(wdev, "last_download_dir", "") == str(chosen), \
            "chosen dir must be remembered on the device"
        assert win._download_dir_for(wdev) == str(chosen), \
            "remembered per-device dir must be used next time"
    finally:
        patcher.stop()
        _close_window(win)
    print("PASS C-S2 per-device download dir wins over the global one; "
          "picking a folder remembers it on the device")


# ---------------------------------------------------------------- C-S3
def test_c_s3_checked_total():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files = {"a.bin": b"a" * 1000, "b.bin": b"b" * 2000,
                  "dir/c.bin": b"c" * 4000}
    fake.dirs = {"dir"}
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        win.remote_files = [
            RemoteFile("a.bin", 1000, "", False, rel_path="a.bin"),
            RemoteFile("b.bin", 2000, "", False, rel_path="b.bin"),
            RemoteFile("dir", 0, "", True, rel_path="dir"),
        ]
        win._rebuild_remote_table()
        APP.processEvents()
        win._set_remote_row_checked("a.bin", True)
        APP.processEvents()
        assert "1.0 KB" in win.checked_total_label.text() or \
            format_size(1000) in win.checked_total_label.text(), \
            f"one checked file must show its size: " \
            f"{win.checked_total_label.text()!r}"
        win._set_remote_row_checked("b.bin", True)
        win._set_remote_row_checked("dir", True)
        # The folder size is fetched in a worker — the label says
        # 正在统计… synchronously, before the worker answers.
        assert "正在统计…" in win.checked_total_label.text(), \
            f"folder check must show 正在统计… first: " \
            f"{win.checked_total_label.text()!r}"
        assert _pump_wait(
            lambda: format_size(7000) in win.checked_total_label.text(),
            timeout=10.0), \
            f"checked total must reach 1000+2000+4000: " \
            f"{win.checked_total_label.text()!r}"
        win._set_remote_row_checked("a.bin", False)
        win._set_remote_row_checked("b.bin", False)
        win._set_remote_row_checked("dir", False)
        assert _pump_wait(
            lambda: win.checked_total_label.text() == "",
            timeout=5.0), "unchecking everything must clear the label"
    finally:
        _close_window(win)
    print("PASS C-S3 checked total shows file sizes instantly, "
          "正在统计… while a folder is measured, then the real total")


# ---------------------------------------------------------------- C-S4
def test_c_s4_queue_drag_reorder():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_chunk_delay = 0.5  # first upload stays "传输中"
    win, _cfg = _make_window(tmp, [device], [fake])
    calls, patcher = _mock_msgbox()
    try:
        win.active_device_id = device.id
        win._set_device_checked(device.id, True)
        items = []
        for name in ("f1.bin", "f2.bin", "f3.bin"):
            item, _p = _add_file(win, tmp, name, size=65536)
            item.checked = True
            items.append(item)
        win._rebuild_queue_table()
        APP.processEvents()
        win.upload_from_queue()
        f1, f2, f3 = items

        def _tasks(item):
            return win._item_engine_tasks(item)

        assert _pump_wait(
            lambda: any(t.status == "传输中" for t in _tasks(f1))
            and all(t.status == "等待" for t in _tasks(f2))
            and all(t.status == "等待" for t in _tasks(f3)),
            timeout=10.0), "expected f1 transferring, f2/f3 waiting"
        # Simulate the drag: the view order becomes f3, f2, f1
        # (swap the row ids the handler reads from the table).
        row0 = win.queue_table.item(0, 1)
        row2 = win.queue_table.item(2, 1)
        d0, d2 = row0.data(Qt.UserRole), row2.data(Qt.UserRole)
        row0.setData(Qt.UserRole, d2)
        row2.setData(Qt.UserRole, d0)
        win._on_queue_rows_moved(None, 2, 2, None, 0)
        assert [x.id for x in win.local_files] == \
            [f3.id, f2.id, f1.id], \
            f"local_files must follow the dragged view order: " \
            f"{[x.name if hasattr(x, 'name') else x.path for x in win.local_files]}"
        queue = win.engine.device_queues[device.id].queue
        waiting = [t.local_file_id for t in list(queue)]
        assert waiting == [f3.id, f2.id], \
            f"engine queue must follow the view order: {waiting}"
        fake.stor_chunk_delay = 0.0
        assert _pump_wait(
            lambda: all(x.status == "done" for x in items),
            timeout=20.0), "all three uploads must still finish"
    finally:
        patcher.stop()
        fake.stor_chunk_delay = 0.0
        _close_window(win)
    print("PASS C-S4 queue drag reorder syncs the view order into "
          "local_files and the engine's per-device queue")


# ---------------------------------------------------------------- C-S5
def test_c_s5_completion_sound():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    calls, patcher = _mock_msgbox()
    try:
        assert win._completion_sound_enabled() is False, \
            "completion sound must default to off"
        win._set_device_checked(device.id, True)
        beeps = []
        win._play_completion_sound = lambda: beeps.append(1)
        win.config_manager.settings["completion_sound"] = True
        item1, _p1 = _add_file(win, tmp, "s1.bin", size=1024)
        item1.checked = True
        win.upload_from_queue()
        assert _pump_wait(lambda: item1.status == "done", timeout=15.0), \
            "first upload never finished"
        assert _pump_wait(lambda: len(beeps) == 1, timeout=5.0), \
            f"enabled sound must beep once per finished batch: {beeps}"
        win.config_manager.settings["completion_sound"] = False
        item2, _p2 = _add_file(win, tmp, "s2.bin", size=1024)
        item2.checked = True
        win.upload_from_queue()
        assert _pump_wait(lambda: item2.status == "done", timeout=15.0), \
            "second upload never finished"
        time.sleep(0.3)
        APP.processEvents()
        assert len(beeps) == 1, \
            f"disabled sound must not beep again: {beeps}"
    finally:
        patcher.stop()
        _close_window(win)
    print("PASS C-S5 completion sound beeps once per finished batch "
          "when enabled (trigger only — the VM cannot hear it), "
          "silent when disabled; default off")


# ---------------------------------------------------------------- C-S6
def test_c_s6_settings_tabs():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        dlg = RuntimeSettingsDialog(
            win, dict(_cfg.runtime_settings), False, "rename",
            speed_limit_kbps=100,
            retry_download_attempts=3, retry_upload_attempts=2,
            retry_backoff_seconds=0.5, follow_system_theme=True,
            temp_max_age_days=7, trash_max_age_days=30,
            trash_max_total_mb=2048, stall_timeout_seconds=30,
            completion_sound=True)
        try:
            from PySide6.QtWidgets import QTabWidget
            tabs = dlg.findChild(QTabWidget)
            assert tabs is not None, "settings dialog must use tabs"
            assert tabs.count() == 3, \
                f"settings dialog must have 3 tabs: {tabs.count()}"
            titles = [tabs.tabText(i) for i in range(tabs.count())]
            assert titles == ["传输", "回收站", "界面"], \
                f"tab titles must be 传输/回收站/界面: {titles}"
            assert dlg.completion_sound() is True, \
                "sound toggle must round-trip True"
            assert dlg.speed_limit_kbps() == 100, \
                "existing fields must survive the tab rework"
            assert dlg.stall_timeout_seconds() == 30
            assert dlg.trash_max_age_days() == 30
            assert dlg.follow_system_theme() is True
            dlg.sound_check.setChecked(False)
            assert dlg.completion_sound() is False, \
                "sound toggle must round-trip False"
        finally:
            dlg.close()
            dlg.deleteLater()
        # Wiring: accepting the dialog writes the toggle into settings.
        calls, patcher = _mock_msgbox()
        try:
            class _StubDialog:
                def __init__(self, *a, **k):
                    pass

                def exec(self):
                    return QDialog.Accepted

                def values(self):
                    return dict(_cfg.runtime_settings)

                def reduce_motion(self):
                    return False

                def conflict_policy(self):
                    return "rename"

                def speed_limit_kbps(self):
                    return 0

                def retry_download_attempts(self):
                    return 2

                def retry_upload_attempts(self):
                    return 2

                def retry_backoff_seconds(self):
                    return 1.0

                def temp_max_age_days(self):
                    return 7

                def trash_max_age_days(self):
                    return 30

                def trash_max_total_bytes(self):
                    return 0

                def follow_system_theme(self):
                    return False

                def stall_timeout_seconds(self):
                    return 30

                def completion_sound(self):
                    return True

            with mock.patch.object(_mw, "RuntimeSettingsDialog",
                                   _StubDialog):
                win.show_runtime_settings_dialog()
            assert _cfg.settings.get("completion_sound") is True, \
                "accepting the settings dialog must store the toggle"
        finally:
            patcher.stop()
    finally:
        _close_window(win)
    print("PASS C-S6 settings dialog has 传输/回收站/界面 tabs, all "
          "fields intact, sound toggle round-trips and is stored")


# ---------------------------------------------------------------- C-S7
def test_c_s7_scan_shows_last_seen():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    device.last_seen = "2026-11-29 09:00"
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win._on_lan_found(
            types.SimpleNamespace(host="192.168.101.10", port=2121),
            "192.168.101.")
        label = win._device_status_label(device.id)
        assert "上次在线 2026-11-29 09:00" in label, \
            f"known device in scan results must show its last-seen: {label!r}"
    finally:
        _close_window(win)
    print("PASS C-S7 scan results show 上次在线 for a device the "
          "library already knew")


# ---------------------------------------------------------------- C-S9
def test_c_s9_startup_timings_logged():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    _FAKES[device.id] = fake
    devices_path = tmp / "devices.json"
    cfg = ConfigManager(devices_path)
    cfg.load()
    cfg.save([device])
    cfg2 = ConfigManager(devices_path)
    buf = io.StringIO()
    win = None
    try:
        with contextlib.redirect_stdout(buf):
            win = MainWindow(cfg2, tmp)
        APP.processEvents()
        assert "启动耗时" in buf.getvalue(), \
            "startup must log its timings (measure first, optimise later)"
    finally:
        if win is not None:
            _close_window(win)
    print("PASS C-S9 startup timings are logged (建 UI / 设备列表+"
          "队列恢复 / 总计)")


TESTS = [
    test_a_u1_disk_space_second_batch,
    test_a_u2_double_click_send,
    test_a_u3_stall_range_1_600,
    test_a_u4_save_config_returns_bool,
    test_b_m1_retarget_failed_task,
    test_b_m2_auto_refresh_on_reconnect,
    test_b_m3_clean_empty_folders,
    test_b_m4_device_search_filter,
    test_b_m5_scan_new_device_highlight,
    test_b_m6_ip_changed_marker,
    test_b_m7_probe_ports,
    test_b_m8_backup_restore_offer,
    test_b_m9_list_retry_once,
    test_b_m10_queue_export_import,
    test_b_m10_import_tk_format,
    test_c_s1_paused_expiry_marker,
    test_c_s2_per_device_download_dir,
    test_c_s3_checked_total,
    test_c_s4_queue_drag_reorder,
    test_c_s5_completion_sound,
    test_c_s6_settings_tabs,
    test_c_s7_scan_shows_last_seen,
    test_c_s9_startup_timings_logged,
]


def main():
    failed = 0
    for fn in TESTS:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"FAIL {fn.__name__}: {exc!r}")
            traceback.print_exc()
    # Teardown: dialogs connect signals to their own bound methods
    # and lambdas, which pins them in Shiboken's registry — the
    # cyclic GC cannot free them, so without this they outlive the
    # QApplication and the interpreter dies in C++ teardown
    # (SIGBUS/SIGSEGV, no Python frame). Delete every top-level
    # widget while the app still lives. (Real-app dialogs all have
    # the main window as parent and die with it; only the tests
    # create parentless dialogs.)
    try:
        import gc
        for w in list(QApplication.topLevelWidgets()):
            try:
                w.close()
                w.deleteLater()
            except Exception:
                pass
        APP.processEvents()
        time.sleep(0.1)
        APP.processEvents()
        gc.collect()
    except Exception:
        pass
    try:
        FTPConnection.connect = _ORIG_CONNECT
    except Exception:
        pass
    passed = len(TESTS) - failed
    print(f"\n{passed}/{len(TESTS)} v8 Qt smoke tests passed"
          + (f", {len(SKIPPED)} skipped" if SKIPPED else "")
          + (f", {len(FALLBACKS)} on UI fallback" if FALLBACKS else ""))
    for name in SKIPPED:
        print(f"  skipped: {name}")
    for name in FALLBACKS:
        print(f"  fallback: {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
