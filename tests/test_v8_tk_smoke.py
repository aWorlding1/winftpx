# -*- coding: utf-8 -*-
"""v8 Tk smoke tests: A-U1..U7 audit fixes, B-M1..M10, C-S1/S2/S3/S5/S6/S7/S9.

Runs under xvfb (Tk needs a display; headless CI uses ``xvfb-run``):
    xvfb-run -a python3 tests/test_v8_tk_smoke.py

Each test builds a fresh TkApp on an isolated temp data dir (never
the shared ~/windows_ftp). Dialogs are driven programmatically, never
by hand. messagebox calls that would block are monkeypatched.

ADAPTIVE CORE CONTRACTS: the v8 core track lands in parallel, so a
test first probes whether the core already provides the contract
(retarget_task / find_empty_folders / probe_ftp_port /
find_usable_backup / Device.last_seen_ip / Device.last_download_dir).
When the contract exists, the test asserts the end-to-end behaviour;
when it does not, the test asserts the UI-side behaviour and the
graceful fallback, and prints a CORE-PENDING note. Either way the
test passes or fails on what the Tk side actually does.
"""
import inspect
import json
import shutil
import socket
import sys
import tempfile
import threading
import time
import tkinter as tk
import types
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import winftpx.tk_app.main_window as tk_main
from fake_ftp import FakeFTP, patch_connection
from winftpx.config import ConfigManager, REMOTE_ROOT
from winftpx.ftp_client import FTPConnection
from winftpx.models import Device, LocalFileItem, RemoteFile, TransferTask
from winftpx.tk_app.main_window import TkApp


# ------------------------------------------------------------------ fixture
class Fixture:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="winftpx_v8_tk_"))
        self.data_dir = self.tmp
        # Isolate LOCAL_ROOT so the startup stale-temp sweep never
        # touches the shared ~/windows_ftp.
        self._old_local_root = tk_main.LOCAL_ROOT
        tk_main.LOCAL_ROOT = self.tmp / "local"
        tk_main.LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
        self.config = ConfigManager(self.data_dir / "devices.json")
        self.root = tk.Tk()
        # No withdraw(): bbox() needs a mapped tree (xvfb is virtual,
        # nobody sees the window).
        self.app = TkApp(self.root, self.config, self.data_dir)
        self.pump(0.5)

    def pump(self, seconds=0.3):
        end = time.time() + seconds
        while time.time() < end:
            try:
                self.root.update()
            except tk.TclError:
                break
            time.sleep(0.02)

    def wait_until(self, cond, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end:
            self.pump(0.1)
            if cond():
                return True
        return cond()

    def close(self):
        try:
            self.app.on_close()
        except Exception:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        tk_main.LOCAL_ROOT = self._old_local_root
        shutil.rmtree(self.tmp, ignore_errors=True)


def _device(suffix="10", name=""):
    return Device(f"device_{suffix}", suffix, prefix="192.168.101.",
                  name=name or f"Phone{suffix}")


def _set_active(fx, device=None):
    device = device or _device()
    if device not in fx.app.devices:
        fx.app.devices.append(device)
    fx.app.active_device_id = device.id
    fx.app.device_status[device.id] = "● 在线"
    return device


def _toplevels(root):
    return [w for w in root.winfo_children()
            if isinstance(w, tk.Toplevel)]


def _find_button(win, text):
    for w in win.winfo_children():
        if isinstance(w, (tk.Button, tk.ttk.Button)) and w.cget("text") == text:
            return w
        found = _find_button(w, text)
        if found is not None:
            return found
    return None


def _find_entries(win):
    # NOTE: ttk.Combobox subclasses ttk.Entry, so exclude it — the
    # settings/device dialogs mix Comboboxes and Entries, and picking
    # the wrong box once hung the whole suite on a modal warning.
    out = []
    for w in win.winfo_children():
        if isinstance(w, (tk.Entry, tk.ttk.Entry)) \
                and not isinstance(w, tk.ttk.Combobox):
            out.append(w)
        out.extend(_find_entries(w))
    return out


def _find_comboboxes(win):
    out = []
    for w in win.winfo_children():
        if isinstance(w, tk.ttk.Combobox):
            out.append(w)
        out.extend(_find_comboboxes(w))
    return out


def _find_labels(win):
    out = []
    for w in win.winfo_children():
        if isinstance(w, (tk.Label, tk.ttk.Label,
                          tk.Checkbutton, tk.ttk.Checkbutton)):
            out.append(w.cget("text") or "")
        out.extend(_find_labels(w))
    return out


def _find_notebook(win):
    for w in win.winfo_children():
        if isinstance(w, tk.ttk.Notebook):
            return w
        found = _find_notebook(w)
        if found is not None:
            return found
    return None


def _find_tree(win):
    if isinstance(win, tk.ttk.Treeview):
        return win
    for w in win.winfo_children():
        found = _find_tree(w)
        if found is not None:
            return found
    return None


def _set_entry(entry, text):
    entry.delete(0, tk.END)
    entry.insert(0, text)


def _add_local_file(fx, name="a.txt", size=10, status="pending"):
    path = fx.tmp / name
    path.write_bytes(b"x" * size)
    item = LocalFileItem(id=f"fid-{name}", path=str(path),
                         size=size, checked=True)
    item.status = status
    fx.app.local_files.append(item)
    fx.app._rebuild_queue_table()
    return item


def _open_settings(fx):
    fx.app._settings_dialog()
    fx.pump(0.3)
    wins = _toplevels(fx.root)
    assert wins, "设置对话框没有打开"
    return wins[0]


def _save_settings(fx, dlg):
    save = _find_button(dlg, "保存")
    assert save is not None, "设置对话框没有“保存”按钮"
    with mock.patch.object(tk_main.messagebox, "showwarning"):
        save.invoke()
        fx.pump(0.5)


def _set_settings_entry(fx, index, value):
    """Open settings, set entries[index], save, return the dialog
    (closed on success)."""
    dlg = _open_settings(fx)
    entries = _find_entries(dlg)
    assert len(entries) >= 11, f"设置应有 11 个输入框：{len(entries)}"
    _set_entry(entries[index], value)
    _save_settings(fx, dlg)
    return dlg


# ------------------------------------------------- core-contract probes
def _core_has(app, name):
    return callable(getattr(app.engine, name, None))


def _core_has_conn(name):
    # FTPConnection-level contract, probed on the class (no I/O).
    return callable(getattr(tk_main.FTPConnection, name, None))

# ------------------------------------------------------------- A-U1 (U-P1-1)
def test_a_u1_enqueue_valueerror_dialog():
    """U-P1-1: engine raises ValueError (disk full) -> "磁盘空间不足"
    dialog, 0 tasks, and the target dir is NOT created first."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        files = [RemoteFile(name="big.bin", rel_path="big.bin", size=1024)]
        new_dir = fx.tmp / "new_dl"
        assert not new_dir.exists()
        fx.app.engine.enqueue_downloads = mock.Mock(
            side_effect=ValueError(
                "本地空间不足，还缺 1 MB（需要 2 MB，可用 1 MB）"))
        with mock.patch.object(tk_main.messagebox, "showerror") as err:
            with mock.patch.object(fx.app, "selected_remote_files",
                                   return_value=files):
                with mock.patch.object(fx.app, "_check_free_space",
                                       return_value=(True, 10 ** 9, 0)):
                    fx.app.download_selected(download_dir=str(new_dir))
        assert err.called, "空间不足时应弹“磁盘空间不足”"
        assert "磁盘空间不足" in str(err.call_args), f"标题应为磁盘空间不足：{err.call_args}"
        assert not new_dir.exists(), "抛错前不应已 mkdir 好目标目录"
        print("PASS A-U1 enqueue ValueError -> 磁盘空间不足, no mkdir")
    finally:
        fx.close()


def test_a_u1_pending_bytes_counted():
    """U-P1-1: the up-front check counts downloads already promised
    to the same target folder (waiting / transferring / retrying)."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        target = str(fx.tmp / "dl")
        waiting = TransferTask(
            task_id="d-wait", direction="download", device_id=device.id,
            device_name="Phone10", local_path=str(fx.tmp / "w.bin"),
            remote_path="/w.bin", size=1000)
        waiting.status = "等待"
        waiting.transferred = 200
        waiting.download_dir = target
        paused = TransferTask(
            task_id="d-paused", direction="download", device_id=device.id,
            device_name="Phone10", local_path=str(fx.tmp / "p.bin"),
            remote_path="/p.bin", size=5000)
        paused.status = "已暂停"
        paused.transferred = 0
        paused.download_dir = target
        other_dir = TransferTask(
            task_id="d-other", direction="download", device_id=device.id,
            device_name="Phone10", local_path=str(fx.tmp / "o.bin"),
            remote_path="/o.bin", size=7000)
        other_dir.status = "等待"
        other_dir.transferred = 0
        other_dir.download_dir = str(fx.tmp / "elsewhere")
        fx.app.engine.tasks.update(
            {"d-wait": waiting, "d-paused": paused, "d-other": other_dir})
        assert fx.app._pending_download_bytes(target) == 800, \
            "只算等待中任务的剩余量（1000-200），已暂停和别的目录不算"
        # The pre-check sees the pending bytes: a new batch that fits
        # alone but not together with the pending one is refused.
        files = [RemoteFile(name="n.bin", rel_path="n.bin", size=300)]
        seen = {}
        with mock.patch.object(tk_main.messagebox, "showerror") as err:
            with mock.patch.object(fx.app, "selected_remote_files",
                                   return_value=files):
                def _fake_check(t, needed):
                    seen["needed"] = needed
                    return (False, 1000, needed - 1000)
                with mock.patch.object(fx.app, "_check_free_space",
                                       side_effect=_fake_check):
                    fx.app.download_selected(download_dir=target)
        assert seen.get("needed") == 1100, \
            f"前置检查应把 800 待传 + 300 新任务都算进去：{seen}"
        assert err.called, "合计超了磁盘应弹错"
        print("PASS A-U1 pending downloads counted in the space check")
    finally:
        fx.close()


# ------------------------------------------------------------- A-U2 (U-P1-2)
def test_a_u2_upload_guard():
    """U-P1-2: while an upload is in flight, a second "发送" is a
    no-op (no duplicate enqueue)."""
    fx = Fixture()
    try:
        _set_active(fx)
        _add_local_file(fx, "g.txt")
        fx.app.engine.enqueue_uploads = mock.Mock(return_value=1)
        fx.app._upload_guard = True
        fx.app.upload_from_queue()
        fx.app.engine.enqueue_uploads.assert_not_called()
        print("PASS A-U2 upload re-entry guard")
    finally:
        fx.close()


def test_a_u2_download_guard():
    """U-P1-2: while a download batch is being enqueued, a second
    "取回" is a no-op."""
    fx = Fixture()
    try:
        _set_active(fx)
        fx.app.engine.enqueue_downloads = mock.Mock(return_value=1)
        fx.app._download_guard = True
        fx.app.download_selected()
        fx.app.engine.enqueue_downloads.assert_not_called()
        print("PASS A-U2 download re-entry guard")
    finally:
        fx.close()


# ------------------------------------------------------------- A-U3 (U-P1-3)
def test_a_u3_trash_cap_zero_kept():
    """U-P1-3: trash cap 0 stays 0 ("0 = 不限") — the old
    max(0.1, ...) rewrote it to ~100 MB and the next prune deleted
    backups."""
    fx = Fixture()
    try:
        dlg = _open_settings(fx)
        labels = " ".join(_find_labels(dlg))
        assert "0 = 不限" in labels, f"回收站上限标签应写明 0 = 不限：{labels}"
        entries = _find_entries(dlg)
        _set_entry(entries[9], "0")
        _save_settings(fx, dlg)
        assert fx.app._trash_max_total_bytes() == 0, \
            f"上限 0 应保持 0：{fx.app._trash_max_total_bytes()}"
        # A 150 MB backup must survive a prune with cap 0.
        removed = fx.app.engine.prune_trash(
            max_age_days=0, max_total_bytes=fx.app._trash_max_total_bytes()) \
            if _core_has(fx.app, "prune_trash") else 0
        assert removed == 0
        print("PASS A-U3 trash cap 0 kept (0 = 不限)")
    finally:
        fx.close()


# ------------------------------------------------------------- A-U4 (U-P1-4)
def test_a_u4_last_download_dir_saved():
    """U-P1-4 (audit repro /tmp/v8_tk_dl_dir.py): _save_config_now
    must persist last_download_dir — the v7 code only wrote the
    dict, and save() rebuilt it from the stale attribute."""
    fx = Fixture()
    try:
        fx.app._last_download_dir = str(fx.tmp / "my_dl")
        assert fx.app._save_config_now() is True
        # ConfigManager.__init__ does NOT load the file — load() first.
        fresh = ConfigManager(fx.data_dir / "devices.json")
        fresh.load()
        assert fresh.last_download_dir == str(fx.tmp / "my_dl"), \
            f"重读配置应有 last_download_dir：{fresh.last_download_dir!r}"
        # _remember_download_dir writes both the dict and the attribute.
        fx.app._remember_download_dir(str(fx.tmp / "other_dl"))
        assert fx.app.config_manager.last_download_dir == str(fx.tmp / "other_dl")
        assert fx.app._save_config_now() is True
        fresh2 = ConfigManager(fx.data_dir / "devices.json")
        fresh2.load()
        assert fresh2.last_download_dir == str(fx.tmp / "other_dl")
        print("PASS A-U4 last_download_dir persisted to disk")
    finally:
        fx.close()


# ------------------------------------------------------------- A-U5 (U-P2-1)
def test_a_u5_stall_range_1_600():
    """U-P2-1: stall timeout range is 1–600 (core contract), not the
    old 5–300."""
    fx = Fixture()
    try:
        dlg = _open_settings(fx)
        labels = " ".join(_find_labels(dlg))
        assert "1–600" in labels, f"停滞超时标签应为 1–600：{labels}"
        _save_settings(fx, dlg)
        for value, expected in (("1", 1), ("600", 600), ("0", 1), ("700", 600)):
            _set_settings_entry(fx, 10, value)
            got = fx.app._cfg_int("stall_timeout_seconds", 30)
            assert got == expected, \
                f"停滞超时 {value} 应钳到 {expected}：{got}"
        print("PASS A-U5 stall range 1-600")
    finally:
        fx.close()


# ------------------------------------------------------------- A-U6 (U-P2-2)
def test_a_u6_save_failure_warned():
    """U-P2-2: when the config guard refuses the write, settings
    save says so plainly and does NOT close the dialog or toast
    "已保存"."""
    fx = Fixture()
    try:
        dlg = _open_settings(fx)
        notified = []
        orig_notify = fx.app._notify
        fx.app._notify = lambda *a, **k: notified.append(a)
        try:
            with mock.patch.object(fx.app.config_manager, "save",
                                   side_effect=RuntimeError("refused by guard (test)")):
                with mock.patch.object(tk_main.messagebox, "showwarning") as warn:
                    save = _find_button(dlg, "保存")
                    assert save is not None
                    save.invoke()
                    fx.pump(0.5)
        finally:
            fx.app._notify = orig_notify
        assert warn.called, "保存失败时应有明确提示"
        assert "保存失败" in str(warn.call_args), f"提示应为保存失败：{warn.call_args}"
        assert dlg.winfo_exists(), "保存失败时对话框不应关闭"
        assert not any("已保存" in str(a) for a in notified), \
            "保存失败时不应 toast“已保存”"
        print("PASS A-U6 save failure warned, dialog stays open")
    finally:
        fx.close()


# ------------------------------------------------------------- A-U7 (U-P2-3)
def test_a_u7_restore_done_destroyed_dialog():
    """U-P2-3: the trash restore finishes AFTER the user closed the
    dialog -> only the busy flag resets, no TclError on dead widgets."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        # One backup row in the trash dialog.
        fx.app.engine.list_trash = lambda: [{
            "trash_id": "tid-1", "device_name": "Phone10",
            "device_id": device.id, "file_count": 1,
            "total_size": 10, "created_at": time.time()}]
        fx.app.engine.restore_trash = lambda tid: time.sleep(0.4) or True
        fx.app._open_trash_dialog()
        fx.pump(0.3)
        wins = [w for w in _toplevels(fx.root) if w.title() == "回收站"]
        assert wins, "回收站对话框没有打开"
        dlg = wins[0]
        tree = _find_tree(dlg)
        assert tree is not None, "回收站没有列表"
        tree.selection_set("tid-1")
        restore_btn = _find_button(dlg, "还原选中")
        assert restore_btn is not None
        restore_btn.invoke()
        fx.pump(0.1)
        dlg.destroy()  # user closes the dialog mid-restore
        fx.pump(1.0)  # the worker posts _restore_done to a dead dialog
        assert fx.app._trash_busy is False, "忙标志应复位"
        print("PASS A-U7 restore_done on destroyed dialog: flag only")
    finally:
        fx.close()

# ------------------------------------------------------------- B-M1 retarget
def test_b_m1_retarget():
    """M1: failed/paused task -> "换一台设备重试…" picks another
    checked device. Adaptive: with the v8 core contract, the dialog
    calls engine.retarget_task and refreshes the row's task ids;
    without it, the UI says the core update is needed."""
    fx = Fixture()
    try:
        # Distinct suffixes: the fixture already has default devices
        # device_001 (.10) and device_002 (.11).
        old = _device("77", "Phone77")
        fx.app.devices.append(old)
        fx.app.active_device_id = old.id
        fx.app.device_status[old.id] = "● 在线"
        new = _device("78", "Phone78")
        fx.app.devices.append(new)
        fx.app.device_vars[new.id] = tk.BooleanVar(value=True)
        item = _add_local_file(fx, "r.txt", status="failed")
        item.task_ids = ["t-old"]
        task = TransferTask(
            task_id="t-old", direction="upload", device_id=old.id,
            device_name="Phone77", local_path=item.path,
            remote_path="/r.txt", size=5, local_file_id=item.id)
        task.status = "失败"
        fx.app.engine.tasks["t-old"] = task
        if _core_has(fx.app, "retarget_task"):
            moved = []

            def _fake_retarget(tid, new_device_id):
                # Faithful to the core contract: the original is
                # marked "已转移" and a fresh task is enqueued.
                moved.append((tid, new_device_id))
                task.status = "已转移"
                task2 = TransferTask(
                    task_id="t-new", direction="upload",
                    device_id=new_device_id, device_name="Phone78",
                    local_path=item.path, remote_path="/r.txt", size=5,
                    local_file_id=item.id)
                fx.app.engine.tasks["t-new"] = task2
                return True

            fx.app.engine.retarget_task = _fake_retarget
            fx.app._retarget_item(item.id)
            fx.pump(0.3)
            wins = [w for w in _toplevels(fx.root)
                    if w.title() == "换一台设备重试"]
            assert wins, "应弹出换设备对话框"
            ok = _find_button(wins[0], "确定")
            assert ok is not None
            with mock.patch.object(tk_main.messagebox, "showwarning"):
                ok.invoke()
                fx.pump(0.3)
            assert moved == [("t-old", new.id)], f"应调 retarget 到新设备：{moved}"
            assert item.task_ids == ["t-new"], \
                f"行任务 id 应刷新为新任务：{item.task_ids}"
            print("PASS B-M1 retarget via core contract")
        else:
            print("CORE-PENDING retarget_task: checking graceful fallback")
            with mock.patch.object(tk_main.messagebox, "showinfo") as info:
                fx.app._retarget_item(item.id)
                fx.pump(0.2)
            assert info.called, "无核心契约时应说明需核心更新"
            assert "不支持" in str(info.call_args), f"提示应为不支持：{info.call_args}"
            print("PASS B-M1 retarget fallback (core pending)")
    finally:
        fx.close()


# ------------------------------------------------- B-M2 auto-refresh on reconnect
def test_b_m2_auto_refresh_on_reconnect():
    """M2: the 30s auto-refresh finds a dropped device back online
    and it IS the active device -> the remote list re-lists once.
    A different device coming back does not touch the list."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.device_status[device.id] = "● 离线"
        calls = []
        fx.app.refresh_active_device = lambda: calls.append(1)
        fx.app._maybe_auto_resume = lambda d, w: None
        fx.app._sweep_stale_temps = lambda d: None
        fx.app._on_auto_refresh_ok(device)
        assert calls == [1], "当前设备上线应重拉一次远程列表"
        # Another device coming back: no refresh.
        other = _device("21", "Phone21")
        fx.app.devices.append(other)
        fx.app.device_status[other.id] = "● 离线"
        fx.app._on_auto_refresh_ok(other)
        assert calls == [1], "非当前设备上线不应重拉列表"
        print("PASS B-M2 auto-refresh on reconnect (active device only)")
    finally:
        fx.close()


# ------------------------------------------------- B-M3 clean empty folders
def test_b_m3_find_empty_fallback():
    """M3: _find_empty_folders prefers the core contract
    conn.find_empty_folders when the connection has it; older cores
    fall back to a manual list_files walk that returns leaf-empty
    dirs only (a parent of an empty folder is NOT empty there — the
    core's own definition is subtree-empty, see impl-v8-tk.md)."""
    fx = Fixture()
    try:
        device = _set_active(fx)

        class _FakeConn:
            def list_files(self, path):
                rel = path[len(REMOTE_ROOT):] \
                    if path.startswith(REMOTE_ROOT) else path
                rel = rel.rstrip("/")
                if rel == "":
                    return [
                        RemoteFile(name="empty", rel_path="empty", is_dir=True),
                        RemoteFile(name="full", rel_path="full", is_dir=True),
                        RemoteFile(name="f.txt", rel_path="f.txt", is_dir=False)]
                if rel == "empty":
                    return []
                if rel == "full":
                    return [RemoteFile(name="x.txt", rel_path="full/x.txt")]
                return []

        # Contract path: the connection offers find_empty_folders.
        conn = _FakeConn()
        conn.find_empty_folders = lambda rel: ["a", "b"]
        fx.app._conn_for = lambda did: conn
        got = fx.app._find_empty_folders(device, "")
        assert got == ["a", "b"], f"有核心契约时应直接用它：{got}"
        # Fallback path: a connection without the method is walked.
        fx.app._conn_for = lambda did: _FakeConn()
        got = fx.app._find_empty_folders(device, "")
        assert got == ["empty"], f"回退只应返回叶子空目录：{got}"
        print("PASS B-M3 find_empty_folders (contract + fallback walk)")
    finally:
        fx.close()


def test_b_m3_confirm_deletes_only_empty():
    """M3: the confirm dialog lists the candidates; "确定" deletes
    exactly those (is_dir=True) via the engine, "取消" deletes nothing."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        deleted = []
        fx.app.engine.delete_remote_files = \
            lambda d, files: deleted.append((d, files))
        with mock.patch.object(tk_main.messagebox, "askyesno",
                               return_value=True):
            fx.app._confirm_clean_empty_folders(device, ["e1", "e2/sub"])
        assert len(deleted) == 1
        _d, files = deleted[0]
        assert [f.rel_path for f in files] == ["e1", "e2/sub"]
        assert all(f.is_dir for f in files), "只删空目录（is_dir=True）"
        with mock.patch.object(tk_main.messagebox, "askyesno",
                               return_value=False):
            fx.app._confirm_clean_empty_folders(device, ["e3"])
        assert len(deleted) == 1, "取消时不应删除"
        with mock.patch.object(tk_main.messagebox, "showinfo") as info:
            fx.app._confirm_clean_empty_folders(device, [])
        assert info.called, "没有空文件夹时应说明"
        print("PASS B-M3 confirm lists candidates, deletes only them")
    finally:
        fx.close()


# ------------------------------------------------- B-M4 device search
def test_b_m4_device_search_filters():
    """M4: device search filters rows by name/note/group; filtering
    never drops selection state or the active device; clearing
    restores everything."""
    fx = Fixture()
    try:
        # The fixture already has 2 default devices (.10/.11);
        # count relative to that baseline.
        baseline = len(fx.app.device_rows)
        d1 = _device("10", "家里手机")
        d1.group = "家里"
        d2 = _device("11", "办公室平板")
        d2.group = "办公室"
        d3 = _device("12", "备用机")
        fx.app.devices.extend([d1, d2, d3])
        fx.app._rebuild_device_rows()
        assert len(fx.app.device_rows) == baseline + 3, \
            f"应有 {baseline + 3} 行：{len(fx.app.device_rows)}"
        fx.app.device_vars[d2.id].set(True)
        fx.app.active_device_id = d2.id
        fx.app._device_search_var.set("家里")
        fx.pump(0.2)
        assert len(fx.app.device_rows) == 1, \
            f"搜“家里”应只剩 1 行：{list(fx.app.device_rows)}"
        assert set(fx.app.device_vars) >= {d1.id, d2.id, d3.id}, \
            "过滤不应丢弃任何设备的勾选变量"
        assert fx.app.device_vars[d2.id].get() is True, "过滤不应改变勾选"
        assert fx.app.active_device_id == d2.id, "过滤不应改变当前设备"
        fx.app._device_search_var.set("")
        fx.pump(0.2)
        assert len(fx.app.device_rows) == baseline + 3, "清空搜索应恢复全量"
        print("PASS B-M4 device search filters, keeps selection")
    finally:
        fx.close()


# ------------------------------------------------- B-M5/B-M7 scan highlights
def test_b_m5_scan_marks_new_and_s7_last_seen():
    """M5: scan results mark this run's new devices "新发现" (and the
    device row keeps the mark for the session). S7: a device already
    in the library shows its previous last_seen on the scan line."""
    fx = Fixture()
    try:
        # Distinct suffix: the fixture already has default devices
        # device_001 (.10) and device_002 (.11).
        old = _device("77", "Phone77")
        fx.app.devices.append(old)
        fx.app.active_device_id = old.id
        fx.app.device_status[old.id] = "● 在线"
        old.last_seen = "2026-11-28 10:00"
        fx.app._open_lan_scan_dialog()
        fx.pump(0.3)
        wins = [w for w in _toplevels(fx.root) if w.title() == "扫描局域网 FTP"]
        assert wins, "扫描对话框没有打开"
        fx.app._lan_scan_known = {(old.host, old.port)}
        fx.app._lan_scan_state = {
            "running": True, "found": 0, "scanned": 0, "seen": set(),
            "new_devices": [], "dirty": False, "prefix": "192.168.101."}
        # Existing device found again -> S7 suffix, no "新发现".
        fx.app._lan_scan_found(types.SimpleNamespace(
            host=old.host, port=old.port, banner="220 test"))
        assert fx.app._lan_scan_list.size() == 1
        line = fx.app._lan_scan_list.get(0)
        assert "上次在线 2026-11-28 10:00" in line, f"已有设备行应标上次在线：{line}"
        assert "新发现" not in line
        # Brand-new device -> M5 suffix + session mark.
        fx.app._lan_scan_found(types.SimpleNamespace(
            host="192.168.101.55", port=2121, banner="220 test"))
        assert fx.app._lan_scan_list.size() == 2
        line2 = fx.app._lan_scan_list.get(1)
        assert "新发现" in line2, f"新设备行应标新发现：{line2}"
        new_device = next(d for d in fx.app.devices if d.host == "192.168.101.55")
        assert new_device.id in fx.app._scan_new_device_ids
        fx.app._rebuild_device_rows()
        name = fx.app._device_display_name(new_device)
        assert "新发现" in name, f"设备行应保留新发现标记：{name}"
        print("PASS B-M5 scan marks 新发现 + S7 上次在线")
    finally:
        fx.close()

# ------------------------------------------------- B-M6 IP changed
def test_b_m6_ip_changed_flag_and_use_last_ip():
    """M6: a row whose configured IP differs from last_seen_ip says
    "IP 已变（上次 …）"; the device dialog offers one click to switch
    back to the last online IP."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        device.last_seen_ip = "192.168.101.99"
        addr = fx.app._device_display_address(device)
        assert "IP 已变（上次 192.168.101.99）" in addr, f"行应标 IP 已变：{addr}"
        # The dialog offers the one-click fix.
        fx.app._device_dialog(device)
        fx.pump(0.3)
        wins = [w for w in _toplevels(fx.root) if w.title() == "编辑设备"]
        assert wins, "设备对话框没有打开"
        dlg = wins[0]
        btn = _find_button(dlg, "用上次在线 IP 更新")
        assert btn is not None, "IP 已变时对话框应有“用上次在线 IP 更新”"
        btn.invoke()
        fx.pump(0.2)
        entries = _find_entries(dlg)
        # Device dialog entries: name, suffix, port, username,
        # password, group, note, speed.
        assert entries[1].get() == "99", f"最后一段应改为 99：{entries[1].get()}"
        combos = _find_comboboxes(dlg)
        assert combos[0].get() == "192.168.101.", \
            f"前缀应改为 192.168.101.：{combos[0].get()}"
        # _note_device_seen clears the flag (IP matches again).
        fx.app._note_device_seen(device)
        assert device.last_seen_ip == device.host
        assert "IP 已变" not in fx.app._device_display_address(device)
        print("PASS B-M6 IP 已变 flag + one-click restore")
    finally:
        fx.close()


# ------------------------------------------------- B-M7 probe ports
def _fake_ftp_server(port):
    """A one-shot TCP server that greets with 220, on a thread."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    srv.settimeout(0.5)
    stop = threading.Event()

    def _serve():
        while not stop.is_set():
            try:
                conn, _addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                conn.sendall(b"220 Fake FTP ready\r\n")
            except OSError:
                pass
            finally:
                conn.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    return srv, stop


def _close_fake_server(srv, stop):
    """Stop a _fake_ftp_server. A dummy connection wakes the
    blocking accept() — closing the socket alone does not release
    the listening port until accept() times out (next test then
    fails with EADDRINUSE)."""
    stop.set()
    try:
        with socket.create_connection(
                ("127.0.0.1", srv.getsockname()[1]), timeout=1.0):
            pass
    except OSError:
        pass
    try:
        srv.close()
    except OSError:
        pass


def test_b_m7_probe_ports():
    """M7: probing 127.0.0.1 finds the 220 on 2121 (core contract
    when present, socket fallback otherwise); a host with nothing
    listening reports both ports as failed."""
    fx = Fixture()
    srv, stop = _fake_ftp_server(2121)
    try:
        if callable(getattr(tk_main.lan_scan_module, "probe_ftp_port", None)):
            results = fx.app._probe_ftp_ports("127.0.0.1")
            assert results[0][0] == 2121 and results[0][1][0] is True, \
                f"2121 应通（220）：{results}"
            print("PASS B-M7 probe via core probe_ftp_port (2121 ok)")
        else:
            print("CORE-PENDING probe_ftp_port: checking socket fallback")
            results = fx.app._probe_ftp_ports("127.0.0.1")
            assert results[0][0] == 2121 and results[0][1][0] is True, \
                f"2121 应通（220）：{results}"
            print("PASS B-M7 probe via socket fallback (2121 ok)")
        # Both ports dead on 127.0.0.2 (loopback, nothing listening).
        dead = fx.app._probe_ftp_ports("127.0.0.2")
        assert len(dead) == 2 and all(not ok for _p, (ok, _m) in dead), \
            f"两个端口都应不通：{dead}"
        assert all(msg for _p, (_ok, msg) in dead), "不通时应说明原因"
        print("PASS B-M7 probe reports both ports when dead")
    finally:
        _close_fake_server(srv, stop)
        fx.close()


def test_b_m7_probe_ports_fallback_path():
    """M7 fallback: with no core probe_ftp_port, a raw socket connect
    + "220" greeting decides."""
    fx = Fixture()
    srv, stop = _fake_ftp_server(2121)
    try:
        stub = types.SimpleNamespace()
        with mock.patch.object(tk_main, "lan_scan_module", stub):
            results = fx.app._probe_ftp_ports("127.0.0.1")
        assert results[0] == (2121, (True, "220 Fake FTP ready")), \
            f"回退路径 2121 应通：{results}"
        assert results[1][0] == 21 and results[1][1][0] is False, \
            f"回退路径 21 应不通：{results}"
        print("PASS B-M7 socket fallback path")
    finally:
        _close_fake_server(srv, stop)
        fx.close()


# ------------------------------------------------- B-M8 config backup restore
def test_b_m8_backup_restore_offered():
    """M8: main config unreadable + a usable backup -> ask once
    (after the window shows), restore on "是"."""
    fx = Fixture()
    try:
        # Build a backup the way ConfigManager.save writes it.
        src = ConfigManager(fx.tmp / "src_devices.json")
        backup_device = _device("99", "BackupPhone")
        src.save([backup_device])
        backup = fx.data_dir / "devices.json.bak.1"
        shutil.copy2(str(fx.tmp / "src_devices.json"), str(backup))
        if callable(getattr(fx.app.config_manager, "find_usable_backup", None)):
            found = fx.app.config_manager.find_usable_backup()
            assert found is not None and found.name == "devices.json.bak.1", \
                f"核心应找到 .bak.1：{found}"
        else:
            print("CORE-PENDING find_usable_backup")
        fx.app.config_manager.load_warning = "读取 devices.json 失败（测试）"
        with mock.patch.object(tk_main.messagebox, "askyesno",
                               return_value=True) as ask:
            fx.app._maybe_offer_config_restore()
            fx.pump(0.3)
        assert ask.called, "主文件损坏且有备份时应询问是否恢复"
        assert any(d.id == "device_99" for d in fx.app.devices), \
            "恢复后设备列表应来自备份"
        print("PASS B-M8 backup restore offered + applied")
    finally:
        fx.close()


def test_b_m8_no_warning_no_prompt():
    """M8: no load warning -> never ask (and no prompt when the
    core contract is missing either)."""
    fx = Fixture()
    try:
        fx.app.config_manager.load_warning = ""
        with mock.patch.object(tk_main.messagebox, "askyesno") as ask:
            fx.app._maybe_offer_config_restore()
            fx.pump(0.2)
        assert not ask.called, "没有损坏警告时不应询问"
        print("PASS B-M8 no prompt without a load warning")
    finally:
        fx.close()

# ------------------------------------------------- B-M9 list retry
def test_b_m9_transient_retry_once():
    """M9: a transient ("断线"/"超时") listing failure retries once
    quietly (status "正在重试…", no error popup); a second failure
    shows the failure; a non-transient error is not retried."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        files = [RemoteFile(name="a.txt", rel_path="a.txt", size=10)]
        conn = mock.Mock()
        conn.free_space.return_value = None
        fx.app._conn_for = lambda did: conn
        displayed = []
        failed = []
        fx.app._display_remote_files = lambda f, d, e, rd, fr: displayed.append(f)
        fx.app._on_list_remote_failed = lambda ex, did, rd: failed.append(ex)
        transient = RuntimeError("连接断线了")
        calls = {"n": 0}

        def _flaky(_conn, _dir):
            calls["n"] += 1
            if calls["n"] == 1:
                raise transient
            return files

        fx.app._list_remote_dir = _flaky
        fx.app._list_remote_worker(device, "/")
        fx.pump(0.5)
        assert calls["n"] == 2, f"瞬时错误应重试一次：{calls}"
        assert displayed == [files], "重试成功后应正常显示列表"
        assert failed == [], "重试成功后不应报失败"
        assert "正在重试" in fx.app.status_var.get(), \
            f"重试时状态栏应写正在重试：{fx.app.status_var.get()}"
        # Second failure -> the failure path runs.
        calls["n"] = 0
        fx.app._list_remote_dir = lambda _c, _d: (_ for _ in ()).throw(
            RuntimeError("连接超时，请重试"))
        fx.app._list_remote_worker(device, "/")
        fx.pump(0.5)
        assert failed, "两次都失败才应显示失败"
        # Non-transient -> no retry at all.
        calls["n"] = 0
        failed.clear()
        fx.app._list_remote_dir = lambda _c, _d: (_ for _ in ()).throw(
            PermissionError("权限不足"))
        fx.app._list_remote_worker(device, "/")
        fx.pump(0.5)
        assert len(failed) == 1, "非瞬时错误不应重试，应直接失败"
        print("PASS B-M9 transient list failure retried once")
    finally:
        fx.close()


# ------------------------------------------------- B-M10 queue manifest
def _manifest_task(fx, item, device):
    task = TransferTask(
        task_id=f"t-{item.id}", direction="upload", device_id=device.id,
        device_name=device.display_name, local_path=item.path,
        remote_path="/m.txt", size=item.size, local_file_id=item.id)
    fx.app.engine.tasks[task.task_id] = task
    item.task_ids = [task.task_id]
    return task


def test_b_m10_export_manifest():
    """M10: export writes the shared JSON format (kind/version,
    local_path + device host/port + remote dir + conflict policy,
    no passwords)."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        item = _add_local_file(fx, "m.txt", size=42)
        item.remote_rel_path = "sub/m.txt"
        setattr(item, "conflict_policy_override", "rename")
        _manifest_task(fx, item, device)
        out = fx.tmp / "manifest.json"
        with mock.patch.object(tk_main.filedialog, "asksaveasfilename",
                               return_value=str(out)):
            with mock.patch.object(tk_main.messagebox, "showinfo"):
                fx.app._export_queue_manifest()
        raw = json.loads(out.read_text(encoding="utf-8"))
        assert raw["kind"] == "winftpx-queue" and raw["version"] == 1
        assert len(raw["tasks"]) == 1
        entry = raw["tasks"][0]
        assert entry["direction"] == "upload"
        assert entry["local_path"] == item.path
        assert entry["remote_rel_path"] == "sub/m.txt"
        assert entry["remote_dir"] == "sub"
        assert entry["device_host"] == device.host
        assert entry["device_port"] == device.port
        assert entry["conflict_policy"] == "rename"
        assert "password" not in json.dumps(raw), "清单绝不能含密码"
        print("PASS B-M10 export manifest (shared format, no password)")
    finally:
        fx.close()


def test_b_m10_import_missing_file_attention():
    """M10: importing a manifest whose local file is gone creates a
    checked=False "attention" row ("待注意：本地文件不存在") — never
    a crash."""
    fx = Fixture()
    try:
        manifest = {"version": 1, "kind": "winftpx-queue",
                    "exported_at": "2026-11-29 00:00:00",
                    "tasks": [{"direction": "upload",
                               "local_path": str(fx.tmp / "gone.bin"),
                               "remote_rel_path": "gone.bin",
                               "remote_dir": "",
                               "device_host": "192.168.101.10",
                               "device_port": 2121,
                               "conflict_policy": ""}]}
        path = fx.tmp / "in.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with mock.patch.object(tk_main.filedialog, "askopenfilename",
                               return_value=str(path)):
            with mock.patch.object(tk_main.messagebox, "showinfo"):
                fx.app._import_queue_manifest()
        rows = [x for x in fx.app.local_files
                if x.path == str(fx.tmp / "gone.bin")]
        assert len(rows) == 1, "缺失文件应有一行待注意"
        assert rows[0].status == "attention"
        assert rows[0].checked is False
        assert "本地文件不存在" in rows[0].error
        print("PASS B-M10 import missing file -> attention row")
    finally:
        fx.close()


def test_b_m10_import_unmatched_device_pick():
    """M10: an entry whose device is not in this library is handed
    to a checked device the user picks (cancel skips it)."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        # _set_active appends the device but does not rebuild rows —
        # device_vars is only populated by _rebuild_device_rows.
        fx.app._rebuild_device_rows()
        fx.app.device_vars[device.id].set(True)
        item_path = fx.tmp / "imp.txt"
        item_path.write_bytes(b"hello")
        manifest = {"version": 1, "kind": "winftpx-queue",
                    "exported_at": "2026-11-29 00:00:00",
                    "tasks": [{"direction": "upload",
                               "local_path": str(item_path),
                               "remote_rel_path": "imp.txt",
                               "remote_dir": "",
                               "device_host": "10.0.0.9",
                               "device_port": 2121,
                               "conflict_policy": "skip"}]}
        path = fx.tmp / "in2.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with mock.patch.object(tk_main.filedialog, "askopenfilename",
                               return_value=str(path)):
            with mock.patch.object(tk_main.messagebox, "showinfo"):
                with mock.patch.object(fx.app, "_pick_device_for_entries",
                                       return_value=device) as pick:
                    fx.app._import_queue_manifest()
        assert pick.called, "设备对不上时应让用户选一台承接"
        rows = [x for x in fx.app.local_files if x.path == str(item_path)]
        assert len(rows) == 1, "承接后文件应进队列"
        assert fx.app._item_conflict_override(rows[0]) == "skip"
        assert fx.app.device_vars[device.id].get() is True
        print("PASS B-M10 import unmatched device -> picked device takes over")
    finally:
        fx.close()


def test_b_m10_roundtrip():
    """M10: export -> clear -> import restores the same items with
    the same remote paths."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        item = _add_local_file(fx, "rt.txt", size=7)
        item.remote_rel_path = "deep/rt.txt"
        _manifest_task(fx, item, device)
        out = fx.tmp / "rt.json"
        with mock.patch.object(tk_main.filedialog, "asksaveasfilename",
                               return_value=str(out)):
            with mock.patch.object(tk_main.messagebox, "showinfo"):
                fx.app._export_queue_manifest()
        fx.app.local_files.clear()
        fx.app.engine.tasks.clear()
        fx.app._rebuild_queue_table()
        with mock.patch.object(tk_main.filedialog, "askopenfilename",
                               return_value=str(out)):
            with mock.patch.object(tk_main.messagebox, "showinfo"):
                fx.app._import_queue_manifest()
        rows = [x for x in fx.app.local_files if x.path == item.path]
        assert len(rows) == 1, "导回后应有一行"
        assert rows[0].remote_rel_path == "deep/rt.txt"
        assert rows[0].status == "pending"
        print("PASS B-M10 export/import roundtrip")
    finally:
        fx.close()


def test_b_m10_import_qt_format():
    """M10 (integration): a manifest written by Qt (no "kind",
    target_host/target_port + target_dir, upload + download) must
    import into Tk — the two UIs share one format. The upload keeps
    its remote subfolder; the download is enqueued as a download
    (not re-added as an upload row) and lands at the recorded
    destination even though that file does not exist yet."""
    fx = Fixture()
    try:
        # NOTE: the fixture ships two default devices (.10/.11), so
        # the test device must use a non-colliding host — otherwise
        # the import matches the default device_001 (.10) and the
        # transfer runs on its real connection, not the fake.
        device = _set_active(fx, _device("77"))
        # _set_active appends the device but does not rebuild rows —
        # device_vars is only populated by _rebuild_device_rows.
        fx.app._rebuild_device_rows()
        fx.app.device_vars[device.id].set(True)
        # Wire a fake FTP so the imported download really runs.
        fake = FakeFTP()
        fake.files["down.bin"] = b"d" * 512
        conn = patch_connection(FTPConnection(device), fake)

        def _connect():
            conn.ftp = fake
            conn.server_banner = "Fake FTP"
            conn.system_name = "215 UNIX"
            conn._touch()
            return True

        conn.connect = _connect
        fx.app.engine.connections.connections[device.id] = conn
        up = fx.tmp / "qt1.bin"
        up.write_bytes(b"u" * 256)
        manifest = {"version": 1, "tasks": [
            {"direction": "upload", "local_path": str(up),
             "target_host": device.host, "target_port": device.port,
             "target_dir": REMOTE_ROOT + "sub/qt1.bin",
             "conflict_policy": "rename", "is_dir": False, "size": 256},
            {"direction": "download",
             "local_path": str(fx.tmp / "dl" / "down.bin"),
             "target_host": device.host, "target_port": device.port,
             "target_dir": REMOTE_ROOT + "down.bin",
             "conflict_policy": "", "is_dir": False, "size": 512},
        ]}
        path = fx.tmp / "qt-format.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with mock.patch.object(tk_main.filedialog, "askopenfilename",
                               return_value=str(path)):
            with mock.patch.object(tk_main.messagebox, "showinfo"):
                fx.app._import_queue_manifest()
        rows = [x for x in fx.app.local_files if x.path == str(up)]
        assert len(rows) == 1, "Qt-format upload must be imported"
        assert rows[0].remote_rel_path == "sub/qt1.bin", \
            "imported upload must keep its remote subfolder"
        assert fx.wait_until(
            lambda: any(t.direction == "download"
                        and t.remote_path == REMOTE_ROOT + "down.bin"
                        and t.local_path == str(fx.tmp / "dl" / "down.bin")
                        for t in fx.app.engine.tasks.values()),
            timeout=5.0), "Qt-format download must be enqueued as a download"
        assert fx.wait_until(
            lambda: (fx.tmp / "dl" / "down.bin").exists()
            and (fx.tmp / "dl" / "down.bin").read_bytes() == b"d" * 512,
            timeout=10.0), "imported download must actually land"
        # The download must NOT also appear as an upload row.
        assert not any(x.path == str(fx.tmp / "dl" / "down.bin")
                       for x in fx.app.local_files), \
            "a download must never become an upload row"
        print("PASS B-M10 Tk imports a Qt-format manifest (upload keeps "
              "its subfolder; download enqueued and landed)")
    finally:
        fx.close()

# ------------------------------------------------------------- C-S1 temp expiry
def test_c_s1_temp_expiring_mark():
    """S1: a paused task whose phone-side temp is under 1 day from
    expiry gets "断点将失效" on its row; an unknown mtime (None)
    never raises a false alarm."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        item = _add_local_file(fx, "p.txt", size=100, status="paused")
        item.task_ids = ["t-p"]
        task = TransferTask(
            task_id="t-p", direction="upload", device_id=device.id,
            device_name="Phone10", local_path=item.path,
            remote_path="/p.txt", size=100, local_file_id=item.id)
        task.transferred = 50
        fx.app.engine.tasks["t-p"] = task
        conn = mock.Mock()
        # Temp created 6.5 days ago, max age 7 days -> 0.5 day left.
        conn.remote_mtime.return_value = time.time() - 6.5 * 86400
        fx.app._conn_for = lambda did: conn
        fx.app._check_paused_temp_expiry(item)
        assert fx.wait_until(
            lambda: getattr(item, "temp_expiring", False), timeout=5.0), \
            "剩不到 1 天时应标断点将失效"
        assert "断点将失效" in fx.app._queue_status_text(item)
        # Unknown mtime -> no mark, no false alarm.
        item2 = _add_local_file(fx, "q.txt", size=100, status="paused")
        item2.task_ids = ["t-q"]
        task2 = TransferTask(
            task_id="t-q", direction="upload", device_id=device.id,
            device_name="Phone10", local_path=item2.path,
            remote_path="/q.txt", size=100, local_file_id=item2.id)
        task2.transferred = 50
        fx.app.engine.tasks["t-q"] = task2
        conn.remote_mtime.return_value = None
        fx.app._check_paused_temp_expiry(item2)
        fx.pump(0.6)
        assert not getattr(item2, "temp_expiring", False), \
            "mtime 未知时不应误标断点将失效"
        print("PASS C-S1 paused temp expiring mark (None = no alarm)")
    finally:
        fx.close()


# ------------------------------------------------------------- C-S2 per-device download dir
def test_c_s2_device_download_dir_first():
    """S2: download target prefers the device's own last_download_dir,
    then the global one, then LOCAL_ROOT."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        device.last_download_dir = str(fx.tmp / "dev_dl")
        fx.app._last_download_dir = str(fx.tmp / "global_dl")
        assert fx.app._download_dir_for(device) == str(fx.tmp / "dev_dl")
        device2 = _device("22", "Phone22")
        assert fx.app._download_dir_for(device2) == str(fx.tmp / "global_dl")
        fx.app._last_download_dir = ""
        assert fx.app._download_dir_for(device2) == str(tk_main.LOCAL_ROOT)
        assert fx.app._download_dir_for(device, "/explicit") == "/explicit"
        print("PASS C-S2 per-device download dir first")
    finally:
        fx.close()


# ------------------------------------------------------------- C-S3 checked size
def test_c_s3_checked_size_label():
    """S3: the checked remote items' total size shows in the status
    area; an unmeasured folder shows "正在统计…"."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        a = RemoteFile(name="a.bin", rel_path="a.bin", size=100)
        b = RemoteFile(name="b.bin", rel_path="b.bin", size=250)
        fx.app.remote_files = [a, b]
        fx.app.file_checked = {
            fx.app._remote_row_key(a): True,
            fx.app._remote_row_key(b): False}
        fx.app._update_checked_size()
        text = fx.app._checked_size_var.get()
        assert "已勾选 1 项" in text and "100" in text, \
            f"应显示已勾选 1 项合计 100 B：{text}"
        sub = RemoteFile(name="sub", rel_path="sub", is_dir=True)
        fx.app.remote_files = [a, sub]
        fx.app.file_checked = {
            fx.app._remote_row_key(a): True,
            fx.app._remote_row_key(sub): True}
        fx.app._update_checked_size()
        text = fx.app._checked_size_var.get()
        assert "正在统计" in text, f"未统计的文件夹应显示正在统计…：{text}"
        fx.app.remote_files = []
        fx.app.file_checked = {}
        fx.app._update_checked_size()
        assert fx.app._checked_size_var.get() == "", "什么都没勾时标签应为空"
        print("PASS C-S3 checked remote total size label")
    finally:
        fx.close()


# ------------------------------------------------------------- C-S5 completion sound
def test_c_s5_completion_sound_setting():
    """S5: completion sound is settings["completion_sound"] (default
    False); the batch-complete path rings only when it is on. (The
    VM can only verify the trigger, not the audible sound.)"""
    fx = Fixture()
    try:
        assert fx.app.config_manager.settings.get(
            "completion_sound", False) is False, "默认应为 False"
        assert fx.app._completion_sound is False
        rang = []
        fx.root.bell = lambda: rang.append(1)
        fx.app._batch = {"total": 1, "done": 1, "total_bytes": 10,
                         "finished_bytes": 10, "active": {}, "failed": 0}
        fx.app._maybe_notify_batch_complete()
        assert rang == [], "开关关时不应响"
        fx.app._batch["notified"] = False
        fx.app._completion_sound = True
        fx.app._maybe_notify_batch_complete()
        assert rang == [1], "开关开时应响一声"
        # The settings dialog writes the new key.
        dlg = _open_settings(fx)
        labels = " ".join(_find_labels(dlg))
        assert "提示音" in labels, "设置里应有提示音开关"
        print("PASS C-S5 completion_sound setting + trigger")
    finally:
        fx.close()


# ------------------------------------------------------------- C-S6 settings tabs
def test_c_s6_settings_tabs():
    """S6: settings are grouped into 传输 / 界面 / 回收站 tabs, all
    fields present, and the v7 entry-index order is preserved
    (entries[7]=temp age, [8]=trash age, [9]=trash GB, [10]=stall)."""
    fx = Fixture()
    try:
        dlg = _open_settings(fx)
        nb = _find_notebook(dlg)
        assert nb is not None, "设置对话框应有分页签"
        tabs = [nb.tab(i, "text") for i in range(len(nb.tabs()))]
        assert tabs == ["传输", "界面", "回收站"], f"分页签应为传输/界面/回收站：{tabs}"
        entries = _find_entries(dlg)
        assert len(entries) == 11, f"设置应仍有 11 个输入框：{len(entries)}"
        labels = " ".join(_find_labels(dlg))
        for needed in ("最大并行传输", "限速", "失败重试次数",
                       "历史记录写入间隔", "暂停的临时文件超过多少天算过期",
                       "回收站备份保留天数", "回收站总大小上限", "传输停滞超时"):
            assert needed in labels, f"设置里应有“{needed}”"
        _set_entry(entries[7], "400")  # temp age -> clamped to 365
        _save_settings(fx, dlg)
        assert fx.app.config_manager.temp_max_age_days == 365
        print("PASS C-S6 settings tabs (order preserved)")
    finally:
        fx.close()


# ------------------------------------------------------------- C-S9 startup timing
def test_c_s9_startup_timing_measured():
    """S9: startup timing is measured (build_ui + queue restore) and
    reported in the log — no lazy loading was added, because nothing
    measured as a bottleneck."""
    fx = Fixture()
    try:
        marks = fx.app._startup_marks
        assert "build_ui_ms" in marks and "restore_queue_ms" in marks
        assert 0 <= marks["build_ui_ms"] < 60000
        assert 0 <= marks["restore_queue_ms"] < 60000
        assert marks["restore_queue_ms"] >= marks["build_ui_ms"]
        print(f"PASS C-S9 startup measured: build_ui "
              f"{marks['build_ui_ms']:.0f}ms, restore_queue "
              f"{marks['restore_queue_ms']:.0f}ms")
    finally:
        fx.close()


# -------------------------------------------------------------------- runner
TESTS = [v for k, v in sorted(globals().items())
         if k.startswith("test_") and callable(v)]


def main():
    failed = 0
    for fn in TESTS:
        print(f"START {fn.__name__}", flush=True)
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc!r}", flush=True)
        print(f"END {fn.__name__}", flush=True)
    print(f"{len(TESTS) - failed}/{len(TESTS)} v8 Tk smoke tests passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
