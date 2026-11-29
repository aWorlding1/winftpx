# -*- coding: utf-8 -*-
"""v5 core tests: P0 C1-C5, Must M1/M2/M3/M4/M7/M8/M9/M10,
Should S1/S2/S3/S6/S7, plus audit section 4.1 items.

Each test is named after the item it covers.
Run: python3 tests/test_v5_core.py
"""
import datetime
import errno
import ftplib
import json
import os
import shutil
import socket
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
                                TransferOutcomeUncertain)
from winftpx.history import HistoryManager
from winftpx.lan_scan import scan_lan_ftp
from winftpx.models import (Device, LocalFileItem, RemoteFile, TransferTask)
from winftpx.transfer import TransferEngine
from winftpx.utils import (classify_error, is_transient_transfer_error,
                           parse_remote_time, sanitise_filename,
                           sanitise_rel_path)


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


def _upload_engine(tmp, fake, content=b"NEW!", policy="rename",
                   preexisting=None, device=None, **engine_kw):
    """One engine upload of tmp/a.txt; returns (task, fake, engine, history)."""
    device = device or _device()
    if preexisting is not None:
        fake.files["a.txt"] = preexisting
    manager, conn = _manager(device, fake)
    engine, history = _engine(tmp, manager, **engine_kw)
    engine.set_conflict_policy(policy)
    src = tmp / "a.txt"
    src.write_bytes(content)
    item = LocalFileItem(id="i1", path=str(src), size=len(content))
    engine.enqueue_uploads([item], [device])
    task = _wait_task(engine, item.task_ids[0])
    return task, fake, engine, history


def _download_temp_name(device, rel, local_path):
    key = uuid.uuid5(uuid.NAMESPACE_URL,
                     f"{device.id}|{rel}|{local_path}").hex[:8]
    return Path(local_path).parent / (
        Path(local_path).name + "." + key + TEMP_SUFFIX)


# ---------------------------------------------------------------- C1: listing
def test_c1_listing_all_routes_fail_raises():
    device = _device()
    fake = FakeFTP()
    fake.mlsd_fail = True
    fake.list_fail = True
    fake.nlst_fail = True
    conn = patch_connection(FTPConnection(device), fake)
    try:
        conn.list_files()
    except RuntimeError as exc:
        assert "远程列表" in str(exc), exc
    else:
        raise AssertionError("expected RuntimeError from list_files")
    # An empty directory still lists fine (no failure, just no files).
    fake2 = FakeFTP()
    conn2 = patch_connection(FTPConnection(device), fake2)
    assert conn2.list_files() == []
    print("PASS C1 list_files raises when MLSD+LIST+NLST all fail")


def test_c1_broken_listing_upload_uses_size_probes():
    # All three listing routes down: a rename-policy upload must
    # still avoid overwriting, via SIZE probes (audit section 4.1 #10).
    tmp = Path(tempfile.mkdtemp())
    fake = FakeFTP()
    fake.mlsd_fail = True
    fake.list_fail = True
    fake.nlst_fail = True
    task, fake, engine, _ = _upload_engine(
        tmp, fake, content=b"NEW!", policy="rename", preexisting=b"OLD!")
    assert task.status == "完成", (task.status, task.error)
    assert fake.files["a.txt"] == b"OLD!"          # never overwritten
    assert fake.files["a (1).txt"] == b"NEW!"      # unique name via SIZE
    engine.shutdown()
    print("PASS C1 broken listing -> SIZE probes, old file kept")


def test_c1_commit_recheck_picks_new_name():
    # Another client creates a.txt between the prepare listing and
    # the commit rename: the commit re-check must pick a fresh name
    # instead of overwriting it (audit section 4.1 #10).
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    calls = {"n": 0}

    def size_hook(rel):
        if rel == "a.txt":
            calls["n"] += 1
            if calls["n"] == 1:
                # First SIZE("a.txt") is the commit re-check: the
                # foreign file appears just now.
                fake.files["a.txt"] = b"FOREIGN!"

    fake.size_hook = size_hook
    src = tmp / "a.txt"
    src.write_bytes(b"NEW!")
    item = LocalFileItem(id="i1", path=str(src), size=4)
    engine.enqueue_uploads([item], [device])
    task = _wait_task(engine, item.task_ids[0])
    assert task.status == "完成", (task.status, task.error)
    assert fake.files["a.txt"] == b"FOREIGN!"      # untouched
    assert fake.files["a (1).txt"] == b"NEW!"
    engine.shutdown()
    print("PASS C1 commit re-check picks a new name when one appears")


# ---------------------------------------------------------------- C2: upload
def test_c2_silent_rest_upload_rejected_before_rename():
    # The server silently ignores REST on STOR: a resume sends only
    # the tail, so the temp holds 624 bytes of a 1024-byte file. The
    # commit must refuse to rename it, delete the temp, and fail
    # loudly instead of leaving a truncated "finished" file.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.ignore_rest_stor = True
    manager, conn = _manager(device, fake)
    local = tmp / "big.bin"
    content = bytes(range(256)) * 4  # 1024 bytes
    local.write_bytes(content)
    key = uuid.uuid5(uuid.NAMESPACE_URL,
                     f"{device.id}|big.bin|{local}").hex[:8]
    temp_name = f"big.bin.{key}.uploading"
    fake.files[temp_name] = content[:400]
    try:
        conn.upload(local, lambda d, t: None, remote_name="big.bin",
                    conflict_policy="rename", resume_from=400)
    except IOError as exc:
        assert "核验" in str(exc), exc
    else:
        raise AssertionError("expected IOError before rename")
    assert "big.bin" not in fake.files          # no truncated final
    assert temp_name not in fake.files           # temp cleaned up
    print("PASS C2 silent-REST upload rejected, no final, temp deleted")


def test_c2_size_unsupported_upload_is_unverified():
    tmp = Path(tempfile.mkdtemp())
    fake = FakeFTP()
    fake.size_unsupported = True
    task, fake, engine, _ = _upload_engine(tmp, fake, content=b"NEW!")
    assert task.status == "完成", (task.status, task.error)
    assert fake.files["a.txt"] == b"NEW!"
    assert task.verified is False
    engine.shutdown()
    print("PASS C2 SIZE unsupported -> upload completes, verified=False")


# ---------------------------------------------------------------- C3: download
def test_c3_rest_ignored_unknown_size_restarts_cleanly():
    # Download resume onto a temp whose server ignores REST, with the
    # remote size unknown: the temp must be dropped and the download
    # restarted from zero — never append a full copy onto a stale
    # prefix.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.ignore_rest = True
    fake.files["x.bin"] = b"0123456789"
    manager, conn = _manager(device, fake)
    local = tmp / "x.bin"
    temp = _download_temp_name(device, "x.bin", local)
    temp.write_bytes(b"01234")  # stale 5-byte prefix from a prior run
    out = conn.download("x.bin", local, lambda d, t: None, remote_size=0,
                        resume_from=5)
    assert out.read_bytes() == b"0123456789"
    assert not temp.exists()
    print("PASS C3 REST ignored + unknown size -> clean restart, no dup")


def test_c3_size_probe_recovers_remote_size():
    # Same setup, but SIZE works: the probe learns the size, so the
    # download can VERIFY the result. The server still ignores REST,
    # so attempt 1 appends a full copy onto the stale prefix — the
    # size check catches that (15 != 10), drops the temp, and the
    # retry from zero lands the exact 10 bytes, verified.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.ignore_rest = True
    fake.files["x.bin"] = b"0123456789"
    manager, conn = _manager(device, fake)
    local = tmp / "x.bin"
    temp = _download_temp_name(device, "x.bin", local)
    temp.write_bytes(b"01234")
    out = conn.download("x.bin", local, lambda d, t: None, remote_size=0,
                        resume_from=5)
    assert out.read_bytes() == b"0123456789"
    assert conn.last_download_verified is True
    print("PASS C3 SIZE probe recovers size, mismatch caught, verified")

# ---------------------------------------------------------------- C4: corrupt
def test_c4_config_non_utf8_isolated_and_save_refused():
    tmp = Path(tempfile.mkdtemp())
    devices_path = tmp / "devices.json"
    # Non-UTF-8 bytes: not valid JSON and not decodable.
    devices_path.write_bytes(b'{"bad": \xff\xfe invalid')
    cfg = ConfigManager(devices_path)
    devices = cfg.load()
    # A corrupt load falls back to the DEFAULT device list (not an
    # empty one); the point is the warning + isolation.
    assert isinstance(devices, list) and devices
    assert cfg.load_warning, "expected a load warning"
    isolated = list(tmp.glob("devices.corrupt.*.json"))
    assert isolated, "corrupt file should be isolated"
    assert isolated[0].read_bytes() == b'{"bad": \xff\xfe invalid'
    # The flag alone makes save() refuse: simulate a corrupt load
    # whose original file could not be isolated (still in place).
    cfg2 = ConfigManager(devices_path)
    cfg2._loaded_defaults_because_corrupt = True
    try:
        cfg2.save([_device()])
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected save() to refuse after corrupt load")
    # And a normal manager can save again after isolation.
    cfg3 = ConfigManager(devices_path)
    cfg3.load()
    cfg3.save([_device()])
    assert json.loads(devices_path.read_text(encoding="utf-8"))
    print("PASS C4 non-UTF-8 devices.json isolated, save refuses while flagged")


def test_c4_history_non_utf8_isolated():
    tmp = Path(tempfile.mkdtemp())
    hist_path = tmp / "history.json"
    hist_path.write_bytes(b'\xff\xfe not json at all')
    mgr = HistoryManager(hist_path)
    assert mgr.load_event.wait(3.0)
    assert mgr.get_all_records() == []
    assert mgr.load_warning, "expected a load warning"
    isolated = list(tmp.glob("history.corrupt.*.json"))
    assert isolated, "corrupt history should be isolated"
    mgr.close()
    print("PASS C4 non-UTF-8 history isolated, records empty, no raise")


# ---------------------------------------------------------------- audit 4.1
def test_41_concurrent_same_file_uploads_do_not_corrupt():
    # Two threads upload the same local file (same device, remote,
    # local) with different task ids: the v5 temp key keeps their
    # temps apart, and the commit re-check gives them distinct
    # final names. Both files must land byte-identical.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_chunk_delay = 0.01
    orig_buffer = fc.BUFFER_SIZE
    fc.BUFFER_SIZE = 65536
    local = tmp / "a.bin"
    content = bytes(range(256)) * 8192  # 2 MiB
    local.write_bytes(content)
    results = {}

    def run(task_id):
        conn = patch_connection(FTPConnection(device), fake)
        try:
            results[task_id] = conn.upload(
                local, lambda d, t: None, remote_name="a.bin",
                conflict_policy="rename", task_id=task_id)
        except Exception as exc:  # noqa: BLE001 - collected below
            results[task_id] = exc

    try:
        threads = [threading.Thread(target=run, args=(tid,))
                   for tid in ("t1", "t2")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
    finally:
        fc.BUFFER_SIZE = orig_buffer
    for tid, res in results.items():
        assert isinstance(res, str), (tid, res)
    assert sorted(results.values()) == ["a (1).bin", "a.bin"]
    assert fake.files["a.bin"] == content
    assert fake.files["a (1).bin"] == content
    print("PASS 4.1#4 concurrent same-file uploads -> distinct finals, no corrupt")


def test_41_engine_dedupes_identical_live_tasks():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_chunk_delay = 0.2
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    src = tmp / "a.txt"
    src.write_bytes(b"NEW!")
    item = LocalFileItem(id="i1", path=str(src), size=4)
    n1 = engine.enqueue_uploads([item], [device])
    n2 = engine.enqueue_uploads([item], [device])
    assert n1 == 1 and n2 == 0, (n1, n2)
    assert len(item.task_ids) == 1
    task = _wait_task(engine, item.task_ids[0])
    assert task.status == "完成", (task.status, task.error)
    engine.shutdown()
    print("PASS 4.1#4 engine dedupes identical live upload tasks")


def test_41_cancel_during_commit_cleans_temp_and_restores_old():
    # Cancel lands during the commit re-check (the SIZE hook sets
    # the event): the temp must be deleted, the old file restored
    # from its backup, and the task marked cancelled — no final.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"OLD!"
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    engine.set_conflict_policy("overwrite")
    src = tmp / "a.txt"
    src.write_bytes(b"NEW!")

    def size_hook(rel):
        if rel == "a.txt":
            # The commit re-check for the overwrite target: cancel now.
            task = engine.tasks[item.task_ids[0]]
            if task.cancel_event is not None:
                task.cancel_event.set()

    fake.size_hook = size_hook
    item = LocalFileItem(id="i1", path=str(src), size=4)
    with mock.patch.object(FTPConnection, "connect", _fake_connect(fake)):
        engine.enqueue_uploads([item], [device])
        task = _wait_task(engine, item.task_ids[0])
    assert task.status == "已取消", (task.status, task.error)
    assert fake.files["a.txt"] == b"OLD!"
    assert not [k for k in fake.files if k.endswith(".uploading")]
    assert not [k for k in fake.files if ".old-" in k]
    engine.shutdown()
    print("PASS 4.1#5 cancel during commit -> temp gone, old file restored")


def test_41_resume_after_local_file_changed_restarts_from_zero():
    # Pause a running upload, change the local file (same size, new
    # content), resume: the stale server temp must be dropped and
    # the NEW content sent in full.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_chunk_delay = 0.03
    orig_buffer = fc.BUFFER_SIZE
    fc.BUFFER_SIZE = 65536
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    src = tmp / "big.bin"
    old_content = b"A" * (2 * 1024 * 1024)
    src.write_bytes(old_content)
    item = LocalFileItem(id="i1", path=str(src), size=len(old_content))
    engine.enqueue_uploads([item], [device])
    task_id = item.task_ids[0]
    try:
        assert _wait(lambda: engine.tasks[task_id].transferred > 0, 10.0)
        assert engine.pause_task(task_id) is True
        assert _wait(lambda: engine.tasks[task_id].status == "已暂停", 10.0)
        new_content = b"B" * (2 * 1024 * 1024)
        src.write_bytes(new_content)
        assert engine.resume_task(task_id) is True
        task = _wait_task(engine, task_id, timeout=30.0)
    finally:
        fc.BUFFER_SIZE = orig_buffer
    assert task.status == "完成", (task.status, task.error)
    assert fake.files["big.bin"] == new_content
    assert not [k for k in fake.files if k.endswith(".uploading")]
    engine.shutdown()
    print("PASS 4.1#6 resume after local change -> full re-upload, new content")


def test_41_remote_worker_deleted_device_reports_failure():
    # A remote operation whose device no longer exists must report
    # failure through on_remote_operation, not crash the worker.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"x"
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    ops = []
    engine.on_remote_operation = lambda *a: ops.append(a)
    del manager.connections[device.id]
    engine.delete_remote_files(device, [RemoteFile("a.txt", 1)])
    assert _wait(lambda: len(ops) == 1, 10.0), ops
    kind, dev_id, target, ok, err = ops[0]
    assert kind == "delete" and ok is False and err
    engine.shutdown()
    print("PASS 4.1#7 remote worker with deleted device reports failure")


def test_41_shutdown_waits_for_background_threads():
    # A delete worker that takes 0.5s must have finished by the time
    # shutdown() returns (audit section 2.5). Note: _ui_post drops
    # callbacks once shutdown starts (by design — the UI is going
    # away), so the join is verified by the delete itself having
    # completed, not by the callback.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"x"
    fake.delete_delay = 0.5
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    engine.delete_remote_files(device, [RemoteFile("a.txt", 1)])
    start = time.monotonic()
    engine.shutdown()
    elapsed = time.monotonic() - start
    assert "a.txt" not in fake.files  # delete finished before return
    assert elapsed >= 0.4, elapsed    # shutdown really waited (~0.5s)
    print("PASS 4.1#8 shutdown waits for background remote-op threads")


def test_41_nlst_fallback_detects_directories():
    # MLSD and LIST both down: the NLST fallback must still tell
    # directories from files (cwd probe).
    device = _device()
    fake = FakeFTP()
    fake.mlsd_fail = True
    fake.list_fail = True
    fake.dirs.add("photos")
    fake.files["photos/a.jpg"] = b"12345"
    fake.files["readme.txt"] = b"hi"
    conn = patch_connection(FTPConnection(device), fake)
    entries = conn.list_files()
    by_name = {e.name: e for e in entries}
    assert by_name["photos"].is_dir is True
    assert by_name["readme.txt"].is_dir is False
    assert by_name["readme.txt"].size == 2
    print("PASS 4.1#9 NLST fallback detects directories via cwd probe")


def test_41_list_recursive_truncation_flag():
    device = _device()
    fake = FakeFTP()
    for i in range(5):
        fake.files[f"f{i}.txt"] = b"x"
    conn = patch_connection(FTPConnection(device), fake)
    orig = fc._MAX_RECURSIVE_FILES
    fc._MAX_RECURSIVE_FILES = 2
    try:
        files = conn.list_recursive(REMOTE_ROOT)
    finally:
        fc._MAX_RECURSIVE_FILES = orig
    assert len(files) == 2
    assert conn.list_truncated is True
    print("PASS 4.1#9 list_recursive sets list_truncated on cutoff")


def test_41_confirm_rejects_foreign_same_size_file():
    # STOR dies after writing a partial temp while a FOREIGN file
    # with the expected size sits at the final name: the confirm
    # must NOT claim success, and the upload must end "待确认" —
    # never silently adopt the foreign file. The foreign file is
    # created by a SIZE hook at confirm time (a file present at
    # prepare time would simply make the upload pick a new name).
    class SlowListFake(FakeFTP):
        # Slow the prepare listing so the test can seed the server
        # temp deterministically before the (instantly failing) STOR.
        def mlsd(self, path=None):
            time.sleep(0.3)
            yield from super().mlsd(path)

    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = SlowListFake()
    fake.stor_raise = True
    created = {"done": False}

    def size_hook(rel):
        if rel == "a.txt" and not created["done"]:
            created["done"] = True
            fake.files["a.txt"] = b"F" * 1000  # foreign, same size

    fake.size_hook = size_hook
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    src = tmp / "a.txt"
    src.write_bytes(b"T" * 1000)
    item = LocalFileItem(id="i1", path=str(src), size=1000)
    with mock.patch.object(FTPConnection, "connect", _fake_connect(fake)):
        engine.enqueue_uploads([item], [device])
        task_id = item.task_ids[0]
        # Pre-seed the server temp with a partial upload (400 bytes).
        key = uuid.uuid5(uuid.NAMESPACE_URL,
                         f"{device.id}|a.txt|{src}|{task_id}").hex[:8]
        temp_name = f"a.txt.{key}.uploading"
        fake.files[temp_name] = b"T" * 400
        task = _wait_task(engine, task_id)
    assert task.status == "待确认", (task.status, task.error)
    assert fake.files["a.txt"] == b"F" * 1000  # foreign file untouched
    engine.shutdown()
    print("PASS 4.1#11 confirm rejects foreign same-size file -> 待确认")


def test_41_confirm_accepts_complete_temp():
    # The response was lost after STOR wrote everything: the temp
    # holds the full file, so the confirm renames it and the upload
    # succeeds instead of failing.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_raise_after_write = True
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    src = tmp / "a.txt"
    content = b"Z" * 1000
    src.write_bytes(content)
    item = LocalFileItem(id="i1", path=str(src), size=len(content))
    engine.enqueue_uploads([item], [device])
    task_id = item.task_ids[0]
    with mock.patch.object(FTPConnection, "connect", _fake_connect(fake)):
        task = _wait_task(engine, task_id)
    assert task.status == "完成", (task.status, task.error)
    assert fake.files["a.txt"] == content
    engine.shutdown()
    print("PASS 4.1#11 confirm accepts complete temp after lost response")


def test_41_upload_transient_failure_auto_retries_once():
    # Two transient STOR failures (consumed by the pasv retry on
    # attempt 1) must be retried by the engine: the task completes
    # on attempt 2 because nothing had landed (S2 + _nothing_landed).
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_fail_times = 2
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    src = tmp / "a.txt"
    src.write_bytes(b"NEW!")
    item = LocalFileItem(id="i1", path=str(src), size=4)
    with mock.patch.object(FTPConnection, "connect", _fake_connect(fake)):
        engine.enqueue_uploads([item], [device])
        task = _wait_task(engine, item.task_ids[0])
    assert task.status == "完成", (task.status, task.error)
    assert task.attempt == 2, task.attempt
    assert fake.files["a.txt"] == b"NEW!"
    engine.shutdown()
    print("PASS 4.1#12 upload transient failure retried once, attempt=2")


def test_41_download_size_mismatch_retries_from_zero():
    # First RETR sends only half the file then reports success: the
    # size check must delete the temp and retry from zero, landing
    # the exact bytes.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["x.bin"] = b"0123456789"
    fake.retr_short_first = True
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    with mock.patch.object(config_mod, "LOCAL_ROOT", tmp):
        total = engine.enqueue_downloads(
            [RemoteFile("x.bin", 10)], device)
    assert total == 1
    task_id = next(iter(engine.tasks))
    task = _wait_task(engine, task_id)
    assert task.status == "完成", (task.status, task.error)
    assert (tmp / "x.bin").read_bytes() == b"0123456789"
    assert not list(tmp.glob("x.bin.*.part"))
    engine.shutdown()
    print("PASS 4.1#13 download size mismatch -> temp dropped, retried, exact")

def test_41_is_transient_errno_cases():
    assert is_transient_transfer_error(OSError(errno.EHOSTUNREACH, "x"))
    assert is_transient_transfer_error(OSError(errno.ENETUNREACH, "x"))
    assert is_transient_transfer_error(OSError(errno.EHOSTDOWN, "x"))
    assert is_transient_transfer_error(OSError(errno.ECONNABORTED, "x"))
    assert is_transient_transfer_error(OSError(errno.ETIMEDOUT, "x"))
    assert is_transient_transfer_error(ConnectionResetError("reset"))
    assert is_transient_transfer_error(TimeoutError("timed out"))
    assert not is_transient_transfer_error(OSError(errno.EACCES, "x"))
    assert not is_transient_transfer_error(OSError(errno.ENOENT, "x"))
    assert not is_transient_transfer_error(ValueError("bad name"))
    assert not is_transient_transfer_error(
        TransferOutcomeUncertain("未确认", final_name="a.txt"))
    print("PASS 4.1#14 is_transient_transfer_error errno cases")


def test_41_overwrite_atomic_restore_on_failed_rename():
    # Overwrite moves the old file aside first; if the temp rename
    # then fails, the old file must be restored — never lost.
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"OLD!"
    rename_calls = {"n": 0}

    def on_before_rename(src, dst):
        rename_calls["n"] += 1
        if rename_calls["n"] == 2:
            # Call 1: old -> backup. Call 2: temp -> final: fail it.
            raise Exception("550 rename failed")

    fake.on_before_rename = on_before_rename
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    engine.set_conflict_policy("overwrite")
    src = tmp / "a.txt"
    src.write_bytes(b"NEW!")
    item = LocalFileItem(id="i1", path=str(src), size=4)
    engine.enqueue_uploads([item], [device])
    task = _wait_task(engine, item.task_ids[0])
    assert task.status == "失败", (task.status, task.error)
    assert fake.files["a.txt"] == b"OLD!"      # restored, not lost
    assert not [k for k in fake.files if ".old-" in k]
    engine.shutdown()
    print("PASS 4.1#16 overwrite failure restores old file")


def test_41_skip_with_size_unsupported():
    # Skip policy + SIZE unsupported: the listing says the name
    # exists but its content cannot be judged — skip conservatively
    # (audit section 4.1 #17), do not send a duplicate.
    tmp = Path(tempfile.mkdtemp())
    fake = FakeFTP()
    fake.size_unsupported = True
    task, fake, engine, _ = _upload_engine(
        tmp, fake, content=b"NEW!", policy="skip", preexisting=b"OLD!")
    assert task.status == "完成", (task.status, task.error)
    assert task.skipped is True
    assert fake.files["a.txt"] == b"OLD!"
    engine.shutdown()
    print("PASS 4.1#17 skip with SIZE unsupported -> skip, no duplicate")


def test_41_device_prefix_validation():
    # Numeric prefix with 4 octets is already a full address.
    try:
        Device("d", "10", prefix="192.168.101.5")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for full-address prefix")
    # Letter prefix + numeric suffix without a trailing dot.
    try:
        Device("d", "10", prefix="example.com")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for hostname prefix")
    # Suffix 0 is the network address.
    try:
        Device("d", "0", prefix="192.168.101.")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for suffix 0")
    # Normal prefixes still work.
    d = Device("d", "10", prefix="192.168.101")
    assert d.host == "192.168.101.10"
    d2 = Device("d", "10", prefix="192.168.101.")
    assert d2.host == "192.168.101.10"
    print("PASS 4.1#18 Device prefix validation")


def test_41_history_close_flush_failure_keeps_records():
    # A flush failure at close() must not raise and must not drop
    # the in-memory records (audit section 3.1).
    from winftpx.history import HistoryRecord
    tmp = Path(tempfile.mkdtemp())
    mgr = HistoryManager(tmp / "history.json")
    assert mgr.load_event.wait(3.0)
    mgr.add_record(HistoryRecord(timestamp=time.time(),
                                 device_id="d", device_name="D",
                                 file_name="a.txt", size=4,
                                 direction="upload", status="完成"))
    assert mgr._dirty is True
    with mock.patch("winftpx.history.atomic_write_json",
                    side_effect=OSError("disk full")):
        mgr.close()  # must not raise
    assert mgr._dirty is True
    assert len(mgr.get_all_records()) == 1
    # After the fault clears, the record still flushes to disk.
    mgr.flush(force=True)
    assert mgr._dirty is False
    assert (tmp / "history.json").exists()
    print("PASS 4.1#19 history close flush failure keeps records")


# ---------------------------------------------------------------- M1: auth
def test_m1_auth_login_and_wrong_password():
    # Device credentials are used at connect; a wrong password is
    # refused; the password never appears in any log line.
    device = Device("dev1", "10", prefix="192.168.101.",
                    username="bob", password="s3cret")
    fake = FakeFTP()
    fake.require_auth = True
    fake.auth_user = "bob"
    fake.auth_pass = "s3cret"
    logged = []
    with mock.patch.object(fc.ftplib, "FTP", lambda *a, **k: fake), \
            mock.patch.object(fc, "debug_log",
                              lambda *a, **k: logged.append(" ".join(
                                  str(x) for x in a))):
        conn = FTPConnection(device)
        assert conn.connect() is True
        assert device.last_seen, "last_seen should be stamped on connect"
        assert datetime.datetime.strptime(device.last_seen,
                                          "%Y-%m-%d %H:%M")
    assert "s3cret" not in "\n".join(logged)
    # Wrong password -> 530.
    bad = Device("dev1", "10", prefix="192.168.101.",
                 username="bob", password="wrong")
    with mock.patch.object(fc.ftplib, "FTP", lambda *a, **k: fake):
        conn2 = FTPConnection(bad)
        try:
            conn2.connect()
        except ftplib.error_perm as exc:
            assert "530" in str(exc)
        else:
            raise AssertionError("expected 530 for wrong password")
    # Anonymous against an auth-required server -> 530 too.
    anon = Device("dev1", "10", prefix="192.168.101.")
    with mock.patch.object(fc.ftplib, "FTP", lambda *a, **k: fake):
        conn3 = FTPConnection(anon)
        try:
            conn3.connect()
        except ftplib.error_perm:
            pass
        else:
            raise AssertionError("expected 530 for anonymous login")
    print("PASS M1 auth login works, wrong password refused, no pw in logs")


def test_m1_config_username_password_roundtrip():
    tmp = Path(tempfile.mkdtemp())
    devices_path = tmp / "devices.json"
    cfg = ConfigManager(devices_path)
    dev = Device("d1", "10", prefix="192.168.101.",
                 username="bob", password="s3cret",
                 last_seen="2026-11-29 10:00")
    cfg.save([dev])
    cfg2 = ConfigManager(devices_path)
    loaded = cfg2.load()
    assert len(loaded) == 1
    assert loaded[0].username == "bob"
    assert loaded[0].password == "s3cret"
    assert loaded[0].last_seen == "2026-11-29 10:00"
    # An old devices.json without the fields still loads.
    devices_path.write_text(
        json.dumps([{"id": "old", "suffix": "20",
                     "prefix": "192.168.101."}]),
        encoding="utf-8")
    cfg3 = ConfigManager(devices_path)
    old = cfg3.load()
    assert old[0].username == "" and old[0].password == ""
    assert old[0].last_seen == ""
    # Device.__repr__ never leaks the password.
    assert "s3cret" not in repr(dev)
    print("PASS M1 device credentials round-trip, old files load, repr masked")


# ---------------------------------------------------------------- M2: queue
def _queue_setup(tmp, fake, delete_one=False):
    """Engine with 2 uploads (one paused) + 1 download, saved to
    queue.json. Returns (engine, history, manager, items)."""
    device = _device()
    fake.stor_chunk_delay = 0.2
    manager, conn = _manager(device, fake)
    engine, history = _engine(tmp, manager)
    src_a = tmp / "qa.txt"
    src_a.write_bytes(b"AAAA")
    src_b = tmp / "qb.txt"
    src_b.write_bytes(b"BBBB")
    fake.files["r.txt"] = b"RRRR"
    item_a = LocalFileItem(id="qa", path=str(src_a), size=4)
    item_b = LocalFileItem(id="qb", path=str(src_b), size=4)
    engine.enqueue_uploads([item_a], [device])
    engine.enqueue_uploads([item_b], [device])
    # Pause the second upload while it is still queued.
    assert _wait(lambda: item_b.task_ids, 5.0)
    assert engine.pause_task(item_b.task_ids[0]) is True
    assert _wait(lambda: engine.tasks[item_b.task_ids[0]].status
                 == "已暂停", 5.0)
    with mock.patch.object(config_mod, "LOCAL_ROOT", tmp):
        n = engine.enqueue_downloads([RemoteFile("r.txt", 4)], device)
    assert n == 1
    if delete_one:
        src_a.unlink()
    saved = engine.save_queue_to_disk()
    assert saved == 3, saved
    return engine, history, manager, (item_a, item_b)


def test_m2_queue_save_load_roundtrip():
    tmp = Path(tempfile.mkdtemp())
    fake = FakeFTP()
    engine1, _, manager, items = _queue_setup(tmp, fake)
    engine1.shutdown()
    device = _device()
    manager2, _ = _manager(device, fake)
    engine2, _ = _engine(tmp, manager2)
    restored, missing = engine2.load_queue_from_disk()
    assert (restored, missing) == (3, 0), (restored, missing)
    paused = [t for t in engine2.tasks.values() if t.status == "已暂停"]
    assert len(paused) == 1 and paused[0].local_file_id == "qb"
    # The two waiting tasks run to completion in the new engine.
    assert _wait(lambda: all(
        t.status == "完成" for t in engine2.tasks.values()
        if t.status != "已暂停"), 15.0)
    assert fake.files["qa.txt"] == b"AAAA"
    assert (tmp / "r.txt").read_bytes() == b"RRRR"
    engine2.shutdown()
    print("PASS M2 queue save/load round-trip, paused stays paused")


def test_m2_queue_missing_local_file_attention():
    tmp = Path(tempfile.mkdtemp())
    fake = FakeFTP()
    engine1, _, manager, items = _queue_setup(tmp, fake, delete_one=True)
    engine1.shutdown()
    device = _device()
    manager2, _ = _manager(device, fake)
    engine2, _ = _engine(tmp, manager2)
    restored, missing = engine2.load_queue_from_disk()
    assert (restored, missing) == (2, 1), (restored, missing)
    attention = [t for t in engine2.tasks.values()
                 if t.status == "attention"]
    assert len(attention) == 1
    assert attention[0].error == "本地文件已不存在"
    engine2.shutdown()
    print("PASS M2 queue restore: missing local file -> attention, no crash")


def test_m2_queue_corrupt_file_ignored():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    (tmp / "queue.json").write_text("{not json", encoding="utf-8")
    assert engine.load_queue_from_disk() == (0, 0)
    engine.shutdown()
    print("PASS M2 corrupt queue.json ignored as empty")

# ---------------------------------------------------------------- M3: sanitise
def test_m3_sanitise_filename():
    cases = {
        "a:b.txt": "a_b.txt",
        "a?b*c": "a_b_c",
        'a"b': "a_b",
        "a<b>c": "a_b_c",
        "a|b": "a_b",
        "a/b\\c": "a_b_c",
        "file.": "file_",
        "file ": "file_",
        "file..": "file__",
        "a\tb": "a_b",
        "": "_",
        "...": "___",
        "正常文件.txt": "正常文件.txt",
        "a..b": "a..b",
    }
    for raw, want in cases.items():
        got = sanitise_filename(raw)
        assert got == want, (raw, got, want)
        assert got, "never empty"
    assert sanitise_rel_path("a:b/c?.txt") == "a_b/c_.txt"
    assert sanitise_rel_path("照片/2026/a.jpg") == "照片/2026/a.jpg"
    print("PASS M3 sanitise_filename / sanitise_rel_path")


# ---------------------------------------------------------------- M4: scan
class _GreetingServer:
    """Tiny TCP server that answers one FTP greeting per connection."""

    def __init__(self, host, port):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.listen(8)
        self.sock.settimeout(0.5)
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self._stop.set()
        try:
            self.sock.close()
        except Exception:
            pass
        return False

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                conn.sendall(b"220 Fake FTP\r\n")
            except OSError:
                pass
            finally:
                conn.close()


def test_m4_scan_on_progress_reaches_total():
    progress = []
    with _GreetingServer("127.0.0.2", 2121):
        found = scan_lan_ftp(prefix="127.0.0", ports=(2121, 21),
                             timeout=0.2, max_workers=64,
                             on_progress=lambda d, t: progress.append((d, t)))
    assert progress, "on_progress was never called"
    assert all(t == 255 for _, t in progress)
    # Every probe reports once; append order across worker threads
    # is not guaranteed, so check the SET of reported values.
    assert sorted(d for d, _ in progress) == list(range(1, 256))
    assert (255, 255) in progress
    assert any(s.host == "127.0.0.2" and s.port == 2121 for s in found), found
    print("PASS M4 scan on_progress reaches 255/255, server found")


# ---------------------------------------------------------------- M7: empty dir
def test_m7_empty_folder_upload_creates_remote_dir():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    local_dir = tmp / "空目录"
    local_dir.mkdir()
    item = LocalFileItem(id="d1", path=str(local_dir), size=0, is_dir=True,
                         remote_rel_path="空目录")
    engine.enqueue_uploads([item], [device])
    task = _wait_task(engine, item.task_ids[0])
    assert task.status == "完成", (task.status, task.error)
    assert task.is_dir is True
    assert task.verified is True
    assert "空目录" in fake.dirs
    assert not fake.files  # no bytes sent, no file created
    engine.shutdown()
    print("PASS M7 empty folder upload creates remote dir, no bytes")


# ---------------------------------------------------------------- M8: skip
def test_m8_skip_identical_vs_changed():
    # Identical content + matching mtime -> skipped, "未改动".
    tmp = Path(tempfile.mkdtemp())
    fake = FakeFTP()
    fake_mtime = datetime.datetime(
        2026, 11, 29, 9, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
    src = tmp / "a.txt"
    src.write_bytes(b"NEW!")
    os.utime(src, (fake_mtime, fake_mtime))
    # _upload_engine rewrites the file; do it manually instead.
    device = _device()
    fake.files["a.txt"] = b"NEW!"
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    engine.set_conflict_policy("skip")
    item = LocalFileItem(id="i1", path=str(src), size=4)
    engine.enqueue_uploads([item], [device])
    task = _wait_task(engine, item.task_ids[0])
    assert task.status == "完成", (task.status, task.error)
    assert task.skipped is True
    assert task.skip_reason == "未改动"
    assert task.verified is True
    assert fake.files["a.txt"] == b"NEW!"
    engine.shutdown()
    # Changed content, same size -> NOT skipped; uploaded under a
    # new name, old file untouched (the old v3 behaviour is gone).
    tmp2 = Path(tempfile.mkdtemp())
    task2, fake2, engine2, _ = _upload_engine(
        tmp2, FakeFTP(), content=b"NEW!", policy="skip",
        preexisting=b"OLD!")
    assert task2.status == "完成", (task2.status, task2.error)
    assert task2.skipped is False
    assert fake2.files["a.txt"] == b"OLD!"
    assert fake2.files["a (1).txt"] == b"NEW!"
    engine2.shutdown()
    print("PASS M8 skip identical vs changed content")


# ---------------------------------------------------------------- M9: last seen
def test_m9_last_seen_roundtrip_and_invalid():
    d = Device("d", "10", prefix="192.168.101.",
               last_seen="2026-11-29 10:00")
    assert d.last_seen == "2026-11-29 10:00"
    bad = Device("d", "10", prefix="192.168.101.",
                 last_seen="not-a-date")
    assert bad.last_seen == ""
    tmp = Path(tempfile.mkdtemp())
    devices_path = tmp / "devices.json"
    devices_path.write_text(json.dumps([{
        "id": "d", "suffix": "10", "prefix": "192.168.101.",
        "last_seen": "garbage"}]), encoding="utf-8")
    cfg = ConfigManager(devices_path)
    assert cfg.load()[0].last_seen == ""
    print("PASS M9 last_seen round-trip, invalid value resets to empty")


# ---------------------------------------------------------------- M10: speed limit
def test_m10_token_bucket_throttles():
    bucket = TokenBucket(1000)  # 1000 bytes/s, 1 s burst
    bucket.wait(1000)           # burst: instant
    start = time.monotonic()
    bucket.wait(1000)           # second 1000 bytes: ~1 s
    elapsed = time.monotonic() - start
    assert 0.85 <= elapsed <= 2.5, elapsed
    print("PASS M10 token bucket throttles (1s for 1000B @ 1000B/s)")


def test_m10_engine_set_speed_limit():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    assert engine.set_speed_limit(0) == 0
    assert engine._rate_limiter is None
    assert engine.set_speed_limit(10) == 10
    assert engine._rate_limiter is not None
    assert engine.set_speed_limit(-5) == 0
    engine.shutdown()
    print("PASS M10 engine set_speed_limit installs/clears the limiter")


# ---------------------------------------------------------------- S1: verified
def test_s1_verified_flags():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["x.bin"] = b"0123456789"
    manager, conn = _manager(device, fake)
    engine, history = _engine(tmp, manager)
    # Upload with SIZE available -> verified; download with a known
    # size -> verified; download with unknown size -> not verified.
    src = tmp / "a.txt"
    src.write_bytes(b"NEW!")
    item = LocalFileItem(id="i1", path=str(src), size=4)
    engine.enqueue_uploads([item], [device])
    task = _wait_task(engine, item.task_ids[0])
    assert task.verified is True
    fake.files["y.bin"] = b"yy"
    with mock.patch.object(config_mod, "LOCAL_ROOT", tmp):
        engine.enqueue_downloads([RemoteFile("x.bin", 10)], device)
        engine.enqueue_downloads([RemoteFile("y.bin", 0)], device)
    tasks = [t for t in engine.tasks.values() if t.direction == "download"]
    for t in tasks:
        _wait_task(engine, t.task_id)
    by_name = {Path(t.local_path).name: t for t in tasks}
    assert by_name["x.bin"].verified is True
    assert by_name["y.bin"].verified is False
    history.flush(force=True)
    records = [r for r in history.get_all_records()
               if r.file_name in ("a.txt", "x.bin", "y.bin")]
    assert any(r.file_name == "a.txt" and r.verified for r in records), records
    engine.shutdown()
    print("PASS S1 verified flags on tasks and history records")


# ---------------------------------------------------------------- S3: incremental
def test_s3_incremental_skip():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    engine.incremental_skip = True
    src = tmp / "a.txt"
    src.write_bytes(b"V1")
    local_mtime = src.stat().st_mtime
    item = LocalFileItem(id="i1", path=str(src), size=2)
    engine.enqueue_uploads([item], [device])
    task = _wait_task(engine, item.task_ids[0])
    assert task.status == "完成", (task.status, task.error)
    # Remote mtime == local mtime: identical -> skipped.
    fake.mtimes["a.txt"] = local_mtime
    item2 = LocalFileItem(id="i2", path=str(src), size=2)
    engine.enqueue_uploads([item2], [device])
    task2 = _wait_task(engine, item2.task_ids[0])
    assert task2.skipped is True and task2.skip_reason == "未改动"
    # File changed (same size, new content, remote mtime now old):
    # must upload again, not skip.
    src.write_bytes(b"V2")
    fake.mtimes["a.txt"] = local_mtime - 3600
    item3 = LocalFileItem(id="i3", path=str(src), size=2)
    engine.enqueue_uploads([item3], [device])
    task3 = _wait_task(engine, item3.task_ids[0])
    assert task3.status == "完成", (task3.status, task3.error)
    assert task3.skipped is False
    assert fake.files["a (1).txt"] == b"V2"
    engine.shutdown()
    print("PASS S3 incremental skip: identical skipped, changed re-uploaded")


# ---------------------------------------------------------------- S6: classify
def test_s6_classify_error():
    cases = [
        (Exception("530 Login incorrect."), "认证失败"),
        (Exception("No space left on device"), "空间不足"),
        (Exception("552 disk full"), "空间不足"),
        (Exception("550 Permission denied"), "权限"),
        (TimeoutError("timed out"), "超时"),
        (ConnectionResetError("reset by peer"), "断线"),
        (TransferOutcomeUncertain("未确认", final_name="a.txt"), "未知"),
        (ValueError("something weird"), "未知"),
        ("530 Login incorrect.", "认证失败"),
        ("No space left on device", "空间不足"),
    ]
    for exc, want_cat in cases:
        cat, hint = classify_error(exc)
        assert cat == want_cat, (exc, cat, want_cat)
        assert hint, f"empty hint for {exc!r}"
    _, hint = classify_error(TransferOutcomeUncertain("x"))
    assert "刷新" in hint
    _, hint = classify_error(Exception("530 Login incorrect."))
    assert "账号密码" in hint
    print("PASS S6 classify_error categories and hints")


# ---------------------------------------------------------------- S7: retry settings
def test_s7_retry_settings():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    # Download: 2 transient RETR failures, default 3 attempts -> ok.
    fake = FakeFTP()
    fake.files["x.bin"] = b"0123456789"
    fake.retr_fail_times = 2
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    with mock.patch.object(FTPConnection, "connect", _fake_connect(fake)):
        # The engine closes the connection between retry attempts,
        # so the reconnect must go to the fake, not the real network.
        with mock.patch.object(config_mod, "LOCAL_ROOT", tmp):
            engine.enqueue_downloads([RemoteFile("x.bin", 10)], device)
        task_id = next(iter(engine.tasks))
        task = _wait_task(engine, task_id)
    assert task.status == "完成", (task.status, task.error)
    assert task.attempt == 2
    engine.shutdown()
    # Same failure with download_attempts=1 -> fails on attempt 1.
    tmp2 = Path(tempfile.mkdtemp())
    fake2 = FakeFTP()
    fake2.files["x.bin"] = b"0123456789"
    fake2.retr_fail_times = 2
    manager2, _ = _manager(device, fake2)
    engine2, _ = _engine(tmp2, manager2)
    engine2.set_retry_settings(download_attempts=1)
    assert engine2.max_attempts_download == 1
    with mock.patch.object(config_mod, "LOCAL_ROOT", tmp2):
        engine2.enqueue_downloads([RemoteFile("x.bin", 10)], device)
    task_id2 = next(iter(engine2.tasks))
    task2 = _wait_task(engine2, task_id2)
    assert task2.status == "失败", (task2.status, task2.error)
    assert task2.attempt == 1
    engine2.shutdown()
    # Clamping: 0 -> 1, 99 -> 5.
    engine2.set_retry_settings(download_attempts=0, upload_attempts=99)
    assert (engine2.max_attempts_download,
            engine2.max_attempts_upload) == (1, 5)
    print("PASS S7 retry settings: defaults retry, attempts=1 fails, clamp")


# ---------------------------------------------------------------- M6: retry all
def test_m6_retry_all_failed():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_fail_times = 4  # attempt 1 (2 via pasv) + attempt 2 (2)
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    src_a = tmp / "a.txt"
    src_a.write_bytes(b"AAAA")
    item_a = LocalFileItem(id="ia", path=str(src_a), size=4)
    with mock.patch.object(FTPConnection, "connect", _fake_connect(fake)):
        engine.enqueue_uploads([item_a], [device])
        task_a = _wait_task(engine, item_a.task_ids[0])
    assert task_a.status == "失败", (task_a.status, task_a.error)
    fake.stor_fail_times = 0
    src_b = tmp / "b.txt"
    src_b.write_bytes(b"BBBB")
    item_b = LocalFileItem(id="ib", path=str(src_b), size=4)
    engine.enqueue_uploads([item_b], [device])
    task_b = _wait_task(engine, item_b.task_ids[0])
    assert task_b.status == "完成"
    # A "待确认" task must NOT be retried.
    stuck = TransferTask(task_id="stuck1", direction="upload",
                         device_id=device.id, device_name=device.name,
                         local_path=str(src_a),
                         remote_path=REMOTE_ROOT + "a.txt", size=4)
    stuck.status = "待确认"
    engine.tasks[stuck.task_id] = stuck
    assert engine.retry_all_failed() == 1
    task_a2 = _wait_task(engine, item_a.task_ids[0])
    assert task_a2.status == "完成", (task_a2.status, task_a2.error)
    assert fake.files["a.txt"] == b"AAAA"
    assert engine.tasks["stuck1"].status == "待确认"
    assert engine.retry_all_failed() == 0
    engine.shutdown()
    print("PASS M6 retry_all_failed retries failures, skips 待确认")


# ---------------------------------------------------------------- 2.8: traversal
def test_28_download_traversal_rejected():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    manager, conn = _manager(device, fake)
    engine, _ = _engine(tmp, manager)
    with mock.patch.object(config_mod, "LOCAL_ROOT", tmp):
        n = engine.enqueue_downloads(
            [RemoteFile("../../evil.txt", 5),
             RemoteFile("a/../../evil.txt", 5)], device)
    assert n == 0
    assert len(engine.tasks) == 0
    assert not (tmp.parent / "evil.txt").exists()
    engine.shutdown()
    print("PASS 2.8 download path traversal rejected, nothing enqueued")


# ---------------------------------------------------------------- config settings
def test_config_speed_and_retry_settings_roundtrip():
    tmp = Path(tempfile.mkdtemp())
    devices_path = tmp / "devices.json"
    cfg = ConfigManager(devices_path)
    cfg.load()
    cfg.speed_limit_kbps = 100
    cfg.retry_download_attempts = 5
    cfg.retry_upload_attempts = 1
    cfg.retry_base_seconds = 2.5
    cfg.save([])
    cfg2 = ConfigManager(devices_path)
    cfg2.load()
    assert cfg2.speed_limit_kbps == 100
    assert cfg2.retry_download_attempts == 5
    assert cfg2.retry_upload_attempts == 1
    assert cfg2.retry_base_seconds == 2.5
    # Out-of-range values are clamped on load, not reset to defaults.
    data = json.loads(devices_path.read_text(encoding="utf-8"))
    data["settings"].update({
        "speed_limit_kbps": -5, "retry_download_attempts": 99,
        "retry_upload_attempts": 0, "retry_base_seconds": 0})
    devices_path.write_text(json.dumps(data), encoding="utf-8")
    cfg3 = ConfigManager(devices_path)
    cfg3.load()
    assert cfg3.speed_limit_kbps == 0
    assert cfg3.retry_download_attempts == 5
    assert cfg3.retry_upload_attempts == 1
    assert cfg3.retry_base_seconds == 0.1
    print("PASS config speed/retry settings round-trip + out-of-range clamp")


# ---------------------------------------------------------------- runner
TESTS = [v for k, v in sorted(globals().items())
         if k.startswith("test_") and callable(v)]


def main():
    failed = 0
    for fn in TESTS:
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc!r}")
    print(f"{len(TESTS) - failed}/{len(TESTS)} v5 core tests passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
