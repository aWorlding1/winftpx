# -*- coding: utf-8 -*-
"""v7 Tk smoke tests: U-P0-1, U-P1-3, A-12, A-9, A-6, B-M2/M4/M5/M6/M7/M8/
M9/M10, C-S2/S3/S4/S5/S6/S7/S8/S9, D-P2-6/P2-7/P2-9/P2-10.

Runs under xvfb (Tk needs a display; headless CI uses ``xvfb-run``):
    xvfb-run -a python3 tests/test_v7_tk_smoke.py

Each test builds a fresh TkApp on an isolated temp data dir (never
the shared ~/windows_ftp). Dialogs are driven programmatically, never
by hand. messagebox calls that would block are monkeypatched.

ADAPTIVE CORE CONTRACTS: the v7 core track lands in parallel, so a
test first probes whether the core already provides the contract
(move_task / prune_trash / folder_size / download_dir / "newer" /
search match_path / check_free_space / Device.speed_limit_kbps).
When the contract exists, the test asserts the end-to-end behaviour;
when it does not, the test asserts the UI-side behaviour and the
graceful fallback, and prints a CORE-PENDING note. Either way the
test passes or fails on what the Tk side actually does.
"""
import inspect
import json
import queue
import shutil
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
from winftpx.config import ConfigManager, REMOTE_ROOT
from winftpx.history import HistoryRecord
from winftpx.models import Device, LocalFileItem, RemoteFile, TransferTask
from winftpx.tk_app.main_window import TkApp, is_valid_ip_prefix


# ------------------------------------------------------------------ fixture
class Fixture:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="winftpx_v7_tk_"))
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


def _device(suffix="10"):
    return Device(f"device_{suffix}", suffix, prefix="192.168.101.")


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


# ------------------------------------------------- core-contract probes
def _core_has(app, name):
    return callable(getattr(app.engine, name, None))


def _core_accepts_newer(app):
    try:
        return app.engine.set_conflict_policy("newer") == "newer"
    except Exception:
        return False
    finally:
        try:
            app.engine.set_conflict_policy("rename")
        except Exception:
            pass


def _core_has_download_dir(app):
    try:
        return "download_dir" in inspect.signature(
            app.engine.enqueue_downloads).parameters
    except (TypeError, ValueError):
        return False


def _core_has_device_speed():
    return "speed_limit_kbps" in Device.__dataclass_fields__


def _core_note(app, contract):
    """One-line note for the test output when a contract is missing."""
    return f"[CORE-PENDING {contract}]"


# -------------------------------------------------------------------- tests
def test_u_p0_1_send_reapplies_override():
    """U-P0-1: 先设跳过 -> 发送 -> 新任务的 override 仍是 skip
    （断言引擎任务，不只是行属性）。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.devices = [device]
        fx.app.device_vars[device.id] = tk.BooleanVar(value=True)
        item = _add_local_file(fx)
        fx.app._set_item_conflict_policy(item.id, "skip")
        assert item.conflict_policy_override == "skip"
        with mock.patch.object(tk_main.messagebox, "showwarning"), \
                mock.patch.object(tk_main.messagebox, "showerror"):
            fx.app.upload_from_queue()
        assert item.task_ids, "发送后应有新任务 id"
        for tid in item.task_ids:
            task = fx.app.engine.tasks.get(tid)
            assert task is not None, f"引擎里找不到任务 {tid}"
            assert getattr(task, "conflict_policy_override", "") == "skip", \
                f"新任务的 override 应是 skip：{task.conflict_policy_override!r}"
        print("PASS U-P0-1 send re-applies skip override to new tasks")
    finally:
        fx.close()


def test_u_p1_3_move_parent_option():
    """U-P1-3: 移动对话框无“..”文案；选“上级目录”移到父目录。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.current_remote_dir = REMOTE_ROOT + "照片/2026/"
        fx.app.remote_files = [RemoteFile(name="a.txt", size=10),
                               RemoteFile(name="归档", size=0, is_dir=True)]
        fx.app.file_checked = {"a.txt": True}
        fx.app._rebuild_remote_table()
        calls = []
        fx.app.engine.move_remote = lambda d, old, new: calls.append((old, new))
        fx.app.refresh_active_device = lambda: None
        fx.app._move_remote_selected()
        fx.pump(0.3)
        wins = _toplevels(fx.root)
        assert wins, "移动对话框没有打开"
        dlg = wins[0]
        labels = " ".join(_find_labels(dlg))
        assert ".." not in labels, f"对话框不应再提 ..：{labels}"
        assert "上级目录" in " ".join(
            v for c in _find_comboboxes(dlg) for v in c["values"]), \
            "目标下拉应有“上级目录”"
        combos = _find_comboboxes(dlg)
        assert combos, "移动对话框没有目标下拉"
        combos[0].set("上级目录")
        save = _find_button(dlg, "开始移动")
        assert save is not None
        save.invoke()
        assert fx.wait_until(lambda: len(calls) >= 1), "move_remote 没被调用"
        old, new = calls[0]
        assert old.endswith("a.txt"), calls
        assert new == REMOTE_ROOT + "照片/a.txt", \
            f"上级目录应算出父目录：{new}"
        print("PASS U-P1-3 move dialog parent option, no '..' text")
    finally:
        fx.close()


def test_a12_restore_off_gui_thread():
    """A-12: 还原在 worker 线程跑；传输进行中拒绝时提示“传输进行中，稍后再删”。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        main_ident = threading.get_ident()
        seen_idents = []
        fx.app.engine.list_trash = lambda: [{
            "trash_id": "tid-1", "device_name": "手机",
            "device_id": device.id, "file_count": 1,
            "total_size": 10, "created_at": time.time()}]
        fx.app.engine.restore_trash = lambda tid: (
            seen_idents.append(threading.get_ident()), True)[1]
        fx.app._open_trash_dialog()
        fx.pump(0.3)
        wins = [w for w in _toplevels(fx.root) if w.title() == "回收站"]
        assert wins, "回收站对话框没有打开"
        dlg = wins[0]
        tree = None
        for w in dlg.winfo_children():
            tree = tree or _find_tree(w)
        assert tree is not None, "回收站没有列表"
        tree.selection_set("tid-1")
        restore = _find_button(dlg, "还原选中")
        assert restore is not None
        with mock.patch.object(tk_main.messagebox, "showerror") as err:
            restore.invoke()
            assert fx.wait_until(lambda: seen_idents), "restore 没被调用"
            fx.pump(0.3)
            assert not err.called, f"还原成功不应报错：{err.call_args}"
        assert seen_idents[0] != main_ident, \
            "还原应在 worker 线程，不在 GUI 线程"
        # Busy refusal -> the friendly message. (The successful
        # restore above rebuilt the tree and cleared the selection,
        # so select the row again first — otherwise the button shows
        # the no-selection prompt instead.)
        tree.selection_set("tid-1")
        def _busy(tid):
            raise RuntimeError("设备正忙，传输进行中")
        fx.app.engine.restore_trash = _busy
        with mock.patch.object(tk_main.messagebox, "showerror") as err:
            restore.invoke()
            assert fx.wait_until(lambda: err.called), "忙拒绝时应弹提示"
            assert "传输进行中，稍后再删" in str(err.call_args), \
                f"忙拒绝应提示稍后再删：{err.call_args}"
        print("PASS A-12 restore in worker thread + busy message")
    finally:
        fx.close()


def _find_tree(win):
    if isinstance(win, tk.ttk.Treeview):
        return win
    for w in win.winfo_children():
        found = _find_tree(w)
        if found is not None:
            return found
    return None

def test_a9_delete_removes_engine_task():
    """A-9 (R9): 删已暂停行 -> 引擎任务没了 -> 落盘再恢复不复活。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.devices = [device]
        fx.app.device_vars[device.id] = tk.BooleanVar(value=True)
        item = _add_local_file(fx)
        with mock.patch.object(tk_main.messagebox, "showwarning"), \
                mock.patch.object(tk_main.messagebox, "showerror"):
            fx.app.upload_from_queue()
        assert item.task_ids, "发送后应有新任务 id"
        tid = item.task_ids[0]
        assert tid in fx.app.engine.tasks, "引擎里应有该任务"
        # Pause it first (the R9 case: a paused row must not resurrect).
        for t in item.task_ids:
            fx.app.engine.pause_task(t)
        item.status = "paused"
        fx.app._rebuild_queue_table()
        with mock.patch.object(tk_main.messagebox, "askyesno",
                               return_value=True):
            fx.app.remove_specific_local_file(item.id)
        assert tid not in fx.app.engine.tasks, \
            "删行后引擎任务应被 remove_task 删掉"
        assert fx.app._find_local(item.id) is None, "行应已移除"
        # Simulate a restart: save the queue, restore it, no resurrection.
        fx.app.engine.save_queue_to_disk()
        fx.app._restore_queue_from_disk()
        assert fx.app._find_local(item.id) is None, \
            "重启恢复后已删的行不应复活"
        print("PASS A-9 delete row removes engine task, no resurrection")
    finally:
        fx.close()


def test_a6_auto_resume_passes_device_id():
    """A-6 (R8): 自动续传把回线的设备 id 传给 retry_disconnected_failed。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        seen = []

        def _retry(device_id=None):
            seen.append(device_id)
            return 2
        fx.app.engine.retry_disconnected_failed = _retry
        fx.app._maybe_auto_resume(device, True)
        assert seen == [device.id], \
            f"应传回上线的设备 id：{seen}"
        assert "自动继续" in fx.app.status_var.get() or \
            "2 个断线任务" in " ".join(fx.app._recent_notices), \
            f"应提示自动继续：{list(fx.app._recent_notices)}"
        # Offline -> online transition only: was_offline=False does nothing.
        seen.clear()
        fx.app._maybe_auto_resume(device, False)
        assert seen == [], "没断过线的设备不应触发续传"
        print("PASS A-6 auto-resume passes the device id")
    finally:
        fx.close()


def test_m2_download_dir():
    """B-M2: 下载到指定目录（记住上次目录）；核心支持时任务记
    download_dir，不支持时回退默认目录并提示。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.remote_files = [RemoteFile(name="a.txt", size=10)]
        fx.app.file_checked = {"a.txt": True}
        fx.app._rebuild_remote_table()
        target = fx.tmp / "dl"
        target.mkdir(parents=True, exist_ok=True)
        fx.app._remember_download_dir(str(target))
        assert fx.app.config_manager.settings.get("last_download_dir") == str(target)
        calls = []
        # Probe the REAL engine method before replacing it.
        core_has_dd = _core_has_download_dir(fx.app)

        def _enqueue(files, d, download_dir=""):
            calls.append((files, d, download_dir))
            return len(files)
        fx.app.engine.enqueue_downloads = _enqueue
        fx.app.download_selected(download_dir=str(target))
        assert calls, "enqueue_downloads 没被调用"
        if core_has_dd:
            assert calls[0][2] == str(target), \
                f"任务应记 download_dir：{calls[0][2]}"
        else:
            # Fallback path: the real engine takes (files, device).
            print(_core_note(fx.app, "download_dir") +
                  " fallback 2-arg enqueue used")
        print("PASS M2 download dir remembered + passed to enqueue")
    finally:
        fx.close()


def test_m4_folder_size_text():
    """B-M4: folder_size() 给大小，截断标“约 X（未计全）”；
    没有 folder_size 时用 list_recursive 回退。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        conn = mock.MagicMock()
        conn.device_id = device.id
        conn.folder_size.return_value = (123456, True)
        text = fx.app._folder_size_text(conn, "照片")
        assert "约" in text and "未计全" in text, f"截断应标约/未计全：{text}"
        conn.folder_size.return_value = (123456, False)
        fx.app._folder_size_cache.clear()
        text = fx.app._folder_size_text(conn, "照片")
        assert "约" not in text and "未计全" not in text, f"不截断不应标约：{text}"
        # Fallback: no folder_size, list_recursive sums the files.
        conn2 = mock.MagicMock()
        conn2.device_id = device.id
        del conn2.folder_size
        conn2.list_recursive.return_value = [
            RemoteFile(name="a.jpg", size=100),
            RemoteFile(name="b.jpg", size=200)]
        fx.app._folder_size_cache.clear()
        measured = fx.app._folder_size(conn2, "照片")
        assert measured == (300, False), f"回退应求和：{measured}"
        print("PASS M4 folder size + truncation + list_recursive fallback")
    finally:
        fx.close()


def test_m5_prune_trash_on_open():
    """B-M5: 打开回收站时调 prune_trash() 清过期/超量备份。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        calls = []

        def _prune(max_age_days=30, max_total_bytes=2 * 1024 ** 3):
            calls.append((max_age_days, max_total_bytes))
            return 3
        fx.app.engine.prune_trash = _prune
        fx.app.engine.list_trash = lambda: []
        fx.app._open_trash_dialog()
        assert fx.wait_until(lambda: calls), "打开回收站应调 prune_trash"
        assert calls[0][0] == 30 and calls[0][1] == 2 * 1024 ** 3, \
            f"prune 参数应为默认值：{calls[0]}"
        print("PASS M5 prune_trash called when trash dialog opens")
    finally:
        fx.close()


def test_m6_newer_policy_in_menus():
    """B-M6: 冲突菜单有“仅更新较新”；单任务覆盖能设 newer；
    核心支持时引擎任务的 override 也是 newer。"""
    fx = Fixture()
    try:
        # Global settings dialog lists it.
        fx.app._settings_dialog()
        fx.pump(0.3)
        wins = _toplevels(fx.root)
        assert wins, "设置对话框没有打开"
        dlg = wins[0]
        combos = _find_comboboxes(dlg)
        assert combos, "设置里没有冲突策略下拉"
        assert "仅更新较新" in list(combos[0]["values"]), \
            f"全局策略下拉应有仅更新较新：{list(combos[0]['values'])}"
        fx.app._close_dialog(dlg, "_settings_win")
        # Per-task override: the row keeps it; the engine gets it
        # when the core accepts "newer".
        item = _add_local_file(fx)
        item.task_ids = ["task-missing"]
        with mock.patch.object(tk_main.messagebox, "showwarning"), \
                mock.patch.object(tk_main.messagebox, "showerror"):
            fx.app._set_item_conflict_policy(item.id, "newer")
        assert item.conflict_policy_override == "newer"
        assert "仅更新较新" in fx.app._queue_status_text(item), \
            f"状态列应显示仅更新较新：{fx.app._queue_status_text(item)}"
        if _core_accepts_newer(fx.app):
            assert fx.app.engine.set_conflict_policy("newer") == "newer"
            fx.app.engine.set_conflict_policy("rename")
        else:
            print(_core_note(fx.app, "newer") +
                  " engine still clamps newer to rename")
        print("PASS M6 '仅更新较新' in global + per-task menus")
    finally:
        fx.close()

def test_m7_queue_reorder():
    """B-M7: 队列上移/下移/移到顶部（调 engine.move_task）+ 快捷键。"""
    fx = Fixture()
    try:
        a = _add_local_file(fx, "a.txt")
        b = _add_local_file(fx, "b.txt")
        c = _add_local_file(fx, "c.txt")
        if not _core_has(fx.app, "move_task"):
            print(_core_note(fx.app, "move_task") +
                  " engine order checked via a stubbed move_task")
        # Stub the contract: the UI must call move_task and reorder
        # its own list to match.
        calls = []
        fx.app.engine.move_task = lambda tid, direction: (
            calls.append((tid, direction)), True)[1]
        a.task_ids = ["t-a"]
        b.task_ids = ["t-b"]
        c.task_ids = ["t-c"]
        assert fx.app._move_queue_item(b.id, "up")
        assert [i.id for i in fx.app.local_files] == [b.id, a.id, c.id], \
            f"上移后顺序不对：{[i.id for i in fx.app.local_files]}"
        assert calls[-1] == ("t-b", "up"), calls
        assert fx.app._move_queue_item(b.id, "down")
        assert [i.id for i in fx.app.local_files] == [a.id, b.id, c.id]
        assert fx.app._move_queue_item(c.id, "top")
        assert [i.id for i in fx.app.local_files] == [c.id, a.id, b.id]
        # Keyboard: Ctrl+Down on the focused row moves it down.
        fx.app.queue_tree.focus(c.id)
        fx.pump(0.1)
        fx.app._on_queue_reorder_key(
            types.SimpleNamespace(keysym="Down", state=0x0004))
        assert [i.id for i in fx.app.local_files] == [a.id, c.id, b.id]
        # A running row cannot move.
        c.status = "uploading"
        assert not fx.app._move_queue_item(c.id, "up")
        # Real engine (when the core landed move_task): waiting tasks
        # placed straight into the device queue — no worker started,
        # so the order check is deterministic.
        del fx.app.engine.move_task  # un-shadow the real method
        if _core_has(fx.app, "move_task"):
            device = _set_active(fx)
            q = fx.app.engine.device_queues.setdefault(device.id, queue.Queue())
            tids = ["t-x", "t-y", "t-z"]
            for tid in tids:
                task = TransferTask(task_id=tid, direction="upload",
                                    device_id=device.id,
                                    device_name=device.display_name,
                                    local_path=f"/tmp/{tid}", remote_path=tid,
                                    size=10)
                task.status = "等待"
                fx.app.engine.tasks[tid] = task
                q.put(task)
            x = _add_local_file(fx, "x.txt")
            y = _add_local_file(fx, "y.txt")
            z = _add_local_file(fx, "z.txt")
            x.task_ids, y.task_ids, z.task_ids = ["t-x"], ["t-y"], ["t-z"]
            assert fx.app._move_queue_item(y.id, "up")
            engine_order = [t.task_id for t in list(q.queue)]
            assert engine_order == ["t-y", "t-x", "t-z"], \
                f"引擎队列顺序应跟着变：{engine_order}"
        else:
            print(_core_note(fx.app, "move_task") +
                  " real engine order not checked")
        print("PASS M7 queue reorder up/down/top + keyboard")
    finally:
        fx.close()


def test_m8_history_filters():
    """B-M8: 历史按文件名搜索 + 结果筛选（成功/失败/跳过）+ 设备筛选。"""
    fx = Fixture()
    try:
        d1 = _device("10")
        d2 = _device("11")
        fx.app.devices = [d1, d2]
        fx.app.show_history()
        fx.pump(0.3)
        # Wait for the background loader to finish (empty table) before
        # injecting test records, or its late populate would wipe them.
        assert fx.wait_until(
            lambda: fx.app._history_tree is not None and any(
                "暂无历史记录" in str(
                    fx.app._history_tree.item(i, "values"))
                for i in fx.app._history_tree.get_children())), \
            "历史窗口初始加载没有完成"
        records = [
            HistoryRecord(timestamp=1700000000.0, direction="upload",
                          device_id=d1.id, device_name=d1.display_name,
                          file_name="photo_a.jpg", size=100, status="完成",
                          error=""),
            HistoryRecord(timestamp=1700000001.0, direction="download",
                          device_id=d1.id, device_name=d1.display_name,
                          file_name="doc_b.pdf", size=200, status="失败",
                          error="断线"),
            HistoryRecord(timestamp=1700000002.0, direction="upload",
                          device_id=d2.id, device_name=d2.display_name,
                          file_name="photo_c.jpg", size=300, status="已跳过",
                          error=""),
        ]
        fx.app._populate_history(records)
        fx.pump(0.2)
        tree = fx.app._history_tree
        assert tree is not None
        assert len(tree.get_children()) == 3, "应先有 3 条"
        # Filename search.
        fx.app._history_search_var.set("photo")
        fx.pump(0.2)
        assert len(tree.get_children()) == 2, \
            f"搜 photo 应剩 2 条：{tree.get_children()}"
        fx.app._history_search_var.set("")
        # Status filter.
        fx.app._history_status_var.set("失败")
        fx.app._apply_history_filter()
        children = tree.get_children()
        assert len(children) == 1, f"失败筛选应剩 1 条：{children}"
        assert "doc_b.pdf" in tree.item(children[0], "values"), \
            "失败筛选应剩 doc_b.pdf"
        # Device filter.
        fx.app._history_status_var.set("全部")
        fx.app._history_device_var.set(d2.display_name)
        fx.app._apply_history_filter()
        children = tree.get_children()
        assert len(children) == 1, f"设备筛选应剩 1 条：{children}"
        assert "photo_c.jpg" in tree.item(children[0], "values")
        print("PASS M8 history search + status + device filters")
    finally:
        fx.close()


def test_m9_device_export_import():
    """B-M9: 导出 devices.json 密码留空并明说；导入校验/去重/
    缺密码标“需补密码”。"""
    fx = Fixture()
    try:
        d1 = _device("10")
        d1.name = "客厅手机"
        d1.username = "user1"
        d1.password = "secret1"
        fx.app.devices = [d1]
        export_path = fx.tmp / "devices_export.json"
        with mock.patch.object(tk_main.filedialog, "asksaveasfilename",
                               return_value=str(export_path)), \
                mock.patch.object(tk_main.messagebox, "showinfo") as info:
            fx.app._export_devices()
        assert export_path.exists(), "导出文件没生成"
        data = json.loads(export_path.read_text(encoding="utf-8"))
        assert data["devices"][0]["password"] == "", "导出密码必须留空"
        assert data["devices"][0]["username"] == "user1"
        assert "密码不导出，需重填" in str(info.call_args), \
            f"导出后应明说密码不导出：{info.call_args}"
        # Import: one duplicate (same host+port), one new without
        # a password, one broken entry.
        import_data = {"version": 1, "devices": [
            {"name": "客厅手机", "prefix": "192.168.101.",
             "host_suffix": "10", "port": 2121, "enabled": True,
             "username": "user1", "password": "", "group": "",
             "pinned": False, "note": ""},
            {"name": "卧室手机", "prefix": "192.168.101.",
             "host_suffix": "20", "port": 2121, "enabled": True,
             "username": "", "password": "", "group": "",
             "pinned": False, "note": ""},
            {"name": "坏的", "prefix": "not-an-ip",
             "host_suffix": "999", "port": 2121},
        ]}
        import_path = fx.tmp / "import.json"
        import_path.write_text(json.dumps(import_data), encoding="utf-8")
        with mock.patch.object(tk_main.filedialog, "askopenfilename",
                               return_value=str(import_path)), \
                mock.patch.object(tk_main.messagebox, "showinfo") as info:
            fx.app._import_devices()
        assert len(fx.app.devices) == 2, \
            f"应新增 1 台（去重 1 台，坏 1 台）：{len(fx.app.devices)}"
        new = next(d for d in fx.app.devices if d.host_suffix == "20")
        assert "需补密码" in (new.note or ""), \
            f"缺密码的设备应标需补密码：{new.note!r}"
        assert "新增 1 台" in str(info.call_args) and \
            "跳过 1 台" in str(info.call_args), \
            f"导入汇总应对得上：{info.call_args}"
        print("PASS M9 device export (no passwords) + import dedupe")
    finally:
        fx.close()


def test_m10_disk_space_checks():
    """B-M10: 下载空间不够提前拦并报还缺多少；上传空间不够拦，
    探不到只提示“未知”不拦。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.devices = [device]
        fx.app.device_vars[device.id] = tk.BooleanVar(value=True)
        # --- download: not enough disk -> blocked, enqueue never runs.
        fx.app.remote_files = [RemoteFile(name="big.bin", size=10 ** 9)]
        fx.app.file_checked = {"big.bin": True}
        fx.app._rebuild_remote_table()
        enqueued = []
        fx.app.engine.enqueue_downloads = lambda files, d, **kw: (
            enqueued.extend(files), len(files))[1]
        with mock.patch.object(fx.app, "_check_free_space",
                               return_value=(False, 100, 10 ** 9 - 100)), \
                mock.patch.object(tk_main.messagebox, "showerror") as err:
            fx.app.download_selected()
            assert err.called, "空间不够应弹错"
            assert "还缺" in str(err.call_args), \
                f"应报还缺多少：{err.call_args}"
        assert not enqueued, "空间不够时不应入队"
        # --- upload: phone free space known and too small -> blocked.
        item = _add_local_file(fx, "up.bin", size=10 ** 6)
        fx.app._free_space_bytes = 100
        with mock.patch.object(tk_main.messagebox, "showerror") as err:
            fx.app.upload_from_queue()
            assert err.called, "手机空间不够应弹错"
            assert "还缺" in str(err.call_args), \
                f"上传也应报还缺多少：{err.call_args}"
        assert not item.task_ids, "手机空间不够时不应入队"
        # --- upload: free space unknown -> warn "未知", do not block.
        fx.app._free_space_bytes = None
        with mock.patch.object(tk_main.messagebox, "showerror") as err:
            fx.app.upload_from_queue()
            assert not err.called, "未知空间时不应拦"
        assert item.task_ids, "未知空间时应照常入队"
        assert "未知" in " ".join(fx.app._recent_notices), \
            f"未知空间时应提示未知：{list(fx.app._recent_notices)}"
        print("PASS M10 disk-space checks (download + upload)")
    finally:
        fx.close()

def test_s2_per_device_speed_limit():
    """C-S2: 设备对话框单设备限速（0 = 跟随全局），存到
    Device.speed_limit_kbps；核心支持持久化时重载仍在。"""
    fx = Fixture()
    try:
        fx.app._device_dialog(None)
        fx.pump(0.3)
        wins = _toplevels(fx.root)
        assert wins, "设备对话框没有打开"
        dlg = wins[0]
        entries = _find_entries(dlg)
        # Entry order: name, suffix, port, username, password,
        # group, note, [speed] — speed is last.
        assert len(entries) >= 8, f"设备对话框应有 8 个输入框：{len(entries)}"
        _set_entry(entries[0], "测速机")
        _set_entry(entries[1], "10")
        _set_entry(entries[-1], "500")
        save = _find_button(dlg, "保存")
        assert save is not None
        with mock.patch.object(tk_main.messagebox, "showwarning") as warned:
            save.invoke()
            fx.pump(0.5)
            assert not warned.called, f"保存不应警告：{warned.call_args}"
        assert not dlg.winfo_exists(), "保存后对话框应关闭"
        device = next(d for d in fx.app.devices if d.name == "测速机")
        assert getattr(device, "speed_limit_kbps", 0) == 500, \
            f"单设备限速应存到设备上：{getattr(device, 'speed_limit_kbps', None)!r}"
        if _core_has_device_speed():
            reloaded = ConfigManager(fx.data_dir / "devices.json").load()
            again = next(d for d in reloaded if d.name == "测速机")
            assert getattr(again, "speed_limit_kbps", 0) == 500, \
                "核心支持持久化时重载后限速应仍在"
        else:
            print(_core_note(fx.app, "Device.speed_limit_kbps") +
                  " value kept on the live object only")
        print("PASS S2 per-device speed limit in device dialog")
    finally:
        fx.close()


def test_s3_type_filter():
    """C-S3: 远程按类型筛选（图片/视频/安装包/文档），与搜索叠加。"""
    fx = Fixture()
    try:
        fx.app.remote_files = [
            RemoteFile(name="a.jpg", size=10),
            RemoteFile(name="b.mp4", size=20),
            RemoteFile(name="c.apk", size=30),
            RemoteFile(name="d.pdf", size=40),
            RemoteFile(name="e.txt", size=50),
            RemoteFile(name="照片", size=0, is_dir=True),
        ]
        fx.app.file_checked = {}
        fx.app._rebuild_remote_table()
        assert len(fx.app.file_tree.get_children()) == 6
        fx.app._remote_type_var.set("图片")
        fx.app._on_type_filter_changed()
        assert fx.app.file_tree.get_children() == ("a.jpg", "照片"), \
            f"图片筛选应剩 a.jpg + 文件夹：{fx.app.file_tree.get_children()}"
        fx.app._remote_type_var.set("安装包")
        fx.app._on_type_filter_changed()
        assert fx.app.file_tree.get_children() == ("c.apk", "照片"), \
            f"安装包筛选应剩 c.apk + 文件夹：{fx.app.file_tree.get_children()}"
        # Stacks with the search box: type + query together.
        fx.app._remote_type_var.set("图片")
        fx.app._on_type_filter_changed()
        fx.app.search_var.set("a")
        fx.app._rebuild_remote_table()
        assert fx.app.file_tree.get_children() == ("a.jpg",), \
            f"类型 + 搜索叠加应剩 a.jpg：{fx.app.file_tree.get_children()}"
        print("PASS S3 remote type filter stacks with search")
    finally:
        fx.close()


def test_s4_log_viewer():
    """C-S4: 应用内日志查看器 — 看尾部、按级别筛、可复制。"""
    fx = Fixture()
    try:
        log_dir = fx.data_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "winftpx.log").write_text(
            "2026-11-29 10:00:00.001 INFO main hello\n"
            "2026-11-29 10:00:01.002 WARNING main watch out\n"
            "2026-11-29 10:00:02.003 ERROR main boom\n"
            "2026-11-29 10:00:03.004 INFO main bye\n",
            encoding="utf-8")
        assert "boom" in fx.app._read_log_tail("ERROR")
        assert "hello" not in fx.app._read_log_tail("ERROR")
        assert "watch out" in fx.app._read_log_tail("WARNING")
        assert "hello" in fx.app._read_log_tail("")
        fx.app._open_log_viewer()
        fx.pump(0.3)
        wins = [w for w in _toplevels(fx.root) if w.title() == "应用日志"]
        assert wins, "日志查看器没有打开"
        dlg = wins[0]
        assert "winftpx.log" in " ".join(_find_labels(dlg)), \
            "日志查看器应显示日志文件路径"
        print("PASS S4 in-app log viewer (tail + level filter)")
    finally:
        fx.close()


def test_s5_multi_prefix_scan():
    """C-S5: 多网段一次扫完 — 记住的网段可勾选，一趟全扫。"""
    fx = Fixture()
    try:
        fx.app._scan_prefix_history = ["192.168.101.", "192.168.5."]
        fx.app.config_manager.settings["scan_prefix_history"] = \
            list(fx.app._scan_prefix_history)
        fx.app._open_lan_scan_dialog()
        fx.pump(0.3)
        scanned = []
        with mock.patch.object(
                tk_main, "scan_lan_ftp",
                lambda **kw: scanned.append(kw["prefix"]) or []):
            # Check the extra prefix (the main one is 192.168.101.).
            for prefix, var in fx.app._lan_scan_prefix_vars:
                if prefix == "192.168.5.":
                    var.set(True)
            fx.app._start_lan_scan()
            assert fx.wait_until(
                lambda: not fx.app._lan_scan_state.get("running", True)), \
                "扫描没有结束"
        assert scanned == ["192.168.101.", "192.168.5."], \
            f"应一趟扫完两个网段：{scanned}"
        assert fx.app._lan_scan_state.get("total_hosts") == 510, \
            f"总主机数应为 510：{fx.app._lan_scan_state.get('total_hosts')}"
        print("PASS S5 multi-prefix scan in one run")
    finally:
        fx.close()


def test_s6_custom_scan_ports():
    """C-S6: 扫描自定义端口列表（默认 2121、21），记住端口列表。"""
    fx = Fixture()
    try:
        assert fx.app._parse_scan_ports("2121, 21") == (2121, 21)
        assert fx.app._parse_scan_ports("2121,2121, 9999") == (2121, 9999)
        assert fx.app._parse_scan_ports("abc") is None
        assert fx.app._parse_scan_ports("0") is None
        assert fx.app._parse_scan_ports("70000") is None
        fx.app._open_lan_scan_dialog()
        fx.pump(0.3)
        used_ports = []
        with mock.patch.object(
                tk_main, "scan_lan_ftp",
                lambda **kw: used_ports.append(kw["ports"]) or []):
            fx.app._lan_scan_port_var.set("2121, 9999")
            fx.app._start_lan_scan()
            assert fx.wait_until(
                lambda: not fx.app._lan_scan_state.get("running", True)), \
                "扫描没有结束"
        assert used_ports == [(2121, 9999)], f"应按自定义端口扫：{used_ports}"
        assert fx.app._scan_port_history[0] == "2121, 9999", \
            f"端口列表应记住：{fx.app._scan_port_history}"
        # Invalid ports are refused, not scanned.
        with mock.patch.object(tk_main.messagebox, "showwarning") as warned:
            fx.app._lan_scan_port_var.set("abc")
            fx.app._start_lan_scan()
            fx.pump(0.2)
            assert warned.called, "无效端口应警告"
        print("PASS S6 custom scan ports parsed + remembered")
    finally:
        fx.close()


def test_s7_search_match_path():
    """C-S7: 搜索框“含路径”开关 -> search_remote(match_path=True)。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        conn = mock.MagicMock()
        conn.search_remote = mock.MagicMock(return_value=([], False))
        fx.app.connections.get = lambda did: conn
        fx.app.search_var.set("照片")
        fx.app._search_recursive_var.set(True)
        fx.app.search_match_path_var.set(True)
        fx.app._on_search_match_path_changed()
        assert fx.wait_until(lambda: conn.search_remote.called), \
            "含路径搜索没调 search_remote"
        args, kwargs = conn.search_remote.call_args
        assert kwargs.get("match_path") is True, \
            f"含路径开时应传 match_path=True：{kwargs}"
        conn.search_remote.reset_mock()
        fx.app.search_match_path_var.set(False)
        fx.app._on_search_match_path_changed()
        assert fx.wait_until(lambda: conn.search_remote.called), \
            "关掉含路径后搜索没调 search_remote"
        _, kwargs = conn.search_remote.call_args
        assert kwargs.get("match_path") is False, \
            f"含路径关时应传 match_path=False：{kwargs}"
        print("PASS S7 search match-path switch")
    finally:
        fx.close()


def test_s8_multilevel_folder():
    """C-S8: 新建多级文件夹 a/b/c 一次建好。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        calls = []
        fx.app.engine.create_remote_folder = lambda d, rel: calls.append(rel)
        with mock.patch.object(tk_main.simpledialog, "askstring",
                               return_value="a/b/c"):
            fx.app._new_remote_folder()
        assert calls == ["a/b/c"], f"应一次建 a/b/c：{calls}"
        # ".." and empty segments are rejected, not created.
        with mock.patch.object(tk_main.simpledialog, "askstring",
                               return_value="../x"), \
                mock.patch.object(tk_main.messagebox, "showwarning") as warned:
            fx.app._new_remote_folder()
            assert warned.called, "含 .. 的路径应警告"
        assert calls == ["a/b/c"], "无效路径不应创建"
        print("PASS S8 multi-level folder creation")
    finally:
        fx.close()


def test_s9_shortcuts():
    """C-S9: F5 刷新远程列表、Ctrl+F 聚焦搜索框。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        refreshed = []
        fx.app.refresh_active_device = lambda: refreshed.append(True)
        fx.app.file_tree.focus_set()
        fx.pump(0.1)
        fx.app.file_tree.event_generate("<F5>")
        fx.pump(0.2)
        assert refreshed, "F5 应刷新远程列表"
        # Ctrl+F focuses the search entry (from a non-input widget).
        fx.app.queue_tree.focus_set()
        fx.pump(0.1)
        result = fx.app._on_focus_search_key(
            types.SimpleNamespace(keys="f"))
        assert result == "break"
        assert fx.root.focus_get() == fx.app.search_entry, \
            "Ctrl+F 应聚焦搜索框"
        # ... but not when the user is already typing in an input.
        entry = tk.Entry(fx.root)
        entry.pack()
        entry.focus_set()
        fx.pump(0.1)
        assert fx.app._on_focus_search_key(
            types.SimpleNamespace(keys="f")) is None, \
            "在输入框里 Ctrl+F 不应抢焦点"
        print("PASS S9 F5 refresh + Ctrl+F focuses search")
    finally:
        fx.close()

def test_space_toggles_folder_row():
    """v7 integration: Space toggles a folder row too (v6 D-9 made
    folders checkable for whole-folder download, but the Space key
    still excluded them)."""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.remote_files = [
            RemoteFile(name="照片", is_dir=True),
            RemoteFile(name="a.txt", size=10),
        ]
        fx.app.file_checked = {}
        fx.app._rebuild_remote_table()
        fx.pump(0.1)
        children = fx.app.file_tree.get_children()
        assert len(children) == 2, children
        fx.app.file_tree.focus(children[0])
        fx.pump(0.1)
        fx.app._on_remote_key(
            types.SimpleNamespace(keysym="space", state=0))
        assert fx.app.file_checked.get("照片") is True, \
            "空格应勾选文件夹行"
        fx.app._on_remote_key(
            types.SimpleNamespace(keysym="space", state=0))
        assert fx.app.file_checked.get("照片") is False, \
            "再按空格应取消勾选"
        print("PASS Space toggles folder row")
    finally:
        fx.close()


def test_d_p2_6_paths_precomputed_on_gui_thread():
    """D-P2-6: 批量移动先在 GUI 线程算好完整源/目标路径，
    再交给 worker；调用后立刻切目录也不影响已算好的路径。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.current_remote_dir = REMOTE_ROOT + "照片/"
        fx.app.remote_files = [RemoteFile(name="a.txt", size=10)]
        calls = []
        fx.app.engine.move_remote = lambda d, old, new: calls.append((old, new))
        fx.app.refresh_active_device = lambda: None
        targets = [RemoteFile(name="a.txt", size=10)]
        fx.app._run_remote_move(targets, device, "归档", fx.app.engine.move_remote)
        # Navigate away immediately — the worker must still use the
        # paths computed on the GUI thread before the call.
        fx.app.current_remote_dir = REMOTE_ROOT + "别的目录/"
        assert fx.wait_until(lambda: len(calls) >= 1), "move_remote 没被调用"
        old, new = calls[0]
        assert old == REMOTE_ROOT + "照片/a.txt", f"源路径应用调用时目录：{old}"
        assert new == REMOTE_ROOT + "照片/归档/a.txt", f"目标路径应用调用时目录：{new}"
        print("PASS D-P2-6 batch paths precomputed on GUI thread")
    finally:
        fx.close()


def test_d_p2_7_settings_ranges():
    """D-P2-7: temp_max_age_days 上限 30 -> 365；另补
    trash_max_age_days / trash_max_total_bytes / stall_timeout_seconds。"""
    fx = Fixture()
    try:
        assert fx.app._temp_max_age_days() == 7  # default
        fx.app.config_manager.temp_max_age_days = 400
        assert fx.app._temp_max_age_days() == 365, \
            f"临时过期天数应钳到 365：{fx.app._temp_max_age_days()}"
        fx.app._settings_dialog()
        fx.pump(0.3)
        wins = _toplevels(fx.root)
        assert wins, "设置对话框没有打开"
        dlg = wins[0]
        labels = " ".join(_find_labels(dlg))
        assert "1–365 天" in labels, f"临时天数标签应为 1–365 天：{labels}"
        assert "回收站备份保留天数" in labels, "应有回收站保留天数设置"
        assert "回收站总大小上限" in labels, "应有回收站大小上限设置"
        assert "传输停滞超时" in labels, "应有停滞超时设置"
        entries = _find_entries(dlg)
        # Order: parallel, interval, speed, retry, backoff, flush,
        # ttl, age, [trash age, trash GB, stall].
        assert len(entries) >= 11, f"设置应有 11 个输入框：{len(entries)}"
        _set_entry(entries[7], "400")   # temp age -> clamped to 365
        _set_entry(entries[8], "90")    # trash age
        _set_entry(entries[9], "5")     # trash GB
        _set_entry(entries[10], "60")   # stall timeout
        save = _find_button(dlg, "保存")
        assert save is not None
        with mock.patch.object(tk_main.messagebox, "showwarning"):
            save.invoke()
            fx.pump(0.5)
        assert fx.app.config_manager.temp_max_age_days == 365, \
            f"400 应钳到 365：{fx.app.config_manager.temp_max_age_days}"
        assert fx.app._trash_max_age_days() == 90
        assert fx.app._trash_max_total_bytes() == 5 * 1024 ** 3
        assert fx.app._cfg_int("stall_timeout_seconds", 30) == 60
        print("PASS D-P2-7 settings ranges (365 + trash + stall)")
    finally:
        fx.close()


def test_d_p2_9_batch_includes_folders():
    """D-P2-9: 批量重命名/移动支持文件夹；移动对话框默认目标为空。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.remote_files = [RemoteFile(name="a.txt", size=10),
                               RemoteFile(name="子目录", size=0, is_dir=True)]
        fx.app.file_checked = {"a.txt": True, "子目录": True}
        fx.app._rebuild_remote_table()
        checked = fx.app._checked_remote_files()
        assert len(checked) == 2 and any(f.is_dir for f in checked), \
            f"勾选应含文件夹：{[f.name for f in checked]}"
        # Batch rename renames the folder too.
        calls = []
        fx.app.engine.rename_remote = lambda d, old, new: calls.append((old, new))
        fx.app.refresh_active_device = lambda: None
        fx.app._run_batch_rename(
            checked, dict(prefix="P_", suffix="", find="", replace="",
                          digits=2), numbered=True)
        assert fx.wait_until(lambda: len(calls) >= 2), \
            f"批量重命名应调 2 次（含文件夹）：{calls}"
        assert any("子目录" in old for old, _ in calls), \
            f"文件夹也应被重命名：{calls}"
        # Move dialog defaults to an empty target.
        fx.app._move_remote_selected()
        fx.pump(0.3)
        wins = _toplevels(fx.root)
        assert wins, "移动对话框没有打开"
        dlg = wins[0]
        combos = _find_comboboxes(dlg)
        assert combos, "移动对话框没有目标下拉"
        assert combos[0].get() == "", \
            f"默认目标应为空，不再是首个子文件夹：{combos[0].get()!r}"
        dlg.destroy()
        print("PASS D-P2-9 batch ops include folders, move default empty")
    finally:
        fx.close()


def test_d_p2_10_trash_per_item_and_resume_unchecked():
    """D-P2-10: 回收站按条删除；无选中时提示“请先选择一条备份”；
    恢复后不置为已勾选（与 Qt 对齐）。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        deleted = []
        fx.app.engine.list_trash = lambda: [{
            "trash_id": "tid-1", "device_name": "手机",
            "device_id": device.id, "file_count": 1,
            "total_size": 10, "created_at": time.time()}]
        fx.app.engine.delete_trash = lambda tid: deleted.append(tid)
        fx.app.engine.restore_trash = lambda tid: True
        fx.app._open_trash_dialog()
        fx.pump(0.3)
        wins = [w for w in _toplevels(fx.root) if w.title() == "回收站"]
        assert wins, "回收站对话框没有打开"
        dlg = wins[0]
        delete_btn = _find_button(dlg, "删除选中")
        restore_btn = _find_button(dlg, "还原选中")
        assert delete_btn is not None and restore_btn is not None, \
            "回收站应有“删除选中”和“还原选中”"
        # No selection -> prompt, no delete.
        with mock.patch.object(tk_main.messagebox, "showinfo") as info:
            delete_btn.invoke()
            assert info.called, "无选中删时应提示"
            assert "请先选择一条备份" in str(info.call_args), \
                f"提示应为请先选择一条备份：{info.call_args}"
        assert deleted == [], "无选中时不应删除"
        with mock.patch.object(tk_main.messagebox, "showinfo") as info:
            restore_btn.invoke()
            assert info.called, "无选中还原时应提示"
            assert "请先选择一条备份" in str(info.call_args)
        # Select one -> per-item delete works.
        tree = _find_tree(dlg)
        tree.selection_set("tid-1")
        with mock.patch.object(tk_main.messagebox, "askyesno",
                               return_value=True):
            delete_btn.invoke()
        assert deleted == ["tid-1"], f"按条删除应删 tid-1：{deleted}"
        # Resume does NOT check the row (Qt parity).
        item = _add_local_file(fx, "r.txt", status="paused")
        item.checked = False
        item.task_ids = ["t-r"]
        fx.app.engine.resume_task = lambda tid: True
        fx.app._resume_local_item(item.id)
        assert item.status == "pending"
        assert item.checked is False, "恢复后不应置为已勾选"
        print("PASS D-P2-10 trash per-item delete + resume unchecked")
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
    print(f"{len(TESTS) - failed}/{len(TESTS)} v7 Tk smoke tests passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
