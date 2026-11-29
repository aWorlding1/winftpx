# -*- coding: utf-8 -*-
"""Core regression tests. Run:  python -m pytest tests/ -q   (or python tests/test_core.py)"""
import inspect
import json
import math
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from winftpx.config import ConfigManager
from winftpx.ftp_client import _parse_list_line
from winftpx.history import HistoryManager, validate_history_record
from winftpx.models import Device, LocalFileItem
from winftpx.utils import (
    compact_error, display_error, format_eta, format_size, full_error_text,
    normalise_path_key,
)


def test_format_size_never_raises():
    assert format_size(None) == "--"
    assert format_size("x") == "--"
    assert format_size(-5) == "0.0 B"
    assert format_size(1536) == "1.5 KB"


def test_full_error_is_kept_not_truncated():
    # v1 stored only compact_error() (220 chars) — the rest of
    # "can only concatenate…" was lost forever.
    long = "can only concatenate str (not \"tuple\") to str; " + "x" * 500
    exc = TypeError(long)
    assert len(full_error_text(exc)) > 500
    assert len(compact_error(exc)) <= 221
    cell = display_error("", full_error_text(exc))
    assert "双击查看完整错误" in cell
    assert len(full_error_text(exc)) == len(long)


def test_device_host_without_global_manager():
    d = Device("d1", "10", prefix="192.168.101.")
    assert d.host == "192.168.101.10"
    assert d.address == "192.168.101.10:2121"


def test_config_migrates_v1_prefix_index():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        data = {"settings": {"prefix_presets": ["192.168.101.", "192.168.253."]},
                "devices": [{"id": "device_001", "host_suffix": "10",
                             "name": "", "prefix_index": 1, "port": 2121, "enabled": True}]}
        (tmp / "devices.json").write_text(json.dumps(data), encoding="utf-8")
        devices = ConfigManager(tmp / "devices.json").load()
        assert devices[0].prefix == "192.168.253."
        assert devices[0].host == "192.168.253.10"


def test_config_corrupt_file_recovers_instead_of_crashing():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "devices.json").write_text("{not json", encoding="utf-8")
        mgr = ConfigManager(tmp / "devices.json")
        devices = mgr.load()  # must not raise
        assert len(devices) == 2
        assert mgr.load_warning
        assert list(tmp.glob("devices.corrupt.*.json"))


def test_config_save_preserves_unknown_settings():
    # Audit #11: save() used to rebuild a hardcoded settings dict and
    # drop last_dir (and any future keys) on every save.
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        data = {"settings": {"prefix_presets": ["192.168.101."],
                             "last_dir": "C:/Users/x/Downloads",
                             "window_geometry": "1360x880+10+10",
                             "some_future_key": {"a": 1}},
                "devices": [{"id": "device_001", "host_suffix": "10",
                             "name": "", "prefix": "192.168.101.",
                             "port": 2121, "enabled": True}]}
        (tmp / "devices.json").write_text(json.dumps(data), encoding="utf-8")
        mgr = ConfigManager(tmp / "devices.json")
        devices = mgr.load()
        mgr.save(devices)
        saved = json.loads((tmp / "devices.json").read_text(encoding="utf-8"))
        assert saved["settings"]["last_dir"] == "C:/Users/x/Downloads"
        assert saved["settings"]["window_geometry"] == "1360x880+10+10"
        assert saved["settings"]["some_future_key"] == {"a": 1}
        assert saved["settings"]["conflict_policy"] == "rename"


def test_config_load_wrong_types_do_not_raise():
    # Audit #12: well-formed JSON with wrong types (list top level,
    # string settings, string presets) used to raise.
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "devices.json").write_text("[1, 2, 3]", encoding="utf-8")
        mgr = ConfigManager(tmp / "devices.json")
        assert len(mgr.load()) == 2
        assert mgr.load_warning

        (tmp / "devices.json").write_text(
            json.dumps({"settings": "not-a-dict", "devices": "nope"}),
            encoding="utf-8")
        mgr = ConfigManager(tmp / "devices.json")
        assert len(mgr.load()) == 2

        (tmp / "devices.json").write_text(
            json.dumps({"settings": {"prefix_presets": "192.168.1."},
                        "devices": []}),
            encoding="utf-8")
        mgr = ConfigManager(tmp / "devices.json")
        mgr.load()
        # A presets *string* used to become a list of single chars.
        assert mgr.current_prefix_presets == ["192.168.1."]


def test_config_invalid_device_is_skipped_not_fatal():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        data = {"settings": {},
                "devices": [
                    {"id": "good", "host_suffix": "10", "prefix": "192.168.101.",
                     "port": 2121, "enabled": True},
                    {"id": "bad-suffix", "host_suffix": "999", "prefix": "192.168.101.",
                     "port": 2121, "enabled": True},
                    {"id": "bad-port", "host_suffix": "11", "prefix": "192.168.101.",
                     "port": 99999, "enabled": True},
                    "not-a-dict",
                ]}
        (tmp / "devices.json").write_text(json.dumps(data), encoding="utf-8")
        mgr = ConfigManager(tmp / "devices.json")
        devices = mgr.load()
        assert [d.id for d in devices] == ["good"]
        assert "跳过" in mgr.load_warning


def test_device_prefix_without_dot_is_fixed():
    # Audit #16: "192.168.101" + "10" used to build "192.168.10110".
    d = Device("d1", "10", prefix="192.168.101")
    assert d.host == "192.168.101.10"
    try:
        Device("d2", "999", prefix="192.168.101.")
        raise AssertionError("bad suffix must raise")
    except ValueError:
        pass


def test_conflict_policy_validation():
    mgr = ConfigManager(Path(tempfile.mkdtemp()) / "devices.json")
    assert mgr.set_conflict_policy("overwrite") == "overwrite"
    assert mgr.set_conflict_policy("bogus") == "rename"
    assert mgr.set_conflict_policy("SKIP") == "skip"


def test_list_line_parsing():
    f = _parse_list_line("-rw-r--r-- 1 u g 123 Jan 1 12:00 photo.jpg")
    assert f and f.name == "photo.jpg" and f.size == 123 and not f.is_dir
    d = _parse_list_line("drwxr-xr-x 2 u g 4096 Jan 1 12:00 sub")
    assert d and d.is_dir


def test_windows_duplicate_detection_is_case_insensitive():
    assert normalise_path_key(r"C:\A\Photo.JPG") == normalise_path_key(r"c:\a\photo.jpg")


def test_format_eta_nan_inf():
    # Audit #22: format_eta(nan) used to raise.
    assert format_eta(float("nan")) == "--"
    assert format_eta(float("inf")) == "--"
    assert format_eta(-5) == "--"
    assert format_eta(90) == "1分30秒"


def test_compact_error_truncates_all_branches():
    # Audit #22: error_perm / error_temp branches were untruncated.
    import ftplib
    long = "x" * 500
    assert len(compact_error(ftplib.error_perm(long))) <= 221
    assert len(compact_error(ftplib.error_temp(long))) <= 221
    assert len(compact_error(ValueError(long))) <= 221


def test_full_error_text_walks_cause_chain():
    # Audit #15: the original error behind a wrapper must survive.
    try:
        try:
            raise IOError("socket closed by peer")
        except IOError as exc:
            raise RuntimeError("upload failed") from exc
    except RuntimeError as exc:
        text = full_error_text(exc)
    assert "upload failed" in text
    assert "socket closed by peer" in text


def test_history_schema_drift_skips_bad_records():
    # Audit #13: one drifted record used to wipe the whole history.
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        good = {"timestamp": 1700000000.0, "direction": "upload",
                "device_id": "d1", "device_name": "dev", "file_name": "a.txt",
                "size": 10, "status": "完成", "error": ""}
        bad_direction = dict(good, direction="sideways")
        bad_types = dict(good, timestamp="not-a-time")
        data = {"records": [good, bad_direction, bad_types, "not-a-dict",
                            dict(good, file_name="b.txt", extra_key="kept-out")]}
        (tmp / "h.json").write_text(json.dumps(data), encoding="utf-8")
        mgr = HistoryManager(tmp / "h.json")
        assert mgr.wait_loaded(5)
        records = mgr.get_all_records()
        assert sorted(r.file_name for r in records) == ["a.txt", "b.txt"]
        mgr.close()


def test_history_load_failure_raises_instead_of_silent_empty():
    # Audit #14: get_*() must not return [] silently after a failed load.
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        mgr = HistoryManager(tmp)  # a directory, not a file -> load fails
        try:
            mgr.get_all_records()
            raise AssertionError("expected RuntimeError")
        except RuntimeError:
            pass
        mgr.close()


def test_history_flush_delay_and_add_after_close():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        mgr = HistoryManager(tmp / "h.json", flush_delay_seconds=0.05)
        mgr.set_flush_delay(0.05)
        mgr.wait_loaded(5)
        from winftpx.models import HistoryRecord
        mgr.add_record(HistoryRecord(timestamp=1700000000.0, direction="upload",
                                     device_id="d1", device_name="dev",
                                     file_name="a.txt", size=1, status="完成"))
        deadline = time.time() + 5
        while time.time() < deadline:
            if (tmp / "h.json").exists():
                break
            time.sleep(0.05)
        assert (tmp / "h.json").exists()
        mgr.close()
        # Audit #7: a record added after close() must still be saved.
        mgr.add_record(HistoryRecord(timestamp=1700000001.0, direction="download",
                                     device_id="d1", device_name="dev",
                                     file_name="b.txt", size=2, status="完成"))
        saved = json.loads((tmp / "h.json").read_text(encoding="utf-8"))
        assert sorted(r["file_name"] for r in saved["records"]) == ["a.txt", "b.txt"]


if __name__ == "__main__":
    # Audit note: the old runner swallowed TypeError from test
    # functions (masking real failures) and leaked mkdtemp dirs.
    # This runner inspects each signature and reports failures.
    failed = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            params = inspect.signature(fn).parameters
            fn(**{k: None for k in params}) if params else fn()
        except Exception as exc:
            failed += 1
            print(f"FAIL {name}: {exc!r}")
        else:
            print("PASS", name)
    print("core tests failed:", failed)
    raise SystemExit(1 if failed else 0)
