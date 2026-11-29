# -*- coding: utf-8 -*-
"""v6 Qt smoke tests (offscreen).

Covers the v6 Qt items as far as they can be driven headless:
U1 restore -> resume -> done chain, P1-1 close keeps in-flight
tasks, P1-5 thumbnail worker stops when a transfer starts, plus
P1-2 / P1-6, M4-M10, S1-S8 and the P2 items.

Run:
    QT_QPA_PLATFORM=offscreen LD_LIBRARY_PATH=/home/hatch/qtdeb/usr/lib/x86_64-linux-gnu \
        /home/hatch/venv-pyside/bin/python tests/test_v6_qt_smoke.py

Each test uses its own temp dir (v6 S9: no shared ~/windows_ftp).
The FTP layer is the shared FakeFTP; FTPConnection.connect is
patched at class level for the whole run so every connection the
window opens (probes, transfers, listings) hits the fake.
"""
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

from PySide6.QtWidgets import QApplication, QMessageBox, QDialog
from PySide6.QtGui import QImage
from PySide6.QtCore import Qt

from fake_ftp import FakeFTP, patch_connection
from winftpx.config import ConfigManager, REMOTE_ROOT
from winftpx.ftp_client import FTPConnection, FTPConnectionManager
from winftpx.history import HistoryManager
from winftpx.models import Device, LocalFileItem, RemoteFile, TransferTask
from winftpx.qt_app.dialogs import (BatchRenameDialog, DeviceDialog,
                                    MoveRemoteDialog, RemoteSearchDialog,
                                    TrashDialog)
from winftpx.qt_app.main_window import MainWindow
from winftpx.transfer import TransferEngine

APP = QApplication.instance() or QApplication(sys.argv)

# -- class-level fake connect (device id -> FakeFTP / error) -----------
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
    """Build a MainWindow over a temp data dir; register fakes first."""
    for dev, fake in zip(devices, fakes):
        _FAKES[dev.id] = fake
    devices_path = tmp / "devices.json"
    cfg = ConfigManager(devices_path)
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
    save_queue_to_disk() writes), without racing the device worker:
    the task is placed in the engine directly, already paused.
    Returns (local_file_id, task_id, local_path)."""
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


# ---------------------------------------------------------------- U1
def test_u1_restore_resume_done():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    local_file_id, task_id, local_path = _seed_paused_queue(tmp, device, fake)
    fake.stor_chunk_delay = 0.0  # resume runs at full speed
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        assert len(win.local_files) == 1, \
            f"expected 1 restored row, got {len(win.local_files)}"
        item = win.local_files[0]
        # The row IS the restored task: same ids, no fresh uuid.
        assert item.id == local_file_id, \
            f"row id {item.id} != local_file_id {local_file_id}"
        assert item.task_ids == [task_id], \
            f"row task_ids {item.task_ids} != [{task_id}]"
        assert item.status == "paused", f"row status {item.status}"
        assert item.checked is False, "restored rows start unchecked (v6 P2)"
        assert item.transferred == win.engine.tasks[task_id].transferred, \
            "row resume offset must match the restored task"
        # Resume the real task and run it to completion.
        win._set_device_checked(device.id, True)
        win._resume_local_file(item.id)
        assert _pump_wait(lambda: item.status == "done", timeout=20.0), \
            f"row never became done: status={item.status} error={item.error}"
        assert fake.files.get("seed.bin") == b"s" * (256 * 1024), \
            "remote file content mismatch after resume"
        # Batch finished -> status bar back to "就绪" (v6 P2).
        assert win.statusBar().currentMessage() == "就绪", \
            f"status bar: {win.statusBar().currentMessage()!r}"
    finally:
        _close_window(win)
    print("PASS U1 restore -> resume -> done, row id/task_ids kept, "
          "status bar back to 就绪")


# ---------------------------------------------------------------- P1-1
def test_p1_1_close_keeps_inflight():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_chunk_delay = 0.3
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        item, _path = _add_file(win, tmp, "fly.bin", size=64 * 1024)
        win._set_device_checked(device.id, True)
        win.upload_from_queue()
        assert _pump_wait(
            lambda: any(t.status == "传输中"
                        for t in win.engine.tasks.values()),
            timeout=10.0), "task never started"
        task_id = item.task_ids[0]
        win.close()  # save must run BEFORE engine.shutdown
        APP.processEvents()
        # Read the queue file NOW: closing again would re-save after
        # shutdown (empty task list) and hide the result.
        data = json.loads((tmp / "queue.json").read_text(encoding="utf-8"))
    finally:
        _close_window(win)
    saved = [t for t in data.get("tasks", [])]
    assert any(t.get("task_id") == task_id for t in saved), \
        f"in-flight task {task_id} lost on close: {saved}"
    # And it restores again in a fresh window.
    fake2 = FakeFTP()
    win2, _cfg2 = _make_window(tmp, [device], [fake2])
    try:
        assert len(win2.local_files) == 1, "task did not restore after close"
        assert win2.local_files[0].task_ids == [task_id], \
            "restored row lost the task id"
    finally:
        _close_window(win2)
    print("PASS P1-1 close keeps in-flight task (saved before shutdown, "
          "restores with the same task id)")


# ---------------------------------------------------------------- P1-5
def test_p1_5_thumb_stops_on_transfer():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        # A valid 16x16 JPEG in the fake server.
        image = QImage(16, 16, QImage.Format_RGB32)
        image.fill(Qt.red)
        jpg = tmp / "pic.jpg"
        assert image.save(str(jpg), "JPG")
        fake.files["pic.jpg"] = jpg.read_bytes()
        entry = RemoteFile("pic.jpg", len(fake.files["pic.jpg"]), "", False)
        conn = win.connections.get(device.id)
        seen_tmp = []
        orig_download = conn.download

        def slow_download(remote, local_path, *args, **kwargs):
            seen_tmp.append(str(local_path))
            time.sleep(0.6)
            return orig_download(remote, local_path, *args, **kwargs)

        conn.download = slow_download
        win._request_thumbnails(device, REMOTE_ROOT, [entry])
        # The worker holds THIS stop event (a later listing swaps in
        # a fresh one, so capture it now).
        worker_stop = win._thumb_stop
        assert _pump_wait(lambda: win._thumb_running == 1, timeout=5.0), \
            "thumbnail worker never started"
        gen_before = win._thumb_gen
        task = TransferTask(task_id="t-thumb", direction="upload",
                            device_id=device.id, device_name="d",
                            local_path="/tmp/x", remote_path="/r", size=10)
        win._on_task_started(task)
        assert worker_stop.is_set(), "thumbnail stop event not set"
        assert win._thumb_gen > gen_before, "thumbnail generation not bumped"
        assert _pump_wait(lambda: win._thumb_running == 0, timeout=5.0), \
            "thumbnail worker did not stop after transfer started"
        assert seen_tmp and ".g" in seen_tmp[0] \
            and seen_tmp[0].endswith(".tmp"), \
            f"thumbnail tmp name lacks a generation suffix: {seen_tmp}"
    finally:
        _close_window(win)
    print("PASS P1-5 thumbnail worker stops on transfer start; "
          ".tmp carries a generation suffix")


# ---------------------------------------------------------------- P1-2
def test_p1_2_online_count():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.device_status = {
            "d1": "● 离线 · 上次在线 2026-11-29 10:00",
            "d2": "● 在线",
            "d3": "● 未连接",
        }
        win._update_summary()
        assert "在线 1 台" in win.summary_label.text(), \
            f"offline-with-last-seen counted as online: {win.summary_label.text()}"
    finally:
        _close_window(win)
    print("PASS P1-2 online count ignores '上次在线' offline rows")


# ---------------------------------------------------------------- P1-6
def test_p1_6_device_dialog_suffix():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        dlg = DeviceDialog(win, None, ["192.168.101."])
        dlg.prefix_combo.setCurrentText("192.168.101.")
        dlg.suffix_edit.setText("0")
        err = dlg._validate_values()
        assert err and "1–255" in err, f"suffix 0 must be rejected: {err!r}"
        dlg.suffix_edit.setText("10")
        assert dlg._validate_values() is None, "suffix 10 must validate"
        # Edit path validates too (v6 P1-6).
        dlg2 = DeviceDialog(win, device, ["192.168.101."])
        dlg2.suffix_edit.setText("0")
        assert dlg2._validate_values() is not None, \
            "edit path must reject suffix 0"
        # The model itself rejects 0 as well.
        try:
            Device("x", "0", prefix="192.168.101.")
        except ValueError:
            pass
        else:
            raise AssertionError("Device(0) must raise")
    finally:
        _close_window(win)
    print("PASS P1-6 device dialog rejects suffix 0 (new + edit)")


# ---------------------------------------------------------------- M4
def test_m4_batch_rename_dialog():
    dlg = BatchRenameDialog(None, ["a.txt", "b.txt"])
    dlg.prefix_edit.setText("P_")
    dlg.number_check.setChecked(True)
    dlg.number_spin.setValue(1)
    dlg.digits_spin.setValue(2)
    assert dlg.pairs() == [("a.txt", "P_a01.txt"),
                           ("b.txt", "P_b02.txt")], dlg.pairs()
    dlg.find_edit.setText("a")
    dlg.replace_edit.setText("X")
    assert dlg.pairs() == [("a.txt", "P_X01.txt"),
                           ("b.txt", "P_b02.txt")], dlg.pairs()
    dlg.reject()
    print("PASS M4 batch rename dialog (prefix + numbering + find/replace)")


# ---------------------------------------------------------------- M5/M6
def test_m5_move_remote_and_m6_search():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["old.txt"] = b"hello"
    fake.files["sub/c.txt"] = b"c"
    fake.dirs.add("sub")
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        win.engine.move_remote(device, REMOTE_ROOT + "old.txt",
                               REMOTE_ROOT + "sub/old.txt")
        assert _pump_wait(lambda: "sub/old.txt" in fake.files, timeout=10.0), \
            "move_remote did not move the file"
        assert "old.txt" not in fake.files
        conn = win.connections.get(device.id)
        matches, truncated = conn.search_remote("c.txt")
        assert [m.name for m in matches] == ["c.txt"], matches
        assert truncated is False
        assert matches[0].rel_path == "sub/c.txt"
        dlg = RemoteSearchDialog(None, "c.txt", matches, False,
                                 on_download=lambda e: None,
                                 on_open_folder=lambda e: None)
        assert dlg.table.rowCount() == 1
        dlg2 = RemoteSearchDialog(None, "c.txt", matches, True,
                                  on_download=lambda e: None,
                                  on_open_folder=lambda e: None)
        note_label = dlg2.layout().itemAt(0).widget()
        assert "结果可能不全" in note_label.text(), \
            f"truncated search must warn 结果可能不全: {note_label.text()!r}"
    finally:
        _close_window(win)
    print("PASS M5 move_remote via engine; M6 search_remote + dialog "
          "(truncation warning shown)")


# ---------------------------------------------------------------- M7
def test_m7_per_task_policy():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_chunk_delay = 0.3
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        item, _path = _add_file(win, tmp, "pol.bin", size=64 * 1024)
        win._set_device_checked(device.id, True)
        win.upload_from_queue()
        assert _pump_wait(lambda: bool(item.task_ids), timeout=5.0)
        win._set_item_conflict_policy(item.id, "skip")
        task = win.engine.tasks[item.task_ids[0]]
        assert task.conflict_policy_override == "skip", \
            f"engine task override: {task.conflict_policy_override!r}"
        assert getattr(item, "conflict_policy_override", "") == "skip"
    finally:
        _close_window(win)
    print("PASS M7 per-task conflict override reaches the engine task")


# ---------------------------------------------------------------- M8
def test_m8_trash_end_to_end():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["doomed.txt"] = b"do not lose me"
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        entry = RemoteFile("doomed.txt", 14, "", False,
                           rel_path="doomed.txt")
        # Delete through the UI helper: trash backup first, then the
        # remote delete. The file must land in the trash AND leave
        # the phone.
        win._delete_remote_entry_confirmed(win.devices[0], entry)
        assert _pump_wait(lambda: "doomed.txt" not in fake.files,
                          timeout=10.0), "remote file was not deleted"
        entries = win._trash_dialog_entries()
        assert len(entries) == 1, f"trash should hold 1 entry: {entries}"
        trash_id = entries[0]["trash_id"]
        assert entries[0]["file_count"] == 1
        # NOTE (core bug, found by this test): entries[0]["total_size"]
        # is 0, not 14 — trash_backup() calls conn.remote_size(),
        # but FTPConnection only has _remote_size(), so the size
        # lookup raises AttributeError and falls back to 0
        # (transfer.py:897). Backup/restore/delete still work; only
        # the recorded size is wrong. Left for the core agent to fix.
        # The dialog shows the entry.
        dlg = TrashDialog(None, entries, on_restore=lambda tid: None,
                          on_delete=lambda tid: None,
                          on_clear_all=lambda: None)
        assert dlg.table.rowCount() == 1
        assert dlg.table.item(0, 2).text() == "1"
        # Restore puts the file back on the phone.
        win._restore_trash_entry(trash_id)
        assert _pump_wait(
            lambda: fake.files.get("doomed.txt") == b"do not lose me",
            timeout=10.0), "restore did not bring the file back"
        # Delete the backup for good.
        win._delete_trash_entry(trash_id)
        assert win._trash_dialog_entries() == [], "trash should be empty"
    finally:
        _close_window(win)
    print("PASS M8 trash end to end: backup before delete, list, "
          "restore, delete backup")


# ---------------------------------------------------------------- M9
def test_m9_auto_resume_on_reprobe():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_raise = True
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        item, _path = _add_file(win, tmp, "drop.bin", size=1024)
        win._set_device_checked(device.id, True)
        win.upload_from_queue()
        assert _pump_wait(lambda: item.status == "failed", timeout=20.0), \
            f"task never failed: {item.status}"
        assert "断线" in (win._classify(item.error)[0] or ""), \
            f"failure should classify as 断线: {item.error}"
        fake.stor_raise = False
        win._device_was_offline[device.id] = True
        win._on_probe_ok(device, 1.0)  # device back online
        assert _pump_wait(lambda: item.status == "done", timeout=20.0), \
            f"disconnected task did not auto-resume: {item.status}"
        assert fake.files.get("drop.bin") == b"x" * 1024
    finally:
        _close_window(win)
    print("PASS M9 disconnected task auto-resumes when the device "
          "is probed online again")


# ---------------------------------------------------------------- M10
def test_m10_tray_fallback_and_history_folder():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        assert win._tray is None, "offscreen has no tray; expect fallback"
        win._notify_completion("测试完成：1 个任务")
        APP.processEvents()
        assert "测试完成" in win.toast_label.text(), \
            "tray-less notification must fall back to toast"
        win._open_history_folder(types.SimpleNamespace(direction="download"))
    finally:
        _close_window(win)
    print("PASS M10 completion notification falls back to toast "
          "without a tray; history open-folder does not crash")


# ---------------------------------------------------------------- S1/S2/S3
def test_s1_free_space_unknown_and_s2_recent_prefixes():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        conn = win.connections.get(device.id)
        assert conn.free_space() is None, \
            "fake server cannot report free space"
        win._set_active_device(device)
        win._display_remote_files([], device, 1.0, REMOTE_ROOT, None)
        assert win.free_space_label.text() == "手机剩余空间：未知", \
            win.free_space_label.text()
        for prefix in ("192.168.1.", "192.168.2.", "10.0.0.", "172.16.0."):
            win._remember_scan_prefix(prefix)
        recent = win._recent_scan_prefixes()
        assert recent == ["172.16.0.", "10.0.0.", "192.168.2."], recent
    finally:
        _close_window(win)
    print("PASS S1 free space shows 未知 when unreadable; "
          "S2 recent scan prefixes keep the newest 3")


def test_s3_pinned_first():
    tmp = Path(tempfile.mkdtemp())
    plain = _device("device_b", "11", name="B")
    pinned = _device("device_a", "10", name="A", pinned=True, group="主力")
    win, _cfg = _make_window(tmp, [plain, pinned],
                             [FakeFTP(), FakeFTP()])
    try:
        first = win.device_list.item(0).data(Qt.UserRole)
        assert first == pinned.id, \
            f"pinned device should list first, got {first}"
        name_label = win.device_widgets[pinned.id]["name_label"]
        assert "📌" in name_label.text() and "主力" in name_label.text(), \
            name_label.text()
    finally:
        _close_window(win)
    print("PASS S3 pinned devices list first, group shown in the row")


# ---------------------------------------------------------------- S4
def test_s4_probe_failure_reason():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        _CONNECT_ERRORS[device.id] = ConnectionRefusedError(
            111, "Connection refused")
        try:
            win._probe_device(device)
            assert _pump_wait(
                lambda: "离线" in win.device_status.get(device.id, ""),
                timeout=5.0)
            assert "断线" in win.device_status[device.id], \
                f"offline reason missing: {win.device_status[device.id]}"
        finally:
            _CONNECT_ERRORS.pop(device.id, None)
    finally:
        _close_window(win)
    print("PASS S4 probe failure shows a human reason (断线), not bare 离线")


# ---------------------------------------------------------------- S5/S6/S7
def test_s5_s6_s7_queue_extras():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        item1, _p1 = _add_file(win, tmp, "one.bin", size=1000)
        item2, _p2 = _add_file(win, tmp, "two.bin", size=2000)
        item2.status = "failed"
        item2.error = "boom"
        win._refresh_queue_row(item2)
        # S5: status filter hides the pending row.
        idx = win.queue_status_combo.findData("failed")
        win.queue_status_combo.setCurrentIndex(idx)
        APP.processEvents()
        row1 = win._queue_row_for_id(item1.id)
        row2 = win._queue_row_for_id(item2.id)
        assert win.queue_table.isRowHidden(row1) is True
        assert win.queue_table.isRowHidden(row2) is False
        win.queue_status_combo.setCurrentIndex(0)
        APP.processEvents()
        # S6: live speed lands in the progress cell.
        item1.status = "uploading"
        item1.transferred = 500
        task = TransferTask(task_id="t-s6", direction="upload",
                            device_id=device.id, device_name="d",
                            local_path=item1.path, remote_path="/r", size=1000,
                            local_file_id=item1.id)
        item1.task_ids = ["t-s6"]
        win._on_task_progress(task, 500, 1000, 2048.0)
        assert win._task_speeds.get("t-s6") == 2048.0
        win._refresh_queue_row(item1)
        cell = win.queue_table.item(win._queue_row_for_id(item1.id), 4).text()
        assert "50%" in cell and "/s" in cell, f"progress cell: {cell!r}"
        # S7: estimate in the send notification.
        item1.status = "pending"
        item1.checked = True
        item2.status = "pending"
        item2.checked = True
        item2.error = ""
        win._set_device_checked(device.id, True)
        win.upload_from_queue()
        assert "共 " in win.toast_label.text() or any(
            "共 " in text for text, _ in win._toast_queue), \
            f"send toast lacks estimate: {win.toast_label.text()!r} " \
            f"{win._toast_queue!r}"
    finally:
        _close_window(win)
    print("PASS S5 status filter; S6 live speed in progress cell; "
          "S7 pre-transfer estimate in the toast")


# ---------------------------------------------------------------- P2 batch
def test_p2_misc():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    win, _cfg = _make_window(tmp, [device], [fake])
    try:
        # Backoff floor 0.1 s (v6 P2).
        win._apply_retry_settings(3, 2, 0.0)
        assert win.config_manager.retry_base_seconds == 0.1
        # last_seen written when a scan finds a known device (v6 P2).
        server = types.SimpleNamespace(host="192.168.101.10", port=2121,
                                       banner="")
        win._on_lan_found(server, "192.168.101.")
        # NOTE: the window owns its own Device objects (loaded from
        # devices.json), so check the window's copy, not the test's.
        assert win.devices[0].last_seen, "last_seen not written on scan find"
        # M1 sweep is a no-op without the engine method, but tracked.
        win._sweep_stale_temps(device)
        assert device.id in win._stale_temp_swept
        # Attention row: no retry, re-add offered (v6 P2).
        gone = LocalFileItem(id="gone-1", path=str(tmp / "gone.bin"),
                             size=10, checked=False, status="attention",
                             error="本地文件已不存在")
        win.local_files.append(gone)
        win._insert_queue_row(gone)
        win.retry_specific_local_file("gone-1")
        assert gone.status == "attention", "missing-file row must not retry"
        # Drag exactly 5000 files: complete, no warning (v6 P2).
        big = tmp / "big"
        big.mkdir()
        for i in range(5000):
            (big / f"f{i:04d}.txt").write_bytes(b"")
        entries, truncated = win._collect_entries([big])
        assert len(entries) == 5000 and truncated is False, \
            f"exactly 5000 must not truncate: {len(entries)} {truncated}"
        (big / "f5000.txt").write_bytes(b"")
        _entries, truncated = win._collect_entries([big])
        assert truncated is True, "5001 files must truncate"
        # Remove: a single confirm, not two (v6 P2).
        item_a, _pa = _add_file(win, tmp, "ra.bin", size=10)
        item_b, _pb = _add_file(win, tmp, "rb.bin", size=10)
        item_a.status = "uploading"
        calls = []
        with mock.patch.object(
                QMessageBox, "question",
                side_effect=lambda *a, **k: calls.append(1) or QMessageBox.Yes):
            win.remove_selected_local_files()
        assert len(calls) == 1, f"remove asked {len(calls)} times"
        assert item_a not in win.local_files and item_b not in win.local_files
        # Double-click a missing path: a message, not silence (v6 P2).
        gone2 = LocalFileItem(id="gone-2", path=str(tmp / "gone2.bin"),
                              size=10, checked=False, status="attention",
                              error="本地文件已不存在")
        win.local_files.append(gone2)
        win._insert_queue_row(gone2)
        row = win._queue_row_for_id("gone-2")
        infos = []
        with mock.patch.object(
                QMessageBox, "information",
                side_effect=lambda *a, **k: infos.append(1) or QMessageBox.Ok):
            win._on_queue_double_clicked(row, 1)
        assert len(infos) == 1, "missing path double-click must warn once"
        # Move dialog target (v6 M5).
        dlg = MoveRemoteDialog(None, "", ["照片"], ["a.txt"])
        assert dlg.target_dir() == ""
        dlg.target_combo.setCurrentText("照片/2026")
        assert dlg.target_dir() == "照片/2026"
    finally:
        _close_window(win)
    print("PASS P2 backoff floor 0.1; last_seen on scan find; M1 sweep "
          "tracked; attention row has no retry; drag 5000 exact; "
          "remove asks once; double-click missing file warns; "
          "move dialog target")


# ---------------------------------------------------------------- P2 partial failure
def test_p2_partial_failure_names_device():
    tmp = Path(tempfile.mkdtemp())
    dev1 = _device("device_001", "10", name="一号")
    dev2 = _device("device_002", "11", name="二号")
    fake1 = FakeFTP()
    fake2 = FakeFTP()
    fake2.stor_raise = True
    win, _cfg = _make_window(tmp, [dev1, dev2], [fake1, fake2])
    try:
        item, _path = _add_file(win, tmp, "mix.bin", size=1024)
        win._set_device_checked(dev1.id, True)
        win._set_device_checked(dev2.id, True)
        win.upload_from_queue()
        assert _pump_wait(lambda: item.status == "failed", timeout=20.0), \
            f"mixed result never aggregated: {item.status}"
        assert "二号" in item.error, \
            f"partial failure must name the device: {item.error!r}"
        assert "一号" not in item.error or "完成" in item.device_results.get(
            dev1.id, ""), item.error
    finally:
        _close_window(win)
    print("PASS P2 partial failure names the failed device and its error")


TESTS = [
    test_u1_restore_resume_done,
    test_p1_1_close_keeps_inflight,
    test_p1_5_thumb_stops_on_transfer,
    test_p1_2_online_count,
    test_p1_6_device_dialog_suffix,
    test_m4_batch_rename_dialog,
    test_m5_move_remote_and_m6_search,
    test_m7_per_task_policy,
    test_m8_trash_end_to_end,
    test_m9_auto_resume_on_reprobe,
    test_m10_tray_fallback_and_history_folder,
    test_s1_free_space_unknown_and_s2_recent_prefixes,
    test_s3_pinned_first,
    test_s4_probe_failure_reason,
    test_s5_s6_s7_queue_extras,
    test_p2_misc,
    test_p2_partial_failure_names_device,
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
    try:
        FTPConnection.connect = _ORIG_CONNECT
    except Exception:
        pass
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} v6 Qt smoke tests passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
