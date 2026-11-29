# -*- coding: utf-8 -*-
"""v7 Qt smoke tests (offscreen).

Covers the v7 Qt items as far as they can be driven headless:
A-11 thumbnail/transfer race, A-12 trash I/O off the GUI thread,
A-9 queue-row delete calls engine.remove_task, A-6 scoped
auto-resume, B-M2 download dir, B-M4 folder sizes, B-M5 trash
pruning, B-M6 "newer" policy, B-M7 queue move, B-M8 history
filters, B-M9 device import/export, B-M10 disk-space check,
C-S1 large preview, C-S3 type filter, C-S4 log viewer,
C-S5/S6 multi-prefix scan + custom ports, C-S7 match_path search,
C-S8 multi-level folders, C-S9 shortcuts, D-P2-2/2-3/2-4/2-5/2-7/
2-8/2-10.

Run:
    QT_QPA_PLATFORM=offscreen LD_LIBRARY_PATH=/home/hatch/qtdeb/usr/lib/x86_64-linux-gnu \
        /home/hatch/venv-pyside/bin/python tests/test_v7_qt_smoke.py

Each test uses its own temp dir (no shared ~/windows_ftp).
The FTP layer is the shared FakeFTP; FTPConnection.connect is
patched at class level for the whole run so every connection the
window opens (probes, transfers, listings) hits the fake.

v7 core APIs land in parallel: a test whose core API has not
landed yet SKIPs with a clear note instead of failing (the UI
falls back gracefully); the runner reports the skip count.
"""
import inspect
import json
import os
import sys
import tempfile
import threading
import time
import types
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt, QSettings
from PySide6.QtGui import QImage, QKeyEvent
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog,
                               QInputDialog, QMessageBox)

import winftpx.config as _config
from fake_ftp import FakeFTP, patch_connection
from winftpx.config import ConfigManager, REMOTE_ROOT
from winftpx.ftp_client import FTPConnection, FTPConnectionManager
from winftpx.history import HistoryManager
from winftpx.models import (Device, HistoryRecord, LocalFileItem,
                            RemoteFile, TransferTask)
from winftpx.qt_app import main_window as _mw
from winftpx.qt_app.dialogs import (
    DeviceDialog, HistoryDialog, LanScanDialog, LogViewerDialog,
    MoveRemoteDialog, RuntimeSettingsDialog, TrashDialog)
from winftpx.qt_app.main_window import MainWindow
from winftpx.transfer import TransferEngine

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


def _skip(name, reason):
    SKIPPED.append(name)
    print(f"SKIP {name} ({reason})")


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


def _jpeg_bytes(tmp: Path, name="pic.jpg"):
    image = QImage(16, 16, QImage.Format_RGB32)
    image.fill(Qt.red)
    path = tmp / name
    assert image.save(str(path), "JPG")
    return path.read_bytes()


def _slow_retr(fake, delay):
    """Make FakeFTP RETR take `delay` seconds while holding the
    connection. The delay must sit INSIDE the transfer, so the v7
    core's transfer_active flag is held for the whole time — a
    wrapper that sleeps before calling download() would not hold
    the flag and would not exercise the race at all (verified
    2026-11-29: with the wrapper the upload succeeds trivially;
    with slow RETR it failed with "连接正忙于传输" until the UI
    learned to stop thumbnails before enqueueing)."""
    orig = fake.retrbinary

    def slow(cmd, cb, blocksize=8192, rest=None):
        time.sleep(delay)
        return orig(cmd, cb, blocksize, rest)

    fake.retrbinary = slow
    return orig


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

    def _question(*args, **kwargs):
        calls["question"].append(args[-1] if args else "")
        return question_answer

    def _warning(*args, **kwargs):
        calls["warning"].append(args[-1] if args else "")
        return QMessageBox.Ok

    def _critical(*args, **kwargs):
        calls["critical"].append(args[-1] if args else "")
        return QMessageBox.Ok

    def _information(*args, **kwargs):
        calls["information"].append(args[-1] if args else "")
        return QMessageBox.Ok

    patcher = mock.patch.multiple(
        QMessageBox, question=_question, warning=_warning,
        critical=_critical, information=_information)
    patcher.start()
    return calls, patcher


# ---------------------------------------------------------------- A-11
def test_a11_thumb_transfer_race():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["pic.jpg"] = _jpeg_bytes(tmp)
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        entry = RemoteFile("pic.jpg", len(fake.files["pic.jpg"]), "",
                           False, rel_path="pic.jpg")
        conn = win.connections.get(device.id)
        # The 0.8 s RETR delay holds transfer_active for the whole
        # download — the upload must wait it out, not fail on it.
        orig_retr = _slow_retr(fake, 0.8)
        # 1) A slow thumbnail download is in flight when a real
        # transfer starts: the transfer must still complete with
        # the right bytes, and nothing may crash or pop an error.
        win._request_thumbnails(device, REMOTE_ROOT, [entry])
        assert _pump_wait(lambda: win._thumb_running == 1, timeout=5.0), \
            "thumbnail worker never started"
        item, _path = _add_file(win, tmp, "up.bin", size=64 * 1024)
        win._set_device_checked(device.id, True)
        win.upload_from_queue()
        assert _pump_wait(lambda: item.status == "done", timeout=20.0), \
            f"upload never finished during thumbnail download: {item.status}"
        assert fake.files.get("up.bin") == b"x" * (64 * 1024), \
            "upload content wrong after thumbnail race"
        fake.retrbinary = orig_retr
        # 2) The reverse direction: a thumbnail download that hits
        # "连接正忙" is a quiet skip — no dialog, no stuck worker.
        calls, patcher = _mock_msgbox()
        try:
            def busy_download(remote, local_path, *args, **kwargs):
                raise RuntimeError("连接正忙于传输")

            conn.download = busy_download
            win._request_thumbnails(device, REMOTE_ROOT, [entry])
            assert _pump_wait(lambda: win._thumb_running == 0, timeout=5.0), \
                "thumbnail worker stuck after busy error"
            assert not calls["warning"] and not calls["critical"], \
                f"busy thumbnail must not pop an error: {calls}"
        finally:
            patcher.stop()
    finally:
        _close_window(win)
    print("PASS A-11 real transfer + slow thumbnail download in parallel; "
          "busy thumbnail download is a quiet skip")


# ---------------------------------------------------------------- A-12
def test_a12_delete_large_file_ui_responsive():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["big.bin"] = b"b" * (5 * 1024 * 1024)
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        conn = win.connections.get(device.id)
        orig_download = conn.download

        def slow_download(remote, local_path, *args, **kwargs):
            time.sleep(1.2)
            return orig_download(remote, local_path, *args, **kwargs)

        conn.download = slow_download
        entry = RemoteFile("big.bin", len(fake.files["big.bin"]), "",
                           False, rel_path="big.bin")
        fired = []
        from PySide6.QtCore import QTimer
        QTimer.singleShot(200, lambda: fired.append(time.monotonic()))
        started = time.monotonic()
        calls, patcher = _mock_msgbox()
        try:
            win._delete_remote_entry_confirmed(device, entry)
            # The 200 ms timer must fire WHILE the 1.2 s backup is
            # still running — i.e. the GUI thread was never blocked.
            assert _pump_wait(lambda: bool(fired), timeout=5.0), \
                "timer never fired during the backup"
            assert "big.bin" in fake.files, \
                "backup finished before the timer fired — the UI was " \
                "not given a chance to prove it stayed responsive"
            assert _pump_wait(lambda: "big.bin" not in fake.files,
                              timeout=10.0), "remote file was not deleted"
        finally:
            patcher.stop()
        assert time.monotonic() - started >= 1.0, \
            "backup was suspiciously fast — the slow download did not run"
        entries = win._trash_dialog_entries()
        assert len(entries) == 1, f"trash should hold 1 entry: {entries}"
    finally:
        _close_window(win)
    print("PASS A-12 deleting a large file does not freeze the UI "
          "(timer fired mid-backup); backup + delete still land")


# ---------------------------------------------------------------- A-9
def test_a9_delete_paused_row_no_resurrect():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    local_file_id, task_id, _path = _seed_paused_queue(tmp, device, fake)
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        assert len(win.local_files) == 1, "paused row did not restore"
        item = win.local_files[0]
        win.remove_specific_local_file(item.id)
        assert not win.local_files, "row still in the queue"
        assert task_id not in win.engine.tasks, \
            "engine task not removed — the row would resurrect"
        win.close()
        APP.processEvents()
    finally:
        _close_window(win)
    # Reopen on the same data dir: the deleted row must not come back.
    fake2 = FakeFTP()
    win2, _cfg2 = _make_window(tmp, [device], [fake2])
    try:
        assert len(win2.local_files) == 0, \
            f"deleted paused row resurrected: {win2.local_files}"
    finally:
        _close_window(win2)
    print("PASS A-9 deleting a paused row removes the engine task; "
          "no resurrection after restart")


# ---------------------------------------------------------------- A-6
def test_a6_retry_scoped_to_device():
    tmp = Path(tempfile.mkdtemp())
    dev1 = _device("device_001", "10", name="一号")
    dev2 = _device("device_002", "11", name="二号")
    win, _cfg = _make_window(tmp, [dev1, dev2], [FakeFTP(), FakeFTP()])
    try:
        # The UI must pass the device that came back online.
        calls = []

        def fake_retry(*args, **kwargs):
            calls.append((args, kwargs))
            return 0

        orig_retry = win.engine.retry_disconnected_failed
        win.engine.retry_disconnected_failed = fake_retry
        try:
            win._device_was_offline[dev1.id] = True
            win._on_probe_ok(dev1, 1.0)
            assert calls and calls[0][1].get("device_id") == dev1.id, \
                f"probe-ok must retry with device_id: {calls}"
            calls.clear()
            win._device_was_offline[dev2.id] = True
            win._on_auto_refresh_ok(dev2.id)
            assert calls and calls[0][1].get("device_id") == dev2.id, \
                f"auto-refresh-ok must retry with device_id: {calls}"
        finally:
            win.engine.retry_disconnected_failed = orig_retry
        # Fallback: the real (older-core) no-arg method must not raise.
        win._device_was_offline[dev1.id] = True
        win._maybe_auto_resume(dev1)
    finally:
        _close_window(win)
    print("PASS A-6 auto-resume passes the online device id on probe-ok "
          "and auto-refresh-ok; no-arg fallback still works")


# ---------------------------------------------------------------- B-M2
def test_b_m2_download_to_chosen_dir():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"hello download"
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        win.remote_files = [RemoteFile("a.txt", 14, "", False,
                                       rel_path="a.txt")]
        win.file_checked = {"a.txt": True}
        dl_dir = tmp / "picked"
        dl_dir.mkdir()
        # Guard the v6-core fallback path too: if the engine ever
        # ignored download_dir, files must still not land in the
        # real ~/windows_ftp. (transfer.py imports LOCAL_ROOT lazily
        # from config, so only the config module needs patching.)
        with mock.patch.object(_config, "LOCAL_ROOT", tmp / "local_root"):
            win.download_selected(download_dir=str(dl_dir))
            assert _pump_wait(
                lambda: (dl_dir / "a.txt").read_bytes() == b"hello download"
                if (dl_dir / "a.txt").exists() else False,
                timeout=15.0), "file did not land in the chosen dir"
        assert not (tmp / "local_root" / "a.txt").exists(), \
            "file leaked into the default download dir"
        tasks = [t for t in win.engine.tasks.values()
                 if t.direction == "download"]
        assert tasks and getattr(tasks[0], "download_dir", "") == str(dl_dir), \
            f"task carries no download_dir: {tasks}"
        # The "下载到…" picker remembers the dir in settings.
        dl2 = tmp / "picked2"
        dl2.mkdir()
        with mock.patch.object(
                QFileDialog, "getExistingDirectory",
                return_value=str(dl2)):
            win._download_selected_to_dir()
        assert win.config_manager.settings.get("last_download_dir") == str(dl2), \
            "last_download_dir not remembered"
        assert _pump_wait(lambda: (dl2 / "a.txt").exists(), timeout=15.0), \
            "picker download did not land in the picked dir"
        # The remembered dir must survive a restart (save() rebuilds
        # settings from the manager's attributes — the regression was
        # that the value was lost on the very next save).
        _close_window(win)
        win2, _cfg2 = _make_window(tmp, [device], [fake])
        try:
            assert win2._download_dir == str(dl2), \
                f"reopened window forgot the download dir: {win2._download_dir!r}"
            assert win2.config_manager.settings.get(
                "last_download_dir") == str(dl2)
        finally:
            _close_window(win2)
            win = None  # already closed above; the outer finally must not re-close
    finally:
        if win is not None:
            _close_window(win)
    print("PASS B-M2 download to a chosen dir (task carries download_dir, "
          "picker remembers last_download_dir)")


# ---------------------------------------------------------------- B-M4
def test_b_m4_folder_size_and_confirm():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["sub/a.bin"] = b"a" * 100
    fake.files["sub/b.bin"] = b"b" * 200
    fake.dirs.add("sub")
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        conn = win.connections.get(device.id)
        total, truncated = win._remote_folder_size(conn, "sub")
        assert total == 300, f"folder size should be 300, got {total}"
        assert truncated is False, "full walk must not be truncated"
        # The confirm dialog shows the folder size, and marks a
        # truncated walk with "约 X（未计全）". Answer No: this test
        # only reads the dialog text — answering Yes would run the
        # real delete in a worker thread.
        calls, patcher = _mock_msgbox(QMessageBox.No)
        try:
            entry = RemoteFile("sub", 0, "", True, rel_path="sub")
            win._show_delete_confirm(device, [entry], {"sub": (300, True)})
            assert any("约" in t and "未计全" in t for t in calls["question"]), \
                f"truncated folder must say 约 X（未计全）: {calls}"
            calls["question"].clear()
            win._show_delete_confirm(device, [entry], {"sub": (300, False)})
            assert any("约" not in t for t in calls["question"]), \
                f"complete folder must not say 约: {calls}"
            calls["question"].clear()
            fentry = RemoteFile("f.txt", 14, "", False, rel_path="f.txt")
            win._show_delete_confirm(device, [fentry], {})
            assert any("f.txt" in t for t in calls["question"]), \
                f"file confirm must name the file: {calls}"
        finally:
            patcher.stop()
        # Answering No deletes nothing.
        assert "sub/a.bin" in fake.files and "sub/b.bin" in fake.files
    finally:
        _close_window(win)
    print("PASS B-M4 folder_size returns real totals; delete confirm "
          "shows sizes and marks truncated walks 约 X（未计全）")


# ---------------------------------------------------------------- B-M5
def test_b_m5_prune_on_trash_open():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["doomed.txt"] = b"do not lose me"
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        if not callable(getattr(win.engine, "prune_trash", None)):
            _skip("B-M5", "core has no prune_trash yet")
            return
        win.engine.trash_backup(device, ["doomed.txt"])
        assert len(win._trash_dialog_entries()) == 1

        class StubTrashDialog:
            def __init__(self, parent, entries, on_restore, on_delete,
                         on_clear_all):
                self.entries = list(entries)

            def exec(self):
                return QDialog.Accepted

            def set_entries(self, entries):
                self.entries = list(entries)

        calls = []
        orig_prune = win.engine.prune_trash

        def rec_prune(max_age_days=30, max_total_bytes=0, **kw):
            calls.append((max_age_days, max_total_bytes))
            return orig_prune(max_age_days=max_age_days,
                              max_total_bytes=max_total_bytes)

        win.engine.prune_trash = rec_prune
        try:
            with mock.patch.object(_mw, "TrashDialog", StubTrashDialog):
                win._open_trash_dialog()
        finally:
            win.engine.prune_trash = orig_prune
        assert calls, "opening the trash must call prune_trash"
        assert calls[0][0] == int(
            win.config_manager.settings.get("trash_max_age_days", 30)), \
            f"prune age must follow settings: {calls}"
    finally:
        _close_window(win)
    print("PASS B-M5 opening the trash prunes expired/over-cap backups")


# ---------------------------------------------------------------- B-M6
def test_b_m6_newer_policy():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        # The settings dialog offers "仅更新较新".
        dlg = RuntimeSettingsDialog(
            None, win.config_manager.runtime_settings, False, "rename",
            speed_limit_kbps=0, retry_download_attempts=3,
            retry_upload_attempts=2, retry_backoff_seconds=0.5,
            follow_system_theme=False, temp_max_age_days=7,
            trash_max_age_days=30, trash_max_total_mb=2048,
            stall_timeout_seconds=30)
        idx = dlg.conflict_combo.findData("newer")
        assert idx >= 0, "conflict menu must offer 'newer'"
        dlg.conflict_combo.setCurrentIndex(idx)
        assert dlg.conflict_policy() == "newer"
        dlg.reject()
        # The core accepts it (v7), so the per-task override sticks.
        assert win._core_supports_newer_policy(), \
            "core v7 must accept the 'newer' policy"
        item, _path = _add_file(win, tmp, "new.bin", size=1024)
        win._set_item_conflict_policy(item.id, "newer")
        assert getattr(item, "conflict_policy_override", "") == "newer", \
            "per-task 'newer' override not recorded"
        assert any("仅更新较新" in t for t in _toast_texts(win)), \
            f"override toast must name 仅更新较新: {_toast_texts(win)}"
        # A skipped row shows why it was skipped.
        item.status = "skipped"
        item.skip_reason = "已是最新"
        win._refresh_queue_row(item)
        row = win._queue_row_for_id(item.id)
        assert row is not None
        text = win.queue_table.item(row, 3).text()
        assert text == "已跳过（已是最新）", f"skip row text: {text!r}"
    finally:
        _close_window(win)
    print("PASS B-M6 '仅更新较新' in settings + per-task override; "
          "skipped rows show 已跳过（已是最新）")


# ---------------------------------------------------------------- B-M7
def test_b_m7_queue_move():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        if not callable(getattr(win.engine, "move_task", None)):
            _skip("B-M7", "core has no move_task yet")
            return
        a, _ = _add_file(win, tmp, "a.bin", size=10)
        b, _ = _add_file(win, tmp, "b.bin", size=10)
        c, _ = _add_file(win, tmp, "c.bin", size=10)
        names = lambda: [Path(x.path).name for x in win.local_files]
        assert names() == ["a.bin", "b.bin", "c.bin"]
        win._move_queue_item(b.id, "up")
        assert names() == ["b.bin", "a.bin", "c.bin"], names()
        win._move_queue_item(b.id, "down")
        assert names() == ["a.bin", "b.bin", "c.bin"], names()
        win._move_queue_item(c.id, "top")
        assert names() == ["c.bin", "a.bin", "b.bin"], names()
        # Top of the list cannot move further up.
        win._move_queue_item(c.id, "up")
        assert names() == ["c.bin", "a.bin", "b.bin"], names()
    finally:
        _close_window(win)
    print("PASS B-M7 queue rows move up / down / to top")


# ---------------------------------------------------------------- B-M8
def test_b_m8_history_filters():
    now = time.time()
    records = [
        HistoryRecord(now - 300, "upload", "device_001", "一号",
                      "alpha.jpg", 100, "完成"),
        HistoryRecord(now - 200, "download", "device_001", "一号",
                      "beta.mp4", 200, "失败", "断线"),
        HistoryRecord(now - 100, "upload", "device_002", "二号",
                      "alpha.txt", 50, "已跳过", "已是最新"),
        HistoryRecord(now - 50, "download", "device_002", "二号",
                      "gamma.jpg", 300, "完成"),
    ]
    dlg = HistoryDialog(None, "全部设备传输历史", records,
                        on_clear=lambda: None)
    try:
        assert dlg.table.rowCount() == 4
        # Search by file name.
        dlg.search_entry.setText("alpha")
        APP.processEvents()
        assert dlg.table.rowCount() == 2, dlg.table.rowCount()
        dlg.search_entry.setText("")
        APP.processEvents()
        assert dlg.table.rowCount() == 4
        # Status filter: failures only.
        idx = dlg.status_combo.findData("失败")
        dlg.status_combo.setCurrentIndex(idx)
        APP.processEvents()
        assert dlg.table.rowCount() == 1
        assert dlg.table.item(0, 3).text() == "beta.mp4"
        dlg.status_combo.setCurrentIndex(0)
        APP.processEvents()
        # Device filter: 二号 only.
        didx = dlg.device_combo.findData("二号")
        assert didx >= 0, "device filter must list 二号"
        dlg.device_combo.setCurrentIndex(didx)
        APP.processEvents()
        assert dlg.table.rowCount() == 2, dlg.table.rowCount()
        names = {dlg.table.item(r, 3).text()
                 for r in range(dlg.table.rowCount())}
        assert names == {"alpha.txt", "gamma.jpg"}, names
        # Stacked: device 二号 + search gamma.
        dlg.search_entry.setText("gamma")
        APP.processEvents()
        assert dlg.table.rowCount() == 1
    finally:
        dlg.reject()
    print("PASS B-M8 history search by name + status filter + device "
          "filter, stackable")


# ---------------------------------------------------------------- B-M9
def test_b_m9_device_export_import():
    tmp = Path(tempfile.mkdtemp())
    device = _device("device_001", "10", name="一号")
    device.password = "secret-pw"
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        export_path = tmp / "devices-export.json"
        calls, patcher = _mock_msgbox()
        try:
            with mock.patch.object(
                    QFileDialog, "getSaveFileName",
                    return_value=(str(export_path), "JSON 文件 (*.json)")):
                win._export_devices()
        finally:
            patcher.stop()
        data = json.loads(export_path.read_text(encoding="utf-8"))
        assert data["version"] == 2
        assert len(data["devices"]) == 1
        assert data["devices"][0]["password"] == "", \
            "export must leave the password blank"
        assert any("密码不导出" in t for t in calls["information"]), \
            f"export dialog must say 密码不导出: {calls}"
        # Import into a fresh window: the device arrives marked
        # "需补密码", and a second import dedupes by host+port.
        # NOTE: a window over an explicitly empty device list shows
        # the R7 "配置恢复" modal warning in __init__ — mock the
        # message box around construction or it blocks offscreen.
        # NOTE 2: an explicitly empty list makes load() substitute
        # the default devices (R7), so seed the window with one
        # non-colliding device instead of zero.
        tmp2 = Path(tempfile.mkdtemp())
        seed2 = _device("device_099", "99", name="已有")
        _calls_w, _patcher_w = _mock_msgbox()
        try:
            win2, _cfg2 = _make_window(tmp2, [seed2], [FakeFTP()])
        finally:
            _patcher_w.stop()
        try:
            calls2, patcher2 = _mock_msgbox()
            try:
                with mock.patch.object(
                        QFileDialog, "getOpenFileName",
                        return_value=(str(export_path), "JSON 文件 (*.json)")):
                    win2._import_devices()
                    assert len(win2.devices) == 2, win2.devices
                    assert win2.devices[1].host == device.host
                    assert win2.devices[1].id in win2._devices_need_password, \
                        "password-less import must be marked 需补密码"
                    win2._import_devices()
                    assert len(win2.devices) == 2, \
                        "second import must dedupe by host+port"
                    assert any("已存在" in t for t in calls2["information"]), \
                        f"dedupe summary must say 已存在: {calls2}"
            finally:
                patcher2.stop()
            # Invalid file: a clear error, no crash, no device added.
            bad = tmp / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            calls3, patcher3 = _mock_msgbox()
            try:
                with mock.patch.object(
                        QFileDialog, "getOpenFileName",
                        return_value=(str(bad), "JSON 文件 (*.json)")):
                    win2._import_devices()
                assert any("不是有效的 JSON" in t for t in calls3["critical"]), \
                    f"bad import must report invalid JSON: {calls3}"
                assert len(win2.devices) == 2
            finally:
                patcher3.stop()
        finally:
            _close_window(win2)
    finally:
        _close_window(win)
    print("PASS B-M9 export leaves passwords blank and says so; import "
          "dedupes by host+port, marks 需补密码, rejects bad JSON")


# ---------------------------------------------------------------- B-M10
def test_b_m10_disk_space_check():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"hello"
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        # _local_disk_check: a huge download does not fit.
        ok, free, missing = win._local_disk_check(str(tmp), 10 ** 12)
        assert ok is False, "1 TB must not fit"
        assert missing > 0 and free >= 0, (free, missing)
        ok2, _f2, _m2 = win._local_disk_check(str(tmp), 1)
        assert ok2 is True, "1 byte must fit"
        # The download path blocks before enqueueing anything.
        calls, patcher = _mock_msgbox()
        try:
            entry = RemoteFile("huge.bin", 10 ** 12, "", False,
                               rel_path="huge.bin")
            win._finish_download_enqueue(device, [entry], str(tmp), {})
            assert any("还缺" in t for t in calls["warning"]), \
                f"blocked download must say how much is missing: {calls}"
            assert not win.engine.tasks, \
                "blocked download must not enqueue tasks"
        finally:
            patcher.stop()
        # Upload side: known small free space asks first; "未知"
        # (None) never blocks.
        win.active_device_id = device.id
        win._free_space_bytes = 100
        item, _path = _add_file(win, tmp, "big.bin", size=1024)
        win._set_device_checked(device.id, True)
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.No), \
                mock.patch.object(QMessageBox, "warning"), \
                mock.patch.object(QMessageBox, "information"), \
                mock.patch.object(QMessageBox, "critical"):
            win.upload_from_queue()
            assert not win.engine.tasks, \
                "declined upload must not enqueue"
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.Yes), \
                mock.patch.object(QMessageBox, "warning"), \
                mock.patch.object(QMessageBox, "information"), \
                mock.patch.object(QMessageBox, "critical"):
            win.upload_from_queue()
            assert _pump_wait(lambda: bool(item.task_ids), timeout=5.0), \
                "accepted upload must enqueue"
        # Unknown free space never blocks the upload.
        win2tmp = Path(tempfile.mkdtemp())
        win2, _cfg2 = _make_window(win2tmp, [device], [FakeFTP()])
        try:
            win2.active_device_id = device.id
            win2._free_space_bytes = None
            item2, _p2 = _add_file(win2, win2tmp, "u.bin", size=1024)
            win2._set_device_checked(device.id, True)
            with mock.patch.object(QMessageBox, "question",
                                   return_value=QMessageBox.Yes), \
                    mock.patch.object(QMessageBox, "warning"), \
                    mock.patch.object(QMessageBox, "information"), \
                    mock.patch.object(QMessageBox, "critical"):
                win2.upload_from_queue()
            assert _pump_wait(lambda: bool(item2.task_ids), timeout=5.0), \
                "unknown free space must not block the upload"
        finally:
            _close_window(win2)
    finally:
        _close_window(win)
    print("PASS B-M10 download blocked with the exact shortfall; upload "
          "asks when space is known, never blocks when unknown")


# ---------------------------------------------------------------- C-S1
def test_c_s1_image_preview():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["pic.jpg"] = _jpeg_bytes(tmp)
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        entry = RemoteFile("pic.jpg", len(fake.files["pic.jpg"]), "",
                           False, rel_path="pic.jpg")

        class StubPreview:
            calls = []

            def __init__(self, parent, title, image_path, on_download=None):
                StubPreview.calls.append((title, str(image_path)))

            def exec(self):
                return QDialog.Accepted

        with mock.patch.object(_mw, "ImagePreviewDialog", StubPreview):
            StubPreview.calls.clear()
            win._preview_remote_image(device, entry)
            assert _pump_wait(lambda: bool(StubPreview.calls), timeout=10.0), \
                "preview dialog never opened"
            title, path = StubPreview.calls[0]
            assert "pic.jpg" in title
            assert Path(path).exists(), "preview cache file missing"
            assert not QImage(path).isNull(), "preview image unreadable"
            # Double-click routing: _preview_remote_entry opens the
            # same dialog for an image entry.
            StubPreview.calls.clear()
            win.remote_files = [entry]
            win._preview_remote_entry("pic.jpg")
            assert _pump_wait(lambda: bool(StubPreview.calls), timeout=10.0), \
                "double-click on an image must open the preview"
            # Busy: a transfer in flight means "稍后再预览", no worker.
            # Use a second, UNCACHED image: a cached preview opens
            # without any FTP I/O, so the busy check rightly does not
            # apply to it.
            fake.files["pic2.jpg"] = _jpeg_bytes(tmp, "pic2.jpg")
            entry2 = RemoteFile("pic2.jpg", len(fake.files["pic2.jpg"]), "",
                                False, rel_path="pic2.jpg")
            StubPreview.calls.clear()
            win._overall["active"] = 1
            try:
                win._preview_remote_image(device, entry2)
                APP.processEvents()
                assert not StubPreview.calls, \
                    "preview must not start during a transfer"
                assert any("传输进行中，稍后再预览" in t
                           for t in _toast_texts(win)), \
                    f"busy preview must say 稍后再预览: {_toast_texts(win)}"
            finally:
                win._overall["active"] = 0
    finally:
        _close_window(win)
    print("PASS C-S1 remote image preview (worker download + cache, "
          "double-click routing, busy says 稍后再预览)")


# ---------------------------------------------------------------- C-S3
def test_c_s3_type_filter():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.jpg"] = _jpeg_bytes(tmp)
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        entries = [
            RemoteFile("a.jpg", 100, "", False, rel_path="a.jpg"),
            RemoteFile("b.mp4", 200, "", False, rel_path="b.mp4"),
            RemoteFile("c.apk", 300, "", False, rel_path="c.apk"),
            RemoteFile("d.txt", 400, "", False, rel_path="d.txt"),
            RemoteFile("sub", 0, "", True, rel_path="sub"),
        ]
        win._display_remote_files(entries, device, 1.0)
        APP.processEvents()

        def visible():
            return [win.remote_table.item(r, 1).text()
                    for r in range(win.remote_table.rowCount())
                    if not win.remote_table.isRowHidden(r)]

        assert set(visible()) == {"a.jpg", "b.mp4", "c.apk", "d.txt", "sub"}
        idx = win.remote_type_combo.findData("image")
        assert idx >= 0
        win.remote_type_combo.setCurrentIndex(idx)
        APP.processEvents()
        assert set(visible()) == {"a.jpg", "sub"}, \
            f"image filter must keep only images + folders: {visible()}"
        win.search_entry.setText("a")
        # The search box is debounced (200 ms timer) — wait for the
        # filter to land instead of asserting immediately.
        assert _pump_wait(lambda: visible() == ["a.jpg"], timeout=5.0), \
            f"type + name filters must stack: {visible()}"
        win.search_entry.setText("")
        win.remote_type_combo.setCurrentIndex(
            win.remote_type_combo.findData("all"))
        assert _pump_wait(
            lambda: set(visible()) == {"a.jpg", "b.mp4", "c.apk", "d.txt", "sub"},
            timeout=5.0), f"clearing both filters must show all: {visible()}"
    finally:
        _close_window(win)
    print("PASS C-S3 remote type filter stacks with the name search; "
          "folders always stay visible")


# ---------------------------------------------------------------- C-S4
def test_c_s4_log_viewer():
    tmp = Path(tempfile.mkdtemp())
    log = tmp / "winftpx.log"
    log.write_text(
        "2026-11-29 20:00:00.123 INFO hello info\n"
        "2026-11-29 20:00:01.123 WARNING watch out\n"
        "2026-11-29 20:00:02.123 ERROR bad thing\n",
        encoding="utf-8")
    dlg = LogViewerDialog(None, log)
    try:
        text = dlg.text.toPlainText()
        assert "hello info" in text and "bad thing" in text
        dlg.level_combo.setCurrentText("ERROR")
        APP.processEvents()
        text = dlg.text.toPlainText()
        assert "bad thing" in text, "ERROR filter must keep the error line"
        assert "hello info" not in text and "watch out" not in text, \
            f"ERROR filter must drop other levels: {text!r}"
        dlg.level_combo.setCurrentText("全部")
        APP.processEvents()
        assert "watch out" in dlg.text.toPlainText()
    finally:
        dlg.reject()
    dlg2 = LogViewerDialog(None, tmp / "missing.log")
    try:
        assert "不存在" in dlg2.text.toPlainText(), \
            f"missing log must say so: {dlg2.text.toPlainText()!r}"
    finally:
        dlg2.reject()
    print("PASS C-S4 log viewer shows the tail, filters by level, "
          "handles a missing file")


# ---------------------------------------------------------------- C-S5
def test_c_s5_multi_prefix_scan():
    scanned = []
    found = []
    finished = []

    def fake_scan(prefix, ports, timeout, max_workers, on_found,
                  on_progress, stop_event):
        scanned.append((prefix, ports))
        srv = types.SimpleNamespace(host=prefix + "10", port=2121,
                                    banner="Fake")
        on_found(srv)
        on_progress(255, 255)
        return [srv]

    dlg = LanScanDialog(None, "192.168.101.", fake_scan,
                        lambda s, p: found.append((s, p)),
                        lambda c, x: finished.append((c, x)),
                        recent_prefixes=["192.168.101.", "192.168.102."])
    try:
        assert dlg.prefix_list.count() == 2
        dlg.prefix_list.item(1).setCheckState(Qt.Checked)
        dlg.start()
        assert _pump_wait(lambda: bool(finished), timeout=10.0), \
            "multi-prefix scan never finished"
        assert [p for p, _ in scanned] == ["192.168.101.", "192.168.102."], \
            f"both prefixes must be scanned in one run: {scanned}"
        assert len(found) == 2, found
        assert dlg.scanned_prefixes() == ["192.168.101.", "192.168.102."]
        assert finished[0][0] == 2, finished
    finally:
        dlg.reject()
    print("PASS C-S5 remembered prefixes are a checklist; one run "
          "scans every checked prefix")


# ---------------------------------------------------------------- C-S6
def test_c_s6_custom_ports():
    seen_ports = []

    def fake_scan(prefix, ports, timeout, max_workers, on_found,
                  on_progress, stop_event):
        seen_ports.append(ports)
        on_progress(255, 255)
        return []

    finished = []
    dlg = LanScanDialog(None, "192.168.101.", fake_scan,
                        lambda s, p: None,
                        lambda c, x: finished.append((c, x)),
                        recent_prefixes=[])
    try:
        dlg.ports_edit.setText("2121, 9999")
        dlg.start()
        assert _pump_wait(lambda: bool(finished), timeout=10.0), \
            "custom-port scan never finished"
        assert seen_ports == [(2121, 9999)], \
            f"scan must use the custom ports: {seen_ports}"
        assert QSettings("WinFTPx", "WinFTPx").value("scanPorts") == \
            "2121, 9999", "port list must be remembered"
    finally:
        dlg.reject()
    # Invalid ports: a warning, no scan.
    calls, patcher = _mock_msgbox()
    try:
        dlg2 = LanScanDialog(None, "192.168.101.", fake_scan,
                             lambda s, p: None, lambda c, x: None,
                             recent_prefixes=[])
        try:
            seen_ports.clear()
            dlg2.ports_edit.setText("abc")
            dlg2.start()
            APP.processEvents()
            assert not seen_ports, "invalid ports must not start a scan"
            assert any("端口应为" in t for t in calls["warning"]), \
                f"invalid ports must warn: {calls}"
        finally:
            dlg2.reject()
    finally:
        patcher.stop()
    print("PASS C-S6 custom port list is used and remembered; invalid "
          "ports warn and do not scan")


# ---------------------------------------------------------------- C-S7
def test_c_s7_search_match_path():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["docs/a.txt"] = b"x"
    fake.dirs.add("docs")
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        conn = win.connections.get(device.id)
        calls = []

        def fake_search(query, match_path=False):
            calls.append((query, match_path))
            return ([RemoteFile("a.txt", 1, "", False,
                                rel_path="docs/a.txt")], False)

        conn.search_remote = fake_search
        shown = []
        win._show_search_results = lambda m, t, q, d: shown.append((m, t, q, d))
        win.search_path_check.setChecked(True)
        win._search_remote_worker(conn, "a.txt", device)
        assert _pump_wait(lambda: bool(shown), timeout=5.0), \
            "search results never arrived"
        assert calls == [("a.txt", True)], \
            f"含路径 must pass match_path=True: {calls}"
        assert shown[0][0][0].rel_path == "docs/a.txt"

        def busy_search(query, match_path=False):
            raise RuntimeError("连接正忙于传输")

        conn.search_remote = busy_search
        win._search_remote_worker(conn, "a.txt", device)
        assert _pump_wait(
            lambda: any("传输进行中，稍后再搜" in t for t in _toast_texts(win)),
            timeout=5.0), f"busy search must say 稍后再搜: {_toast_texts(win)}"
    finally:
        _close_window(win)
    print("PASS C-S7 含路径 passes match_path=True; busy search says "
          "传输进行中，稍后再搜")


# ---------------------------------------------------------------- C-S8
def test_c_s8_multilevel_folder():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        with mock.patch.object(QInputDialog, "getText",
                               return_value=("a/b/c", True)):
            win._create_remote_folder()
        assert _pump_wait(lambda: "a/b/c" in fake.dirs, timeout=10.0), \
            f"a/b/c was not created: {fake.dirs}"
        assert {"a", "a/b"} <= fake.dirs, fake.dirs
        # Invalid names warn and create nothing.
        calls, patcher = _mock_msgbox()
        try:
            for bad in ("x//y", "p/../q"):
                with mock.patch.object(QInputDialog, "getText",
                                       return_value=(bad, True)):
                    win._create_remote_folder()
                APP.processEvents()
            assert calls["warning"], \
                f"invalid folder names must warn: {calls}"
            assert "x" not in fake.dirs and "p" not in fake.dirs, \
                f"invalid names must not create folders: {fake.dirs}"
        finally:
            patcher.stop()
    finally:
        _close_window(win)
    print("PASS C-S8 a/b/c creates the whole chain; a//b and a/../b "
          "warn and create nothing")


# ---------------------------------------------------------------- C-S9
def test_c_s9_shortcuts():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        refreshed = []
        win.refresh_active_device = lambda: refreshed.append(True)
        win.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_F5,
                                    Qt.NoModifier))
        assert refreshed, "F5 must refresh the remote list"
        win.show()
        APP.processEvents()
        win.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_F,
                                    Qt.ControlModifier))
        APP.processEvents()
        assert QApplication.focusWidget() is win.search_entry, \
            "Ctrl+F must focus the search box"
    finally:
        _close_window(win)
    print("PASS C-S9 F5 refreshes the remote list; Ctrl+F focuses "
          "the search box")


# ---------------------------------------------------------------- D-P2-2
def test_d_p2_2_pause_resume_feedback():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        item, _path = _add_file(win, tmp, "x.bin", size=1024)
        # No engine tasks at all: the task is gone.
        win._pause_local_file(item.id)
        assert any("任务已不存在" in t for t in _toast_texts(win)), \
            f"pause with no task must say 任务已不存在: {_toast_texts(win)}"
        win._resume_local_file(item.id)
        assert any("任务已不存在" in t for t in _toast_texts(win)), \
            f"resume with no task must say 任务已不存在: {_toast_texts(win)}"
        # A paused task whose resume is refused mid-pause: the Tk
        # wording, verbatim.
        local_file_id, task_id, _p = _seed_paused_queue(
            tmp, device, fake, size=1024)
        win2, _cfg2 = _make_window(tmp, [device], [fake])
        try:
            assert len(win2.local_files) == 1
            item2 = win2.local_files[0]
            assert item2.status == "paused"
            orig_resume = win2.engine.resume_task
            win2.engine.resume_task = lambda tid: False
            try:
                win2._resume_local_file(item2.id)
            finally:
                win2.engine.resume_task = orig_resume
            assert any("任务正在暂停，稍等片刻再点“继续”。" in t
                       for t in _toast_texts(win2)), \
                f"mid-pause resume must use the Tk wording: {_toast_texts(win2)}"
        finally:
            _close_window(win2)
    finally:
        _close_window(win)
    print("PASS D-P2-2 pause/resume failures give feedback (任务已不存在; "
          "Tk verbatim 任务正在暂停，稍等片刻再点“继续”。)")


# ---------------------------------------------------------------- D-P2-3
def test_d_p2_3_batch_rename_summary():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"a"
    fake.files["b.txt"] = b"b"
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        win.remote_files = [
            RemoteFile("a.txt", 1, "", False, rel_path="a.txt"),
            RemoteFile("b.txt", 1, "", False, rel_path="b.txt"),
        ]
        win.file_checked = {"a.txt": True, "b.txt": True}

        class StubRename:
            def __init__(self, parent, names):
                pass

            def exec(self):
                return QDialog.Accepted

            def pairs(self):
                return [("a.txt", "P_a.txt"), ("b.txt", "P_b.txt")]

        with mock.patch.object(_mw, "BatchRenameDialog", StubRename):
            win._batch_rename_remote()
        assert _pump_wait(
            lambda: any("已重命名 2 个" in t for t in _toast_texts(win)),
            timeout=10.0), f"batch must toast once: 已重命名 2 个: {_toast_texts(win)}"
        assert "P_a.txt" in fake.files and "P_b.txt" in fake.files, fake.files
        assert "a.txt" not in fake.files and "b.txt" not in fake.files
        # Partial failure: one rename fails, the other still lands,
        # and the summary names the failed file.
        fake.files["c.txt"] = b"c"
        fake.files["d.txt"] = b"d"
        win.remote_files = [
            RemoteFile("c.txt", 1, "", False, rel_path="c.txt"),
            RemoteFile("d.txt", 1, "", False, rel_path="d.txt"),
        ]
        win.file_checked = {"c.txt": True, "d.txt": True}
        orig_rename = fake.rename

        def flaky_rename(src, dst):
            if src.endswith("d.txt"):
                raise Exception("550 d.txt: No such file")
            return orig_rename(src, dst)

        fake.rename = flaky_rename
        calls, patcher = _mock_msgbox()
        try:
            class StubRename2(StubRename):
                def pairs(self):
                    return [("c.txt", "P_c.txt"), ("d.txt", "P_d.txt")]

            with mock.patch.object(_mw, "BatchRenameDialog", StubRename2):
                win._batch_rename_remote()
            assert _pump_wait(
                lambda: any("以下 1 个失败" in t for t in calls["warning"]),
                timeout=10.0), f"partial failure must warn: {calls}"
            assert any("d.txt" in t for t in calls["warning"]), \
                f"warning must name the failed file: {calls}"
            assert "P_c.txt" in fake.files, "the good rename must land"
            assert "d.txt" in fake.files, "the failed file must stay"
        finally:
            patcher.stop()
            fake.rename = orig_rename
    finally:
        _close_window(win)
    print("PASS D-P2-3 batch rename refreshes + toasts once (已重命名 N 个); "
          "partial failure warns and names the file")


# ---------------------------------------------------------------- D-P2-4
def test_d_p2_4_move_batch_and_same_dir():
    # The dialog refuses target == current dir before confirming.
    calls, patcher = _mock_msgbox()
    try:
        dlg = MoveRemoteDialog(None, "photos", ["2026"], ["a.txt"])
        try:
            dlg.target_combo.setCurrentText("photos")
            dlg.accept()
            assert dlg.result() != QDialog.Accepted, \
                "same-dir move must not be accepted"
            assert any("无需移动" in t for t in calls["warning"]), \
                f"same-dir move must warn 无需移动: {calls}"
        finally:
            dlg.reject()
    finally:
        patcher.stop()
    # The batch collects per-item failures and summarises at the end.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"a"
    fake.files["b.txt"] = b"b"
    fake.dirs.add("sub")
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        win.remote_files = [
            RemoteFile("a.txt", 1, "", False, rel_path="a.txt"),
            RemoteFile("b.txt", 1, "", False, rel_path="b.txt"),
        ]
        win.file_checked = {"a.txt": True, "b.txt": True}

        class StubMove:
            def __init__(self, parent, current_rel_dir, subdirs, names):
                pass

            def exec(self):
                return QDialog.Accepted

            def target_dir(self):
                return "sub"

        orig_rename = fake.rename

        def flaky_rename(src, dst):
            if src.endswith("b.txt"):
                raise Exception("550 b.txt: No such file")
            return orig_rename(src, dst)

        fake.rename = flaky_rename
        calls2, patcher2 = _mock_msgbox()
        try:
            with mock.patch.object(_mw, "MoveRemoteDialog", StubMove):
                win._move_remote_selected()
            assert _pump_wait(
                lambda: any("以下 1 个失败" in t for t in calls2["warning"]),
                timeout=10.0), f"partial move must warn: {calls2}"
            assert any("b.txt" in t for t in calls2["warning"]), \
                f"warning must name the failed file: {calls2}"
            assert "sub/a.txt" in fake.files, "the good move must land"
            assert "b.txt" in fake.files, "the failed file must stay"
        finally:
            patcher2.stop()
            fake.rename = orig_rename
    finally:
        _close_window(win)
    print("PASS D-P2-4 same-dir move is refused by the dialog; move "
          "batch collects failures and summarises once")


# ---------------------------------------------------------------- D-P2-5
def test_d_p2_5_search_busy():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.active_device_id = device.id
        win.search_all_check.setChecked(True)
        win.search_entry.setText("x")
        # A transfer in flight: the pre-check refuses the search.
        win._overall["active"] = 1
        try:
            win._on_remote_search_enter()
            assert any("传输进行中，稍后再搜" in t for t in _toast_texts(win)), \
                f"busy pre-check must say 稍后再搜: {_toast_texts(win)}"
        finally:
            win._overall["active"] = 0
    finally:
        _close_window(win)
    print("PASS D-P2-5 search pre-check refuses while a transfer is "
          "active (worker busy path is covered by C-S7)")


# ---------------------------------------------------------------- D-P2-7
def test_d_p2_7_settings_dialog():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        # Accessors + ranges, direct on the dialog.
        dlg = RuntimeSettingsDialog(
            None, win.config_manager.runtime_settings, False, "rename",
            speed_limit_kbps=0, retry_download_attempts=3,
            retry_upload_attempts=2, retry_backoff_seconds=0.5,
            follow_system_theme=False, temp_max_age_days=7,
            trash_max_age_days=30, trash_max_total_mb=2048,
            stall_timeout_seconds=30)
        try:
            assert dlg.temp_max_age_days() == 7
            assert dlg.trash_max_age_days() == 30
            assert dlg.trash_max_total_bytes() == 2048 * 1024 * 1024
            assert dlg.stall_timeout_seconds() == 30
            dlg.temp_spin.setValue(10)
            dlg.trash_age_spin.setValue(0)
            dlg.trash_total_spin.setValue(0)
            dlg.stall_spin.setValue(60)
            assert dlg.temp_max_age_days() == 10
            assert dlg.trash_max_age_days() == 0
            assert dlg.trash_max_total_bytes() == 0
            assert dlg.stall_timeout_seconds() == 60
        finally:
            dlg.reject()
        # Apply path: the chosen values land in settings and, for
        # the watchdog, in the live engine (core v7 has the attr).
        class StubSettings:
            def __init__(self, *args, **kwargs):
                pass

            def exec(self):
                return QDialog.Accepted

            def values(self):
                return dict(win.config_manager.runtime_settings)

            def reduce_motion(self):
                return False

            def conflict_policy(self):
                return "rename"

            def speed_limit_kbps(self):
                return 0

            def retry_download_attempts(self):
                return 3

            def retry_upload_attempts(self):
                return 2

            def retry_backoff_seconds(self):
                return 0.5

            def follow_system_theme(self):
                return False

            def temp_max_age_days(self):
                return 10

            def trash_max_age_days(self):
                return 0

            def trash_max_total_bytes(self):
                return 0

            def stall_timeout_seconds(self):
                return 60

        with mock.patch.object(_mw, "RuntimeSettingsDialog", StubSettings):
            win.show_runtime_settings_dialog()
        settings = win.config_manager.settings
        assert settings.get("temp_max_age_days") == 10, settings
        assert settings.get("trash_max_age_days") == 0, settings
        assert settings.get("trash_max_total_bytes") == 0, settings
        assert settings.get("stall_timeout_seconds") == 60, settings
        if hasattr(win.engine, "stall_timeout_seconds"):
            assert win.engine.stall_timeout_seconds == 60, \
                f"engine stall timeout: {win.engine.stall_timeout_seconds}"
        # Round-trip: the values must survive a restart.
        _close_window(win)
        win2, _cfg2 = _make_window(tmp, [device], [fake])
        try:
            settings2 = win2.config_manager.settings
            assert settings2.get("temp_max_age_days") == 10, settings2
            assert settings2.get("trash_max_age_days") == 0, settings2
            assert settings2.get("trash_max_total_bytes") == 0, settings2
            assert settings2.get("stall_timeout_seconds") == 60, settings2
            if hasattr(win2.engine, "stall_timeout_seconds"):
                assert win2.engine.stall_timeout_seconds == 60, \
                    "reopened engine must pick up the stall timeout"
        finally:
            _close_window(win2)
            win = None  # already closed above; outer finally must not re-close
    finally:
        if win is not None:
            _close_window(win)
    print("PASS D-P2-7 settings dialog accessors + apply "
          "(temp/trash/stall land in settings; engine picks up stall)")


# ---------------------------------------------------------------- D-P2-8
def test_d_p2_8_restored_dict_guard():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        local = tmp / "real.bin"
        local.write_bytes(b"r" * 100)
        base = {"local_path": str(local), "size": 100,
                "mtime": local.stat().st_mtime}
        # Download records must never become queue rows.
        assert win._local_item_from_restored(
            dict(base, direction="download", task_id="t1")) is None
        # No task id: a dead row that can neither resume nor be removed.
        assert win._local_item_from_restored(
            dict(base, direction="upload")) is None
        # No direction at all.
        assert win._local_item_from_restored(
            dict(base, task_id="t1")) is None
        # No local path.
        assert win._local_item_from_restored(
            {"direction": "upload", "task_id": "t1"}) is None
        # A real upload record restores, reusing its ids.
        item = win._local_item_from_restored(dict(
            base, direction="upload", task_id="t9",
            local_file_id="item-9"))
        assert item is not None
        assert item.id == "item-9"
        assert item.task_ids == ["t9"]
    finally:
        _close_window(win)
    print("PASS D-P2-8 restored dicts only accept direction=upload "
          "with a local path and a task id")


# ---------------------------------------------------------------- D-P2-10
def test_c_s2_device_speed_limit_dialog():
    """v7 integration (S2, Qt side): the device dialog shows the
    per-device speed limit and build_device() round-trips it, for
    both an existing device and a new one."""
    device = Device("device_001", "10", prefix="192.168.101.",
                    speed_limit_kbps=100)
    dlg = DeviceDialog(None, device, ["192.168.101."])
    assert dlg.speed_spin.value() == 100
    dlg.speed_spin.setValue(250)
    built = dlg.build_device()
    assert built.speed_limit_kbps == 250, built.speed_limit_kbps
    assert built.id == "device_001"
    dlg.close()
    dlg2 = DeviceDialog(None, None, ["192.168.101."])
    assert dlg2.speed_spin.value() == 0
    dlg2.speed_spin.setValue(50)
    built2 = dlg2.build_device()
    assert built2.speed_limit_kbps == 50, built2.speed_limit_kbps
    dlg2.close()


def test_d_p2_10_trash_no_selection():
    entry = {"trash_id": "t1", "created_at": time.time(),
             "device_name": "一号", "file_count": 1, "total_size": 14}
    calls, patcher = _mock_msgbox()
    try:
        dlg = TrashDialog(None, [entry], on_restore=lambda tid: None,
                          on_delete=lambda tid: None,
                          on_clear_all=lambda: None)
        try:
            assert dlg.table.currentRow() < 0, "nothing must be selected"
            dlg._restore_selected()
            assert any("请先选择一条备份" in t for t in calls["information"]), \
                f"restore with no selection must prompt: {calls}"
            calls["information"].clear()
            dlg._delete_selected()
            assert any("请先选择一条备份" in t for t in calls["information"]), \
                f"delete with no selection must prompt: {calls}"
        finally:
            dlg.reject()
    finally:
        patcher.stop()
    print("PASS D-P2-10 trash restore/delete with no selection prompt "
          "请先选择一条备份 (M9 trigger parity is covered by A-6)")


TESTS = [
    test_a11_thumb_transfer_race,
    test_a12_delete_large_file_ui_responsive,
    test_a9_delete_paused_row_no_resurrect,
    test_a6_retry_scoped_to_device,
    test_b_m2_download_to_chosen_dir,
    test_b_m4_folder_size_and_confirm,
    test_b_m5_prune_on_trash_open,
    test_b_m6_newer_policy,
    test_b_m7_queue_move,
    test_b_m8_history_filters,
    test_b_m9_device_export_import,
    test_b_m10_disk_space_check,
    test_c_s1_image_preview,
    test_c_s2_device_speed_limit_dialog,
    test_c_s3_type_filter,
    test_c_s4_log_viewer,
    test_c_s5_multi_prefix_scan,
    test_c_s6_custom_ports,
    test_c_s7_search_match_path,
    test_c_s8_multilevel_folder,
    test_c_s9_shortcuts,
    test_d_p2_2_pause_resume_feedback,
    test_d_p2_3_batch_rename_summary,
    test_d_p2_4_move_batch_and_same_dir,
    test_d_p2_5_search_busy,
    test_d_p2_7_settings_dialog,
    test_d_p2_8_restored_dict_guard,
    test_d_p2_10_trash_no_selection,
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
    print(f"\n{passed}/{len(TESTS)} v7 Qt smoke tests passed"
          + (f", {len(SKIPPED)} skipped" if SKIPPED else ""))
    for name in SKIPPED:
        print(f"  skipped: {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
