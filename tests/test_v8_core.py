# -*- coding: utf-8 -*-
"""v8 core tests: audit fixes P1-1/P1-2/P1-3, P2-1/P2-2/P2-3, P3-1..
P3-5, Must M1/M3/M6/M7/M8/M9 (core side), Should S2/S8, S9 measured
separately (see impl-v8-core.md — no bottleneck, no lazy loading).

Each test uses its own temporary work directory (no suite shares
~/windows_ftp) and cleans it up. Tests are named after the item they
cover. The module runs with TZ=Asia/Shanghai so the local-time MDTM
cases are deterministic (the v7 suite runs in UTC, where the two
mtime readings collapse to one — that is why v7's 1 h-delta M6 tests
still pass there).

Two honest limits, documented in impl-v8-core.md:
- repro3/repro4's decisive skip/overwrite assertions cannot hold
  under any sound rule (the two readings straddle local by 4 h either
  way); the v8 rule degrades to rename there, so the suite pins
  rename-degrade + no-data-loss instead of the skip/overwrite.
- M1's real-socket end-to-end and S5 sound still need real devices.
Run: python3 tests/test_v8_core.py
"""
import hashlib
import json
import os
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import time
from pathlib import Path

# Deterministic local-time behaviour for the MDTM tests (UTC+8).
os.environ["TZ"] = "Asia/Shanghai"
time.tzset()

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_ftp import FakeFTP, patch_connection
import winftpx.config as config_mod
import winftpx.transfer as transfer_mod
from winftpx.config import ConfigManager, REMOTE_ROOT
from winftpx.ftp_client import (FTPConnection, FTPConnectionManager,
                                TEMP_SUFFIX, TransferCancelled)
from winftpx.history import HistoryManager
from winftpx.lan_scan import probe_ftp_port
from winftpx.models import (Device, LocalFileItem, RemoteFile, TransferTask)
from winftpx.transfer import TransferEngine
from winftpx.utils import (classify_error, compare_mtime,
                           is_transient_transfer_error,
                           normalise_remote_rel_path, rename_with_rule)

PASSED = []
FAILED = []

T0 = 1700000000.0  # fixed epoch for the mtime tests (2023-11-14)


def _device(suffix="10", dev_id="device_001"):
    return Device(dev_id, suffix, prefix="192.168.101.")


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
    _attach_fake_connect(conn, fake)
    return manager, conn


def _manager_for(pairs):
    devices = [d for d, _ in pairs]
    manager = FTPConnectionManager(devices)
    for d, fake in pairs:
        conn = patch_connection(FTPConnection(d), fake)
        manager.connections[d.id] = conn
        _attach_fake_connect(conn, fake)
    return manager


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
          ("完成", "失败", "已取消", "待确认", "attention", "已转移"),
          timeout)
    return engine.tasks[task_id]


def _tmp():
    return Path(tempfile.mkdtemp(prefix="winftpx-v8-"))


def _upload(tmp, fake, device, engine, name, content, local_mtime=None,
            policy=None):
    """Upload one file via the engine; returns the finished task."""
    src = tmp / name
    src.write_bytes(content)
    if local_mtime is not None:
        os.utime(src, (local_mtime, local_mtime))
    if policy is not None:
        engine.set_conflict_policy(policy)
    item = LocalFileItem(id=f"i-{name}", path=str(src), size=len(content))
    engine.enqueue_uploads([item], [device])
    return _wait_task(engine, item.task_ids[0])


# ---------------------------------------------------------------- A1 P1-1
def test_p1_1_cancel_blocked_in_limiter():
    """P1-1: a task cancelled while blocked in limiter.acquire()
    ends "已取消" and nothing lands on the server (mirror of
    /tmp/v8-repro1.py)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake_a, fake_b = FakeFTP(), FakeFTP()
        fake_a.stor_chunk_delay = 0.5
        dev_a, dev_b = _device("10"), _device("11", "device_002")
        manager = _manager_for([(dev_a, fake_a), (dev_b, fake_b)])
        engine, history = _engine(tmp, manager, max_parallel=1)
        src_a = tmp / "big_a.bin"
        src_a.write_bytes(b"A" * (12 * 1024 * 1024))
        src_b = tmp / "small_b.bin"
        src_b.write_bytes(b"B" * 1024)
        engine.enqueue_uploads(
            [LocalFileItem(id="a1", path=str(src_a),
                           size=src_a.stat().st_size)], [dev_a])
        task_a = [t for t in engine.tasks.values()
                  if t.device_id == "device_001"][0]
        assert _wait(lambda: task_a.status == "传输中", timeout=5), \
            f"A never started: {task_a.status}"
        engine.enqueue_uploads(
            [LocalFileItem(id="b1", path=str(src_b), size=1024)], [dev_b])
        task_b = [t for t in engine.tasks.values()
                  if t.device_id == "device_002"][0]
        assert _wait(lambda: engine.device_queues["device_002"].empty()
                     and task_b.status == "等待", timeout=5), \
            "B task not dequeued-and-waiting"
        engine.cancel_task(task_b.task_id)
        task_b = _wait_task(engine, task_b.task_id, timeout=20.0)
        assert task_b.status == "已取消", task_b.status
        assert "small_b.bin" not in fake_b.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_p1_1_run_task_entry_cancel_check():
    """P1-1: _run_task itself re-checks cancelled_task_ids at entry,
    so a cancel that lands between acquire() and _run_task also stops
    the transfer (direct-call safety net)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        src = tmp / "c.bin"
        src.write_bytes(b"C" * 1024)
        task = TransferTask(task_id="cancel-entry", direction="upload",
                            device_id=dev.id, device_name="d",
                            local_path=str(src),
                            remote_path=REMOTE_ROOT + "c.bin", size=1024)
        engine.tasks[task.task_id] = task
        engine.cancelled_task_ids.add(task.task_id)
        engine._run_task(task)
        assert task.status == "已取消", task.status
        assert "c.bin" not in fake.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_p1_1_shutdown_cancels_blocked_task():
    """P1-1: shutdown() (cancel_all path) also stops a task blocked
    in acquire() — it must not start a fresh transfer while the
    engine is tearing down."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake_a, fake_b = FakeFTP(), FakeFTP()
        fake_a.stor_chunk_delay = 0.5
        dev_a, dev_b = _device("10"), _device("11", "device_002")
        manager = _manager_for([(dev_a, fake_a), (dev_b, fake_b)])
        engine, history = _engine(tmp, manager, max_parallel=1)
        src_a = tmp / "big_a.bin"
        src_a.write_bytes(b"A" * (12 * 1024 * 1024))
        src_b = tmp / "small_b.bin"
        src_b.write_bytes(b"B" * 1024)
        engine.enqueue_uploads(
            [LocalFileItem(id="a1", path=str(src_a),
                           size=src_a.stat().st_size)], [dev_a])
        task_a = [t for t in engine.tasks.values()
                  if t.device_id == "device_001"][0]
        assert _wait(lambda: task_a.status == "传输中", timeout=5)
        engine.enqueue_uploads(
            [LocalFileItem(id="b1", path=str(src_b), size=1024)], [dev_b])
        task_b = [t for t in engine.tasks.values()
                  if t.device_id == "device_002"][0]
        assert _wait(lambda: engine.device_queues["device_002"].empty()
                     and task_b.status == "等待", timeout=5)
        engine.shutdown()
        assert task_b.status == "已取消", task_b.status
        assert "small_b.bin" not in fake_b.files
        engine = None  # already shut down
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- A2 P1-2
def test_p1_2_move_keeps_dequeued_waiting():
    """P1-2: move_task() keeps a dequeued-but-not-started waiting task
    in engine.tasks (mirror of /tmp/v8-repro2.py)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake_a, fake_b = FakeFTP(), FakeFTP()
        fake_a.stor_chunk_delay = 0.3
        dev_a, dev_b = _device("10"), _device("11", "device_002")
        manager = _manager_for([(dev_a, fake_a), (dev_b, fake_b)])
        engine, history = _engine(tmp, manager, max_parallel=1)
        src_a = tmp / "big_a.bin"
        src_a.write_bytes(b"A" * (1024 * 1024))
        engine.enqueue_uploads(
            [LocalFileItem(id="a1", path=str(src_a),
                           size=src_a.stat().st_size)], [dev_a])
        task_a = [t for t in engine.tasks.values()
                  if t.device_id == "device_001"][0]
        assert _wait(lambda: task_a.status == "传输中", timeout=5)
        items_b = []
        for i in (1, 2, 3):
            src = tmp / f"b{i}.bin"
            src.write_bytes(b"B" * 1024)
            items_b.append(LocalFileItem(id=f"b{i}", path=str(src),
                                         size=1024))
        engine.enqueue_uploads(items_b, [dev_b])
        b_ids = [it.task_ids[0] for it in items_b]
        assert _wait(
            lambda: engine.device_queues["device_002"].qsize() == 2
            and engine.tasks[b_ids[0]].status == "等待", timeout=5), \
            "B1 was not dequeued-and-waiting"
        assert engine.move_task(b_ids[2], "up") is True
        assert b_ids[0] in engine.tasks, "B1 dropped by move_task"
        assert b_ids[1] in engine.tasks and b_ids[2] in engine.tasks
        # The queue order really changed (B3 before B2 now).
        queued = [t.task_id for t in
                  list(engine.device_queues["device_002"].queue)]
        assert queued == [b_ids[2], b_ids[1]], queued
        # And the move survived a queue save/load round-trip.
        engine.save_queue_to_disk()
        assert b_ids[0] in engine.tasks
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_a_u2_enqueue_keeps_live_task_ids():
    """v8 A-U2 (integration): enqueue_uploads() must not clear
    item.task_ids before dedup. Re-sending the same row to a second
    device while the first device's task is still live must keep
    both ids (the old clear() orphaned the first device's live task
    from the row); a re-send after both finished drops the stale
    ids and keeps exactly one fresh id."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake_a, fake_b = FakeFTP(), FakeFTP()
        fake_a.stor_chunk_delay = 0.3
        dev_a, dev_b = _device("10"), _device("11", "device_002")
        manager = _manager_for([(dev_a, fake_a), (dev_b, fake_b)])
        engine, history = _engine(tmp, manager, max_parallel=1)
        src = tmp / "keep.bin"
        src.write_bytes(b"K" * (1024 * 1024))
        item = LocalFileItem(id="i-keep", path=str(src),
                             size=src.stat().st_size)
        engine.enqueue_uploads([item], [dev_a])
        assert len(item.task_ids) == 1, item.task_ids
        task_a_id = item.task_ids[0]
        assert _wait(lambda: engine.tasks[task_a_id].status == "传输中",
                     timeout=10.0), "device A task must be mid-transfer"
        engine.enqueue_uploads([item], [dev_b])
        assert task_a_id in item.task_ids, \
            "re-send to device B must not drop device A's live task"
        assert len(item.task_ids) == 2, item.task_ids
        task_b_id = [t for t in item.task_ids if t != task_a_id][0]
        _wait_task(engine, task_a_id)
        _wait_task(engine, task_b_id)
        assert engine.tasks[task_a_id].status == "完成"
        assert engine.tasks[task_b_id].status == "完成"
        engine.enqueue_uploads([item], [dev_a])
        assert len(item.task_ids) == 1, item.task_ids
        assert item.task_ids[0] not in (task_a_id, task_b_id), \
            "stale completed ids must be dropped on re-send"
        _wait_task(engine, item.task_ids[0])
        assert engine.tasks[item.task_ids[0]].status == "完成"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()
    print("PASS A-U2 enqueue_uploads keeps live task ids across devices")


# ---------------------------------------------------------------- A3: compare_mtime
def test_a3_compare_mtime_units():
    """A3: utils.compare_mtime — the shared three-way rule."""
    # "same": any candidate within tolerance.
    assert compare_mtime(1000.0, [1000.0, 1000.0 - 28800]) == "same"
    assert compare_mtime(1000.0, [1001.0]) == "same"
    assert compare_mtime(1000.0, [999.0, 5000.0]) == "same"
    # "local_newer": local beats the LATEST candidate.
    assert compare_mtime(10000.0, [1000.0, 1000.0 - 28800]) == "local_newer"
    assert compare_mtime(10000.0, [1000.0]) == "local_newer"
    # "remote_newer": the EARLIEST candidate beats local.
    assert compare_mtime(1000.0, [40000.0, 40000.0 - 28800]) == "remote_newer"
    assert compare_mtime(1000.0, [10000.0]) == "remote_newer"
    # "ambiguous": the candidates straddle local (4 h inside an 8 h
    # window either way).
    assert compare_mtime(T0 + 4 * 3600, [T0, T0 + 28800]) == "ambiguous"
    # Both readings above local: decisively remote_newer.
    assert compare_mtime(T0 - 4 * 3600, [T0, T0 + 28800]) == "remote_newer"
    # No candidates (mtime unreadable) is ambiguous, never a guess.
    assert compare_mtime(1000.0, []) == "ambiguous"
    # Exactly at the tolerance boundary counts as same.
    assert compare_mtime(1000.0, [1002.0]) == "same"
    assert compare_mtime(1000.0, [997.0, 1002.5]) == "ambiguous"


# ---------------------------------------------------------------- A3 gates
def test_a3_upload_newer_decisive_local():
    """A3 upload: candidates agree local is newer (10 h) -> overwrite
    in place under "newer" (no " (1)" copy)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.files["b.txt"] = b"REMOTE-OLD"
        fake.set_mtime("b.txt", T0)
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        task = _upload(tmp, fake, dev, engine, "b.txt", b"LOCAL-NEW",
                       local_mtime=T0 + 10 * 3600, policy="newer")
        assert task.status == "完成", (task.status, task.error)
        assert fake.files.get("b.txt") == b"LOCAL-NEW"
        assert "b (1).txt" not in fake.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_a3_upload_newer_decisive_remote():
    """A3 upload: candidates agree remote is newer (10 h) -> skip
    "已是最新", remote content untouched."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.files["b.txt"] = b"REMOTE-NEW"
        fake.set_mtime("b.txt", T0 + 10 * 3600)
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        task = _upload(tmp, fake, dev, engine, "b.txt", b"LOCAL-OLD",
                       local_mtime=T0, policy="newer")
        assert task.status == "完成", (task.status, task.error)
        assert task.skipped and task.skip_reason == "已是最新"
        assert fake.files.get("b.txt") == b"REMOTE-NEW"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_a3_upload_newer_ambiguous_renames():
    """A3 upload, ambiguous zone (v8-repro3's setup): local is 4 h
    newer than the true remote time, but the two readings straddle
    local -> NO overwrite, rename-upload instead, degraded hint set.
    This is the deliberate v8 rule (pinning rename-degrade + no data
    loss, not repro3's original skip assertion)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.mdtm_local_time = True
        fake.files["b.txt"] = b"REMOTE-OLD"
        fake.set_mtime("b.txt", T0)
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        task = _upload(tmp, fake, dev, engine, "b.txt", b"LOCAL-NEW",
                       local_mtime=T0 + 4 * 3600, policy="newer")
        assert task.status == "完成", (task.status, task.error)
        assert fake.files.get("b.txt") == b"REMOTE-OLD", \
            "ambiguous zone must never overwrite the remote file"
        assert fake.files.get("b (1).txt") == b"LOCAL-NEW"
        assert conn.last_policy_degraded == "newer→rename（远端时间不确定）", \
            conn.last_policy_degraded
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def _download(tmp, fake, device, engine, name, local_content,
              local_mtime, remote_content, remote_mtime, policy=None,
              remote_size=None):
    """One download via the engine; returns the finished task. The
    local file (if any) is pre-created with the given mtime."""
    dl_dir = tmp / "dl"
    dl_dir.mkdir(exist_ok=True)
    if local_content is not None:
        local = dl_dir / name
        local.write_bytes(local_content)
        os.utime(local, (local_mtime, local_mtime))
    fake.files[name] = remote_content
    fake.set_mtime(name, remote_mtime)
    if policy is not None:
        engine.set_conflict_policy(policy)
    old_root = config_mod.LOCAL_ROOT
    config_mod.LOCAL_ROOT = dl_dir
    try:
        engine.enqueue_downloads(
            [RemoteFile(name, remote_size if remote_size is not None
                        else len(remote_content))], device)
        task_id = next(iter(engine.tasks))
        return _wait_task(engine, task_id), dl_dir
    finally:
        config_mod.LOCAL_ROOT = old_root


def test_a3_download_newer_decisive_remote():
    """A3 download: candidates agree remote is newer (10 h) ->
    download in place (local overwritten)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        task, dl = _download(tmp, fake, dev, engine, "a.txt",
                             b"LOCAL-OLD", T0, b"REMOTE-NEW", T0 + 10 * 3600,
                             policy="newer")
        assert task.status == "完成", (task.status, task.error)
        assert (dl / "a.txt").read_bytes() == b"REMOTE-NEW"
        assert not (dl / "a (1).txt").exists()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_a3_download_newer_decisive_local():
    """A3 download: candidates agree local is newer (10 h) -> skip
    "已是最新", local content untouched."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        task, dl = _download(tmp, fake, dev, engine, "a.txt",
                             b"LOCAL-NEW", T0 + 10 * 3600, b"REMOTE-OLD",
                             T0, policy="newer")
        assert task.status == "完成", (task.status, task.error)
        assert task.skipped and task.skip_reason == "已是最新"
        assert (dl / "a.txt").read_bytes() == b"LOCAL-NEW"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_a3_download_newer_ambiguous_renames():
    """A3 download, ambiguous zone (v8-repro4's setup): local is 4 h
    newer than the true remote time, but the readings straddle local
    -> rename-download, local preserved, degraded hint set. This is
    the deliberate v8 rule (pinning rename-degrade, not repro4's
    original in-place-overwrite assertion)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.mdtm_local_time = True
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        task, dl = _download(tmp, fake, dev, engine, "a.txt",
                             b"LOCAL-NEW", T0 + 4 * 3600, b"REMOTE-OLD",
                             T0, policy="newer")
        assert task.status == "完成", (task.status, task.error)
        assert (dl / "a.txt").read_bytes() == b"LOCAL-NEW", \
            "ambiguous zone must never overwrite the local file"
        assert (dl / "a (1).txt").read_bytes() == b"REMOTE-OLD"
        assert conn.last_policy_degraded == "newer→rename（远端时间不确定）", \
            conn.last_policy_degraded
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_a3_remote_mtime_refreshed_each_attempt():
    """A3: task.remote_mtime is refreshed before every attempt, not
    only the first. Attempt 1 sees a remote file 10 h newer than
    local, so it starts downloading and fails transiently; before
    attempt 2 the remote file is swapped for an older one, and the
    attempt-2 gate must see the NEW time and skip instead of
    downloading the old content over the local file."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        # retr_fail_times=2: download() absorbs ONE failure in its own
        # passive/active mode-switch retry, so a single failure never
        # reaches the engine — two failures force an engine retry
        # (attempt 2), which is what this test needs.
        fake.retr_fail_times = 2
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        dl_dir = tmp / "dl"
        dl_dir.mkdir(exist_ok=True)
        local = dl_dir / "a.txt"
        local.write_bytes(b"LOCAL")
        os.utime(local, (T0, T0))
        fake.files["a.txt"] = b"REMOTE-V1!"
        fake.set_mtime("a.txt", T0 + 10 * 3600)
        orig_sendcmd = fake.sendcmd
        calls = {"mdtm": 0}

        def _counting_sendcmd(cmd):
            if str(cmd).upper().startswith("MDTM "):
                calls["mdtm"] += 1
                if calls["mdtm"] == 2:
                    # Swap the remote file between the two attempts.
                    fake.files["a.txt"] = b"REMOTE-OLD-V2"
                    fake.set_mtime("a.txt", T0 - 10 * 3600)
            return orig_sendcmd(cmd)

        fake.sendcmd = _counting_sendcmd
        engine.set_conflict_policy("newer")
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = dl_dir
        try:
            engine.enqueue_downloads([RemoteFile("a.txt", 10)], dev)
            task_id = next(iter(engine.tasks))
            task = _wait_task(engine, task_id, timeout=20.0)
        finally:
            config_mod.LOCAL_ROOT = old_root
        assert task.status == "完成", (task.status, task.error)
        assert task.skipped and task.skip_reason == "已是最新", \
            f"stale remote_mtime used: {task.status} {task.skip_reason}"
        assert local.read_bytes() == b"LOCAL", \
            "old remote content overwrote the local file"
        assert task.remote_mtime == T0 - 10 * 3600, \
            f"remote_mtime not refreshed: {task.remote_mtime}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_a3_utime_only_when_unambiguous():
    """A3: os.utime runs only when the MDTM candidates agree (UTC:
    one candidate -> written) and is skipped when they straddle
    (Asia/Shanghai: two candidates -> local mtime left alone)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        dl_dir = tmp / "dl"
        dl_dir.mkdir(exist_ok=True)
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = dl_dir
        old_tz = os.environ.get("TZ")
        try:
            # UTC: UTC and local readings collapse to one value.
            os.environ["TZ"] = "UTC"
            time.tzset()
            fake.files["u.txt"] = b"U" * 100
            fake.set_mtime("u.txt", T0)
            engine.enqueue_downloads([RemoteFile("u.txt", 100)], dev)
            task = _wait_task(engine, next(iter(engine.tasks)))
            assert task.status == "完成", (task.status, task.error)
            assert (dl_dir / "u.txt").stat().st_mtime == T0, \
                "utime not applied when candidates agree"
            # Asia/Shanghai: readings disagree by 8 h.
            os.environ["TZ"] = "Asia/Shanghai"
            time.tzset()
            fake.files["v.txt"] = b"V" * 100
            fake.set_mtime("v.txt", T0)
            engine.enqueue_downloads([RemoteFile("v.txt", 100)], dev)
            task2_id = [t for t in engine.tasks.values()
                        if t.remote_path.endswith("v.txt")][0].task_id
            task2 = _wait_task(engine, task2_id)
            assert task2.status == "完成", (task2.status, task2.error)
            assert (dl_dir / "v.txt").stat().st_mtime != T0, \
                "utime applied despite ambiguous candidates"
        finally:
            os.environ["TZ"] = old_tz
            time.tzset()
            config_mod.LOCAL_ROOT = old_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- A4 P2-2
def test_p2_2_watchdog_quiet_during_busy_wait():
    """P2-2: the watchdog does not fire while a task waits for the
    connection (busy-wait) and never aborts a connection owned by
    another thread (mirror of /tmp/v8-repro5.py). The holder occupies
    the connection for ~1.6 s while the stall timeout is 1 s, so the
    old code fired at +1.01 s and aborted the holder."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.retr_chunk_delay = 0.2
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager, stall_timeout_seconds=1)
        # Holder task occupies the connection for ~1.6 s.
        holder_target = tmp / "holder.bin"
        holder = threading.Thread(
            target=lambda: conn.download(
                REMOTE_ROOT + "a.txt", holder_target,
                lambda done, total: None),
            daemon=True)
        fake.files["a.txt"] = b"A" * (64 * 1024)
        holder.start()
        assert _wait(lambda: conn.is_busy, timeout=5)
        started = time.monotonic()
        src = tmp / "b.txt"
        src.write_bytes(b"B" * 1024)
        item = LocalFileItem(id="b1", path=str(src), size=1024)
        engine.enqueue_uploads([item], [dev])
        task = _wait_task(engine, item.task_ids[0], timeout=20.0)
        holder.join(timeout=5)
        assert task.status == "完成", (task.status, task.error)
        # The task's own watchdog never fired.
        assert not getattr(task, "stall_event", None) or \
            not task.stall_event.is_set(), "watchdog fired during the busy-wait"
        # The holder's transfer survived intact (the old code aborted
        # it and left a truncated file).
        assert holder_target.read_bytes() == b"A" * (64 * 1024)
        assert time.monotonic() - started < 10
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_p2_2_watchdog_still_fires_in_data_phase():
    """P2-2 (no regression): the data-phase gate does not break the
    watchdog — a download that stalls mid-transfer is still
    interrupted and completes on retry (v7 M1 behaviour)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.files["big.bin"] = b"Z" * 100000
        fake.stall_after_bytes = 1000
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager, stall_timeout_seconds=1)
        dl_dir = tmp / "dl"
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = dl_dir
        try:
            started = time.monotonic()
            engine.enqueue_downloads([RemoteFile("big.bin", 100000)], dev)
            task = _wait_task(engine, next(iter(engine.tasks)),
                              timeout=20.0)
            elapsed = time.monotonic() - started
        finally:
            config_mod.LOCAL_ROOT = old_root
        assert task.status == "完成", (task.status, task.error)
        assert task.attempt == 2, task.attempt
        assert elapsed < 10.0
        assert (dl_dir / "big.bin").read_bytes() == b"Z" * 100000
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- A5 P2-3
def _trash_entry(engine, trash_id, files):
    """Build one trash entry by hand: manifest + real backed-up files
    in engine._data_dir/trash/<trash_id>/."""
    trash_dir = engine._data_dir / "trash" / trash_id
    trash_dir.mkdir(parents=True, exist_ok=True)
    manifest = {"trash_id": trash_id, "device_id": "device_001",
                "device_name": "d1", "created_at": time.time(),
                "files": []}
    for name, data in files.items():
        (trash_dir / name).write_bytes(data)
        manifest["files"].append(
            {"remote_path": REMOTE_ROOT + name,
             "local_name": name, "size": len(data)})
    (trash_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return trash_dir


def test_p2_3_prune_real_bytes_and_orphans():
    """P2-3: prune_trash sizes by real disk bytes and prunes
    manifest-less trash dirs (mirror of /tmp/v8-repro6.py)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        _trash_entry(engine, "keep", {"a.txt": b"A" * 100})
        _trash_entry(engine, "small", {"a.txt": b"B" * 100})
        _trash_entry(engine, "other", {"a.txt": b"C" * 100})
        _trash_entry(engine, "orphan", {"a.txt": b"D" * 100})
        (engine._data_dir / "trash" / "orphan" / "manifest.json").unlink()
        # Every entry reports real disk bytes (not the manifest size).
        listed = {e["trash_id"]: e for e in engine.list_trash()}
        assert listed["keep"]["total_size"] == 100, listed["keep"]
        assert listed["orphan"]["total_size"] == 100, listed["orphan"]
        assert listed["orphan"]["manifest_missing"] is True
        # A 100 B cap: the orphan dir is pruned with the rest.
        engine.prune_trash(max_age_days=None, max_total_bytes=100)
        remaining = {e["trash_id"] for e in engine.list_trash()}
        assert "orphan" not in remaining, remaining
        assert len(remaining) == 1, remaining
        # The surviving entry is the newest one ("other").
        assert remaining == {"other"}, remaining
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_p2_3_list_trash_created_at_fallback():
    """P2-3: a manifest without created_at falls back to the trash
    dir's mtime, and the entry is still listed with its real size."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        trash_dir = _trash_entry(engine, "nocreated",
                                 {"a.txt": b"N" * 50})
        manifest = json.loads((trash_dir / "manifest.json").read_text(
            encoding="utf-8"))
        manifest["created_at"] = 0
        (trash_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        listed = {e["trash_id"]: e for e in engine.list_trash()}
        assert "nocreated" in listed, listed
        entry = listed["nocreated"]
        assert entry["total_size"] == 50, entry
        # created_at is the dir mtime (within a few seconds of now).
        assert abs(entry["created_at"] - time.time()) < 60, entry
        assert entry["manifest_missing"] is False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- B-M1 retarget
def test_m1_retarget_failed_task():
    """M1: a FAILED upload retargets to another device — the original
    is marked "已转移" (and not persisted), the new task is enqueued
    and persisted in queue.json, and it completes on the new device.
    A live ("等待") task refuses to retarget."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake_a, fake_b = FakeFTP(), FakeFTP()
        fake_a.stor_raise = True
        fake_b.stor_chunk_delay = 0.05
        dev_a, dev_b = _device("10"), _device("11", "device_002")
        manager = _manager_for([(dev_a, fake_a), (dev_b, fake_b)])
        engine, history = _engine(tmp, manager, max_parallel=1,
                                  max_attempts_upload=1)
        # A slow upload keeps device B's worker busy so the retargeted
        # task stays "等待" long enough to check queue.json.
        slow = tmp / "slow.bin"
        slow.write_bytes(b"S" * (256 * 1024))
        engine.enqueue_uploads(
            [LocalFileItem(id="slow", path=str(slow), size=256 * 1024)],
            [dev_b])
        src = tmp / "m.txt"
        src.write_bytes(b"R" * (256 * 1024))
        item = LocalFileItem(id="m1", path=str(src), size=10)
        engine.enqueue_uploads([item], [dev_a])
        failed = _wait_task(engine, item.task_ids[0], timeout=20.0)
        assert failed.status == "失败", (failed.status, failed.error)
        assert engine.retarget_task(failed.task_id, "device_002") is True
        assert failed.status == "已转移"
        new_id = [t.task_id for t in engine.tasks.values()
                  if t.device_id == "device_002"
                  and t.local_path == str(src)]
        assert len(new_id) == 1, [ (t.task_id, t.status)
                                   for t in engine.tasks.values() ]
        new_id = new_id[0]
        # A live task refuses to retarget.
        assert engine.retarget_task(new_id, "device_001") is False
        # The new task is persisted; the "已转移" marker is not.
        queue = json.loads((tmp / "queue.json").read_text(
            encoding="utf-8"))
        queued_ids = {t["task_id"] for t in queue["tasks"]}
        assert new_id in queued_ids, queued_ids
        assert failed.task_id not in queued_ids, queued_ids
        new_task = _wait_task(engine, new_id, timeout=30.0)
        assert new_task.status == "完成", (new_task.status, new_task.error)
        assert fake_b.files.get("m.txt") == b"R" * (256 * 1024)
        assert "m.txt" not in fake_a.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m1_retarget_refuses():
    """M1: retarget refuses a completed task, the same device, an
    unknown device, and an unknown task id."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake_a, fake_b = FakeFTP(), FakeFTP()
        fake_a.stor_raise = True
        dev_a, dev_b = _device("10"), _device("11", "device_002")
        manager = _manager_for([(dev_a, fake_a), (dev_b, fake_b)])
        engine, history = _engine(tmp, manager, max_attempts_upload=1)
        # Completed task.
        ok_src = tmp / "ok.txt"
        ok_src.write_bytes(b"OK")
        ok_item = LocalFileItem(id="ok", path=str(ok_src), size=2)
        engine.enqueue_uploads([ok_item], [dev_b])
        done = _wait_task(engine, ok_item.task_ids[0], timeout=20.0)
        assert done.status == "完成"
        assert engine.retarget_task(done.task_id, "device_001") is False
        # Failed task: same device / unknown device / unknown task.
        bad_src = tmp / "bad.txt"
        bad_src.write_bytes(b"BAD")
        bad_item = LocalFileItem(id="bad", path=str(bad_src), size=3)
        engine.enqueue_uploads([bad_item], [dev_a])
        failed = _wait_task(engine, bad_item.task_ids[0], timeout=20.0)
        assert failed.status == "失败"
        assert engine.retarget_task(failed.task_id, "device_001") is False
        assert engine.retarget_task(failed.task_id, "no-such") is False
        assert engine.retarget_task("no-such-task", "device_002") is False
        # ...but the real retarget still works afterwards.
        assert engine.retarget_task(failed.task_id, "device_002") is True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- B-M3
def test_m3_find_empty_folders():
    """M3: find_empty_folders returns every folder whose subtree holds
    no files (a folder holding only empty folders counts), deepest
    first, so the UI can delete in list order in one pass."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.dirs.update({"empty1", "parent", "parent/empty2",
                          "parent/empty3", "withfile", "parent2",
                          "parent2/sub", "deep", "deep/a", "deep/a/b"})
        fake.files["withfile/f.txt"] = b"x"
        fake.files["parent2/sub/g.txt"] = b"y"
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        found = conn.find_empty_folders("")
        assert found == ["deep/a/b", "deep/a", "parent/empty2",
                         "parent/empty3", "deep", "empty1", "parent"], \
            found
        # Deleting in the returned order leaves nothing behind.
        for rel in found:
            conn.delete_remote(rel, is_dir=True)
        assert conn.find_empty_folders("") == []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m3_find_empty_folders_subdir():
    """M3: find_empty_folders(rel) scopes to that subtree and never
    reports the queried folder itself."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.dirs.update({"top", "top/inner", "top/full", "other"})
        fake.files["top/full/f.txt"] = b"x"
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        assert conn.find_empty_folders("top") == ["top/inner"]
        assert conn.find_empty_folders("other") == []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- B-M6 / C-S2
def test_m6_s2_device_fields_persist():
    """M6+S2: Device.last_seen_ip and Device.last_download_dir round
    -trip through ConfigManager save/load (the UI update paths —
    scan success, auto-refresh success, manual refresh — write these
    fields; core only has to keep them)."""
    tmp = _tmp()
    try:
        cm = ConfigManager(tmp / "devices.json")
        dev = Device("device_001", "10", prefix="192.168.101.")
        dev.last_seen_ip = "192.168.101.55"
        dev.last_download_dir = "/tmp/dl-x"
        cm.save([dev])
        cm2 = ConfigManager(tmp / "devices.json")
        loaded = cm2.load()
        assert not cm2.load_warning, cm2.load_warning
        assert len(loaded) == 1
        assert loaded[0].last_seen_ip == "192.168.101.55"
        assert loaded[0].last_download_dir == "/tmp/dl-x"
        # Defaults are empty strings, not None.
        assert Device("device_002", "11",
                      prefix="192.168.101.").last_seen_ip == ""
        assert Device("device_002", "11",
                      prefix="192.168.101.").last_download_dir == ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_m6_s2_device_fields_old_file_defaults():
    """M6+S2: a devices.json written before these fields existed
    loads with both fields defaulting to ""."""
    tmp = _tmp()
    try:
        data = {"settings": {},
                "devices": [{"id": "old-1", "host_suffix": "10",
                             "prefix": "192.168.101.",
                             "port": 2121, "username": "",
                             "password": "", "nickname": "old"}]}
        (tmp / "devices.json").write_text(
            json.dumps(data), encoding="utf-8")
        cm = ConfigManager(tmp / "devices.json")
        loaded = cm.load()
        assert not cm.load_warning, cm.load_warning
        assert loaded[0].last_seen_ip == ""
        assert loaded[0].last_download_dir == ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- B-M7
def test_m7_probe_ftp_port():
    """M7: lan_scan.probe_ftp_port distinguishes an FTP banner from a
    closed port and from a non-FTP service."""
    class _Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.sendall(b"220 Fake FTP ready\r\n")

    class _SshHandler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.sendall(b"SSH-2.0-OpenSSH\r\n")

    def _serve(handler):
        server = socketserver.TCPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        return server

    ftp_server = _serve(_Handler)
    ssh_server = _serve(_SshHandler)
    try:
        ftp_port = ftp_server.server_address[1]
        ok, banner = probe_ftp_port("127.0.0.1", ftp_port, timeout=2.0)
        assert ok is True and banner.startswith("220"), (ok, banner)
        ok, reason = probe_ftp_port("127.0.0.1", ssh_server.server_address[1],
                                    timeout=2.0)
        assert ok is False and "不是 FTP 服务" in reason, (ok, reason)
        ok, reason = probe_ftp_port("127.0.0.1", 1, timeout=0.5)
        assert ok is False and reason == "端口未开放", (ok, reason)
    finally:
        ftp_server.shutdown()
        ssh_server.shutdown()


# ---------------------------------------------------------------- B-M8
def test_m8_backup_rotation():
    """M8: ConfigManager.save() rotates .bak.1/.bak.2/.bak.3 before
    writing, newest first; the oldest backup drops off."""
    tmp = _tmp()
    try:
        cm = ConfigManager(tmp / "devices.json")

        def _save(name):
            dev = Device("device_001", "10", prefix="192.168.101.")
            dev.name = name
            cm.save([dev])

        def _nick(path):
            return json.loads(path.read_text(
                encoding="utf-8"))["devices"][0]["name"]

        _save("一")
        assert not (tmp / "devices.json.bak.1").exists()
        _save("二")
        assert _nick(tmp / "devices.json.bak.1") == "一"
        _save("三")
        assert _nick(tmp / "devices.json.bak.1") == "二"
        assert _nick(tmp / "devices.json.bak.2") == "一"
        _save("四")
        assert _nick(tmp / "devices.json.bak.3") == "一"
        _save("五")
        assert _nick(tmp / "devices.json.bak.1") == "四"
        assert _nick(tmp / "devices.json.bak.2") == "三"
        assert _nick(tmp / "devices.json.bak.3") == "二"
        assert _nick(tmp / "devices.json") == "五"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_m8_find_usable_backup():
    """M8: find_usable_backup returns the newest parseable backup
    (.bak.1 first), skips corrupt ones, returns None when all are
    corrupt or there are no backups."""
    tmp = _tmp()
    try:
        cm = ConfigManager(tmp / "devices.json")

        def _save(name):
            dev = Device("device_001", "10", prefix="192.168.101.")
            dev.name = name
            cm.save([dev])

        assert cm.find_usable_backup() is None
        _save("一")
        _save("二")
        _save("三")
        assert cm.find_usable_backup() == tmp / "devices.json.bak.1"
        (tmp / "devices.json").write_text("not json {{", encoding="utf-8")
        assert cm.find_usable_backup() == tmp / "devices.json.bak.1"
        (tmp / "devices.json.bak.1").write_text("garbage",
                                                encoding="utf-8")
        assert cm.find_usable_backup() == tmp / "devices.json.bak.2"
        (tmp / "devices.json.bak.2").write_text("[1, 2]", encoding="utf-8")
        assert cm.find_usable_backup() is None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- B-M9 + injections
def test_m9_list_fail_once_injection():
    """M9 (core side): FakeFTP.list_fail_once fails the next full
    listing attempt (MLSD, then LIST, then NLST) and succeeds on the
    next call — the UI's one-retry has something to retry against."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.files["a.txt"] = b"hello"
        fake.list_fail_once = True
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        try:
            conn.list_files(REMOTE_ROOT)
            raise AssertionError("first listing should have failed")
        except Exception:
            pass
        assert fake.list_fail_once is False, "flag not consumed"
        listed = conn.list_files(REMOTE_ROOT)
        assert [f.name for f in listed] == ["a.txt"], listed
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_m9_mdtm_local_time_injection():
    """FakeFTP.mdtm_local_time: MDTM answers with the local wall clock
    instead of UTC — the two readings the three-way rule must
    disambiguate. UTC mode gives [T, T-8h] here (Shanghai); local
    mode gives [T+8h, T]."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.files["a.txt"] = b"x"
        fake.set_mtime("a.txt", T0)
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        assert conn.remote_mtime_candidates("a.txt") == [T0, T0 - 28800]
        fake.mdtm_local_time = True
        assert conn.remote_mtime_candidates("a.txt") == [T0 + 28800, T0]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- C-S8
def test_s8_verify_task_match():
    """S8: verify_task re-downloads the remote file and compares
    sha256 — True when the completed upload matches."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        task = _upload(tmp, fake, dev, engine, "v.txt", b"VERIFY-ME")
        assert task.status == "完成"
        assert engine.verify_task(task.task_id) is True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_s8_verify_task_mismatch():
    """S8: verify_task returns False when the remote content changed
    after the transfer (same size, different bytes)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        task = _upload(tmp, fake, dev, engine, "v.txt", b"VERIFY-ME")
        assert task.status == "完成"
        fake.files["v.txt"] = b"CHANGED!!"
        assert engine.verify_task(task.task_id) is False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_s8_verify_task_refuses():
    """S8: verify_task returns False for waiting/skipped/dir/unknown
    tasks — only completed file transfers are checkable."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        assert engine.verify_task("no-such-task") is False
        waiting = TransferTask(task_id="waiting-1", direction="upload",
                               device_id=dev.id, device_name="d",
                               local_path="/x", remote_path="/y", size=1,
                               status="等待")
        engine.tasks[waiting.task_id] = waiting
        assert engine.verify_task("waiting-1") is False
        done_dir = TransferTask(task_id="dir-1", direction="upload",
                                device_id=dev.id, device_name="d",
                                local_path="/x", remote_path="/y", size=0,
                                status="完成", is_dir=True)
        engine.tasks[done_dir.task_id] = done_dir
        assert engine.verify_task("dir-1") is False
        # Skipped (nothing transferred) is not verifiable either.
        fake.files["s.txt"] = b"SAME"
        fake.set_mtime("s.txt", T0)
        engine.set_conflict_policy("newer")
        task = _upload(tmp, fake, dev, engine, "s.txt", b"SAME",
                       local_mtime=T0)
        assert task.skipped, (task.status, task.skip_reason)
        assert engine.verify_task(task.task_id) is False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- E P3-1
def test_p3_1_pending_bytes():
    """P3-1: the M10 pending-bytes accounting counts paused downloads
    and matches relative vs absolute download dirs by path (mirror
    of /tmp/v8-repro7.py)."""
    tmp = _tmp()
    engine = None
    engine2 = None
    orig_check = transfer_mod.check_free_space
    seen_needed = []

    def _recording_check(path, needed):
        seen_needed.append(needed)
        return (True, 10 ** 12, 0)

    transfer_mod.check_free_space = _recording_check
    try:
        config_mod.LOCAL_ROOT = tmp
        dev = _device()
        manager = _manager_for([(dev, FakeFTP())])
        engine, history = _engine(tmp, manager)
        paused = TransferTask(
            task_id="paused-1", direction="download", device_id=dev.id,
            device_name="d", local_path=str(tmp / "p.bin"),
            remote_path=REMOTE_ROOT + "p.bin",
            size=1000, status="已暂停", paused=True, download_dir="")
        engine.tasks[paused.task_id] = paused
        engine.enqueue_downloads([RemoteFile(name="x.bin", size=100)], dev)
        assert seen_needed[-1] == 1100, seen_needed[-1]
        engine.shutdown()
        engine = None
        # (b) relative dir first, same dir absolute second.
        tmp2 = _tmp()
        config_mod.LOCAL_ROOT = tmp2
        manager2 = _manager_for([(dev, FakeFTP())])
        engine2, history2 = _engine(tmp2, manager2)
        seen_needed.clear()
        engine2.enqueue_downloads([RemoteFile(name="r1.bin", size=500)],
                                  dev, download_dir="relsub")
        engine2.enqueue_downloads([RemoteFile(name="r2.bin", size=100)],
                                  dev,
                                  download_dir=str(tmp2 / "relsub"))
        assert seen_needed[-1] == 600, seen_needed[-1]
        shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        transfer_mod.check_free_space = orig_check
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()
        if engine2 is not None:
            engine2.shutdown()


# ---------------------------------------------------------------- E P3-2
def test_p3_2_temp_kept_when_size_unsupported():
    """P3-2: when SIZE is unsupported, a failed upload's complete temp
    is kept for inspection/resume instead of being deleted before
    TransferOutcomeUncertain (mirror of /tmp/v8-repro8.py)."""
    tmp = _tmp()
    try:
        fake = FakeFTP()
        fake.size_unsupported = True
        fake.stor_raise_after_write = True
        dev = _device()
        from winftpx.ftp_client import FTPConnection as _FC
        conn = patch_connection(_FC(dev), fake)
        _attach_fake_connect(conn, fake)
        src = tmp / "u.bin"
        src.write_bytes(b"U" * 1024)
        temp_name = _FC.temp_name_for(dev.id, "u.bin", src, "")
        try:
            conn.upload(src, lambda done, total: None)
            raise AssertionError("upload should have raised")
        except Exception as exc:
            from winftpx.ftp_client import TransferOutcomeUncertain
            assert isinstance(exc, TransferOutcomeUncertain), \
                f"unexpected {type(exc).__name__}: {exc}"
        assert temp_name in fake.files, \
            "complete temp deleted before TransferOutcomeUncertain"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- E P3-3
def test_p3_3_ensure_remote_dir_busy():
    """P3-3: ensure_remote_dir refuses a connection another thread is
    transferring on (mirror of /tmp/v8-repro10.py)."""
    fake = FakeFTP()
    dev = _device()
    conn = patch_connection(FTPConnection(dev), fake)
    _attach_fake_connect(conn, fake)
    holder_started = threading.Event()
    holder_stop = threading.Event()

    def _holder():
        conn.transfer_active.set()
        conn._transfer_owner = threading.get_ident()
        holder_started.set()
        holder_stop.wait(5)
        conn.transfer_active.clear()
        conn._transfer_owner = None

    t = threading.Thread(target=_holder, daemon=True, name="holder")
    try:
        t.start()
        assert holder_started.wait(2), "holder never started"
        try:
            conn.ensure_remote_dir("newdir")
            raise AssertionError(
                "ensure_remote_dir ran while another thread owned the "
                "connection")
        except RuntimeError as exc:
            assert "连接正忙于传输" in str(exc), str(exc)
        assert "newdir" not in fake.dirs
    finally:
        holder_stop.set()


# ---------------------------------------------------------------- E P3-4
def test_p3_4_all_five():
    """P3-4: (a) '..' raises instead of silently becoming the remote
    root; (b) a filename containing "no space" is not "空间不足";
    (c) a bad digits value falls back to the default; (d) duplicate
    device ids do not silently drop a device; (e) "attention" tasks
    are pruned like other terminal states (mirror of
    /tmp/v8-repro9.py)."""
    # (a)
    try:
        r = normalise_remote_rel_path("照片/..")
        raise AssertionError(f"'..' silently normalised to {r!r}")
    except ValueError:
        pass
    # (b)
    cat, _ = classify_error("550 no space.txt: No such file")
    assert cat != "空间不足", cat
    assert classify_error("550 file.txt: No space left on device")[0] \
        == "空间不足"
    assert classify_error("552 Disk full")[0] == "空间不足"
    # (c)
    assert rename_with_rule("a.txt", index=1, digits="x") == "a01.txt"
    # (d)
    d1, d2 = _device("10"), _device("11")
    d2.id = d1.id
    manager = _manager_for([(d1, FakeFTP()), (d2, FakeFTP())])
    assert len(manager.connections) == 2, manager.connections
    hosts = sorted(c.device.host for c in manager.connections.values())
    assert hosts == ["192.168.101.10", "192.168.101.11"], hosts
    # (e)
    tmp = _tmp()
    engine = None
    try:
        engine, history = _engine(tmp, manager)
        for i in range(2005):
            engine.tasks[f"att-{i}"] = TransferTask(
                task_id=f"att-{i}", direction="upload",
                device_id="device_001", device_name="d", local_path="/x",
                remote_path="/y", size=1, status="attention")
        engine._prune_tasks()
        assert len(engine.tasks) <= 2000, len(engine.tasks)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


# ---------------------------------------------------------------- E P3-5
def test_p3_5_restore_trash_cancel():
    """P3-5: restore_trash wires cancel_event through to the upload —
    cancelling mid-restore aborts it with TransferCancelled, the
    first file stays restored, the second never lands."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.stor_chunk_delay = 0.2
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        _trash_entry(engine, "restore-1",
                     {"f1.txt": b"1" * 100,
                      "f2.txt": b"2" * (5 * 1024 * 1024)})
        cancel = threading.Event()
        threading.Timer(0.3, cancel.set).start()
        try:
            engine.restore_trash("restore-1", cancel_event=cancel)
            raise AssertionError("restore should have been cancelled")
        except TransferCancelled:
            pass
        assert fake.files.get("f1.txt") == b"1" * 100
        assert "f2.txt" not in fake.files
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_p3_5_commit_wrong_size_no_backup_deleted():
    """P3-5: when the post-commit size check fails and there is no
    backup (rename policy), the wrong-size final file is deleted
    before the IOError — the phone is not left with a corrupt file
    that looks complete."""
    tmp = _tmp()
    try:
        fake = FakeFTP()
        dev = _device()
        conn = patch_connection(FTPConnection(dev), fake)
        _attach_fake_connect(conn, fake)
        src = tmp / "a.txt"
        content = b"A" * 1024
        src.write_bytes(content)

        def _hook(rel):
            # Swap the file after the rename but before the final
            # SIZE probe, so the committed size no longer matches.
            if rel == "a.txt" and "a.txt" in fake.files:
                fake.files["a.txt"] = b"X" * (len(content) + 5)

        fake.size_hook = _hook
        try:
            conn.upload(src, lambda done, total: None)
            raise AssertionError("upload should have raised")
        except IOError as exc:
            assert "提交后大小核验不一致" in str(exc), str(exc)
        assert "a.txt" not in fake.files, \
            "wrong-size final file left on the phone"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_p3_5_busy_classification():
    """P3-5: a busy-connection error is classified "忙碌", not
    "断线" — but it stays transient for the v7 A-11 auto-retry, and
    retry_disconnected_failed() does NOT requeue it (only real
    disconnections are retried)."""
    assert classify_error("连接正忙于传输")[0] == "忙碌"
    assert classify_error(RuntimeError("连接正忙于传输"))[0] == "忙碌"
    assert is_transient_transfer_error(
        RuntimeError("连接正忙于传输")) is True
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.files["a.txt"] = b"A" * 100
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        busy = TransferTask(task_id="busy-1", direction="download",
                            device_id=dev.id, device_name="d",
                            local_path=str(tmp / "a.txt"),
                            remote_path=REMOTE_ROOT + "a.txt", size=100,
                            status="失败", error="连接正忙于传输")
        engine.tasks[busy.task_id] = busy
        assert engine.retry_disconnected_failed() == 0
        assert engine.tasks["busy-1"].status == "失败"
        dropped = TransferTask(task_id="drop-1", direction="download",
                               device_id=dev.id, device_name="d",
                               local_path=str(tmp / "b.txt"),
                               remote_path=REMOTE_ROOT + "a.txt", size=100,
                               status="失败", error="连接被重置")
        engine.tasks[dropped.task_id] = dropped
        assert engine.retry_disconnected_failed() == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if engine is not None:
            engine.shutdown()


def test_p3_5_download_size_reprobe_accepts():
    """P3-5: a download whose remote file grew between listing and
    download is accepted when a fresh SIZE probe matches the bytes
    actually received (the old code retried from zero and failed
    forever)."""
    tmp = _tmp()
    engine = None
    try:
        config_mod.LOCAL_ROOT = tmp
        fake = FakeFTP()
        fake.files["g.bin"] = b"G" * 120
        dev = _device()
        manager, conn = _manager(dev, fake)
        engine, history = _engine(tmp, manager)
        dl_dir = tmp / "dl"
        old_root = config_mod.LOCAL_ROOT
        config_mod.LOCAL_ROOT = dl_dir
        try:
            # Enqueue-time listing says 100; the file is really 120.
            engine.enqueue_downloads([RemoteFile("g.bin", 100)], dev)
            task = _wait_task(engine, next(iter(engine.tasks)),
                              timeout=20.0)
        finally:
            config_mod.LOCAL_ROOT = old_root
        assert task.status == "完成", (task.status, task.error)
        assert (dl_dir / "g.bin").read_bytes() == b"G" * 120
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
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        for name, err in FAILED:
            print(f"  FAIL {name}: {err}")
        sys.exit(1)


if __name__ == "__main__":
    main()
