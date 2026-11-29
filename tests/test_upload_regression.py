# -*- coding: utf-8 -*-
"""Regression test for the v1 upload bug, against a fake FTP server.

v1:  FTPConnection.upload returned (True, final_name)
     caller did:  final_name = conn.upload(...)
                  task.remote_path = REMOTE_ROOT + final_name
     -> TypeError: can only concatenate str (not "tuple") to str
     -> EVERY upload failed, error shown clipped in the UI.

v2:  upload() returns a plain str; the engine asserts isinstance(str).
     This test runs the real TransferEngine against a fake FTP object
     and proves an upload completes and the remote name is a str.
"""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_ftp import FakeFTP, patch_connection
from winftpx.config import REMOTE_ROOT
from winftpx.ftp_client import FTPConnection
from winftpx.history import HistoryManager
from winftpx.models import Device, LocalFileItem
from winftpx.transfer import TransferEngine


def test_upload_returns_str_and_engine_completes():
    tmp = Path(tempfile.mkdtemp())
    src = tmp / "hello.txt"
    src.write_bytes(b"hello world " * 100)
    device = Device("device_001", "10", prefix="192.168.101.")
    fake = FakeFTP()
    conn = patch_connection(FTPConnection(device), fake)

    # 1) direct API: must be a str, not a tuple
    final = conn.upload(src, lambda done, total: None)
    assert isinstance(final, str), f"upload() returned {type(final)}: {final!r}"
    assert final == "hello.txt"
    assert fake.files["hello.txt"] == src.read_bytes()

    # 2) full engine path: enqueue -> worker -> finished, status 完成
    import winftpx.ftp_client as fc
    manager = fc.FTPConnectionManager([device])
    manager.connections[device.id] = conn  # reuse the fake-backed connection
    history = HistoryManager(tmp / "history.json")
    engine = TransferEngine(manager, history, post_to_ui=lambda fn: fn())
    finished = []
    engine.on_task_finished = lambda task: finished.append(task)
    item = LocalFileItem(id="item1", path=str(src), size=src.stat().st_size)
    total = engine.enqueue_uploads([item], [device])
    assert total == 1
    deadline = time.time() + 10
    while not finished and time.time() < deadline:
        time.sleep(0.05)
    assert finished, "engine never finished the task"
    task = finished[0]
    assert task.status == "完成", f"status={task.status} error={task.error}"
    assert isinstance(task.remote_path, str)
    # The direct upload above already created hello.txt, so the engine
    # correctly auto-renamed to hello (1).txt instead of overwriting.
    assert task.remote_path == REMOTE_ROOT + "hello (1).txt", task.remote_path
    assert fake.files["hello (1).txt"] == src.read_bytes()
    engine.shutdown()
    history.close()
    print("PASS upload regression: final_name is str, engine completes,",
          task.remote_path)


def test_upload_subdirectory_creates_dirs():
    tmp = Path(tempfile.mkdtemp())
    src = tmp / "a.jpg"
    src.write_bytes(b"data" * 10)
    device = Device("device_001", "10", prefix="192.168.101.")
    fake = FakeFTP()
    conn = patch_connection(FTPConnection(device), fake)
    final = conn.upload(src, lambda d, t: None, remote_name="照片/2026/a.jpg")
    assert final == "照片/2026/a.jpg", final
    assert fake.files["照片/2026/a.jpg"] == src.read_bytes()
    assert "照片/2026" in fake.dirs
    print("PASS upload subdirectory")


def test_upload_rename_collision_does_not_overwrite():
    # Audit #1: a same-size foreign file must not be silently replaced.
    tmp = Path(tempfile.mkdtemp())
    src = tmp / "same.txt"
    src.write_bytes(b"NEW-CONTENT!")  # 12 bytes
    device = Device("device_001", "10", prefix="192.168.101.")
    fake = FakeFTP()
    fake.files["same.txt"] = b"OLD-CONTENT!"  # also 12 bytes, different content
    conn = patch_connection(FTPConnection(device), fake)
    final = conn.upload(src, lambda d, t: None)
    assert final == "same (1).txt", final
    assert fake.files["same.txt"] == b"OLD-CONTENT!"  # untouched
    assert fake.files["same (1).txt"] == b"NEW-CONTENT!"
    print("PASS upload rename collision")


if __name__ == "__main__":
    test_upload_returns_str_and_engine_completes()
    test_upload_subdirectory_creates_dirs()
    test_upload_rename_collision_does_not_overwrite()
