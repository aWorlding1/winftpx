# -*- coding: utf-8 -*-
"""Tk fallback main window — same core engine as the Qt frontend.

Run only when PySide6 is unavailable. No ctypes, no pywin32, no
WndProc subclassing, no hand-rolled file dialog.

v3 changes (see winftpx-v2-audits/audit-tk.md and ux-design-v3.md):
- Selection: click anywhere on a device row / queue row / remote row
  to toggle it (checkbox is a visual indicator, not the only target);
  Shift/Ctrl multi-select is left to Tk; double-click no longer
  toggles twice.
- Remote folders can be navigated (breadcrumb + "返回上级"), created,
  deleted, downloaded whole; files can be deleted / path copied.
- Folder upload keeps its structure via LocalFileItem.remote_rel_path.
- Empty states, last-3-notices, total progress, conflict-policy
  setting, window-geometry memory, queue search.

v4 changes:
- LAN scan: "扫描局域网 FTP" opens a dialog that scans the /24
  for 220-greeting FTP servers in a worker thread and adds them
  (dedupe by host:port); progress reaches the UI via TkDispatcher.
- Queue pause/resume: per-item and pause-all/resume-all; paused
  rows keep their transferred bytes as the resume offset.
- Remote rename via the engine (result via on_remote_operation).
- Each device remembers its last remote directory.

v5 changes:
- Pausing a running task no longer turns the row into "失败":
  _on_task_finished has a paused branch (copied from Qt),
  aggregation treats "已暂停" as non-terminal, and progress ticks
  never flip a paused row back to "uploading".
- Batch queue removal asks for confirmation first.
- Refresh while a transfer owns the connection is refused politely
  ("busy" is never treated as offline, never kicks a subdirectory).
- Remote selections survive refresh (restored by file name).
- Device dialog has username/password (masked); queue is persisted
  to disk and restored on startup; LAN scan uses the core's real
  on_progress callback (no more time estimate); remote list failures
  show "加载失败，点我重试" instead of pretending the folder is
  empty; one-click retry-all for failed tasks; devices show last-seen
  time and go grey when offline; global speed limit + retry settings.

v6 changes:
- U2 fixed: the settings dialog writes the speed limit (and retry
  policy) to the ConfigManager attributes as well as the settings
  dict, so save() no longer silently restores the old value; retry
  settings are unified onto the core attributes, so switching to the
  Qt frontend no longer loses them.
- List failures no longer mark the device offline (P1-3); LAN scan
  only auto-activates a found device when none is active (P1-4).
- Device dialog rejects suffix 0 and validates the IP prefix the
  same way Qt does (P1-6 / P2-5); Device() construction is wrapped
  so a bad value warns inside the dialog instead of a bare traceback.
- Remote batch rename (M4), move-to-folder (M5), recursive search
  (M6), per-task conflict-policy override (M7), trash / undo delete
  (M8), auto-resume of disconnected failures when a device comes
  back online (M9), completion toast + optional bell and "open
  containing folder" (M10).
- Should items: free-space display (S1, "未知" when unreadable),
  scan prefix history (S2), device groups / pins / notes (S3),
  human-readable connection failures (S4), queue status filter (S5),
  per-task live speed column (S6), pre-transfer estimate (S7),
  delete confirmation with counts/sizes (S8).
- S10 cleanup: the _scan_supports_progress inspect shim is gone
  (on_progress landed in v5 core), the v2 raw MLSD/LIST fallback in
  _list_remote_dir is gone, and the getattr guards around v5-landed
  engine methods are now direct calls.
- Remote folders can be checked and downloaded from the queue area
  (D-9); keyboard shortcuts Space / Ctrl+A / Delete on both tables
  (D-11); clickable breadcrumb segments (D-12); settings gained
  history-flush delay + connection TTL (D-13); queue error cells
  show the full error on hover (D-15); clearing history stays in
  the window (D-16).

v7 changes:
- U-P0-1: upload_from_queue re-applies each row's per-task conflict
  override to the freshly enqueued task ids (the override set
  before sending is no longer lost).
- U-P1-3: the move dialog drops the ".." hint and gains a real
  "上级目录" target that resolves to the true parent path.
- A-12: trash restore runs in a worker thread; trash operations
  refused while a transfer owns the connection say so plainly.
- R9: deleting a queue row also removes the engine task (running
  tasks are cancelled first); R8: auto-resume passes the device id
  that came back online to retry_disconnected_failed.
- M2: downloads can go to a chosen folder (remembered as
  settings["last_download_dir"]) and the task records download_dir.
- M4: folder sizes come from conn.folder_size() (with a
  list_recursive fallback) and truncated totals are marked
  "约 X（未计全）"; M5: opening the trash dialog prunes expired /
  over-quota backups; M6: conflict menus gain "仅更新较新" (newer);
  M7: queue rows can move up / down / to top; M8: history gains a
  filename search + status/device filters; M9: device import/export
  (passwords are never written to an export file); M10: downloads
  are blocked up front when the disk cannot fit them, and uploads
  report "未知" instead of blocking when free space is unreadable.
- S3: remote file-type filter stacked with search; S4: in-app log
  viewer (logs/winftpx.log tail, level filter, copyable); S5: LAN
  scan can sweep several remembered prefixes in one run; S6: scan
  ports are editable and remembered; S7: search gains a "含路径"
  switch; S8: new-folder accepts a/b/c multi-level paths; S9: F5
  refreshes the remote list, Ctrl+F focuses the search box.
- D-P2-6: batch rename/move precompute every source/target path on
  the GUI thread and hand the list to the worker; D-P2-7: temp age
  cap 30 -> 365, plus trash_max_age_days / trash_max_total_bytes /
  stall_timeout_seconds settings; D-P2-9: batch ops include folders
  and the move dialog defaults to an empty target; D-P2-10: trash
  gains per-item delete, resume no longer checks the row, and
  trash buttons with no selection explain themselves.
- S2: per-device speed limit (0 = follow global) in the device
  dialog, stored on Device.speed_limit_kbps when the core supports
  it. Core-side v7 contracts are called by their exact names with
  getattr fallbacks where the core has not landed yet; where a
  contract is absent the UI degrades to the v6 behaviour and says
  so instead of failing.

v8 changes:
- U-P1-1: _enqueue_downloads catches the engine's ValueError
  ("本地空间不足") instead of letting it escape the button callback
  with no feedback; the up-front check also counts pending downloads
  in the same target folder, and the target folder is only mkdir'd
  after a successful enqueue.
- U-P1-2 (same root as Qt): upload/download entries have a re-entry
  guard, so a double-click can no longer enqueue the same row twice.
- U-P1-3: the trash size-cap field clamps to [0, 100] GB (0 = no
  limit) instead of [0.1, 100], so saving settings no longer rewrites
  "unlimited" into ~100 MB and prunes backups the user wanted kept.
- U-P1-4: _save_config_now also writes the last_download_dir
  attribute (ConfigManager.save() rebuilds settings from attributes),
  so the chosen download folder survives a restart.
- U-P2-1: stall timeout range is 1-600 (core's clamp), not 5-300.
- U-P2-2: _save_config_now returns whether the save succeeded; the
  settings dialog says so plainly when the corrupt-config guard
  refuses the write instead of toasting "已保存".
- U-P2-3: the trash restore callback checks the dialog still exists
  before touching its widgets.
- M1: failed/paused queue rows can be retargeted to another checked
  device (engine.retarget_task); M2: a device coming back online
  re-lists the remote folder when it is the active device; M3: one
  click cleans empty remote folders (leaf-only, confirmed first);
  M4: the device panel has a search box (name/note/group); M5: scan
  results mark devices first seen in this session as "新发现"; M6:
  devices remember last_seen_ip and flag "IP 已变", with a one-click
  update in the device dialog; M7: the device dialog can probe ports
  2121/21 for the typed IP; M8: on startup, when the main config
  failed to load but a backup is usable, the user is asked (after
  the window shows) whether to restore from it; M9: a remote listing
  that fails with a transient error is quietly retried once; M10:
  the queue can be exported to / imported from a JSON list
  (no passwords, missing local files become "待注意" rows).
- S1: a paused row whose server temp is about to expire is marked
  "断点将失效" and resuming asks first; S2: downloads prefer the
  device's own last_download_dir; S3: the status area shows the
  total size of the checked remote items; S5: the completion bell
  is now settings["completion_sound"] (default off); S6: the
  settings dialog is grouped into 传输 / 界面 / 回收站 tabs
  (entry order preserved so the v7 smoke test still addresses the
  same fields by index); S7: scan results show "上次在线" for
  devices already in the library; S9: startup phases are timed
  and logged (no lazy loading added — nothing measured as a
  bottleneck).
"""
from __future__ import annotations

import datetime
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
import tkinter as tk
import uuid
from collections import deque
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Dict, List, Optional, Tuple

from .. import utils as utils_module
from ..config import ConfigManager, LOCAL_ROOT, REMOTE_ROOT, atomic_write_json
from ..ftp_client import FTPConnection, FTPConnectionManager
from ..history import HistoryManager
from ..logging_setup import debug_log
from ..models import Device, LocalFileItem, RemoteFile, TransferTask
from ..theme import FONT_FAMILY, palette
from ..transfer import TransferEngine
from .. import lan_scan as lan_scan_module
from ..lan_scan import default_prefix_for_local_ip, scan_lan_ftp
from ..utils import (
    classify_error, compact_error, display_error, format_eta, format_size,
    format_speed, get_file_type, format_remote_time, format_percent,
    normalise_path_key, normalise_remote_rel_path, rename_with_rule,
)


def is_valid_ip_prefix(prefix: str) -> bool:
    """Qt's rule (qt_app/dialogs.py): 1–3 numeric octets, trailing dot."""
    if not prefix.endswith("."):
        return False
    parts = prefix[:-1].split(".")
    if not 1 <= len(parts) <= 3:
        return False
    return all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)

DEVICE_NAME_HINTS = ["android", "swiftp", "swftp", "primitive ftpd",
                     "ftpserver", "ftp server"]
STATUS_TEXT = {"pending": "待发送", "uploading": "上传中", "done": "完成",
               "failed": "失败", "attention": "待确认", "canceled": "已取消",
               "skipped": "已跳过", "paused": "已暂停"}
QUEUE_COLUMNS = [("check", "选择", 42), ("name", "文件名", 200),
                 ("size", "大小", 80), ("status", "状态", 80),
                 ("progress", "进度", 70), ("speed", "速度", 80),
                 ("error", "错误信息", 200)]
REMOTE_COLUMNS = [("check", "选择", 42), ("name", "文件名", 240),
                  ("size", "大小", 80), ("modified", "修改时间", 130),
                  ("type", "类型", 70)]
MAX_DROP_FILES = 5000
_GEOMETRY_RE = re.compile(r"^\d+x\d+(\+\d+\+\d+)?$")
CONFLICT_POLICIES = [("重命名", "rename"), ("覆盖", "overwrite"),
                     ("跳过", "skip"), ("仅更新较新", "newer")]
# v7 M6: "仅更新较新" (newer) is a v7 core contract; the config and
# engine validators only accept it once the core lands it. The UI
# offers it anyway and warns when a setter clamps/rejects it.
# v7 S3: remote type filter — label, key, and the get_file_type()
# values that belong to it ("" = no filter).
REMOTE_TYPE_FILTERS = [("全部类型", ""), ("图片", "图片"),
                       ("视频", "视频"), ("安装包", "apk"),
                       ("文档", "文档")]
# v7 S3: extensions for the "安装包" filter (get_file_type() returns
# the bare upper-cased extension for unknown types).
APK_EXTS = {".apk"}
DOC_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
            ".txt", ".md"}
# v7 D-P2-7: new settings ranges, kept in sync with the v7 core
# contract (trash_max_age_days 0 = never expire, trash_max_total_bytes
# in bytes, stall_timeout_seconds 1-600 — v8 U-P2-1 aligns the UI with
# the core's 1-600 clamp; the old 5-300 silently rewrote hand-set values).
TRASH_MAX_AGE_DAYS_DEFAULT = 30
TRASH_MAX_TOTAL_BYTES_DEFAULT = 2 * 1024 ** 3
STALL_TIMEOUT_SECONDS_DEFAULT = 30
# v7 M5: prune when the trash dialog opens, at most this often.
_TRASH_PRUNE_MIN_INTERVAL_SECONDS = 60.0
# v7 S4: log viewer reads at most this many bytes from the tail.
_LOG_VIEWER_MAX_BYTES = 256 * 1024


class TkDispatcher:
    """Worker threads post callables; the Tk main loop drains them.

    v3: no busy polling. A drain is scheduled only when work arrives,
    and rescheduled only while the queue is still non-empty.

    Thread-safety, found the hard way (2026-11-29): NO Tk call may
    run on a worker thread. ``root.after`` raises ``RuntimeError:
    main thread is not in main loop`` there, and ``event_generate``
    raises the very same error — it only works when the main thread
    happens to be inside the event loop at that instant, so it is
    racy and silently drops wake-ups. The earlier code caught that
    error and reset ``_scheduled``, leaving queued work with no
    wake-up at all: the queue stalled (2 items stuck, notice never
    shown) until some later main-thread post happened to generate
    an event. So:

    * ``post()`` only ever touches the (thread-safe) queue, plus —
      when called ON the main thread — ``event_generate`` as a fast
      path so UI feedback stays immediate.
    * A 50 ms ``after`` safety net, running on the main thread,
      drains whenever the queue is non-empty. That is the only
      reliable cross-thread wake-up Tkinter offers; 50 ms is
      imperceptible and the check itself is one ``queue.empty()``.
    """

    def __init__(self, root: tk.Tk):
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.closed = False
        self._scheduled = False
        self._main_ident = threading.get_ident()
        self._poll_after_id = None
        self.root.bind("<<TkDispatcherWake>>", lambda _e: self._drain())
        self._schedule_poll()

    def _schedule_poll(self):
        if self.closed:
            return
        try:
            self._poll_after_id = self.root.after(50, self._poll)
        except tk.TclError:
            self._poll_after_id = None

    def _poll(self):
        self._poll_after_id = None
        if self.closed:
            return
        if not self.events.empty():
            self._drain()
        self._schedule_poll()

    def post(self, fn):
        if self.closed:
            return
        self.events.put(fn)
        # event_generate is a main-thread-only Tk call: from a worker
        # thread it raises RuntimeError and the wake-up is lost, so
        # worker posts rely on the 50 ms poll above instead.
        if threading.get_ident() == self._main_ident and not self._scheduled:
            self._scheduled = True
            try:
                self.root.event_generate("<<TkDispatcherWake>>", when="tail")
            except (tk.TclError, RuntimeError):
                self._scheduled = False

    def _drain(self):
        self._scheduled = False
        if self.closed:
            return
        for _ in range(50):
            try:
                fn = self.events.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as exc:
                debug_log(f"主线程 UI 更新异常: {exc!r}")
        if not self.events.empty() and not self.closed:
            self._scheduled = True
            try:
                self.root.event_generate("<<TkDispatcherWake>>", when="tail")
            except (tk.TclError, RuntimeError):
                self._scheduled = False

    def close(self):
        self.closed = True
        self._scheduled = False
        poll_id, self._poll_after_id = self._poll_after_id, None
        if poll_id is not None:
            try:
                self.root.after_cancel(poll_id)
            except tk.TclError:
                pass


def show_error_details(root, title: str, short: str, full: str):
    """Full error text, copyable. Single instance per root."""
    existing = getattr(root, "_error_details_win", None)
    if existing is not None and existing.winfo_exists():
        existing.lift()
        existing.focus_set()
        return
    win = tk.Toplevel(root)
    root._error_details_win = win
    win.title(title)
    win.geometry("560x320")
    win.transient(root)
    tk.Label(win, text=short or "传输失败", wraplength=520,
             justify=tk.LEFT).pack(anchor=tk.W, padx=10, pady=8)
    text = tk.Text(win, wrap=tk.WORD)
    text.insert("1.0", full or short or "")
    text.configure(state=tk.DISABLED)
    text.pack(fill=tk.BOTH, expand=True, padx=10)
    row = tk.Frame(win)
    row.pack(fill=tk.X, padx=10, pady=8)
    tk.Button(row, text="复制完整错误",
              command=lambda: (root.clipboard_clear(),
                               root.clipboard_append(full or short or ""))).pack(side=tk.LEFT)
    tk.Button(row, text="关闭", command=win.destroy).pack(side=tk.RIGHT)
    win.protocol("WM_DELETE_WINDOW", win.destroy)


class TkApp:
    def __init__(self, root: tk.Tk, config_manager: ConfigManager, data_dir: Path):
        # v8 S9: time the startup phases (build UI / restore queue /
        # first scan) and log them; no lazy loading is added unless
        # a phase actually measures as a bottleneck.
        self._startup_t0 = time.perf_counter()
        self._startup_marks: Dict[str, float] = {}
        self.root = root
        self.config_manager = config_manager
        self.data_dir = Path(data_dir)
        self.devices: List[Device] = config_manager.load()
        self.connections = FTPConnectionManager(self.devices)
        self.history_manager = HistoryManager(data_dir / "transfer_history.json")
        # Core audit #18: apply the configured flush delay (ms -> s).
        self.history_manager.set_flush_delay(
            self.config_manager.runtime_settings.get(
                "history_flush_delay_ms", 500) / 1000)
        self.dispatcher = TkDispatcher(root)
        # v7 M1: stall watchdog timeout (core contract:
        # TransferEngine(..., stall_timeout_seconds=30)). Passed only
        # when this core build accepts it.
        engine_kwargs: dict = {}
        try:
            import inspect
            if "stall_timeout_seconds" in inspect.signature(
                    TransferEngine.__init__).parameters:
                engine_kwargs["stall_timeout_seconds"] = self._cfg_int(
                    "stall_timeout_seconds", STALL_TIMEOUT_SECONDS_DEFAULT)
        except Exception:
            engine_kwargs = {}
        self.engine = TransferEngine(
            self.connections, self.history_manager,
            post_to_ui=self.dispatcher.post,
            max_parallel=config_manager.runtime_settings["max_parallel_transfers"],
            progress_interval_ms=config_manager.runtime_settings["progress_ui_interval_ms"],
            conflict_policy=getattr(config_manager, "conflict_policy", "rename"),
            **engine_kwargs)
        self.engine.on_task_started = self._on_task_started
        self.engine.on_task_progress = self._on_task_progress
        self.engine.on_task_finished = self._on_task_finished
        self.engine.on_remote_operation = self._on_remote_operation
        # v5 M10: apply the persisted speed limit (0 = unlimited).
        # The core attribute is the source of truth (v6 U2).
        try:
            limit = int(config_manager.speed_limit_kbps or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit > 0:
            try:
                self.engine.set_speed_limit(max(0, limit))
            except Exception as exc:
                debug_log(f"应用限速失败: {exc!r}")
        # v5 S7 / v6 U2: apply the persisted retry policy from the
        # core attributes (same model Qt uses).
        try:
            self.engine.set_retry_settings(
                download_attempts=int(config_manager.retry_download_attempts),
                upload_attempts=int(config_manager.retry_upload_attempts),
                base_seconds=float(config_manager.retry_base_seconds))
        except Exception as exc:
            debug_log(f"应用重试设置失败: {exc!r}")

        self.device_status: Dict[str, str] = {}
        self.device_vars: Dict[str, tk.BooleanVar] = {}
        self.device_rows: Dict[str, dict] = {}
        self.active_device_id: Optional[str] = None
        self.remote_files: List[RemoteFile] = []
        self.file_checked: Dict[str, bool] = {}
        self.current_remote_dir = REMOTE_ROOT
        self.local_files: List[LocalFileItem] = []
        self._last_dir = str(config_manager.settings.get("last_dir") or LOCAL_ROOT)
        self._closing = False
        self._after_ids = set()
        self._save_after_id = None
        self._search_after_id = None
        self._queue_search_after_id = None
        self._remote_sort_key = None
        self._remote_sort_reverse = False
        self._remote_refresh_after = None
        self._last_click: Dict[str, tuple] = {}
        self._click_toggled: Dict[tuple, bool] = {}
        self._probing: set = set()
        self._remote_load_error: str = ""
        self._remote_sort_key = config_manager.settings.get("remote_sort_key") or None
        self._remote_sort_reverse = bool(
            config_manager.settings.get("remote_sort_reverse", False))
        self._device_dialog_win = None
        self._lan_scan_win = None
        self._lan_scan_stop: Optional[threading.Event] = None
        self._lan_scan_cancelled = False
        self._lan_scan_state: dict = {"running": False, "found": 0,
                                      "scanned": 0, "prefix": "", "seen": set(),
                                      "new_devices": [], "dirty": False}
        self._settings_win = None
        self._history_win = None
        self._history_tree = None
        self._history_records: list = []
        self._recent_notices: deque = deque(maxlen=3)
        self._batch = {"total": 0, "done": 0, "total_bytes": 0,
                       "finished_bytes": 0, "active": {}, "failed": 0}
        # v6 S6: live per-item speed (bytes/s), keyed by LocalFileItem id.
        self._item_speed: Dict[str, float] = {}
        # v6 M6: recursive remote search state.
        self._remote_search_active = False
        self._remote_search_query = ""
        self._remote_listing_cache = None
        self._file_checked_cache = None
        # v6 S1: free-space display ("未知" when unreadable).
        self._free_space_text = "手机剩余空间：未知"
        # v6 M1: devices already swept for stale remote temps once
        # this session; M9: devices whose disconnect-failures were
        # already auto-retried after coming back online.
        self._stale_temp_swept: set = set()
        # v6 M10: play a bell when a batch finishes (settings toggle).
        # v8 S5: the toggle is now settings["completion_sound"],
        # default off. A v6/v7 install that explicitly set the old
        # "completion_bell" keeps its choice (the old key defaulted
        # to True, so only an explicit value is honoured here).
        _sound = config_manager.settings.get("completion_sound")
        if _sound is None:
            _sound = config_manager.settings.get("completion_bell")
        self._completion_sound = bool(_sound) if _sound is not None else False
        # Old name kept as an alias; both are written on save.
        self._completion_bell = self._completion_sound
        # v6 S2: recent LAN scan prefixes (most recent first, max 3).
        self._scan_prefix_history = list(
            config_manager.settings.get("scan_prefix_history") or [])
        # v6 M8: trash dialog handle.
        self._trash_win = None
        # v7 B-M2: last download folder (settings["last_download_dir"],
        # default LOCAL_ROOT); download tasks record it as download_dir.
        self._last_download_dir = str(
            config_manager.settings.get("last_download_dir") or LOCAL_ROOT)
        # v7 C-S3: remote type filter key ("" = all types).
        self._remote_type_filter = ""
        # v7 C-S7: search includes the path ("含路径") or name only.
        self._search_match_path = False
        # v7 C-S6: scan port history (most recent first, max 3 entries
        # of comma-joined port lists).
        self._scan_port_history = list(
            config_manager.settings.get("scan_port_history") or [])
        # v7 B-M4: folder sizes computed once per (device, rel path).
        self._folder_size_cache: Dict[tuple, Optional[Tuple[int, bool]]] = {}
        # v7 M5: last prune_trash() call, to avoid pruning on every
        # trash-dialog refresh.
        self._trash_pruned_at = 0.0
        # v7 B-M8: history dialog filter state.
        self._history_query = ""
        self._history_status_filter = "全部"
        self._history_device_filter = "全部设备"
        self._history_filtered: list = []
        # v7 C-S4: log viewer dialog handle.
        self._log_viewer_win = None
        # v7 D-P2-10 / A-12: trash dialog worker state.
        self._trash_busy = False
        # v7 S1: cached per-device free space (bytes, None = unknown).
        self._free_space_bytes: Optional[int] = None
        # v8 M5: device ids first seen by a scan in this session
        # ("新发现" — session-only, gone after restart); M5/M7 scan
        # state: (host, port) pairs already in the library when the
        # current scan started.
        self._scan_new_device_ids: set = set()
        self._lan_scan_known: set = set()
        # v8 U-P1-2: re-entry guards for the upload/download entries
        # (a double-click must not enqueue the same row twice).
        self._upload_guard = False
        self._download_guard = False
        # v8 S3: checked-remote total size label (created in _build_ui).
        self._checked_size_var: Optional[tk.StringVar] = None
        self._checked_size_measuring = False
        # v8 U-P2-2: last config-save error text ("" = last save ok).
        self._last_save_error = ""

        root.title("Windows FTP 文件传输  (Tk 兼容模式 — 未安装 PySide6)")
        root.geometry("1360x880")
        root.minsize(1100, 700)
        # Restore window geometry remembered last time (if valid).
        saved_geometry = config_manager.settings.get("window_geometry") or ""
        if isinstance(saved_geometry, str) and _GEOMETRY_RE.match(saved_geometry.strip()):
            try:
                root.geometry(saved_geometry.strip())
            except tk.TclError:
                pass
        LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
        self._setup_style()
        self._build_ui()
        self._startup_marks["build_ui_ms"] = (
            time.perf_counter() - self._startup_t0) * 1000
        self._restore_column_widths()
        self._rebuild_device_rows()
        self._restore_queue_from_disk()
        self._startup_marks["restore_queue_ms"] = (
            time.perf_counter() - self._startup_t0) * 1000
        self._cleanup_local_stale_temps()  # v6 M1: local *.uploading leftovers
        self._update_summary()
        self._update_empty_states()
        if config_manager.load_warning:
            messagebox.showwarning("配置恢复", config_manager.load_warning)
        # v8 M8: offer a backup restore only after the window is up
        # (never a modal during construction — smoke tests must not
        # be blocked by it).
        self.root.after_idle(self._maybe_offer_config_restore)
        debug_log(
            "启动耗时：建界面 "
            f"{self._startup_marks['build_ui_ms']:.0f}ms，"
            f"恢复队列 {self._startup_marks['restore_queue_ms']:.0f}ms")
        self._schedule_after(300, self.scan_all_devices)
        self._schedule_after(30000, self._auto_refresh_tick)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # -- scheduling -------------------------------------------------------
    def _schedule_after(self, delay_ms, callback, *args):
        after_id = None

        def wrapped():
            self._after_ids.discard(after_id)
            if not self._closing:
                callback(*args)

        after_id = self.root.after(delay_ms, wrapped)
        self._after_ids.add(after_id)
        return after_id

    def _cancel_after_id(self, attr: str):
        after_id = getattr(self, attr, None)
        if after_id:
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
            setattr(self, attr, None)

    def _save_config_debounced(self):
        self._cancel_after_id("_save_after_id")
        self._save_after_id = self.root.after(500, self._save_config_now)

    def _save_config_now(self) -> bool:
        """Save devices + settings now. Returns False when the save
        was refused (v8 U-P2-2: the corrupt-config guard) so callers
        can say so instead of toasting "已保存"."""
        self._save_after_id = None
        try:
            self.config_manager.settings["last_dir"] = self._last_dir
            # v8 U-P1-4: ConfigManager.save() rebuilds settings from
            # its attributes — writing only the dict (as v7 did) is
            # overwritten by the stale attribute on save. Sync the
            # attribute first, like Qt's _save_config_now does.
            if hasattr(self.config_manager, "last_download_dir"):
                try:
                    self.config_manager.last_download_dir = self._last_download_dir
                except Exception:
                    pass
            self.config_manager.save(self.devices)
        except Exception as exc:
            debug_log(f"配置保存失败: {exc!r}")
            self._last_save_error = str(exc)
            self._save_queue_now()
            return False
        self._last_save_error = ""
        self._save_queue_now()
        return True

    def _maybe_offer_config_restore(self):
        """v8 M8: the main config file could not be read at startup
        and a rotated backup exists — offer to restore it. Runs via
        root.after_idle, i.e. only after the main window is showing;
        never a modal during construction (smoke tests must not be
        blocked by it). When the v8 core contract
        ConfigManager.find_usable_backup() is missing, nothing is
        offered."""
        warning = getattr(self.config_manager, "load_warning", "") or ""
        if not warning:
            return
        finder = getattr(self.config_manager, "find_usable_backup", None)
        if not callable(finder):
            return  # CORE-PENDING: the core has not landed this yet
        try:
            backup = finder()
        except Exception as exc:
            debug_log(f"查找配置备份失败: {exc!r}")
            return
        if not backup:
            return
        if not messagebox.askyesno(
                "配置损坏，是否用备份恢复",
                f"主配置文件读不出来（{warning}），但找到一个可用的备份：\n"
                f"{backup}\n\n用备份恢复吗？选“否”则继续用当前配置。",
                parent=self.root):
            return
        try:
            shutil.copy2(str(backup), str(self.config_manager.path))
        except Exception as exc:
            messagebox.showerror("恢复失败", f"复制备份失败：{exc}", parent=self.root)
            return
        try:
            # load() RETURNS the device list (there is no
            # config_manager.devices attribute).
            self.devices = list(self.config_manager.load())
            self.connections.update_devices(self.devices)
            self._rebuild_device_rows()
            self._notify("已用备份恢复配置")
        except Exception as exc:
            messagebox.showerror("恢复失败", f"备份文件也读不出来：{exc}",
                                 parent=self.root)

    def _save_queue_now(self):
        """v5 M2: persist pending + paused tasks (engine hook)."""
        try:
            self.engine.save_queue_to_disk()
        except Exception as exc:
            debug_log(f"队列落盘失败: {exc!r}")

    # -- v7 config helpers ------------------------------------------------
    # v7 D-P2-7: new settings live on the ConfigManager attribute when
    # the core knows them, and always in the settings dict (so save()
    # keeps them even before the core lands the attribute). Attribute
    # wins when present — it is the source of truth (v6 U2 lesson).
    def _cfg_int(self, name: str, default: int) -> int:
        value = getattr(self.config_manager, name, None)
        if value is None:
            value = self.config_manager.settings.get(name, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return int(default)

    def _cfg_set(self, name: str, value) -> None:
        if hasattr(self.config_manager, name):
            try:
                setattr(self.config_manager, name, value)
            except Exception:
                pass
        self.config_manager.settings[name] = value

    def _temp_max_age_days(self) -> int:
        """v6 M1 / v7 D-P2-7: how long a paused temp may sit before it
        is stale. Cap raised 30 -> 365 in v7."""
        try:
            return max(1, min(365, int(self.config_manager.temp_max_age_days)))
        except (TypeError, ValueError):
            return 7

    def _trash_max_age_days(self) -> int:
        """v7 B-M5/D-P2-7: trash entries older than this are pruned
        (0 = never expire)."""
        return max(0, min(365, self._cfg_int(
            "trash_max_age_days", TRASH_MAX_AGE_DAYS_DEFAULT)))

    def _trash_max_total_bytes(self) -> int:
        """v7 B-M5/D-P2-7: trash is pruned down to this total size."""
        return max(0, self._cfg_int(
            "trash_max_total_bytes", TRASH_MAX_TOTAL_BYTES_DEFAULT))

    # -- v7 folder size / free space helpers ------------------------------
    def _folder_size(self, conn, rel: str, fetch: bool = True) -> Optional[Tuple[int, bool]]:
        """v7 B-M4: (total_bytes, truncated) for a remote folder, or
        None when it cannot be measured. Prefers the core contract
        conn.folder_size(rel); falls back to summing list_recursive
        (the core's own list_recursive has no truncation flag in v6,
        so the fallback reports truncated=False). Results are cached
        per (device id, rel) for the session. With fetch=False only
        the cache is consulted (no FTP I/O — safe on the GUI thread)."""
        key = (getattr(conn, "device_id", None) or id(conn), rel)
        if key in self._folder_size_cache:
            return self._folder_size_cache[key]
        if not fetch:
            return None
        result: Optional[Tuple[int, bool]] = None
        folder_size = getattr(conn, "folder_size", None)
        if callable(folder_size):
            try:
                total, truncated = folder_size(rel)
                result = (int(total), bool(truncated))
            except Exception as exc:
                debug_log(f"folder_size 失败: {exc!r}")
        if result is None:
            list_recursive = getattr(conn, "list_recursive", None)
            if callable(list_recursive):
                try:
                    files = list_recursive(rel)
                    result = (sum(int(getattr(f, "size", 0) or 0)
                                  for f in files), False)
                except Exception as exc:
                    debug_log(f"list_recursive 统计文件夹大小失败: {exc!r}")
        self._folder_size_cache[key] = result
        return result

    def _folder_size_text(self, conn, rel: str) -> str:
        """v7 B-M4: display text for a folder's size."""
        measured = self._folder_size(conn, rel)
        if measured is None:
            return "文件夹大小未知，含其全部内容"
        total, truncated = measured
        if truncated:
            return f"约 {format_size(total)}（未计全）"
        return format_size(total)

    def _conn_for(self, device_id: str):
        """FTPConnectionManager.get() raises KeyError for a device it
        does not know (v7 core audit R1) — a device added to the UI
        list but not yet registered with the manager. Return None
        instead of crashing the caller."""
        try:
            return self.connections.get(device_id)
        except KeyError:
            return None

    def _check_free_space(self, path, needed_bytes: int):
        """v7 B-M10: (ok, free_bytes, missing_bytes) for a local path.
        Uses utils.check_free_space when the core provides it, else
        shutil.disk_usage directly."""
        checker = getattr(utils_module, "check_free_space", None)
        if callable(checker):
            try:
                return checker(str(path), int(needed_bytes))
            except Exception as exc:
                debug_log(f"check_free_space 失败: {exc!r}")
        try:
            free = shutil.disk_usage(str(path)).free
        except Exception:
            return True, 0, 0  # cannot probe: do not block
        return free >= int(needed_bytes), free, max(
            0, int(needed_bytes) - free)

    def _cleanup_local_stale_temps(self) -> int:
        """v6 M1: delete local ``*.uploading`` leftovers older than
        temp_max_age_days. A temp whose final file is still in the
        (restored) queue is kept — its paused task may still resume
        from it. Returns how many files were removed."""
        max_age = self._temp_max_age_days()
        cutoff = time.time() - max_age * 86400
        queued_names = {Path(x.path).name for x in self.local_files}
        removed = 0
        try:
            for temp in LOCAL_ROOT.rglob("*.uploading"):
                try:
                    if temp.stat().st_mtime >= cutoff:
                        continue
                    # Temp names are "<final>.<8-hex-key>.uploading";
                    # keep it when its final file is still queued.
                    stem = temp.name[:-len(".uploading")]
                    final = stem.rsplit(".", 1)[0] if "." in stem else stem
                    if final in queued_names:
                        continue
                    temp.unlink()
                    removed += 1
                except OSError:
                    continue
        except OSError as exc:
            debug_log(f"清理本地过期临时文件失败: {exc!r}")
        if removed:
            debug_log(f"启动清理：已删除 {removed} 个本地过期临时文件")
        return removed

    def _item_conflict_override(self, item: LocalFileItem) -> str:
        """v6 M7: the per-task conflict policy override ("", rename,
        overwrite, skip) — "" means "follow the global policy". The
        value lives on the engine task; the queue row keeps a copy so
        it survives re-enqueue."""
        override = getattr(item, "conflict_policy_override", "") or ""
        if override:
            return override
        for tid in item.task_ids:
            task = self.engine.tasks.get(tid)
            if task is not None:
                value = getattr(task, "conflict_policy_override", "") or ""
                if value:
                    return value
        return ""

    def _restore_queue_from_disk(self):
        """v5 M2: rebuild the queue rows from tasks the engine restored.

        The engine restores pending + paused tasks (with resume
        offsets); files whose local copy is gone come back marked
        "attention" with error "本地文件已不存在".
        """
        load = self.engine.load_queue_from_disk
        try:
            restored, missing = load()
        except Exception as exc:
            debug_log(f"队列恢复失败: {exc!r}")
            return
        tasks = self.engine.tasks or {}
        groups: Dict[str, list] = {}
        for task in tasks.values():
            if getattr(task, "direction", "") != "upload":
                continue
            fid = getattr(task, "local_file_id", None)
            if not fid:
                continue
            # Idempotent: a second restore must not duplicate rows
            # for tasks that are already in the queue.
            if any(x.id == fid for x in self.local_files):
                continue
            groups.setdefault(fid, []).append(task)
        for fid, ts in groups.items():
            first = ts[0]
            # v6 P2-3: restored rows start unchecked (same as Qt) —
            # a checked-but-unsendable paused row lied about its state.
            item = LocalFileItem(id=fid, path=first.local_path,
                                 size=first.size, checked=False)
            # The engine stores the full remote path; show the path
            # relative to the remote root (folder structure preserved).
            remote_rel = ""
            if first.remote_path.startswith(REMOTE_ROOT):
                remote_rel = first.remote_path[len(REMOTE_ROOT):]
            item.remote_rel_path = (
                getattr(first, "remote_rel_path", "") or remote_rel
                or Path(first.local_path).name)
            item.task_ids = [t.task_id for t in ts]
            item.transferred = max(getattr(t, "transferred", 0) for t in ts)
            for t in ts:
                item.device_results[t.device_id] = t.status
            if any(getattr(t, "error", "") == "本地文件已不存在"
                   or getattr(t, "status", "") == "attention" for t in ts):
                item.status = "attention"
                # Keep the engine's own reason ("本地文件已不存在" or
                # "设备不存在"), not a hardcoded guess.
                item.error = next(
                    (t.error for t in ts if getattr(t, "error", "")),
                    "本地文件已不存在")
            elif any(getattr(t, "paused", False) or t.status == "已暂停" for t in ts):
                item.status = "paused"
            elif all(t.status in ("完成", "已跳过") for t in ts):
                item.status = "done"
                if any(getattr(t, "verified", False) for t in ts):
                    item.verified = True
            elif any(t.status == "失败" for t in ts):
                item.status = "failed"
                item.error = "；".join(
                    t.error for t in ts if getattr(t, "error", ""))
            else:
                item.status = "pending"
            self.local_files.append(item)
            # v8 S1: a restored paused row may already be near its
            # temp expiry — check it (worker thread, no FTP on UI).
            if item.status == "paused":
                self._check_paused_temp_expiry(item)
        if groups:
            self._rebuild_queue_table()
        if restored or missing:
            suffix = (f"（{missing} 个本地文件已不存在，标为待注意）"
                      if missing else "")
            self._notify(f"已恢复 {restored} 个队列任务{suffix}")

    def _classify_failure(self, exc_text: str):
        """v5 S6: (category, hint) for a failure, or ("", "")."""
        if not exc_text:
            return ("", "")
        try:
            category, hint = classify_error(Exception(exc_text))
            return (str(category or ""), str(hint or ""))
        except Exception as exc:
            debug_log(f"失败分类失败: {exc!r}")
            return ("", "")

    def _queue_status_text(self, item: LocalFileItem) -> str:
        text = STATUS_TEXT.get(item.status, item.status)
        if item.status == "done" and getattr(item, "verified", False):
            text += " · 已校验"  # v5 S1
        if item.status == "skipped" and getattr(item, "skip_unverified", False):
            # v6 P2-2: the content was never actually compared (SIZE
            # unsupported), so "未改动" would be a lie.
            text = "已跳过（无法核对内容）"
        override = self._item_conflict_override(item)
        if override and item.status in ("pending", "failed", "paused"):
            label = next((l for l, v in CONFLICT_POLICIES if v == override), "")
            if label:
                text += f" · {label}"  # v6 M7: per-task policy override
        # v8 S1: the resume point on the phone is about to expire.
        if item.status == "paused" and getattr(item, "temp_expiring", False):
            text += " · 断点将失效"
        return text

    def _device_offline_text(self, device: Optional[Device]) -> str:
        """v5 M9: offline status with the last-seen time when known."""
        last = device.last_seen if device else ""
        return f"● 离线 · 上次在线 {last}" if last else "● 离线"

    def _restore_column_widths(self):
        """v5 S10: re-apply remembered Treeview column widths."""
        for tree_attr, key in (("queue_tree", "queue_col_widths"),
                               ("file_tree", "remote_col_widths")):
            tree = getattr(self, tree_attr, None)
            widths = self.config_manager.settings.get(key) or {}
            if tree is None or not isinstance(widths, dict):
                continue
            for cid, width in widths.items():
                try:
                    tree.column(cid, width=max(30, int(width)))
                except (tk.TclError, TypeError, ValueError):
                    continue

    def _capture_column_widths(self):
        """v5 S10: remember Treeview column widths (saved on close)."""
        try:
            self.config_manager.settings["queue_col_widths"] = {
                cid: int(self.queue_tree.column(cid, "width"))
                for cid, _, _ in QUEUE_COLUMNS}
            self.config_manager.settings["remote_col_widths"] = {
                cid: int(self.file_tree.column(cid, "width"))
                for cid, _, _ in REMOTE_COLUMNS}
        except Exception as exc:
            debug_log(f"记录列宽失败: {exc!r}")

    def _debounce_search(self):
        self._cancel_after_id("_search_after_id")
        self._search_after_id = self.root.after(200, self._on_search_timeout)

    def _on_search_timeout(self):
        self._search_after_id = None
        if self._closing:
            return
        query = self.search_var.get().strip()
        if self._search_recursive_var.get() and query:
            # v6 M6: recursive search — ask the server, don't filter
            # the current folder.
            self._search_remote(query)
            return
        if self._remote_search_active:
            self._clear_remote_search()
            return
        self._rebuild_remote_table()

    def _on_search_mode_changed(self):
        """v6 M6 / v7 C-S7: toggling "搜全部子目录" or "含路径"
        re-runs (or clears) the search."""
        query = self.search_var.get().strip()
        if self._search_recursive_var.get() and query:
            self._search_remote(query)
        elif self._remote_search_active:
            self._clear_remote_search()
        else:
            self._rebuild_remote_table()

    def _on_type_filter_changed(self):
        """v7 C-S3: the type filter stacks with the search box. The
        combobox shows labels; accept either a label or a key."""
        raw = self._remote_type_var.get()
        key = next((k for label, k in REMOTE_TYPE_FILTERS if label == raw),
                   raw)
        self._remote_type_filter = key
        self._rebuild_remote_table()

    def _on_type_filter_selected(self):
        self._on_type_filter_changed()

    def _on_search_match_path_changed(self):
        """v7 C-S7: toggling "含路径" re-runs (or clears) the search."""
        self._search_match_path = bool(self.search_match_path_var.get())
        self._on_search_mode_changed()

    def _remote_type_matches(self, f: RemoteFile) -> bool:
        """v7 C-S3: does this row pass the current type filter?
        Folders always pass (they are containers, not files)."""
        key = self._remote_type_filter
        if not key or getattr(f, "is_dir", False):
            return True
        if key == "apk":
            return Path(f.name).suffix.lower() in APK_EXTS
        if key == "文档":
            return Path(f.name).suffix.lower() in DOC_EXTS
        return get_file_type(f.name) == key

    def _search_remote(self, query: str):
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        conn = self._conn_for(device.id)
        if conn is None:
            return
        search = conn.search_remote
        self._remote_search_query = query
        self.status_var.set(f"正在全目录搜索“{query}”……")

        def _run():
            try:
                # v7 C-S7: "含路径" switch -> match_path=True (v7 core
                # contract); older core builds take only the query.
                try:
                    result = search(query, match_path=self._search_match_path)
                except TypeError:
                    result = search(query)
                if isinstance(result, tuple):
                    matches, truncated = result[0], bool(result[1])
                else:
                    matches, truncated = result or [], False
                self.dispatcher.post(
                    lambda m=matches, t=truncated, q=query:
                    self._display_search_results(m, t, q))
            except Exception as exc:
                debug_log(f"远程搜索失败: {exc!r}")
                self.dispatcher.post(
                    lambda ex=exc: (self._notify(f"搜索失败：{compact_error(ex)}"),
                                    self._rebuild_remote_table()))

        threading.Thread(target=_run, daemon=True).start()

    def _display_search_results(self, matches, truncated: bool, query: str):
        if self._closing or query != self.search_var.get().strip():
            return  # the user already typed something else
        if not self._remote_search_active:
            # Keep the real listing (and its checks) so clearing the
            # query restores it without another round trip.
            self._remote_listing_cache = list(self.remote_files)
            self._file_checked_cache = dict(self.file_checked)
        self.remote_files = list(matches or [])
        self._remote_search_active = True
        self._remote_search_query = query
        self.file_checked = {self._remote_row_key(f): False
                             for f in self.remote_files if not f.is_dir}
        self._rebuild_remote_table()
        note = "（结果可能不全）" if truncated else ""
        self.status_var.set(f"搜索“{query}”：找到 {len(self.remote_files)} 个{note}")

    def _clear_remote_search(self):
        """Leave search mode and restore the folder listing."""
        self._remote_search_active = False
        self._remote_search_query = ""
        if self._remote_listing_cache is not None:
            self.remote_files = list(self._remote_listing_cache)
            self._remote_listing_cache = None
            if self._file_checked_cache is not None:
                self.file_checked = dict(self._file_checked_cache)
                self._file_checked_cache = None
            else:
                self.file_checked = {f.name: False for f in self.remote_files
                                     if not f.is_dir}
            self._rebuild_remote_table()
        else:
            self.refresh_active_device()

    # -- remote row keys (search mode shows the full relative path) --------
    def _remote_row_key(self, f: RemoteFile) -> str:
        """Tree iid / checkbox key for a remote row. In search mode the
        same file name can appear in several folders, so the full
        relative path is the key."""
        if self._remote_search_active:
            return f.rel_path or f.name
        return f.name

    def _remote_file_for_key(self, key: str):
        for f in self.remote_files:
            if self._remote_row_key(f) == key:
                return f
        return None

    def _remote_full_path_for(self, f: RemoteFile) -> str:
        """Absolute remote path for a row (search mode: from rel_path)."""
        if self._remote_search_active and f.rel_path:
            rel = f.rel_path.lstrip("/")
            return REMOTE_ROOT.rstrip("/") + "/" + rel
        return self._remote_full_path(f.name)

    def _debounce_queue_search(self):
        self._cancel_after_id("_queue_search_after_id")
        self._queue_search_after_id = self.root.after(
            200, self._on_queue_search_timeout)

    def _on_queue_search_timeout(self):
        self._queue_search_after_id = None
        if not self._closing:
            self._rebuild_queue_table()

    # -- theme: styles + tags only, never rebuild tables ------------------
    def _setup_style(self):
        p = palette(self.config_manager.theme_dark)
        self.p = p
        if not hasattr(self, "style"):
            self.style = ttk.Style(self.root)
            try:
                self.style.theme_use("clam")
            except tk.TclError:
                pass
        s = self.style
        font = (FONT_FAMILY, 10)
        s.configure(".", font=font, background=p["BG"], foreground=p["TEXT_PRIMARY"])
        s.configure("Card.TFrame", background=p["CARD_BG"], relief="solid", borderwidth=1)
        s.configure("Title.TLabel", background=p["BG"], foreground=p["TEXT_PRIMARY"],
                    font=(FONT_FAMILY, 18, "bold"))
        s.configure("Subtitle.TLabel", background=p["BG"], foreground=p["TEXT_SECONDARY"],
                    font=(FONT_FAMILY, 9))
        s.configure("CardTitle.TLabel", background=p["CARD_BG"], foreground=p["TEXT_SECONDARY"],
                    font=(FONT_FAMILY, 9))
        s.configure("CardValue.TLabel", background=p["CARD_BG"], foreground=p["TEXT_PRIMARY"],
                    font=(FONT_FAMILY, 14, "bold"))
        # Device rows: no hardcoded widget backgrounds any more, so a
        # theme switch repaints them via the style (v2 left them stale).
        s.configure("DeviceName.TLabel", background=p["CARD_BG"],
                    foreground=p["TEXT_PRIMARY"], font=(FONT_FAMILY, 10, "bold"))
        s.configure("DeviceAddr.TLabel", background=p["CARD_BG"],
                    foreground=p["TEXT_SECONDARY"], font=(FONT_FAMILY, 8))
        s.configure("DeviceStatus.TLabel", background=p["CARD_BG"],
                    foreground=p["TEXT_SECONDARY"], font=(FONT_FAMILY, 9))
        # v5 M9: offline devices go grey (status text also carries the
        # last-seen time, see _device_offline_text).
        s.configure("DeviceStatusOffline.TLabel", background=p["CARD_BG"],
                    foreground="#9a9a9a", font=(FONT_FAMILY, 9))
        s.configure("Accent.TButton", background=p["ACCENT"], foreground="#ffffff",
                    font=(FONT_FAMILY, 10, "bold"), padding=(13, 8), borderwidth=0)
        s.map("Accent.TButton", background=[("active", p["ACCENT_DARK"])])
        s.configure("Secondary.TButton", background=p["CARD_BG"], foreground=p["ACCENT"],
                    font=(FONT_FAMILY, 9, "bold"), padding=(10, 7), borderwidth=1)
        s.configure("Treeview", background=p["ROW_EVEN"], fieldbackground=p["ROW_EVEN"],
                    foreground=p["TEXT_PRIMARY"], rowheight=29, borderwidth=0)
        s.configure("Treeview.Heading", background=p["HEADING_BG"],
                    foreground=p["TEXT_PRIMARY"], font=(FONT_FAMILY, 9, "bold"))
        s.map("Treeview", background=[("selected", p["ROW_SELECTED"])],
              foreground=[("selected", p["TEXT_PRIMARY"])])
        s.configure("Horizontal.TProgressbar", background=p["ACCENT"],
                    troughcolor=p["TROUGH"], borderwidth=0)
        self.root.configure(bg=p["BG"])
        for tree in (getattr(self, "queue_tree", None), getattr(self, "file_tree", None)):
            if tree is not None:
                tree.tag_configure("odd", background=p["ROW_ODD"])
                tree.tag_configure("even", background=p["ROW_EVEN"])
                tree.tag_configure("checked", background=p["ROW_SELECTED"],
                                   foreground=p["TEXT_PRIMARY"])
        if hasattr(self, "device_canvas"):
            self.device_canvas.configure(background=p["CARD_BG"])

    def toggle_theme(self):
        self.config_manager.theme_dark = not self.config_manager.theme_dark
        self._setup_style()
        if hasattr(self, "theme_btn"):
            self.theme_btn.configure(
                text="浅色模式" if self.config_manager.theme_dark else "深色模式")
        self._save_config_debounced()
        self._notify("已切换为" + ("深色模式" if self.config_manager.theme_dark else "浅色模式"))

    def _notify(self, text: str):
        self.status_var.set(text)
        self._recent_notices.append(text)
        if hasattr(self, "recent_label"):
            self.recent_label.configure(text="\n".join(self._recent_notices))
        debug_log(text)

    # -- UI ---------------------------------------------------------------
    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=(10, 10, 10, 8))
        outer.pack(fill=tk.BOTH, expand=True)

        header = ttk.Frame(outer)
        header.pack(fill=tk.X, pady=(0, 9))
        ttk.Label(header, text="Windows FTP", style="Title.TLabel").pack(side=tk.LEFT)
        ttk.Label(header, text="  Tk 兼容模式", style="Subtitle.TLabel").pack(side=tk.LEFT, pady=(8, 0))
        self.theme_btn = ttk.Button(header, text="深色模式" if not self.config_manager.theme_dark else "浅色模式",
                                    command=self.toggle_theme)
        self.theme_btn.pack(side=tk.RIGHT)
        ttk.Button(header, text="设置", command=self._settings_dialog).pack(side=tk.RIGHT, padx=5)
        ttk.Button(header, text="扫描设备", command=self.scan_all_devices).pack(side=tk.RIGHT, padx=5)

        self.summary_var = tk.StringVar(value="正在准备工作区……")
        ttk.Label(outer, textvariable=self.summary_var, style="Subtitle.TLabel").pack(anchor=tk.W, pady=(0, 9))

        main = ttk.Panedwindow(outer, orient=tk.HORIZONTAL)
        main.pack(fill=tk.BOTH, expand=True)

        # devices
        device_panel = ttk.Frame(main, style="Card.TFrame", padding=8)
        main.add(device_panel, weight=0)
        dhead = ttk.Frame(device_panel, style="Card.TFrame")
        dhead.pack(fill=tk.X)
        ttk.Label(dhead, text="设备书签", style="CardValue.TLabel").pack(side=tk.LEFT)
        ttk.Button(dhead, text="+", width=3, command=lambda: self._device_dialog(None)).pack(side=tk.RIGHT)
        self.device_summary_var = tk.StringVar(value="可勾选多个目标设备")
        ttk.Label(device_panel, textvariable=self.device_summary_var, style="CardTitle.TLabel").pack(anchor=tk.W, pady=(0, 7))
        dact = ttk.Frame(device_panel, style="Card.TFrame")
        dact.pack(fill=tk.X, pady=(0, 7))
        ttk.Button(dact, text="全选", command=lambda: self.select_all_devices(True)).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 3))
        ttk.Button(dact, text="清空", command=lambda: self.select_all_devices(False)).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=3)
        ttk.Button(dact, text="刷新", command=self.scan_all_devices).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(3, 0))
        ttk.Button(device_panel, text="扫描局域网 FTP",
                   command=self._open_lan_scan_dialog).pack(fill=tk.X, pady=(0, 7))
        # v7 B-M9: device import/export (passwords are never exported).
        ie = ttk.Frame(device_panel, style="Card.TFrame")
        ie.pack(fill=tk.X, pady=(0, 7))
        ttk.Button(ie, text="导入设备", command=self._import_devices).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 3))
        ttk.Button(ie, text="导出设备", command=self._export_devices).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(3, 0))
        # v8 M4: filter the device list by name / note / group.
        # Filtering only hides rows — device_vars and the active
        # device are never dropped (see _rebuild_device_rows).
        dsearch = ttk.Frame(device_panel, style="Card.TFrame")
        dsearch.pack(fill=tk.X, pady=(0, 7))
        ttk.Label(dsearch, text="搜索", style="CardTitle.TLabel").pack(side=tk.LEFT)
        self._device_search_var = tk.StringVar(value="")
        ttk.Entry(dsearch, textvariable=self._device_search_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
        self._device_search_var.trace_add(
            "write", lambda *a: self._rebuild_device_rows())
        self.device_empty_label = ttk.Label(
            device_panel, text="还没有设备 — 点 + 添加一台手机。\n先在手机上打开 FTP 服务，再点“扫描设备”。",
            style="CardTitle.TLabel", wraplength=220, justify=tk.LEFT)
        self.device_empty_label.pack(fill=tk.X, pady=(0, 4))
        # Scrollable device list (v2 had no scrollbar at all).
        device_list_wrap = ttk.Frame(device_panel, style="Card.TFrame")
        device_list_wrap.pack(fill=tk.BOTH, expand=True)
        self.device_canvas = tk.Canvas(device_list_wrap, background=self.p["CARD_BG"],
                                       highlightthickness=0, width=220)
        device_vsb = ttk.Scrollbar(device_list_wrap, orient=tk.VERTICAL,
                                   command=self.device_canvas.yview)
        self.device_canvas.configure(yscrollcommand=device_vsb.set)
        self.device_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        device_vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.device_list_frame = ttk.Frame(self.device_canvas, style="Card.TFrame")
        self._device_window_id = self.device_canvas.create_window(
            0, 0, window=self.device_list_frame, anchor="nw")

        def _device_canvas_configure(_event=None):
            self.device_canvas.itemconfigure(
                self._device_window_id, width=self.device_canvas.winfo_width())
            self.device_canvas.configure(scrollregion=self.device_canvas.bbox("all"))

        self.device_list_frame.bind("<Configure>", _device_canvas_configure)
        self.device_canvas.bind("<Configure>", _device_canvas_configure)
        self.device_canvas.bind("<MouseWheel>",
                                lambda e: self.device_canvas.yview_scroll(
                                    -1 if e.delta > 0 else 1, "units"))

        # queue
        queue_frame = ttk.Frame(main, style="Card.TFrame", padding=8)
        main.add(queue_frame, weight=1)
        qhead = ttk.Frame(queue_frame, style="Card.TFrame")
        qhead.pack(fill=tk.X)
        ttk.Label(qhead, text="本地待发送", style="CardValue.TLabel").pack(side=tk.LEFT)
        ttk.Button(qhead, text="添加文件夹", command=self.add_local_folder).pack(side=tk.RIGHT, padx=2)
        ttk.Button(qhead, text="添加", command=self.add_local_files).pack(side=tk.RIGHT, padx=2)
        ttk.Button(qhead, text="移除", command=self.remove_selected_local_files).pack(side=tk.RIGHT, padx=2)
        ttk.Button(qhead, text="重试", command=self.retry_failed_local_files).pack(side=tk.RIGHT, padx=2)
        ttk.Button(qhead, text="全部继续", command=self._resume_all_tasks).pack(side=tk.RIGHT, padx=2)
        ttk.Button(qhead, text="全部暂停", command=self._pause_all_tasks).pack(side=tk.RIGHT, padx=2)
        # v8 M10: export / import the pending queue as JSON.
        ttk.Button(qhead, text="导出清单", command=self._export_queue_manifest).pack(side=tk.RIGHT, padx=2)
        ttk.Button(qhead, text="导入清单", command=self._import_queue_manifest).pack(side=tk.RIGHT, padx=2)
        self.queue_summary_var = tk.StringVar(value="将文件加入队列后，勾选项目并发送到已选设备。")
        ttk.Label(queue_frame, textvariable=self.queue_summary_var, style="Subtitle.TLabel").pack(anchor=tk.W)
        ttk.Label(queue_frame, text="点整行即可勾选 / 取消勾选；双击打开文件所在位置。",
                  style="CardTitle.TLabel").pack(anchor=tk.W)
        qsearch = ttk.Frame(queue_frame, style="Card.TFrame")
        qsearch.pack(fill=tk.X, pady=(2, 4))
        ttk.Label(qsearch, text="搜索", style="CardTitle.TLabel").pack(side=tk.LEFT)
        self.queue_search_var = tk.StringVar(value="")
        queue_search_entry = ttk.Entry(qsearch, textvariable=self.queue_search_var)
        queue_search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
        self.queue_search_var.trace_add("write", lambda *a: self._debounce_queue_search())
        # v6 S5: filter the queue by status.
        ttk.Label(qsearch, text="状态", style="CardTitle.TLabel").pack(side=tk.LEFT, padx=(8, 3))
        self.queue_filter_var = tk.StringVar(value="全部")
        queue_filter = ttk.Combobox(
            qsearch, textvariable=self.queue_filter_var, state="readonly",
            values=["全部", "待发送", "上传中", "已完成", "失败", "待确认", "已暂停"],
            width=9)
        queue_filter.pack(side=tk.LEFT)
        queue_filter.bind("<<ComboboxSelected>>",
                          lambda _e: self._rebuild_queue_table())
        ttk.Label(queue_frame, text="Tk 模式不支持拖拽（避免闪退），请用“添加”按钮选择文件。",
                  style="CardTitle.TLabel").pack(anchor=tk.W, pady=(0, 6))
        qtable = ttk.Frame(queue_frame, style="Card.TFrame")
        qtable.pack(fill=tk.BOTH, expand=True)
        self.queue_tree = ttk.Treeview(qtable, columns=[c[0] for c in QUEUE_COLUMNS],
                                       show="headings", selectmode="extended")
        for cid, title, width in QUEUE_COLUMNS:
            self.queue_tree.heading(cid, text=title)
            self.queue_tree.column(cid, width=width, stretch=(cid in ("name", "error")))
        self.queue_tree.grid(row=0, column=0, sticky="nsew")
        qvsb = ttk.Scrollbar(qtable, orient=tk.VERTICAL, command=self.queue_tree.yview)
        qvsb.grid(row=0, column=1, sticky="ns")
        self.queue_tree.configure(yscrollcommand=qvsb.set)
        qtable.rowconfigure(0, weight=1)
        qtable.columnconfigure(0, weight=1)
        self.queue_tree.bind("<Button-1>", self._on_queue_click)
        self.queue_tree.bind("<Double-1>", self._on_queue_double_click)
        self.queue_tree.bind("<Button-3>", self._on_queue_right_click)
        # v6 D-11: keyboard shortcuts (tree has focus, never hijacked
        # inside text inputs): Space toggles, Ctrl+A checks all
        # visible, Delete removes the checked rows.
        self.queue_tree.bind("<space>", self._on_queue_key)
        self.queue_tree.bind("<Control-a>", self._on_queue_key)
        self.queue_tree.bind("<Control-A>", self._on_queue_key)
        self.queue_tree.bind("<Delete>", self._on_queue_key)
        # v7 B-M7: queue reorder — Ctrl+Up / Ctrl+Down move the
        # selected row, Ctrl+Home moves it to the top.
        self.queue_tree.bind("<Control-Up>", self._on_queue_reorder_key)
        self.queue_tree.bind("<Control-Down>", self._on_queue_reorder_key)
        self.queue_tree.bind("<Control-Home>", self._on_queue_reorder_key)
        # v6 D-15: hovering the error column shows the full error text.
        self.queue_tree.bind("<Motion>", self._on_queue_hover)
        self.queue_tree.bind("<Leave>", lambda _e: self._hide_error_tip())
        self._error_tip_win = None
        self._error_tip_after = None
        self.queue_empty_label = ttk.Label(
            queue_frame, text="队列还是空的 — 点“添加”选文件，或点“添加文件夹”传整个文件夹。",
            style="CardTitle.TLabel", wraplength=520, justify=tk.LEFT)
        self.queue_empty_label.pack(fill=tk.X, pady=(6, 0))

        # remote
        remote_frame = ttk.Frame(main, style="Card.TFrame", padding=8)
        main.add(remote_frame, weight=1)
        rhead = ttk.Frame(remote_frame, style="Card.TFrame")
        rhead.pack(fill=tk.X)
        self.active_device_var = tk.StringVar(value="未选择设备")
        ttk.Label(rhead, textvariable=self.active_device_var, style="CardValue.TLabel").pack(side=tk.LEFT)
        ttk.Button(rhead, text="⬇ 取回", style="Accent.TButton", command=self.download_selected).pack(side=tk.RIGHT, padx=2)
        ttk.Button(rhead, text="全选", command=lambda: self.set_all_files(True)).pack(side=tk.RIGHT, padx=2)
        ttk.Button(rhead, text="刷新", command=self.refresh_active_device).pack(side=tk.RIGHT, padx=2)
        crumb = ttk.Frame(remote_frame, style="Card.TFrame")
        crumb.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(crumb, text="⬆ 返回上级", command=self._go_remote_parent).pack(side=tk.LEFT)
        ttk.Button(crumb, text="新建文件夹", command=self._new_remote_folder).pack(side=tk.LEFT, padx=6)
        ttk.Button(crumb, text="回收站", command=self._open_trash_dialog).pack(side=tk.LEFT, padx=6)
        ttk.Button(crumb, text="清理过期临时文件",
                   command=self._cleanup_remote_stale_temps).pack(side=tk.LEFT, padx=6)
        # v8 M3: one click cleans empty remote folders (leaf-only).
        ttk.Button(crumb, text="清理空文件夹",
                   command=self._clean_empty_folders).pack(side=tk.LEFT, padx=6)
        # v6 D-12: the breadcrumb is clickable segments, not a label.
        self.crumb_seg_frame = ttk.Frame(crumb, style="Card.TFrame")
        self.crumb_seg_frame.pack(side=tk.LEFT, padx=(6, 0), fill=tk.X, expand=True)
        self.crumb_var = tk.StringVar(value=f"远程：{REMOTE_ROOT}")
        rctx = ttk.Frame(remote_frame, style="Card.TFrame")
        rctx.pack(fill=tk.X, pady=(4, 0))
        ttk.Label(rctx, text=f"远程目录：{REMOTE_ROOT}", style="CardTitle.TLabel").pack(side=tk.LEFT)
        # v6 S1: free space on the phone ("未知" when unreadable).
        self.free_space_var = tk.StringVar(value=self._free_space_text)
        ttk.Label(rctx, textvariable=self.free_space_var,
                  style="CardTitle.TLabel").pack(side=tk.LEFT, padx=(10, 0))
        # v8 S3: total size of the checked remote items.
        self._checked_size_var = tk.StringVar(value="")
        ttk.Label(rctx, textvariable=self._checked_size_var,
                  style="CardTitle.TLabel").pack(side=tk.LEFT, padx=(10, 0))
        # v8: the search row used to share rctx with the (long)
        # remote-dir + free-space labels — at the fixed 1360x880
        # window the row needed ~875px but got ~434px, so the search
        # entry was squeezed to 1x1 and unmapped (Ctrl+F could not
        # focus it; caught by the v7 smoke test). Its own row now.
        rctx2 = ttk.Frame(remote_frame, style="Card.TFrame")
        rctx2.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(rctx2, text="搜索", style="CardTitle.TLabel").pack(side=tk.RIGHT, padx=(6, 3))
        self.search_var = tk.StringVar(value="")
        search_entry = ttk.Entry(rctx2, textvariable=self.search_var, width=16)
        search_entry.pack(side=tk.RIGHT)
        self.search_entry = search_entry  # v7 C-S9: Ctrl+F focuses it
        self.search_var.trace_add("write", lambda *a: self._debounce_search())
        # v6 M6: search the whole remote tree, not just this folder.
        # (v6 named this search_recursive_var in _build_ui but
        # _search_recursive_var everywhere else — the toggle crashed
        # with AttributeError; v7 unifies on the underscored name.)
        self._search_recursive_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(rctx2, text="搜全部子目录",
                        variable=self._search_recursive_var,
                        command=self._on_search_mode_changed).pack(side=tk.RIGHT, padx=(6, 0))
        # v7 C-S7: also match the file's relative path, not just its name.
        self.search_match_path_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(rctx2, text="含路径",
                        variable=self.search_match_path_var,
                        command=self._on_search_match_path_changed).pack(side=tk.RIGHT, padx=(6, 0))
        # v7 C-S3: filter the remote listing by file type (stacks
        # with the search box).
        self._remote_type_var = tk.StringVar(value="")
        type_filter = ttk.Combobox(
            rctx2, textvariable=self._remote_type_var, state="readonly",
            values=[label for label, _ in REMOTE_TYPE_FILTERS], width=9)
        type_filter.pack(side=tk.RIGHT, padx=(6, 0))
        type_filter.set("全部类型")
        type_filter.bind("<<ComboboxSelected>>",
                         lambda _e: self._on_type_filter_selected())
        table = ttk.Frame(remote_frame, style="Card.TFrame")
        table.pack(fill=tk.BOTH, expand=True)
        self.file_tree = ttk.Treeview(table, columns=[c[0] for c in REMOTE_COLUMNS],
                                      show="headings", selectmode="extended")
        for cid, title, width in REMOTE_COLUMNS:
            self.file_tree.heading(cid, text=title,
                                   command=lambda c=cid: self._sort_remote_files(c))
            self.file_tree.column(cid, width=width, stretch=(cid == "name"))
        self.file_tree.grid(row=0, column=0, sticky="nsew")
        fvsb = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.file_tree.yview)
        fvsb.grid(row=0, column=1, sticky="ns")
        self.file_tree.configure(yscrollcommand=fvsb.set)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.file_tree.bind("<Button-1>", self._on_file_click)
        self.file_tree.bind("<Double-1>", self._on_file_double_click)
        self.file_tree.bind("<Button-3>", self._on_file_right_click)
        # v6 D-11: keyboard shortcuts on the remote table.
        self.file_tree.bind("<space>", self._on_remote_key)
        self.file_tree.bind("<Control-a>", self._on_remote_key)
        self.file_tree.bind("<Control-A>", self._on_remote_key)
        # v7 C-S9: F5 refreshes the remote list.
        self.file_tree.bind("<F5>", lambda _e: self.refresh_active_device())
        self.remote_empty_label = ttk.Label(
            remote_frame, text="这个目录是空的。", style="CardTitle.TLabel",
            wraplength=520, justify=tk.LEFT)
        self.remote_empty_label.pack(fill=tk.X, pady=(6, 0))
        # v5 M5: the label doubles as the "加载失败，点我重试" button.
        self.remote_empty_label.bind("<Button-1>", self._on_remote_empty_click)

        # monitor
        monitor = ttk.Frame(outer, style="Card.TFrame", padding=(10, 8))
        monitor.pack(fill=tk.X, pady=(9, 0))
        mhead = ttk.Frame(monitor, style="Card.TFrame")
        mhead.pack(fill=tk.X)
        ttk.Label(mhead, text="传输监视器", style="CardValue.TLabel").pack(side=tk.LEFT)
        ttk.Button(mhead, text="⬆ 发送", style="Accent.TButton", command=self.upload_from_queue).pack(side=tk.RIGHT)
        ttk.Button(mhead, text="取消", command=self.engine.cancel_all).pack(side=tk.RIGHT, padx=5)
        ttk.Button(mhead, text="历史", command=lambda: self.show_history(None)).pack(side=tk.RIGHT, padx=5)
        # v7 C-S4: in-app log viewer.
        ttk.Button(mhead, text="日志", command=self._open_log_viewer).pack(side=tk.RIGHT, padx=5)
        ttk.Button(mhead, text="本地目录", command=lambda: self._open_in_explorer(LOCAL_ROOT)).pack(side=tk.RIGHT, padx=5)
        self.transfer_var = tk.StringVar(value="没有传输任务")
        ttk.Label(monitor, textvariable=self.transfer_var, style="Subtitle.TLabel").pack(fill=tk.X, pady=(4, 3))
        self.progress = ttk.Progressbar(monitor, mode="determinate", maximum=100,
                                        style="Horizontal.TProgressbar")
        self.progress.pack(fill=tk.X, pady=(0, 3))
        self.total_var = tk.StringVar(value="总计 0 个任务")
        ttk.Label(monitor, textvariable=self.total_var, style="Subtitle.TLabel").pack(fill=tk.X)
        self.total_progress = ttk.Progressbar(monitor, mode="determinate", maximum=100,
                                              style="Horizontal.TProgressbar")
        self.total_progress.pack(fill=tk.X, pady=(0, 3))
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(monitor, textvariable=self.status_var, style="Subtitle.TLabel").pack(fill=tk.X)
        self.recent_label = ttk.Label(monitor, text="", style="Subtitle.TLabel",
                                      justify=tk.LEFT, anchor=tk.W)
        self.recent_label.pack(fill=tk.X)
        # v7 C-S9: Ctrl+F focuses the remote search box (unless the
        # user is already typing in a text input, where Ctrl+F keeps
        # its usual meaning).
        self.root.bind("<Control-f>", self._on_focus_search_key)
        self.root.bind("<Control-F>", self._on_focus_search_key)

    def _on_focus_search_key(self, event):
        """v7 C-S9: Ctrl+F focuses the remote search entry."""
        focused = self.root.focus_get()
        if isinstance(focused, (tk.Entry, tk.Text, ttk.Entry, ttk.Combobox)):
            return None
        try:
            self.search_entry.focus_set()
            self.search_entry.select_range(0, tk.END)
        except Exception:
            pass
        return "break"

    def _open_in_explorer(self, path: Path):
        # v6 P2-7: a deleted file used to do nothing at all on
        # double-click; say so instead of failing silently.
        if not Path(path).exists():
            try:
                messagebox.showwarning("打不开", f"文件或文件夹不存在，可能已被删除：\n{path}",
                                       parent=self.root)
            except tk.TclError:
                pass
            return
        try:
            if hasattr(os, "startfile"):
                os.startfile(str(path))
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception as exc:
            debug_log(f"打开资源管理器失败: {exc}")
            try:
                messagebox.showerror("打开失败", f"无法打开 {path}：{exc}", parent=self.root)
            except tk.TclError:
                pass

    # -- empty states ---------------------------------------------------------
    def _update_empty_states(self):
        if hasattr(self, "device_empty_label"):
            if not self.devices:
                self.device_empty_label.pack(fill=tk.X, pady=(0, 4))
            else:
                self.device_empty_label.pack_forget()
        if hasattr(self, "queue_empty_label"):
            if not self.local_files:
                self.queue_empty_label.pack(fill=tk.X, pady=(6, 0))
            else:
                self.queue_empty_label.pack_forget()
        if hasattr(self, "remote_empty_label"):
            if self.active_device_id is None:
                self.remote_empty_label.configure(
                    text="还没有选择设备 — 在左侧点一行设备即可勾选并设为当前设备。")
                self.remote_empty_label.pack(fill=tk.X, pady=(6, 0))
            elif not self.remote_files:
                if self._remote_load_error:
                    # v5 M5: a failed listing is not an empty folder.
                    self.remote_empty_label.configure(
                        text="加载失败，点我重试。")
                    try:
                        self.remote_empty_label.configure(cursor="hand2")
                    except tk.TclError:
                        pass
                else:
                    self.remote_empty_label.configure(
                        text="这个目录是空的 — 可以把文件发到这台设备，或点“新建文件夹”。")
                    try:
                        self.remote_empty_label.configure(cursor="")
                    except tk.TclError:
                        pass
                self.remote_empty_label.pack(fill=tk.X, pady=(6, 0))
            else:
                self.remote_empty_label.pack_forget()

    def _on_remote_empty_click(self, _event=None):
        """v5 M5: clicking the "加载失败，点我重试" label retries."""
        if self._remote_load_error and self.active_device_id:
            self._remote_load_error = ""
            self.refresh_active_device()

    # -- devices ------------------------------------------------------------
    def _rebuild_device_rows(self):
        # Preserve selections + active device across the rebuild (v2 wiped them).
        saved_selection = {did: var.get() for did, var in self.device_vars.items()}
        saved_active = self.active_device_id
        for child in self.device_list_frame.winfo_children():
            child.destroy()
        self.device_rows.clear()
        # v8 M4: the search filter hides rows but must NOT drop their
        # selection state — device_vars are kept for every device
        # (reused when the row comes back), only the rows are rebuilt.
        # v6 S3: pinned devices first, then by group, then by name.
        def _device_sort_key(device):
            pinned = 0 if device.pinned else 1
            group = device.group or ""
            return (pinned, group.lower(), device.display_name.lower())
        for device in sorted(self.devices, key=_device_sort_key):
            if not self._device_matches_search(device):
                continue
            var = self.device_vars.get(device.id)
            if var is None:
                var = tk.BooleanVar(value=saved_selection.get(device.id, False))
                self.device_vars[device.id] = var
            else:
                var.set(saved_selection.get(device.id, var.get()))
            row = ttk.Frame(self.device_list_frame, style="Card.TFrame")
            row.pack(fill=tk.X, pady=3)
            # The Checkbutton is a visual indicator only: its built-in
            # click toggles the variable and fires the command. Row
            # clicks are a separate, single toggle path (see below).
            cb = ttk.Checkbutton(row, variable=var,
                                 command=lambda did=device.id: self._on_device_checked(did))
            cb.pack(side=tk.LEFT, padx=(4, 2))
            text = ttk.Frame(row, style="Card.TFrame")
            text.pack(side=tk.LEFT, fill=tk.X, expand=True)
            # v6 S3: "[group] name" + pin marker; note on the address line.
            name_var = tk.StringVar(value=self._device_display_name(device))
            name_label = ttk.Label(text, textvariable=name_var, style="DeviceName.TLabel")
            name_label.pack(anchor=tk.W)
            address_var = tk.StringVar(value=self._device_display_address(device))
            addr_label = ttk.Label(text, textvariable=address_var, style="DeviceAddr.TLabel")
            addr_label.pack(anchor=tk.W)
            status_var = tk.StringVar(value=self.device_status.get(device.id, "● 未连接"))
            status_label = ttk.Label(row, textvariable=status_var, style="DeviceStatus.TLabel",
                                     width=10)
            status_label.pack(side=tk.LEFT, padx=(0, 5))
            edit_btn = ttk.Button(row, text="✎", width=3,
                                  command=lambda d=device: self._device_dialog(d))
            edit_btn.pack(side=tk.RIGHT, padx=(0, 6))
            self.device_rows[device.id] = {
                "name_var": name_var, "address_var": address_var,
                "status_var": status_var, "status_label": status_label}
            if not device.enabled:
                status_var.set("● 已停用")
            # Row-click toggle: clicking anywhere on the row / its text
            # / its labels toggles the device. The edit button is not
            # bound, so its click never also toggles.
            for widget in (row, text, name_label, addr_label, status_label):
                widget.configure(cursor="hand2")
                widget.bind("<Button-1>",
                            lambda e, did=device.id: self._on_device_row_click(e, did))
        self.active_device_id = saved_active if saved_active in self.device_rows else \
            (saved_active if any(d.id == saved_active for d in self.devices) else None)
        self._update_empty_states()

    def _on_device_row_click(self, event, device_id: str):
        device = next((d for d in self.devices if d.id == device_id), None)
        if not device or not device.enabled:
            return
        # A double-click is two Button-1s: suppress the second toggle.
        if self._is_double_click("device", device_id):
            return
        var = self.device_vars.get(device_id)
        if var is None:
            return
        var.set(not var.get())
        self._on_device_checked(device_id)

    def _device_display_name(self, device: Device) -> str:
        """v6 S3: "[group] name" with a pin marker when pinned."""
        group = device.group or ""
        pin = "📌 " if device.pinned else ""
        text = f"{pin}[{group}] {device.display_name}" if group \
            else f"{pin}{device.display_name}"
        # v8 M5: devices first seen by a scan in this session keep
        # their "新发现" mark until the app restarts.
        if device.id in getattr(self, "_scan_new_device_ids", set()):
            text += " · 新发现"
        return text

    def _device_display_address(self, device: Device) -> str:
        note = device.note or ""
        addr = f"{device.host} : {device.port}"
        # v8 M6: the configured IP no longer matches the IP the
        # device was last seen online at — say so on the row instead
        # of silently failing to connect.
        last_ip = getattr(device, "last_seen_ip", "") or ""
        if last_ip and last_ip != device.host:
            addr += f" · IP 已变（上次 {last_ip}）"
        return f"{addr} · {note}" if note else addr

    def _note_device_seen(self, device: Device):
        """v8 M6: a successful probe / listing proves this device is
        online at its current IP. Record the time and the IP (the
        IP-changed flag in _device_display_address compares against
        it). Harmless when the core has not landed last_seen_ip yet:
        the attribute is set on the object and persisted once the
        core adds it to the saved dict (same pattern as v7
        speed_limit_kbps)."""
        device.last_seen = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        try:
            setattr(device, "last_seen_ip", device.host)
        except Exception:
            pass
        self._refresh_device_row(device)
        self._save_config_debounced()

    def _device_matches_search(self, device: Device) -> bool:
        """v8 M4: device-panel search (name / note / group)."""
        query = ""
        var = getattr(self, "_device_search_var", None)
        if var is not None:
            query = var.get().strip().lower()
        if not query:
            return True
        hay = " ".join([device.display_name, device.note or "",
                        device.group or "", device.host]).lower()
        return query in hay

    def _refresh_device_row(self, device: Device):
        row = self.device_rows.get(device.id)
        if row:
            row["name_var"].set(self._device_display_name(device))
            row["address_var"].set(self._device_display_address(device))

    def _on_device_checked(self, device_id: str):
        selected = self.selected_devices()
        if selected and self.active_device_id not in [d.id for d in selected]:
            self._set_active_device(selected[0])
        elif not selected:
            self.active_device_id = None
            self.active_device_var.set("未选择设备")
            self._clear_remote_files()
        self._update_summary()

    def _set_active_device(self, device: Device):
        self.active_device_id = device.id
        self.active_device_var.set(f"当前：{device.display_name}")
        # v4: return to the device's last remote directory when we
        # have one; a bad one falls back to REMOTE_ROOT on listing
        # failure (see _on_list_remote_failed).
        last = device.last_remote_dir or ""
        if isinstance(last, str) and last.startswith(REMOTE_ROOT):
            self.current_remote_dir = last if last.endswith("/") else last + "/"
        else:
            self.current_remote_dir = REMOTE_ROOT
        self._update_crumb()
        self.refresh_active_device()

    def _set_device_status(self, device_id: str, status: str):
        self.device_status[device_id] = status
        row = self.device_rows.get(device_id)
        if row:
            row["status_var"].set(status)
            # v5 M9: offline rows go grey; anything else uses the
            # normal status style.
            label = row.get("status_label")
            if label is not None:
                try:
                    label.configure(
                        style="DeviceStatusOffline.TLabel" if "离线" in status
                        else "DeviceStatus.TLabel")
                except tk.TclError:
                    pass
        self._update_summary()

    def selected_devices(self) -> List[Device]:
        return [d for d in self.devices
                if d.enabled and self.device_vars.get(d.id) is not None
                and self.device_vars[d.id].get()]

    def select_all_devices(self, value: bool):
        for device in self.devices:
            var = self.device_vars.get(device.id)
            if var:
                var.set(value and device.enabled)
        selected = self.selected_devices()
        if selected:
            self._set_active_device(selected[0])
        else:
            self.active_device_id = None
            self.active_device_var.set("未选择设备")
            self._clear_remote_files()
        self._update_summary()

    def scan_all_devices(self):
        if not self.devices:
            self.status_var.set("没有设备。点击“+”创建设备。")
            return
        self.status_var.set("正在并行检测设备……")
        for device in self.devices:
            if not device.enabled:
                self._set_device_status(device.id, "● 已停用")
                continue
            if device.id in self._probing:
                continue  # v5 P1-7: re-entry guard, no duplicate probes
            self._probing.add(device.id)
            self._set_device_status(device.id, "● 连接中…")
            threading.Thread(target=self._probe_device, args=(device,), daemon=True).start()

    def _probe_ftp_ports(self, host: str) -> List[Tuple[int, Tuple[bool, str]]]:
        """v8 M7: try 2121 then 21 for one host. Prefers the v8 core
        contract lan_scan.probe_ftp_port(host, port) -> (ok, banner);
        older cores fall back to a raw socket connect + greeting read
        (only "220" counts as an FTP server). Returns
        [(port, (ok, message)), ...] in try order."""
        results: List[Tuple[int, Tuple[bool, str]]] = []
        probe = getattr(lan_scan_module, "probe_ftp_port", None)
        for port in (2121, 21):
            if callable(probe):
                try:
                    ok, banner = probe(host, port)
                    results.append((port, (bool(ok), str(banner or ""))))
                    continue
                except Exception as exc:
                    results.append((port, (False, compact_error(exc))))
                    continue
            try:
                with socket.create_connection((host, port), timeout=2.0) as sock:
                    sock.settimeout(2.0)
                    greeting = sock.recv(256).decode("utf-8", "replace").strip()
                if greeting.startswith("220"):
                    results.append((port, (True, greeting)))
                else:
                    results.append((port, (False, f"无 220 问候：{greeting[:40]}")))
            except Exception as exc:
                results.append((port, (False, compact_error(exc))))
        return results

    def _probe_single_device(self, device: Device):
        """Probe one device (used after saving it in the device
        dialog). v6 called this name but never defined it — the
        AttributeError was swallowed by Tk's callback handler, so the
        probe silently never ran. Same guard as scan_all_devices:
        never probe a device that is already being probed."""
        if not device.enabled:
            self._set_device_status(device.id, "● 已停用")
            return
        if device.id in self._probing:
            return
        self._probing.add(device.id)
        self._set_device_status(device.id, "● 连接中…")
        threading.Thread(target=self._probe_device, args=(device,), daemon=True).start()

    def _probe_device(self, device: Device):
        conn = self._conn_for(device.id)
        try:
            conn.connect()
            self.dispatcher.post(lambda d=device: self._on_probe_ok(d))
        except Exception as exc:
            debug_log(f"设备 {device.id} 探测失败: {exc}")
            if "正忙" in str(exc):
                # v5 P1-6: the connection is busy because a transfer
                # owns it. Never close it here — close() would abort
                # the running transfer — and never mark the device
                # offline for it; it is mid-transfer.
                self.dispatcher.post(
                    lambda did=device.id: self._set_device_status(did, "● 传输中"))
            else:
                conn.close()
                # v6 S4: say WHY the connection failed in plain
                # language instead of leaving the raw English error.
                category, hint = self._classify_failure(str(exc))
                detail = f"（{category}：{hint}）" if hint else f"（{compact_error(exc)}）"
                self.dispatcher.post(
                    lambda d=device, det=detail: (
                        self._set_device_status(
                            d.id, self._device_offline_text(d)),
                        self.status_var.set(f"{d.display_name} 连接失败{det}")))
        finally:
            self._probing.discard(device.id)

    def _maybe_auto_resume(self, device: Device, was_offline: bool):
        """v6 M9 / v7 A-6 (R8): when a device comes back online, retry
        the tasks that failed because the connection dropped. The
        device id is passed so only that device's failures resume
        (v7 core contract: retry_disconnected_failed(device_id=None));
        older cores take no argument. Manually cancelled or paused
        tasks are never touched (the engine only retries failures
        classified as "断线")."""
        if not was_offline:
            return
        try:
            try:
                retried = int(
                    self.engine.retry_disconnected_failed(device.id) or 0)
            except TypeError:
                retried = int(self.engine.retry_disconnected_failed() or 0)
        except Exception as exc:
            debug_log(f"断线自动续传失败: {exc!r}")
            return
        if retried > 0:
            self._notify(f"{device.display_name} 已重新上线，{retried} 个断线任务自动继续")
            self._update_summary()

    def _sweep_stale_temps(self, device: Device):
        """v6 M1: once per device per session, delete remote
        *.uploading temps older than temp_max_age_days. Runs in a
        worker thread — it does FTP I/O and must never block the UI."""
        if device.id in self._stale_temp_swept:
            return
        self._stale_temp_swept.add(device.id)

        def _run():
            try:
                removed = int(
                    self.engine.cleanup_stale_temps(
                        device, self._temp_max_age_days()) or 0)
            except Exception as exc:
                debug_log(f"清理过期临时文件失败: {exc!r}")
                return
            if removed > 0:
                self.dispatcher.post(
                    lambda n=removed, d=device: self._notify(
                        f"已清理 {d.display_name} 上 {n} 个过期临时文件"))

        threading.Thread(target=_run, daemon=True).start()

    def _cleanup_remote_stale_temps(self):
        """v6 M1: manual trigger for the active device."""
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            messagebox.showwarning("没有当前设备", "请先选择一个在线设备。")
            return
        self._stale_temp_swept.discard(device.id)
        self._sweep_stale_temps(device)
        self._notify(f"正在清理 {device.display_name} 上的过期临时文件……")
        """Probe only one device (used after editing it, not a full rescan)."""
        if not device.enabled:
            self._set_device_status(device.id, "● 已停用")
            return
        if device.id in self._probing:
            return  # v5 P1-7: already probing this device
        self._probing.add(device.id)
        self._set_device_status(device.id, "● 连接中…")
        threading.Thread(target=self._probe_device, args=(device,), daemon=True).start()

    # -- clean empty remote folders (v8 M3) ---------------------------------
    def _clean_empty_folders(self):
        """List the empty folders under the current remote directory
        and ask before deleting them. FTP I/O runs in a worker
        thread; the confirm dialog runs on the GUI thread."""
        if not self.active_device_id:
            messagebox.showwarning("没有当前设备", "请先选择一个在线设备。")
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        self.status_var.set("正在查找空文件夹……")
        rel = self._remote_rel_to_root(self.current_remote_dir)

        def _run():
            try:
                folders = self._find_empty_folders(device, rel)
            except Exception as exc:
                debug_log(f"查找空文件夹失败: {exc!r}")
                self.dispatcher.post(
                    lambda ex=exc: messagebox.showerror(
                        "查找失败", f"查找空文件夹失败：{compact_error(ex)}",
                        parent=self.root))
                return
            self.dispatcher.post(lambda fs=folders, d=device: self._confirm_clean_empty_folders(d, fs))

        threading.Thread(target=_run, daemon=True).start()

    def _find_empty_folders(self, device: Device, rel: str) -> List[str]:
        """v8 M3: leaf-empty folders under rel (relative to
        REMOTE_ROOT). Prefers the v8 core contract
        conn.find_empty_folders(rel); older cores fall back to a
        manual walk with list_files. A folder counts as empty only
        when it holds no files and no subfolders — a parent of an
        empty folder is NOT empty itself (delete the leaves, run
        again for the parent)."""
        conn = self._conn_for(device.id)
        if conn is None:
            raise RuntimeError("设备未连接")
        finder = getattr(conn, "find_empty_folders", None)
        if callable(finder):
            return [str(x) for x in (finder(rel) or [])]
        return self._find_empty_folders_fallback(conn, rel)

    def _find_empty_folders_fallback(self, conn, rel: str) -> List[str]:
        """Manual walk for cores without find_empty_folders:
        list_files is called per directory (list_recursive only
        returns files, so it cannot see empty folders at all)."""
        empty: List[str] = []

        def _walk(dir_rel: str):
            try:
                entries = conn.list_files(
                    REMOTE_ROOT + (dir_rel + "/" if dir_rel else ""))
            except Exception as exc:
                debug_log(f"列出 {dir_rel or '根目录'} 失败: {exc!r}")
                return
            subdirs = [e for e in entries if e.is_dir]
            files = [e for e in entries if not e.is_dir]
            if not subdirs and not files and dir_rel:
                empty.append(dir_rel)
                return
            for sub in subdirs:
                sub_rel = f"{dir_rel}/{sub.name}" if dir_rel else sub.name
                _walk(sub_rel)

        _walk(rel)
        return empty

    def _confirm_clean_empty_folders(self, device: Device, folders: List[str]):
        if not folders:
            messagebox.showinfo("没有空文件夹", "当前目录下没有空文件夹。",
                                parent=self.root)
            self.status_var.set("就绪")
            return
        shown = "\n".join(f"· {f}" for f in folders[:20])
        extra = f"\n……等共 {len(folders)} 个" if len(folders) > 20 else ""
        if not messagebox.askyesno(
                "清理空文件夹",
                f"找到 {len(folders)} 个空文件夹，只删这些空目录，"
                f"非空目录绝不动：\n{shown}{extra}\n\n确定删除吗？",
                parent=self.root):
            self.status_var.set("就绪")
            return
        # Delete via the engine (worker thread, result via
        # on_remote_operation, which refreshes the listing when done).
        entries = [RemoteFile(name=f.rsplit("/", 1)[-1], rel_path=f, is_dir=True)
                   for f in folders]
        self.status_var.set(f"正在删除 {len(folders)} 个空文件夹……")
        self.engine.delete_remote_files(device, entries)

    # -- LAN scan (v4) ------------------------------------------------------
    def _open_lan_scan_dialog(self):
        if self._lan_scan_win is not None and self._lan_scan_win.winfo_exists():
            self._lan_scan_win.lift()
            self._lan_scan_win.focus_set()
            return
        win = tk.Toplevel(self.root)
        self._lan_scan_win = win
        win.title("扫描局域网 FTP")
        win.geometry("520x520")
        win.transient(self.root)
        # No grab is ever taken on this dialog, so closing it (or the
        # Cancel button) can never strand one.
        win.protocol("WM_DELETE_WINDOW", self._close_lan_scan_dialog)
        frame = ttk.Frame(win, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="扫描当前局域网的 /24 网段，找出开了 FTP 服务的设备，"
                              "找到就直接加进设备列表。", wraplength=480,
                  justify=tk.LEFT).pack(anchor=tk.W)
        ttk.Label(frame, text="IP 前缀（/24 网段，例如 192.168.101.）：").pack(
            anchor=tk.W, pady=(10, 2))
        default_prefix = ""
        if callable(default_prefix_for_local_ip):
            try:
                default_prefix = default_prefix_for_local_ip() or ""
            except Exception as exc:
                debug_log(f"获取本机网段失败: {exc!r}")
        # v6 S2: remember the last 3 scan prefixes (most recent first).
        history = [p for p in self._scan_prefix_history
                   if isinstance(p, str) and p]
        if default_prefix and default_prefix not in history:
            history.append(default_prefix)
        self._lan_scan_prefix_var = tk.StringVar(
            value=history[0] if history else "192.168.101.")
        ttk.Combobox(frame, textvariable=self._lan_scan_prefix_var,
                     values=history or ["192.168.101."]).pack(fill=tk.X)
        # v7 C-S5: sweep several remembered prefixes in one run —
        # check any extra prefixes to scan after the main one.
        ttk.Label(frame, text="另外再扫（记住的网段，可多选，一趟全扫完）：").pack(
            anchor=tk.W, pady=(10, 2))
        self._lan_scan_prefix_vars: List[tuple] = []
        extra_box = ttk.Frame(frame)
        extra_box.pack(fill=tk.X)
        for p in history:
            var = tk.BooleanVar(value=False)
            self._lan_scan_prefix_vars.append((p, var))
            ttk.Checkbutton(extra_box, text=p, variable=var).pack(
                side=tk.LEFT, padx=(0, 10))
        if not history:
            ttk.Label(extra_box, text="（暂无记住的网段）").pack(side=tk.LEFT)
        # v7 C-S6: editable scan port list, remembered (default 2121, 21).
        ttk.Label(frame, text="端口（逗号分隔，默认 2121, 21）：").pack(
            anchor=tk.W, pady=(10, 2))
        port_history = [p for p in self._scan_port_history
                        if isinstance(p, str) and p]
        if "2121, 21" not in port_history:
            port_history.insert(0, "2121, 21")
        self._lan_scan_port_var = tk.StringVar(
            value=port_history[0])
        ttk.Combobox(frame, textvariable=self._lan_scan_port_var,
                     values=port_history).pack(fill=tk.X)
        self._lan_scan_progress = ttk.Progressbar(frame, mode="determinate", maximum=255)
        self._lan_scan_progress.pack(fill=tk.X, pady=(10, 4))
        self._lan_scan_status_var = tk.StringVar(value="未开始")
        ttk.Label(frame, textvariable=self._lan_scan_status_var).pack(anchor=tk.W)
        self._lan_scan_list = tk.Listbox(frame, height=8)
        self._lan_scan_list.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, pady=(10, 0))
        self._lan_scan_cancel_btn = ttk.Button(btns, text="取消",
                                               command=self._close_lan_scan_dialog)
        self._lan_scan_cancel_btn.pack(side=tk.RIGHT)
        self._lan_scan_start_btn = ttk.Button(btns, text="开始扫描", style="Accent.TButton",
                                              command=self._start_lan_scan)
        self._lan_scan_start_btn.pack(side=tk.RIGHT, padx=8)

    def _parse_scan_ports(self, raw: str) -> Optional[Tuple[int, ...]]:
        """v7 C-S6: parse "2121, 21" into a tuple of ports, or None
        when any entry is not a valid port (1-65535)."""
        parts = [p.strip() for p in str(raw or "").split(",") if p.strip()]
        ports = []
        for part in parts:
            try:
                port = int(part)
            except (TypeError, ValueError):
                return None
            if not 1 <= port <= 65535:
                return None
            if port not in ports:
                ports.append(port)
        return tuple(ports) if ports else None

    def _start_lan_scan(self):
        prefix = self._lan_scan_prefix_var.get().strip()
        if prefix and not prefix.endswith("."):
            prefix += "."
        if not re.match(r"^(\d{1,3}\.){3}$", prefix or ""):
            messagebox.showwarning("前缀无效", "请输入 /24 前缀，例如 192.168.101。",
                                   parent=self._lan_scan_win)
            return
        # v7 C-S5: main prefix + any extra remembered prefixes checked.
        prefixes = [prefix]
        for p, var in getattr(self, "_lan_scan_prefix_vars", []):
            if var.get() and p not in prefixes:
                if re.match(r"^(\d{1,3}\.){3}$", p or ""):
                    prefixes.append(p)
        # v7 C-S6: custom port list (default 2121, 21).
        ports = self._parse_scan_ports(
            getattr(self, "_lan_scan_port_var", None)
            and self._lan_scan_port_var.get() or "2121, 21")
        if ports is None:
            messagebox.showwarning("端口无效", "端口用逗号分隔，每项 1–65535，"
                                   "例如 2121, 21。",
                                   parent=self._lan_scan_win)
            return
        # v5 M4: progress comes from the core's on_progress callback;
        # the old time-based "已扫 x/255" estimate is gone.
        total_hosts = 255 * len(prefixes)
        self._lan_scan_state = {"running": True, "found": 0, "scanned": 0,
                                "prefix": prefix, "prefixes": prefixes,
                                "prefix_index": 0, "total_hosts": total_hosts,
                                "seen": set(), "new_devices": [], "dirty": False}
        self._lan_scan_cancelled = False
        self._lan_scan_stop = threading.Event()
        self._lan_scan_progress["maximum"] = max(1, total_hosts)
        self._lan_scan_progress["value"] = 0
        self._lan_scan_list.delete(0, tk.END)
        self._lan_scan_status_var.set(
            f"正在扫描… · 已扫 0/{total_hosts} · 已发现 0 台")
        self._lan_scan_start_btn.configure(state=tk.DISABLED)
        # v6 S2: remember this prefix (most recent first, max 3).
        history = [prefix] + [p for p in self._scan_prefix_history
                              if p != prefix]
        for p in prefixes[1:]:
            if p not in history:
                history.append(p)
        self._scan_prefix_history = history[:3]
        self.config_manager.settings["scan_prefix_history"] = \
            list(self._scan_prefix_history)
        # v7 C-S6: remember the port list (most recent first, max 3).
        port_text = ", ".join(str(p) for p in ports)
        port_history = [port_text] + [p for p in self._scan_port_history
                                      if p != port_text]
        self._scan_port_history = port_history[:3]
        self.config_manager.settings["scan_port_history"] = \
            list(self._scan_port_history)
        self._save_config_debounced()
        # v8 M5: snapshot the (host, port) pairs already in the
        # library — anything not in this set is "新发现" this scan.
        self._lan_scan_known = {(d.host, d.port) for d in self.devices}
        threading.Thread(target=self._run_lan_scan_multi,
                         args=(prefixes, ports), daemon=True).start()

    def _update_lan_scan_status(self):
        if self._lan_scan_win is None or not self._lan_scan_win.winfo_exists():
            return
        state = self._lan_scan_state
        total = state.get("total_hosts") or 255
        self._lan_scan_progress["maximum"] = max(1, total)
        self._lan_scan_progress["value"] = state["scanned"]
        self._lan_scan_status_var.set(
            f"已扫 {state['scanned']}/{total} · 已发现 {state['found']} 台")

    def _lan_scan_progressed(self, done: int, total: int):
        """Real scan progress from the core (main thread)."""
        state = self._lan_scan_state
        if not state.get("running"):
            return
        state["scanned"] = max(0, int(done))
        if self._lan_scan_win is not None and self._lan_scan_win.winfo_exists():
            self._lan_scan_progress["maximum"] = max(1, int(total) or 255)
            self._update_lan_scan_status()

    def _run_lan_scan(self, prefix: str):
        """Single-prefix scan (kept for compatibility); the dialog
        now uses _run_lan_scan_multi."""
        self._run_lan_scan_multi([prefix], (2121, 21))

    def _run_lan_scan_multi(self, prefixes: List[str], ports: Tuple[int, ...]):
        """Worker thread: sweep each prefix in turn, in one run.
        Never touches Tk directly; everything goes through the
        dispatcher (whose after() safety net is the only reliable
        cross-thread wake-up — event_generate from a worker thread is
        racy and can drop wake-ups, v3 lesson)."""
        stop = self._lan_scan_stop
        all_results = []
        for index, prefix in enumerate(prefixes):
            if stop is not None and stop.is_set():
                break
            state = self._lan_scan_state
            state["prefix"] = prefix
            state["prefix_index"] = index
            base = index * 255

            def on_found(server):
                self.dispatcher.post(
                    lambda s=server: self._lan_scan_found(s))

            def on_progress(done, total, _base=base):
                # Cumulative progress across prefixes.
                self.dispatcher.post(
                    lambda d=_base + int(done), t=_base + int(total) or 255:
                    self._lan_scan_progressed(d, t))

            kwargs = dict(prefix=prefix, ports=ports,
                          timeout=0.5, max_workers=64,
                          on_found=on_found, stop_event=stop,
                          on_progress=on_progress)
            try:
                results = scan_lan_ftp(**kwargs)
            except Exception as exc:
                debug_log(f"局域网扫描失败: {exc!r}")
                self.dispatcher.post(lambda ex=exc: self._lan_scan_error(ex))
                return
            all_results.extend(results or [])
        self.dispatcher.post(
            lambda rs=all_results: self._lan_scan_done(rs))

    def _lan_scan_found(self, server):
        state = self._lan_scan_state
        host = getattr(server, "host", "")
        try:
            port = int(getattr(server, "port", 2121) or 2121)
        except (TypeError, ValueError):
            port = 2121
        banner = getattr(server, "banner", "") or ""
        key = (host, port)
        if key in state.setdefault("seen", set()):
            return  # already counted in this scan
        state["seen"].add(key)
        existing = next((d for d in self.devices
                         if d.host == host and d.port == port), None)
        line_suffix = ""
        if existing is not None:
            # Same host:port — update status/port, never a duplicate.
            # v8 S7: the scan line shows when this device was last
            # seen before this scan (captured before the update).
            previous_seen = getattr(existing, "last_seen", "") or ""
            if previous_seen:
                line_suffix = f" · 上次在线 {previous_seen}"
            existing.port = port
            self._note_device_seen(existing)  # v8 M6: last_seen + IP
            self._set_device_status(existing.id, "● 在线")
        else:
            last = host.rsplit(".", 1)[-1] if "." in host else ""
            if not (last.isdigit() and 0 <= int(last) <= 255):
                # Not an IPv4 host we can represent as a Device; count
                # it, but do not add a broken entry.
                debug_log(f"局域网扫描：跳过非 IPv4 主机 {host}")
            else:
                prefix = state.get("prefix") or "192.168.101."
                device = Device(id="device_" + uuid.uuid4().hex[:10],
                                host_suffix=last, name=f"FTP {host}",
                                prefix=prefix, port=port, enabled=True)
                device.last_seen = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                self.devices.append(device)
                self.connections.update_devices(self.devices)
                # v5 §5-2: do NOT rebuild the whole device list for
                # every found server — collect and rebuild once when
                # the scan finishes (see _lan_scan_done).
                state.setdefault("new_devices", []).append(device)
                state["dirty"] = True
                # v8 M5: not in the pre-scan snapshot — new this run.
                self._scan_new_device_ids.add(device.id)
                line_suffix = " · 新发现"
                self._set_device_status(device.id, "● 在线")
        state["found"] += 1
        self._update_lan_scan_status()
        if self._lan_scan_win is not None and self._lan_scan_win.winfo_exists():
            self._lan_scan_list.insert(
                tk.END, f"{host}:{port}" + (f" — {banner}" if banner else "")
                + line_suffix)
            self._lan_scan_list.see(tk.END)
        self._update_summary()

    def _lan_scan_done(self, results):
        state = self._lan_scan_state
        state["running"] = False
        # v7 C-S5: total hosts across all scanned prefixes.
        total = state.get("total_hosts") or 255
        # v6 P2-7: a cancelled scan never reached the total — do not
        # claim it did.
        if not self._lan_scan_cancelled:
            state["scanned"] = total
        self._update_lan_scan_status()
        if self._lan_scan_win is not None and self._lan_scan_win.winfo_exists():
            if self._lan_scan_cancelled:
                self._lan_scan_status_var.set(
                    f"已取消 · 已扫 {state['scanned']}/{total} · 已发现 {state['found']} 台")
            else:
                self._lan_scan_status_var.set(
                    f"扫描完成 · 已扫 {total}/{total} · 已发现 {state['found']} 台")
            self._lan_scan_start_btn.configure(state=tk.NORMAL)
            self._lan_scan_cancel_btn.configure(text="关闭")
        # v5 §5-2: one rebuild for all devices found during the scan.
        if state.get("dirty"):
            self._rebuild_device_rows()
            state["dirty"] = False
        # v5 §5-1: check and activate the first newly found device, so
        # a scan ends with something ready to send to.
        # v6 P1-4: only when the user has no active device — a scan
        # must never hijack the device they are already using.
        new_devices = state.get("new_devices") or []
        if new_devices and self.active_device_id is None:
            first = new_devices[0]
            var = self.device_vars.get(first.id)
            if var is not None:
                var.set(True)
            self._set_active_device(first)
        # Persist the device list (new devices included).
        self._save_config_now()
        if self._lan_scan_cancelled:
            self._notify(f"局域网扫描已取消，发现 {state['found']} 台 FTP 设备")
        else:
            self._notify(f"局域网扫描完成，发现 {state['found']} 台 FTP 设备")
        self._update_summary()

    def _lan_scan_error(self, exc: Exception):
        state = self._lan_scan_state
        state["running"] = False
        if self._lan_scan_win is not None and self._lan_scan_win.winfo_exists():
            self._lan_scan_status_var.set(f"扫描失败：{exc}")
            self._lan_scan_start_btn.configure(state=tk.NORMAL)
            self._lan_scan_cancel_btn.configure(text="关闭")
        self._notify(f"局域网扫描失败：{compact_error(exc)}")

    def _close_lan_scan_dialog(self):
        # Cancelling only signals the worker thread; the dialog itself
        # is modeless and takes no grab, so nothing can be stranded.
        if self._lan_scan_state.get("running"):
            self._lan_scan_cancelled = True
            stop = self._lan_scan_stop
            if stop is not None:
                stop.set()
            self._lan_scan_state["running"] = False
        win = self._lan_scan_win
        self._lan_scan_win = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _on_probe_ok(self, device: Device):
        was_offline = self.device_status.get(device.id, "") != "● 在线"
        self._set_device_status(device.id, "● 在线")
        # v5 M9 / v8 M6: remember when (and at which IP) this device
        # was last seen online.
        self._note_device_seen(device)
        if not device.name:
            conn = self._conn_for(device.id)
            if conn is not None:
                text = f"{conn.server_banner} {conn.system_name}".lower()
                for hint in DEVICE_NAME_HINTS:
                    if hint in text:
                        device.name = f"{hint.strip().title()} {device.host_suffix}"
                        self._refresh_device_row(device)
                        self._save_config_debounced()
                        break
        if self.active_device_id is None:
            var = self.device_vars.get(device.id)
            if var:
                var.set(True)
            self._set_active_device(device)
        self._update_summary()
        self._maybe_auto_resume(device, was_offline)  # v6 M9
        self._sweep_stale_temps(device)  # v6 M1

    def _auto_refresh_tick(self):
        if self._closing:
            return
        for device in self.devices:
            # v7: _conn_for returns None for an unregistered device
            # (core audit R1) — never probe it, never crash the tick.
            conn = self._conn_for(device.id)
            if device.enabled and conn is not None and not conn.is_busy:
                threading.Thread(target=self._auto_refresh_single, args=(device,), daemon=True).start()
        self._schedule_after(30000, self._auto_refresh_tick)

    def _auto_refresh_single(self, device: Device):
        conn = self._conn_for(device.id)
        try:
            conn.ensure_connected()
            self.dispatcher.post(lambda d=device: self._on_auto_refresh_ok(d))
        except Exception as exc:
            if "正忙" in str(exc):
                # v5 P1-6: a transfer owns the connection; leave the
                # status alone and never close the connection.
                return
            conn.close()
            self.dispatcher.post(
                lambda d=device: self._set_device_status(
                    d.id, self._device_offline_text(d)))

    def _on_auto_refresh_ok(self, device: Device):
        was_offline = self.device_status.get(device.id, "") != "● 在线"
        self._set_device_status(device.id, "● 在线")
        self._note_device_seen(device)
        self._maybe_auto_resume(device, was_offline)  # v6 M9
        self._sweep_stale_temps(device)  # v6 M1
        # v8 M2: a device that just came back online re-lists the
        # remote folder when it is the active device — no more
        # staring at "加载失败" and pressing F5 by hand. Other
        # devices are left alone, and an active remote search is
        # not yanked away either.
        if (was_offline and device.id == self.active_device_id
                and not self._remote_search_active):
            self.refresh_active_device()

    def _update_summary(self):
        # "上次在线" contains "在线" — only an exact "● 在线" counts.
        online = sum(1 for s in self.device_status.values()
                     if s.startswith("● 在线"))
        selected = len(self.selected_devices())
        active = sum(1 for i in self.local_files if i.status != "done")
        self.summary_var.set(
            f"局域网 Android ↔ Windows · 已选 {selected} 台设备 · 在线 {online} 台 · "
            f"远程 {len(self.remote_files)} 项 · 队列 {active} 项")
        self.device_summary_var.set(f"已选 {selected} 台 · 在线 {online} 台 · 可多选发送")
        counts = {"pending": 0, "uploading": 0, "failed": 0, "attention": 0,
                  "paused": 0}
        pending_bytes = 0
        for item in self.local_files:
            if item.status in counts:
                counts[item.status] += 1
            if item.status in ("pending", "failed", "canceled"):
                pending_bytes += max(0, item.size)
        # v6 S7: pre-transfer estimate for what is still waiting.
        estimate = ""
        if pending_bytes > 0:
            speed = sum(a.get("speed", 0.0)
                        for a in self._batch["active"].values())
            if speed > 0:
                eta = format_eta(pending_bytes / speed)
                estimate = f" · 待传 {format_size(pending_bytes)}，约{eta}"
            else:
                estimate = f" · 待传 {format_size(pending_bytes)}"
        self.queue_summary_var.set(
            f"待发送 {counts['pending']} · 上传中 {counts['uploading']} · "
            f"失败 {counts['failed']} · 待确认 {counts['attention']} · "
            f"已暂停 {counts['paused']}{estimate}")
        self._update_empty_states()

    # -- remote files: navigation, listing, operations ---------------------
    def _remote_full_path(self, name: str) -> str:
        return self.current_remote_dir.rstrip("/") + "/" + name

    def _remote_rel_to_root(self, full_path: str) -> str:
        if full_path.startswith(REMOTE_ROOT):
            return full_path[len(REMOTE_ROOT):]
        return full_path.lstrip("/")

    def _update_crumb(self):
        # v6 D-12: clickable breadcrumb segments ("根目录" + each dir).
        if hasattr(self, "crumb_var"):
            self.crumb_var.set(f"远程：{self.current_remote_dir}")
        frame = getattr(self, "crumb_seg_frame", None)
        if frame is None:
            return
        for child in frame.winfo_children():
            child.destroy()
        rel = self.current_remote_dir
        if rel.startswith(REMOTE_ROOT):
            rel = rel[len(REMOTE_ROOT):]
        parts = [p for p in rel.strip("/").split("/") if p]
        ttk.Button(frame, text="根目录",
                   command=lambda: self._set_remote_dir(REMOTE_ROOT)).pack(side=tk.LEFT)
        acc = REMOTE_ROOT
        for part in parts:
            acc = acc.rstrip("/") + "/" + part + "/"
            ttk.Button(frame, text="› " + part,
                       command=lambda d=acc: self._set_remote_dir(d)).pack(side=tk.LEFT)

    def _set_remote_dir(self, remote_dir: str):
        remote_dir = remote_dir.replace("\\", "/")
        if not remote_dir.startswith(REMOTE_ROOT):
            remote_dir = REMOTE_ROOT
        if not remote_dir.endswith("/"):
            remote_dir += "/"
        self.current_remote_dir = remote_dir
        self._update_crumb()
        # v4: remember where this device was, so coming back lands in
        # the same folder (persisted by ConfigManager, debounced).
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if device is not None:
            device.last_remote_dir = self.current_remote_dir
            self._save_config_debounced()
        self.refresh_active_device()

    def _go_remote_parent(self):
        if self.current_remote_dir.rstrip("/") == REMOTE_ROOT.rstrip("/"):
            return
        parent = self.current_remote_dir.rstrip("/").rsplit("/", 1)[0] + "/"
        self._set_remote_dir(parent)

    def _list_remote_dir(self, conn, remote_dir: str):
        """List one remote directory (core API, v3+)."""
        return conn.list_files(remote_dir)

    def _clear_remote_files(self):
        self.remote_files.clear()
        self.file_checked.clear()
        self._remote_load_error = ""
        for iid in self.file_tree.get_children():
            self.file_tree.delete(iid)
        self._update_summary()

    def refresh_active_device(self):
        if not self.active_device_id:
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        # v5 U5: the listing shares the device's single FTP control
        # connection with transfers — if a transfer owns it, listing
        # is refused by the core. Say so and wait; never report an
        # error, never mark the device offline, never kick a subdir.
        # v7: _conn_for returns None for an unregistered device
        # (core audit R1) instead of raising KeyError here.
        conn = self._conn_for(device.id)
        if conn is not None and conn.is_busy:
            self.status_var.set(f"{device.display_name} 正在传输，稍后再刷新。")
            return
        self.active_device_var.set(f"当前：{device.display_name}")
        self.status_var.set(f"正在读取 {device.display_name} 的远程目录……")
        remote_dir = self.current_remote_dir
        threading.Thread(target=self._list_remote_worker,
                         args=(device, remote_dir), daemon=True).start()

    def _is_transient_list_error(self, exc: Exception) -> bool:
        """v8 M9: is this listing failure worth one quiet retry?
        Only "断线" / "超时" (a control connection that hiccuped)
        — auth / permission failures are shown at once."""
        category, _hint = self._classify_failure(str(exc))
        return category in ("断线", "超时")

    def _list_remote_worker(self, device: Device, remote_dir: str):
        try:
            conn = self._conn_for(device.id)
            started = time.perf_counter()
            try:
                files = self._list_remote_dir(conn, remote_dir)
            except Exception as exc:
                # v8 M9: a transient failure gets one quiet retry
                # before the user ever sees "加载失败".
                if self._is_transient_list_error(exc):
                    self.dispatcher.post(
                        lambda: self.status_var.set("远程列表加载失败，正在重试…"))
                    files = self._list_remote_dir(conn, remote_dir)
                else:
                    raise
            elapsed = (time.perf_counter() - started) * 1000
            # v6 S1: probe free space on the same trip (best effort;
            # unreadable means "未知", never a made-up number).
            free = None
            try:
                free = conn.free_space()
            except Exception as exc:
                debug_log(f"剩余空间探测失败: {exc!r}")
            self.dispatcher.post(
                lambda f=files, d=device, e=elapsed, rd=remote_dir, fr=free:
                self._display_remote_files(f, d, e, rd, fr))
        except Exception as exc:
            debug_log(f"列出远程文件失败: {exc!r}")
            self.dispatcher.post(
                lambda ex=exc, did=device.id, rd=remote_dir:
                self._on_list_remote_failed(ex, did, rd))

    def _on_list_remote_failed(self, exc: Exception, device_id: str,
                               remote_dir: str = ""):
        if "正忙" in str(exc):
            # v5 U5: the listing lost the race with a transfer that
            # started after the is_busy check in refresh_active_device.
            # Not a failure, not offline, and never kick the user out
            # of the subdirectory they are looking at.
            self.status_var.set("设备正在传输，稍后再刷新。")
            return
        # v4: the remembered directory may no longer exist on the
        # phone — fall back to REMOTE_ROOT once instead of stranding
        # the user in an unreadable folder.
        if (remote_dir and remote_dir.rstrip("/") != REMOTE_ROOT.rstrip("/")
                and remote_dir == self.current_remote_dir
                and device_id == self.active_device_id):
            self.status_var.set(
                f"上次目录无法打开（{compact_error(exc)}），已回到根目录。")
            self.current_remote_dir = REMOTE_ROOT
            self._update_crumb()
            device = next((d for d in self.devices if d.id == device_id), None)
            if device is not None:
                device.last_remote_dir = REMOTE_ROOT
                self._save_config_debounced()
            self.refresh_active_device()
            return
        # v5 M5: remember the failure so the remote area can show
        # "加载失败，点我重试" instead of pretending the folder is empty.
        # v6 P1-3: listing health and device online state are different
        # things (same as Qt) — a firewall blocking the data connection
        # does not mean the phone went offline, so never touch the
        # device status here; the probe owns online state.
        self._remote_load_error = str(exc) or "未知错误"
        category, hint = self._classify_failure(str(exc))
        suffix = f"（{category}：{hint}）" if hint else ""
        if device_id == self.active_device_id:
            self.status_var.set(f"读取失败：{compact_error(exc)}{suffix}")
        self._update_empty_states()

    def _display_remote_files(self, files, device: Device, elapsed_ms: float,
                              remote_dir: str, free_space=None):
        # Ignore a stale listing: the user may have switched device or
        # navigated into another folder while it was in flight.
        if self._closing or device.id != self.active_device_id \
                or remote_dir != self.current_remote_dir:
            return
        self.remote_files = files
        # v6 M6: a normal listing replaces any search results.
        self._remote_search_active = False
        self._remote_search_query = ""
        # v5 U6: keep the old selections by file name across refreshes.
        # v6 D-9: folders are checkable too (whole-folder download).
        old_checked = dict(self.file_checked)
        self.file_checked = {self._remote_row_key(f): old_checked.get(self._remote_row_key(f), False)
                             for f in files}
        self._remote_load_error = ""
        # v5 S10: re-apply the remembered sort order to the new listing.
        if self._remote_sort_key:
            keys = self._remote_sort_keys()
            if self._remote_sort_key in keys:
                self.remote_files.sort(
                    key=keys[self._remote_sort_key],
                    reverse=self._remote_sort_reverse)
        self._rebuild_remote_table()
        self.status_var.set(f"{device.display_name} · {len(files)} 个项目 · {elapsed_ms:.0f} ms")
        self._set_device_status(device.id, "● 在线")
        # v6 P2-7 / v8 M6: a successful listing also proves the
        # device is online — record when (and at which IP) here too.
        self._note_device_seen(device)
        # v6 S1: free space, or "未知" when the server cannot say.
        if isinstance(free_space, (int, float)) and free_space >= 0:
            self._free_space_text = f"手机剩余空间：{format_size(free_space)}"
            self._free_space_bytes = int(free_space)
        else:
            self._free_space_text = "手机剩余空间：未知"
            self._free_space_bytes = None
        if hasattr(self, "free_space_var"):
            self.free_space_var.set(self._free_space_text)
        self._update_summary()

    def _remote_sort_keys(self):
        return {"name": lambda f: f.name.lower(), "size": lambda f: f.size,
                "modified": lambda f: f.modified,
                "type": lambda f: get_file_type(f.name)}

    def _rebuild_remote_table(self):
        query = self.search_var.get().strip().lower()
        self.file_tree.delete(*self.file_tree.get_children())
        visible_index = 0
        for f in self.remote_files:
            # In search mode the server already filtered; the local
            # query only filters the plain folder listing.
            if query and not self._remote_search_active \
                    and query not in f.name.lower():
                continue
            # v7 C-S3: type filter stacks with the search box (and with
            # search results); folders always pass.
            if not self._remote_type_matches(f):
                continue
            key = self._remote_row_key(f)
            # v6 D-9: folders are checkable too (whole-folder download).
            check = "☑" if self.file_checked.get(key) else "☐"
            tags = ("checked",) if self.file_checked.get(key) else \
                ("even" if visible_index % 2 == 0 else "odd",)
            visible_index += 1
            self.file_tree.insert("", tk.END, iid=key,
                                  values=(check, key, format_size(f.size),
                                          format_remote_time(f.modified),
                                          "文件夹" if f.is_dir else get_file_type(f.name)),
                                  tags=tags)
        self._update_empty_states()
        self._update_checked_size()  # v8 S3

    def _update_checked_size(self):
        """v8 S3: show the total size of the checked remote items in
        the status area. Folder sizes come from the cache only here
        (measuring needs FTP I/O); unmeasured folders show
        "正在统计…" and are measured in a worker thread, which posts
        back here when done."""
        var = getattr(self, "_checked_size_var", None)
        if var is None:
            return
        checked = self._checked_remote_files()
        if not checked:
            var.set("")
            return
        conn = self._conn_for(self.active_device_id) \
            if self.active_device_id else None
        total = 0
        approx = False
        unmeasured = []
        for f in checked:
            if f.is_dir:
                rel = self._remote_rel_to_root(self._remote_full_path_for(f))
                measured = (self._folder_size(conn, rel, fetch=False)
                            if conn is not None else None)
                if measured is None:
                    unmeasured.append((f, rel))
                    approx = True
                else:
                    total += measured[0]
                    if measured[1]:
                        approx = True
            else:
                total += int(f.size or 0)
        if unmeasured:
            var.set(f"已勾选 {len(checked)} 项 · 合计"
                    f"{'约 ' if approx else ''}{format_size(total)}（正在统计…）")
            if not self._checked_size_measuring:
                self._checked_size_measuring = True
                threading.Thread(
                    target=self._measure_checked_folders,
                    args=([rel for _f, rel in unmeasured],),
                    daemon=True).start()
        else:
            var.set(f"已勾选 {len(checked)} 项 · 合计"
                    f"{'约 ' if approx else ''}{format_size(total)}")

    def _measure_checked_folders(self, rels: List[str]):
        """v8 S3 worker: measure the checked folders (FTP I/O off
        the GUI thread), then refresh the total."""
        measured_any = False
        try:
            conn = self._conn_for(self.active_device_id) \
                if self.active_device_id else None
            if conn is not None:
                for rel in rels:
                    try:
                        if self._folder_size(conn, rel) is not None:
                            measured_any = True
                    except Exception as exc:
                        debug_log(f"统计勾选文件夹大小失败: {exc!r}")
        finally:
            self._checked_size_measuring = False
            # Only refresh when a measurement actually landed. When
            # every measurement failed (device offline / conn down),
            # _folder_size caches the None, so re-posting would start
            # another worker for the same unmeasured folders — an
            # infinite thread-spawning loop that pins a CPU (caught
            # by the v7 smoke suite: 397s / 364s CPU). The label stays
            # "正在统计…" until the next user action re-triggers it.
            if measured_any:
                self.dispatcher.post(self._update_checked_size)

    def _update_remote_row(self, key: str):
        """Update one remote row in place (no whole-table rebuild)."""
        if not self.file_tree.exists(key):
            return
        f = self._remote_file_for_key(key)
        if f is None:
            return
        check = "☑" if self.file_checked.get(key) else "☐"
        values = list(self.file_tree.item(key, "values"))
        if values:
            values[0] = check
            self.file_tree.item(key, values=values)
        index = list(self.file_tree.get_children()).index(key)
        tags = ("checked",) if self.file_checked.get(key) else \
            ("even" if index % 2 == 0 else "odd",)
        self.file_tree.item(key, tags=tags)
        self._update_checked_size()  # v8 S3

    def _sort_remote_files(self, column: str):
        keys = self._remote_sort_keys()
        if column not in keys:
            return
        if self._remote_sort_key == column:
            self._remote_sort_reverse = not self._remote_sort_reverse
        else:
            self._remote_sort_key = column
            self._remote_sort_reverse = False
        self.remote_files.sort(key=keys[column], reverse=self._remote_sort_reverse)
        # v5 S10: remember the sort order across restarts.
        self.config_manager.settings["remote_sort_key"] = column
        self.config_manager.settings["remote_sort_reverse"] = self._remote_sort_reverse
        self._save_config_debounced()
        self._rebuild_remote_table()

    # -- row-click helpers ----------------------------------------------------
    def _is_modifier_click(self, event) -> bool:
        return bool(event.state & 0x0001 or event.state & 0x0004)

    def _is_double_click(self, tree_name: str, item_id: str) -> bool:
        last = self._last_click.get(tree_name)
        now = time.monotonic()
        if last and last[0] == item_id and now - last[1] < 0.3:
            return True
        self._last_click[tree_name] = (item_id, now)
        return False

    def _select_tree_row(self, tree, item_id: str):
        tree.selection_set(item_id)
        tree.focus(item_id)

    def _on_file_click(self, event):
        item_id = self.file_tree.identify_row(event.y)
        if not item_id:
            return
        if self._is_modifier_click(event):
            return  # let Tk do range / extend selection
        self._select_tree_row(self.file_tree, item_id)
        f = self._remote_file_for_key(item_id)
        if not f:
            return "break"
        # v6 D-9: folders toggle their checkbox too (checked folders
        # download whole, via the engine's recursive expansion).
        if self._is_double_click("remote", item_id):
            # v5 P1-2: the first click already toggled once — undo it
            # so a double-click nets zero (like Qt), instead of
            # flipping the checkbox as a side effect of opening.
            if self._click_toggled.pop(("remote", item_id), False):
                self.file_checked[item_id] = not self.file_checked.get(item_id, False)
                self._update_remote_row(item_id)
            return "break"
        self.file_checked[item_id] = not self.file_checked.get(item_id, False)
        self._click_toggled[("remote", item_id)] = True
        self._update_remote_row(item_id)
        return "break"

    def _on_file_double_click(self, event):
        item_id = self.file_tree.identify_row(event.y)
        if not item_id:
            return
        f = self._remote_file_for_key(item_id)
        if not f:
            return
        if f.is_dir:
            # Enter the folder (download is via the right-click menu).
            self._set_remote_dir(self._remote_full_path_for(f))
        else:
            self.download_specific_file(item_id)

    def _on_file_right_click(self, event):
        item_id = self.file_tree.identify_row(event.y)
        if not item_id:
            return
        self._select_tree_row(self.file_tree, item_id)
        f = self._remote_file_for_key(item_id)
        if not f:
            return
        menu = tk.Menu(self.root, tearoff=0)
        if f.is_dir:
            menu.add_command(label="进入文件夹",
                             command=lambda: self._set_remote_dir(
                                 self._remote_full_path_for(f)))
            menu.add_command(label="下载文件夹",
                             command=lambda: self._download_remote_folder(item_id))
            menu.add_command(label="重命名",
                             command=lambda: self._rename_remote_item(item_id, True))
            menu.add_separator()
            menu.add_command(label="删除文件夹",
                             command=lambda: self._delete_remote_item(item_id, True))
        else:
            menu.add_command(label="下载", command=lambda: self.download_specific_file(item_id))
            menu.add_command(label="删除", command=lambda: self._delete_remote_item(item_id, False))
            menu.add_command(label="复制远程路径",
                             command=lambda: self._copy_remote_path(item_id))
            menu.add_command(label="重命名",
                             command=lambda: self._rename_remote_item(item_id, False))
        # v6 M4/M5: batch operations on the checked remote files.
        menu.add_separator()
        menu.add_command(label="批量重命名选中…", command=self._batch_rename_remote)
        menu.add_command(label="移动选中到文件夹…", command=self._move_remote_selected)
        # v8 M3: clean up empty remote folders (leaf-only, confirmed).
        menu.add_command(label="清理空文件夹…", command=self._clean_empty_folders)
        # v7 B-M2: download the checked items to a chosen folder
        # (remembered as the default download folder afterwards).
        menu.add_command(label="下载到文件夹…",
                         command=self._download_to_chosen_folder)
        menu.add_separator()
        menu.add_command(label="全选", command=lambda: self.set_all_files(True))
        menu.add_command(label="全不选", command=lambda: self.set_all_files(False))
        menu.post(event.x_root, event.y_root)

    def _download_to_chosen_folder(self):
        """v7 B-M2: ask where to download the checked remote items,
        remember it, and download there."""
        if not self.active_device_id:
            messagebox.showwarning("没有当前设备", "请先选择一个在线设备。")
            return
        files = self.selected_remote_files()
        if not files:
            messagebox.showwarning("没有选择文件", "请先勾选要取回的文件。")
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        # v8 S2: start the picker at this device's own folder when
        # it has one.
        initial = self._download_dir_for(device) if device else self._last_download_dir
        chosen = filedialog.askdirectory(
            title="选择下载目标文件夹",
            initialdir=initial, parent=self.root)
        if not chosen:
            return
        self._remember_download_dir(chosen, device)
        self.download_selected(download_dir=chosen)

    def _remember_download_dir(self, path: str, device: Optional[Device] = None):
        """v7 B-M2: remember the last download folder. v8 S2: also
        remember it on the device itself when one is given (its own
        last_download_dir wins over the global one next time)."""
        self._last_download_dir = str(path)
        self.config_manager.settings["last_download_dir"] = str(path)
        # v8 U-P1-4: the attribute is the source of truth for save().
        if hasattr(self.config_manager, "last_download_dir"):
            try:
                self.config_manager.last_download_dir = str(path)
            except Exception:
                pass
        if device is not None:
            # v8 S2: Device.last_download_dir is a v8 core field;
            # setattr works even before the core lands it, and
            # ConfigManager.save() persists it once the core adds it.
            try:
                setattr(device, "last_download_dir", str(path))
            except Exception:
                pass
        self._save_config_debounced()

    def _download_dir_for(self, device: Optional[Device],
                          download_dir: Optional[str] = None) -> str:
        """v8 S2: explicit choice > this device's own remembered
        folder > the global last folder > LOCAL_ROOT."""
        if download_dir:
            return str(download_dir)
        if device is not None:
            own = getattr(device, "last_download_dir", "") or ""
            if own:
                return str(own)
        return str(self._last_download_dir or LOCAL_ROOT)

    def _enqueue_downloads(self, files, device, download_dir: str) -> int:
        """v7 B-M2: enqueue_downloads(..., download_dir="") is the v7
        core contract ("" = default LOCAL_ROOT). Older cores take only
        (files, device); fall back to that and say so when the user
        explicitly chose another folder.
        v8 U-P1-1: the engine raises ValueError when the disk cannot
        fit the batch — catch it here and show it (the old code only
        caught TypeError, so the error escaped the button callback
        with no feedback at all). Returns 0 on failure; callers must
        not mkdir / notify on 0."""
        try:
            return int(self.engine.enqueue_downloads(
                files, device, download_dir=download_dir) or 0)
        except ValueError as exc:
            # v8 U-P1-1: "本地空间不足，还缺 X（需要 Y，可用 Z）".
            messagebox.showerror("磁盘空间不足", str(exc), parent=self.root)
            return 0
        except TypeError:
            total = int(self.engine.enqueue_downloads(files, device) or 0)
            if download_dir and Path(download_dir) != Path(LOCAL_ROOT):
                self._notify("当前核心版本不支持下载到指定目录，"
                             "文件将下载到默认目录 ~/windows_ftp")
            return total

    def _pending_download_bytes(self, target: str) -> int:
        """v8 U-P1-1: bytes already promised to the same target
        folder by downloads that are waiting / transferring /
        retrying — the up-front check must count them, or two
        batches that each fit alone sail past the disk check
        together. Paused tasks are not counted here (the core's
        own M10 gate counts them at enqueue time; the UI pre-check
        mirrors the live ones)."""
        try:
            target_path = Path(target).resolve()
        except Exception:
            target_path = Path(target).absolute()
        total = 0
        try:
            tasks = list((self.engine.tasks or {}).values())
        except Exception:
            return 0
        for task in tasks:
            if getattr(task, "direction", "") != "download":
                continue
            if getattr(task, "status", "") not in ("等待", "传输中", "重试中"):
                continue
            try:
                task_dir = Path(
                    getattr(task, "download_dir", "") or LOCAL_ROOT).resolve()
            except Exception:
                task_dir = Path(
                    getattr(task, "download_dir", "") or LOCAL_ROOT).absolute()
            if task_dir == target_path:
                total += max(0, int(getattr(task, "size", 0) or 0)
                             - int(getattr(task, "transferred", 0) or 0))
        return total

    def _copy_remote_path(self, key: str):
        f = self._remote_file_for_key(key)
        full = self._remote_full_path_for(f) if f else self._remote_full_path(key)
        self.root.clipboard_clear()
        self.root.clipboard_append(full)
        self._notify(f"已复制远程路径：{full}")

    def _rename_remote_item(self, key: str, is_dir: bool):
        if not self.active_device_id:
            return
        f = self._remote_file_for_key(key)
        name = f.name if f else key
        new_name = simpledialog.askstring(
            "重命名", "新名称（不能含 / 或 \\）：",
            initialvalue=name, parent=self.root)
        if new_name is None:
            return
        new_name = new_name.strip()
        if not new_name or "/" in new_name or "\\" in new_name \
                or new_name in (".", ".."):
            messagebox.showwarning("名称无效", "名称不能为空，也不能包含 / 或 \\。",
                                   parent=self.root)
            return
        if new_name == name:
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        # Engine hook: worker thread, result via on_remote_operation.
        full = self._remote_full_path_for(f) if f else self._remote_full_path(key)
        self.engine.rename_remote(device, full, new_name)

    def set_all_files(self, value: bool):
        for f in self.remote_files:
            if not f.is_dir:
                key = self._remote_row_key(f)
                self.file_checked[key] = value
                self._update_remote_row(key)
        self._update_checked_size()  # v8 S3 (rows hidden by a filter
        # skip _update_remote_row's early return, so refresh here too)

    def selected_remote_files(self) -> List[RemoteFile]:
        """Selected files AND folders, with names relative to
        REMOTE_ROOT so the engine builds the right remote/local paths
        (incl. subfolders). Checked folders are expanded recursively
        by the engine (same as the folder right-click download)."""
        out = []
        for f in self.remote_files:
            if not self.file_checked.get(self._remote_row_key(f), False):
                continue
            if self._remote_search_active and f.rel_path:
                # Search matches already carry their full rel path.
                rel = f.rel_path.lstrip("/")
            else:
                rel = self._remote_rel_to_root(self._remote_full_path(f.name))
            out.append(RemoteFile(name=rel, size=f.size,
                                  modified=f.modified, is_dir=f.is_dir,
                                  rel_path=rel))
        return out

    def download_specific_file(self, key: str):
        f = self._remote_file_for_key(key)
        if f and not f.is_dir:
            self.file_checked[self._remote_row_key(f)] = True
            self._update_remote_row(self._remote_row_key(f))
            self.download_selected()

    def download_selected(self, download_dir: Optional[str] = None):
        # v8 U-P1-2: re-entry guard — a double-click on "取回" must
        # not enqueue the same files twice.
        if self._download_guard:
            return
        self._download_guard = True
        try:
            self._download_selected_inner(download_dir)
        finally:
            self._download_guard = False

    def _download_selected_inner(self, download_dir: Optional[str] = None):
        if not self.active_device_id:
            messagebox.showwarning("没有当前设备", "请先选择一个在线设备。")
            return
        files = self.selected_remote_files()
        if not files:
            messagebox.showwarning("没有选择文件", "请先勾选要取回的文件。")
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        # v7 B-M2 / v8 S2: explicit choice > this device's own
        # remembered folder > the global last folder > LOCAL_ROOT.
        target = self._download_dir_for(device, download_dir)
        # v7 B-M10 / v8 U-P1-1: block up front when the disk cannot
        # fit the download; folder sizes we have not measured yet are
        # excluded from the check and reported as such. The check
        # counts the downloads already promised to this folder too.
        batch_bytes = 0
        unknown_folders = 0
        conn = self._conn_for(device.id)
        for remote in files:
            if remote.is_dir:
                # Cache only: measuring a folder needs FTP I/O, which
                # must not happen on the GUI thread.
                measured = (self._folder_size(conn, remote.rel_path, fetch=False)
                            if conn is not None else None)
                if measured is not None:
                    batch_bytes += measured[0]
                else:
                    unknown_folders += 1
            else:
                batch_bytes += int(remote.size or 0)
        needed = batch_bytes + self._pending_download_bytes(target)
        if needed > 0:
            ok, free, missing = self._check_free_space(target, needed)
            if not ok:
                messagebox.showerror(
                    "磁盘空间不足",
                    f"下载需要 {format_size(needed)}，"
                    f"目标磁盘可用 {format_size(free)}，"
                    f"还缺 {format_size(missing)}。\n"
                    f"请清理磁盘或换一个下载目录。",
                    parent=self.root)
                return
        total = self._enqueue_downloads(files, device, target)
        if total <= 0:
            # v8 U-P1-1: the enqueue was refused (e.g. the engine's
            # own space gate) — _enqueue_downloads already told the
            # user why; do not mkdir, do not toast "已加入 0 个".
            return
        for remote in files:
            (Path(target) / remote.name).parent.mkdir(parents=True, exist_ok=True)
        self._batch_add(total, batch_bytes)
        note = f"（另有 {unknown_folders} 个文件夹大小未统计）" if unknown_folders else ""
        self._notify(f"已加入 {total} 个下载任务 → {target}{note}")

    # -- remote folder download ----------------------------------------------
    def _download_remote_folder(self, key: str, download_dir: Optional[str] = None):
        """Hand the folder to the engine: it expands it recursively in
        its own worker thread (TransferEngine.enqueue_downloads) and
        reports expansion failures via on_remote_operation."""
        # v8 U-P1-2: same re-entry guard as download_selected.
        if self._download_guard:
            return
        self._download_guard = True
        try:
            self._download_remote_folder_inner(key, download_dir)
        finally:
            self._download_guard = False

    def _download_remote_folder_inner(self, key: str, download_dir: Optional[str] = None):
        if not self.active_device_id:
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        f = self._remote_file_for_key(key)
        folder_name = f.name if f else key
        full = self._remote_full_path_for(f) if f else self._remote_full_path(key)
        rel = self._remote_rel_to_root(full)
        dir_remote = RemoteFile(name=folder_name, rel_path=rel, is_dir=True)
        # v8 S2: explicit choice > this device's own folder > global.
        target = self._download_dir_for(device, download_dir)
        # v7 B-M10: same up-front disk check as download_selected
        # (cache only — measuring a folder needs FTP I/O).
        conn = self._conn_for(device.id)
        measured = (self._folder_size(conn, rel, fetch=False)
                    if conn is not None else None)
        if measured is not None and measured[0] > 0:
            needed = measured[0] + self._pending_download_bytes(target)
            ok, free, missing = self._check_free_space(target, needed)
            if not ok:
                messagebox.showerror(
                    "磁盘空间不足",
                    f"下载文件夹需要 {format_size(measured[0])}，"
                    f"目标磁盘可用 {format_size(free)}，"
                    f"还缺 {format_size(missing)}。",
                    parent=self.root)
                return
        total = self._enqueue_downloads([dir_remote], device, target)
        if total <= 0:
            # v8 U-P1-1: refused (engine's space gate already told
            # the user why) — do not claim the folder is expanding.
            return
        self._notify(f"正在展开远程文件夹 {folder_name}，文件将陆续加入下载……")

    # -- remote batch rename (v6 M4) / move (v6 M5) --------------------------
    def _checked_remote_files(self) -> List[RemoteFile]:
        """Checked remote items — files AND folders (v7 D-P2-9, same
        as Qt: batch rename/move operate on folders too)."""
        return [f for f in self.remote_files
                if self.file_checked.get(self._remote_row_key(f), False)]

    def _batch_rename_remote(self):
        """v6 M4: rename the checked remote files with a rule
        (prefix / suffix / numbering / find-replace). One failure never
        stops the batch — each failure is reported at the end."""
        if not self.active_device_id:
            messagebox.showwarning("没有当前设备", "请先选择一个在线设备。")
            return
        targets = self._checked_remote_files()
        if not targets:
            messagebox.showwarning("没有选择文件", "请先勾选要重命名的远程文件。")
            return
        dialog = tk.Toplevel(self.root)
        dialog.title(f"批量重命名（{len(targets)} 个文件）")
        dialog.geometry("520x420")
        dialog.transient(self.root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="加前缀").pack(anchor=tk.W)
        prefix_var = tk.StringVar(value="")
        ttk.Entry(frame, textvariable=prefix_var).pack(fill=tk.X, pady=(0, 8))
        ttk.Label(frame, text="加后缀（加在扩展名之前）").pack(anchor=tk.W)
        suffix_var = tk.StringVar(value="")
        ttk.Entry(frame, textvariable=suffix_var).pack(fill=tk.X, pady=(0, 8))
        ttk.Label(frame, text="查找").pack(anchor=tk.W)
        find_var = tk.StringVar(value="")
        ttk.Entry(frame, textvariable=find_var).pack(fill=tk.X, pady=(0, 8))
        ttk.Label(frame, text="替换为").pack(anchor=tk.W)
        replace_var = tk.StringVar(value="")
        ttk.Entry(frame, textvariable=replace_var).pack(fill=tk.X, pady=(0, 8))
        number_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(frame, text="按顺序编号（01、02、……，加在文件名后）",
                        variable=number_var).pack(anchor=tk.W, pady=(4, 4))
        digits_var = tk.StringVar(value="2")
        ttk.Label(frame, text="编号位数").pack(anchor=tk.W)
        ttk.Entry(frame, textvariable=digits_var, width=6).pack(anchor=tk.W, pady=(0, 8))
        preview_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=preview_var, wraplength=460,
                  style="CardTitle.TLabel").pack(anchor=tk.W, pady=(4, 8))

        def _refresh_preview(*_args):
            try:
                digits = max(1, min(4, int(digits_var.get() or "2")))
            except ValueError:
                digits = 2
            sample = targets[:3]
            lines = []
            for i, f in enumerate(sample):
                new = rename_with_rule(
                    f.name, prefix=prefix_var.get(), suffix=suffix_var.get(),
                    find=find_var.get(), replace=replace_var.get(),
                    index=(i + 1) if number_var.get() else None, digits=digits)
                lines.append(f"{f.name} → {new}")
            preview_var.set("预览：\n" + "\n".join(lines))

        for var in (prefix_var, suffix_var, find_var, replace_var, digits_var):
            var.trace_add("write", _refresh_preview)
        number_var.trace_add("write", _refresh_preview)
        _refresh_preview()

        def _apply():
            try:
                digits = max(1, min(4, int(digits_var.get() or "2")))
            except ValueError:
                digits = 2
            rules = dict(prefix=prefix_var.get(), suffix=suffix_var.get(),
                         find=find_var.get(), replace=replace_var.get(),
                         digits=digits)
            dialog.destroy()
            self._run_batch_rename(targets, rules, number_var.get())

        ttk.Button(frame, text="开始重命名", command=_apply).pack(pady=(8, 0))
        ttk.Button(frame, text="取消",
                   command=dialog.destroy).pack(pady=(4, 0))

    def _run_batch_rename(self, targets, rules, numbered: bool):
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        # v7 D-P2-6: compute every full source path and new name here
        # on the GUI thread; the worker thread only calls rename_remote.
        jobs = []
        for i, f in enumerate(targets):
            try:
                new_name = rename_with_rule(
                    f.name, index=(i + 1) if numbered else None, **rules)
            except Exception as exc:
                jobs.append((f.name, None, f"算不出新名：{compact_error(exc)}"))
                continue
            if new_name == f.name:
                continue
            jobs.append((f.name, (self._remote_full_path_for(f), new_name), None))

        def _run():
            failures = []
            for name, job, error in jobs:
                if error is not None:
                    failures.append((name, error))
                    continue
                old_full, new_name = job
                try:
                    self.engine.rename_remote(device, old_full, new_name)
                except Exception as exc:
                    failures.append((name, compact_error(exc)))
            # The engine reports each rename via on_remote_operation;
            # only the failures need a summary here.
            self.dispatcher.post(
                lambda fails=failures: self._finish_batch_rename(fails))

        threading.Thread(target=_run, daemon=True).start()

    def _finish_batch_rename(self, failures):
        if failures:
            detail = "\n".join(f"{name}：{err}" for name, err in failures)
            messagebox.showwarning(
                "批量重命名完成（部分失败）",
                f"{len(failures)} 个文件重命名失败：\n{detail}", parent=self.root)
        else:
            self._notify("批量重命名完成")
        self.refresh_active_device()

    def _remote_parent_dir(self) -> str:
        """v7 U-P1-3: the real parent directory of the current remote
        directory ("" when already at REMOTE_ROOT)."""
        current = self.current_remote_dir.rstrip("/")
        if current == REMOTE_ROOT.rstrip("/"):
            return ""
        return current.rsplit("/", 1)[0] + "/"

    def _move_remote_selected(self):
        """v6 M5 / v7 U-P1-3 + D-P2-9: move the checked remote items
        into another folder. The target defaults to empty (no longer
        the first subfolder); "上级目录" resolves to the real parent
        path — the dialog never promises ".." any more."""
        if not self.active_device_id:
            messagebox.showwarning("没有当前设备", "请先选择一个在线设备。")
            return
        targets = self._checked_remote_files()
        if not targets:
            messagebox.showwarning("没有选择项目", "请先勾选要移动的远程文件或文件夹。")
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        move = self.engine.move_remote
        # Target folder: any folder in the current listing, or a typed path.
        folders = [f.name for f in self.remote_files if f.is_dir]
        dialog = tk.Toplevel(self.root)
        dialog.title(f"移动 {len(targets)} 个项目到…")
        dialog.geometry("460x300")
        dialog.transient(self.root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="目标文件夹（当前目录下的子文件夹，或输入相对路径）：").pack(anchor=tk.W)
        # v7 D-P2-9: default target is empty, not the first subfolder.
        target_var = tk.StringVar(value="")
        values = ["（根目录）"]
        if self._remote_parent_dir():
            values.append("上级目录")
        values.extend(folders)
        ttk.Combobox(frame, textvariable=target_var,
                     values=values).pack(fill=tk.X, pady=(6, 10))
        ttk.Label(frame, text="留空则不移动；选“上级目录”移到当前目录的父目录。",
                  style="CardTitle.TLabel").pack(anchor=tk.W)

        def _apply():
            target = target_var.get().strip().strip("/")
            if not target:
                dialog.destroy()
                return
            if target == "（根目录）":
                # Absolute target: the remote root itself.
                target_dir = REMOTE_ROOT
            elif target == "上级目录":
                parent = self._remote_parent_dir()
                if not parent:
                    messagebox.showwarning("已在根目录", "当前已在远程根目录，"
                                           "没有上级目录可移。",
                                           parent=dialog)
                    return
                target_dir = parent
            else:
                target_dir = target
            dialog.destroy()
            self._run_remote_move(targets, device, target_dir, move)

        ttk.Button(frame, text="开始移动", command=_apply).pack(pady=(8, 0))
        ttk.Button(frame, text="取消", command=dialog.destroy).pack(pady=(4, 0))

    def _run_remote_move(self, targets, device: Device, target_dir: str, move):
        # v7 D-P2-6: compute every full source/target path here on the
        # GUI thread; the worker thread only calls move(). An absolute
        # target_dir (starts with "/") is used as-is — that is how the
        # "上级目录" and "（根目录）" options are resolved; a relative
        # one is joined under the current directory (v6 behaviour).
        jobs = []
        for f in targets:
            old_full = self._remote_full_path_for(f)
            if target_dir.startswith("/"):
                new_path = target_dir.rstrip("/") + "/" + f.name
            else:
                new_path = (self.current_remote_dir.rstrip("/") + "/"
                            + target_dir.strip("/") + "/" + f.name)
            jobs.append((f.name, old_full, new_path))

        def _run():
            failures = []
            for name, old_full, new_path in jobs:
                try:
                    move(device, old_full, new_path)
                except Exception as exc:
                    failures.append((name, compact_error(exc)))
            self.dispatcher.post(
                lambda fails=failures: self._finish_remote_move(fails))

        threading.Thread(target=_run, daemon=True).start()

    def _finish_remote_move(self, failures):
        if failures:
            detail = "\n".join(f"{name}：{err}" for name, err in failures)
            messagebox.showwarning(
                "移动完成（部分失败）",
                f"{len(failures)} 个文件移动失败：\n{detail}", parent=self.root)
        else:
            self._notify("移动完成")
        self.refresh_active_device()

    # -- trash (v6 M8) ----------------------------------------------------------
    def _open_trash_dialog(self):
        """v6 M8: list trashed files, restore one, or empty the trash."""
        if self._trash_win is not None and self._trash_win.winfo_exists():
            self._trash_win.lift()
            self._trash_win.focus_set()
            return
        dialog = tk.Toplevel(self.root)
        self._trash_win = dialog
        dialog.title("回收站")
        dialog.geometry("560x420")
        dialog.transient(self.root)
        dialog.protocol("WM_DELETE_WINDOW",
                        lambda: self._close_dialog(dialog, "_trash_win"))
        frame = ttk.Frame(dialog, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        tree = ttk.Treeview(frame, columns=("device", "files", "size", "deleted"),
                            show="headings", height=14)
        for cid, text, width in (("device", "设备", 160), ("files", "文件数", 80),
                                 ("size", "总大小", 90), ("deleted", "备份时间", 150)):
            tree.heading(cid, text=text)
            tree.column(cid, width=width)
        tree.pack(fill=tk.BOTH, expand=True)
        status_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=status_var,
                  style="CardTitle.TLabel").pack(anchor=tk.W, pady=(6, 0))
        entries = []

        def _refresh():
            nonlocal entries
            try:
                entries = list(self.engine.list_trash() or [])
            except Exception as exc:
                status_var.set(f"读取回收站失败：{compact_error(exc)}")
                return
            tree.delete(*tree.get_children())
            for entry in entries:
                created = entry.get("created_at") or 0
                try:
                    when = datetime.datetime.fromtimestamp(
                        float(created)).strftime("%Y-%m-%d %H:%M")
                except (TypeError, ValueError):
                    when = ""
                tree.insert("", tk.END, iid=str(entry.get("trash_id", "")),
                            values=(entry.get("device_name")
                                    or entry.get("device_id", "?"),
                                    f"{entry.get('file_count', 0)} 个文件",
                                    format_size(entry.get("total_size", 0) or 0),
                                    when))
            status_var.set(f"共 {len(entries)} 条备份（只备份文件，不备份文件夹）")

        def _restore_done(ok: bool, error: str, trash_id: str):
            self._trash_busy = False
            # v8 U-P2-3: the restore runs in a worker thread — by the
            # time it lands, the user may have closed the dialog.
            # Touching a destroyed dialog raises TclError; only reset
            # the flag and stop.
            if not dialog.winfo_exists():
                return
            if error:
                refused = self._trash_refused_message(error)
                messagebox.showerror(
                    "还原失败", refused or f"还原失败：{compact_error(error)}",
                    parent=dialog)
                return
            if ok:
                self._notify("已从回收站还原")
                _refresh()
                self.refresh_active_device()
            else:
                messagebox.showerror("还原失败", "回收站中找不到该文件。",
                                     parent=dialog)

        def _restore():
            # v7 D-P2-10: no selection -> say so instead of doing nothing.
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("请先选择一条备份", "请先在列表里选一条备份再点还原。",
                                    parent=dialog)
                return
            if self._trash_busy:
                return
            self._trash_busy = True
            status_var.set("正在还原……")
            trash_id = sel[0]

            # v7 A-12: restore runs in a worker thread (it uploads
            # back to the phone); the v6 version blocked the GUI.
            def _run():
                try:
                    ok = bool(self.engine.restore_trash(trash_id))
                    self.dispatcher.post(
                        lambda: _restore_done(ok, "", trash_id))
                except Exception as exc:
                    self.dispatcher.post(
                        lambda ex=exc: _restore_done(False, str(ex), trash_id))

            threading.Thread(target=_run, daemon=True).start()

        def _delete_one():
            # v7 D-P2-10: per-item delete.
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("请先选择一条备份", "请先在列表里选一条备份再点删除。",
                                    parent=dialog)
                return
            if not messagebox.askyesno("删除备份", "确定删除这条备份吗？\n"
                                       "（删除后无法再还原。）",
                                       parent=dialog):
                return
            try:
                self.engine.delete_trash(sel[0])
            except Exception as exc:
                refused = self._trash_refused_message(str(exc))
                messagebox.showerror(
                    "删除失败", refused or f"删除失败：{compact_error(exc)}",
                    parent=dialog)
                return
            _refresh()

        def _clear():
            if not entries:
                return
            if not messagebox.askyesno("清空回收站",
                                       f"确定清空回收站的 {len(entries)} 条备份吗？\n（清空后无法再还原。）",
                                       parent=dialog):
                return
            for entry in entries:
                try:
                    self.engine.delete_trash(entry.get("trash_id", ""))
                except Exception as exc:
                    debug_log(f"清空回收站失败: {exc!r}")
            _refresh()

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(btns, text="还原选中", command=_restore).pack(side=tk.LEFT)
        ttk.Button(btns, text="删除选中", command=_delete_one).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="清空回收站", command=_clear).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="刷新", command=_refresh).pack(side=tk.LEFT, padx=6)
        # v7 B-M5: prune expired / over-quota backups when the dialog
        # opens (at most once a minute), then show the list. The done
        # callback only speaks up when something was actually pruned —
        # it must never blank the "共 N 条备份" line _refresh() wrote.
        self._prune_trash_async(
            lambda pruned: self._notify(f"已清理 {pruned} 条过期/超量备份")
            if pruned else None)
        _refresh()

    def _trash_refused_message(self, error_text: str) -> Optional[str]:
        """v7 A-12: when the core refuses a trash operation because a
        transfer owns the connection, say so plainly instead of
        showing the raw error."""
        text = str(error_text or "")
        if "正忙" in text or "传输进行中" in text or "transfer" in text.lower():
            return "传输进行中，稍后再删。"
        return None

    def _prune_trash_async(self, done=None):
        """v7 B-M5: prune_trash(max_age_days, max_total_bytes) in a
        worker thread (v7 core contract); silently skipped when the
        core does not provide it yet. ``done`` gets the pruned count."""
        prune = getattr(self.engine, "prune_trash", None)
        if not callable(prune):
            return
        now = time.monotonic()
        if now - self._trash_pruned_at < _TRASH_PRUNE_MIN_INTERVAL_SECONDS:
            return
        self._trash_pruned_at = now

        def _run():
            try:
                pruned = int(prune(
                    max_age_days=self._trash_max_age_days(),
                    max_total_bytes=self._trash_max_total_bytes()) or 0)
            except Exception as exc:
                debug_log(f"清理回收站失败: {exc!r}")
                return
            if done is not None:
                self.dispatcher.post(lambda p=pruned: done(p))

        threading.Thread(target=_run, daemon=True).start()

    # -- remote create / delete -------------------------------------------------
    def _new_remote_folder(self):
        if not self.active_device_id:
            messagebox.showwarning("没有当前设备", "请先选择一个在线设备。")
            return
        # v7 C-S8: multi-level paths (a/b/c) create the whole chain.
        name = simpledialog.askstring(
            "新建文件夹", "文件夹名称（可输入 a/b/c 一次建多级）：",
            parent=self.root)
        if name is None:
            return
        name = name.strip().strip("/")
        parts = name.split("/") if name else []
        # Reject ".." / "." / empty segments outright (never silently
        # drop them — "../x" must not become "x").
        if not parts or "\\" in name or any(
                p in ("", ".", "..") for p in parts):
            messagebox.showwarning("名称无效", "文件夹名称不能为空，也不能包含 \\、.. 或空段。",
                                   parent=self.root)
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        # Engine hook: creates (possibly nested) folders in its own
        # worker thread and reports via on_remote_operation.
        rel = self._remote_rel_to_root(
            self._remote_full_path("/".join(parts)))
        self.engine.create_remote_folder(device, rel)

    def _create_remote_folder_direct(self, device: Device, full_path: str, name: str):
        try:
            conn = self._conn_for(device.id)
            conn.create_remote_folder(full_path)
            self.dispatcher.post(
                lambda: (self._notify(f"已新建文件夹：{name}"),
                         self.refresh_active_device()))
        except Exception as exc:
            debug_log(f"新建远程文件夹失败: {exc!r}")
            self.dispatcher.post(
                lambda ex=exc: messagebox.showerror(
                    "新建文件夹失败", f"服务器返回：{ex}", parent=self.root))

    def _delete_remote_item(self, key: str, is_dir: bool):
        if not self.active_device_id:
            return
        f = self._remote_file_for_key(key)
        name = f.name if f else key
        kind = "文件夹" if is_dir else "文件"
        # v6 S8 / v7 B-M4: say how much is about to be deleted. A
        # folder's size needs FTP I/O, so measure it in a worker
        # thread and show the confirm dialog from the UI thread.
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        full = self._remote_full_path_for(f) if f else self._remote_full_path(key)
        rel = self._remote_rel_to_root(full)

        def _ask(size_text: str):
            if not messagebox.askyesno(
                    "确认删除", f"确定要删除远程{kind}“{name}”{size_text}吗？\n"
                    f"（非空文件夹会被服务器拒绝删除；"
                    f"{'文件会先备份到回收站，可还原。' if not is_dir else '文件夹无法备份到回收站。'}）"):
                return
            entry = RemoteFile(name=name, rel_path=rel, is_dir=is_dir)
            if not is_dir:
                # v6 M8: back the file up to the local trash first, then
                # delete it (backup runs in a worker thread — it downloads).
                threading.Thread(target=self._trash_and_delete,
                                 args=(device, entry, full, name),
                                 daemon=True).start()
                return
            # Engine hook: worker thread, result via on_remote_operation.
            self.engine.delete_remote_files(device, [entry])

        if not is_dir and f is not None:
            _ask(f"（大小 {format_size(f.size)}）")
            return
        if is_dir:
            conn = self._conn_for(device.id)
            if conn is None:
                _ask("（文件夹大小未知，含其全部内容）")
                return
            self.status_var.set(f"正在统计文件夹 {name} 的大小……")

            def _measure():
                text = self._folder_size_text(conn, rel)
                self.dispatcher.post(
                    lambda t=f"（{text}）": _ask(t))

            threading.Thread(target=_measure, daemon=True).start()
            return
        _ask("")

    def _trash_and_delete(self, device: Device, entry: RemoteFile,
                          full_path: str, name: str):
        """v6 M8: trash-backup a file, then delete it from the phone.
        If the backup fails (exception, or an empty trash id meaning
        nothing could be backed up), the delete does not happen — the
        file is safer on the phone than in a half-written trash copy."""
        try:
            trash_id = self.engine.trash_backup(device, [entry.rel_path])
        except Exception as exc:
            debug_log(f"回收站备份失败: {exc!r}")
            # v7 A-12: the core refuses trash ops while a transfer
            # owns the connection — say so plainly.
            refused = self._trash_refused_message(str(exc))
            self.dispatcher.post(
                lambda ex=exc, n=name, r=refused: messagebox.showerror(
                    "删除失败",
                    r or f"“{n}”备份到回收站失败，未删除：{compact_error(ex)}",
                    parent=self.root))
            return
        if not trash_id:
            self.dispatcher.post(
                lambda n=name: messagebox.showerror(
                    "删除失败", f"“{n}”没能备份到回收站（文件可能已不存在），未删除。",
                    parent=self.root))
            return
        self.engine.delete_remote_files(device, [entry])

    def _delete_remote_direct(self, device: Device, full_path: str, name: str, is_dir: bool):
        try:
            conn = self._conn_for(device.id)
            conn.delete_remote(full_path, is_dir)
            self.dispatcher.post(
                lambda: (self._notify(f"已删除远程{'文件夹' if is_dir else '文件'}：{name}"),
                         self.refresh_active_device()))
        except Exception as exc:
            debug_log(f"删除远程失败: {exc!r}")
            # Show the server's own error verbatim (e.g. non-empty dir).
            self.dispatcher.post(
                lambda ex=exc: messagebox.showerror(
                    "删除失败", f"服务器返回：{ex}", parent=self.root))

    # -- engine remote-operation results (delete / create / expand) ---------
    def _on_remote_operation(self, kind: str, device_id: str, target: str,
                             ok: bool, error: str):
        # The engine may call this from a worker thread (expand failures
        # are reported directly); always hop to the UI thread.
        self.dispatcher.post(
            lambda: self._handle_remote_operation(kind, device_id, target, ok, error))

    def _handle_remote_operation(self, kind: str, device_id: str, target: str,
                                 ok: bool, error: str):
        if self._closing:
            return
        if kind == "expand":
            if not ok:
                messagebox.showerror("下载文件夹失败",
                                     f"无法展开远程文件夹 {target}：{error}",
                                     parent=self.root)
            return
        if kind == "delete":
            if ok:
                self._notify(f"已删除远程：{target}（文件已备份到回收站）")
            else:
                messagebox.showerror("删除失败", f"服务器返回：{error}", parent=self.root)
        elif kind == "create_folder":
            if ok:
                self._notify(f"已新建文件夹：{target}")
            else:
                messagebox.showerror("新建文件夹失败", f"服务器返回：{error}",
                                     parent=self.root)
        elif kind == "rename":
            if ok:
                self._notify(f"已重命名：{target}")
            else:
                messagebox.showerror("重命名失败", f"服务器返回：{error}",
                                     parent=self.root)
        elif kind == "move":  # v6 M5
            if ok:
                self._notify(f"已移动：{target}")
            else:
                messagebox.showerror("移动失败", f"服务器返回：{error}",
                                     parent=self.root)
        else:
            if not ok:
                messagebox.showerror("远程操作失败", f"服务器返回：{error}",
                                     parent=self.root)
            return
        if device_id == self.active_device_id:
            self.refresh_active_device()

    # -- queue ------------------------------------------------------------------
    def _queue_display_name(self, item: LocalFileItem) -> str:
        rel = getattr(item, "remote_rel_path", None) or Path(item.path).name
        return str(rel).replace("\\", "/")

    def _queue_matches_filter(self, item: LocalFileItem) -> bool:
        query = self.queue_search_var.get().strip().lower()
        if query and query not in self._queue_display_name(item).lower() \
                and query not in item.path.lower():
            return False
        # v6 S5: status filter ("全部" or one status key).
        status_filter = self.queue_filter_var.get()
        if status_filter and status_filter != "全部":
            wanted = {"待发送": "pending", "上传中": "uploading", "已完成": "done",
                      "失败": "failed", "待确认": "attention", "已暂停": "paused"}
            if item.status != wanted.get(status_filter, status_filter):
                return False
        return True

    def add_local_files(self):
        # stdlib filedialog, parented — v1's ctypes dialog is gone.
        files = filedialog.askopenfilenames(
            parent=self.root, title="选择要发送到设备的文件",
            initialdir=self._last_dir,
            filetypes=[("所有文件", "*.*"), ("图片", "*.jpg *.jpeg *.png *.webp"),
                       ("视频", "*.mp4 *.mkv *.mov *.avi"),
                       ("文档", "*.txt *.pdf *.doc *.docx")])
        if files:
            self._last_dir = str(Path(files[0]).parent)
            self.add_files_to_queue([Path(f) for f in files])

    def add_local_folder(self):
        folder = filedialog.askdirectory(parent=self.root, title="选择要发送的文件夹",
                                         initialdir=self._last_dir)
        if not folder:
            return
        folder_path = Path(folder)
        self._last_dir = str(folder_path)
        self._notify(f"正在展开文件夹 {folder_path.name}……")
        threading.Thread(target=self._expand_local_folder_worker,
                         args=(folder_path,), daemon=True).start()

    def _expand_local_folder_worker(self, folder_path: Path):
        pairs = []  # (local path, remote relative path)
        try:
            for root, dirs, names in os.walk(folder_path, followlinks=False):
                dirs[:] = [d for d in dirs
                           if not (Path(root) / d).is_symlink()]
                for name in names:
                    local = Path(root) / name
                    rel = local.relative_to(folder_path).as_posix()
                    pairs.append((local, rel))
                    if len(pairs) >= MAX_DROP_FILES:
                        break
                if len(pairs) >= MAX_DROP_FILES:
                    break
        except Exception as exc:
            debug_log(f"展开本地文件夹出错: {exc}")
        if len(pairs) >= MAX_DROP_FILES:
            self.dispatcher.post(
                lambda: self._notify(f"文件夹文件过多，仅加入前 {MAX_DROP_FILES} 个"))
        if pairs:
            rel_map = {str(p): r for p, r in pairs}
            self.dispatcher.post(
                lambda ps=[p for p, _ in pairs], rm=rel_map:
                self.add_files_to_queue(ps, rel_map))

    def add_files_to_queue(self, paths: List[Path], rel_map=None):
        existing = {normalise_path_key(x.path) for x in self.local_files}
        added = 0
        for path in paths:
            key = normalise_path_key(str(path))
            if key in existing:
                continue
            try:
                size = path.stat().st_size
            except Exception as exc:
                debug_log(f"无法获取文件大小: {path} {exc}")
                continue
            item = LocalFileItem(id=uuid.uuid4().hex, path=str(path), size=size, checked=True)
            # Folder uploads keep their structure; plain adds use the file name.
            item.remote_rel_path = (rel_map or {}).get(str(path), Path(path).name)
            self.local_files.append(item)
            existing.add(key)
            if self._queue_matches_filter(item):
                self._insert_queue_row(item)
            added += 1
        if added:
            self._notify(f"已添加 {added} 个文件到待发送队列")
        self._update_summary()
        self._save_config_debounced()  # v5 M2: persist the queue

    def _queue_row_tag(self, item: LocalFileItem) -> tuple:
        if item.checked:
            return ("checked",)
        index = self.local_files.index(item)
        return ("even" if index % 2 == 0 else "odd",)

    def _insert_queue_row(self, item: LocalFileItem):
        check = "☑" if item.checked else "☐"
        self.queue_tree.insert("", tk.END, iid=item.id,
                               values=(check, self._queue_display_name(item),
                                       format_size(item.size),
                                       self._queue_status_text(item),
                                       "", "", item.error),
                               tags=self._queue_row_tag(item))

    def _refresh_queue_row(self, item: LocalFileItem):
        """Update one row in place; never rebuild the table on progress."""
        if not self.queue_tree.exists(item.id):
            return
        progress = ""
        if item.status == "uploading" and item.size > 0:
            progress = f"{format_percent(item.transferred, item.size):.0f}%"
        elif item.status == "paused" and item.size > 0:
            # Paused mid-transfer: keep the transferred bytes visible.
            progress = f"{format_percent(item.transferred, item.size):.0f}%"
        elif item.status == "done":
            progress = "100%"
        # v6 S6: live per-task speed while it is transferring.
        speed_text = ""
        if item.status == "uploading":
            speed = self._item_speed.get(item.id, 0.0)
            if speed > 0:
                speed_text = format_speed(speed)
        self.queue_tree.item(item.id, values=(
            "☑" if item.checked else "☐", self._queue_display_name(item),
            format_size(item.size), self._queue_status_text(item),
            progress, speed_text,
            display_error("", item.error) if item.error else ""))
        self.queue_tree.item(item.id, tags=self._queue_row_tag(item))

    def _rebuild_queue_table(self):
        self.queue_tree.delete(*self.queue_tree.get_children())
        for item in self.local_files:
            if self._queue_matches_filter(item):
                self._insert_queue_row(item)
                self._refresh_queue_row(item)
        self._update_empty_states()

    def _find_local(self, item_id: str) -> Optional[LocalFileItem]:
        return next((x for x in self.local_files if x.id == item_id), None)

    def _on_queue_click(self, event):
        item_id = self.queue_tree.identify_row(event.y)
        if not item_id:
            return
        if self._is_modifier_click(event):
            return  # let Tk do range / extend selection
        self._select_tree_row(self.queue_tree, item_id)
        item = self._find_local(item_id)
        if not item:
            return "break"
        if self._is_double_click("queue", item_id):
            # v5 P1-2: undo the first click's toggle so a double-click
            # (open containing folder) nets zero checkbox flips.
            if self._click_toggled.pop(("queue", item_id), False):
                item.checked = not item.checked
                self._refresh_queue_row(item)
            return "break"
        item.checked = not item.checked
        self._click_toggled[("queue", item_id)] = True
        self._refresh_queue_row(item)
        return "break"

    def _on_queue_double_click(self, event):
        item_id = self.queue_tree.identify_row(event.y)
        if not item_id:
            return
        item = self._find_local(item_id)
        if not item:
            return
        col = self.queue_tree.identify_column(event.x)
        if col == "#7" and item.error:
            # v5 S6: put the classified hint on top of the raw error.
            category, hint = self._classify_failure(item.error)
            short = compact_error(Exception(item.error))
            if hint:
                short = f"{category}：{hint}\n{short}" if category else f"{hint}\n{short}"
            show_error_details(self.root, "传输错误详情", short, item.error)
        else:
            self._open_in_explorer(Path(item.path).parent)

    def _on_queue_right_click(self, event):
        item_id = self.queue_tree.identify_row(event.y)
        if not item_id:
            return
        self._select_tree_row(self.queue_tree, item_id)
        menu = tk.Menu(self.root, tearoff=0)
        item = self._find_local(item_id)
        if item is not None and item.task_ids:
            if item.status in ("pending", "uploading"):
                menu.add_command(label="暂停",
                                 command=lambda: self._pause_local_item(item_id))
            elif item.status == "paused":
                menu.add_command(label="继续",
                                 command=lambda: self._resume_local_item(item_id))
        menu.add_command(label="移除", command=lambda: self.remove_specific_local_file(item_id))
        menu.add_command(label="重试失败项", command=lambda: self.retry_specific_local_file(item_id))
        # v8 M1: retry a failed / paused task on a different device.
        if item is not None and item.status in ("failed", "paused") and item.task_ids:
            menu.add_command(label="换一台设备重试…",
                             command=lambda: self._retarget_item(item_id))
        # v7 B-M7: queue reorder (engine.move_task; running rows cannot
        # move). Disabled when this core build has no move_task yet.
        if item is not None and item.status != "uploading":
            sub = tk.Menu(menu, tearoff=0)
            if hasattr(self.engine, "move_task"):
                sub.add_command(label="上移",
                                command=lambda: self._move_queue_item(item_id, "up"))
                sub.add_command(label="下移",
                                command=lambda: self._move_queue_item(item_id, "down"))
                sub.add_command(label="移到顶部",
                                command=lambda: self._move_queue_item(item_id, "top"))
            else:
                sub.add_command(label="（核心更新后可用）", state=tk.DISABLED)
            menu.add_cascade(label="调整顺序", menu=sub)
        # v6 M10: open the folder that holds the local file.
        menu.add_command(label="打开所在文件夹",
                         command=lambda: self._open_in_explorer(
                             Path(item.path).parent) if item else None)
        # v6 M7: per-task conflict-policy override ("跟随全局" = "").
        if item is not None and item.status in ("pending", "failed", "paused"):
            sub = tk.Menu(menu, tearoff=0)
            current = self._item_conflict_override(item)
            for label, value in [("跟随全局", ""), *CONFLICT_POLICIES]:
                mark = "✓ " if value == current else ""
                sub.add_command(
                    label=f"{mark}{label}",
                    command=lambda v=value, iid=item_id:
                    self._set_item_conflict_policy(iid, v))
            menu.add_cascade(label="冲突策略（仅此任务）", menu=sub)
        menu.post(event.x_root, event.y_root)

    def _retarget_item(self, item_id: str):
        """v8 M1: move a failed / paused task to another checked
        device. The v8 core contract is
        engine.retarget_task(task_id, new_device_id) -> bool — the
        original task is marked "已转移" and the new task is
        persisted in queue.json. When this core build has no
        retarget_task yet, say so instead of pretending."""
        item = self._find_local(item_id)
        if not item or not item.task_ids:
            return
        retarget = getattr(self.engine, "retarget_task", None)
        if not callable(retarget):
            messagebox.showinfo("换一台设备重试",
                                "当前核心版本不支持换设备重试，"
                                "请等待核心更新后再试。",
                                parent=self.root)
            return
        old_device_id = None
        for tid in item.task_ids:
            task = (self.engine.tasks or {}).get(tid)
            if task is not None:
                old_device_id = getattr(task, "device_id", None)
                break
        checked = [d for d in self.devices
                   if self.device_vars.get(d.id) and self.device_vars[d.id].get()
                   and d.id != old_device_id]
        if not checked:
            messagebox.showwarning("没有可换的设备",
                                   "请先勾选一台与原设备不同的目标设备。",
                                   parent=self.root)
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("换一台设备重试")
        dialog.transient(self.root)
        dialog.grab_set()
        ttk.Label(dialog, text=f"把“{Path(item.path).name}”换到哪台设备重试？",
                  wraplength=360).pack(padx=16, pady=(14, 8), anchor=tk.W)
        chosen = tk.StringVar(value=checked[0].id)
        for d in checked:
            ttk.Radiobutton(dialog, text=f"{d.display_name}（{d.host}:{d.port}）",
                            variable=chosen, value=d.id).pack(
                anchor=tk.W, padx=16, pady=2)
        btns = ttk.Frame(dialog)
        btns.pack(fill=tk.X, padx=16, pady=14)

        def _do_retarget():
            new_device_id = chosen.get()
            moved = False
            for tid in list(item.task_ids):
                try:
                    moved = bool(retarget(tid, new_device_id)) or moved
                except Exception as exc:
                    debug_log(f"换设备重试失败 {tid}: {exc!r}")
            dialog.destroy()
            if moved:
                # Re-read this item's task ids from the engine (the
                # core creates a new task id for the new device).
                # The original task stays in engine.tasks marked
                # "已转移" — exclude it, or the row would re-attach
                # to the dead task.
                item.task_ids = [
                    t.task_id for t in (self.engine.tasks or {}).values()
                    if getattr(t, "local_file_id", None) == item.id
                    and getattr(t, "status", "") != "已转移"]
                self._refresh_queue_row(item)
                self._save_config_debounced()
                new_device = next((d for d in self.devices
                                   if d.id == new_device_id), None)
                self._notify(f"已换到 {new_device.display_name if new_device else new_device_id} 重试")
            else:
                messagebox.showwarning("换设备重试",
                                       "换设备重试失败，请稍后再试。",
                                       parent=self.root)

        ttk.Button(btns, text="确定", command=_do_retarget).pack(side=tk.RIGHT)
        ttk.Button(btns, text="取消", command=dialog.destroy).pack(
            side=tk.RIGHT, padx=6)

    def _set_item_conflict_policy(self, item_id: str, policy: str):
        """v6 M7: apply a per-task conflict policy override."""
        item = self._find_local(item_id)
        if not item:
            return
        ok = False
        for tid in item.task_ids:
            try:
                ok = bool(self.engine.set_task_conflict_policy(tid, policy)) or ok
            except Exception as exc:
                debug_log(f"设置任务冲突策略失败: {exc!r}")
        # v7 B-M6: "仅更新较新" (newer) is a v7 core contract — when
        # this core build rejects it, say so instead of pretending
        # the row's override took effect on the engine task.
        if policy == "newer" and item.task_ids and not ok:
            self._notify("“仅更新较新”需核心更新后生效，当前按重命名处理")
        # Keep the override on the row so it survives re-enqueue and
        # shows in the status column.
        setattr(item, "conflict_policy_override", policy)
        self._refresh_queue_row(item)
        label = next((l for l, v in CONFLICT_POLICIES if v == policy), "跟随全局")
        self._notify(f"“{Path(item.path).name}”冲突策略：{label}")

    def _move_queue_item(self, item_id: str, direction: str) -> bool:
        """v7 B-M7: move one queue row up / down / to the top via
        engine.move_task (v7 core contract). Running rows cannot move.
        The local list is reordered to match so the UI and the engine
        agree."""
        item = self._find_local(item_id)
        if not item:
            return False
        if item.status == "uploading":
            self._notify("正在上传的任务不能调整顺序")
            return False
        move_task = getattr(self.engine, "move_task", None)
        if not callable(move_task):
            self._notify("队列排序需核心更新后生效")
            return False
        moved = False
        for tid in list(item.task_ids):
            try:
                moved = bool(move_task(tid, direction)) or moved
            except Exception as exc:
                debug_log(f"队列排序失败 {tid}: {exc!r}")
        if not moved:
            return False
        index = self.local_files.index(item)
        if direction == "up" and index > 0:
            self.local_files[index - 1], self.local_files[index] = \
                self.local_files[index], self.local_files[index - 1]
        elif direction == "down" and index < len(self.local_files) - 1:
            self.local_files[index + 1], self.local_files[index] = \
                self.local_files[index], self.local_files[index + 1]
        elif direction == "top" and index > 0:
            self.local_files.pop(index)
            self.local_files.insert(0, item)
        self._rebuild_queue_table()
        self._save_config_debounced()  # v5 M2: persist the queue
        return True

    def _on_queue_reorder_key(self, event):
        """v7 B-M7: Ctrl+Up / Ctrl+Down / Ctrl+Home reorder the
        focused queue row."""
        item_id = self.queue_tree.focus()
        if not item_id:
            return None
        if event.keysym == "Up":
            self._move_queue_item(item_id, "up")
        elif event.keysym == "Down":
            self._move_queue_item(item_id, "down")
        elif event.keysym == "Home":
            self._move_queue_item(item_id, "top")
        return "break"

    def _remove_engine_task(self, task_id: str):
        """v7 A-9 (R9): drop an engine task after cancelling it.
        Older cores have no remove_task — cancelling alone is the
        fallback (the task then finishes as cancelled)."""
        try:
            self.engine.cancel_task(task_id)
        except Exception as exc:
            debug_log(f"取消任务失败 {task_id}: {exc!r}")
        remove_task = getattr(self.engine, "remove_task", None)
        if callable(remove_task):
            try:
                remove_task(task_id)
            except Exception as exc:
                debug_log(f"删除任务失败 {task_id}: {exc!r}")

    def _on_queue_key(self, event):
        """v6 D-11: Space toggles, Ctrl+A checks all visible,
        Delete removes the checked rows."""
        if event.keysym == "space":
            item_id = self.queue_tree.focus()
            item = self._find_local(item_id) if item_id else None
            if item:
                item.checked = not item.checked
                self._refresh_queue_row(item)
            return "break"
        if event.keysym in ("a", "A") and event.state & 0x0004:
            for item in self.local_files:
                if self._queue_matches_filter(item):
                    item.checked = True
            self._rebuild_queue_table()
            return "break"
        if event.keysym == "Delete":
            self.remove_selected_local_files()
            return "break"
        return None

    def _on_queue_hover(self, event):
        """v6 D-15: hovering the error column shows the full error."""
        if self._error_tip_after is not None:
            try:
                self.root.after_cancel(self._error_tip_after)
            except tk.TclError:
                pass
            self._error_tip_after = None
        item_id = self.queue_tree.identify_row(event.y)
        col = self.queue_tree.identify_column(event.x)
        if not item_id or col != "#7":
            self._hide_error_tip()
            return
        item = self._find_local(item_id)
        if not item or not item.error:
            self._hide_error_tip()
            return
        text = compact_error(Exception(item.error))
        self._error_tip_after = self.root.after(
            400, lambda: self._show_error_tip(event.x_root, event.y_root, text))

    def _show_error_tip(self, x: int, y: int, text: str):
        self._hide_error_tip()
        win = tk.Toplevel(self.root)
        win.wm_overrideredirect(True)
        win.wm_geometry(f"+{x + 12}+{y + 12}")
        ttk.Label(win, text=text, wraplength=420,
                  style="CardTitle.TLabel").pack(padx=8, pady=6)
        self._error_tip_win = win

    def _hide_error_tip(self):
        win = getattr(self, "_error_tip_win", None)
        if win is not None and win.winfo_exists():
            win.destroy()
        self._error_tip_win = None

    def _on_remote_key(self, event):
        """v6 D-11: Space toggles, Ctrl+A checks all visible remote files."""
        if event.keysym == "space":
            item_id = self.file_tree.focus()
            f = self._remote_file_for_key(item_id) if item_id else None
            # v7 integration: folders are checkable since v6 D-9
            # (whole-folder download), so Space must toggle them
            # too — the old `not f.is_dir` guard was a leftover.
            if f:
                key = self._remote_row_key(f)
                self.file_checked[key] = not self.file_checked.get(key, False)
                self._update_remote_row(key)
            return "break"
        if event.keysym in ("a", "A") and event.state & 0x0004:
            self.set_all_files(True)
            return "break"
        return None

    def remove_specific_local_file(self, item_id: str):
        item = self._find_local(item_id)
        if not item:
            return
        if item.status == "uploading" and not messagebox.askyesno(
                "取消并移除", "该文件正在上传。是否取消当前传输并移除队列项？"):
            return
        # v7 A-9 (R9): running tasks are cancelled first, then the
        # engine task is removed so it cannot resurrect on restart.
        for tid in item.task_ids:
            self._remove_engine_task(tid)
        self.local_files = [x for x in self.local_files if x.id != item_id]
        self._rebuild_queue_table()
        self._update_summary()
        self._save_config_debounced()  # v5 M2: persist the queue

    def remove_selected_local_files(self):
        # v5 U2: removing the whole checked queue used to happen with
        # no confirmation at all (a single misclick wiped hundreds of
        # files). Ask once, and spell out that uploading items are
        # cancelled too.
        checked = [x for x in self.local_files if x.checked]
        if not checked:
            return
        uploading = [x for x in checked if x.status == "uploading"]
        if uploading:
            msg = (f"确定移除已勾选的 {len(checked)} 个队列项吗？\n"
                   f"其中 {len(uploading)} 个正在上传，移除将取消它们的传输。")
        else:
            msg = f"确定移除已勾选的 {len(checked)} 个队列项吗？"
        if not messagebox.askyesno("确认移除", msg, parent=self.root):
            return
        # v7 A-9 (R9): cancel, then remove the engine task.
        for item in checked:
            for tid in item.task_ids:
                self._remove_engine_task(tid)
        self.local_files = [x for x in self.local_files if not x.checked]
        self._rebuild_queue_table()
        self._update_summary()
        self._save_config_debounced()  # v5 M2: persist the queue

    def retry_specific_local_file(self, item_id: str):
        item = self._find_local(item_id)
        # v5 P1-4: a finished file can be re-sent (same as Qt).
        if not item or item.status not in ("failed", "canceled", "attention", "done"):
            return
        if item.status == "attention":
            # v6 P2-1: the confirm text depends on WHY it needs
            # attention — a missing remote file is a different story
            # from a size mismatch.
            error = item.error or ""
            if "不存在" in error or "缺失" in error or "not found" in error.lower():
                prompt = ("远程没有这个文件（上传后校验时没找到）。\n"
                          "继续将重新上传一次。")
            elif "大小" in error or "不完整" in error or "校验" in error \
                    or "size" in error.lower():
                prompt = ("远程文件大小与本地不一致（可能没传完）。\n"
                          "继续将重新上传并覆盖远程文件。")
            else:
                prompt = ("该文件上传后校验未通过。继续将再次上传。")
            if not messagebox.askyesno("确认重试", prompt):
                return
        item.status = "pending"; item.error = ""; item.transferred = 0; item.checked = True
        self._refresh_queue_row(item)
        self._save_config_debounced()  # v5 M2: persist the queue

    def retry_failed_local_files(self):
        # v5 M6: one click retries every failed task via the engine.
        retried = 0
        try:
            retried = int(self.engine.retry_all_failed() or 0)
        except Exception as exc:
            debug_log(f"全部重试失败: {exc!r}")
        if retried > 0:
            # The engine re-queued the failed tasks (same task
            # objects); show their rows as pending again.
            for item in self.local_files:
                if item.status == "failed":
                    item.status = "pending"; item.error = ""; item.checked = True
                    self._refresh_queue_row(item)
            self._notify(f"已重试 {retried} 个失败任务")
        else:
            # Core without retry_all_failed, or nothing left in the
            # engine (tasks pruned): mark failed rows pending so the
            # user can press 发送 to re-send them.
            count = 0
            for item in self.local_files:
                if item.status == "failed":
                    item.status = "pending"; item.error = ""; item.checked = True
                    self._refresh_queue_row(item)
                    count += 1
            if count:
                self._notify(f"已将 {count} 个失败项标为待发送，点“发送”重新传输")
        self._update_summary()
        self._save_config_debounced()  # v5 M2: persist the queue

    # -- pause / resume (v4) ---------------------------------------------
    def _pause_local_item(self, item_id: str):
        item = self._find_local(item_id)
        if not item:
            return
        paused_any = False
        for tid in list(item.task_ids):
            try:
                if self.engine.pause_task(tid):
                    paused_any = True
            except Exception as exc:
                debug_log(f"暂停任务失败 {tid}: {exc!r}")
        if paused_any:
            # The engine keeps task.transferred as the resume offset;
            # the row keeps showing it (see _refresh_queue_row).
            item.status = "paused"
            self._refresh_queue_row(item)
            self._notify(f"已暂停：{self._queue_display_name(item)}")
            self._update_summary()
            self._save_config_debounced()  # v5 M2: persist the queue
            self._check_paused_temp_expiry(item)  # v8 S1

    def _resume_local_item(self, item_id: str):
        item = self._find_local(item_id)
        if not item:
            return
        # v8 S1: the phone-side temp is about to expire — resuming
        # may restart from zero; ask first instead of silently
        # re-uploading the whole file.
        if getattr(item, "temp_expiring", False):
            remaining = getattr(item, "temp_remaining_seconds", 0.0) or 0.0
            hours = max(0.0, remaining) / 3600.0
            when = f"约 {hours:.1f} 小时后" if hours < 48 else \
                f"约 {hours / 24:.1f} 天后"
            if not messagebox.askyesno(
                    "断点将失效",
                    f"“{self._queue_display_name(item)}”在手机上的临时文件"
                    f"{when}过期，继续后可能从头重新上传。\n\n"
                    f"还要继续吗？",
                    parent=self.root):
                return
            setattr(item, "temp_expiring", False)
        resumed_any = False
        for tid in list(item.task_ids):
            try:
                if self.engine.resume_task(tid):
                    resumed_any = True
            except Exception as exc:
                debug_log(f"继续任务失败 {tid}: {exc!r}")
        if resumed_any:
            # Resume reuses the same task (no re-enqueue, no duplicate).
            # v7 D-P2-10: aligned with Qt — resume does NOT check the row.
            item.status = "pending"
            self._refresh_queue_row(item)
            self._notify(f"已继续：{self._queue_display_name(item)}")
            self._update_summary()
            self._save_config_debounced()  # v5 M2: persist the queue
        else:
            # The pause may still be aborting the transfer in the
            # worker thread (task.paused but not yet "已暂停"); the
            # engine only accepts a resume once the abort lands.
            tasks = self.engine.tasks or {}
            aborting = any(
                getattr(tasks.get(tid), "paused", False)
                for tid in item.task_ids if tasks.get(tid) is not None)
            if aborting:
                self._notify("任务正在暂停，稍等片刻再点“继续”。")

    def _check_paused_temp_expiry(self, item: LocalFileItem):
        """v8 S1: a paused task whose phone-side temp file is about
        to expire (under 1 day left) gets "断点将失效" on its row.
        The check needs FTP I/O, so it runs in a worker thread; the
        row is only marked when a real mtime comes back (None =
        unknown, never a false alarm)."""
        if item.status != "paused" or not item.task_ids:
            return
        if getattr(item, "temp_expiring", False):
            return  # already flagged
        tasks = self.engine.tasks or {}

        def _run():
            try:
                for tid in list(item.task_ids):
                    task = tasks.get(tid)
                    if task is None or int(getattr(task, "transferred", 0) or 0) <= 0:
                        continue
                    conn = self._conn_for(task.device_id)
                    if conn is None:
                        continue
                    rel = getattr(task, "remote_rel_path", "") or ""
                    parent = "/".join(rel.split("/")[:-1])
                    temp_name = FTPConnection.temp_name_for(
                        task.device_id, rel, Path(task.local_path), task.task_id)
                    mtime = conn.remote_mtime(
                        f"{parent}/{temp_name}" if parent else temp_name)
                    if mtime is None:
                        continue
                    remaining = (float(mtime) + self._temp_expiry_seconds()
                                 - time.time())
                    if remaining < 24 * 3600:
                        self.dispatcher.post(
                            lambda it=item, r=remaining:
                            self._mark_temp_expiring(it, r))
                        return
            except Exception as exc:
                debug_log(f"检查断点过期失败: {exc!r}")

        threading.Thread(target=_run, daemon=True).start()

    def _mark_temp_expiring(self, item: LocalFileItem, remaining_seconds: float):
        """v8 S1 (UI thread): flag the row; the remaining time is
        shown when the user tries to resume."""
        if item.status != "paused":
            return
        setattr(item, "temp_expiring", True)
        setattr(item, "temp_remaining_seconds", float(remaining_seconds))
        self._refresh_queue_row(item)

    def _temp_expiry_seconds(self) -> int:
        """Temp-file lifetime in seconds (v6 M1 setting)."""
        return self._temp_max_age_days() * 86400

    def _sync_paused_rows(self):
        """Reflect engine pause state in queue rows (pause_all path)."""
        tasks = self.engine.tasks or {}
        for item in self.local_files:
            paused = any(
                getattr(tasks.get(tid), "paused", False)
                for tid in item.task_ids if tasks.get(tid) is not None)
            if paused and item.status in ("pending", "uploading"):
                item.status = "paused"
                self._refresh_queue_row(item)
                self._check_paused_temp_expiry(item)  # v8 S1

    def _pause_all_tasks(self):
        try:
            self.engine.pause_all()
        except Exception as exc:
            debug_log(f"全部暂停失败: {exc!r}")
            messagebox.showerror("全部暂停失败", str(exc), parent=self.root)
            return
        self._sync_paused_rows()
        self._notify("已全部暂停")
        self._update_summary()
        self._save_config_debounced()  # v5 M2: persist the queue

    def _resume_all_tasks(self):
        try:
            self.engine.resume_all()
        except Exception as exc:
            debug_log(f"全部继续失败: {exc!r}")
            messagebox.showerror("全部继续失败", str(exc), parent=self.root)
            return
        for item in self.local_files:
            if item.status == "paused":
                # v7 D-P2-10: aligned with Qt — resume does NOT check the row.
                item.status = "pending"
                self._refresh_queue_row(item)
        self._notify("已全部继续")
        self._update_summary()
        self._save_config_debounced()  # v5 M2: persist the queue

    def clear_queue(self):
        if not messagebox.askyesno("清空队列", "确定要清空所有传输队列吗？正在传输的项目也会被取消。"):
            return
        for item in self.local_files:
            for tid in item.task_ids:
                # v7 A-9 (R9): cancel, then remove the engine task.
                self._remove_engine_task(tid)
        self.local_files.clear()
        self._rebuild_queue_table()
        self._update_summary()
        self._save_config_debounced()  # v5 M2: persist the queue

    def selected_local_items(self) -> List[LocalFileItem]:
        # v5 P1-4: done rows can be re-sent (same as Qt).
        return [x for x in self.local_files
                if x.checked and x.status in ("pending", "failed", "canceled", "done")]

    # -- batch totals (status bar) ----------------------------------------------
    def _batch_add(self, count: int, total_bytes: int):
        if self._batch["total"] == 0 or self._batch["done"] >= self._batch["total"]:
            self._batch = {"total": 0, "done": 0, "total_bytes": 0,
                           "finished_bytes": 0, "active": {}, "failed": 0}
        self._batch["total"] += count
        self._batch["total_bytes"] += max(0, int(total_bytes))
        self._update_total_progress()

    def _update_total_progress(self):
        batch = self._batch
        active = batch["active"]
        done_bytes = batch["finished_bytes"] + sum(
            a.get("transferred", 0) for a in active.values())
        total_bytes = batch["total_bytes"]
        speed = sum(a.get("speed", 0.0) for a in active.values())
        eta = format_eta((total_bytes - done_bytes) / speed
                         if speed > 0 and total_bytes > done_bytes else 0)
        if batch["total"]:
            self.total_var.set(
                f"总计 {batch['done']}/{batch['total']} 个任务 · "
                f"{format_size(done_bytes)}/{format_size(total_bytes)} · "
                f"{format_speed(speed)} · 剩余{eta}")
            percent = (done_bytes / total_bytes * 100.0) if total_bytes > 0 else 0.0
            self.total_progress["value"] = max(0, min(100, int(percent)))
        else:
            self.total_var.set("总计 0 个任务")
            self.total_progress["value"] = 0

    # -- transfer callbacks (run on Tk main thread via dispatcher) --------------
    def upload_from_queue(self):
        # v8 U-P1-2: re-entry guard — a double-click on "发送" must
        # not enqueue the same items twice (same root cause as the
        # Qt double-click duplicate in the v8 UI audit).
        if self._upload_guard:
            return
        self._upload_guard = True
        try:
            self._upload_from_queue_inner()
        finally:
            self._upload_guard = False

    def _upload_from_queue_inner(self):
        devices = self.selected_devices()
        if not devices:
            messagebox.showwarning("没有选择设备", "请先勾选至少一个目标设备。")
            return
        items = self.selected_local_items()
        # v8 M10: rows imported from a manifest whose local file is
        # missing are status "attention" — never send them (and never
        # let a vanished local file slip through as a bare path).
        skipped = [i for i in items
                   if i.status == "attention" or not Path(i.path).is_file()]
        if skipped:
            items = [i for i in items if i not in skipped]
            self._notify(f"已跳过 {len(skipped)} 个待注意项（本地文件不存在），"
                         f"其余 {len(items)} 个照常发送")
        if not items:
            messagebox.showwarning("没有选择文件", "请勾选待发送队列中的文件。")
            return
        # No "online" gate here: the cached status string can be stale
        # (a device may have come online since the last probe). Enqueue
        # and let the engine report the real failure per device.
        # v7 B-M10: upload side — compare the phone's free space once
        # (v6 S1 probe, cached from the last listing of the ACTIVE
        # device). When it is unknown, warn "未知" and do not block;
        # when it is known and too small, block and say how much is
        # missing. No synchronous FTP probe here — that would block
        # the GUI thread.
        total_bytes = sum(int(i.size or 0) for i in items)
        for device in devices:
            free = self._free_space_bytes if device.id == self.active_device_id else None
            if free is None:
                self._notify(f"{device.display_name} 剩余空间未知，未做空间检查")
            elif total_bytes > free:
                messagebox.showerror(
                    "手机空间不足",
                    f"{device.display_name} 剩余空间 {format_size(free)}，"
                    f"本次上传需要 {format_size(total_bytes)}，"
                    f"还缺 {format_size(total_bytes - free)}。",
                    parent=self.root)
                return
        total = self.engine.enqueue_uploads(items, devices)
        # v7 A-10 (U-P0-1): enqueue_uploads creates NEW tasks, so a
        # per-task override set before sending is lost unless it is
        # re-applied to the new task ids (same loop Qt uses).
        for item in items:
            override = self._item_conflict_override(item)
            if not override:
                continue
            for tid in item.task_ids:
                try:
                    self.engine.set_task_conflict_policy(tid, override)
                except Exception as exc:
                    debug_log(f"发送时重应用冲突策略失败 {tid}: {exc!r}")
        self._batch_add(total, total_bytes * len(devices))
        for item in items:
            self._refresh_queue_row(item)
        self._notify(f"已加入 {total} 个上传任务（每个任务仅提交一次）")
        self._update_summary()

    def _on_task_started(self, task: TransferTask):
        self.transfer_var.set(f"开始 {task.device_name} · {Path(task.local_path).name}")
        self.progress["value"] = 0
        self._batch["active"][task.task_id] = {
            "size": task.size, "transferred": 0, "speed": 0.0}
        self._update_total_progress()

    def _on_task_progress(self, task: TransferTask, done: int, total: int, speed: float):
        # v3 engine signature: (task, done_bytes, total_bytes, speed).
        # Percent / ETA are derived here from done/total — never re-read
        # mutable task.transferred (Qt does the same).
        transferred = max(0, int(done))
        total_bytes = int(total) if total else task.size
        percent = format_percent(transferred, total_bytes)
        self.progress["value"] = int(percent)
        eta = format_eta((total_bytes - transferred) / speed
                         if speed > 0 and total_bytes > 0 else 0)
        direction = "⬆" if task.direction == "upload" else "⬇"
        self.transfer_var.set(
            f"{direction} {task.device_name} · {Path(task.local_path).name} · {percent:.0f}% · "
            f"{format_size(transferred)}/{format_size(total_bytes)} · "
            f"{format_speed(speed)} · 剩余{eta}")
        entry = self._batch["active"].get(task.task_id)
        if entry is not None:
            entry["transferred"] = transferred
            entry["speed"] = speed
        self._update_total_progress()
        if task.local_file_id:
            item = self._find_local(task.local_file_id)
            if item:
                item.transferred = transferred
                # v6 S6: live per-task speed for the queue column.
                self._item_speed[item.id] = float(speed)
                # v5 U1/P1-8: a progress tick racing a pause must not
                # flip the row back to "uploading" after the pause.
                item.status = "paused" if getattr(task, "paused", False) \
                    else "uploading"
                self._refresh_queue_row(item)

    def _on_task_finished(self, task: TransferTask):
        # v5 U1 (copied from Qt): the engine emits finished for a
        # paused task — either it was paused between dequeue and start
        # (never started, no active count to drop) or its running
        # transfer was aborted for the pause (started, so drop one
        # active). Either way the task is still alive and resumable:
        # no done count, no history-style aggregation, no remote
        # refresh.
        if getattr(task, "paused", False) or task.status == "已暂停":
            self._batch["active"].pop(task.task_id, None)
            self._update_total_progress()
            if task.local_file_id:
                item = self._find_local(task.local_file_id)
                if item:
                    item.device_results[task.device_id] = "已暂停"
                    item.status = "paused"
                    self._refresh_queue_row(item)
                    self._check_paused_temp_expiry(item)  # v8 S1
            self.status_var.set(
                f"已暂停：{task.device_name} · {Path(task.local_path).name}")
            self._update_summary()
            self._save_config_debounced()  # v5 M2: persist the queue
            return
        verified = bool(getattr(task, "verified", False))
        skipped = bool(getattr(task, "skipped", False))
        status_text = "已跳过" if skipped else {"完成": "完成", "已取消": "已取消",
                       "待确认": "待确认"}.get(task.status, "失败")
        if task.status == "完成" and verified:
            status_text = "完成（已校验）"  # v5 S1
        short = compact_error(Exception(task.error)) if task.error else ""
        hint_suffix = ""
        if task.error:
            category, hint = self._classify_failure(task.error)  # v5 S6
            if hint:
                hint_suffix = f"（{category}：{hint}）" if category else f"（{hint}）"
        self.status_var.set(
            f"{status_text}：{task.device_name} · {Path(task.local_path).name}"
            + (f" · {short}" if short else "")
            + hint_suffix)
        entry = self._batch["active"].pop(task.task_id, None)
        if entry is not None and task.status == "完成" and not skipped:
            self._batch["finished_bytes"] += task.size
        self._batch["done"] += 1
        if task.status not in ("完成", "已取消") and not skipped:
            self._batch["failed"] += 1
        self._update_total_progress()
        self._maybe_notify_batch_complete()  # v6 M10
        if task.local_file_id:
            item = self._find_local(task.local_file_id)
            if item:
                item.device_results[task.device_id] = "已跳过" if skipped else task.status
                if verified:
                    item.verified = True
                pending = [self.engine.tasks.get(tid) for tid in item.task_ids]
                if any(t is not None and t.status == "已暂停" for t in pending):
                    # One leg is paused and can still resume; the item
                    # stays paused until every leg reaches a terminal
                    # state (a later finish re-runs this aggregation).
                    item.status = "paused"
                elif all(t is None or t.status not in ("等待", "传输中", "重试中", "已暂停")
                         for t in pending):
                    statuses = set(item.device_results.values())
                    if statuses and all(s in ("完成", "已跳过") for s in statuses):
                        item.status = "skipped" if all(s == "已跳过" for s in statuses) else "done"
                        # v6 P2-2: a skip is only "未改动" when the
                        # content was actually compared. When any leg
                        # says "无法判断" (SIZE/MDTM unsupported), the
                        # row must say so instead of claiming no change.
                        item.skip_unverified = any(
                            getattr(t, "skip_reason", "") == "无法判断"
                            for t in pending if t is not None)
                    elif any(s == "待确认" for s in statuses):
                        item.status = "attention"
                        item.error = "；".join(t.error for tid in item.task_ids
                                              if (t := self.engine.tasks.get(tid)) and t.error)
                    elif statuses and all(s in ("失败", "已取消") for s in statuses):
                        item.status = "failed"
                        item.error = "；".join(t.error for tid in item.task_ids
                                              if (t := self.engine.tasks.get(tid)) and t.error)
                    else:
                        item.status = "failed"
                        item.error = "部分设备传输失败"
                    item.checked = False
                self._refresh_queue_row(item)
        if task.local_file_id:
            self._item_speed.pop(task.local_file_id, None)  # v6 S6
        self._update_summary()
        self._save_config_debounced()  # v5 M2: persist the queue
        if task.direction == "upload" and task.device_id == self.active_device_id:
            if self._remote_refresh_after is None:
                self._remote_refresh_after = self._schedule_after(800, self._debounced_remote_refresh)

    def _maybe_notify_batch_complete(self):
        """v6 M10: when the current batch is fully done, say so (toast
        + optional bell). Tk has no system tray — the in-app notice is
        the notification; nothing is faked."""
        batch = self._batch
        if batch["total"] <= 0 or batch["done"] < batch["total"]:
            return
        if batch["active"]:
            return  # a straggler is still running; not complete yet
        if batch.get("notified"):
            return  # a late finish from the same batch must not re-notify
        batch["notified"] = True
        failed = batch.get("failed", 0)
        done = batch["done"] - failed
        text = f"传输完成：{done}/{batch['total']} 个任务成功"
        if failed:
            text += f"，{failed} 个失败"
        self._notify(text)
        # v8 S5: completion sound (settings["completion_sound"],
        # default False). _completion_bell is the legacy alias kept
        # for configs written by older versions.
        if self._completion_sound:
            try:
                self.root.bell()
            except tk.TclError:
                pass

    def _debounced_remote_refresh(self):
        self._remote_refresh_after = None
        self.refresh_active_device()

    # -- dialogs ------------------------------------------------------------------
    def _close_dialog(self, dialog, attr: str):
        try:
            dialog.grab_release()
        except tk.TclError:
            pass
        setattr(self, attr, None)
        try:
            dialog.destroy()
        except tk.TclError:
            pass

    def _device_dialog(self, device: Optional[Device]):
        if self._device_dialog_win is not None and self._device_dialog_win.winfo_exists():
            self._device_dialog_win.lift()
            self._device_dialog_win.focus_set()
            return
        dialog = tk.Toplevel(self.root)
        self._device_dialog_win = dialog
        dialog.title("编辑设备" if device else "添加设备")
        dialog.geometry("500x680")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.focus_set()
        dialog.protocol("WM_DELETE_WINDOW",
                        lambda: self._close_dialog(dialog, "_device_dialog_win"))
        frame = ttk.Frame(dialog, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="设备名称（可选，留空自动识别）").pack(anchor=tk.W)
        name_var = tk.StringVar(value=device.name if device else "")
        ttk.Entry(frame, textvariable=name_var).pack(fill=tk.X, pady=(0, 10))
        ttk.Label(frame, text="IP 前缀").pack(anchor=tk.W)
        prefix_combo = ttk.Combobox(frame, values=self.config_manager.current_prefix_presets)
        prefix_combo.set(device.prefix if device else self.config_manager.current_prefix_presets[0])
        prefix_combo.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(frame, text="IP 最后一段").pack(anchor=tk.W)
        suffix_var = tk.StringVar(value=device.host_suffix if device else "")
        ttk.Entry(frame, textvariable=suffix_var).pack(fill=tk.X, pady=(0, 10))
        ttk.Label(frame, text="端口").pack(anchor=tk.W)
        port_var = tk.StringVar(value=str(device.port if device else 2121))
        ttk.Entry(frame, textvariable=port_var).pack(fill=tk.X, pady=(0, 10))
        # v8 M6: the configured IP changed since the device was last
        # seen online — offer one click to switch back to the last
        # online IP.
        last_ip = (getattr(device, "last_seen_ip", "") or "") if device else ""
        if device and last_ip and last_ip != device.host:
            ttk.Label(frame, text=f"上次在线 IP 是 {last_ip}，与当前配置不同。",
                      style="CardTitle.TLabel", wraplength=440,
                      justify=tk.LEFT).pack(anchor=tk.W, pady=(0, 4))

            def _use_last_ip():
                parts = last_ip.rsplit(".", 1)
                if len(parts) == 2 and parts[1].isdigit():
                    prefix_combo.set(parts[0] + ".")
                    suffix_var.set(parts[1])

            ttk.Button(frame, text="用上次在线 IP 更新",
                       command=_use_last_ip).pack(anchor=tk.W, pady=(0, 10))
        # v8 M7: probe the ports for the IP as typed — try 2121
        # then 21, use the one that answers "220".
        probe_status_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=probe_status_var,
                  style="CardTitle.TLabel", wraplength=440,
                  justify=tk.LEFT).pack(anchor=tk.W, pady=(0, 4))

        def _probe_ports():
            host = prefix_combo.get().strip() + suffix_var.get().strip()
            if not host or not suffix_var.get().strip().isdigit():
                probe_status_var.set("请先填好 IP 前缀和最后一段。")
                return
            probe_status_var.set("正在探测端口 2121、21……")

            def _probe_ports_done(results):
                ok = [port for port, (good, _msg) in results if good]
                if ok:
                    port_var.set(str(ok[0]))
                    probe_status_var.set(f"端口 {ok[0]} 通（220），已填入。")
                else:
                    detail = "；".join(
                        f"{port}: {msg}" for port, (_good, msg) in results)
                    probe_status_var.set(f"两个端口都不通：{detail}")

            def _run():
                results = self._probe_ftp_ports(host)
                self.dispatcher.post(lambda rs=results: _probe_ports_done(rs))

            threading.Thread(target=_run, daemon=True).start()

        ttk.Button(frame, text="探测端口", command=_probe_ports).pack(
            anchor=tk.W, pady=(0, 10))
        # v5 M1: FTP account login. Username/password are optional —
        # empty means anonymous (the old behaviour). The password is
        # masked and is never written to any log.
        ttk.Label(frame, text="FTP 用户名（可选，留空为匿名登录）").pack(anchor=tk.W)
        username_var = tk.StringVar(
            value=device.username if device else "")
        ttk.Entry(frame, textvariable=username_var).pack(fill=tk.X, pady=(0, 10))
        ttk.Label(frame, text="FTP 密码（可选，留空为匿名登录）").pack(anchor=tk.W)
        password_var = tk.StringVar(
            value=device.password if device else "")
        ttk.Entry(frame, textvariable=password_var, show="*").pack(fill=tk.X, pady=(0, 4))
        ttk.Label(frame, text="密码只保存在本机 devices.json 里，不会出现在日志中。",
                  style="CardTitle.TLabel", wraplength=440,
                  justify=tk.LEFT).pack(anchor=tk.W, pady=(0, 10))
        enabled_var = tk.BooleanVar(value=device.enabled if device else True)
        ttk.Checkbutton(frame, text="启用此设备", variable=enabled_var).pack(anchor=tk.W, pady=(5, 10))
        # v6 S3: group / pin / note.
        ttk.Label(frame, text="分组（可选，如“家里”“办公室”，置顶设备排在前面）").pack(anchor=tk.W)
        group_var = tk.StringVar(
            value=device.group if device else "")
        ttk.Entry(frame, textvariable=group_var).pack(fill=tk.X, pady=(0, 10))
        ttk.Label(frame, text="备注（可选，显示在地址后面）").pack(anchor=tk.W)
        note_var = tk.StringVar(
            value=device.note if device else "")
        ttk.Entry(frame, textvariable=note_var).pack(fill=tk.X, pady=(0, 10))
        pinned_var = tk.BooleanVar(
            value=device.pinned if device else False)
        ttk.Checkbutton(frame, text="置顶此设备", variable=pinned_var).pack(anchor=tk.W, pady=(0, 4))
        # v7 C-S2: per-device speed limit (0 = follow the global limit).
        ttk.Label(frame, text="限速（KB/s，0 = 跟随全局限速）").pack(anchor=tk.W, pady=(8, 0))
        speed_var = tk.StringVar(
            value=str(getattr(device, "speed_limit_kbps", 0) or 0) if device else "0")
        ttk.Entry(frame, textvariable=speed_var).pack(fill=tk.X, pady=(0, 10))

        def save():
            prefix, suffix = prefix_combo.get().strip(), suffix_var.get().strip()
            if not prefix:
                messagebox.showwarning("输入错误", "IP 前缀不能为空。", parent=dialog)
                return
            # v6 P1-6 / P2-5: same prefix-format check as Qt
            # (1–3 numeric octets + trailing dot).
            if not is_valid_ip_prefix(prefix):
                messagebox.showwarning(
                    "输入错误", "IP 前缀格式不对，应为 1–3 段数字加末尾的点，"
                    "例如 192.168.1. 或 192.168.。", parent=dialog)
                return
            # v6 P1-6: 0 is not a usable host address (network address).
            if not suffix.isdigit() or not (1 <= int(suffix) <= 255):
                messagebox.showwarning("输入错误", "IP 最后一段必须是 1–255 的数字。", parent=dialog)
                return
            # v7 C-S2: per-device speed limit (0 = follow global).
            try:
                device_limit = int(speed_var.get().strip() or "0")
                if device_limit < 0:
                    raise ValueError
            except ValueError:
                messagebox.showwarning("输入错误", "限速必须是 0 或更大的整数（KB/s）。",
                                       parent=dialog)
                return
            try:
                port = int(port_var.get().strip())
                if not (1 <= port <= 65535):
                    raise ValueError
            except ValueError:
                messagebox.showwarning("输入错误", "端口必须是 1–65535 的整数。", parent=dialog)
                return
            if prefix not in self.config_manager.current_prefix_presets:
                self.config_manager.current_prefix_presets.append(prefix)
            is_new = device is None
            target = device
            # v6 P1-6: Device(...) validates its own fields (e.g. a
            # letter prefix without a trailing dot); surface that as a
            # warning inside the dialog instead of crashing.
            try:
                if target:
                    target.name = name_var.get().strip()
                    target.prefix = prefix
                    target.host_suffix = suffix
                    target.port = port
                    target.enabled = enabled_var.get()
                    target.username = username_var.get().strip()
                    target.password = password_var.get()
                    target.group = group_var.get().strip()
                    target.note = note_var.get().strip()
                    target.pinned = bool(pinned_var.get())
                    # v7 C-S2: Device.speed_limit_kbps is a v7 core
                    # field; setattr works even before the core lands
                    # it (plain dataclass), and ConfigManager.save()
                    # persists it once the core adds it to the dict.
                    setattr(target, "speed_limit_kbps", device_limit)
                else:
                    target = Device(
                        id="device_" + uuid.uuid4().hex[:10], host_suffix=suffix,
                        name=name_var.get().strip(), prefix=prefix, port=port,
                        enabled=enabled_var.get())
                    target.username = username_var.get().strip()
                    target.password = password_var.get()
                    target.group = group_var.get().strip()
                    target.note = note_var.get().strip()
                    target.pinned = bool(pinned_var.get())
                    setattr(target, "speed_limit_kbps", device_limit)
                    self.devices.append(target)
            except (TypeError, ValueError) as exc:
                messagebox.showwarning("输入错误", f"设备信息无效：{exc}", parent=dialog)
                return
            # v7 B-M9: a password was filled in — the "需补密码"
            # marker (from an import) has served its purpose.
            if target.password and "需补密码" in (target.note or ""):
                target.note = target.note.replace("需补密码", "").strip("；").strip()
            self._save_config_now()
            self.connections.update_devices(self.devices)
            self._close_dialog(dialog, "_device_dialog_win")
            if is_new:
                self._rebuild_device_rows()
            else:
                self._refresh_device_row(target)
            # Probe only this device — not a full rescan.
            self._probe_single_device(target)

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(btns, text="取消",
                   command=lambda: self._close_dialog(dialog, "_device_dialog_win")).pack(side=tk.RIGHT)
        ttk.Button(btns, text="保存", style="Accent.TButton", command=save).pack(side=tk.RIGHT, padx=8)

    # -- device import / export (v7 B-M9) ------------------------------------
    def _device_export_dict(self, device: Device) -> dict:
        """One device as an export dict. The password is ALWAYS blank
        — exports never carry credentials (the user re-enters them
        after import)."""
        return {
            "name": device.name, "prefix": device.prefix,
            "host_suffix": device.host_suffix, "port": device.port,
            "enabled": device.enabled, "username": device.username,
            "password": "",
            "last_remote_dir": device.last_remote_dir,
            "group": device.group, "pinned": device.pinned,
            "note": device.note,
        }

    def _export_devices(self):
        """v7 B-M9: export devices.json (passwords blanked)."""
        if not self.devices:
            messagebox.showinfo("导出设备", "没有设备可导出。", parent=self.root)
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, defaultextension=".json",
            filetypes=[("JSON 文件", "*.json")],
            initialfile=f"devices_export_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
        if not path:
            return
        data = {
            "version": 1,
            "exported_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "devices": [self._device_export_dict(d) for d in self.devices],
        }
        try:
            atomic_write_json(Path(path), data)
        except Exception as exc:
            messagebox.showerror("导出失败", f"导出设备失败：{exc}", parent=self.root)
            return
        messagebox.showinfo(
            "导出完成",
            f"已导出 {len(self.devices)} 台设备到：\n{path}\n\n"
            "密码不导出，需重填——导入后请为每台设备补密码。",
            parent=self.root)

    def _import_devices(self):
        """v7 B-M9: import a devices.json exported by this app.
        Validates the format, dedupes by host+port, and marks
        password-less devices "需补密码" in their note."""
        path = filedialog.askopenfilename(
            parent=self.root, title="选择要导入的设备文件",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as exc:
            messagebox.showerror("导入失败", f"文件读不出来：{exc}", parent=self.root)
            return
        entries = raw.get("devices") if isinstance(raw, dict) else raw
        if not isinstance(entries, list):
            messagebox.showerror("导入失败", "文件格式不对：应为设备列表 JSON，"
                                 "顶层是 {\"devices\": [...]}。",
                                 parent=self.root)
            return
        added, skipped, failed = 0, 0, 0
        need_password = []
        seen = {(d.host, d.port) for d in self.devices}
        for entry in entries:
            if not isinstance(entry, dict):
                failed += 1
                continue
            prefix = str(entry.get("prefix") or "").strip()
            suffix = str(entry.get("host_suffix") or "").strip()
            if not is_valid_ip_prefix(prefix) \
                    or not suffix.isdigit() or not (1 <= int(suffix) <= 255):
                failed += 1
                continue
            try:
                port = int(entry.get("port") or 2121)
                if not (1 <= port <= 65535):
                    raise ValueError
            except (TypeError, ValueError):
                failed += 1
                continue
            host = prefix + suffix
            if (host, port) in seen:
                skipped += 1
                continue
            password = str(entry.get("password") or "")
            note = str(entry.get("note") or "").strip()
            if not password and "需补密码" not in note:
                note = (note + "；" if note else "") + "需补密码"
            try:
                device = Device(
                    id="device_" + uuid.uuid4().hex[:10], host_suffix=suffix,
                    name=str(entry.get("name") or ""), prefix=prefix,
                    port=port, enabled=bool(entry.get("enabled", True)))
                device.username = str(entry.get("username") or "")
                device.password = password
                device.last_remote_dir = str(entry.get("last_remote_dir") or "")
                device.group = str(entry.get("group") or "")
                device.pinned = bool(entry.get("pinned", False))
                device.note = note
            except (TypeError, ValueError):
                failed += 1
                continue
            self.devices.append(device)
            seen.add((host, port))
            added += 1
            if not password:
                need_password.append(device.display_name)
        if added:
            self.connections.update_devices(self.devices)
            self._rebuild_device_rows()
            self._save_config_now()
        summary = (f"导入完成：新增 {added} 台，跳过 {skipped} 台（已存在），"
                   f"失败 {failed} 台。")
        if need_password:
            summary += ("\n\n以下设备没有密码，需补密码后才能登录：\n"
                        + "\n".join(f"· {name}" for name in need_password))
        messagebox.showinfo("导入设备", summary, parent=self.root)

    # -- queue manifest export / import (v8 M10) ---------------------------
    # Same JSON format as Qt: {"version": 1, "kind": "winftpx-queue",
    # "exported_at": ..., "tasks": [{"direction": "upload",
    # "local_path", "remote_rel_path", "remote_dir", "device_host",
    # "device_port", "conflict_policy"}]}. No passwords anywhere.
    def _export_queue_manifest(self):
        """Export the pending queue (one entry per item x device)."""
        tasks = self.engine.tasks or {}
        entries: List[dict] = []
        skipped = 0
        seen_keys = set()
        for item in self.local_files:
            if item.status not in ("pending", "failed", "paused"):
                skipped += 1
                continue
            if not Path(item.path).is_file():
                skipped += 1
                continue
            device_ids = []
            for tid in item.task_ids:
                task = tasks.get(tid)
                if task is not None and getattr(task, "device_id", ""):
                    device_ids.append(task.device_id)
            if not device_ids:
                # Never sent yet — no device to record.
                skipped += 1
                continue
            for device_id in sorted(set(device_ids)):
                device = next((d for d in self.devices if d.id == device_id), None)
                if device is None:
                    skipped += 1
                    continue
                key = (normalise_path_key(item.path), device.host, device.port)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                rel = (getattr(item, "remote_rel_path", "") or Path(item.path).name)
                remote_dir = "/".join(rel.split("/")[:-1])
                entries.append({
                    "direction": "upload",
                    "local_path": item.path,
                    "remote_rel_path": rel,
                    "remote_dir": remote_dir,
                    "device_host": device.host,
                    "device_port": device.port,
                    "conflict_policy": self._item_conflict_override(item),
                })
        # v8 M10 (integration): downloads are engine tasks, not queue
        # rows — without this loop a manifest exported here silently
        # drops every pending download, and Qt cannot round-trip them.
        for task in (self.engine.tasks or {}).values():
            if getattr(task, "direction", "") != "download":
                continue
            if getattr(task, "status", "") not in (
                    "等待", "传输中", "重试中", "已暂停"):
                continue
            device = next((d for d in self.devices
                           if d.id == task.device_id), None)
            if device is None:
                skipped += 1
                continue
            key = ("download", normalise_path_key(task.local_path),
                   device.host, device.port)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            rel = str(task.remote_path or "")
            if rel.startswith(REMOTE_ROOT):
                rel = rel[len(REMOTE_ROOT):]
            entries.append({
                "direction": "download",
                "local_path": task.local_path,
                "remote_rel_path": rel,
                "remote_dir": "/".join(rel.split("/")[:-1]),
                "device_host": device.host,
                "device_port": device.port,
                "conflict_policy": getattr(
                    task, "conflict_policy_override", "") or "",
                "is_dir": bool(getattr(task, "is_dir", False)),
                "size": int(getattr(task, "size", 0) or 0),
            })
        if not entries:
            messagebox.showinfo("导出清单", "没有可导出的待传任务"
                                "（只导出待发送/失败/已暂停且有目标设备的任务）。",
                                parent=self.root)
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, defaultextension=".json",
            filetypes=[("JSON 文件", "*.json")],
            initialfile=f"queue_manifest_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
        if not path:
            return
        data = {"version": 1, "kind": "winftpx-queue",
                "exported_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "tasks": entries}
        try:
            atomic_write_json(Path(path), data)
        except Exception as exc:
            messagebox.showerror("导出失败", f"导出清单失败：{exc}", parent=self.root)
            return
        extra = f"\n另有 {skipped} 个任务因无目标设备/本地文件不存在未导出。" if skipped else ""
        messagebox.showinfo("导出完成",
                            f"已导出 {len(entries)} 个待传任务到：\n{path}{extra}",
                            parent=self.root)

    def _import_queue_manifest(self):
        """Import a queue manifest exported by this app (or Qt)."""
        path = filedialog.askopenfilename(
            parent=self.root, title="选择要导入的待传清单",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as exc:
            messagebox.showerror("导入失败", f"文件读不出来：{exc}", parent=self.root)
            return
        # v8 M10 (integration): accept the canonical format with or
        # without "kind" — Qt's first v8 export omitted it, and the
        # two UIs must read each other's files. A *different* kind is
        # still rejected, as is a wrong version.
        if (not isinstance(raw, dict)
                or raw.get("kind") not in (None, "winftpx-queue")
                or raw.get("version") != 1
                or not isinstance(raw.get("tasks"), list)):
            messagebox.showerror("导入失败", "文件格式不对：应为待传清单 JSON，"
                                 "顶层是 {\"kind\": \"winftpx-queue\", "
                                 "\"version\": 1, \"tasks\": [...]}。",
                                 parent=self.root)
            return
        entries = raw["tasks"]
        # Canonical v8 M10 keys first, target_* aliases second (Qt
        # writes device_host/remote_rel_path; older Qt files only have
        # target_host/target_dir). The remote path is always the
        # relative form, with any REMOTE_ROOT prefix stripped.
        def _rel(entry):
            rel = str(entry.get("remote_rel_path")
                      or entry.get("target_dir") or "")
            if rel.startswith(REMOTE_ROOT):
                rel = rel[len(REMOTE_ROOT):]
            return rel

        # First pass: split into importable / missing-file / unmatched-device.
        to_add: List[tuple] = []  # (entry, device-or-None)
        missing: List[dict] = []
        unmatched: List[dict] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            local_path = str(entry.get("local_path") or "")
            direction = str(entry.get("direction") or "upload")
            if not local_path:
                continue
            # A pending download's destination usually does not exist
            # yet — that is the point of importing it, not a reason to
            # flag it (same rule as Qt's import).
            if direction != "download" and not Path(local_path).is_file():
                missing.append(entry)
                continue
            host = str(entry.get("device_host")
                       or entry.get("target_host") or "")
            raw_port = entry.get("device_port")
            if raw_port is None:
                raw_port = entry.get("target_port")
            try:
                port = int(raw_port or 0)
            except (TypeError, ValueError):
                port = 0
            device = next((d for d in self.devices
                           if d.host == host and d.port == port), None)
            if device is None:
                unmatched.append(entry)
            else:
                to_add.append((entry, device))
        # Unmatched devices: let the user pick one checked device to
        # take them over (cancel skips those tasks).
        if unmatched:
            checked = [d for d in self.devices
                       if self.device_vars.get(d.id) and self.device_vars[d.id].get()]
            if checked:
                picked = self._pick_device_for_entries(
                    unmatched, checked)
                if picked is not None:
                    to_add.extend((entry, picked) for entry in unmatched)
                    unmatched = []
            # else: no checked device to hand them to — they stay skipped.
        added = 0
        attention = 0
        uploads = [(e, d) for e, d in to_add
                   if str(e.get("direction") or "upload") != "download"]
        downloads = [(e, d) for e, d in to_add
                     if str(e.get("direction") or "upload") == "download"]
        rel_map = {}
        for entry, _device in uploads:
            rel_map[str(entry.get("local_path"))] = (
                _rel(entry)
                or Path(str(entry.get("local_path"))).name)
        if rel_map:
            before = len(self.local_files)
            self.add_files_to_queue([Path(p) for p in rel_map], rel_map=rel_map)
            added = len(self.local_files) - before
            # Apply the per-entry conflict policy + check the target
            # devices (the send step uses the checked devices).
            for entry, device in uploads:
                item = next((x for x in self.local_files
                             if normalise_path_key(x.path)
                             == normalise_path_key(str(entry.get("local_path")))), None)
                if item is None:
                    continue
                policy = str(entry.get("conflict_policy") or "")
                if policy:
                    setattr(item, "conflict_policy_override", policy)
                    self._refresh_queue_row(item)
                var = self.device_vars.get(device.id)
                if var is not None:
                    var.set(True)
        # Downloads have no queue row: enqueue them straight into the
        # engine, rebuilding the download dir from the recorded
        # destination so the file lands where the export said.
        for entry, device in downloads:
            rel = _rel(entry)
            if not rel:
                continue
            local_path = str(entry.get("local_path") or "")
            if local_path.endswith(rel):
                base = local_path[:len(local_path) - len(rel)]
                base = base.rstrip("/\\") or "/"
            else:
                base = str(Path(local_path).parent)
            try:
                Path(base).mkdir(parents=True, exist_ok=True)
            except OSError:
                base = self._download_dir_for(device)
            try:
                size = int(entry.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            added += self._enqueue_downloads(
                [RemoteFile(name=rel.rsplit("/", 1)[-1], rel_path=rel,
                            is_dir=bool(entry.get("is_dir")), size=size)],
                device, base)
        # Missing local files become "attention" rows — never a crash.
        for entry in missing:
            local_path = str(entry.get("local_path") or "")
            if any(normalise_path_key(x.path) == normalise_path_key(local_path)
                   for x in self.local_files):
                continue
            item = LocalFileItem(id=uuid.uuid4().hex, path=local_path,
                                 size=0, checked=False, status="attention",
                                 error="待注意：本地文件不存在")
            item.remote_rel_path = _rel(entry)
            self.local_files.append(item)
            if self._queue_matches_filter(item):
                self._insert_queue_row(item)
            attention += 1
        self._update_summary()
        self._save_config_debounced()
        summary = (f"导入完成：新增 {added} 个任务，"
                   f"{attention} 个本地文件不存在（已标“待注意”）。")
        if unmatched:
            summary += (f"\n{len(unmatched)} 个任务的目标设备在本机找不到，"
                        f"且没有已勾选设备可承接，已跳过。")
        messagebox.showinfo("导入清单", summary, parent=self.root)

    def _pick_device_for_entries(self, entries: List[dict],
                                 checked: List[Device]) -> Optional[Device]:
        """v8 M10: ask which checked device should take over the
        manifest entries whose device is not in this library.
        Returns the device, or None when the user cancels."""
        picked: List[Optional[Device]] = [None]
        dialog = tk.Toplevel(self.root)
        dialog.title("设备对不上，选一台承接")
        dialog.transient(self.root)
        dialog.grab_set()
        hosts = sorted({f"{e.get('device_host')}:{e.get('device_port')}"
                        for e in entries})
        ttk.Label(dialog,
                  text=f"{len(entries)} 个任务的目标设备不在本机：\n"
                       + "\n".join(f"· {h}" for h in hosts[:5])
                       + ("\n……" if len(hosts) > 5 else "")
                       + "\n选一台已勾选设备承接它们，或取消跳过这些任务。",
                  wraplength=380, justify=tk.LEFT).pack(
            padx=16, pady=(14, 8), anchor=tk.W)
        chosen = tk.StringVar(value=checked[0].id)
        for d in checked:
            ttk.Radiobutton(dialog, text=f"{d.display_name}（{d.host}:{d.port}）",
                            variable=chosen, value=d.id).pack(
                anchor=tk.W, padx=16, pady=2)
        btns = ttk.Frame(dialog)
        btns.pack(fill=tk.X, padx=16, pady=14)

        def _ok():
            picked[0] = next((d for d in checked if d.id == chosen.get()), None)
            dialog.destroy()

        ttk.Button(btns, text="确定", command=_ok).pack(side=tk.RIGHT)
        ttk.Button(btns, text="取消", command=dialog.destroy).pack(
            side=tk.RIGHT, padx=6)
        dialog.wait_window()
        return picked[0]

    def _settings_dialog(self):
        if self._settings_win is not None and self._settings_win.winfo_exists():
            self._settings_win.lift()
            self._settings_win.focus_set()
            return
        dialog = tk.Toplevel(self.root)
        self._settings_win = dialog
        dialog.title("设置")
        dialog.geometry("460x880")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.focus_set()
        dialog.protocol("WM_DELETE_WINDOW",
                        lambda: self._close_dialog(dialog, "_settings_win"))
        frame = ttk.Frame(dialog, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        # v8 S6: settings grouped into tabs. The tab creation order
        # (传输 → 界面 → 回收站) is load-bearing: the v7 smoke test
        # addresses the settings entries BY INDEX in depth-first
        # order (parallel, interval, speed, retry, backoff, flush,
        # ttl, age, trash age, trash GB, stall) — any other order
        # breaks it. The stall timeout therefore lives on the last
        # tab under a "传输看门狗" sub-heading, not on the 传输 tab.
        notebook = ttk.Notebook(frame)
        notebook.pack(fill=tk.BOTH, expand=True)
        tab_transfer = ttk.Frame(notebook, padding=12)
        tab_ui = ttk.Frame(notebook, padding=12)
        tab_trash = ttk.Frame(notebook, padding=12)
        notebook.add(tab_transfer, text="传输")
        notebook.add(tab_ui, text="界面")
        notebook.add(tab_trash, text="回收站")
        ttk.Label(tab_transfer, text="同名文件冲突策略").pack(anchor=tk.W)
        policy_labels = [label for label, _ in CONFLICT_POLICIES]
        current_policy = getattr(
            self.config_manager, "conflict_policy",
            self.config_manager.settings.get("conflict_policy", "rename"))
        current_label = next((label for label, value in CONFLICT_POLICIES
                              if value == current_policy), policy_labels[0])
        policy_combo = ttk.Combobox(tab_transfer, values=policy_labels, state="readonly")
        policy_combo.set(current_label)
        policy_combo.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(tab_transfer, text="重命名：在文件名后加 (1)；覆盖：直接替换；跳过：不传这个文件。",
                  style="CardTitle.TLabel", wraplength=400, justify=tk.LEFT).pack(anchor=tk.W, pady=(0, 12))
        ttk.Label(tab_transfer, text="最大并行传输 (1–8)").pack(anchor=tk.W)
        parallel_var = tk.StringVar(
            value=str(self.config_manager.runtime_settings["max_parallel_transfers"]))
        ttk.Entry(tab_transfer, textvariable=parallel_var).pack(fill=tk.X, pady=(0, 10))
        ttk.Label(tab_transfer, text="界面刷新间隔毫秒 (60–1000)").pack(anchor=tk.W)
        interval_var = tk.StringVar(
            value=str(self.config_manager.runtime_settings["progress_ui_interval_ms"]))
        ttk.Entry(tab_transfer, textvariable=interval_var).pack(fill=tk.X, pady=(0, 10))
        # v5 M10: global speed limit in KB/s (0 = unlimited). The core
        # attribute is authoritative (ConfigManager.save() writes it).
        ttk.Label(tab_transfer, text="限速（KB/s，0 = 不限速）").pack(anchor=tk.W)
        try:
            _limit = int(self.config_manager.speed_limit_kbps or 0)
        except (TypeError, ValueError):
            _limit = 0
        speed_var = tk.StringVar(value=str(max(0, _limit)))
        ttk.Entry(tab_transfer, textvariable=speed_var).pack(fill=tk.X, pady=(0, 10))
        # v5 S7: retry count + backoff. The dialog counts RETRIES
        # (0 = never retry); the core counts TOTAL attempts (1 = never
        # retry), so retries+1 is passed through.
        ttk.Label(tab_transfer, text="失败重试次数 (0–4)").pack(anchor=tk.W)
        try:
            _retries = int(self.config_manager.retry_download_attempts) - 1
        except (TypeError, ValueError):
            _retries = 2
        retry_var = tk.StringVar(value=str(max(0, min(4, _retries))))
        ttk.Entry(tab_transfer, textvariable=retry_var).pack(fill=tk.X, pady=(0, 10))
        ttk.Label(tab_transfer, text="重试退避起步（毫秒，100–10000）").pack(anchor=tk.W)
        try:
            _backoff = int(self.config_manager.retry_base_seconds * 1000)
        except (TypeError, ValueError):
            _backoff = 500
        backoff_var = tk.StringVar(value=str(max(100, min(10000, _backoff))))
        ttk.Entry(tab_transfer, textvariable=backoff_var).pack(fill=tk.X, pady=(0, 10))
        # v6 D-13: settings parity with Qt.
        ttk.Label(tab_ui, text="历史记录写入间隔（秒，0 = 每次写盘）").pack(anchor=tk.W)
        try:
            _flush = int(self.config_manager.settings.get("history_flush_seconds", 0))
        except (TypeError, ValueError):
            _flush = 0
        flush_var = tk.StringVar(value=str(max(0, min(3600, _flush))))
        ttk.Entry(tab_ui, textvariable=flush_var).pack(fill=tk.X, pady=(0, 10))
        ttk.Label(tab_ui, text="连接空闲回收时间（秒，0 = 不回收）").pack(anchor=tk.W)
        try:
            _ttl = int(self.config_manager.settings.get("connection_idle_ttl_seconds", 0))
        except (TypeError, ValueError):
            _ttl = 0
        ttl_var = tk.StringVar(value=str(max(0, min(3600, _ttl))))
        ttk.Entry(tab_ui, textvariable=ttl_var).pack(fill=tk.X, pady=(0, 10))
        # v8 S5: completion sound (settings["completion_sound"]).
        # bell_var starts from the new key; the legacy
        # "completion_bell" value is honoured on load (see __init__).
        bell_var = tk.BooleanVar(value=self._completion_sound)
        ttk.Checkbutton(tab_ui, text="传输全部完成时响一声提示音",
                        variable=bell_var).pack(anchor=tk.W, pady=(4, 0))
        # v8 S6: the trash tab holds the temp-age / trash-age /
        # trash-cap / stall fields, in the same order as before.
        ttk.Label(tab_trash, text="暂停的临时文件超过多少天算过期（1–365 天）").pack(anchor=tk.W)
        try:
            _age = int(self.config_manager.temp_max_age_days)
        except (TypeError, ValueError):
            _age = 7
        age_var = tk.StringVar(value=str(max(1, min(365, _age))))
        ttk.Entry(tab_trash, textvariable=age_var).pack(fill=tk.X, pady=(0, 10))
        # v7 D-P2-7: trash pruning + stall watchdog settings (ranges
        # match the v7 core contract).
        ttk.Label(tab_trash, text="回收站备份保留天数（0–365 天，0 = 不过期）").pack(anchor=tk.W)
        trash_age_var = tk.StringVar(
            value=str(self._trash_max_age_days()))
        ttk.Entry(tab_trash, textvariable=trash_age_var).pack(fill=tk.X, pady=(0, 10))
        # v8 U-P1-3: 0 = unlimited — the label says so, and the
        # clamp below keeps 0 as 0 instead of rewriting it to 0.1 GB.
        ttk.Label(tab_trash, text="回收站总大小上限（GB，0 = 不限，0.1–100，超了清最旧的）").pack(anchor=tk.W)
        trash_gb_var = tk.StringVar(
            value=f"{self._trash_max_total_bytes() / (1024 ** 3):.1f}")
        ttk.Entry(tab_trash, textvariable=trash_gb_var).pack(fill=tk.X, pady=(0, 10))
        # v8 U-P2-1: stall range 1–600, matching the core contract
        # (the old 5–300 silently clamped a valid 1–4s or 301–600s
        # choice back).
        ttk.Label(tab_trash, text="传输看门狗", style="CardValue.TLabel").pack(
            anchor=tk.W, pady=(8, 0))
        ttk.Label(tab_trash, text="传输停滞超时（秒，1–600，超时则取消传输）").pack(anchor=tk.W)
        stall_var = tk.StringVar(
            value=str(max(1, min(600, self._cfg_int(
                "stall_timeout_seconds", STALL_TIMEOUT_SECONDS_DEFAULT)))))
        ttk.Entry(tab_trash, textvariable=stall_var).pack(fill=tk.X, pady=(0, 10))

        def save():
            label = policy_combo.get()
            value = next((v for l, v in CONFLICT_POLICIES if l == label), "rename")
            # Core API: validated attribute (save() persists it); the
            # engine gets the same value so uploads honour the policy.
            # v7 B-M6: "仅更新较新" (newer) is a v7 core contract — if
            # this core build clamps it back, say so.
            stored = self.config_manager.set_conflict_policy(value)
            if value == "newer" and stored != "newer":
                self._notify("“仅更新较新”需核心更新后生效，已暂存为重命名")
            self.engine.set_conflict_policy(value)
            raw = {"max_parallel_transfers": parallel_var.get().strip(),
                   "progress_ui_interval_ms": interval_var.get().strip()}
            validated = self.config_manager._validated_runtime_settings(raw)
            self.config_manager.runtime_settings = validated
            self.engine.apply_runtime(validated["max_parallel_transfers"],
                                      validated["progress_ui_interval_ms"])
            # v5 M10: validate the speed limit first.
            try:
                kbps = max(0, int(speed_var.get().strip() or 0))
            except ValueError:
                messagebox.showwarning("输入错误", "限速必须是大于等于 0 的整数（KB/s）。",
                                       parent=dialog)
                return
            # v6 U2: write the speed limit to the core attribute.
            # The old code only wrote the settings dict, and
            # ConfigManager.save() overwrote the dict from the (stale)
            # attribute — so the value silently reverted on next load.
            self.config_manager.speed_limit_kbps = kbps
            try:
                self.engine.set_speed_limit(kbps)
            except Exception as exc:
                debug_log(f"应用限速失败: {exc!r}")
                messagebox.showwarning("限速未生效",
                                       f"限速已保存，但当前核心应用失败：{exc}",
                                       parent=dialog)
            # v6 U2: retry settings go to the core attributes too, so
            # switching to Qt mode no longer drops them.
            try:
                retries = max(0, min(4, int(retry_var.get().strip() or 2)))
                backoff = max(100, min(10000, int(backoff_var.get().strip() or 500)))
            except ValueError:
                messagebox.showwarning("输入错误", "重试次数和退避必须是整数。",
                                       parent=dialog)
                return
            self.config_manager.retry_download_attempts = retries + 1
            self.config_manager.retry_upload_attempts = retries + 1
            self.config_manager.retry_base_seconds = backoff / 1000.0
            try:
                # Core counts TOTAL attempts per direction and
                # backoff in seconds; the dialog counts retries
                # (0–4) and backoff in milliseconds.
                self.engine.set_retry_settings(download_attempts=retries + 1,
                                               upload_attempts=retries + 1,
                                               base_seconds=backoff / 1000.0)
            except Exception as exc:
                debug_log(f"应用重试设置失败: {exc!r}")
            # v6 D-13: history flush interval, connection TTL, temp
            # expiry, completion bell. temp_max_age_days is an
            # attribute (save() writes it from there — a dict write
            # here would be overwritten by the stale attribute).
            try:
                flush = max(0, min(3600, int(flush_var.get().strip() or 0)))
                ttl = max(0, min(3600, int(ttl_var.get().strip() or 0)))
                age = max(1, min(365, int(age_var.get().strip() or 7)))
                trash_age = max(0, min(365, int(trash_age_var.get().strip() or 30)))
                # v8 U-P1-3: 0 = unlimited — keep 0 as 0 (the old
                # max(0.1, ...) silently rewrote "不限" to ~100 MB).
                trash_gb = max(0.0, min(100.0, float(trash_gb_var.get().strip() or 2)))
                # v8 U-P2-1: stall range 1–600, matching the core.
                stall = max(1, min(600, int(stall_var.get().strip() or 30)))
            except ValueError:
                messagebox.showwarning("输入错误", "历史间隔、连接回收时间、过期天数、"
                                       "回收站上限和停滞超时必须是数字。",
                                       parent=dialog)
                return
            self.config_manager.settings["history_flush_seconds"] = flush
            self.config_manager.settings["connection_idle_ttl_seconds"] = ttl
            self.config_manager.temp_max_age_days = age
            # v7 D-P2-7: trash + stall settings (attribute when the
            # core knows it, always the settings dict).
            self._cfg_set("trash_max_age_days", trash_age)
            self._cfg_set("trash_max_total_bytes", int(trash_gb * 1024 ** 3))
            self._cfg_set("stall_timeout_seconds", stall)
            # Apply the stall timeout to the running engine when it
            # exposes the attribute (v7 core contract).
            if hasattr(self.engine, "stall_timeout_seconds"):
                try:
                    self.engine.stall_timeout_seconds = stall
                except Exception:
                    pass
            # v8 S5: write the new key and keep the legacy alias in
            # sync (old configs and the Qt side still read it).
            self.config_manager.settings["completion_sound"] = bool(bell_var.get())
            self.config_manager.settings["completion_bell"] = bool(bell_var.get())
            self._completion_sound = bool(bell_var.get())
            self._completion_bell = bool(bell_var.get())
            # v8 U-P2-2: _save_config_now() returns False when the
            # config guard refuses the write — say so plainly and
            # do NOT close the dialog or toast "已保存".
            if not self._save_config_now():
                messagebox.showwarning(
                    "设置保存失败",
                    "设置已在界面上生效，但写入配置文件失败"
                    f"（{self._last_save_error or '原因未知'}）。"
                    "请检查配置文件是否被其他程序占用或设为只读。",
                    parent=dialog)
                return
            self._close_dialog(dialog, "_settings_win")
            self._notify(f"设置已保存：冲突策略为{label}，限速 "
                         f"{'不限' if kbps == 0 else str(kbps) + ' KB/s'}")

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(btns, text="取消",
                   command=lambda: self._close_dialog(dialog, "_settings_win")).pack(side=tk.RIGHT)
        ttk.Button(btns, text="保存", style="Accent.TButton", command=save).pack(side=tk.RIGHT, padx=8)

    def show_history(self, device_id: Optional[str] = None):
        if self._history_win is not None and self._history_win.winfo_exists():
            self._history_win.lift()
            self._history_win.focus_set()
            return
        win = tk.Toplevel(self.root)
        self._history_win = win
        win.title("传输历史记录")
        win.geometry("900x500")
        win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW",
                     lambda: self._close_dialog(win, "_history_win"))
        frame = ttk.Frame(win, padding=10)
        frame.pack(fill=tk.BOTH, expand=True)
        title = (f"设备：{next((d.display_name for d in self.devices if d.id == device_id), device_id)} 的历史"
                 if device_id else "全部设备传输历史")
        ttk.Label(frame, text=title, style="CardValue.TLabel").pack(anchor=tk.W, pady=(0, 8))
        # v7 B-M8: filename search + status/device filters.
        frow = ttk.Frame(frame)
        frow.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(frow, text="搜索文件名").pack(side=tk.LEFT)
        self._history_search_var = tk.StringVar(value="")
        history_search_entry = ttk.Entry(frow, textvariable=self._history_search_var, width=24)
        history_search_entry.pack(side=tk.LEFT, padx=(4, 10))
        self._history_search_var.trace_add(
            "write", lambda *a: self._apply_history_filter())
        ttk.Label(frow, text="结果").pack(side=tk.LEFT)
        self._history_status_var = tk.StringVar(value="全部")
        status_combo = ttk.Combobox(
            frow, textvariable=self._history_status_var, state="readonly",
            values=["全部", "成功", "失败", "跳过"], width=7)
        status_combo.pack(side=tk.LEFT, padx=(4, 10))
        status_combo.bind("<<ComboboxSelected>>",
                          lambda _e: self._apply_history_filter())
        ttk.Label(frow, text="设备").pack(side=tk.LEFT)
        device_names = ["全部设备"] + [d.display_name for d in self.devices]
        self._history_device_var = tk.StringVar(value="全部设备")
        device_combo = ttk.Combobox(
            frow, textvariable=self._history_device_var, state="readonly",
            values=device_names, width=18)
        device_combo.pack(side=tk.LEFT, padx=(4, 0))
        device_combo.bind("<<ComboboxSelected>>",
                          lambda _e: self._apply_history_filter())
        # Table lives in its own sub-frame: pack and grid must not be
        # mixed in the same parent (Tk raises TclError).
        table_frame = ttk.Frame(frame)
        table_frame.pack(fill=tk.BOTH, expand=True)
        columns = ("time", "direction", "device", "file", "size", "status", "error")
        tree = ttk.Treeview(table_frame, columns=columns, show="headings")
        for cid, label, width in [("time", "时间", 150), ("direction", "方向", 60),
                                  ("device", "设备", 130), ("file", "文件名", 180),
                                  ("size", "大小", 80), ("status", "状态", 70),
                                  ("error", "错误信息", 200)]:
            tree.heading(cid, text=label)
            tree.column(cid, width=width)
        tree.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=tree.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        hsb = ttk.Scrollbar(table_frame, orient=tk.HORIZONTAL, command=tree.xview)
        hsb.grid(row=1, column=0, sticky="ew")
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        tree.insert("", tk.END, iid="loading", values=("加载中……", "", "", "", "", "", ""))
        self._history_tree = tree
        self._history_records = []
        tree.bind("<Double-1>", self._on_history_double_click)
        tree.bind("<Button-3>", self._on_history_right_click)
        # Load in a worker thread so the UI never blocks on wait_loaded.
        threading.Thread(target=self._load_history_worker, args=(device_id,),
                         daemon=True).start()

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(btns, text="清空历史",
                   command=self._clear_history_and_close).pack(side=tk.LEFT)
        ttk.Button(btns, text="导出 CSV",
                   command=lambda: self._export_history_csv(win)).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="关闭",
                   command=lambda: self._close_dialog(win, "_history_win")).pack(side=tk.RIGHT)

    def _export_history_csv(self, win):
        """v5 S5: export the loaded history records to a CSV file."""
        import csv
        import datetime
        records = list(self._history_records)
        if not records:
            messagebox.showinfo("导出", "没有历史记录可导出。", parent=win)
            return
        path = filedialog.asksaveasfilename(
            parent=win, defaultextension=".csv",
            filetypes=[("CSV 文件", "*.csv")],
            initialfile=f"transfer_history_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(["时间", "方向", "设备", "文件名", "大小", "状态", "错误信息"])
                for rec in records:
                    dt = datetime.datetime.fromtimestamp(rec.timestamp).strftime("%Y-%m-%d %H:%M:%S")
                    writer.writerow([dt, "上传" if rec.direction == "upload" else "下载",
                                     rec.device_name, rec.file_name, format_size(rec.size),
                                     rec.status, rec.error])
            messagebox.showinfo("导出成功", f"已导出到：{path}", parent=win)
        except Exception as exc:
            messagebox.showerror("导出失败", f"导出历史记录失败：{exc}", parent=win)

    def _load_history_worker(self, device_id):
        # Core v3: get_*() raises TimeoutError/RuntimeError on load
        # failure/timeout instead of silently returning []. Show the
        # failure as a row — an empty table would lie about it.
        error = ""
        try:
            records = (self.history_manager.get_records_by_device(device_id)
                       if device_id else self.history_manager.get_all_records())
        except Exception as exc:
            debug_log(f"历史记录加载失败: {exc!r}")
            records = []
            error = str(exc)
        self.dispatcher.post(lambda rs=records, err=error:
                             self._populate_history(rs, err))

    def _history_matches_filter(self, rec) -> bool:
        """v7 B-M8: filename search + status/device filters."""
        query = getattr(self, "_history_search_var", None)
        if query is not None:
            q = query.get().strip().lower()
            if q and q not in (rec.file_name or "").lower():
                return False
        status_filter = getattr(self, "_history_status_var", None)
        if status_filter is not None:
            wanted = {"全部": None, "成功": "完成", "失败": "失败",
                      "跳过": "已跳过"}.get(status_filter.get(), None)
            if wanted is not None and rec.status != wanted:
                return False
        device_filter = getattr(self, "_history_device_var", None)
        if device_filter is not None:
            wanted_device = device_filter.get()
            if wanted_device and wanted_device != "全部设备" \
                    and rec.device_name != wanted_device:
                return False
        return True

    def _apply_history_filter(self):
        """v7 B-M8: re-populate the history tree from the current
        filter state. Tree iids index into _history_filtered."""
        tree = self._history_tree
        if tree is None or not tree.winfo_exists():
            return
        self._history_filtered = [rec for rec in self._history_records
                                  if self._history_matches_filter(rec)]
        tree.delete(*tree.get_children())
        import datetime
        for index, rec in enumerate(self._history_filtered):
            dt = datetime.datetime.fromtimestamp(rec.timestamp).strftime("%Y-%m-%d %H:%M:%S")
            tree.insert("", tk.END, iid=str(index),
                        values=(dt, "上传" if rec.direction == "upload" else "下载",
                                rec.device_name, rec.file_name,
                                format_size(rec.size), rec.status, rec.error))
        if not self._history_filtered:
            text = ("暂无历史记录" if not self._history_records
                    else "没有符合筛选的历史记录")
            tree.insert("", tk.END, iid="empty",
                        values=(text, "", "", "", "", "", ""))

    def _populate_history(self, records, error: str = ""):
        tree = self._history_tree
        if tree is None or not tree.winfo_exists():
            return
        self._history_records = list(records)
        tree.delete(*tree.get_children())
        if error:
            tree.insert("", tk.END, iid="load_error",
                        values=(f"历史记录加载失败：{error}", "", "", "", "", "", ""))
            return
        self._apply_history_filter()

    def _on_history_double_click(self, event):
        tree = self._history_tree
        if tree is None:
            return
        item_id = tree.identify_row(event.y)
        if not item_id or item_id in ("loading", "empty", "load_error"):
            return
        try:
            rec = self._history_filtered[int(item_id)]
        except (ValueError, IndexError):
            return
        if rec.error:
            show_error_details(self.root, "历史记录错误详情",
                               compact_error(Exception(rec.error)), rec.error)

    def _on_history_right_click(self, event):
        """v6 M10: open the folder that holds the file (downloads land
        in LOCAL_ROOT; uploads only recorded the file name, so the
        original folder is unknown unless the file is still there)."""
        tree = self._history_tree
        if tree is None:
            return
        item_id = tree.identify_row(event.y)
        if not item_id or item_id in ("loading", "empty", "load_error"):
            return
        try:
            rec = self._history_filtered[int(item_id)]
        except (ValueError, IndexError):
            return
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="打开所在文件夹",
                         command=lambda r=rec: self._open_history_folder(r))
        menu.post(event.x_root, event.y_root)

    def _open_history_folder(self, rec):
        local = LOCAL_ROOT / rec.file_name
        if rec.direction == "download" or local.exists():
            self._open_in_explorer(local.parent)
        else:
            messagebox.showinfo(
                "打不开", f"上传文件的原始路径没有记录在历史里（只记了文件名“{rec.file_name}”）。\n"
                "下载的文件在本地下载目录里。",
                parent=self.root)

    def _clear_history_and_close(self):
        # v6 D-16: clearing stays in the (now empty) table instead of
        # closing the window — the user asked to see an empty history.
        if messagebox.askyesno("清空历史", "确定要清空所有传输历史记录吗？",
                               parent=self._history_win):
            self.history_manager.clear_all()
            self._history_records = []
            self._populate_history([], "")

    # -- in-app log viewer (v7 C-S4) ------------------------------------------------
    def _log_file_path(self) -> Path:
        """The log file configure_logging() writes to."""
        return self.data_dir / "logs" / "winftpx.log"

    def _read_log_tail(self, level: str) -> str:
        """Last _LOG_VIEWER_MAX_BYTES of winftpx.log, filtered by
        level ("" = all levels). Returns a display string."""
        path = self._log_file_path()
        try:
            size = path.stat().st_size
        except OSError:
            return "还没有日志文件（logs/winftpx.log 不存在）。"
        try:
            with open(path, "rb") as f:
                if size > _LOG_VIEWER_MAX_BYTES:
                    f.seek(size - _LOG_VIEWER_MAX_BYTES)
                raw = f.read()
        except OSError as exc:
            return f"日志读不出来：{exc}"
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        # Drop the partial first line when we started mid-file.
        if size > _LOG_VIEWER_MAX_BYTES and lines:
            lines = lines[1:]
        if level:
            marker = f" {level} "
            lines = [line for line in lines if marker in line]
        if not lines:
            return f"没有 {level} 级别的日志。" if level else "日志是空的。"
        return "\n".join(lines)

    def _open_log_viewer(self):
        """v7 C-S4: in-app log viewer — log tail, level filter,
        copyable text."""
        if self._log_viewer_win is not None and self._log_viewer_win.winfo_exists():
            self._log_viewer_win.lift()
            self._log_viewer_win.focus_set()
            return
        win = tk.Toplevel(self.root)
        self._log_viewer_win = win
        win.title("应用日志")
        win.geometry("760x520")
        win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW",
                     lambda: self._close_dialog(win, "_log_viewer_win"))
        frame = ttk.Frame(win, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        top = ttk.Frame(frame)
        top.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(top, text=f"日志文件：{self._log_file_path()}").pack(side=tk.LEFT)
        ttk.Label(top, text="级别").pack(side=tk.LEFT, padx=(12, 4))
        level_var = tk.StringVar(value="全部")
        level_combo = ttk.Combobox(
            top, textvariable=level_var, state="readonly",
            values=["全部", "INFO", "WARNING", "ERROR", "DEBUG"], width=10)
        level_combo.pack(side=tk.LEFT)
        text = tk.Text(frame, wrap=tk.NONE, font=(FONT_FAMILY, 10))
        text.pack(fill=tk.BOTH, expand=True)
        vsb = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=text.yview)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        text.configure(yscrollcommand=vsb.set)

        def _refresh():
            level = "" if level_var.get() == "全部" else level_var.get()
            content = self._read_log_tail(level)
            text.configure(state=tk.NORMAL)
            text.delete("1.0", tk.END)
            text.insert(tk.END, content)
            text.see(tk.END)
            text.configure(state=tk.DISABLED)

        def _copy():
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(text.get("1.0", tk.END))
                self._notify("日志已复制到剪贴板")
            except tk.TclError:
                pass

        level_combo.bind("<<ComboboxSelected>>", lambda _e: _refresh())
        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(btns, text="刷新", command=_refresh).pack(side=tk.LEFT)
        ttk.Button(btns, text="复制全部", command=_copy).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="关闭",
                   command=lambda: self._close_dialog(win, "_log_viewer_win")).pack(side=tk.RIGHT)
        _refresh()

    # -- close ----------------------------------------------------------------------
    def on_close(self):
        if self._closing:
            return
        self._closing = True
        self._hide_error_tip()
        if self._error_tip_after is not None:
            try:
                self.root.after_cancel(self._error_tip_after)
            except tk.TclError:
                pass
            self._error_tip_after = None
        # Stop a running LAN scan first so its worker thread exits
        # instead of posting into a closed dispatcher.
        if self._lan_scan_state.get("running"):
            stop = self._lan_scan_stop
            if stop is not None:
                stop.set()
            self._lan_scan_state["running"] = False
        # Save first (including window geometry and column widths),
        # then cancel timers.
        try:
            self.config_manager.settings["window_geometry"] = self.root.geometry()
        except tk.TclError:
            pass
        self._capture_column_widths()  # v5 S10
        self._save_config_now()
        for event in list(self.engine.cancel_events.values()):
            event.set()
        self.engine.shutdown()
        self.dispatcher.close()
        for attr in ("_save_after_id", "_search_after_id", "_queue_search_after_id"):
            self._cancel_after_id(attr)
        for after_id in list(self._after_ids):
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
        self._after_ids.clear()
        try:
            self.history_manager.close()
        except Exception:
            pass
        self.connections.close_all()
        try:
            self.root.destroy()
        except tk.TclError:
            pass
