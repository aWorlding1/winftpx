# -*- coding: utf-8 -*-
"""v7 core tests: audit fixes R1/R2/R3/R6/R8/R4/R5/R7, P3 clean-ups,
Must M1/M2/M3/M4/M5/M6/M7/M10, Should S2/S6/S7/S8, S10 isolation pin.

Each test uses its own temporary work directory (no suite shares
~/windows_ftp) and cleans it up. Tests are named after the item they
cover. M1 is validated in two honest layers (see the M1 tests):
a fake-blocking-socket unit test for wrap_socket_interruptible, and
a FakeFTP stall end-to-end test for the watchdog. The real-socket
end-to-end part still needs a real device and is NOT claimed here.
Run: python3 tests/test_v7_core.py
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_ftp import FakeFTP, patch_connection
import winftpx.config as config_mod
import winftpx.ftp_client as fc
import winftpx.transfer as transfer_mod
from winftpx.config import ConfigManager, REMOTE_ROOT
from winftpx.ftp_client import (FTPConnection, FTPConnectionManager,
                                TEMP_SUFFIX, TransferCancelled,
                                wrap_socket_interruptible)
from winftpx.history import HistoryManager
from winftpx.lan_scan import scan_lan_ftp
from winftpx.models import (Device, LocalFileItem, RemoteFile, TransferTask)
from winftpx.transfer import TransferEngine
from winftpx.utils import (check_free_space, classify_error,
                           is_transient_transfer_error)

PASSED = []
FAILED = []


def _device(suffix="10"):
    return Device("device_001", suffix, prefix="192.168.101.")


def _attach_fake_connect(conn, fake):
    """v6's _fake_connect pattern: make conn.connect() re-attach the
    fake instead of dialling the real server. Needed by any test
    whose transfer retries or resumes — the engine closes the
    connection between attempts, and the next attempt's
    ensure_connected() would otherwise hit the real (blocked)
    network. Production connect() is untouched."""
    def _connect():
        conn.ftp = fake
        conn.server_banner = "Fake FTP"
        conn.system_name = "215 UNIX"
        conn._touch()
        return True
    conn.connect = _connect


def _manager(device, fake):
    conn = patch_connection(FTPConnection(device), fake)
    manager = FTPConnectionManager([device])
    manager.connections[device.id] = conn
    return manager, conn


def _engine(tmp, manager, **kw):
    history = HistoryManager(tmp / "history.json")
    history.load_event.wait(2.0)
    engine = TransferEngine(manager, history, post_to_ui=lambda fn: fn(),
                            retry_base_seconds=0.1, **kw)
    return engine, history


def _connect_real(device, fake):
    """Connect through the REAL FTPConnection.connect() with ftplib
    patched to return the fake — so probe_capabilities() runs."""
    conn = FTPConnection(device)
    with mock.patch("ftplib.FTP", return_value=fake):
        conn.connect()
    return conn


def _wait(pred, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def _wait_task(engine, task_id, timeout=20.0):
    _wait(lambda: engine.tasks[task_id].status in
          ("完成", "失败", "已取消", "待确认", "attention"), timeout)
    return engine.tasks[task_id]


def _tmp():
    return Path(tempfile.mkdtemp(prefix="winftpx-v7-"))


def _start_slow_upload(tmp, fake, size=3 * 1024 * 1024, delay=0.3):
    """Start one slow engine upload; returns (device, manager, conn,
    engine, history, task_id) once the task is "传输中"."""
    device = _device()
    fake.stor_chunk_delay = delay
    manager, conn = _manager(device, fake)
    engine, history = _engine(tmp, manager)
    src = tmp / "big.bin"
    src.write_bytes(b"U" * size)
    item = LocalFileItem(id="i1", path=str(src), size=size)
    engine.enqueue_uploads([item], [device])
    task_id = item.task_ids[0]
    assert _wait(lambda: engine.tasks[task_id].status == "传输中",
                 timeout=10.0), "slow upload never started"
    return device, manager, conn, engine, history, task_id


# ---------------------------------------------------------------- R6
def test_r6_busy_ops_refused_while_transferring():
    """R6: while a transfer owns the connection, trash backup,
    search, free-space probe and remote_exists all refuse instead
    of interleaving on the one control connection — and the live
    transfer still completes afterwards (its busy flag was NOT
    cleared out from under it)."""
    tmp = _tmp()
    engine = None
    try:
        device, manager, conn, engine, history, task_id = (
            _start_slow_upload(tmp, FakeFTP()))
        for fn, name in (
                (lambda: engine.trash_backup(device, ["a.txt"]),
                 "trash_backup"),
                (lambda: conn.search_remote("a"), "search_remote"),
                (lambda: conn.free_space(), "free_space"),
                (lambda: conn.remote_exists("a.txt"), "remote_exists")):
            try:
                fn()
                raise AssertionError(f"{name} must refuse while busy")
            except RuntimeError as exc:
                assert "忙" in str(exc) or "传输进行中" in str(exc), \
                    f"{name}: {exc}"
        assert conn.transfer_active.is_set(), \
            "busy flag must survive the refused attempts"
        task = _wait_task(engine, task_id)
        assert task.status == "完成", (task.status, task.error)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_r6_restore_refused_while_transferring():
    """R6: restore_trash refuses with "传输进行中，稍后再恢复"
    while a transfer owns the connection."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["a.txt"] = b"hello"
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        tid = engine.trash_backup(device, ["a.txt"])
        assert tid
        # Start a slow upload on the same connection.
        fake.stor_chunk_delay = 0.3
        src = tmp / "big.bin"
        src.write_bytes(b"U" * (3 * 1024 * 1024))
        item = LocalFileItem(id="i1", path=str(src), size=3 * 1024 * 1024)
        engine.enqueue_uploads([item], [device])
        task_id = item.task_ids[0]
        assert _wait(lambda: engine.tasks[task_id].status == "传输中",
                     timeout=10.0)
        try:
            engine.restore_trash(tid)
            raise AssertionError("restore must refuse while busy")
        except RuntimeError as exc:
            assert str(exc) == "传输进行中，稍后再恢复", str(exc)
        task = _wait_task(engine, task_id)
        assert task.status == "完成", (task.status, task.error)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_r6_finally_clears_flag_only_for_owner():
    """R6: upload()/download() finally blocks only clear the busy
    flag when the finishing thread IS the owner. (Simulated by
    stealing ownership mid-transfer in the progress callback: the
    old unconditional clear would drop the flag here.)"""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        conn = patch_connection(FTPConnection(device), fake)
        src = tmp / "a.txt"
        src.write_bytes(b"hello")

        def _cb(done, total):
            conn._transfer_owner = 999999  # another thread's id

        final = conn.upload(src, _cb)
        assert final == "a.txt"
        assert conn.transfer_active.is_set(), \
            "flag must NOT be cleared by a non-owner finally"
    finally:
        conn.transfer_active.clear()
        conn._transfer_owner = None
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- R2
def test_r2_feat_partial_list_only_trusts_positive():
    """R2: FEAT 211 listing only UTF8 must NOT poison SIZE/MDTM/MLSD
    to False — unlisted features stay None and are probed
    individually, so verification / skip-compare / the M2 guard keep
    working on such servers."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        fake.feat_reply = "211-Features:\n UTF8\n211 End"
        fake.files["a.txt"] = b"X"
        conn = _connect_real(device, fake)
        assert conn.capabilities.get("size") is True, conn.capabilities
        assert conn.capabilities.get("mdtm") is True, conn.capabilities
        assert conn.capabilities.get("mlsd") is True, conn.capabilities
        assert conn.capabilities.get("rest") is None, conn.capabilities
        # Each unlisted command was probed exactly once.
        assert fake.command_counts.get("SIZE") == 1, fake.command_counts
        assert fake.command_counts.get("MDTM") == 1, fake.command_counts
        assert fake.command_counts.get("MLSD") == 1, fake.command_counts
        # And SIZE really works afterwards (not "exists_unverified").
        assert conn._remote_size("a.txt") == 1
        from winftpx.utils import parse_remote_time
        assert conn._compare_remote(
            "a.txt", 1, parse_remote_time("20261129090000")) == "identical"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_r2_feat_full_list_skips_individual_probes():
    """R2: when FEAT lists SIZE/MDTM/MLSD, no individual probe is
    sent for them (the positive answers are trusted)."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        fake.feat_reply = "211-Features:\n SIZE\n MDTM\n MLSD\n211 End"
        conn = _connect_real(device, fake)
        assert conn.capabilities.get("size") is True
        assert conn.capabilities.get("mdtm") is True
        assert conn.capabilities.get("mlsd") is True
        assert fake.command_counts.get("SIZE", 0) == 0, fake.command_counts
        assert fake.command_counts.get("MDTM", 0) == 0, fake.command_counts
        assert fake.command_counts.get("MLSD", 0) == 0, fake.command_counts
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- R3
def test_r3_remote_mtime_absolute_despite_cwd():
    """R3: remote_mtime / remote_size probe the ABSOLUTE path even
    when the connection's cwd is inside a subdirectory (the old
    relative probe read 照片/照片/d.bin and missed, or read the
    wrong same-name file)."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        fake.dirs.add("照片")
        fake.files["照片/d.bin"] = b"12345"
        fake.files["d.bin"] = b"12"
        fake.set_mtime("照片/d.bin", 1780001000.0)
        fake.set_mtime("d.bin", 1780000000.0)
        conn = patch_connection(FTPConnection(device), fake)
        fake.cwd(REMOTE_ROOT + "照片")  # simulate browsing the subdir
        assert conn.remote_mtime("照片/d.bin") == 1780001000.0
        assert conn.remote_mtime("d.bin") == 1780000000.0
        assert conn.remote_size("照片/d.bin") == 5
        assert conn.remote_size("d.bin") == 2
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_r3_trash_size_correct_from_subdir():
    """R3: trash_backup's size probe from inside a subdirectory no
    longer reports 0 for a 99-byte file."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.dirs.add("照片")
        fake.files["照片/a.txt"] = b"x" * 99
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        fake.cwd(REMOTE_ROOT + "照片")
        tid = engine.trash_backup(device, ["照片/a.txt"])
        assert tid
        assert engine.list_trash()[0]["total_size"] == 99
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- R1
def test_r1_deleted_device_methods():
    """R1: FTPConnectionManager.get() returns None for a deleted
    device, and every M1/M8 method honours its contract value
    instead of raising KeyError."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["a.txt"] = b"hello"
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        tid = engine.trash_backup(device, ["a.txt"])
        assert tid
        task = TransferTask(task_id="t1", direction="upload",
                            device_id=device.id, device_name="d",
                            local_path=str(tmp / "a.txt"),
                            remote_path=REMOTE_ROOT + "a.txt", size=5,
                            status="已暂停", paused=True)
        engine.tasks["t1"] = task
        manager.update_devices([])
        assert manager.get(device.id) is None
        assert engine.trash_backup(device, ["a.txt"]) == ""
        assert engine.cleanup_stale_temps(device) == 0
        assert engine.restore_trash(tid) is False
        assert engine.cleanup_temp_for_task(task) is False
        assert engine.remove_task("t1") is True
        assert "t1" not in engine.tasks
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_r1_prune_tasks_survives_cleanup_failure():
    """R1: _prune_tasks never lets a temp-cleanup failure re-mark
    the just-finished task as failed (the old KeyError path did)."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        manager = FTPConnectionManager([device])
        engine, history = _engine(tmp, manager)
        for i in range(2000):
            t = TransferTask(task_id=f"f{i}", direction="upload",
                             device_id=device.id, device_name="d",
                             local_path="/x", remote_path="/y", size=1,
                             status="失败")
            engine.tasks[t.task_id] = t
        done = TransferTask(task_id="done1", direction="upload",
                            device_id=device.id, device_name="d",
                            local_path="/x", remote_path="/y", size=1,
                            status="完成")
        engine.tasks["done1"] = done
        orig = engine.cleanup_temp_for_task

        def _boom(task):
            raise RuntimeError("boom in cleanup")

        engine.cleanup_temp_for_task = _boom
        try:
            engine._prune_tasks()  # must not raise
        finally:
            engine.cleanup_temp_for_task = orig
        assert engine.tasks["done1"].status == "完成"
        assert len(engine.tasks) == 2000
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- R8
def test_r8_retry_disconnected_failed_device_scope():
    """R8: retry_disconnected_failed(device_id) only re-queues that
    device's "断线" failures; None keeps the whole-table behaviour."""
    tmp = _tmp()
    engine = None
    try:
        dev1 = Device("device_001", "10", prefix="192.168.101.")
        dev2 = Device("device_002", "11", prefix="192.168.101.")
        fake1, fake2 = FakeFTP(), FakeFTP()
        fake1.files["a.txt"] = b"A"
        fake2.files["b.txt"] = b"B"
        manager = FTPConnectionManager([dev1, dev2])
        manager.connections[dev1.id] = patch_connection(
            FTPConnection(dev1), fake1)
        manager.connections[dev2.id] = patch_connection(
            FTPConnection(dev2), fake2)
        engine, history = _engine(tmp, manager)
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = tmp / "dl"
        try:
            t1 = TransferTask(task_id="d1", direction="download",
                              device_id=dev1.id, device_name="d1",
                              local_path=str(tmp / "dl" / "a.txt"),
                              remote_path=REMOTE_ROOT + "a.txt", size=1,
                              status="失败",
                              error="Connection reset by peer")
            t2 = TransferTask(task_id="d2", direction="download",
                              device_id=dev2.id, device_name="d2",
                              local_path=str(tmp / "dl" / "b.txt"),
                              remote_path=REMOTE_ROOT + "b.txt", size=1,
                              status="失败",
                              error="Connection reset by peer")
            engine.tasks["d1"] = t1
            engine.tasks["d2"] = t2
            assert engine.retry_disconnected_failed(
                device_id=dev1.id) == 1
            assert engine.tasks["d1"].status in ("等待", "传输中", "完成")
            assert engine.tasks["d2"].status == "失败"
            assert _wait_task(engine, "d1").status == "完成"
            assert engine.tasks["d2"].status == "失败"
            assert engine.retry_disconnected_failed() == 1
            assert _wait_task(engine, "d2").status == "完成"
        finally:
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- R4/R5
def test_r4_cleanup_stale_temps_recursive():
    """R4: cleanup_stale_temps walks the whole tree now — a 10-day
    old temp inside 照片/ is cleaned, a fresh one is kept, and plain
    files are never touched."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.dirs.add("照片")
        old = time.time() - 10 * 86400
        fake.files["old1.uploading"] = b"x"
        fake.set_mtime("old1.uploading", old)
        fake.files["照片/old2.uploading"] = b"y"
        fake.set_mtime("照片/old2.uploading", old)
        fake.files["fresh.uploading"] = b"z"
        fake.set_mtime("fresh.uploading", time.time())
        fake.files["keep.txt"] = b"keep"
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        assert engine.cleanup_stale_temps(device, 7) == 2
        assert "old1.uploading" not in fake.files
        assert "照片/old2.uploading" not in fake.files
        assert "fresh.uploading" in fake.files
        assert "keep.txt" in fake.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_r5_cleanup_skips_live_task_temp():
    """R5: an expired temp belonging to a LIVE task (传输中) is
    skipped; an expired temp of a PAUSED task is still cleared
    (resume restarts from zero and self-heals)."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        old = time.time() - 10 * 86400
        src = tmp / "live.bin"
        src.write_bytes(b"LIVE")
        src2 = tmp / "paused.bin"
        src2.write_bytes(b"PAUSED")
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        live = TransferTask(task_id="live1", direction="upload",
                            device_id=device.id, device_name="d",
                            local_path=str(src),
                            remote_path=REMOTE_ROOT + "live.bin", size=4,
                            status="传输中")
        paused = TransferTask(task_id="paused1", direction="upload",
                              device_id=device.id, device_name="d",
                              local_path=str(src2),
                              remote_path=REMOTE_ROOT + "paused.bin",
                              size=6, status="已暂停", paused=True)
        engine.tasks["live1"] = live
        engine.tasks["paused1"] = paused
        live_temp = FTPConnection.temp_name_for(
            device.id, "live.bin", src, "live1")
        paused_temp = FTPConnection.temp_name_for(
            device.id, "paused.bin", src2, "paused1")
        fake.files[live_temp] = b"partial"
        fake.set_mtime(live_temp, old)
        fake.files[paused_temp] = b"partial"
        fake.set_mtime(paused_temp, old)
        assert engine.cleanup_stale_temps(device, 7) == 1
        assert live_temp in fake.files
        assert paused_temp not in fake.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- R7
def test_r7_config_guard_all_invalid_devices():
    """R7: a devices list whose entries are ALL invalid loads the
    defaults AND sets the refuse-overwrite guard — the next save
    must not silently replace the user's hand-written file."""
    tmp = _tmp()
    try:
        path = tmp / "devices.json"
        path.write_text(json.dumps({
            "settings": {}, "devices": [
                {"id": "d1", "host_suffix": "999",
                 "name": "my phone", "prefix": "192.168.101."}]},
            ensure_ascii=False), encoding="utf-8")
        cm = ConfigManager(path)
        devices = cm.load()
        assert len(devices) == 2, devices  # defaults
        assert cm._loaded_defaults_because_corrupt is True
        assert "设备列表为空或全部无效" in cm.load_warning
        before = path.read_text(encoding="utf-8")
        try:
            cm.save(devices)
            raise AssertionError("save must refuse while guarded")
        except RuntimeError:
            pass
        assert path.read_text(encoding="utf-8") == before
        assert "my phone" in before
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_r7_config_guard_explicit_empty_list():
    """R7: an explicit "devices": [] is the user's choice — it also
    loads defaults with the guard set, not silently replaced."""
    tmp = _tmp()
    try:
        path = tmp / "devices.json"
        path.write_text(json.dumps({"settings": {}, "devices": []}),
                        encoding="utf-8")
        cm = ConfigManager(path)
        assert len(cm.load()) == 2
        assert cm._loaded_defaults_because_corrupt is True
        try:
            cm.save(cm.load())
            raise AssertionError("save must refuse while guarded")
        except RuntimeError:
            pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_r7_config_no_guard_when_devices_key_absent():
    """R7 (negative): a file with no "devices" key at all is just an
    old / settings-only file — defaults load WITHOUT the guard, and
    saving still works."""
    tmp = _tmp()
    try:
        path = tmp / "devices.json"
        path.write_text(json.dumps({"settings": {}}), encoding="utf-8")
        cm = ConfigManager(path)
        devices = cm.load()
        assert len(devices) == 2
        assert cm._loaded_defaults_because_corrupt is False
        cm.save(devices)  # must not raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- D-P2-1
def test_p2_1_remote_size_without_connection_returns_none():
    """D-P2-1: _remote_size / remote_size / remote_mtime return None
    (not a bare assert crash) when no connection is established."""
    device = _device()
    conn = FTPConnection(device)
    assert conn.ftp is None
    assert conn._remote_size("a.txt") is None
    assert conn.remote_size("a.txt") is None
    assert conn.remote_mtime("a.txt") is None
    assert conn._remote_mtime_candidates("a.txt") == []


def test_p2_1_trash_backup_without_connection_returns_empty():
    """D-P2-1: trash_backup connects first and degrades cleanly to
    "" when the device cannot be reached at all."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        conn = FTPConnection(device)

        def _no_connect():
            raise ConnectionRefusedError("no server")

        conn.connect = _no_connect
        manager = FTPConnectionManager([device])
        manager.connections[device.id] = conn
        engine, history = _engine(tmp, manager)
        assert engine.trash_backup(device, ["a.txt"]) == ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- E-P3
def test_p3_classify_552_553_reply_code():
    """E: "552"/"553" are matched as FTP reply codes now, like "530"
    — file552.txt / file553.txt no longer misclassify."""
    assert classify_error("550 file552.txt: No such file")[0] != "空间不足"
    assert classify_error("550 file553.txt not found")[0] != "权限"
    assert classify_error("552 Disk full")[0] == "空间不足"
    assert classify_error("552 Requested file action aborted")[0] == "空间不足"
    assert classify_error("553 Permission denied")[0] == "权限"


def test_p3_move_remote_same_name_fires_callback():
    """E: moving a file onto itself fires one success callback
    instead of silently returning (the UI dialog had no response)."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["a.txt"] = b"X"
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        seen = []
        engine.on_remote_operation = (
            lambda kind, did, target, ok, err: seen.append(
                (kind, did, target, ok, err)))
        engine.move_remote(device, "a.txt", "a.txt")
        assert _wait(lambda: len(seen) == 1, timeout=5.0), seen
        assert seen[0][:4] == ("move", device.id, "a.txt", True), seen
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M1
def test_m1_wrap_socket_interruptible_cancel():
    """M1 layer 1 (unit): a recv on a silent socketpair returns with
    TransferCancelled within 2s once the cancel event is set, and
    normal data still flows when nothing is cancelled."""
    a, b = socket.socketpair()
    try:
        cancel = threading.Event()
        wrapped = wrap_socket_interruptible(a, cancel)
        errors = []

        def _recv():
            try:
                wrapped.recv(1024)
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=_recv, daemon=True)
        started = time.monotonic()
        t.start()
        time.sleep(0.2)
        cancel.set()
        t.join(timeout=2.0)
        assert not t.is_alive(), "recv did not return after cancel"
        assert time.monotonic() - started < 2.0
        assert errors and isinstance(errors[0], TransferCancelled), errors
        # Data still flows when nothing is cancelled.
        wrapped2 = wrap_socket_interruptible(a, threading.Event())
        b.sendall(b"hello")
        assert wrapped2.recv(1024) == b"hello"
        # The stall event maps to a hard reset (engine retries it).
        stall = threading.Event()
        wrapped3 = wrap_socket_interruptible(a, threading.Event(), stall)
        errors3 = []

        def _recv3():
            try:
                wrapped3.recv(1024)
            except Exception as exc:
                errors3.append(exc)

        t3 = threading.Thread(target=_recv3, daemon=True)
        t3.start()
        time.sleep(0.2)
        stall.set()
        t3.join(timeout=2.0)
        assert not t3.is_alive(), "recv did not return after stall"
        assert errors3 and isinstance(errors3[0], ConnectionResetError), \
            errors3
    finally:
        a.close()
        b.close()


def test_m1_wrap_socket_interruptible_sendall_cancel():
    """M1 layer 1 (unit): a sendall that cannot drain because the
    peer never reads is interrupted by the cancel event within 2s."""
    a, b = socket.socketpair()
    try:
        a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        b.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        cancel = threading.Event()
        wrapped = wrap_socket_interruptible(a, cancel)
        errors = []

        def _send():
            try:
                wrapped.sendall(b"X" * (4 * 1024 * 1024))
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=_send, daemon=True)
        started = time.monotonic()
        t.start()
        time.sleep(0.2)
        cancel.set()
        t.join(timeout=2.0)
        assert not t.is_alive(), "sendall did not return after cancel"
        assert time.monotonic() - started < 2.0
        assert errors and isinstance(errors[0], TransferCancelled), errors
    finally:
        a.close()
        b.close()


def test_m1_watchdog_retries_stalled_download():
    """M1 layer 2 (end-to-end): a download that stalls mid-transfer
    is interrupted by the watchdog (stall_timeout_seconds=1),
    classified as a disconnection, and completes on the retry.
    Honest scope: this runs against FakeFTP's injected stall, not a
    real socket — the real-socket end-to-end still needs a device."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["big.bin"] = b"Z" * 100000
        fake.stall_after_bytes = 1000
        manager, conn = _manager(device, fake)
        _attach_fake_connect(conn, fake)
        engine, history = _engine(tmp, manager, stall_timeout_seconds=1)
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = tmp / "dl"
        try:
            started = time.monotonic()
            engine.enqueue_downloads([RemoteFile("big.bin", 100000)], device)
            task_id = next(iter(engine.tasks))
            task = _wait_task(engine, task_id, timeout=20.0)
            elapsed = time.monotonic() - started
            assert task.status == "完成", (task.status, task.error)
            assert task.attempt == 2, task.attempt
            assert elapsed < 10.0, f"watchdog retry took {elapsed:.1f}s"
            local = tmp / "dl" / "big.bin"
            assert local.read_bytes() == b"Z" * 100000
        finally:
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m1_watchdog_retries_stalled_upload():
    """M1 layer 2 (end-to-end): an upload that stalls mid-transfer
    is interrupted by the watchdog, the partial temp is kept, and
    the retry RESUMES from it and completes (remote content intact)."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.stall_after_bytes = 1500000
        manager, conn = _manager(device, fake)
        _attach_fake_connect(conn, fake)
        engine, history = _engine(tmp, manager, stall_timeout_seconds=1)
        src = tmp / "a.txt"
        content = b"U" * (3 * 1024 * 1024)
        src.write_bytes(content)
        item = LocalFileItem(id="i1", path=str(src), size=len(content))
        started = time.monotonic()
        engine.enqueue_uploads([item], [device])
        task = _wait_task(engine, item.task_ids[0], timeout=20.0)
        elapsed = time.monotonic() - started
        assert task.status == "完成", (task.status, task.error)
        assert task.attempt == 2, task.attempt
        assert elapsed < 10.0, f"watchdog retry took {elapsed:.1f}s"
        assert fake.files.get("a.txt") == content
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M2
def test_m2_download_dir_persists():
    """M2: download_dir travels with the task (custom dir used as
    local_path base), survives queue.json save/load, and a resumed
    task lands in the custom dir."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["big.bin"] = b"B" * (2 * 1024 * 1024 + 100)
        fake.retr_chunk_delay = 0.2
        manager, conn = _manager(device, fake)
        _attach_fake_connect(conn, fake)
        engine, history = _engine(tmp, manager)
        custom = tmp / "custom"
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = tmp / "dl"
        try:
            total = engine.enqueue_downloads(
                [RemoteFile("big.bin", 2 * 1024 * 1024 + 100)], device,
                download_dir=str(custom))
            assert total == 1
            task_id = next(iter(engine.tasks))
            task = engine.tasks[task_id]
            assert task.download_dir == str(custom)
            assert task.local_path == str(custom / "big.bin")
            assert _wait(lambda: task.status == "传输中", timeout=10.0)
            assert engine.pause_task(task_id) is True
            assert _wait(lambda: task.status == "已暂停", timeout=10.0)
            engine.save_queue_to_disk()
            data = json.loads((tmp / "queue.json").read_text(
                encoding="utf-8"))
            assert data["tasks"][0]["download_dir"] == str(custom)
            assert data["tasks"][0]["local_path"] == str(
                custom / "big.bin")
            engine.shutdown()
            engine = None
            history.close()
            history2 = HistoryManager(tmp / "history2.json")
            history2.load_event.wait(2.0)
            engine2 = TransferEngine(manager, history2,
                                     post_to_ui=lambda fn: fn(),
                                     retry_base_seconds=0.1,
                                     queue_path=tmp / "queue.json")
            try:
                restored, missing = engine2.load_queue_from_disk()
                assert restored == 1, (restored, missing)
                task2 = engine2.tasks[task_id]
                assert task2.download_dir == str(custom)
                assert task2.local_path == str(custom / "big.bin")
                assert task2.status == "已暂停"
                assert engine2.resume_task(task_id) is True
                task2 = _wait_task(engine2, task_id)
                assert task2.status == "完成", (task2.status, task2.error)
                assert (custom / "big.bin").read_bytes() == \
                    b"B" * (2 * 1024 * 1024 + 100)
            finally:
                engine2.shutdown()
                history2.close()
        finally:
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m2_download_dir_default_is_local_root():
    """M2: download_dir="" keeps the old behaviour — local_path is
    built under LOCAL_ROOT."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["a.txt"] = b"X"
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = tmp / "dl"
        try:
            engine.enqueue_downloads([RemoteFile("a.txt", 1)], device)
            task = engine.tasks[next(iter(engine.tasks))]
            assert task.download_dir == ""
            assert task.local_path == str(tmp / "dl" / "a.txt")
            task = _wait_task(engine, task.task_id)
            assert task.status == "完成", (task.status, task.error)
            assert (tmp / "dl" / "a.txt").read_bytes() == b"X"
        finally:
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M3
def test_m3_download_preserves_remote_mtime():
    """M3: after a successful download the local file's mtime equals
    the remote mtime (and a file without one downloads normally)."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["photo.jpg"] = b"PHOTO"
        remote_mtime = 1700000000.0
        fake.set_mtime("photo.jpg", remote_mtime)
        fake.files["plain.txt"] = b"PLAIN"  # no mtime record
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = tmp / "dl"
        try:
            engine.enqueue_downloads(
                [RemoteFile("photo.jpg", 5), RemoteFile("plain.txt", 5)],
                device)
            task_ids = list(engine.tasks)
            assert len(task_ids) == 2
            for task_id in task_ids:
                task = _wait_task(engine, task_id)
                assert task.status == "完成", (task.status, task.error)
            local = tmp / "dl" / "photo.jpg"
            assert local.read_bytes() == b"PHOTO"
            assert abs(local.stat().st_mtime - remote_mtime) < 1.0, \
                local.stat().st_mtime
        finally:
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M4
def test_m4_folder_size():
    """M4: folder_size sums a tree via list_recursive; the
    truncated flag fires when the walk is capped, and "" sizes the
    whole device root."""
    device = _device()
    fake = FakeFTP()
    fake.dirs.update({"photos", "photos/2026"})
    fake.files["photos/a.jpg"] = b"A" * 10
    fake.files["photos/2026/b.jpg"] = b"B" * 20
    fake.files["top.txt"] = b"C" * 5
    conn = patch_connection(FTPConnection(device), fake)
    assert conn.folder_size("photos") == (30, False)
    assert conn.folder_size("") == (35, False)
    orig = fc._MAX_RECURSIVE_FILES
    fc._MAX_RECURSIVE_FILES = 2
    try:
        total, truncated = conn.folder_size("")
        assert truncated is True
        assert 0 < total < 35
    finally:
        fc._MAX_RECURSIVE_FILES = orig


# ---------------------------------------------------------------- M5
def test_m5_prune_trash_by_age_and_size():
    """M5: prune_trash deletes entries older than the age cap, then
    oldest-first until the total is under the size cap; only backup
    dirs are ever removed."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["f1.txt"] = b"1" * 100
        fake.files["f2.txt"] = b"2" * 200
        fake.files["f3.txt"] = b"3" * 300
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        ids = [engine.trash_backup(device, [f"f{i}.txt"]) for i in (1, 2, 3)]
        assert all(ids)
        # Age one entry 40 days.
        old_dir = tmp / "trash" / ids[0]
        manifest = json.loads((old_dir / "manifest.json").read_text(
            encoding="utf-8"))
        manifest["created_at"] = time.time() - 40 * 86400
        (old_dir / "manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8")
        assert engine.prune_trash(max_age_days=30,
                                  max_total_bytes=2 * 1024 ** 3) == 1
        remaining = [e["trash_id"] for e in engine.list_trash()]
        assert ids[0] not in remaining and len(remaining) == 2
        # Size cap: 500 B total, 350 B cap -> oldest (200 B) goes.
        assert engine.prune_trash(max_age_days=30,
                                  max_total_bytes=350) == 1
        remaining = [e["trash_id"] for e in engine.list_trash()]
        assert remaining == [ids[2]]
        assert (tmp / "trash" / ids[2]).is_dir()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M6
def _upload_with_policy(tmp, fake, policy, content, preexisting,
                        local_mtime, remote_mtime):
    """Upload a.txt with the given policy; returns (task, engine,
    history, conn). Caller owns the engine shutdown."""
    device = _device()
    fake.files["a.txt"] = preexisting
    if remote_mtime:
        fake.set_mtime("a.txt", remote_mtime)
    manager, conn = _manager(device, fake)
    engine, history = _engine(tmp, manager)
    engine.set_conflict_policy(policy)
    src = tmp / "a.txt"
    src.write_bytes(content)
    if local_mtime:
        os.utime(src, (local_mtime, local_mtime))
    item = LocalFileItem(id="i1", path=str(src), size=len(content))
    engine.enqueue_uploads([item], [device])
    return _wait_task(engine, item.task_ids[0]), engine, history, conn


def test_m6_newer_upload_skips_when_remote_newer():
    """M6: local older than remote -> upload skipped with
    skip_reason "已是最新", remote file untouched."""
    tmp = _tmp()
    engine = None
    try:
        fake = FakeFTP()
        task, engine, history, conn = _upload_with_policy(
            tmp, fake, "newer", b"LOCAL!", b"REMOTE",
            local_mtime=1700000000.0, remote_mtime=1700003600.0)
        assert task.status == "完成", (task.status, task.error)
        assert task.skipped is True
        assert task.skip_reason == "已是最新"
        assert fake.files["a.txt"] == b"REMOTE"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m6_newer_upload_sends_when_local_newer():
    """M6: local newer than remote -> upload overwrites in place
    (same name, no rename)."""
    tmp = _tmp()
    engine = None
    try:
        fake = FakeFTP()
        task, engine, history, conn = _upload_with_policy(
            tmp, fake, "newer", b"LOCAL!", b"REMOTE",
            local_mtime=1700003600.0, remote_mtime=1700000000.0)
        assert task.status == "完成", (task.status, task.error)
        assert task.skipped is False
        assert fake.files["a.txt"] == b"LOCAL!"
        assert "a (1).txt" not in fake.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m6_newer_upload_degrades_to_rename_when_no_mtime():
    """M6: remote mtime unreadable (MDTM unsupported) -> policy
    degrades to "rename" (both files kept) and the connection
    records the degrade hint."""
    tmp = _tmp()
    engine = None
    try:
        fake = FakeFTP()
        fake.mdtm_unsupported = True
        task, engine, history, conn = _upload_with_policy(
            tmp, fake, "newer", b"NEW!", b"OLD!",
            local_mtime=1700003600.0, remote_mtime=1700000000.0)
        assert task.status == "完成", (task.status, task.error)
        assert task.skipped is False
        assert fake.files["a.txt"] == b"OLD!"
        assert fake.files.get("a (1).txt") == b"NEW!"
        assert conn.last_policy_degraded.startswith("newer→rename"), \
            conn.last_policy_degraded
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m6_newer_download_skips_when_local_newer():
    """M6: download side — local newer than remote -> skipped with
    skip_reason "已是最新", local file untouched."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["a.txt"] = b"REMOTE"
        fake.set_mtime("a.txt", 1700000000.0)
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        engine.set_conflict_policy("newer")
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = tmp / "dl"
        try:
            local = tmp / "dl" / "a.txt"
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b"LOCAL")
            os.utime(local, (1700003600.0, 1700003600.0))
            engine.enqueue_downloads([RemoteFile("a.txt", 6)], device)
            task = _wait_task(engine, next(iter(engine.tasks)))
            assert task.status == "完成", (task.status, task.error)
            assert task.skipped is True
            assert task.skip_reason == "已是最新"
            assert local.read_bytes() == b"LOCAL"
        finally:
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m6_newer_download_sends_when_remote_newer():
    """M6: download side — remote newer than local -> downloads
    and replaces the local file."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["a.txt"] = b"REMOTE"
        fake.set_mtime("a.txt", 1700003600.0)
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        engine.set_conflict_policy("newer")
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = tmp / "dl"
        try:
            local = tmp / "dl" / "a.txt"
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b"LOCAL")
            os.utime(local, (1700000000.0, 1700000000.0))
            engine.enqueue_downloads([RemoteFile("a.txt", 6)], device)
            task = _wait_task(engine, next(iter(engine.tasks)))
            assert task.status == "完成", (task.status, task.error)
            assert task.skipped is False
            assert local.read_bytes() == b"REMOTE"
        finally:
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m6_newer_download_degrades_to_rename_when_no_mtime():
    """M6: download side — remote mtime unreadable (MDTM
    unsupported) -> downloads normally but lands as a renamed copy
    ("a (1).txt"), the local file untouched, and the degrade hint is
    recorded on the connection."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.mdtm_unsupported = True
        fake.files["a.txt"] = b"REMOTE"
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        engine.set_conflict_policy("newer")
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = tmp / "dl"
        try:
            local = tmp / "dl" / "a.txt"
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b"LOCAL")
            engine.enqueue_downloads([RemoteFile("a.txt", 6)], device)
            task = _wait_task(engine, next(iter(engine.tasks)))
            assert task.status == "完成", (task.status, task.error)
            assert task.skipped is False
            assert local.read_bytes() == b"LOCAL"  # untouched
            renamed = Path(task.local_path)
            assert renamed.name == "a (1).txt", task.local_path
            assert renamed.read_bytes() == b"REMOTE"
            assert conn.last_policy_degraded.startswith("newer→rename"), \
                conn.last_policy_degraded
        finally:
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m6_newer_policy_accepted():
    """M6: "newer" is accepted by config validation, the engine's
    global policy setter, and the per-task override — bogus values
    are still rejected."""
    tmp = _tmp()
    engine = None
    try:
        cm = ConfigManager(tmp / "devices.json")
        cm._apply_settings({"conflict_policy": "newer"})
        assert cm.conflict_policy == "newer"
        cm._apply_settings({"conflict_policy": "bogus"})
        assert cm.conflict_policy == "rename"
        device = _device()
        manager = FTPConnectionManager([device])
        engine, history = _engine(tmp, manager)
        assert engine.set_conflict_policy("newer") == "newer"
        assert engine.set_conflict_policy("bogus") == "rename"
        task = TransferTask(task_id="t1", direction="upload",
                            device_id=device.id, device_name="d",
                            local_path="/x", remote_path="/y", size=1)
        engine.tasks["t1"] = task
        assert engine.set_task_conflict_policy("t1", "newer") is True
        assert task.conflict_policy_override == "newer"
        assert engine.set_task_conflict_policy("t1", "bogus") is False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M7
def test_m7_move_task_reorders_execution():
    """M7: move_task("top") reorders the waiting queue and the
    execution order follows it; running/edge/unknown moves return
    False; the new order is persisted in queue.json."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.stor_chunk_delay = 0.3  # ~0.9s per 3 MB file
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        started = []
        engine.on_task_started = lambda task: started.append(
            Path(task.local_path).name)
        items = []
        for i in range(4):
            src = tmp / f"f{i}.bin"
            src.write_bytes(bytes([ord("A") + i]) * (3 * 1024 * 1024))
            items.append(LocalFileItem(id=f"i{i}", path=str(src),
                                       size=3 * 1024 * 1024))
        engine.enqueue_uploads([items[0]], [device])
        first_id = items[0].task_ids[0]
        assert _wait(lambda: engine.tasks[first_id].status == "传输中",
                     timeout=10.0)
        engine.enqueue_uploads(items[1:], [device])
        id1, id2, id3 = (items[i].task_ids[0] for i in (1, 2, 3))
        assert engine.move_task(id3, "top") is True
        assert engine.move_task(first_id, "down") is False  # running
        assert engine.move_task(id3, "up") is False  # already top
        assert engine.move_task(id2, "down") is False  # already bottom
        assert engine.move_task(id1, "sideways") is False
        assert engine.move_task("no-such-task", "up") is False
        data = json.loads((tmp / "queue.json").read_text(encoding="utf-8"))
        order = [Path(t["local_path"]).name for t in data["tasks"]]
        assert order == ["f0.bin", "f3.bin", "f1.bin", "f2.bin"], order
        for item in items:
            task = _wait_task(engine, item.task_ids[0], timeout=25.0)
            assert task.status == "完成", (task.status, task.error)
        assert started == ["f0.bin", "f3.bin", "f1.bin", "f2.bin"], started
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M10
def test_m10_check_free_space():
    """M10: check_free_space reports (ok, free, missing) and works
    when the target directory does not exist yet."""
    tmp = _tmp()
    try:
        ok, free, missing = check_free_space(tmp, 10)
        assert ok is True and free > 0 and missing == 0

        class _Usage:
            total, used, free = 1000, 900, 100

        with mock.patch("shutil.disk_usage", return_value=_Usage()):
            assert check_free_space(tmp, 200) == (False, 100, 100)
            assert check_free_space(tmp, 50) == (True, 100, 0)
            assert check_free_space(tmp / "no" / "such" / "dir", 200) == \
                (False, 100, 100)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_m10_download_blocked_at_enqueue():
    """M10: enqueue refuses the whole batch (and enqueues nothing)
    with a ValueError naming the missing amount."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["a.txt"] = b"A" * 1000
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        with mock.patch.object(transfer_mod, "check_free_space",
                               return_value=(False, 100, 999)):
            try:
                engine.enqueue_downloads([RemoteFile("a.txt", 1000)], device)
                raise AssertionError("expected ValueError")
            except ValueError as exc:
                assert "还缺" in str(exc), str(exc)
        assert not engine.tasks, "nothing must be enqueued when blocked"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m10_download_blocked_at_send_time():
    """M10: if the disk fills between enqueue and send, the task
    fails with the missing amount (no partial file, no silent ok)."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["a.txt"] = b"A" * 1000
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = tmp / "dl"
        try:
            calls = {"n": 0}

            def _fake_check(path, needed):
                calls["n"] += 1
                if calls["n"] == 1:
                    return (True, 10 ** 9, 0)  # enqueue passes
                return (False, 100, 900)  # disk filled by send time

            with mock.patch.object(transfer_mod, "check_free_space",
                                   side_effect=_fake_check):
                engine.enqueue_downloads([RemoteFile("a.txt", 1000)], device)
                task = _wait_task(engine, next(iter(engine.tasks)))
                assert task.status == "失败", (task.status, task.error)
                assert "本地空间不足" in task.error, task.error
                assert "还缺" in task.error, task.error
        finally:
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m10_upload_blocked_when_phone_full():
    """M10: upload probes the phone's free space (SITE DF) before
    sending and fails with the missing amount when it is short."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.df_reply = "200 100 KB free"
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        src = tmp / "big.bin"
        src.write_bytes(b"U" * 200 * 1024)
        item = LocalFileItem(id="i1", path=str(src), size=200 * 1024)
        engine.enqueue_uploads([item], [device])
        task = _wait_task(engine, item.task_ids[0])
        assert task.status == "失败", (task.status, task.error)
        assert "手机空间不足" in task.error, task.error
        assert "还缺" in task.error, task.error
        assert "big.bin" not in fake.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- S2
def test_s2_device_speed_limit_roundtrip():
    """S2: speed_limit_kbps round-trips through config; default 0,
    garbage/negative clamps to 0."""
    tmp = _tmp()
    try:
        cm = ConfigManager(tmp / "devices.json")
        devices = [Device("d1", "10", prefix="192.168.101.",
                          speed_limit_kbps=50)]
        cm.save(devices)
        cm2 = ConfigManager(tmp / "devices.json")
        loaded = cm2.load()
        assert loaded[0].speed_limit_kbps == 50
        assert Device("d2", "11", prefix="192.168.101.").speed_limit_kbps \
            == 0
        assert Device("d3", "12", prefix="192.168.101.",
                      speed_limit_kbps=-5).speed_limit_kbps == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_s2_per_device_bucket_throttles():
    """S2: a device with speed_limit_kbps=100 gets its own token
    bucket at 100 KB/s — a 250 KB upload takes >= 1.0s (the bucket
    starts full with a 1s burst: 100 KB free, the rest throttled)."""
    tmp = _tmp()
    engine = None
    try:
        device = Device("device_001", "10", prefix="192.168.101.",
                        speed_limit_kbps=100)
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        bucket = engine._limiter_for(device.id)
        assert bucket is not None and int(bucket.rate) == 100 * 1024
        assert engine._limiter_for("no-such-device") is \
            engine._rate_limiter
        src = tmp / "f.bin"
        src.write_bytes(b"U" * 250 * 1024)
        item = LocalFileItem(id="i1", path=str(src), size=250 * 1024)
        started = time.monotonic()
        engine.enqueue_uploads([item], [device])
        task = _wait_task(engine, item.task_ids[0], timeout=20.0)
        elapsed = time.monotonic() - started
        assert task.status == "完成", (task.status, task.error)
        assert elapsed >= 1.0, \
            f"250KB at 100KB/s finished in {elapsed:.2f}s, not throttled"
        assert fake.files["f.bin"] == b"U" * 250 * 1024
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- S6
def test_s6_scan_custom_ports():
    """S6: scan_lan_ftp(..., ports=...) honours the port list — a
    fake FTP banner on 127.0.0.1:21212 is found on that port and
    nothing is found when scanning port 21."""
    stop = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 21212))
    srv.listen(256)
    srv.settimeout(0.5)

    def _serve():
        while not stop.is_set():
            try:
                peer, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                peer.sendall(b"220 Fake FTP\r\n")
            except OSError:
                pass
            finally:
                peer.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        found = scan_lan_ftp("127.0.0.", ports=(21212,), timeout=0.3,
                             max_workers=32)
        assert found, "custom port 21212 not found"
        assert all(s.port == 21212 for s in found), found
        assert any(s.host == "127.0.0.1" for s in found), found
        none = scan_lan_ftp("127.0.0.", ports=(21,), timeout=0.3,
                            max_workers=32)
        assert none == [], none
    finally:
        stop.set()
        srv.close()


# ---------------------------------------------------------------- S7
def test_s7_search_remote_match_path():
    """S7: search_remote matches the filename only by default; with
    match_path=True it matches the full relative path."""
    device = _device()
    fake = FakeFTP()
    fake.dirs.update({"照片", "其他"})
    fake.files["照片/a.txt"] = b"1"
    fake.files["其他/b.txt"] = b"2"
    fake.files["照片/c.md"] = b"3"
    conn = patch_connection(FTPConnection(device), fake)
    matches, truncated = conn.search_remote("照片")
    assert matches == [] and truncated is False
    matches, _ = conn.search_remote("照片", match_path=True)
    assert sorted(m.rel_path for m in matches) == \
        ["照片/a.txt", "照片/c.md"]
    matches, _ = conn.search_remote("a.txt", match_path=True)
    assert [m.rel_path for m in matches] == ["照片/a.txt"]


# ---------------------------------------------------------------- S8
def test_s8_create_remote_folder_nested():
    """S8: create_remote_folder("a/b/c") creates every parent in
    one call and fires one create_folder success callback."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        seen = []
        engine.on_remote_operation = (
            lambda kind, did, target, ok, err: seen.append(
                (kind, did, target, ok, err)))
        engine.create_remote_folder(device, "a/b/c")
        assert _wait(lambda: len(seen) == 1, timeout=10.0), seen
        assert seen[0][:4] == ("create_folder", device.id, "a/b/c", True), \
            seen
        assert {"a", "a/b", "a/b/c"} <= fake.dirs
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- S10
def test_s10_no_test_writes_real_windows_ftp():
    """S10 root cause, pinned. test_download.py's folder-expansion
    test used to download into the real ~/windows_ftp — the ONLY
    cross-run shared state in the core suites (every other test
    uses its own mkdtemp; FakeFTP instances are per-test; the
    fc.BUFFER_SIZE mutations in test_v4_core.py restore in finally).
    A leftover photos/ from a crashed or overlapping run changes
    what unique_local_path resolves to, which is the only mechanism
    that can make the suite fail once in many back-to-back runs
    (12 consecutive pre-fix runs passed 22/22 here, so the flake
    is rare). This test fails if anyone reintroduces a real-home
    write."""
    here = Path(__file__).resolve().parent
    needle = "Path" + ".home()"
    for name in ("test_download.py", "test_core.py",
                 "test_upload_regression.py", "test_v4_core.py",
                 "test_v5_core.py", "test_v6_core.py",
                 "test_v7_core.py"):
        text = (here / name).read_text(encoding="utf-8")
        assert needle not in text, f"{name} still writes to the real home dir"
        # Second half of the pin: a suite that enqueues downloads must
        # also patch LOCAL_ROOT to its own temp dir. The first version
        # of this test only checked for a home-dir write and MISSED
        # test_download.py's _run_two_downloads_with_limit, which
        # downloaded a 2 MB "a.bin" into the real ~/windows_ftp on
        # every run (91 "a (N).bin" renames had accumulated there).
        if "enqueue_downloads(" in text:
            assert ("LOCAL_ROOT = " in text
                    or 'patch.object(config_mod, "LOCAL_ROOT"' in text), \
                f"{name} enqueues downloads without patching LOCAL_ROOT"


# ---------------------------------------------------------------- config
def test_config_v7_keys_roundtrip():
    """Config: stall_timeout_seconds / trash_max_age_days /
    trash_max_total_bytes / last_download_dir round-trip, default
    when absent, and clamp (stall 0 -> 1)."""
    tmp = _tmp()
    try:
        cm = ConfigManager(tmp / "devices.json")
        cm.settings = {"stall_timeout_seconds": 45, "trash_max_age_days": 0,
                       "trash_max_total_bytes": 12345,
                       "last_download_dir": "/tmp/x"}
        cm._apply_settings(cm.settings)
        assert cm.stall_timeout_seconds == 45
        assert cm.trash_max_age_days == 0
        assert cm.trash_max_total_bytes == 12345
        assert cm.last_download_dir == "/tmp/x"
        cm.save([Device("d1", "10", prefix="192.168.101.")])
        cm2 = ConfigManager(tmp / "devices.json")
        cm2.load()
        assert cm2.stall_timeout_seconds == 45
        assert cm2.trash_max_age_days == 0
        assert cm2.trash_max_total_bytes == 12345
        assert cm2.last_download_dir == "/tmp/x"
        cm3 = ConfigManager(tmp / "devices.json")
        cm3._apply_settings({})
        assert cm3.stall_timeout_seconds == 30
        assert cm3.trash_max_age_days == 30
        assert cm3.trash_max_total_bytes == 2 * 1024 ** 3
        assert cm3.last_download_dir == ""
        cm3._apply_settings({"stall_timeout_seconds": 0})
        assert cm3.stall_timeout_seconds == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- R9 (core side)
def test_r9_remove_task_paused_row_gone():
    """R9 (core side): a paused task removed with remove_task is
    gone from the queue file — it must NOT resurrect on restart
    (the old UI behaviour, cancel_task only, left it there)."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["big.bin"] = b"B" * (2 * 1024 * 1024)
        fake.retr_chunk_delay = 0.2
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = tmp / "dl"
        try:
            engine.enqueue_downloads([RemoteFile("big.bin", 2 * 1024 * 1024)],
                                     device)
            task_id = next(iter(engine.tasks))
            assert _wait(lambda: engine.tasks[task_id].status == "传输中",
                         timeout=10.0)
            assert engine.pause_task(task_id) is True
            assert _wait(lambda: engine.tasks[task_id].status == "已暂停",
                         timeout=10.0)
            assert engine.remove_task(task_id) is True
            assert task_id not in engine.tasks
            engine.save_queue_to_disk()
            history2 = HistoryManager(tmp / "history2.json")
            history2.load_event.wait(2.0)
            engine2 = TransferEngine(manager, history2,
                                     post_to_ui=lambda fn: fn(),
                                     retry_base_seconds=0.1,
                                     queue_path=tmp / "queue.json")
            try:
                restored, missing = engine2.load_queue_from_disk()
                assert task_id not in engine2.tasks
            finally:
                engine2.shutdown()
                history2.close()
        finally:
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- integration: A-11 residual
def test_a11_busy_is_transient():
    """v7 integration (A-11 residual): "连接正忙于传输" is a
    transient error, so the engine retries the attempt instead of
    failing the task outright."""
    assert is_transient_transfer_error(RuntimeError("连接正忙于传输"))
    assert is_transient_transfer_error(
        RuntimeError("连接正忙于传输，无法搜索"))
    assert not is_transient_transfer_error(RuntimeError("550 No such file"))


def _hold_connection_busy(conn, seconds):
    """Pretend a thumbnail/search worker owns the connection for
    `seconds` (sets the flag + owner exactly like upload/download
    do), then releases it."""
    conn.transfer_active.set()
    conn._transfer_owner = threading.get_ident()
    time.sleep(seconds)
    conn.transfer_active.clear()
    conn._transfer_owner = None


def test_a11_upload_waits_for_thumbnail():
    """v7 integration (A-11 residual): a thumbnail holding the
    connection for 0.6 s does not fail the upload — the attempt
    waits for the connection and completes on attempt 1."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        _attach_fake_connect(conn, fake)
        engine, history = _engine(tmp, manager)
        src = tmp / "a.txt"
        content = b"U" * 1024
        src.write_bytes(content)
        holder = threading.Thread(target=_hold_connection_busy,
                                  args=(conn, 0.6), daemon=True)
        holder.start()
        assert _wait(lambda: conn.is_busy, timeout=5.0)
        item = LocalFileItem(id="i1", path=str(src), size=len(content))
        engine.enqueue_uploads([item], [device])
        task = _wait_task(engine, item.task_ids[0], timeout=20.0)
        holder.join(timeout=5.0)
        assert task.status == "完成", (task.status, task.error)
        assert task.attempt == 1, task.attempt
        assert fake.files.get("a.txt") == content
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_a11_upload_retries_after_long_thumbnail():
    """v7 integration (A-11 residual): a thumbnail holding the
    connection longer than the 2 s wait still does not fail the
    task — attempt 1 hits the busy check (transient), and attempt 2
    runs once the holder releases."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        _attach_fake_connect(conn, fake)
        engine, history = _engine(tmp, manager)
        src = tmp / "a.txt"
        content = b"U" * 1024
        src.write_bytes(content)
        holder = threading.Thread(target=_hold_connection_busy,
                                  args=(conn, 2.6), daemon=True)
        holder.start()
        assert _wait(lambda: conn.is_busy, timeout=5.0)
        started = time.monotonic()
        item = LocalFileItem(id="i1", path=str(src), size=len(content))
        engine.enqueue_uploads([item], [device])
        task = _wait_task(engine, item.task_ids[0], timeout=20.0)
        holder.join(timeout=5.0)
        assert task.status == "完成", (task.status, task.error)
        assert task.attempt == 2, task.attempt
        assert fake.files.get("a.txt") == content
        assert time.monotonic() - started < 10.0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- runner
def main():
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for name, fn in tests:
        try:
            fn()
            PASSED.append(name)
            print(f"PASS {name}")
        except Exception as exc:
            FAILED.append((name, repr(exc)))
            print(f"FAIL {name}: {exc!r}")
    print(f"\n{PASSED.__len__()} passed, {len(FAILED)} failed")
    if FAILED:
        for name, err in FAILED:
            print(f"  FAIL {name}: {err}")
        sys.exit(1)


if __name__ == "__main__":
    main()
