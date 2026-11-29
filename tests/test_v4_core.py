# -*- coding: utf-8 -*-
"""v4 core tests: LAN scan, remote rename, pause/resume, upload resume,
Device.last_remote_dir persistence. Run: python tests/test_v4_core.py
"""
import ftplib
import json
import shutil
import socket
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
from winftpx.config import ConfigManager, REMOTE_ROOT
from winftpx.ftp_client import FTPConnection, FTPConnectionManager
import winftpx.ftp_client as fc
from winftpx.history import HistoryManager
from winftpx.lan_scan import (
    FoundServer, default_prefix_for_local_ip, scan_lan_ftp,
)
from winftpx.models import Device, LocalFileItem, RemoteFile, TransferTask
from winftpx.transfer import TransferEngine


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


def _engine(tmp, manager, history=None):
    history = history or HistoryManager(tmp / "history.json")
    engine = TransferEngine(manager, history, post_to_ui=lambda fn: fn())
    return engine, history


def _upload_temp_name(device, final_rel, local_path, task_id=""):
    # v5: the temp key includes the task id when the engine runs the
    # upload (direct conn.upload calls keep the v4 key).
    key_src = (f"{device.id}|{final_rel}|{local_path}|{task_id}"
               if task_id else f"{device.id}|{final_rel}|{local_path}")
    key = uuid.uuid5(uuid.NAMESPACE_URL, key_src).hex[:8]
    stem = final_rel.rsplit("/", 1)[-1]
    return f"{stem}.{key}.uploading"


class SlowFake(FakeFTP):
    """Sleeps per RETR chunk so a download stays 'running' long
    enough to pause it mid-flight."""
    chunk_delay = 0.0

    def retrbinary(self, cmd, callback, blocksize=8192, rest=None):
        name = cmd.split(None, 1)[1]
        rel = self._resolve(name)
        if rel not in self.files:
            raise Exception("550 not found")
        if rest and self.fail_retr_rest:
            raise ftplib.error_perm("550 REST not supported")
        data = self.files[rel]
        start = 0 if self.ignore_rest else (rest or 0)
        for i in range(start, len(data), blocksize):
            time.sleep(self.chunk_delay)
            callback(data[i:i + blocksize])
        return "226 ok"


# ---------------------------------------------------------------- LAN scan
class _TcpServer:
    """Tiny TCP server on 127.0.0.x:port. ``greeting`` is sent on
    connect (None = accept and stay silent, then close)."""

    def __init__(self, host, port, greeting):
        self.host, self.port, self.greeting = host, port, greeting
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
            except (socket.timeout, OSError):
                continue
            threading.Thread(target=self._handle, args=(conn,),
                             daemon=True).start()

    def _handle(self, conn):
        try:
            if self.greeting is not None:
                conn.sendall(self.greeting)
            else:
                time.sleep(1.0)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass


def test_scan_finds_fake_ftp_and_ignores_decoys():
    port = 21212
    found_via_callback = []
    with _TcpServer("127.0.0.1", port, b"220 Fake FTP ready\r\n"), \
         _TcpServer("127.0.0.2", port, b"500 nope, not FTP\r\n"), \
         _TcpServer("127.0.0.3", port, None):
        started = time.monotonic()
        found = scan_lan_ftp(prefix="127.0.0.", ports=(port,), timeout=0.3,
                             max_workers=64,
                             on_found=lambda s: found_via_callback.append(s))
        elapsed = time.monotonic() - started
    assert [s.host for s in found] == ["127.0.0.1"], found
    assert found[0].port == port
    assert found[0].banner.startswith("220")
    assert found[0].name == "FTP 127.0.0.1"
    assert [s.host for s in found_via_callback] == ["127.0.0.1"]
    assert elapsed < 10, f"scan took too long: {elapsed:.1f}s"
    print("PASS scan finds fake FTP, ignores TCP-only + 500 + silent decoys")


def test_scan_stop_event_aborts_early():
    stop = threading.Event()
    stop.set()
    started = time.monotonic()
    found = scan_lan_ftp(prefix="127.0.0.", ports=(21212,), timeout=0.3,
                         stop_event=stop)
    assert found == []
    assert time.monotonic() - started < 5
    print("PASS scan stop_event aborts early")


def test_scan_default_prefix():
    prefix = default_prefix_for_local_ip()
    assert isinstance(prefix, str) and prefix.endswith(".")
    parts = prefix[:-1].split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts), prefix
    assert FoundServer("10.0.0.5", 21).name == "FTP 10.0.0.5"
    assert FoundServer("10.0.0.5", 21, banner="220 hi",
                       name="My Phone").name == "My Phone"
    print(f"PASS default prefix: {prefix}")


# ---------------------------------------------------------------- rename
def test_conn_rename():
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"1"
    fake.dirs.add("sub")
    fake.files["sub/b.txt"] = b"22"
    conn = patch_connection(FTPConnection(device), fake)
    conn.rename("a.txt", "renamed.txt")
    assert "a.txt" not in fake.files and fake.files["renamed.txt"] == b"1"
    conn.rename("sub/b.txt", "sub/c.txt")
    assert fake.files["sub/c.txt"] == b"22"
    try:
        conn.rename("missing.txt", "x.txt")
        raise AssertionError("rename of missing file must raise")
    except Exception:
        pass
    try:
        conn.rename("", "x.txt")
        raise AssertionError("rename of root must raise ValueError")
    except ValueError:
        pass
    print("PASS FTPConnection.rename (file + subdir + failure)")


def test_engine_rename_remote_reports_via_callback():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.files["a.txt"] = b"1"
    fake.files["photos/old.jpg"] = b"2"
    fake.dirs.add("photos")
    conn = patch_connection(FTPConnection(device), fake)
    manager = fc.FTPConnectionManager([device])
    manager.connections[device.id] = conn
    engine, history = _engine(tmp, manager)
    ops = []
    engine.on_remote_operation = lambda *a: ops.append(a)
    # Absolute path (as the UI passes it) in a subdirectory.
    engine.rename_remote(device, REMOTE_ROOT + "photos/old.jpg", "new.jpg")
    deadline = time.time() + 5
    while len(ops) < 1 and time.time() < deadline:
        time.sleep(0.05)
    assert ops == [("rename", device.id, "photos/old.jpg", True, "")], ops
    assert fake.files["photos/new.jpg"] == b"2"
    assert "photos/old.jpg" not in fake.files
    # Validation raises synchronously, before any thread starts.
    for bad in ("", "a/b", "a\\b"):
        try:
            engine.rename_remote(device, "a.txt", bad)
            raise AssertionError(f"rename_remote must reject {bad!r}")
        except ValueError:
            pass
    # Rename failure is reported, not swallowed.
    engine.rename_remote(device, "missing.txt", "x.txt")
    deadline = time.time() + 5
    while len(ops) < 2 and time.time() < deadline:
        time.sleep(0.05)
    assert ops[1][:4] == ("rename", device.id, "missing.txt", False)
    assert ops[1][4], "failure must carry the server error text"
    engine.shutdown()
    history.close()
    print("PASS engine.rename_remote (callback + validation + failure)")


# ---------------------------------------------------------------- pause/resume
def _run_engine_with_fake(tmp, fake, device, tasks):
    """Run an engine against a fake FTP with connect patched for the
    whole test (reconnects after cancel/pause must hit the fake)."""
    manager = fc.FTPConnectionManager([device])
    manager.connections[device.id] = patch_connection(FTPConnection(device), fake)
    engine, history = _engine(tmp, manager)
    finished = []
    engine.on_task_finished = lambda task: finished.append(task)
    return engine, history, finished


def test_pause_resume_queued_task():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = SlowFake()
    fake.chunk_delay = 0.15
    data = b"D" * (2 * 1024 * 1024)
    fake.files["slow.bin"] = data
    fake.files["q.bin"] = b"Q" * 1000
    orig_blocksize = fc.BUFFER_SIZE
    fc.BUFFER_SIZE = 64 * 1024
    try:
        with patch.object(FTPConnection, "connect", _fake_connect(fake)):
            engine, history, finished = _run_engine_with_fake(tmp, fake, device, None)
            engine.apply_runtime(1, 120)
            t1 = TransferTask(task_id="t1", direction="download",
                              device_id=device.id, device_name="d",
                              local_path=str(tmp / "slow.bin"),
                              remote_path=REMOTE_ROOT + "slow.bin",
                              size=len(data))
            t2 = TransferTask(task_id="t2", direction="download",
                              device_id=device.id, device_name="d",
                              local_path=str(tmp / "q.bin"),
                              remote_path=REMOTE_ROOT + "q.bin", size=1000)
            engine.enqueue(t1)
            deadline = time.time() + 5
            while engine.tasks["t1"].status != "传输中" and time.time() < deadline:
                time.sleep(0.05)
            assert engine.tasks["t1"].status == "传输中"
            engine.enqueue(t2)
            assert engine.pause_task("t2") is True
            assert engine.tasks["t2"].status == "已暂停"
            assert engine.tasks["t2"].paused is True
            time.sleep(0.6)
            assert not [t for t in finished if t.task_id == "t2"], \
                "paused queued task must not run"
            assert engine.resume_task("t2") is True
            assert engine.tasks["t2"].status == "等待"
            deadline = time.time() + 15
            while len(finished) < 2 and time.time() < deadline:
                time.sleep(0.05)
            assert len(finished) == 2, [(t.task_id, t.status) for t in finished]
            by_id = {t.task_id: t for t in finished}
            assert by_id["t1"].status == "完成" and by_id["t2"].status == "完成"
            assert (tmp / "q.bin").read_bytes() == b"Q" * 1000
            assert (tmp / "slow.bin").read_bytes() == data
            engine.shutdown()
            history.close()
    finally:
        fc.BUFFER_SIZE = orig_blocksize
    print("PASS pause/resume queued task (no run while paused, completes after resume)")


def test_pause_resume_running_download_keeps_offset():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = SlowFake()
    fake.chunk_delay = 0.15
    data = bytes(range(256)) * 8192  # 2 MiB
    fake.files["big.bin"] = data
    orig_blocksize = fc.BUFFER_SIZE
    fc.BUFFER_SIZE = 64 * 1024
    try:
        with patch.object(FTPConnection, "connect", _fake_connect(fake)):
            engine, history, finished = _run_engine_with_fake(tmp, fake, device, None)
            local = tmp / "big.bin"
            task = TransferTask(task_id="t1", direction="download",
                                device_id=device.id, device_name="d",
                                local_path=str(local),
                                remote_path=REMOTE_ROOT + "big.bin",
                                size=len(data))
            engine.enqueue(task)
            deadline = time.time() + 5
            while engine.tasks["t1"].transferred <= 0 and time.time() < deadline:
                time.sleep(0.05)
            assert engine.tasks["t1"].transferred > 0
            assert engine.pause_task("t1") is True
            deadline = time.time() + 5
            while engine.tasks["t1"].status != "已暂停" and time.time() < deadline:
                time.sleep(0.05)
            assert engine.tasks["t1"].status == "已暂停", engine.tasks["t1"].status
            assert engine.tasks["t1"].error == "", "pause must not record an error"
            offset = engine.tasks["t1"].transferred
            assert offset > 0, "transferred must be kept as the resume offset"
            temp = local.parent / (local.name + "." + uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"{device.id}|big.bin|{local}").hex[:8] + ".uploading")
            assert temp.exists(), "temp file must survive a pause"
            assert temp.stat().st_size == offset, \
                (temp.stat().st_size, offset)
            assert engine.resume_task("t1") is True
            deadline = time.time() + 15
            while len(finished) < 2 and time.time() < deadline:
                time.sleep(0.05)
            done = [t for t in finished if t.task_id == "t1"
                    and t.status == "完成"]
            assert done, [(t.task_id, t.status) for t in finished]
            assert local.read_bytes() == data
            assert not temp.exists()
            engine.shutdown()
            history.close()
    finally:
        fc.BUFFER_SIZE = orig_blocksize
    print("PASS pause/resume running download (offset preserved, completes)")


def test_pause_all_resume_all():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = SlowFake()
    fake.chunk_delay = 0.15
    fake.files["s.bin"] = b"S" * (2 * 1024 * 1024)
    fake.files["a.bin"] = b"A" * 500
    fake.files["b.bin"] = b"B" * 500
    orig_blocksize = fc.BUFFER_SIZE
    fc.BUFFER_SIZE = 64 * 1024
    try:
        with patch.object(FTPConnection, "connect", _fake_connect(fake)):
            engine, history, finished = _run_engine_with_fake(tmp, fake, device, None)
            for tid, name, size in (("t1", "s.bin", 2 * 1024 * 1024),
                                    ("t2", "a.bin", 500), ("t3", "b.bin", 500)):
                engine.enqueue(TransferTask(
                    task_id=tid, direction="download", device_id=device.id,
                    device_name="d", local_path=str(tmp / name),
                    remote_path=REMOTE_ROOT + name, size=size))
            deadline = time.time() + 5
            while engine.tasks["t1"].status != "传输中" and time.time() < deadline:
                time.sleep(0.05)
            assert engine.pause_all() == 3
            # The running task flips to "已暂停" once its worker thread
            # processes the abort; the queued ones flip synchronously.
            deadline = time.time() + 5
            while not all(engine.tasks[t].status == "已暂停"
                          for t in ("t1", "t2", "t3")) \
                    and time.time() < deadline:
                time.sleep(0.05)
            assert all(engine.tasks[t].status == "已暂停"
                       for t in ("t1", "t2", "t3")), \
                {t: engine.tasks[t].status for t in ("t1", "t2", "t3")}
            time.sleep(0.5)
            # Pausing a running task does report it as finished (status
            # "已暂停" — that is how the UI learns), but nothing may
            # COMPLETE while all are paused.
            assert not [t for t in finished if t.status == "完成"], \
                [(t.task_id, t.status) for t in finished]
            assert engine.resume_all() == 3
            deadline = time.time() + 15
            while len([t for t in finished if t.status == "完成"]) < 3 \
                    and time.time() < deadline:
                time.sleep(0.05)
            assert len([t for t in finished if t.status == "完成"]) == 3, \
                [(t.task_id, t.status) for t in finished]
            assert (tmp / "s.bin").read_bytes() == b"S" * (2 * 1024 * 1024)
            engine.shutdown()
            history.close()
    finally:
        fc.BUFFER_SIZE = orig_blocksize
    print("PASS pause_all / resume_all")


def test_pause_finished_or_unknown_returns_false():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    engine, history = _engine(tmp, FTPConnectionManager([device]))
    assert engine.pause_task("nope") is False
    assert engine.resume_task("nope") is False
    task = TransferTask(task_id="t1", direction="upload", device_id=device.id,
                        device_name="d", local_path="/x", remote_path="/y",
                        size=1, status="完成")
    engine.tasks["t1"] = task
    assert engine.pause_task("t1") is False
    assert engine.resume_task("t1") is False
    engine.shutdown()
    history.close()
    print("PASS pause/resume return False for finished/unknown tasks")


# ---------------------------------------------------------------- upload resume
def test_upload_resume_appends_to_temp():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    data = bytes(range(256)) * 4  # 1024 bytes
    src = tmp / "up.bin"
    src.write_bytes(data)
    conn = patch_connection(FTPConnection(device), fake)
    temp_name = _upload_temp_name(device, "up.bin", str(src))
    fake.files[temp_name] = data[:400]  # previous attempt got 400 bytes in
    progress = []
    final = conn.upload(src, lambda d, t: progress.append((d, t)),
                        resume_from=400)
    assert final == "up.bin"
    assert fake.files["up.bin"] == data
    assert temp_name not in fake.files, "temp must be renamed away"
    assert progress and progress[0][0] >= 400, progress[:3]
    assert progress[-1] == (1024, 1024)
    print("PASS upload resume_from appends to existing temp")


def test_upload_resume_mismatch_restarts_from_zero():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    data = b"Z" * 1000
    src = tmp / "up.bin"
    src.write_bytes(data)
    conn = patch_connection(FTPConnection(device), fake)
    temp_name = _upload_temp_name(device, "up.bin", str(src))
    fake.files[temp_name] = data[:300]  # stale temp: 300 != resume_from 400
    final = conn.upload(src, lambda d, t: None, resume_from=400)
    assert final == "up.bin" and fake.files["up.bin"] == data
    print("PASS upload resume mismatch deletes temp, restarts from zero")


def test_upload_resume_rest_rejected_restarts_from_zero():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_fail_rest = True  # server rejects REST
    data = b"Y" * 1000
    src = tmp / "up.bin"
    src.write_bytes(data)
    conn = patch_connection(FTPConnection(device), fake)
    temp_name = _upload_temp_name(device, "up.bin", str(src))
    fake.files[temp_name] = data[:400]
    final = conn.upload(src, lambda d, t: None, resume_from=400)
    assert final == "up.bin" and fake.files["up.bin"] == data
    print("PASS upload REST rejected: restarts from zero and completes")


def test_pause_resume_running_upload_keeps_offset():
    tmp = Path(tempfile.mkdtemp())
    device = _device()
    fake = FakeFTP()
    fake.stor_chunk_delay = 0.05
    data = bytes(range(256)) * 20000  # 5 MiB
    src = tmp / "big.bin"
    src.write_bytes(data)
    orig_blocksize = fc.BUFFER_SIZE
    fc.BUFFER_SIZE = 64 * 1024
    try:
        with patch.object(FTPConnection, "connect", _fake_connect(fake)):
            manager = fc.FTPConnectionManager([device])
            manager.connections[device.id] = patch_connection(
                FTPConnection(device), fake)
            engine, history = _engine(tmp, manager)
            finished = []
            engine.on_task_finished = lambda task: finished.append(task)
            item = LocalFileItem(id="i1", path=str(src), size=len(data))
            engine.enqueue_uploads([item], [device])
            task_id = item.task_ids[0]
            deadline = time.time() + 5
            while engine.tasks[task_id].transferred <= 0 and time.time() < deadline:
                time.sleep(0.05)
            assert engine.tasks[task_id].transferred > 0
            assert engine.pause_task(task_id) is True
            deadline = time.time() + 5
            while engine.tasks[task_id].status != "已暂停" and time.time() < deadline:
                time.sleep(0.05)
            assert engine.tasks[task_id].status == "已暂停"
            offset = engine.tasks[task_id].transferred
            assert offset > 0
            temp_name = _upload_temp_name(device, "big.bin", str(src),
                                          task_id=task_id)
            assert temp_name in fake.files, "server temp must survive a pause"
            assert len(fake.files[temp_name]) == offset, \
                (len(fake.files[temp_name]), offset)
            assert engine.resume_task(task_id) is True
            deadline = time.time() + 20
            while not [t for t in finished if t.status == "完成"] \
                    and time.time() < deadline:
                time.sleep(0.05)
            done = [t for t in finished if t.status == "完成"]
            assert done, [(t.task_id, t.status) for t in finished]
            assert fake.files["big.bin"] == data
            engine.shutdown()
            history.close()
    finally:
        fc.BUFFER_SIZE = orig_blocksize
    print("PASS pause/resume running upload (server temp kept, completes)")


# ---------------------------------------------------------------- last remote dir
def test_device_last_remote_dir_roundtrip():
    tmp = Path(tempfile.mkdtemp())
    path = tmp / "devices.json"
    cfg = ConfigManager(path)
    device = Device("device_001", "10", prefix="192.168.101.",
                    last_remote_dir="/storage/emulated/0/windows_ftp/照片")
    cfg.save([device])
    cfg2 = ConfigManager(path)
    loaded = cfg2.load()
    assert len(loaded) == 1
    assert loaded[0].last_remote_dir == "/storage/emulated/0/windows_ftp/照片"
    assert cfg2.load_warning == ""
    # Root value round-trips too ("" means root).
    device.last_remote_dir = ""
    cfg.save([device])
    assert ConfigManager(path).load()[0].last_remote_dir == ""
    print("PASS Device.last_remote_dir round-trips through ConfigManager")


def test_device_last_remote_dir_invalid_is_reset_with_warning():
    tmp = Path(tempfile.mkdtemp())
    path = tmp / "devices.json"
    raw = {
        "version": 2,
        "settings": {},
        "devices": [
            {"id": "d1", "host_suffix": "10", "name": "", "prefix": "192.168.101.",
             "port": 2121, "enabled": True, "last_remote_dir": "照片"},
            {"id": "d2", "host_suffix": "11", "name": "", "prefix": "192.168.101.",
             "port": 2121, "enabled": True, "last_remote_dir": 123},
        ],
    }
    path.write_text(json.dumps(raw), encoding="utf-8")
    cfg = ConfigManager(path)
    loaded = cfg.load()
    assert len(loaded) == 2
    assert all(d.last_remote_dir == "" for d in loaded)
    assert cfg.load_warning, "invalid last_remote_dir must produce a warning"
    # Direct construction is also defensive.
    assert Device("d", "10", prefix="192.168.101.",
                  last_remote_dir="relative/path").last_remote_dir == ""
    print("PASS invalid last_remote_dir resets to '' with load_warning")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc!r}")
            import traceback
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} v4 core tests passed")
    raise SystemExit(1 if failed else 0)
