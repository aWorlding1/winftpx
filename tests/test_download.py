# -*- coding: utf-8 -*-
"""Download / folder / conflict-policy / engine tests (v3).

Covers the audit's missing-test list: resume, ResumeFallbackRequired
(incl. the wrong-temp bug #4), cancel, remote_size==0, REST-ignored
servers (#21), concurrent same-name downloads (#5), LIST fallback
and partial MLSD (#9), passive/active retry (#8), delete_remote /
create_remote_folder (UX v3), conflict policies, the Condition
limiter (#17), worker survival (#6), shutdown join (#7) and task
pruning (#19). Run: python tests/test_download.py
"""
import ftplib
import shutil
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_ftp import FakeFTP, patch_connection
from winftpx.config import REMOTE_ROOT
from winftpx.ftp_client import FTPConnection, FTPConnectionManager, _parse_list_line
from winftpx.history import HistoryManager
from winftpx.models import (
    Device, LocalFileItem, RemoteFile, ResumeFallbackRequired,
    TransferCancelled,
)
from winftpx.transfer import TransferEngine


def _device(suffix="10"):
    return Device("device_001", suffix, prefix="192.168.101.")


def _temp_path(local_path: Path, device: Device, rel: str) -> Path:
    key = uuid.uuid5(uuid.NAMESPACE_URL,
                     f"{device.id}|{rel}|{local_path}").hex[:8]
    return local_path.parent / (local_path.name + "." + key + ".uploading")


def _fake_connect(fake):
    def _connect(self):
        self.ftp = fake
        self.server_banner = "Fake FTP"
        self.system_name = "215 UNIX"
        self._touch()
        return True
    return _connect


def _engine(tmp, manager, history=None):
    history = history or HistoryManager(tmp / "history.json")
    engine = TransferEngine(manager, history, post_to_ui=lambda fn: fn())
    return engine, history


# ---------------------------------------------------------------- downloads
def test_download_basic_and_progress_done_total():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.bin"] = bytes(range(256)) * 40  # 10240 bytes
    conn = patch_connection(FTPConnection(device), fake)
    progress = []
    out = conn.download("a.bin", tmp / "a.bin",
                        lambda done, total: progress.append((done, total)),
                        remote_size=len(fake.files["a.bin"]))
    assert out.read_bytes() == fake.files["a.bin"]
    assert progress and progress[-1] == (10240, 10240)
    assert all(d <= t for d, t in progress)
    print("PASS download basic + progress done/total")


def test_download_resume():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    data = b"0123456789" * 100  # 1000 bytes
    fake.files["big.bin"] = data
    conn = patch_connection(FTPConnection(device), fake)
    local = tmp / "big.bin"
    temp = _temp_path(local, device, "big.bin")
    temp.write_bytes(data[:400])  # partial previous attempt
    out = conn.download("big.bin", local, lambda d, t: None, remote_size=1000)
    assert out.read_bytes() == data
    assert not temp.exists()
    print("PASS download resume")


def test_download_resume_fallback_deletes_own_temp():
    # Audit #4: download() must delete ITS OWN temp file before raising
    # ResumeFallbackRequired (the engine used to delete the wrong path).
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["big.bin"] = b"x" * 1000
    fake.fail_retr_rest = True
    conn = patch_connection(FTPConnection(device), fake)
    local = tmp / "big.bin"
    temp = _temp_path(local, device, "big.bin")
    temp.write_bytes(b"x" * 400)
    try:
        conn.download("big.bin", local, lambda d, t: None, remote_size=1000)
        raise AssertionError("expected ResumeFallbackRequired")
    except ResumeFallbackRequired:
        pass
    assert not temp.exists(), "temp file must be deleted by download() itself"
    assert not local.exists(), "no final file on resume failure"
    print("PASS download resume fallback deletes own temp")


def test_download_rest_ignored_server_retries_from_zero():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    data = b"abcdefgh" * 125  # 1000 bytes
    fake.files["big.bin"] = data
    fake.ignore_rest = True  # server sends the whole file despite REST
    conn = patch_connection(FTPConnection(device), fake)
    local = tmp / "big.bin"
    _temp_path(local, device, "big.bin").write_bytes(data[:400])
    out = conn.download("big.bin", local, lambda d, t: None, remote_size=1000)
    assert out.read_bytes() == data
    print("PASS download REST-ignored server retried from zero")


def test_download_unknown_size_is_unverified_but_completes():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.bin"] = b"hello"
    conn = patch_connection(FTPConnection(device), fake)
    out = conn.download("a.bin", tmp / "a.bin", lambda d, t: None, remote_size=0)
    assert out.read_bytes() == b"hello"
    print("PASS download remote_size==0 completes (unverified)")


def test_download_cancel_midway():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["big.bin"] = b"z" * (5 * 1024 * 1024)
    conn = patch_connection(FTPConnection(device), fake)
    cancel = threading.Event()

    def progress(done, total):
        if done >= 1024 * 1024:
            cancel.set()

    with patch.object(FTPConnection, "connect", _fake_connect(fake)):
        try:
            conn.download("big.bin", tmp / "big.bin", progress,
                          remote_size=5 * 1024 * 1024, cancel_event=cancel)
            raise AssertionError("expected TransferCancelled")
        except TransferCancelled:
            pass
    assert not list(tmp.glob("*.uploading")), "temp must be cleaned on cancel"
    assert not (tmp / "big.bin").exists()
    print("PASS download cancel midway")


def test_concurrent_same_name_downloads_do_not_corrupt():
    # Audit #5: two devices downloading the same name at once must not
    # share a temp file or claim the same final path.
    tmp = Path(tempfile.mkdtemp())
    data = b"Q" * 20000
    results, errors = [], []

    def run(suffix):
        device = Device(f"device_{suffix}", suffix, prefix="192.168.101.")
        fake = FakeFTP()
        fake.files["same.bin"] = data
        conn = patch_connection(FTPConnection(device), fake)
        try:
            results.append(conn.download("same.bin", tmp / "same.bin",
                                         lambda d, t: None, remote_size=len(data)))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(s,)) for s in ("10", "11")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors, errors
    assert len(results) == 2
    assert {p.name for p in results} == {"same.bin", "same (1).bin"}
    assert all(p.read_bytes() == data for p in results)
    print("PASS concurrent same-name downloads")


# ---------------------------------------------------------------- listing
def test_list_fallback_and_partial_mlsd_no_duplicates():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"1"
    fake.files["b.txt"] = b"22"
    fake.dirs.add("sub")
    fake.files["sub/c.txt"] = b"333"
    conn = patch_connection(FTPConnection(device), fake)

    fake.mlsd_fail = True  # force LIST fallback
    files = conn.list_files()
    assert [f.name for f in files] == ["sub", "a.txt", "b.txt"], files
    assert next(f for f in files if f.name == "sub").is_dir

    fake.mlsd_fail = False
    fake.mlsd_partial_after = 1  # MLSD dies mid-listing -> LIST, no dups
    files = conn.list_files()
    assert sorted(f.name for f in files) == ["a.txt", "b.txt", "sub"]
    print("PASS LIST fallback + partial MLSD no duplicates")


def test_parse_list_line_windows_and_symlink():
    win_dir = _parse_list_line("01-29-26  09:00AM  <DIR>  My Folder")
    assert win_dir and win_dir.is_dir and win_dir.name == "My Folder"
    win_file = _parse_list_line("01-29-26  09:00AM  1234 photo.jpg")
    assert win_file and not win_file.is_dir and win_file.size == 1234
    link = _parse_list_line("lrwxrwxrwx 1 u g 7 Jan 29 09:00 link -> target")
    assert link and link.name == "link" and not link.is_dir
    assert _parse_list_line("total 42") is None
    print("PASS LIST parser: Windows + symlink + total")


def test_list_recursive():
    device = _device()
    fake = FakeFTP()
    fake.dirs.update({"a", "a/b", "empty"})
    fake.files["a/x.txt"] = b"1"
    fake.files["a/b/y.txt"] = b"22"
    fake.files["top.txt"] = b"333"
    conn = patch_connection(FTPConnection(device), fake)
    files = conn.list_recursive()
    assert sorted(f.rel_path for f in files) == ["a/b/y.txt", "a/x.txt", "top.txt"]
    print("PASS list_recursive")


# ---------------------------------------------------------------- remote ops
def test_delete_remote_and_create_folder():
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"1"
    fake.dirs.add("empty")
    fake.dirs.add("full")
    fake.files["full/x.txt"] = b"2"
    conn = patch_connection(FTPConnection(device), fake)
    conn.delete_remote("a.txt")
    assert "a.txt" not in fake.files
    conn.delete_remote("empty", is_dir=True)
    assert "empty" not in fake.dirs
    try:
        conn.delete_remote("full", is_dir=True)
        raise AssertionError("non-empty dir must be refused")
    except ftplib.error_perm:
        pass
    assert "full/x.txt" in fake.files  # untouched
    try:
        conn.delete_remote("")
        raise AssertionError("root delete must be refused")
    except ValueError:
        pass
    created = conn.ensure_remote_dir("新建文件夹/子目录")
    assert created == REMOTE_ROOT + "新建文件夹/子目录/"
    assert "新建文件夹/子目录" in fake.dirs
    print("PASS delete_remote + ensure_remote_dir")


def test_engine_remote_operations_report_via_callback():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"1"
    conn = patch_connection(FTPConnection(device), fake)
    import winftpx.ftp_client as fc
    manager = fc.FTPConnectionManager([device])
    manager.connections[device.id] = conn
    engine, history = _engine(tmp, manager)
    ops = []
    engine.on_remote_operation = lambda *a: ops.append(a)
    engine.delete_remote_files(device, [RemoteFile("a.txt", 1)])
    engine.create_remote_folder(device, "新文件夹")
    deadline = time.time() + 5
    while len(ops) < 2 and time.time() < deadline:
        time.sleep(0.05)
    assert len(ops) == 2, ops
    assert ops[0][:4] == ("delete", device.id, "a.txt", True)
    assert ops[1][:4] == ("create_folder", device.id, "新文件夹", True)
    assert "a.txt" not in fake.files and "新文件夹" in fake.dirs
    engine.shutdown()
    history.close()
    print("PASS engine remote operations via callback")


# ---------------------------------------------------------------- conflict policy
def _run_upload_with_policy(tmp, fake, policy, preexisting=None,
                            local_mtime=None):
    device = _device()
    if preexisting is not None:
        fake.files["a.txt"] = preexisting
    conn = patch_connection(FTPConnection(device), fake)
    import winftpx.ftp_client as fc
    manager = fc.FTPConnectionManager([device])
    manager.connections[device.id] = conn
    engine, history = _engine(tmp, manager)
    engine.set_conflict_policy(policy)
    finished = []
    engine.on_task_finished = lambda task: finished.append(task)
    src = tmp / "a.txt"
    src.write_bytes(b"NEW!")
    if local_mtime is not None:
        import os
        os.utime(src, (local_mtime, local_mtime))
    item = LocalFileItem(id="i1", path=str(src), size=src.stat().st_size)
    engine.enqueue_uploads([item], [device])
    deadline = time.time() + 10
    while not finished and time.time() < deadline:
        time.sleep(0.05)
    engine.shutdown()
    history.close()
    assert finished, "task never finished"
    return finished[0], fake


def test_conflict_skip_marks_done_not_failed():
    # v5 M8: skip now compares CONTENT (size + mtime when available),
    # not mere existence. The remote file here is identical to the
    # local one (same bytes; local mtime set to the fake server's
    # MLSD timestamp "20261129090000"), so it is skipped with "未改动".
    import datetime
    fake_mtime = datetime.datetime(
        2026, 11, 29, 9, 0, 0,
        tzinfo=datetime.timezone.utc).timestamp()
    tmp = Path(tempfile.mkdtemp())
    task, fake = _run_upload_with_policy(
        tmp, FakeFTP(), "skip", preexisting=b"NEW!", local_mtime=fake_mtime)
    assert task.status == "完成", (task.status, task.error)
    assert task.skipped is True
    assert task.skip_reason == "未改动"
    assert task.verified is True
    assert fake.files["a.txt"] == b"NEW!"  # untouched, nothing sent
    print("PASS conflict skip -> done + skipped, remote untouched")


def test_conflict_overwrite_replaces():
    tmp = Path(tempfile.mkdtemp())
    task, fake = _run_upload_with_policy(tmp, FakeFTP(), "overwrite", preexisting=b"OLD!")
    assert task.status == "完成" and not task.skipped
    assert task.remote_path == REMOTE_ROOT + "a.txt"
    assert fake.files["a.txt"] == b"NEW!"
    print("PASS conflict overwrite replaces in place")


def test_conflict_rename_default():
    tmp = Path(tempfile.mkdtemp())
    task, fake = _run_upload_with_policy(tmp, FakeFTP(), "rename", preexisting=b"OLD!")
    assert task.status == "完成" and not task.skipped
    assert task.remote_path == REMOTE_ROOT + "a (1).txt"
    assert fake.files["a.txt"] == b"OLD!"
    assert fake.files["a (1).txt"] == b"NEW!"
    print("PASS conflict rename (default) keeps both")


# ---------------------------------------------------------------- engine
def test_engine_progress_reports_done_total():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    conn = patch_connection(FTPConnection(device), fake)
    import winftpx.ftp_client as fc
    manager = fc.FTPConnectionManager([device])
    manager.connections[device.id] = conn
    engine, history = _engine(tmp, manager)
    seen = []
    finished = []
    engine.on_task_progress = lambda task, done, total, speed: seen.append((done, total))
    engine.on_task_finished = lambda task: finished.append(task)
    src = tmp / "f.bin"
    src.write_bytes(b"y" * 5000)
    item = LocalFileItem(id="i1", path=str(src), size=5000)
    engine.enqueue_uploads([item], [device])
    deadline = time.time() + 10
    while not finished and time.time() < deadline:
        time.sleep(0.05)
    assert finished and finished[0].status == "完成"
    assert seen and seen[-1] == (5000, 5000), seen[-1:]
    assert all(0 <= d <= t for d, t in seen)
    engine.shutdown()
    history.close()
    print("PASS engine progress reports done/total")


def test_engine_worker_survives_callback_exception():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    conn = patch_connection(FTPConnection(device), fake)
    import winftpx.ftp_client as fc
    manager = fc.FTPConnectionManager([device])
    manager.connections[device.id] = conn
    engine, history = _engine(tmp, manager)
    finished = []
    calls = {"n": 0}

    def raiser(task):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom in UI callback")

    engine.on_task_started = raiser
    engine.on_task_finished = lambda task: finished.append(task)
    items = []
    for i in range(2):
        src = tmp / f"f{i}.txt"
        src.write_bytes(b"z")
        items.append(LocalFileItem(id=f"i{i}", path=str(src), size=1))
    engine.enqueue_uploads(items, [device])
    deadline = time.time() + 10
    while len(finished) < 2 and time.time() < deadline:
        time.sleep(0.05)
    assert len(finished) == 2, finished
    assert all(t.status == "完成" for t in finished)
    engine.shutdown()
    history.close()
    print("PASS worker survives callback exception")


def test_engine_shutdown_joins_workers():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["big.bin"] = b"q" * (2 * 1024 * 1024)
    conn = patch_connection(FTPConnection(device), fake)
    import winftpx.ftp_client as fc
    manager = fc.FTPConnectionManager([device])
    manager.connections[device.id] = conn
    engine, history = _engine(tmp, manager)
    with patch.object(FTPConnection, "connect", _fake_connect(fake)):
        src = tmp / "big.bin"
        src.write_bytes(b"q" * 100)
        item = LocalFileItem(id="i1", path=str(src), size=100)
        engine.enqueue_uploads([item], [device])
        time.sleep(0.2)
        started = time.monotonic()
        engine.shutdown(join_timeout=5)
        assert time.monotonic() - started < 5
        assert not any(t.is_alive() for t in engine.device_workers.values())
    history.close()
    print("PASS shutdown joins workers")


def test_engine_prunes_terminal_tasks():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    manager = FTPConnectionManager([device])
    engine, history = _engine(tmp, manager)
    from winftpx.models import TransferTask
    for i in range(2010):
        t = TransferTask(task_id=f"t{i}", direction="upload", device_id=device.id,
                         device_name="d", local_path="/x", remote_path="/y",
                         size=1, status="完成")
        engine.tasks[t.task_id] = t
    engine._prune_tasks()
    assert len(engine.tasks) <= 2000
    assert "t2009" in engine.tasks and "t0" not in engine.tasks
    engine.shutdown()
    history.close()
    print("PASS task pruning to MAX_RETAINED_TASKS")


def test_pasv_retry_on_data_failure():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_fail_when_pasv = True
    conn = patch_connection(FTPConnection(device), fake)
    src = tmp / "a.txt"
    src.write_bytes(b"hello")
    final = conn.upload(src, lambda d, t: None)
    assert final == "a.txt" and fake.files["a.txt"] == b"hello"
    assert fake.passive is False, "should have flipped to active mode and retried"
    print("PASS passive/active retry")


class SlowFake(FakeFTP):
    """Counts concurrent retrbinary calls; each chunk sleeps so
    overlap is observable."""
    counter = {"active": 0, "max": 0}
    counter_lock = threading.Lock()

    def retrbinary(self, cmd, callback, blocksize=8192, rest=None):
        with SlowFake.counter_lock:
            SlowFake.counter["active"] += 1
            SlowFake.counter["max"] = max(SlowFake.counter["max"],
                                          SlowFake.counter["active"])
        try:
            data = self.files[self._resolve(cmd.split(None, 1)[1])]
            start = rest or 0
            for i in range(start, len(data), blocksize):
                time.sleep(0.15)
                callback(data[i:i + blocksize])
            return "226 ok"
        finally:
            with SlowFake.counter_lock:
                SlowFake.counter["active"] -= 1


def _run_two_downloads_with_limit(tmp, limit):
    SlowFake.counter.update({"active": 0, "max": 0})
    # v7 S10 (second instance): this helper used to download into the
    # REAL ~/windows_ftp — two devices downloading the same "a.bin"
    # name, so every run added new "a (N).bin" renames to the shared
    # dir (91 accumulated). It now uses the caller's temp dir.
    import winftpx.config as config_mod
    import winftpx.ftp_client as fc
    old_root = config_mod.LOCAL_ROOT
    config_mod.LOCAL_ROOT = tmp / "dl"
    try:
        return _run_two_downloads_with_limit_inner(tmp, limit)
    finally:
        config_mod.LOCAL_ROOT = old_root


def _run_two_downloads_with_limit_inner(tmp, limit):
    import winftpx.ftp_client as fc
    devices = []
    manager = fc.FTPConnectionManager([])
    for suffix in ("10", "11"):
        device = Device(f"device_{suffix}", suffix, prefix="192.168.101.")
        devices.append(device)
        fake = SlowFake()
        fake.files["a.bin"] = b"x" * (2 * 1024 * 1024 + 100)
        manager.connections[device.id] = patch_connection(
            FTPConnection(device), fake)
    engine, history = _engine(tmp, manager)
    engine.apply_runtime(limit, 120)
    finished = []
    engine.on_task_finished = lambda task: finished.append(task)
    for device in devices:
        engine.enqueue_downloads([RemoteFile("a.bin", 2 * 1024 * 1024 + 100)],
                                 device)
    deadline = time.time() + 15
    while len(finished) < 2 and time.time() < deadline:
        time.sleep(0.05)
    assert len(finished) == 2, finished
    assert all(t.status == "完成" for t in finished)
    max_seen = SlowFake.counter["max"]
    engine.shutdown()
    history.close()
    return max_seen


def test_apply_runtime_limiter_bound():
    # Audit #17: replacing the Semaphore used to let the effective
    # bound reach ~2x; the Condition limiter must hold exactly.
    tmp = Path(tempfile.mkdtemp())
    assert _run_two_downloads_with_limit(tmp, 1) == 1
    assert _run_two_downloads_with_limit(tmp, 2) == 2
    print("PASS apply_runtime limiter holds exact bound")


def test_download_folder_expansion():
    # v7 S10: this test used to download into the REAL ~/windows_ftp
    # — the only cross-run shared state in the suite, and the prime
    # suspect for the back-to-back 21/22 flake (a leftover photos/
    # from a crashed / overlapping run changes what
    # unique_local_path resolves to). It now uses its own temp dir,
    # like every other test in this file.
    import winftpx.config as config_mod
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.dirs.update({"photos", "photos/2026"})
    fake.files["photos/a.jpg"] = b"A"
    fake.files["photos/2026/b.jpg"] = b"BB"
    conn = patch_connection(FTPConnection(device), fake)
    import winftpx.ftp_client as fc
    manager = fc.FTPConnectionManager([device])
    manager.connections[device.id] = conn
    engine, history = _engine(tmp, manager)
    finished = []
    engine.on_task_finished = lambda task: finished.append(task)
    old_root = config_mod.LOCAL_ROOT
    config_mod.LOCAL_ROOT = tmp / "dl"
    try:
        total = engine.enqueue_downloads([RemoteFile("photos", 0, is_dir=True)], device)
        assert total == 0  # directories expand asynchronously
        deadline = time.time() + 10
        while len(finished) < 2 and time.time() < deadline:
            time.sleep(0.05)
        assert len(finished) == 2, finished
        assert (tmp / "dl" / "photos" / "a.jpg").read_bytes() == b"A"
        assert (tmp / "dl" / "photos" / "2026" / "b.jpg").read_bytes() == b"BB"
    finally:
        config_mod.LOCAL_ROOT = old_root
        engine.shutdown()
        history.close()
    print("PASS download folder expansion preserves structure")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc!r}")
    print(f"{len(tests) - failed}/{len(tests)} download tests passed")
    raise SystemExit(1 if failed else 0)
