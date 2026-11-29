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
"""
from __future__ import annotations

import os
import queue
import re
import subprocess
import threading
import time
import tkinter as tk
import uuid
from collections import deque
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Dict, List, Optional

from ..config import ConfigManager, LOCAL_ROOT, REMOTE_ROOT
from ..ftp_client import FTPConnectionManager
from ..history import HistoryManager
from ..logging_setup import debug_log
from ..models import Device, LocalFileItem, RemoteFile, TransferTask
from ..theme import FONT_FAMILY, palette
from ..transfer import TransferEngine
try:  # v4: LAN scan lives in core; fall back gracefully if it is absent.
    from ..lan_scan import default_prefix_for_local_ip, scan_lan_ftp
except Exception:  # pragma: no cover - core not yet landed
    default_prefix_for_local_ip = None
    scan_lan_ftp = None
from ..utils import (
    compact_error, display_error, format_eta, format_size, format_speed,
    get_file_type, format_remote_time, format_percent, normalise_path_key,
)

DEVICE_NAME_HINTS = ["android", "swiftp", "swftp", "primitive ftpd",
                     "ftpserver", "ftp server"]
STATUS_TEXT = {"pending": "待发送", "uploading": "上传中", "done": "完成",
               "failed": "失败", "attention": "待确认", "canceled": "已取消",
               "skipped": "已跳过", "paused": "已暂停"}
QUEUE_COLUMNS = [("check", "选择", 42), ("name", "文件名", 220),
                 ("size", "大小", 80), ("status", "状态", 80),
                 ("progress", "进度", 70), ("error", "错误信息", 220)]
REMOTE_COLUMNS = [("check", "选择", 42), ("name", "文件名", 240),
                  ("size", "大小", 80), ("modified", "修改时间", 130),
                  ("type", "类型", 70)]
MAX_DROP_FILES = 5000
_GEOMETRY_RE = re.compile(r"^\d+x\d+(\+\d+\+\d+)?$")
CONFLICT_POLICIES = [("重命名", "rename"), ("覆盖", "overwrite"), ("跳过", "skip")]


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


def _parse_list_line(line: str):
    """Minimal Unix LIST parser (fallback when MLSD is unavailable)."""
    parts = line.split(None, 8)
    if len(parts) < 9:
        return None
    perms, size_s, name = parts[0], parts[4], parts[8]
    if name in (".", ".."):
        return None
    try:
        size = int(size_s)
    except ValueError:
        size = 0
    return RemoteFile(name=name, size=size, modified="",
                      is_dir=perms.startswith("d"))


class TkApp:
    def __init__(self, root: tk.Tk, config_manager: ConfigManager, data_dir: Path):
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
        self.engine = TransferEngine(
            self.connections, self.history_manager,
            post_to_ui=self.dispatcher.post,
            max_parallel=config_manager.runtime_settings["max_parallel_transfers"],
            progress_interval_ms=config_manager.runtime_settings["progress_ui_interval_ms"],
            conflict_policy=getattr(config_manager, "conflict_policy", "rename"))
        self.engine.on_task_started = self._on_task_started
        self.engine.on_task_progress = self._on_task_progress
        self.engine.on_task_finished = self._on_task_finished
        self.engine.on_remote_operation = self._on_remote_operation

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
        self._device_dialog_win = None
        self._lan_scan_win = None
        self._lan_scan_stop: Optional[threading.Event] = None
        self._lan_scan_state: dict = {"running": False, "found": 0,
                                      "scanned": 0, "started_at": 0.0,
                                      "prefix": "", "seen": set()}
        self._settings_win = None
        self._history_win = None
        self._history_tree = None
        self._history_records: list = []
        self._recent_notices: deque = deque(maxlen=3)
        self._batch = {"total": 0, "done": 0, "total_bytes": 0,
                       "finished_bytes": 0, "active": {}}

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
        self._rebuild_device_rows()
        self._update_summary()
        self._update_empty_states()
        if config_manager.load_warning:
            messagebox.showwarning("配置恢复", config_manager.load_warning)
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

    def _save_config_now(self):
        self._save_after_id = None
        try:
            self.config_manager.settings["last_dir"] = self._last_dir
            self.config_manager.save(self.devices)
        except Exception as exc:
            debug_log(f"配置保存失败: {exc!r}")

    def _debounce_search(self):
        self._cancel_after_id("_search_after_id")
        self._search_after_id = self.root.after(200, self._on_search_timeout)

    def _on_search_timeout(self):
        self._search_after_id = None
        if not self._closing:
            self._rebuild_remote_table()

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
        self.crumb_var = tk.StringVar(value=f"远程：{REMOTE_ROOT}")
        ttk.Label(crumb, textvariable=self.crumb_var, style="CardTitle.TLabel").pack(side=tk.LEFT, padx=(6, 0))
        rctx = ttk.Frame(remote_frame, style="Card.TFrame")
        rctx.pack(fill=tk.X, pady=(4, 6))
        ttk.Label(rctx, text=f"远程目录：{REMOTE_ROOT}", style="CardTitle.TLabel").pack(side=tk.LEFT)
        ttk.Label(rctx, text="搜索", style="CardTitle.TLabel").pack(side=tk.RIGHT, padx=(6, 3))
        self.search_var = tk.StringVar(value="")
        search_entry = ttk.Entry(rctx, textvariable=self.search_var, width=16)
        search_entry.pack(side=tk.RIGHT)
        self.search_var.trace_add("write", lambda *a: self._debounce_search())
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
        self.remote_empty_label = ttk.Label(
            remote_frame, text="这个目录是空的。", style="CardTitle.TLabel",
            wraplength=520, justify=tk.LEFT)
        self.remote_empty_label.pack(fill=tk.X, pady=(6, 0))

        # monitor
        monitor = ttk.Frame(outer, style="Card.TFrame", padding=(10, 8))
        monitor.pack(fill=tk.X, pady=(9, 0))
        mhead = ttk.Frame(monitor, style="Card.TFrame")
        mhead.pack(fill=tk.X)
        ttk.Label(mhead, text="传输监视器", style="CardValue.TLabel").pack(side=tk.LEFT)
        ttk.Button(mhead, text="⬆ 发送", style="Accent.TButton", command=self.upload_from_queue).pack(side=tk.RIGHT)
        ttk.Button(mhead, text="取消", command=self.engine.cancel_all).pack(side=tk.RIGHT, padx=5)
        ttk.Button(mhead, text="历史", command=lambda: self.show_history(None)).pack(side=tk.RIGHT, padx=5)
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

    def _open_in_explorer(self, path: Path):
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
                self.remote_empty_label.configure(
                    text="这个目录是空的 — 可以把文件发到这台设备，或点“新建文件夹”。")
                self.remote_empty_label.pack(fill=tk.X, pady=(6, 0))
            else:
                self.remote_empty_label.pack_forget()

    # -- devices ------------------------------------------------------------
    def _rebuild_device_rows(self):
        # Preserve selections + active device across the rebuild (v2 wiped them).
        saved_selection = {did: var.get() for did, var in self.device_vars.items()}
        saved_active = self.active_device_id
        for child in self.device_list_frame.winfo_children():
            child.destroy()
        self.device_vars.clear()
        self.device_rows.clear()
        for device in self.devices:
            var = tk.BooleanVar(value=saved_selection.get(device.id, False))
            self.device_vars[device.id] = var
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
            name_var = tk.StringVar(value=device.display_name)
            name_label = ttk.Label(text, textvariable=name_var, style="DeviceName.TLabel")
            name_label.pack(anchor=tk.W)
            address_var = tk.StringVar(value=f"{device.host} : {device.port}")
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
                "status_var": status_var}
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

    def _refresh_device_row(self, device: Device):
        row = self.device_rows.get(device.id)
        if row:
            row["name_var"].set(device.display_name)
            row["address_var"].set(f"{device.host} : {device.port}")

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
        last = getattr(device, "last_remote_dir", "") or ""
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
            self._set_device_status(device.id, "● 连接中…")
            threading.Thread(target=self._probe_device, args=(device,), daemon=True).start()

    def _probe_device(self, device: Device):
        conn = self.connections.get(device.id)
        try:
            conn.connect()
            self.dispatcher.post(lambda d=device: self._on_probe_ok(d))
        except Exception as exc:
            debug_log(f"设备 {device.id} 探测失败: {exc}")
            conn.close()
            self.dispatcher.post(lambda did=device.id: self._set_device_status(did, "● 离线"))

    def _probe_single_device(self, device: Device):
        """Probe only one device (used after editing it, not a full rescan)."""
        if not device.enabled:
            self._set_device_status(device.id, "● 已停用")
            return
        self._set_device_status(device.id, "● 连接中…")
        threading.Thread(target=self._probe_device, args=(device,), daemon=True).start()

    # -- LAN scan (v4) ------------------------------------------------------
    def _open_lan_scan_dialog(self):
        if self._lan_scan_win is not None and self._lan_scan_win.winfo_exists():
            self._lan_scan_win.lift()
            self._lan_scan_win.focus_set()
            return
        if scan_lan_ftp is None:
            messagebox.showinfo("暂不支持", "局域网扫描需要更新核心（lan_scan 模块缺失）。",
                                parent=self.root)
            return
        win = tk.Toplevel(self.root)
        self._lan_scan_win = win
        win.title("扫描局域网 FTP")
        win.geometry("520x400")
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
        self._lan_scan_prefix_var = tk.StringVar(value=default_prefix or "192.168.101.")
        ttk.Entry(frame, textvariable=self._lan_scan_prefix_var).pack(fill=tk.X)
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

    def _start_lan_scan(self):
        prefix = self._lan_scan_prefix_var.get().strip()
        if prefix and not prefix.endswith("."):
            prefix += "."
        if not re.match(r"^(\d{1,3}\.){3}$", prefix or ""):
            messagebox.showwarning("前缀无效", "请输入 /24 前缀，例如 192.168.101。",
                                   parent=self._lan_scan_win)
            return
        self._lan_scan_state = {"running": True, "found": 0, "scanned": 0,
                                "started_at": time.monotonic(),
                                "prefix": prefix, "seen": set()}
        self._lan_scan_stop = threading.Event()
        self._lan_scan_progress["value"] = 0
        self._lan_scan_list.delete(0, tk.END)
        self._lan_scan_status_var.set("正在扫描… · 已扫 0/255 · 已发现 0 台")
        self._lan_scan_start_btn.configure(state=tk.DISABLED)
        threading.Thread(target=self._run_lan_scan, args=(prefix,),
                         daemon=True).start()
        self._lan_scan_tick()

    def _lan_scan_tick(self):
        """Progress ticker (main thread).

        The core scan API reports found servers via on_found but has
        no per-host progress callback, so the "已扫 x/255" count is a
        time-based estimate while the scan runs (calibrated to 255
        hosts / 64 workers * 0.5 s timeout) and is set to exactly 255
        when the scan finishes. The found count is always exact.
        """
        state = self._lan_scan_state
        if self._closing or not state.get("running") \
                or self._lan_scan_win is None \
                or not self._lan_scan_win.winfo_exists():
            return
        elapsed = time.monotonic() - state["started_at"]
        state["scanned"] = min(254, int(elapsed / 4.0 * 255))
        self._update_lan_scan_status()
        try:
            self.root.after(200, self._lan_scan_tick)
        except tk.TclError:
            pass

    def _update_lan_scan_status(self):
        if self._lan_scan_win is None or not self._lan_scan_win.winfo_exists():
            return
        state = self._lan_scan_state
        self._lan_scan_progress["value"] = state["scanned"]
        self._lan_scan_status_var.set(
            f"已扫 {state['scanned']}/255 · 已发现 {state['found']} 台")

    def _run_lan_scan(self, prefix: str):
        """Worker thread: never touches Tk directly; everything goes
        through the dispatcher (whose after() safety net is the only
        reliable cross-thread wake-up — event_generate from a worker
        thread is racy and can drop wake-ups, v3 lesson)."""
        stop = self._lan_scan_stop
        scanned = {"n": 0}

        def on_found(server, *rest):
            # Core may pass (server, scanned_count) in future; use it
            # when present, otherwise the ticker estimates progress.
            if rest and isinstance(rest[0], int):
                scanned["n"] = rest[0]
            self.dispatcher.post(
                lambda s=server: self._lan_scan_found(s, scanned["n"]))

        try:
            results = scan_lan_ftp(prefix=prefix, ports=(2121, 21),
                                   timeout=0.5, max_workers=64,
                                   on_found=on_found, stop_event=stop)
        except Exception as exc:
            debug_log(f"局域网扫描失败: {exc!r}")
            self.dispatcher.post(lambda ex=exc: self._lan_scan_error(ex))
            return
        self.dispatcher.post(lambda rs=results or []: self._lan_scan_done(rs))

    def _lan_scan_found(self, server, scanned: int = 0):
        state = self._lan_scan_state
        if scanned:
            state["scanned"] = max(state["scanned"], scanned)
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
        if existing is not None:
            # Same host:port — update status/port, never a duplicate.
            existing.port = port
            self._refresh_device_row(existing)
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
                self.devices.append(device)
                self.connections.update_devices(self.devices)
                self._rebuild_device_rows()
                self._set_device_status(device.id, "● 在线")
        state["found"] += 1
        self._update_lan_scan_status()
        if self._lan_scan_win is not None and self._lan_scan_win.winfo_exists():
            self._lan_scan_list.insert(
                tk.END, f"{host}:{port}" + (f" — {banner}" if banner else ""))
            self._lan_scan_list.see(tk.END)
        self._update_summary()

    def _lan_scan_done(self, results):
        state = self._lan_scan_state
        state["running"] = False
        state["scanned"] = 255
        self._update_lan_scan_status()
        if self._lan_scan_win is not None and self._lan_scan_win.winfo_exists():
            self._lan_scan_status_var.set(
                f"扫描完成 · 已扫 255/255 · 已发现 {state['found']} 台")
            self._lan_scan_start_btn.configure(state=tk.NORMAL)
            self._lan_scan_cancel_btn.configure(text="关闭")
        # Persist the device list (new devices included).
        self._save_config_now()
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
        self._set_device_status(device.id, "● 在线")
        if not device.name:
            conn = self.connections.get(device.id)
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

    def _auto_refresh_tick(self):
        if self._closing:
            return
        for device in self.devices:
            if device.enabled and not self.connections.get(device.id).is_busy:
                threading.Thread(target=self._auto_refresh_single, args=(device,), daemon=True).start()
        self._schedule_after(30000, self._auto_refresh_tick)

    def _auto_refresh_single(self, device: Device):
        conn = self.connections.get(device.id)
        try:
            conn.ensure_connected()
            self.dispatcher.post(lambda did=device.id: self._set_device_status(did, "● 在线"))
        except Exception:
            conn.close()
            self.dispatcher.post(lambda did=device.id: self._set_device_status(did, "● 离线"))

    def _update_summary(self):
        online = sum(1 for s in self.device_status.values() if "在线" in s)
        selected = len(self.selected_devices())
        active = sum(1 for i in self.local_files if i.status != "done")
        self.summary_var.set(
            f"局域网 Android ↔ Windows · 已选 {selected} 台设备 · 在线 {online} 台 · "
            f"远程 {len(self.remote_files)} 项 · 队列 {active} 项")
        self.device_summary_var.set(f"已选 {selected} 台 · 在线 {online} 台 · 可多选发送")
        counts = {"pending": 0, "uploading": 0, "failed": 0, "attention": 0}
        for item in self.local_files:
            if item.status in counts:
                counts[item.status] += 1
        self.queue_summary_var.set(
            f"待发送 {counts['pending']} · 上传中 {counts['uploading']} · "
            f"失败 {counts['failed']} · 待确认 {counts['attention']}")
        self._update_empty_states()

    # -- remote files: navigation, listing, operations ---------------------
    def _remote_full_path(self, name: str) -> str:
        return self.current_remote_dir.rstrip("/") + "/" + name

    def _remote_rel_to_root(self, full_path: str) -> str:
        if full_path.startswith(REMOTE_ROOT):
            return full_path[len(REMOTE_ROOT):]
        return full_path.lstrip("/")

    def _update_crumb(self):
        if hasattr(self, "crumb_var"):
            self.crumb_var.set(f"远程：{self.current_remote_dir}")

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
        """List one remote directory.

        Prefers the core API when it accepts a directory (v3 core);
        falls back to a raw MLSD/LIST on the directory for the v2 core.
        """
        try:
            return conn.list_files(remote_dir)
        except TypeError:
            pass
        if remote_dir.rstrip("/") == REMOTE_ROOT.rstrip("/"):
            return conn.list_files()
        with conn.lock:
            conn.ensure_connected()
            assert conn.ftp is not None
            conn.ftp.cwd(remote_dir)
            files: List[RemoteFile] = []
            try:
                for name, facts in conn.ftp.mlsd():
                    if name in (".", ".."):
                        continue
                    typ = facts.get("type", "file")
                    if typ in ("cdir", "pdir"):
                        continue
                    try:
                        size = int(facts.get("size", "0") or 0)
                    except ValueError:
                        size = 0
                    files.append(RemoteFile(name=name, size=size,
                                            modified=facts.get("modify", ""),
                                            is_dir=(typ == "dir")))
            except Exception as exc:
                debug_log(f"MLSD 失败: {exc}，回退到 LIST 解析")
                lines: List[str] = []
                conn.ftp.retrlines("LIST", lines.append)
                for line in lines:
                    parsed = _parse_list_line(line)
                    if parsed:
                        files.append(parsed)
            return sorted(files, key=lambda x: (not x.is_dir, x.name.lower()))

    def _clear_remote_files(self):
        self.remote_files.clear()
        self.file_checked.clear()
        for iid in self.file_tree.get_children():
            self.file_tree.delete(iid)
        self._update_summary()

    def refresh_active_device(self):
        if not self.active_device_id:
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        self.active_device_var.set(f"当前：{device.display_name}")
        self.status_var.set(f"正在读取 {device.display_name} 的远程目录……")
        remote_dir = self.current_remote_dir
        threading.Thread(target=self._list_remote_worker,
                         args=(device, remote_dir), daemon=True).start()

    def _list_remote_worker(self, device: Device, remote_dir: str):
        try:
            conn = self.connections.get(device.id)
            started = time.perf_counter()
            files = self._list_remote_dir(conn, remote_dir)
            elapsed = (time.perf_counter() - started) * 1000
            self.dispatcher.post(
                lambda f=files, d=device, e=elapsed, rd=remote_dir:
                self._display_remote_files(f, d, e, rd))
        except Exception as exc:
            debug_log(f"列出远程文件失败: {exc!r}")
            self.dispatcher.post(
                lambda ex=exc, did=device.id, rd=remote_dir:
                self._on_list_remote_failed(ex, did, rd))

    def _on_list_remote_failed(self, exc: Exception, device_id: str,
                               remote_dir: str = ""):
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
        self.status_var.set(f"读取失败：{compact_error(exc)}")
        self._set_device_status(device_id, "● 离线")

    def _display_remote_files(self, files, device: Device, elapsed_ms: float,
                              remote_dir: str):
        # Ignore a stale listing: the user may have switched device or
        # navigated into another folder while it was in flight.
        if self._closing or device.id != self.active_device_id \
                or remote_dir != self.current_remote_dir:
            return
        self.remote_files = files
        self.file_checked = {f.name: False for f in files if not f.is_dir}
        self._rebuild_remote_table()
        self.status_var.set(f"{device.display_name} · {len(files)} 个项目 · {elapsed_ms:.0f} ms")
        self._set_device_status(device.id, "● 在线")
        self._update_summary()

    def _rebuild_remote_table(self):
        query = self.search_var.get().strip().lower()
        self.file_tree.delete(*self.file_tree.get_children())
        visible_index = 0
        for f in self.remote_files:
            if query and query not in f.name.lower():
                continue
            check = "—" if f.is_dir else ("☑" if self.file_checked.get(f.name) else "☐")
            tags = ("checked",) if not f.is_dir and self.file_checked.get(f.name) else \
                ("even" if visible_index % 2 == 0 else "odd",)
            visible_index += 1
            self.file_tree.insert("", tk.END, iid=f.name,
                                  values=(check, f.name, format_size(f.size),
                                          format_remote_time(f.modified),
                                          "文件夹" if f.is_dir else get_file_type(f.name)),
                                  tags=tags)
        self._update_empty_states()

    def _update_remote_row(self, name: str):
        """Update one remote row in place (no whole-table rebuild)."""
        if not self.file_tree.exists(name):
            return
        f = next((x for x in self.remote_files if x.name == name), None)
        if f is None:
            return
        check = "—" if f.is_dir else ("☑" if self.file_checked.get(name) else "☐")
        values = list(self.file_tree.item(name, "values"))
        if values:
            values[0] = check
            self.file_tree.item(name, values=values)
        index = list(self.file_tree.get_children()).index(name)
        tags = ("checked",) if not f.is_dir and self.file_checked.get(name) else \
            ("even" if index % 2 == 0 else "odd",)
        self.file_tree.item(name, tags=tags)

    def _sort_remote_files(self, column: str):
        keys = {"name": lambda f: f.name.lower(), "size": lambda f: f.size,
                "modified": lambda f: f.modified,
                "type": lambda f: get_file_type(f.name)}
        if column not in keys:
            return
        if self._remote_sort_key == column:
            self._remote_sort_reverse = not self._remote_sort_reverse
        else:
            self._remote_sort_key = column
            self._remote_sort_reverse = False
        self.remote_files.sort(key=keys[column], reverse=self._remote_sort_reverse)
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
        if self._is_double_click("remote", item_id):
            self._select_tree_row(self.file_tree, item_id)
            return "break"
        self._select_tree_row(self.file_tree, item_id)
        f = next((x for x in self.remote_files if x.name == item_id), None)
        if not f or f.is_dir:
            return "break"  # folders have no checkbox; selection only
        self.file_checked[item_id] = not self.file_checked.get(item_id, False)
        self._update_remote_row(item_id)
        return "break"

    def _on_file_double_click(self, event):
        item_id = self.file_tree.identify_row(event.y)
        if not item_id:
            return
        f = next((x for x in self.remote_files if x.name == item_id), None)
        if not f:
            return
        if f.is_dir:
            # Enter the folder (download is via the right-click menu).
            self._set_remote_dir(self._remote_full_path(f.name))
        else:
            self.download_specific_file(item_id)

    def _on_file_right_click(self, event):
        item_id = self.file_tree.identify_row(event.y)
        if not item_id:
            return
        self._select_tree_row(self.file_tree, item_id)
        f = next((x for x in self.remote_files if x.name == item_id), None)
        if not f:
            return
        menu = tk.Menu(self.root, tearoff=0)
        if f.is_dir:
            menu.add_command(label="进入文件夹",
                             command=lambda: self._set_remote_dir(self._remote_full_path(item_id)))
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
        menu.add_separator()
        menu.add_command(label="全选", command=lambda: self.set_all_files(True))
        menu.add_command(label="全不选", command=lambda: self.set_all_files(False))
        menu.post(event.x_root, event.y_root)

    def _copy_remote_path(self, name: str):
        full = self._remote_full_path(name)
        self.root.clipboard_clear()
        self.root.clipboard_append(full)
        self._notify(f"已复制远程路径：{full}")

    def _rename_remote_item(self, name: str, is_dir: bool):
        if not self.active_device_id:
            return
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
        rename = getattr(self.engine, "rename_remote", None)
        if not callable(rename):
            messagebox.showinfo("暂不支持", "当前核心暂不支持重命名。", parent=self.root)
            return
        # Engine hook: worker thread, result via on_remote_operation.
        rename(device, self._remote_full_path(name), new_name)

    def set_all_files(self, value: bool):
        for f in self.remote_files:
            if not f.is_dir:
                self.file_checked[f.name] = value
                self._update_remote_row(f.name)

    def selected_remote_files(self) -> List[RemoteFile]:
        """Selected files, with names relative to REMOTE_ROOT so the
        engine builds the right remote/local paths (incl. subfolders)."""
        out = []
        for f in self.remote_files:
            if not f.is_dir and self.file_checked.get(f.name, False):
                rel = self._remote_rel_to_root(self._remote_full_path(f.name))
                out.append(RemoteFile(name=rel, size=f.size,
                                      modified=f.modified, is_dir=False,
                                      rel_path=rel))
        return out

    def download_specific_file(self, name: str):
        f = next((x for x in self.remote_files if x.name == name), None)
        if f and not f.is_dir:
            self.file_checked[name] = True
            self._update_remote_row(name)
            self.download_selected()

    def download_selected(self):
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
        for remote in files:
            (LOCAL_ROOT / remote.name).parent.mkdir(parents=True, exist_ok=True)
        total = self.engine.enqueue_downloads(files, device)
        self._batch_add(total, sum(r.size for r in files))
        self._notify(f"已加入 {total} 个下载任务")

    # -- remote folder download ----------------------------------------------
    def _download_remote_folder(self, folder_name: str):
        """Hand the folder to the engine: it expands it recursively in
        its own worker thread (TransferEngine.enqueue_downloads) and
        reports expansion failures via on_remote_operation."""
        if not self.active_device_id:
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        rel = self._remote_rel_to_root(self._remote_full_path(folder_name))
        dir_remote = RemoteFile(name=folder_name, rel_path=rel, is_dir=True)
        self.engine.enqueue_downloads([dir_remote], device)
        self._notify(f"正在展开远程文件夹 {folder_name}，文件将陆续加入下载……")

    # -- remote create / delete -------------------------------------------------
    def _new_remote_folder(self):
        if not self.active_device_id:
            messagebox.showwarning("没有当前设备", "请先选择一个在线设备。")
            return
        name = simpledialog.askstring("新建文件夹", "文件夹名称（不能含 / 或 \\）：",
                                      parent=self.root)
        if name is None:
            return
        name = name.strip()
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            messagebox.showwarning("名称无效", "文件夹名称不能为空，也不能包含 / 或 \\。")
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        # Engine hook: creates (possibly nested) folders in its own
        # worker thread and reports via on_remote_operation.
        rel = self._remote_rel_to_root(self._remote_full_path(name))
        create = getattr(self.engine, "create_remote_folder", None)
        if callable(create):
            create(device, rel)
        else:  # core without the v3 hook: direct connection call
            threading.Thread(target=self._create_remote_folder_direct,
                             args=(device, self._remote_full_path(name), name),
                             daemon=True).start()

    def _create_remote_folder_direct(self, device: Device, full_path: str, name: str):
        try:
            conn = self.connections.get(device.id)
            create = getattr(conn, "create_remote_folder", None)
            if callable(create):
                create(full_path)
            else:
                with conn.lock:
                    conn.ensure_connected()
                    conn.ftp.mkd(full_path)
            self.dispatcher.post(
                lambda: (self._notify(f"已新建文件夹：{name}"),
                         self.refresh_active_device()))
        except Exception as exc:
            debug_log(f"新建远程文件夹失败: {exc!r}")
            self.dispatcher.post(
                lambda ex=exc: messagebox.showerror(
                    "新建文件夹失败", f"服务器返回：{ex}", parent=self.root))

    def _delete_remote_item(self, name: str, is_dir: bool):
        if not self.active_device_id:
            return
        kind = "文件夹" if is_dir else "文件"
        if not messagebox.askyesno(
                "确认删除", f"确定要删除远程{kind}“{name}”吗？\n"
                f"（非空文件夹会被服务器拒绝删除；删除后无法恢复。）"):
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        rel = self._remote_rel_to_root(self._remote_full_path(name))
        entry = RemoteFile(name=name, rel_path=rel, is_dir=is_dir)
        delete = getattr(self.engine, "delete_remote_files", None)
        if callable(delete):
            # Engine hook: worker thread, result via on_remote_operation.
            delete(device, [entry])
        else:  # core without the v3 hook: direct connection call
            threading.Thread(target=self._delete_remote_direct,
                             args=(device, self._remote_full_path(name), name, is_dir),
                             daemon=True).start()

    def _delete_remote_direct(self, device: Device, full_path: str, name: str, is_dir: bool):
        try:
            conn = self.connections.get(device.id)
            fn = getattr(conn, "delete_remote", None)
            if callable(fn):
                fn(full_path, is_dir)
            else:
                with conn.lock:
                    conn.ensure_connected()
                    parent = full_path.rstrip("/").rsplit("/", 1)[0] or "/"
                    conn.ftp.cwd(parent)
                    if is_dir:
                        conn.ftp.rmd(Path(full_path).name)
                    else:
                        conn.ftp.delete(Path(full_path).name)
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
                self._notify(f"已删除远程：{target}")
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
        if not query:
            return True
        return query in self._queue_display_name(item).lower() \
            or query in item.path.lower()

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
                                       STATUS_TEXT.get(item.status, item.status),
                                       "", item.error),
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
        self.queue_tree.item(item.id, values=(
            "☑" if item.checked else "☐", self._queue_display_name(item),
            format_size(item.size), STATUS_TEXT.get(item.status, item.status),
            progress, display_error("", item.error) if item.error else ""))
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
        if self._is_double_click("queue", item_id):
            self._select_tree_row(self.queue_tree, item_id)
            return "break"
        self._select_tree_row(self.queue_tree, item_id)
        item = self._find_local(item_id)
        if not item:
            return "break"
        if item.status == "done":
            return "break"  # done rows can never be selected for upload
        item.checked = not item.checked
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
        if col == "#6" and item.error:
            show_error_details(self.root, "传输错误详情",
                               compact_error(Exception(item.error)), item.error)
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
        menu.post(event.x_root, event.y_root)

    def remove_specific_local_file(self, item_id: str):
        item = self._find_local(item_id)
        if not item:
            return
        if item.status == "uploading" and not messagebox.askyesno(
                "取消并移除", "该文件正在上传。是否取消当前传输并移除队列项？"):
            return
        for tid in item.task_ids:
            self.engine.cancel_task(tid)
        self.local_files = [x for x in self.local_files if x.id != item_id]
        self._rebuild_queue_table()
        self._update_summary()

    def remove_selected_local_files(self):
        for item in [x for x in self.local_files if x.checked]:
            for tid in item.task_ids:
                self.engine.cancel_task(tid)
        self.local_files = [x for x in self.local_files if not x.checked]
        self._rebuild_queue_table()
        self._update_summary()

    def retry_specific_local_file(self, item_id: str):
        item = self._find_local(item_id)
        if not item or item.status not in ("failed", "canceled", "attention"):
            return
        if item.status == "attention" and not messagebox.askyesno(
                "确认重试", "您已确认远程目录中不存在该文件或文件不完整吗？继续将再次上传。"):
            return
        item.status = "pending"; item.error = ""; item.transferred = 0; item.checked = True
        self._refresh_queue_row(item)

    def retry_failed_local_files(self):
        for item in self.local_files:
            if item.status == "failed":
                item.status = "pending"; item.error = ""; item.checked = True
                self._refresh_queue_row(item)
        self._update_summary()

    # -- pause / resume (v4) ---------------------------------------------
    def _pause_local_item(self, item_id: str):
        item = self._find_local(item_id)
        if not item:
            return
        pause = getattr(self.engine, "pause_task", None)
        if not callable(pause):
            messagebox.showinfo("暂不支持", "当前核心暂不支持暂停任务。", parent=self.root)
            return
        paused_any = False
        for tid in list(item.task_ids):
            try:
                if pause(tid):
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

    def _resume_local_item(self, item_id: str):
        item = self._find_local(item_id)
        if not item:
            return
        resume = getattr(self.engine, "resume_task", None)
        if not callable(resume):
            messagebox.showinfo("暂不支持", "当前核心暂不支持继续任务。", parent=self.root)
            return
        resumed_any = False
        for tid in list(item.task_ids):
            try:
                if resume(tid):
                    resumed_any = True
            except Exception as exc:
                debug_log(f"继续任务失败 {tid}: {exc!r}")
        if resumed_any:
            # Resume reuses the same task (no re-enqueue, no duplicate).
            item.status = "pending"
            item.checked = True
            self._refresh_queue_row(item)
            self._notify(f"已继续：{self._queue_display_name(item)}")
            self._update_summary()

    def _sync_paused_rows(self):
        """Reflect engine pause state in queue rows (pause_all path)."""
        tasks = getattr(self.engine, "tasks", {}) or {}
        for item in self.local_files:
            paused = any(
                getattr(tasks.get(tid), "paused", False)
                for tid in item.task_ids if tasks.get(tid) is not None)
            if paused and item.status in ("pending", "uploading"):
                item.status = "paused"
                self._refresh_queue_row(item)

    def _pause_all_tasks(self):
        pause_all = getattr(self.engine, "pause_all", None)
        if not callable(pause_all):
            messagebox.showinfo("暂不支持", "当前核心暂不支持全部暂停。", parent=self.root)
            return
        try:
            pause_all()
        except Exception as exc:
            debug_log(f"全部暂停失败: {exc!r}")
            messagebox.showerror("全部暂停失败", str(exc), parent=self.root)
            return
        self._sync_paused_rows()
        self._notify("已全部暂停")
        self._update_summary()

    def _resume_all_tasks(self):
        resume_all = getattr(self.engine, "resume_all", None)
        if not callable(resume_all):
            messagebox.showinfo("暂不支持", "当前核心暂不支持全部继续。", parent=self.root)
            return
        try:
            resume_all()
        except Exception as exc:
            debug_log(f"全部继续失败: {exc!r}")
            messagebox.showerror("全部继续失败", str(exc), parent=self.root)
            return
        for item in self.local_files:
            if item.status == "paused":
                item.status = "pending"
                item.checked = True
                self._refresh_queue_row(item)
        self._notify("已全部继续")
        self._update_summary()

    def clear_queue(self):
        if not messagebox.askyesno("清空队列", "确定要清空所有传输队列吗？正在传输的项目也会被取消。"):
            return
        for item in self.local_files:
            for tid in item.task_ids:
                self.engine.cancel_task(tid)
        self.local_files.clear()
        self._rebuild_queue_table()
        self._update_summary()

    def selected_local_items(self) -> List[LocalFileItem]:
        return [x for x in self.local_files
                if x.checked and x.status in ("pending", "failed", "canceled")]

    # -- batch totals (status bar) ----------------------------------------------
    def _batch_add(self, count: int, total_bytes: int):
        if self._batch["total"] == 0 or self._batch["done"] >= self._batch["total"]:
            self._batch = {"total": 0, "done": 0, "total_bytes": 0,
                           "finished_bytes": 0, "active": {}}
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
        devices = self.selected_devices()
        if not devices:
            messagebox.showwarning("没有选择设备", "请先勾选至少一个目标设备。")
            return
        items = self.selected_local_items()
        if not items:
            messagebox.showwarning("没有选择文件", "请勾选待发送队列中的文件。")
            return
        # No "online" gate here: the cached status string can be stale
        # (a device may have come online since the last probe). Enqueue
        # and let the engine report the real failure per device.
        total = self.engine.enqueue_uploads(items, devices)
        self._batch_add(total, sum(i.size for i in items) * len(devices))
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
        percent = format_percent(done, total)
        self.progress["value"] = int(percent)
        eta = format_eta((task.size - task.transferred) / speed
                         if speed > 0 and task.size > 0 else 0)
        direction = "⬆" if task.direction == "upload" else "⬇"
        self.transfer_var.set(
            f"{direction} {task.device_name} · {Path(task.local_path).name} · {percent:.0f}% · "
            f"{format_size(task.transferred)}/{format_size(task.size)} · "
            f"{format_speed(speed)} · 剩余{eta}")
        entry = self._batch["active"].get(task.task_id)
        if entry is not None:
            entry["transferred"] = task.transferred
            entry["speed"] = speed
        self._update_total_progress()
        if task.local_file_id:
            item = self._find_local(task.local_file_id)
            if item:
                item.transferred = task.transferred
                item.status = "uploading"
                self._refresh_queue_row(item)

    def _on_task_finished(self, task: TransferTask):
        skipped = bool(getattr(task, "skipped", False))
        status_text = "已跳过" if skipped else {"完成": "完成", "已取消": "已取消",
                       "待确认": "待确认"}.get(task.status, "失败")
        short = compact_error(Exception(task.error)) if task.error else ""
        self.status_var.set(
            f"{status_text}：{task.device_name} · {Path(task.local_path).name}"
            + (f" · {short}" if short else ""))
        entry = self._batch["active"].pop(task.task_id, None)
        if entry is not None and task.status == "完成" and not skipped:
            self._batch["finished_bytes"] += task.size
        self._batch["done"] += 1
        self._update_total_progress()
        if task.local_file_id:
            item = self._find_local(task.local_file_id)
            if item:
                item.device_results[task.device_id] = "已跳过" if skipped else task.status
                pending = [self.engine.tasks.get(tid) for tid in item.task_ids]
                if all(t is None or t.status not in ("等待", "传输中", "重试中") for t in pending):
                    statuses = set(item.device_results.values())
                    if statuses and all(s in ("完成", "已跳过") for s in statuses):
                        item.status = "skipped" if all(s == "已跳过" for s in statuses) else "done"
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
        self._update_summary()
        if task.direction == "upload" and task.device_id == self.active_device_id:
            if self._remote_refresh_after is None:
                self._remote_refresh_after = self._schedule_after(800, self._debounced_remote_refresh)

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
        dialog.geometry("500x420")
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
        enabled_var = tk.BooleanVar(value=device.enabled if device else True)
        ttk.Checkbutton(frame, text="启用此设备", variable=enabled_var).pack(anchor=tk.W, pady=(5, 10))

        def save():
            prefix, suffix = prefix_combo.get().strip(), suffix_var.get().strip()
            if not prefix:
                messagebox.showwarning("输入错误", "IP 前缀不能为空。", parent=dialog)
                return
            if not suffix.isdigit() or not (0 <= int(suffix) <= 255):
                messagebox.showwarning("输入错误", "IP 最后一段必须是 0–255 的数字。", parent=dialog)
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
            if target:
                target.name = name_var.get().strip()
                target.prefix = prefix
                target.host_suffix = suffix
                target.port = port
                target.enabled = enabled_var.get()
            else:
                target = Device(
                    id="device_" + uuid.uuid4().hex[:10], host_suffix=suffix,
                    name=name_var.get().strip(), prefix=prefix, port=port,
                    enabled=enabled_var.get())
                self.devices.append(target)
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

    def _settings_dialog(self):
        if self._settings_win is not None and self._settings_win.winfo_exists():
            self._settings_win.lift()
            self._settings_win.focus_set()
            return
        dialog = tk.Toplevel(self.root)
        self._settings_win = dialog
        dialog.title("设置")
        dialog.geometry("460x360")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.focus_set()
        dialog.protocol("WM_DELETE_WINDOW",
                        lambda: self._close_dialog(dialog, "_settings_win"))
        frame = ttk.Frame(dialog, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="同名文件冲突策略").pack(anchor=tk.W)
        policy_labels = [label for label, _ in CONFLICT_POLICIES]
        current_policy = getattr(
            self.config_manager, "conflict_policy",
            self.config_manager.settings.get("conflict_policy", "rename"))
        current_label = next((label for label, value in CONFLICT_POLICIES
                              if value == current_policy), policy_labels[0])
        policy_combo = ttk.Combobox(frame, values=policy_labels, state="readonly")
        policy_combo.set(current_label)
        policy_combo.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(frame, text="重命名：在文件名后加 (1)；覆盖：直接替换；跳过：不传这个文件。",
                  style="CardTitle.TLabel", wraplength=400, justify=tk.LEFT).pack(anchor=tk.W, pady=(0, 12))
        ttk.Label(frame, text="最大并行传输 (1–8)").pack(anchor=tk.W)
        parallel_var = tk.StringVar(
            value=str(self.config_manager.runtime_settings["max_parallel_transfers"]))
        ttk.Entry(frame, textvariable=parallel_var).pack(fill=tk.X, pady=(0, 10))
        ttk.Label(frame, text="界面刷新间隔毫秒 (60–1000)").pack(anchor=tk.W)
        interval_var = tk.StringVar(
            value=str(self.config_manager.runtime_settings["progress_ui_interval_ms"]))
        ttk.Entry(frame, textvariable=interval_var).pack(fill=tk.X, pady=(0, 10))

        def save():
            label = policy_combo.get()
            value = next((v for l, v in CONFLICT_POLICIES if l == label), "rename")
            # Core API: validated attribute (save() persists it); the
            # engine gets the same value so uploads honour the policy.
            set_policy = getattr(self.config_manager, "set_conflict_policy", None)
            if callable(set_policy):
                set_policy(value)
            else:
                self.config_manager.settings["conflict_policy"] = value
            engine_set_policy = getattr(self.engine, "set_conflict_policy", None)
            if callable(engine_set_policy):
                engine_set_policy(value)
            raw = {"max_parallel_transfers": parallel_var.get().strip(),
                   "progress_ui_interval_ms": interval_var.get().strip()}
            validated = self.config_manager._validated_runtime_settings(raw)
            self.config_manager.runtime_settings = validated
            self.engine.apply_runtime(validated["max_parallel_transfers"],
                                      validated["progress_ui_interval_ms"])
            self._save_config_now()
            self._close_dialog(dialog, "_settings_win")
            self._notify(f"设置已保存：冲突策略为{label}")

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
        # Load in a worker thread so the UI never blocks on wait_loaded.
        threading.Thread(target=self._load_history_worker, args=(device_id,),
                         daemon=True).start()

        def export_csv():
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

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(btns, text="清空历史",
                   command=self._clear_history_and_close).pack(side=tk.LEFT)
        ttk.Button(btns, text="导出 CSV", command=export_csv).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="关闭",
                   command=lambda: self._close_dialog(win, "_history_win")).pack(side=tk.RIGHT)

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
        import datetime
        for index, rec in enumerate(records):
            dt = datetime.datetime.fromtimestamp(rec.timestamp).strftime("%Y-%m-%d %H:%M:%S")
            tree.insert("", tk.END, iid=str(index),
                        values=(dt, "上传" if rec.direction == "upload" else "下载",
                                rec.device_name, rec.file_name,
                                format_size(rec.size), rec.status, rec.error))
        if not records:
            tree.insert("", tk.END, iid="empty",
                        values=("暂无历史记录", "", "", "", "", "", ""))

    def _on_history_double_click(self, event):
        tree = self._history_tree
        if tree is None:
            return
        item_id = tree.identify_row(event.y)
        if not item_id or item_id in ("loading", "empty", "load_error"):
            return
        try:
            rec = self._history_records[int(item_id)]
        except (ValueError, IndexError):
            return
        if rec.error:
            show_error_details(self.root, "历史记录错误详情",
                               compact_error(Exception(rec.error)), rec.error)

    def _clear_history_and_close(self):
        if messagebox.askyesno("清空历史", "确定要清空所有传输历史记录吗？",
                               parent=self._history_win):
            self.history_manager.clear_all()
            if self._history_win is not None and self._history_win.winfo_exists():
                self._close_dialog(self._history_win, "_history_win")

    # -- close ----------------------------------------------------------------------
    def on_close(self):
        if self._closing:
            return
        self._closing = True
        # Save first (including window geometry), then cancel timers.
        try:
            self.config_manager.settings["window_geometry"] = self.root.geometry()
        except tk.TclError:
            pass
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
