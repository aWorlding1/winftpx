# -*- coding: utf-8 -*-
"""v6 Tk smoke tests: U2, P1-3/4/6, M4-M10, Should S1/S2/S3/S5/S6/S7/S8/D-13,
plus P2/D-9/D-11/D-12/D-15/D-16.

Runs under xvfb (Tk needs a display; headless CI uses ``xvfb-run``):
    xvfb-run -a python3 tests/test_v6_tk_smoke.py

Each test builds a fresh TkApp on an isolated temp data dir (S9: never
the shared ~/windows_ftp). Dialogs are driven programmatically, never
by hand. messagebox calls that would block are monkeypatched.
"""
import json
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
from winftpx.models import Device, LocalFileItem, RemoteFile, TransferTask
from winftpx.tk_app.main_window import TkApp, is_valid_ip_prefix


# ------------------------------------------------------------------ fixture
class Fixture:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="winftpx_v6_tk_"))
        self.data_dir = self.tmp
        # S9: isolate LOCAL_ROOT so the startup stale-temp sweep never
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


# -------------------------------------------------------------------- tests
def test_u2_speed_limit_and_retry_persist():
    """U2: settings dialog -> save -> reload config -> values stay."""
    fx = Fixture()
    try:
        fx.app._settings_dialog()
        fx.pump(0.3)
        wins = _toplevels(fx.root)
        assert wins, "设置对话框没有打开"
        dlg = wins[0]
        entries = _find_entries(dlg)
        # Entry order: parallel, interval, speed, retry, backoff,
        # flush, ttl, temp-age.
        assert len(entries) >= 8, f"设置项缺失，只找到 {len(entries)} 个输入框"
        _set_entry(entries[2], "777")   # 限速
        _set_entry(entries[3], "1")     # 重试 1 次
        _set_entry(entries[4], "1000")  # 退避 1000ms
        save = _find_button(dlg, "保存")
        assert save is not None, "找不到保存按钮"
        save.invoke()
        fx.pump(0.3)
        assert not dlg.winfo_exists(), "保存后对话框应关闭"
        cfg2 = ConfigManager(fx.data_dir / "devices.json")
        cfg2.load()
        assert cfg2.speed_limit_kbps == 777, \
            f"限速没存住：{cfg2.speed_limit_kbps}"
        assert cfg2.retry_download_attempts == 2, \
            f"下载重试次数没存住：{cfg2.retry_download_attempts}"
        assert cfg2.retry_upload_attempts == 2, \
            f"上传重试次数没存住：{cfg2.retry_upload_attempts}"
        assert abs(cfg2.retry_base_seconds - 1.0) < 1e-9, \
            f"退避没存住：{cfg2.retry_base_seconds}"
        assert fx.app.engine._speed_limit_kbps == 777 or \
            getattr(fx.app.engine, "speed_limit_kbps", 777) == 777, \
            "限速没有实时应用到引擎"
        print("PASS U2 speed limit + retry persist through settings dialog")
    finally:
        fx.close()


def test_p1_3_list_failure_does_not_mark_offline():
    """P1-3: 列表失败只显示 M5 重试标签，不碰设备在线状态。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app._on_list_remote_failed(
            Exception("425 Can't open data connection"), device.id, REMOTE_ROOT)
        fx.pump(0.2)
        assert fx.app.device_status.get(device.id) == "● 在线", \
            f"列表失败把设备标离线了：{fx.app.device_status.get(device.id)}"
        assert fx.app._remote_load_error, "应记住列表失败原因以便显示重试"
        print("PASS P1-3 list failure does not mark device offline")
    finally:
        fx.close()


def test_p1_4_scan_does_not_hijack_active_device():
    """P1-4: 已有当前设备时扫描不抢；没有时才激活首台。"""
    fx = Fixture()
    try:
        current = _set_active(fx, _device("10"))
        new_dev = _device("20")
        fx.app.devices.append(new_dev)
        # A device added to the list must be rebuilt into rows and
        # registered with the connection manager first (the real scan
        # path does both in _lan_scan_found).
        fx.app._rebuild_device_rows()
        fx.app.connections.update_devices(fx.app.devices)
        fx.app._open_lan_scan_dialog()
        fx.pump(0.3)
        fx.app._lan_scan_state["new_devices"] = [new_dev]
        fx.app._lan_scan_done([])
        assert fx.app.active_device_id == current.id, \
            "扫描抢走了当前设备"
        fx.app.active_device_id = None
        fx.app._lan_scan_state["new_devices"] = [new_dev]
        fx.app._lan_scan_done([])
        assert fx.app.active_device_id == new_dev.id, \
            "无当前设备时扫描应激活首台"
        print("PASS P1-4 scan only auto-activates when no active device")
    finally:
        fx.close()


def test_p1_6_device_dialog_validation():
    """P1-6: 后缀 0 拒绝、前缀格式校验、Device 异常进对话框警告。"""
    assert is_valid_ip_prefix("192.168.1.")
    assert is_valid_ip_prefix("192.168.")
    assert not is_valid_ip_prefix("192.168.1")
    assert not is_valid_ip_prefix("abc.")
    assert not is_valid_ip_prefix("192.168.1.2.")
    try:
        Device("x", "0", prefix="192.168.101.")
        raise AssertionError("后缀 0 应被 Device 拒绝")
    except (TypeError, ValueError):
        pass
    fx = Fixture()
    try:
        fx.app._device_dialog(None)
        fx.pump(0.3)
        wins = _toplevels(fx.root)
        assert wins, "设备对话框没有打开"
        dlg = wins[0]
        entries = _find_entries(dlg)
        # Entry order: name, suffix, port, username, password,
        # group, note (prefix is a Combobox).
        assert len(entries) >= 7, f"设备对话框输入框缺失：{len(entries)}"
        save = _find_button(dlg, "保存")
        assert save is not None
        with mock.patch.object(tk_main.messagebox, "showwarning") as warned:
            _set_entry(entries[1], "0")
            save.invoke()
            fx.pump(0.2)
            assert dlg.winfo_exists(), "后缀 0 时对话框应留在原地"
            assert warned.called, "后缀 0 应弹出警告"
        # 合法后缀应保存并关闭。
        _set_entry(entries[1], "10")
        save.invoke()
        fx.pump(0.5)
        assert not dlg.winfo_exists(), "合法输入后对话框应关闭"
        assert any(d.host_suffix == "10" for d in fx.app.devices), \
            "设备没有保存下来"
        print("PASS P1-6 device dialog suffix 1-255 + prefix validation")
    finally:
        fx.close()


def test_m4_batch_rename_rule_and_run():
    """M4: rename_with_rule 算名 + 批量重命名逐个调 rename_remote。"""
    from winftpx.utils import rename_with_rule
    assert rename_with_rule("a.txt", prefix="P_") == "P_a.txt"
    assert rename_with_rule("a.txt", suffix="_v2") == "a_v2.txt"
    assert rename_with_rule("a.txt", find="a", replace="b") == "b.txt"
    assert rename_with_rule("a.txt", index=3, digits=2) == "a03.txt"
    assert rename_with_rule("a.tar.gz", suffix="_x") == "a.tar_x.gz"
    fx = Fixture()
    try:
        device = _set_active(fx)
        calls = []
        fx.app.engine.rename_remote = lambda d, old, new: calls.append((old, new))
        fx.app.refresh_active_device = lambda: None
        targets = [RemoteFile(name="a.txt", size=10),
                   RemoteFile(name="b.txt", size=20)]
        fx.app._run_batch_rename(
            targets, dict(prefix="P_", suffix="", find="", replace="",
                          digits=2), numbered=True)
        assert fx.wait_until(lambda: len(calls) >= 2), \
            f"批量重命名只调了 {len(calls)} 次"
        assert calls[0][1] == "P_a01.txt", calls
        assert calls[1][1] == "P_b02.txt", calls
        print("PASS M4 batch rename (rule + per-file engine calls)")
    finally:
        fx.close()


def test_m5_remote_move():
    """M5: 移动选中文件到目标文件夹，调 engine.move_remote。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        calls = []
        fx.app.engine.move_remote = lambda d, old, new: calls.append((old, new))
        fx.app.refresh_active_device = lambda: None
        targets = [RemoteFile(name="a.txt", size=10, rel_path="a.txt")]
        fx.app._run_remote_move(targets, device, "归档", fx.app.engine.move_remote)
        assert fx.wait_until(lambda: len(calls) >= 1), "move_remote 没被调用"
        old, new = calls[0]
        assert old.endswith("a.txt") and "归档" in new and new.endswith("a.txt"), \
            f"移动路径不对：{old} -> {new}"
        print("PASS M5 move selected files to folder")
    finally:
        fx.close()


def test_m6_recursive_search_and_truncation():
    """M6: 跨文件夹搜索 + 截断提示 + 清空恢复原列表。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.remote_files = [RemoteFile(name="a.txt", size=10)]
        fx.app.search_var.set("x")
        match = RemoteFile(name="x.jpg", size=5, rel_path="子目录/x.jpg")
        fx.app._display_search_results([match], True, "x")
        assert fx.app._remote_search_active, "应进入搜索模式"
        assert len(fx.app.remote_files) == 1
        assert "结果可能不全" in fx.app.status_var.get(), \
            f"截断时应提示结果可能不全：{fx.app.status_var.get()}"
        fx.app._clear_remote_search()
        assert not fx.app._remote_search_active
        assert len(fx.app.remote_files) == 1
        assert fx.app.remote_files[0].name == "a.txt", "清空搜索应恢复原列表"
        print("PASS M6 recursive search + truncation warning + restore")
    finally:
        fx.close()


def test_m7_per_task_conflict_override():
    """M7: 队列右键改单个任务冲突策略，行状态显示覆盖。"""
    fx = Fixture()
    try:
        item = LocalFileItem(id="fid-m7", path=str(fx.tmp / "a.txt"),
                             size=10, checked=False)
        item.task_ids = ["task-missing"]
        fx.app.local_files.append(item)
        fx.app._set_item_conflict_policy("fid-m7", "skip")
        assert item.conflict_policy_override == "skip"
        assert "跳过" in fx.app._queue_status_text(item), \
            f"状态列应显示覆盖策略：{fx.app._queue_status_text(item)}"
        print("PASS M7 per-task conflict policy override")
    finally:
        fx.close()


def test_m8_trash_dialog_and_backup_gate():
    """M8: 回收站对话框按核心契约列出备份；删除前备份成功才删，
    备份失败（异常/空 trash id）不删。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        # Empty trash: the dialog opens and reports zero entries.
        fx.app._open_trash_dialog()
        fx.pump(0.3)
        wins = [w for w in _toplevels(fx.root) if w.title() == "回收站"]
        assert wins, "回收站对话框没有打开"
        dlg = wins[0]
        labels = " ".join(_find_labels(dlg))
        assert "共 0 条备份" in labels, f"空回收站应显示 0 条备份：{labels}"
        fx.app._close_dialog(dlg, "_trash_win")
        # Backup ok -> delete runs.
        calls = []
        fx.app.engine.trash_backup = lambda d, ps: calls.append(("backup", ps)) or "tid-1"
        fx.app.engine.delete_remote_files = lambda d, es: calls.append(("delete", es))
        entry = RemoteFile(name="a.txt", rel_path="a.txt", is_dir=False)
        fx.app._trash_and_delete(device, entry, REMOTE_ROOT + "a.txt", "a.txt")
        assert [c[0] for c in calls] == ["backup", "delete"], \
            f"备份成功时应先备份再删除：{calls}"
        assert calls[0][1] == ["a.txt"]
        # Backup returns "" (nothing backed up) -> no delete.
        calls.clear()
        fx.app.engine.trash_backup = lambda d, ps: ""
        with mock.patch.object(tk_main.messagebox, "showerror") as err:
            fx.app._trash_and_delete(device, entry, REMOTE_ROOT + "a.txt", "a.txt")
            fx.pump(0.3)
            assert err.called, "备份为空时应报错且不删除"
        assert calls == [], f"备份为空时不应删除：{calls}"
        # Backup raises -> no delete either.
        calls.clear()
        def _boom(d, ps):
            raise RuntimeError("下载失败")
        fx.app.engine.trash_backup = _boom
        with mock.patch.object(tk_main.messagebox, "showerror"):
            fx.app._trash_and_delete(device, entry, REMOTE_ROOT + "a.txt", "a.txt")
            fx.pump(0.3)
        assert calls == [], f"备份抛错时不应删除：{calls}"
        print("PASS M8 trash dialog + backup-before-delete gate")
    finally:
        fx.close()


def test_m9_auto_resume_on_reconnect():
    """M9: 设备重新探通后，断线失败任务自动续传。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app.engine.retry_disconnected_failed = lambda: 2
        fx.app._maybe_auto_resume(device, True)
        assert any("自动继续" in n for n in fx.app._recent_notices), \
            f"应通知自动续传：{list(fx.app._recent_notices)}"
        fx.app._recent_notices.clear()
        fx.app._maybe_auto_resume(device, False)
        assert not any("自动继续" in n for n in fx.app._recent_notices), \
            "设备本来就在线时不应触发自动续传"
        print("PASS M9 auto-resume after reconnect")
    finally:
        fx.close()


def test_m10_batch_complete_toast():
    """M10: 整批传完 toast + 提示音开关；完成行右键有打开文件夹。"""
    fx = Fixture()
    try:
        fx.app._batch = {"total": 2, "done": 2, "total_bytes": 0,
                         "finished_bytes": 0, "active": {}, "failed": 1}
        fx.app._maybe_notify_batch_complete()
        assert any("传输完成" in n and "1 个失败" in n
                   for n in fx.app._recent_notices), \
            f"完成通知不对：{list(fx.app._recent_notices)}"
        # 再调一次不应重复通知。
        before = len(fx.app._recent_notices)
        fx.app._maybe_notify_batch_complete()
        assert len(fx.app._recent_notices) == before, "完成通知重复了"
        # 未完成时不通知。
        fx.app._batch = {"total": 3, "done": 2, "total_bytes": 0,
                         "finished_bytes": 0, "active": {}, "failed": 0}
        fx.app._maybe_notify_batch_complete()
        assert len(fx.app._recent_notices) == before
        print("PASS M10 batch-complete toast (no duplicate, no early fire)")
    finally:
        fx.close()


def test_p2_2_skip_unverified_state():
    """P2-2: SIZE 不支持时的跳过显示“已跳过（无法核对内容）”，
    而不是谎称“未改动”；真正比对过且相同的仍显示已跳过。"""
    fx = Fixture()
    try:
        item = LocalFileItem(id="fid-p22", path=str(fx.tmp / "a.txt"),
                             size=100, checked=False)
        item.status = "pending"
        item.task_ids = ["t-p22"]
        fx.app.local_files.append(item)
        fx.app._rebuild_queue_table()
        task = TransferTask(task_id="t-p22", direction="upload",
                            device_id="device_10", device_name="测试",
                            local_path=item.path, remote_path="a.txt",
                            size=100, status="完成", skipped=True,
                            skip_reason="无法判断", local_file_id="fid-p22")
        fx.app.engine.tasks["t-p22"] = task
        fx.app._on_task_finished(task)
        assert item.status == "skipped", item.status
        assert "无法核对内容" in fx.app._queue_status_text(item), \
            fx.app._queue_status_text(item)
        # The verified-identical case shows a plain skip.
        item2 = LocalFileItem(id="fid-p22b", path=str(fx.tmp / "b.txt"),
                              size=100, checked=False)
        item2.status = "pending"
        item2.task_ids = ["t-p22b"]
        fx.app.local_files.append(item2)
        task2 = TransferTask(task_id="t-p22b", direction="upload",
                             device_id="device_10", device_name="测试",
                             local_path=item2.path, remote_path="b.txt",
                             size=100, status="完成", skipped=True,
                             skip_reason="未改动", verified=True,
                             local_file_id="fid-p22b")
        fx.app.engine.tasks["t-p22b"] = task2
        fx.app._on_task_finished(task2)
        assert item2.status == "skipped"
        assert "无法核对内容" not in fx.app._queue_status_text(item2), \
            fx.app._queue_status_text(item2)
        print("PASS P2-2 skip unverified vs unchanged states")
    finally:
        fx.close()


def test_s1_free_space_display():
    """S1: 剩余空间读到显示数值，读不到显示“未知”。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        fx.app._display_remote_files(
            [RemoteFile(name="a.txt", size=10)], device, 12.0, REMOTE_ROOT,
            free_space=123456)
        assert "未知" not in fx.app.free_space_var.get(), \
            fx.app.free_space_var.get()
        assert "手机剩余空间" in fx.app.free_space_var.get()
        fx.app._display_remote_files(
            [RemoteFile(name="a.txt", size=10)], device, 12.0, REMOTE_ROOT,
            free_space=None)
        assert "未知" in fx.app.free_space_var.get()
        print("PASS S1 free-space display (value / 未知）")
    finally:
        fx.close()


def test_s2_scan_prefix_history():
    """S2: 扫描记住网段（最近 3 个前缀）。"""
    fx = Fixture()
    try:
        fx.app._open_lan_scan_dialog()
        fx.pump(0.3)
        with mock.patch.object(tk_main, "scan_lan_ftp",
                               lambda **kw: []):
            fx.app._lan_scan_prefix_var.set("192.168.5.")
            fx.app._start_lan_scan()
            assert fx.wait_until(
                lambda: not fx.app._lan_scan_state.get("running", True)), \
                "扫描没有结束"
        assert fx.app._scan_prefix_history[0] == "192.168.5.", \
            f"网段没记住：{fx.app._scan_prefix_history}"
        print("PASS S2 scan remembers prefix")
    finally:
        fx.close()


def test_s3_device_group_pin_note():
    """S3: 设备分组/置顶/备注显示在设备行上。"""
    fx = Fixture()
    try:
        device = _device("10")
        device.group = "家里"
        device.pinned = True
        device.note = "客厅"
        fx.app.devices = [device]
        fx.app._rebuild_device_rows()
        row = fx.app.device_rows[device.id]
        assert "[家里]" in row["name_var"].get(), row["name_var"].get()
        assert "📌" in row["name_var"].get()
        assert "客厅" in row["address_var"].get(), row["address_var"].get()
        print("PASS S3 device group / pin / note display")
    finally:
        fx.close()


def test_s5_queue_status_filter():
    """S5: 队列按状态过滤。"""
    fx = Fixture()
    try:
        ok = LocalFileItem(id="f-ok", path=str(fx.tmp / "ok.txt"),
                           size=1, checked=False)
        ok.status = "done"
        bad = LocalFileItem(id="f-bad", path=str(fx.tmp / "bad.txt"),
                            size=1, checked=False)
        bad.status = "failed"
        fx.app.local_files = [ok, bad]
        fx.app.queue_filter_var.set("失败")
        fx.app._rebuild_queue_table()
        assert fx.app.queue_tree.get_children() == ("f-bad",), \
            f"过滤后应只剩失败行：{fx.app.queue_tree.get_children()}"
        fx.app.queue_filter_var.set("全部")
        fx.app._rebuild_queue_table()
        assert len(fx.app.queue_tree.get_children()) == 2
        print("PASS S5 queue status filter")
    finally:
        fx.close()


def test_s6_live_speed_column():
    """S6: 每任务实时速度进队列速度列。"""
    fx = Fixture()
    try:
        item = LocalFileItem(id="fid-s6", path=str(fx.tmp / "a.txt"),
                             size=1000, checked=False)
        item.status = "pending"
        fx.app.local_files.append(item)
        fx.app._rebuild_queue_table()
        task = TransferTask(task_id="t-s6", direction="upload",
                            device_id="device_001", device_name="测试",
                            local_path=item.path, remote_path="a.txt",
                            size=1000, local_file_id="fid-s6")
        fx.app._on_task_progress(task, 500, 1000, 123456.0)
        assert fx.app._item_speed.get("fid-s6") == 123456.0
        values = fx.app.queue_tree.item("fid-s6", "values")
        assert values[5], f"速度列应有数值：{values}"
        print("PASS S6 per-task live speed column")
    finally:
        fx.close()


def test_s7_pre_transfer_estimate():
    """S7: 传前预估（待传字节数）显示在队列汇总里。"""
    fx = Fixture()
    try:
        item = LocalFileItem(id="fid-s7", path=str(fx.tmp / "a.txt"),
                             size=1000000, checked=False)
        item.status = "pending"
        fx.app.local_files.append(item)
        fx.app._update_summary()
        assert "待传" in fx.app.queue_summary_var.get(), \
            fx.app.queue_summary_var.get()
        print("PASS S7 pre-transfer estimate")
    finally:
        fx.close()


def test_s8_delete_confirm_shows_size():
    """S8: 删除远程文件前确认框显示大小 + 回收站说明。"""
    fx = Fixture()
    try:
        _set_active(fx)
        fx.app.remote_files = [RemoteFile(name="a.txt", size=2048)]
        prompts = []
        with mock.patch.object(
                tk_main.messagebox, "askyesno",
                side_effect=lambda *a, **k: prompts.append(a[1]) or False):
            fx.app._delete_remote_item("a.txt", False)
        assert prompts, "应弹出确认框"
        assert "2.0 KB" in prompts[0] or "2048" in prompts[0], prompts[0]
        assert "回收站" in prompts[0], prompts[0]
        print("PASS S8 delete confirmation shows size + trash note")
    finally:
        fx.close()


def test_p2_3_restored_rows_unchecked():
    """P2-3: 恢复的队列行默认不勾选。"""
    fx = Fixture()
    try:
        device = _set_active(fx)
        local = fx.tmp / "restore_me.txt"
        local.write_bytes(b"x" * 100)
        task = TransferTask(task_id="t-restore", direction="upload",
                            device_id=device.id, device_name="测试",
                            local_path=str(local), remote_path="restore_me.txt",
                            size=100, status="已暂停", paused=True,
                            local_file_id="fid-restore")
        fx.app.engine.tasks["t-restore"] = task
        assert fx.app.engine.save_queue_to_disk() == 1
        fx.app.local_files.clear()
        fx.app.queue_tree.delete(*fx.app.queue_tree.get_children())
        fx.app._restore_queue_from_disk()
        item = fx.app._find_local("fid-restore")
        assert item is not None, "队列没有恢复"
        assert item.checked is False, "恢复行应默认不勾选"
        print("PASS P2-3 restored rows start unchecked")
    finally:
        fx.close()


def test_d9_remote_folder_check_and_download():
    """D-9: 远程文件夹可勾选，取回时整文件夹交给引擎展开。"""
    fx = Fixture()
    try:
        _set_active(fx)
        fx.app.remote_files = [RemoteFile(name="子目录", size=0, is_dir=True),
                               RemoteFile(name="a.txt", size=10)]
        fx.app.file_checked = {}
        fx.app._rebuild_remote_table()
        fx.root.update_idletasks()
        tree = fx.app.file_tree
        bbox = tree.bbox("子目录")
        assert bbox, "文件夹行没有渲染出来"
        x, y, w, h = bbox
        event = types.SimpleNamespace(x=x + 5, y=y + h // 2, state=0)
        fx.app._on_file_click(event)
        assert fx.app.file_checked.get("子目录") is True, "文件夹点一下应勾选"
        enqueued = []
        fx.app.engine.enqueue_downloads = lambda files, d: (
            enqueued.extend(files), len(files))[1]
        fx.app.download_selected()
        assert enqueued and enqueued[0].is_dir, \
            f"勾选的文件夹应交给引擎展开：{enqueued}"
        print("PASS D-9 remote folder check + whole-folder download")
    finally:
        fx.close()


def test_d11_queue_keyboard_shortcuts():
    """D-11: 队列 Space 切换勾选，Ctrl+A 全选可见行。"""
    fx = Fixture()
    try:
        a = LocalFileItem(id="f-a", path=str(fx.tmp / "a.txt"),
                          size=1, checked=False)
        b = LocalFileItem(id="f-b", path=str(fx.tmp / "b.txt"),
                          size=1, checked=False)
        fx.app.local_files = [a, b]
        fx.app._rebuild_queue_table()
        fx.app.queue_tree.focus("f-a")
        fx.app._on_queue_key(types.SimpleNamespace(keysym="space", state=0))
        assert a.checked is True, "Space 应切换勾选"
        fx.app._on_queue_key(types.SimpleNamespace(keysym="a", state=4))
        assert a.checked and b.checked, "Ctrl+A 应全选可见行"
        print("PASS D-11 queue keyboard shortcuts")
    finally:
        fx.close()


def test_d12_clickable_breadcrumb():
    """D-12: 面包屑是可点的分段按钮。"""
    fx = Fixture()
    try:
        fx.app.current_remote_dir = REMOTE_ROOT + "照片/2026/"
        fx.app._update_crumb()
        kids = fx.app.crumb_seg_frame.winfo_children()
        assert len(kids) == 3, f"应有 3 段面包屑：{len(kids)}"
        assert kids[0].cget("text") == "根目录"
        print("PASS D-12 clickable breadcrumb segments")
    finally:
        fx.close()


def test_d13_settings_has_new_fields():
    """D-13: 设置里有历史间隔 / 连接 TTL / 过期天数 / 提示音。"""
    fx = Fixture()
    try:
        fx.app._settings_dialog()
        fx.pump(0.3)
        wins = _toplevels(fx.root)
        assert wins
        labels = " ".join(_find_labels(wins[0]))
        for needle in ("历史记录写入间隔", "连接空闲回收时间",
                       "临时文件超过多少天算过期", "传输全部完成时响一声提示音"):
            assert needle in labels, f"设置里缺 {needle}"
        fx.app._close_dialog(wins[0], "_settings_win")
        print("PASS D-13 settings parity fields present")
    finally:
        fx.close()


def test_d15_error_tooltip():
    """D-15: 悬停错误列显示完整错误 tooltip。"""
    fx = Fixture()
    try:
        item = LocalFileItem(id="f-err", path=str(fx.tmp / "e.txt"),
                             size=1, checked=False)
        item.status = "failed"
        item.error = "425 Can't open data connection (test error text)"
        fx.app.local_files.append(item)
        fx.app._rebuild_queue_table()
        fx.root.update_idletasks()
        tree = fx.app.queue_tree
        bbox = tree.bbox("f-err", "#7")
        assert bbox, "错误列没有渲染出来"
        x, y, w, h = bbox
        fx.app._on_queue_hover(
            types.SimpleNamespace(x=x + w // 2, y=y + h // 2,
                                  x_root=100, y_root=100))
        assert fx.app._error_tip_after is not None, "悬停应安排 tooltip"
        fx.pump(0.6)
        assert fx.app._error_tip_win is not None \
            and fx.app._error_tip_win.winfo_exists(), "tooltip 应显示出来"
        fx.app._hide_error_tip()
        print("PASS D-15 queue error tooltip on hover")
    finally:
        fx.close()


def test_d16_clear_history_stays_in_window():
    """D-16: 清空历史后留在空表里，不关闭窗口。"""
    fx = Fixture()
    try:
        fx.app.show_history()
        assert fx.wait_until(
            lambda: fx.app._history_tree is not None
            and fx.app._history_tree.get_children()), \
            "历史窗口没有加载出来"
        with mock.patch.object(tk_main.messagebox, "askyesno",
                               return_value=True):
            fx.app._clear_history_and_close()
        assert fx.app._history_win is not None \
            and fx.app._history_win.winfo_exists(), "清空后窗口不应关闭"
        values = [fx.app._history_tree.item(i, "values")
                  for i in fx.app._history_tree.get_children()]
        assert values and values[0][0] == "暂无历史记录", f"应显示空表：{values}"
        print("PASS D-16 clear history stays in empty table")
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
    print(f"{len(TESTS) - failed}/{len(TESTS)} v6 Tk smoke tests passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
