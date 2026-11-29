# -*- coding: utf-8 -*-
"""v6 core tests: P0-1/P0-2, P1-1/P1-2, Must M1/M2/M3/M5/M6/M7/M8/M9,
P2-1/P2-2, P3 clean-ups, U1 core side, plus S1/S3/M4 helpers.

Each test uses its own temporary work directory (v6 S9: no suite
shares ~/windows_ftp) and cleans it up. Tests are named after the
item they cover.
Run: python3 tests/test_v6_core.py
"""
import calendar
import datetime
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_ftp import FakeFTP, patch_connection
import winftpx.config as config_mod
import winftpx.ftp_client as fc
from winftpx.config import ConfigManager, REMOTE_ROOT
from winftpx.ftp_client import (FTPConnection, FTPConnectionManager,
                                TEMP_SUFFIX, TokenBucket, TransferCancelled,
                                TransferOutcomeUncertain, TransferSkipped)
from winftpx.history import HistoryManager
from winftpx.models import (Device, LocalFileItem, TransferTask)
from winftpx.transfer import TransferEngine
from winftpx.utils import (classify_error, parse_remote_time,
                           parse_remote_time_candidates, rename_with_rule,
                           sanitise_filename, sanitise_rel_path)

PASSED = []
FAILED = []


def _device(suffix="10"):
    return Device("device_001", suffix, prefix="192.168.101.")


def _fake_connect(fake):
    def _connect(self):
        self.ftp = fake
        self.server_banner = "Fake FTP"
        self.system_name = "215 UNIX"
        self._touch()
        return True
    return _connect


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
    return Path(tempfile.mkdtemp(prefix="winftpx-v6-"))


def _upload_engine(tmp, fake, content=b"NEW!", policy="rename",
                   preexisting=None, device=None, remote_rel="a.txt",
                   **engine_kw):
    """One engine upload of tmp/<basename>; returns (task, fake,
    engine, history)."""
    device = device or _device()
    if preexisting is not None:
        fake.files[remote_rel] = preexisting
    manager, conn = _manager(device, fake)
    engine, history = _engine(tmp, manager, **engine_kw)
    engine.set_conflict_policy(policy)
    name = remote_rel.rsplit("/", 1)[-1]
    src = tmp / name
    src.write_bytes(content)
    item = LocalFileItem(id="i1", path=str(src), size=len(content),
                         remote_rel_path=remote_rel)
    engine.enqueue_uploads([item], [device])
    task = _wait_task(engine, item.task_ids[0])
    return task, fake, engine, history


def _download_task(engine, device, tmp, name, size, task_id="d1"):
    task = TransferTask(
        task_id=task_id, direction="download", device_id=device.id,
        device_name="d", local_path=str(tmp / name),
        remote_path=REMOTE_ROOT + name, size=size)
    engine.enqueue(task)
    return _wait_task(engine, task_id)


# ---------------------------------------------------------------- P0-1: C1
def test_p0_1_remote_exists_subdir_absolute():
    """remote_exists("照片/a.txt") must probe the ABSOLUTE path even
    when cwd is already inside 照片 (old code probed
    照片/照片/a.txt and always said "not there")."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        fake.dirs.add("照片")
        fake.files["照片/a.txt"] = b"OLD"
        conn = patch_connection(FTPConnection(device), fake)
        seen = []
        fake.size_hook = seen.append
        conn.ftp.cwd(REMOTE_ROOT + "照片")  # cwd now inside the subdir
        assert conn.remote_exists("照片/a.txt") is True, \
            "subdir file must be found"
        assert seen and seen[0] == "照片/a.txt", \
            f"SIZE must probe the absolute rel path, saw {seen}"
        assert conn.remote_exists("照片/nope.txt") is False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_p0_1_remote_exists_root():
    """Root-level existence still works (regression)."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["a.txt"] = b"X"
        conn = patch_connection(FTPConnection(device), fake)
        assert conn.remote_exists("a.txt") is True
        assert conn.remote_exists("b.txt") is False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_p0_1_upload_subdir_no_silent_overwrite():
    """Listing fails + subdir + same-name existing file: the upload
    must be renamed, never silently overwrite (the v6 P0-1 scenario)."""
    tmp = _tmp()
    engine = None
    try:
        fake = FakeFTP()
        fake.dirs.add("照片")
        fake.mlsd_fail = True
        fake.list_fail = True
        fake.nlst_fail = True
        task, fake, engine, history = _upload_engine(
            tmp, fake, content=b"NEW CONTENT", policy="rename",
            preexisting=b"OLD CONTENT", remote_rel="照片/a.txt")
        assert task.status == "完成", task.error
        assert fake.files.get("照片/a.txt") == b"OLD CONTENT", \
            "original must survive"
        assert fake.files.get("照片/a (1).txt") == b"NEW CONTENT", \
            f"upload must land under a new name, files={sorted(fake.files)}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_p0_1_commit_recheck_subdir():
    """A file taken between prepare and commit (subdir) must be
    noticed by the commit re-check, not overwritten."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        fake.dirs.add("照片")
        manager, conn = _manager(device, fake)
        local = tmp / "b.txt"
        local.write_bytes(b"NEW")
        calls = {"n": 0}

        def hook(rel):
            # The prepare lists the directory (no SIZE for the final
            # name), so the FIRST SIZE for 照片/b.txt is the commit
            # re-check — the name is taken by then.
            if rel == "照片/b.txt":
                calls["n"] += 1
                if calls["n"] >= 1:
                    fake.files["照片/b.txt"] = b"TAKEN"
        fake.size_hook = hook
        final = conn.upload(local, lambda done, total: None,
                            remote_name="照片/b.txt",
                            conflict_policy="rename")
        assert final == "照片/b (1).txt", f"got {final}"
        assert fake.files["照片/b.txt"] == b"TAKEN"
        assert fake.files["照片/b (1).txt"] == b"NEW"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- P0-2
def test_p0_2_upload_local_mtime_guard():
    """FTP-level P0-2: after a commit-rename failure leaves a
    complete temp, editing the local file (same size) and re-running
    with the old mtime must re-send from zero — never commit the
    stale temp as the new file."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        fake.rename_fail_times = 1
        conn = patch_connection(FTPConnection(device), fake)
        local = tmp / "a.txt"
        old = b"A" * 100
        new = b"B" * 100
        local.write_bytes(old)
        old_mtime = local.stat().st_mtime
        try:
            conn.upload(local, lambda done, total: None, task_id="t1")
            raise AssertionError("rename failure must raise")
        except TransferOutcomeUncertain:
            pass
        except Exception as exc:
            # A commit-rename failure raises the raw error (the temp
            # is complete and the final does not exist, so the outcome
            # IS known — the engine marks the task "失败", which is
            # exactly the retryable state the P0-2 audit describes).
            assert "550 rename failed" in str(exc), repr(exc)
        temp_name = FTPConnection.temp_name_for(device.id, "a.txt",
                                                local, "t1")
        assert fake.files.get(temp_name) == old, "complete temp kept"
        # Same size, new content, newer mtime.
        local.write_bytes(new)
        os.utime(local, (old_mtime + 10, old_mtime + 10))
        final = conn.upload(local, lambda done, total: None, task_id="t1",
                            resume_from=100, local_mtime=old_mtime)
        assert final == "a.txt"
        assert fake.files.get("a.txt") == new, \
            "final must be the NEW content, not the stale temp"
        assert temp_name not in fake.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_p0_2_retry_all_failed_restats():
    """Engine-level P0-2: retry_all_failed re-stats the local file —
    a staged failed task with a complete temp and an edited local
    file must re-send, not commit the old temp."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        local = tmp / "a.txt"
        old = b"A" * 100
        new = b"B" * 100
        local.write_bytes(old)
        old_mtime = local.stat().st_mtime
        temp_name = FTPConnection.temp_name_for(device.id, "a.txt",
                                                local, "t1")
        fake.files[temp_name] = old
        task = TransferTask(
            task_id="t1", direction="upload", device_id=device.id,
            device_name="d", local_path=str(local),
            remote_path=REMOTE_ROOT + "a.txt", size=100,
            local_mtime=old_mtime)
        task.status = "失败"
        task.error = "transient"
        task.transferred = 100
        task.resume_from = 100
        engine.tasks["t1"] = task
        local.write_bytes(new)
        os.utime(local, (old_mtime + 10, old_mtime + 10))
        assert engine.retry_all_failed() == 1
        task = _wait_task(engine, "t1")
        assert task.status == "完成", task.error
        assert fake.files.get("a.txt") == new, \
            "retry must upload the NEW content"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_p0_2_queue_restore_restats():
    """Engine-level P0-2 via queue restore: a task that crashed
    mid-commit (queue says transferred=size) with an edited local
    file must re-send from zero after restart."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager,
                                  queue_path=tmp / "queue.json")
        local = tmp / "a.txt"
        old = b"A" * 100
        new = b"B" * 100
        local.write_bytes(old)
        old_mtime = local.stat().st_mtime
        temp_name = FTPConnection.temp_name_for(device.id, "a.txt",
                                                local, "t1")
        fake.files[temp_name] = old
        queue = {"version": 1, "tasks": [{
            "task_id": "t1", "direction": "upload",
            "device_id": device.id, "device_name": "d",
            "local_path": str(local),
            "remote_path": REMOTE_ROOT + "a.txt", "size": 100,
            "transferred": 100, "resume_from": 100, "paused": False,
            "local_file_id": None, "is_dir": False,
            "local_mtime": old_mtime, "status": "传输中",
        }]}
        (tmp / "queue.json").write_text(json.dumps(queue),
                                        encoding="utf-8")
        local.write_bytes(new)
        os.utime(local, (old_mtime + 10, old_mtime + 10))
        restored, missing = engine.load_queue_from_disk()
        assert (restored, missing) == (1, 0)
        task = _wait_task(engine, "t1")
        assert task.status == "完成", task.error
        assert fake.files.get("a.txt") == new, \
            "restored task must upload the NEW content"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- P1-1
def test_p1_1_token_bucket_interruptible():
    """TokenBucket.wait slices its sleep: a cancel event set
    mid-wait raises TransferCancelled within ~1 s instead of
    sleeping out the whole (potentially minutes-long) wait."""
    bucket = TokenBucket(1000)  # 1 KB/s: 100 KB would take 100 s
    event = threading.Event()

    def _cancel():
        time.sleep(0.2)
        event.set()
    threading.Thread(target=_cancel, daemon=True).start()
    started = time.monotonic()
    try:
        bucket.wait(100_000, event)
        raise AssertionError("cancel must raise TransferCancelled")
    except TransferCancelled:
        pass
    assert time.monotonic() - started < 2.0, "wait was not interruptible"
    # No-cancel path still waits (small amounts are fast).
    bucket2 = TokenBucket(1_000_000)
    started = time.monotonic()
    bucket2.wait(1000)
    assert time.monotonic() - started < 2.0


def test_p1_1_throttled_blocksize():
    """Callback chunks shrink with the speed limit (one chunk ≈ 1 s
    of transfer at most), so a single wait() can never sleep for
    minutes; without a limit the full 1 MB block is used."""
    assert fc._throttled_blocksize(None) == fc.BUFFER_SIZE
    assert fc._throttled_blocksize(TokenBucket(1024)) == 8192
    assert fc._throttled_blocksize(TokenBucket(100 * 1024)) == 100 * 1024
    assert fc._throttled_blocksize(TokenBucket(10 * 1024 * 1024)) \
        == fc.BUFFER_SIZE


def test_p1_1_slow_upload_cancel_prompt():
    """A 2 KB/s upload of a 200 KB file must cancel within seconds
    (old code slept ~4 s per 8 KB chunk in one uninterruptible
    wait)."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        engine.set_speed_limit(2)  # 2 KB/s
        src = tmp / "big.bin"
        src.write_bytes(b"X" * (200 * 1024))
        item = LocalFileItem(id="i1", path=str(src), size=200 * 1024)
        engine.enqueue_uploads([item], [device])
        task_id = item.task_ids[0]
        assert _wait(lambda: engine.tasks[task_id].status == "传输中",
                    timeout=10.0), "upload never started"
        started = time.monotonic()
        engine.cancel_task(task_id)
        task = _wait_task(engine, task_id, timeout=15.0)
        assert task.status == "已取消", task.status
        assert time.monotonic() - started < 10.0, \
            "cancel took too long under a speed limit"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- P1-2
def test_p1_2_config_top_level_not_object_guards_save():
    """Top-level JSON that is not an object loads defaults AND sets
    the refuse-to-overwrite guard, so a later save cannot destroy
    the user's hand-written file."""
    tmp = _tmp()
    try:
        path = tmp / "devices.json"
        path.write_text("[1, 2, 3]", encoding="utf-8")
        mgr = ConfigManager(str(path))
        devices = mgr.load()
        assert devices, "must fall back to default devices"
        assert mgr._loaded_defaults_because_corrupt is True
        try:
            mgr.save(devices)
            raise AssertionError("save must refuse after a guarded load")
        except RuntimeError as exc:
            assert "拒绝覆盖" in str(exc)
        assert json.loads(path.read_text(encoding="utf-8")) == [1, 2, 3], \
            "original file must be untouched"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_p1_2_config_devices_not_list_guards_save():
    """devices present but not a list: same guard, same refusal."""
    tmp = _tmp()
    try:
        path = tmp / "devices.json"
        path.write_text(json.dumps({"devices": "not-a-list",
                                    "settings": {}}), encoding="utf-8")
        mgr = ConfigManager(str(path))
        devices = mgr.load()
        assert devices, "must fall back to default devices"
        assert mgr._loaded_defaults_because_corrupt is True
        try:
            mgr.save(devices)
            raise AssertionError("save must refuse after a guarded load")
        except RuntimeError:
            pass
        assert json.loads(path.read_text(encoding="utf-8"))["devices"] \
            == "not-a-list"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_p1_2_config_valid_roundtrip():
    """A well-formed config still saves and reloads normally
    (regression: the guard must not fire on good files)."""
    tmp = _tmp()
    try:
        path = tmp / "devices.json"
        mgr = ConfigManager(str(path))
        devices = mgr.load()
        assert mgr._loaded_defaults_because_corrupt is False
        mgr.save(devices)
        mgr2 = ConfigManager(str(path))
        devices2 = mgr2.load()
        assert len(devices2) == len(devices)
        assert mgr2._loaded_defaults_because_corrupt is False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- M1
def test_m1_cleanup_stale_temps():
    """cleanup_stale_temps deletes only *.uploading temps older
    than max_age_days in the remote root; recent temps and normal
    files are kept."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        now = time.time()
        fake.files["old.bin.abcdef01.uploading"] = b"OLD"
        fake.set_mtime("old.bin.abcdef01.uploading", now - 10 * 86400)
        fake.files["new.bin.abcdef02.uploading"] = b"NEW"
        fake.set_mtime("new.bin.abcdef02.uploading", now - 3600)
        fake.files["keep.txt"] = b"KEEP"
        conn = patch_connection(FTPConnection(device), fake)
        manager = FTPConnectionManager([device])
        manager.connections[device.id] = conn
        engine, history = _engine(tmp, manager)
        try:
            removed = engine.cleanup_stale_temps(device, max_age_days=7)
        finally:
            engine.shutdown()
        assert removed == 1, f"removed={removed}"
        assert "old.bin.abcdef01.uploading" not in fake.files
        assert "new.bin.abcdef02.uploading" in fake.files
        assert "keep.txt" in fake.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_m1_cleanup_temp_for_task():
    """cleanup_temp_for_task deletes exactly the deterministic temp
    for one upload task."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        try:
            local = tmp / "a.txt"
            local.write_bytes(b"X" * 50)
            task = TransferTask(
                task_id="t1", direction="upload", device_id=device.id,
                device_name="d", local_path=str(local),
                remote_path=REMOTE_ROOT + "a.txt", size=50)
            temp_name = FTPConnection.temp_name_for(
                device.id, "a.txt", local, "t1")
            fake.files[temp_name] = b"X" * 50
            assert engine.cleanup_temp_for_task(task) is True
            assert temp_name not in fake.files
            # A download task has no server temp.
            task2 = TransferTask(
                task_id="t2", direction="download", device_id=device.id,
                device_name="d", local_path=str(tmp / "b.txt"),
                remote_path=REMOTE_ROOT + "b.txt", size=10)
            assert engine.cleanup_temp_for_task(task2) is False
        finally:
            engine.shutdown()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_m1_cleanup_local_temps():
    """cleanup_local_temps deletes only *.uploading files older
    than max_age_days under LOCAL_ROOT."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        try:
            old = config_mod.LOCAL_ROOT
            config_mod.LOCAL_ROOT = tmp / "local"
            try:
                root = config_mod.LOCAL_ROOT
                root.mkdir(parents=True, exist_ok=True)
                stale = root / "a.bin.abcdef01.uploading"
                stale.write_bytes(b"S")
                os.utime(stale, (time.time() - 10 * 86400,
                                 time.time() - 10 * 86400))
                fresh = root / "b.bin.abcdef02.uploading"
                fresh.write_bytes(b"F")
                keep = root / "c.txt"
                keep.write_bytes(b"K")
                assert engine.cleanup_local_temps(max_age_days=7) == 1
                assert not stale.exists()
                assert fresh.exists()
                assert keep.exists()
            finally:
                config_mod.LOCAL_ROOT = old
        finally:
            engine.shutdown()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_m1_remove_task_cleans_temp():
    """remove_task drops the task AND its server temp; a live task
    cannot be removed."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        local = tmp / "a.txt"
        local.write_bytes(b"X" * 50)
        task = TransferTask(
            task_id="t1", direction="upload", device_id=device.id,
            device_name="d", local_path=str(local),
            remote_path=REMOTE_ROOT + "a.txt", size=50)
        task.status = "失败"
        engine.tasks["t1"] = task
        temp_name = FTPConnection.temp_name_for(device.id, "a.txt",
                                                local, "t1")
        fake.files[temp_name] = b"X" * 50
        assert engine.remove_task("t1") is True
        assert "t1" not in engine.tasks
        assert temp_name not in fake.files
        # Live tasks are not removable.
        task2 = TransferTask(
            task_id="t2", direction="upload", device_id=device.id,
            device_name="d", local_path=str(local),
            remote_path=REMOTE_ROOT + "a.txt", size=50)
        task2.status = "传输中"
        engine.tasks["t2"] = task2
        assert engine.remove_task("t2") is False
        assert "t2" in engine.tasks
        assert engine.remove_task("nope") is False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m1_temp_max_age_days_setting():
    """Config key temp_max_age_days (default 7) round-trips and is
    clamped to 1..365."""
    tmp = _tmp()
    try:
        path = tmp / "devices.json"
        mgr = ConfigManager(str(path))
        devices = mgr.load()
        assert mgr.temp_max_age_days == 7
        mgr.temp_max_age_days = 30
        mgr.save(devices)
        mgr2 = ConfigManager(str(path))
        mgr2.load()
        assert mgr2.temp_max_age_days == 30
        # Out-of-range values in the file are clamped on load.
        data = json.loads(path.read_text(encoding="utf-8"))
        data["settings"]["temp_max_age_days"] = 0
        path.write_text(json.dumps(data), encoding="utf-8")
        mgr3 = ConfigManager(str(path))
        mgr3.load()
        assert mgr3.temp_max_age_days == 1
        data["settings"]["temp_max_age_days"] = 999
        path.write_text(json.dumps(data), encoding="utf-8")
        mgr4 = ConfigManager(str(path))
        mgr4.load()
        assert mgr4.temp_max_age_days == 365
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- M2
def test_m2_download_resume_remote_changed_restarts():
    """M2: a same-size remote file swapped mid-download (mtime
    changed) must restart from zero — never splice new bytes onto
    the old prefix."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        orig_mtime = time.time() - 3600
        fake.files["d.bin"] = b"A" * 10000
        fake.set_mtime("d.bin", orig_mtime)
        fake.retr_fail_after_bytes = 4000
        fake.retr_swap_on_fail = {"d.bin": b"B" * 10000}
        conn = patch_connection(FTPConnection(device), fake)
        orig_blocksize = fc.BUFFER_SIZE
        fc.BUFFER_SIZE = 1024
        try:
            local = tmp / "d.bin"
            try:
                conn.download("d.bin", local, lambda done, total: None,
                              remote_size=10000)
                raise AssertionError("first attempt must fail mid-way")
            except ConnectionResetError:
                pass
            assert fake.files["d.bin"] == b"B" * 10000, \
                "fake must have swapped the remote file on failure"
            fake.retr_fail_after_bytes = None
            final = conn.download(
                "d.bin", local, lambda done, total: None,
                remote_size=10000, expected_remote_mtime=orig_mtime)
            assert final.read_bytes() == b"B" * 10000, \
                "restarted download must be all-new content, no A prefix"
        finally:
            fc.BUFFER_SIZE = orig_blocksize
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_m2_download_resume_mtime_unreadable_restarts():
    """M2: when the remote mtime cannot be read at all (no MDTM,
    no listing timestamp), resume restarts from zero rather than
    trusting the stale prefix."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["d.bin"] = b"A" * 10000
        fake.set_mtime("d.bin", time.time() - 3600)
        fake.mdtm_unsupported = True
        fake.mlsd_no_modify = True
        fake.retr_fail_after_bytes = 4000
        conn = patch_connection(FTPConnection(device), fake)
        orig_blocksize = fc.BUFFER_SIZE
        fc.BUFFER_SIZE = 1024
        try:
            local = tmp / "d.bin"
            try:
                conn.download("d.bin", local, lambda done, total: None,
                              remote_size=10000)
                raise AssertionError("first attempt must fail mid-way")
            except ConnectionResetError:
                pass
            # Same size, new content, same mtime: a resume would
            # splice A-prefix + C-tail; a restart gives all C.
            fake.files["d.bin"] = b"C" * 10000
            fake.retr_fail_after_bytes = None
            final = conn.download(
                "d.bin", local, lambda done, total: None,
                remote_size=10000,
                expected_remote_mtime=time.time() - 3600)
            assert final.read_bytes() == b"C" * 10000, \
                "unreadable mtime must force a restart from zero"
        finally:
            fc.BUFFER_SIZE = orig_blocksize
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_m2_engine_records_remote_mtime():
    """M2 engine side: a download records the remote file's mtime
    on the task, so a later resume (even after restart) can use it."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        mtime = time.time() - 600
        fake.files["d.bin"] = b"D" * 5000
        fake.set_mtime("d.bin", mtime)
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        task = _download_task(engine, device, tmp, "d.bin", 5000)
        assert task.status == "完成", task.error
        assert task.remote_mtime, "remote_mtime must be recorded"
        assert abs(task.remote_mtime - mtime) < 2.0, \
            f"recorded {task.remote_mtime} vs {mtime}"
        assert (tmp / "d.bin").read_bytes() == b"D" * 5000
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M3
def _connect_real(device, fake):
    """Connect through the REAL FTPConnection.connect() with ftplib
    patched to return the fake — so probe_capabilities() runs."""
    conn = FTPConnection(device)
    with mock.patch("ftplib.FTP", return_value=fake):
        conn.connect()
    return conn


def test_m3_probe_capabilities_runs_on_connect():
    """M3: connect() probes and caches capabilities once (FEAT,
    then SIZE/MDTM/MLSD probes against a non-existent name)."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        conn = _connect_real(device, fake)
        assert conn.capabilities.get("size") is True, conn.capabilities
        assert conn.capabilities.get("mlsd") is True, conn.capabilities
        # The MDTM probe for a missing name answers "550 not found"
        # — the command is UNDERSTOOD, so it counts as supported.
        assert conn.capabilities.get("mdtm") is True, conn.capabilities
        assert conn.capabilities.get("rest") is None, conn.capabilities
        assert fake.command_counts.get("FEAT") == 1, fake.command_counts
        assert fake.command_counts.get("SIZE") == 1, fake.command_counts
        assert fake.command_counts.get("MDTM") == 1, fake.command_counts
        assert fake.command_counts.get("MLSD") == 1, fake.command_counts
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_m3_unsupported_commands_sent_once():
    """M3: once a command is known-unsupported, it is never sent
    again — the probe is the only occurrence."""
    tmp = _tmp()
    try:
        device = _device()
        # SIZE unsupported: remote_exists must not re-send SIZE.
        fake = FakeFTP()
        fake.size_unsupported = True
        fake.files["a.txt"] = b"X"
        conn = _connect_real(device, fake)
        assert conn.capabilities.get("size") is False
        assert conn.remote_exists("a.txt") is True, \
            "existence falls back to the listing when SIZE is down"
        assert conn.remote_exists("a.txt") is True
        assert fake.command_counts.get("SIZE") == 1, fake.command_counts
        # MDTM unsupported: remote_mtime must not re-send MDTM.
        fake2 = FakeFTP()
        fake2.mdtm_unsupported = True
        conn2 = _connect_real(device, fake2)
        assert conn2.capabilities.get("mdtm") is False
        assert conn2.remote_mtime("a.txt") is None
        assert conn2.remote_mtime("a.txt") is None
        assert fake2.command_counts.get("MDTM") == 1, \
            fake2.command_counts
        # MLSD unsupported: list_files must not re-send MLSD.
        fake3 = FakeFTP()
        fake3.mlsd_fail = True
        fake3.files["a.txt"] = b"X"
        conn3 = _connect_real(device, fake3)
        assert conn3.capabilities.get("mlsd") is False
        names = {f.name for f in conn3.list_files()}
        assert names == {"a.txt"}, names
        conn3.list_files()
        assert fake3.command_counts.get("MLSD") == 1, \
            fake3.command_counts
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- M5
def test_m5_move_remote_engine():
    """M5: engine.move_remote moves a remote file and reports
    through on_remote_operation("move", ...)."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.dirs.add("sub")
        fake.files["a.txt"] = b"MOVE ME"
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        seen = []
        engine.on_remote_operation = (
            lambda kind, did, target, ok, err: seen.append(
                (kind, did, target, ok, err)))
        engine.move_remote(device, "a.txt", "sub/b.txt")
        assert _wait(lambda: len(seen) == 1, timeout=10.0)
        assert seen[0][:4] == ("move", device.id, "a.txt", True), seen
        assert fake.files.get("sub/b.txt") == b"MOVE ME"
        assert "a.txt" not in fake.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m5_move_remote_missing_source():
    """M5: moving a non-existent file reports ok=False, no crash."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.dirs.add("sub")
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        seen = []
        engine.on_remote_operation = (
            lambda kind, did, target, ok, err: seen.append(
                (kind, did, target, ok, err)))
        engine.move_remote(device, "ghost.txt", "sub/b.txt")
        assert _wait(lambda: len(seen) == 1, timeout=10.0)
        assert seen[0][0] == "move" and seen[0][3] is False, seen
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M6
def test_m6_search_remote():
    """M6: search_remote matches file names case-insensitively
    across subdirectories and reports (matches, truncated)."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        fake.dirs.add("sub")
        fake.files["a.txt"] = b"1"
        fake.files["sub/B.txt"] = b"2"
        fake.files["sub/c.md"] = b"3"
        fake.files["other.txt"] = b"4"
        conn = patch_connection(FTPConnection(device), fake)
        matches, truncated = conn.search_remote("b")
        assert truncated is False
        assert [m.rel_path for m in matches] == ["sub/B.txt"], matches
        matches, _ = conn.search_remote("TXT")
        assert sorted(m.rel_path for m in matches) == \
            ["a.txt", "other.txt", "sub/B.txt"]
        matches, _ = conn.search_remote("zzz")
        assert matches == []
        matches, _ = conn.search_remote("")
        assert matches == []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- M7
def test_m7_task_conflict_policy_override():
    """M7: a task's own conflict-policy override wins over the
    engine's global policy (global rename, task skip → skipped)."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        engine.set_conflict_policy("rename")
        src = tmp / "a.txt"
        content = b"SAME"
        src.write_bytes(content)
        fake.files["a.txt"] = content
        # The remote mtime must match the local one, or the skip
        # check would (correctly) call the files different.
        fake.set_mtime("a.txt", src.stat().st_mtime)
        task = TransferTask(
            task_id="t1", direction="upload", device_id=device.id,
            device_name="d", local_path=str(src),
            remote_path=REMOTE_ROOT + "a.txt", size=len(content),
            conflict_policy_override="skip")
        engine.enqueue(task)
        task = _wait_task(engine, "t1")
        assert task.status == "完成", task.error
        assert task.skipped is True, "override skip must skip"
        assert task.skip_reason == "未改动"
        assert task.verified is True
        assert fake.files.get("a (1).txt") is None, \
            "must not rename-upload when the task says skip"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m7_set_task_conflict_policy_api():
    """M7 API: set_task_conflict_policy validates the policy and
    only touches live tasks; \"\" clears the override."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.stor_chunk_delay = 0.3
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        src = tmp / "big.bin"
        src.write_bytes(b"X" * (200 * 1024))
        orig_blocksize = fc.BUFFER_SIZE
        fc.BUFFER_SIZE = 16 * 1024
        try:
            item = LocalFileItem(id="i1", path=str(src), size=200 * 1024)
            engine.enqueue_uploads([item], [device])
            task_id = item.task_ids[0]
            assert _wait(lambda: engine.tasks[task_id].status == "传输中",
                        timeout=10.0)
            assert engine.set_task_conflict_policy(task_id, "skip") is True
            assert engine.tasks[task_id].conflict_policy_override == "skip"
            assert engine.set_task_conflict_policy(task_id, "bogus") is False
            assert engine.set_task_conflict_policy(task_id, "") is True
            assert engine.tasks[task_id].conflict_policy_override == ""
            assert engine.set_task_conflict_policy("nope", "skip") is False
        finally:
            fc.BUFFER_SIZE = orig_blocksize
        engine.cancel_task(task_id)
        _wait_task(engine, task_id, timeout=15.0)
        assert engine.set_task_conflict_policy(task_id, "skip") is False, \
            "finished tasks cannot be changed"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M8
def test_m8_trash_backup_restore_delete():
    """M8: trash_backup downloads remote files into
    data_dir/trash/<id>/ with a manifest; restore puts them back;
    delete removes the entry."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["x.txt"] = b"PRECIOUS"
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        trash_id = engine.trash_backup(device, ["x.txt"])
        assert trash_id, "trash id must be non-empty"
        trash_dir = engine._data_dir / "trash" / trash_id
        assert (trash_dir / "manifest.json").exists()
        manifest = json.loads(
            (trash_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["device_id"] == device.id
        assert manifest["files"][0]["remote_path"] == REMOTE_ROOT + "x.txt"
        entries = engine.list_trash()
        assert len(entries) == 1
        assert entries[0]["trash_id"] == trash_id
        assert entries[0]["file_count"] == 1
        del fake.files["x.txt"]
        assert engine.restore_trash(trash_id) is True
        assert fake.files.get("x.txt") == b"PRECIOUS"
        assert engine.delete_trash(trash_id) is True
        assert engine.list_trash() == []
        assert not trash_dir.exists()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m8_trash_backup_nothing_returns_empty():
    """M8: backing up files that cannot be downloaded yields \"\"
    and leaves no trash entry behind."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        assert engine.trash_backup(device, ["ghost.txt"]) == ""
        assert engine.list_trash() == []
        assert engine.restore_trash("nope") is False
        assert engine.delete_trash("nope") is False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M9
def test_m9_retry_disconnected_failed():
    """M9: retry_disconnected_failed re-queues ONLY tasks whose
    last error classifies as 断线; other failures stay failed."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.files["ok.bin"] = b"K" * 1000
        # Fail MID-transfer (after bytes flowed): the pasv retry only
        # covers failures before any byte flows, so this really fails
        # the task once, then recovers on the M9 retry.
        fake.retr_fail_after_bytes = 500
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager, max_attempts_download=1)
        t1 = _download_task(engine, device, tmp, "ok.bin", 1000,
                            task_id="d1")
        assert t1.status == "失败", t1.status
        assert classify_error(t1.error)[0] == "断线", t1.error
        t2 = _download_task(engine, device, tmp, "ghost.bin", 100,
                            task_id="d2")
        assert t2.status == "失败", t2.status
        assert classify_error(t2.error)[0] != "断线", t2.error
        # The mid-transfer failure must not repeat on retry.
        fake.retr_fail_after_bytes = None
        assert engine.retry_disconnected_failed() == 1
        t1 = _wait_task(engine, "d1", timeout=15.0)
        # d1 was re-queued and finished; the ghost task is untouched.
        assert engine.tasks["d1"].status == "完成", \
            engine.tasks["d1"].error
        assert engine.tasks["d2"].status == "失败"
        assert (tmp / "ok.bin").read_bytes() == b"K" * 1000
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- P2-1
def test_p2_1_parse_remote_time_candidates_dual():
    """P2-1: a 14-digit stamp is tried as both UTC and local time;
    under a non-UTC zone the two readings differ by the offset."""
    old_tz = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "Asia/Shanghai"
        time.tzset()
        cands = parse_remote_time_candidates("20261129090000")
        assert len(cands) == 2, cands
        utc = datetime.datetime(2026, 11, 29, 9, 0, 0,
                                tzinfo=datetime.timezone.utc).timestamp()
        assert cands[0] == utc
        # Local (UTC+8) reading is 8 h EARLIER than the UTC one.
        assert abs((cands[0] - cands[1]) - 8 * 3600) < 1, cands
        # A LIST-format stamp is already local time: one candidate.
        assert len(parse_remote_time_candidates("2026-11-29 09:00")) == 1
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()


def test_p2_1_remote_file_matches_local_time_server():
    """P2-1 end to end: a server sending LOCAL time in MLSD modify
    still matches the local file (old UTC-only code missed it)."""
    old_tz = os.environ.get("TZ")
    tmp = _tmp()
    try:
        os.environ["TZ"] = "Asia/Shanghai"
        time.tzset()
        device = _device()
        fake = FakeFTP()
        # The server's MLSD modify is the wall clock 09:00 local;
        # the fake renders mtimes as UTC, so store the epoch whose
        # UTC rendering is that wall time.
        wall = "20261129090000"
        utc_epoch = calendar.timegm(
            time.strptime(wall, "%Y%m%d%H%M%S"))
        local_epoch = time.mktime(time.strptime(wall, "%Y%m%d%H%M%S"))
        assert abs(utc_epoch - local_epoch - 8 * 3600) < 1
        fake.files["a.txt"] = b"SAME"
        fake.set_mtime("a.txt", utc_epoch)
        conn = patch_connection(FTPConnection(device), fake)
        local = tmp / "a.txt"
        local.write_bytes(b"SAME")
        os.utime(local, (local_epoch, local_epoch))
        assert conn.remote_file_matches(local, "a.txt") is True, \
            "local-time server stamp must match the local file"
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- P2-2
def test_p2_2_skip_unverified():
    """P2-2: skip policy + remote file exists but SIZE is down
    (content cannot be compared) → skipped, verified stays False,
    skip_reason is 无法判断 (not 未改动)."""
    tmp = _tmp()
    engine = None
    try:
        fake = FakeFTP()
        fake.size_unsupported = True
        task, fake, engine, history = _upload_engine(
            tmp, fake, content=b"NEW", policy="skip",
            preexisting=b"OLD")
        assert task.status == "完成", task.error
        assert task.skipped is True
        assert task.verified is False, "unverified skip must not verify"
        assert task.skip_reason == "无法判断", task.skip_reason
        assert fake.files.get("a.txt") == b"OLD", "nothing uploaded"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_p2_2_skip_unknown_uploads_normally():
    """P2-2: skip policy + SIZE down + listing down (nothing can be
    confirmed) → the upload proceeds normally, not skipped."""
    tmp = _tmp()
    engine = None
    try:
        fake = FakeFTP()
        fake.size_unsupported = True
        fake.mlsd_fail = True
        fake.list_fail = True
        fake.nlst_fail = True
        task, fake, engine, history = _upload_engine(
            tmp, fake, content=b"NEW", policy="skip")
        assert task.status == "完成", task.error
        assert task.skipped is False
        assert fake.files.get("a.txt") == b"NEW"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- P3
def test_p3_sanitise_rel_path_drops_dotdot():
    assert sanitise_rel_path("../../etc/passwd") == "etc/passwd"
    assert sanitise_rel_path("a/../b") == "a/b"
    assert sanitise_rel_path("..") == ""
    assert sanitise_rel_path("照片/2026/a.jpg") == "照片/2026/a.jpg"


def test_p3_sanitise_filename_reserved_names():
    assert sanitise_filename("CON") == "_CON"
    assert sanitise_filename("con.txt") == "_con.txt"
    assert sanitise_filename("COM1") == "_COM1"
    assert sanitise_filename("LPT9.dat") == "_LPT9.dat"
    assert sanitise_filename("NUL") == "_NUL"
    assert sanitise_filename("normal.txt") == "normal.txt"


def test_p3_device_letter_prefix_numeric_suffix_rejected():
    # A non-numeric suffix is rejected by the isdigit check …
    for bad in ("a10", "A1", "z99", "a1b2"):
        try:
            Device("d1", bad, prefix="192.168.101.")
            raise AssertionError(f"{bad} must be rejected")
        except ValueError:
            pass
    # … and a letter PREFIX with a numeric suffix is rejected by
    # the v6 P3 rule ("example.com." + "10" = "example.com.10").
    try:
        Device("d1", "10", prefix="example.com.")
        raise AssertionError("letter prefix + numeric suffix rejected")
    except ValueError:
        pass
    assert Device("d1", "10", prefix="192.168.101.").host_suffix == "10"
    # A bare hostname prefix with an EMPTY suffix is still legal.
    assert Device("d1", "", prefix="example.com").host == "example.com"


def test_p3_device_last_seen_validated():
    assert Device("d1", "10", prefix="192.168.101.",
                  last_seen="2026-11-29 09:00").last_seen == \
        "2026-11-29 09:00"
    # Impossible / wrong-format values are normalised to "" (never
    # stored), not kept.
    for bad in ("2026-13-40 99:99", "not-a-date", "2026-11-29",
                "2026-11-29 09:00:00"):
        assert Device("d1", "10", prefix="192.168.101.",
                      last_seen=bad).last_seen == "", bad


def test_p3_classify_error_530_regex():
    """P3: \"530\" only counts as an FTP reply code — a filename
    like file530.txt must not classify as 认证失败."""
    assert classify_error("download file530.txt failed")[0] != "认证失败"
    assert classify_error("530 Login incorrect.")[0] == "认证失败"
    assert classify_error("error 530 login incorrect")[0] == "认证失败"


def test_p3_unix_list_time_year_wrap():
    """P3: a December file listed in January belongs to LAST year
    (Unix LIST shows time only for files < 6 months old)."""
    fake_now = time.struct_time((2026, 1, 15, 12, 0, 0, 3, 15, 0))
    with mock.patch.object(fc.time, "localtime", return_value=fake_now):
        assert fc._parse_unix_list_time("Dec", "20", "09:00") == \
            "2025-12-20 09:00"
        assert fc._parse_unix_list_time("Jan", "10", "09:00") == \
            "2026-01-10 09:00"
        assert fc._parse_unix_list_time("Jan", "10", "2024") == \
            "2024-01-10 00:00"


# ---------------------------------------------------------------- U1 (core side)
def test_u1_dedup_syncs_local_file_id():
    """U1 core side: when a second row re-queues the same file, the
    live task's local_file_id is updated to the NEW row id, so engine
    callbacks can find the row."""
    tmp = _tmp()
    engine = None
    try:
        device = _device()
        fake = FakeFTP()
        fake.stor_chunk_delay = 0.2
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager)
        src = tmp / "a.txt"
        src.write_bytes(b"X" * (200 * 1024))
        orig_blocksize = fc.BUFFER_SIZE
        fc.BUFFER_SIZE = 16 * 1024
        try:
            item1 = LocalFileItem(id="row1", path=str(src), size=200 * 1024)
            engine.enqueue_uploads([item1], [device])
            task_id = item1.task_ids[0]
            assert _wait(lambda: engine.tasks[task_id].status == "传输中",
                        timeout=10.0)
            assert engine.pause_task(task_id) is True
            assert _wait(lambda: engine.tasks[task_id].status == "已暂停",
                        timeout=10.0)
            item2 = LocalFileItem(id="row2", path=str(src), size=200 * 1024)
            engine.enqueue_uploads([item2], [device])
            assert item2.task_ids == [task_id], item2.task_ids
            assert engine.tasks[task_id].local_file_id == "row2", \
                engine.tasks[task_id].local_file_id
        finally:
            fc.BUFFER_SIZE = orig_blocksize
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- M4 / S1 / S3
def test_m4_rename_with_rule():
    assert rename_with_rule("a.txt", prefix="pre_") == "pre_a.txt"
    assert rename_with_rule("a.txt", suffix="_v2") == "a_v2.txt"
    assert rename_with_rule("hello.txt", find="hello", replace="world") \
        == "world.txt"
    assert rename_with_rule("a.txt", index=3, digits=2) == "a03.txt"
    assert rename_with_rule("a.txt", index=3, digits=2, prefix="p") \
        == "pa03.txt"
    assert rename_with_rule("a.txt") == "a.txt"


def test_s1_free_space_unknown():
    """S1: a server answering neither SITE DF nor STAT with a number
    reports None (unknown) instead of inventing free space."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        conn = patch_connection(FTPConnection(device), fake)
        assert conn.free_space() is None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_s3_device_group_fields_roundtrip():
    """S3: Device group / pinned / note survive a config save/load."""
    tmp = _tmp()
    try:
        path = tmp / "devices.json"
        mgr = ConfigManager(str(path))
        devices = mgr.load()
        devices[0].group = "家里"
        devices[0].pinned = True
        devices[0].note = "客厅那台"
        mgr.save(devices)
        mgr2 = ConfigManager(str(path))
        devices2 = mgr2.load()
        assert devices2[0].group == "家里"
        assert devices2[0].pinned is True
        assert devices2[0].note == "客厅那台"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- queue
def test_m7_m2_queue_fields_roundtrip():
    """M7/M2: conflict_policy_override and remote_mtime survive a
    queue save/load round-trip."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        manager, conn = _manager(device, fake)
        engine, history = _engine(tmp, manager,
                                  queue_path=tmp / "queue.json")
        try:
            up = TransferTask(
                task_id="u1", direction="upload", device_id=device.id,
                device_name="d", local_path=str(tmp / "a.txt"),
                remote_path=REMOTE_ROOT + "a.txt", size=10,
                conflict_policy_override="overwrite")
            up.status = "等待"
            (tmp / "a.txt").write_bytes(b"0123456789")
            down = TransferTask(
                task_id="d1", direction="download", device_id=device.id,
                device_name="d", local_path=str(tmp / "b.txt"),
                remote_path=REMOTE_ROOT + "b.txt", size=20,
                remote_mtime=1790000000.0)
            down.status = "已暂停"
            down.paused = True
            engine.tasks["u1"] = up
            engine.tasks["d1"] = down
            assert engine.save_queue_to_disk() == 2
            engine2, history2 = _engine(tmp, manager,
                                        queue_path=tmp / "queue.json")
            try:
                restored, missing = engine2.load_queue_from_disk()
                assert (restored, missing) == (2, 0)
                assert engine2.tasks["u1"].conflict_policy_override == \
                    "overwrite"
                assert engine2.tasks["d1"].remote_mtime == 1790000000.0
                assert engine2.tasks["d1"].status == "已暂停"
            finally:
                engine2.shutdown()
        finally:
            engine.shutdown()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_p2_5_connect_survives_remote_root_failure():
    """P2-5: connect() succeeds even when the remote root cannot
    be created — the failure is logged, not fatal."""
    tmp = _tmp()
    try:
        device = _device()
        fake = FakeFTP()
        orig_cwd = fake.cwd
        orig_mkd = fake.mkd

        def failing_cwd(path):
            if str(path).rstrip("/") == REMOTE_ROOT.rstrip("/"):
                raise Exception("550 cannot create root")
            return orig_cwd(path)

        def failing_mkd(path):
            raise Exception("550 cannot create directory")
        fake.cwd = failing_cwd
        fake.mkd = failing_mkd
        conn = _connect_real(device, fake)
        assert conn.connected is True
        assert conn.capabilities.get("size") is True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- runner
def main():
    import test_v6_core as self_mod
    tests = sorted(n for n in dir(self_mod) if n.startswith("test_"))
    failed = 0
    for name in tests:
        fn = getattr(self_mod, name)
        try:
            fn()
        except Exception as exc:
            failed += 1
            FAILED.append(name)
            print(f"FAIL {name}: {exc!r}")
        else:
            PASSED.append(name)
            print(f"PASS {name}")
    print(f"{len(PASSED)}/{len(PASSED) + failed} v6 core tests passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
