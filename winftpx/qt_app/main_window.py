# -*- coding: utf-8 -*-
"""PySide6 main window (v3).

Selection UX (the main complaint in v3):
- Clicking ANYWHERE on a queue/remote row toggles its checkbox — the
  tiny checkbox is no longer the only target. cellClicked on col 0
  returns (Qt already toggled it); other columns flip col 0, which
  flows through the existing itemChanged handlers. Double-click
  therefore toggles twice (net zero) and must NOT toggle again.
- Devices use custom setItemWidget rows (QCheckBox + labels);
  QCheckBox.toggled is the sole check entry. Clicking the row (not
  the checkbox) toggles the checkbox via the row widget's
  mousePressEvent; clicking the checkbox itself toggles it once.
  Checking a device activates it; unchecking never activates.
- Big indicators (22px, theme.py), row height 36, col 0 width 56.
  Space toggles the current row, Ctrl+A checks all VISIBLE rows,
  Delete removes checked queue items (with confirm). Header col 0
  toggles select-all. Checked rows are painted ROW_SELECTED across
  the whole row. Summary shows "已勾选 N 个文件".
- Folder transfer: "添加文件夹" / drag a folder keeps the folder
  structure (LocalFileItem.remote_rel_path); queue shows the relative
  path. Remote folders can be entered (double-click), browsed with
  breadcrumbs, downloaded whole, created and deleted.

Other v3 fixes vs v2: tables are non-editable, remote checks survive
refreshes, device checks/active survive list rebuilds, runtime
settings (TTL / history flush) are actually applied, scan is
re-entrancy guarded, all timers stop on close, auto-activation only
once at startup, set-all only touches visible rows, progress uses the
percent passed by the engine (not the mutable task.transferred),
Send button sits with the queue actions, done files can be resent,
toast is a queue (max 3), status bar shows total progress, window
geometry is remembered (QSettings), queue has its own search box.

v4 additions: LAN scan for FTP servers (device panel), pause/resume
(queue context menu + pause-all/resume-all, task.transferred kept
as the resume offset), remote rename (context menu, via
engine.rename_remote), file-type icons in the name column
(QFileIconProvider, cached by extension), Ctrl+V pastes clipboard
file URLs into the queue, and the active device's last remote
directory is remembered (Device.last_remote_dir, restored when the
device becomes active, root fallback if listing it fails).

v5 additions: FTP account login (device dialog username/password),
queue persistence (engine save/load_queue_to_disk, missing files
shown as "待注意"), real LAN-scan progress (on_progress, no inspect
probe), remote-list failure shown as "加载失败，点我重试" (not "此
文件夹为空"), retry-all-failed, device online state + last-seen time
(offline devices greyed out), global speed limit, verified-task
"已校验" display, failure classification hints, retry/backoff
settings, remote image thumbnails (on-demand, cached), remembered
sort/column widths, follow-system-theme.

v6 additions: queue restore rebuilds rows from the engine's own
restored tasks (local_file_id is the row id, task_ids mounted — no
orphan rows, restore → resume → done works end to end); close saves
before shutdown so in-flight tasks survive; remote batch rename /
move-to-folder / recursive search / per-task conflict override /
trash-before-delete with restore; auto-resume of disconnected tasks
when a device comes back online; tray notification on batch
completion; device groups / pins / notes; queue status filter;
per-task live speed; pre-transfer size estimate; free-space display
("未知" when the server cannot say); scan remembers recent prefixes.
All v6 core methods are called directly.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import (
    QFileInfo, QObject, QSize, Qt, QTimer, Signal, QEvent, QSettings, QUrl,
)
from PySide6.QtGui import (
    QBrush, QColor, QDesktopServices, QDragEnterEvent, QDropEvent, QIcon,
    QImage, QPixmap,
)
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QCheckBox, QComboBox, QDialog,
    QFileDialog, QFileIconProvider, QFrame, QHBoxLayout, QInputDialog,
    QLabel, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QSplitter, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget, QLineEdit,
    QStyle, QSystemTrayIcon,
)

from ..config import ConfigManager, LOCAL_ROOT, REMOTE_ROOT
from ..ftp_client import FTPConnectionManager
from ..history import HistoryManager
from ..logging_setup import debug_log
from ..models import Device, LocalFileItem, RemoteFile, TransferTask
from ..theme import palette, qt_stylesheet
from ..transfer import TransferEngine
from .. import utils as _core_utils
from ..utils import (
    classify_error, compact_error, display_error, format_eta, format_size,
    format_speed, get_file_type, format_remote_time, format_percent,
    normalise_path_key,
)
from .dialogs import (
    BatchRenameDialog, ClickableLabel, DeviceDialog, HistoryDialog,
    ImagePreviewDialog, LanScanDialog, LogViewerDialog, MoveRemoteDialog,
    PrefixDialog, RemoteSearchDialog, RuntimeSettingsDialog, TrashDialog,
    show_error_details,
)

DEVICE_NAME_HINTS = ["android", "swiftp", "swftp", "primitive ftpd",
                     "ftpserver", "ftp server"]
MAX_DROP_FILES = 5000

QUEUE_HEADERS = ["选择", "文件名", "大小", "状态", "进度", "错误信息"]
REMOTE_HEADERS = ["选择", "文件名", "大小", "修改时间", "类型"]
STATUS_TEXT = {"pending": "待发送", "uploading": "上传中", "done": "完成",
               "failed": "失败", "attention": "待确认", "canceled": "已取消",
               "skipped": "已跳过", "paused": "已暂停"}
CONFLICT_LABELS = {"rename": "重命名", "overwrite": "覆盖", "skip": "跳过",
                   # v7 B-M6: only overwrite when the local file is
                   # newer. The core accepts it from v7; with an older
                   # core _apply_conflict_policy() reads the value back
                   # and reverts with a notice when it was refused.
                   "newer": "仅更新较新"}

# v7 C-S3: remote file-type filter (stacks with the name filter;
# folders always stay visible so navigation is never blocked).
REMOTE_TYPE_FILTERS = {
    "image": {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"},
    "video": {".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv"},
    "apk": {".apk"},
    "doc": {".txt", ".pdf", ".doc", ".docx", ".xls", ".xlsx",
            ".ppt", ".pptx", ".md"},
}

# v7 C-S1: full-size preview cache cap (oldest first out).
PREVIEW_CACHE_MAX_BYTES = 200 * 1024 * 1024
# v7 B-M5/D-P2-7: trash pruning defaults (core v7 contract).
TRASH_DEFAULT_MAX_AGE_DAYS = 30
TRASH_DEFAULT_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
# v7 M1: stall watchdog default, seconds (core v7 contract).
STALL_TIMEOUT_DEFAULT_SECONDS = 30

# v5 S9: remote image thumbnails — extensions fetched on demand,
# at most this many per listing, files bigger than this are skipped.
THUMB_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
THUMB_MAX_FILES = 30
THUMB_MAX_BYTES = 25 * 1024 * 1024
THUMB_SIZE = 96
THUMB_CACHE_MAX_FILES = 500


def _rel_display(item: LocalFileItem) -> str:
    """Relative path under the remote root, or plain filename."""
    rel = item.remote_rel_path or ""
    return rel.replace("\\", "/") if rel else Path(item.path).name


def _set_rel(item: LocalFileItem, rel: str) -> None:
    item.remote_rel_path = rel.replace("\\", "/")


class UiBridge(QObject):
    """Worker threads call ``bridge.invoke.emit(fn)``; ``fn`` runs on
    the Qt GUI thread via a queued signal. The engine never touches
    a widget directly."""
    invoke = Signal(object)

    def __init__(self):
        super().__init__()
        self.invoke.connect(self._run, Qt.QueuedConnection)

    def _run(self, fn):
        try:
            fn()
        except Exception as exc:
            debug_log(f"UI 回调异常: {exc!r}")


class _DeviceRowWidget(QWidget):
    """One device row: checkbox + name/address/status labels.

    Clicking the row (labels / background) toggles the checkbox.
    Clicking the checkbox itself is handled by the checkbox, so this
    handler does not fire for it (the child accepts the event first)
    and there is no double toggle.
    """

    def __init__(self, checkbox: QCheckBox, parent=None):
        super().__init__(parent)
        self._checkbox = checkbox

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._checkbox.isEnabled():
            self._checkbox.setChecked(not self._checkbox.isChecked())
            event.accept()
            return
        super().mousePressEvent(event)


class MainWindow(QMainWindow):
    def __init__(self, config_manager: ConfigManager, data_dir: Path):
        super().__init__()
        # v8 C-S9: startup measurement only — log how long the heavy
        # init steps take, no behaviour change. (Core-side conclusion
        # is the same: measure first, optimise only if a step is
        # actually slow.)
        _startup_t0 = time.monotonic()
        self.config_manager = config_manager
        self.data_dir = Path(data_dir)
        self.devices: List[Device] = config_manager.load()
        self.connections = FTPConnectionManager(self.devices)
        runtime = config_manager.runtime_settings
        self.history_manager = HistoryManager(
            data_dir / "transfer_history.json",
            flush_delay_seconds=runtime["history_flush_delay_ms"] / 1000.0)
        self.bridge = UiBridge()
        # Conflict policy (v3 core): passed to the engine at
        # construction; later changes go through set_conflict_policy().
        self._conflict_policy = str(
            config_manager.conflict_policy
            or config_manager.settings.get("conflict_policy", "rename")
            or "rename")
        if self._conflict_policy not in CONFLICT_LABELS:
            self._conflict_policy = "rename"
        self.engine = TransferEngine(
            self.connections, self.history_manager,
            post_to_ui=self.bridge.invoke.emit,
            max_parallel=runtime["max_parallel_transfers"],
            progress_interval_ms=runtime["progress_ui_interval_ms"],
            conflict_policy=self._conflict_policy)
        self.engine.on_task_started = self._on_task_started
        self.engine.on_task_progress = self._on_task_progress
        self.engine.on_task_finished = self._on_task_finished
        self.engine.on_remote_operation = self._on_remote_operation
        self._apply_runtime_settings(runtime)
        # v7 D-P2-7: the stall watchdog timeout from settings must
        # reach the engine at startup too, not only when the settings
        # dialog is applied (otherwise a restart silently resets it
        # to the core default). Same hasattr guard as the dialog path.
        if hasattr(self.engine, "stall_timeout_seconds"):
            try:
                self.engine.stall_timeout_seconds = int(
                    self.config_manager.stall_timeout_seconds
                    or STALL_TIMEOUT_DEFAULT_SECONDS)
            except (TypeError, ValueError):
                pass

        self._closing = False
        self._settings = QSettings("WinFTPx", "WinFTPx")

        self.device_status: Dict[str, str] = {}
        self.device_checked: Dict[str, bool] = {}
        self.device_widgets: Dict[str, dict] = {}
        self.active_device_id: Optional[str] = None
        self.current_remote_dir = REMOTE_ROOT
        self.remote_files: List[RemoteFile] = []
        self.file_checked: Dict[str, bool] = {}
        self.local_files: List[LocalFileItem] = []
        self._last_dir = str(config_manager.settings.get("last_dir") or LOCAL_ROOT)
        self._probing: set = set()
        self._auto_activated_done = False
        self._signal_block_depth: Dict[int, int] = {}
        # v5 S10: remembered remote sort (restored from QSettings).
        self._remote_sort_key: Optional[str] = None
        self._remote_sort_reverse = False
        try:
            _sort_key = self._settings.value("remoteSortKey", None)
            if isinstance(_sort_key, str) and _sort_key:
                self._remote_sort_key = _sort_key
            self._remote_sort_reverse = bool(
                self._settings.value("remoteSortReverse", False, type=bool))
        except Exception:
            pass
        self._row_selected_color = QColor(palette(config_manager.theme_dark)["ROW_SELECTED"])

        # File-type icons (v4): one QFileIconProvider, icons cached by
        # extension so a 1000-row list does not re-create them.
        self._icon_provider = QFileIconProvider()
        self._icon_cache: Dict[str, QIcon] = {}
        # QFileIconProvider returns a null icon for files that do not
        # exist (remote files only exist on the phone), so one empty
        # probe file per extension stands in for them.
        self._icon_probe_dir = Path(tempfile.mkdtemp(prefix="winftpx-icons-"))
        self._lan_scan_dialog = None
        # v5: throttle device-list rebuilds while a LAN scan keeps
        # finding servers (one rebuild 400 ms after the last find,
        # plus one at scan finish) instead of one per found device.
        self._lan_scan_first_found = False
        self._device_rebuild_timer = QTimer(self)
        self._device_rebuild_timer.setSingleShot(True)
        self._device_rebuild_timer.timeout.connect(self._rebuild_device_list)
        # v5 M5: a failed remote listing is a distinct state from an
        # empty directory ("加载失败，点我重试", clickable).
        self._remote_load_failed = False
        # v5 S1: local file ids whose transfer was verified.
        self._verified_items: set = set()
        # v5 S9: remote image thumbnails, on-demand + local cache.
        self._thumb_cache_dir = self.data_dir / "thumb_cache"
        try:
            self._thumb_cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        self._thumb_gen = 0
        self._thumb_stop = threading.Event()
        # v6 P1-5: how many thumbnail workers are currently alive
        # (0 or 1) — _on_task_started waits for it to reach 0.
        self._thumb_running = 0
        # v5 S10: follow the OS light/dark setting.
        self._follow_system_theme = bool(
            config_manager.settings.get("follow_system_theme", False))
        self._system_theme_connected = False
        # Overall-progress bookkeeping for pause/resume (v4): a resumed
        # task re-emits started, so its bytes must be counted once.
        self._running_task_ids: set = set()
        self._counted_task_ids: set = set()

        # Toast queue (max 3, shown one after another).
        self._toast_queue: List[Tuple[str, int]] = []
        self._toast_showing = False
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(self._on_toast_timeout)

        # Overall (total) progress, shown in the status bar.
        self._task_bytes: Dict[str, int] = {}
        self._overall = {"total_bytes": 0, "task_count": 0, "done_count": 0,
                         "active": 0, "started_at": 0.0}
        # v6 M10: set once a batch's completion notification fired, so
        # one batch notifies once (reset in _reset_overall).
        self._overall_notified = False
        # v6 S6: last reported live speed per task (shown in the queue
        # progress cell next to the percent).
        self._task_speeds: Dict[str, float] = {}
        # v6 M9: was this device offline the last time we looked?
        # A probe that flips offline -> online triggers the
        # disconnected-task auto-resume.
        self._device_was_offline: Dict[str, bool] = {}
        # v6 M1: devices whose remote *.uploading temps were already
        # swept once this session (sweep runs on first probe-ok).
        self._stale_temp_swept: set = set()
        # v6 S5: queue status filter (None = all statuses).
        self._queue_filter_status: Optional[str] = None
        # v6 M6: recursive remote search on/off; S1: free-space text.
        self._remote_search_recursive = False
        self._free_space_text = "手机剩余空间：未知"
        self._free_space_bytes: Optional[int] = None
        self._tray: Optional[QSystemTrayIcon] = None
        # v7 B-M2: download target dir, remembered across runs
        # (settings["last_download_dir"], default LOCAL_ROOT).
        self._download_dir = str(
            config_manager.settings.get("last_download_dir") or LOCAL_ROOT)
        # v7 B-M9: device ids imported without a password — their
        # rows carry a "需补密码" marker until one is filled in.
        self._devices_need_password: set = set()
        # v7 C-S1: full-size preview cache (capped, oldest first out).
        self._preview_cache_dir = self.data_dir / "preview_cache"
        try:
            self._preview_cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        # v7 D-P2-3/D-P2-4: the in-flight batch rename/move — while
        # set, per-item callbacks accumulate instead of refreshing
        # the table and toasting one by one.
        self._remote_batch: Optional[dict] = None
        # v7 C-S3: remote file-type filter key ("all" = no filter).
        self._remote_type_filter = "all"
        # v8 A-U2: re-entrancy guard for the upload/download entry
        # points — a second click landing inside the thumbnail-stop
        # event pump must not enqueue the same batch twice.
        self._enqueue_busy = False
        # v8 B-M4: device-list filter text (name / note / group).
        self._device_filter_text = ""
        # v8 B-M5: (host, port) pairs known before the current scan,
        # and device ids this scan discovered (session only).
        self._scan_known_keys: set = set()
        self._scan_new_device_ids: set = set()
        # v8 B-M8: only offer the backup restore once per session.
        self._backup_restore_offered = False
        # v8 C-S1: when each task was paused (monotonic-ish wall
        # time) — a paused task whose server temp is about to expire
        # gets a "断点将失效" marker and a warning before resume.
        self._paused_since: Dict[str, float] = {}
        # v8 C-S3: cached folder sizes for the checked-total label
        # (key: rel path) + whether a sizing worker is running.
        self._checked_folder_sizes: Dict[str, tuple] = {}
        self._checked_total_busy = False

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self._apply_remote_filter)
        self._queue_search_timer = QTimer(self)
        self._queue_search_timer.setSingleShot(True)
        self._queue_search_timer.timeout.connect(self._apply_queue_filter)
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._save_config_now)
        self._remote_refresh_timer = QTimer(self)
        self._remote_refresh_timer.setSingleShot(True)
        self._remote_refresh_timer.timeout.connect(self.refresh_active_device)
        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.timeout.connect(self._auto_refresh_tick)
        # v5 S10: remembered column widths (debounced save).
        self._col_width_timer = QTimer(self)
        self._col_width_timer.setSingleShot(True)
        self._col_width_timer.timeout.connect(self._save_column_widths)

        self.setWindowTitle("Windows FTP 文件传输")
        self.resize(1360, 880)
        self.setMinimumSize(1100, 700)
        self.setAcceptDrops(True)
        LOCAL_ROOT.mkdir(parents=True, exist_ok=True)

        self._build_ui()
        _t_ui = time.monotonic()
        self._apply_theme(config_manager.theme_dark, save=False)
        geometry = self._settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        window_state = self._settings.value("windowState")
        if window_state is not None:
            self.restoreState(window_state)
        self._rebuild_device_list()
        self._rebuild_queue_table()
        # v5 M2: restore the persisted queue (pending + paused tasks)
        # before the first summary/empty-state update.
        self._restore_queue_from_disk()
        _t_queue = time.monotonic()
        # v5 M10: apply the persisted global speed limit.
        self._apply_speed_limit(self._speed_limit_kbps())
        # v5 S7: apply the persisted retry policy the same way.
        _dl, _ul, _backoff = self._retry_settings_from_config()
        self._apply_retry_settings(_dl, _ul, _backoff)
        # v5 S10: column widths remembered from the last run.
        self._restore_column_widths()
        # v5 S10: follow the OS theme when the user asked for it.
        self._apply_follow_system_theme()
        self._update_summary()
        self._update_empty_states()
        # v8 C-S9: startup timings (measure only).
        debug_log(
            f"启动耗时：建 UI {(_t_ui - _startup_t0) * 1000:.0f} ms，"
            f"设备列表+队列恢复 {(_t_queue - _t_ui) * 1000:.0f} ms，"
            f"总计 {(time.monotonic() - _startup_t0) * 1000:.0f} ms")

        if config_manager.load_warning:
            QMessageBox.warning(self, "配置恢复", config_manager.load_warning)
        self._setup_tray()
        QTimer.singleShot(300, self.scan_all_devices)
        self._auto_refresh_timer.start(30000)
        # v8 B-M8: offer a backup restore AFTER the window is shown
        # (never a modal during construction — offscreen smoke tests
        # would hang on it). Only fires when the main config file
        # could not be read and a usable backup exists.
        QTimer.singleShot(0, self._maybe_offer_config_backup_restore)

    def _setup_tray(self):
        """v6 M10: system-tray icon for completion notifications.
        No tray on this desktop (offscreen / headless) → None, and
        notifications fall back to the in-app toast."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = QApplication.instance().windowIcon()
        if icon.isNull():
            icon = self.style().standardIcon(QStyle.SP_ComputerIcon)
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip("WinFTPx — Windows FTP 文件传输")
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show()
            self.raise_()
            self.activateWindow()

    def _notify_completion(self, text: str):
        """v6 M10: batch finished — tray balloon when there is a
        tray, otherwise the normal toast."""
        if self._tray is not None:
            try:
                self._tray.showMessage("WinFTPx", text,
                                       QSystemTrayIcon.Information, 5000)
                return
            except Exception as exc:
                debug_log(f"托盘通知失败: {exc!r}")
        self._notify(text, 6000)

    def _completion_sound_enabled(self) -> bool:
        """v8 C-S5: settings["completion_sound"], default off."""
        try:
            return bool(self.config_manager.settings.get(
                "completion_sound", False))
        except Exception:
            return False

    def _play_completion_sound(self):
        """One short beep. Split out so tests can spy on the trigger
        — the VM can verify the trigger fires, not the sound itself
        (that needs real Windows speakers)."""
        try:
            QApplication.beep()
        except Exception as exc:
            debug_log(f"提示音失败: {exc!r}")

    # ------------------------------------------------------------------
    # Signals-blocking helper (nesting-safe: only the outermost call
    # actually unblocks — v2's inner blockSignals(False) undid the
    # outer block mid-rebuild).
    # ------------------------------------------------------------------
    @contextmanager
    def _signals_blocked(self, widget):
        key = id(widget)
        depth = self._signal_block_depth.get(key, 0)
        if depth == 0:
            widget.blockSignals(True)
        self._signal_block_depth[key] = depth + 1
        try:
            yield
        finally:
            depth = self._signal_block_depth[key] - 1
            self._signal_block_depth[key] = depth
            if depth <= 0:
                widget.blockSignals(False)
                self._signal_block_depth.pop(key, None)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(10, 10, 10, 8)

        header = QHBoxLayout()
        title = QLabel("Windows FTP")
        title.setObjectName("title")
        header.addWidget(title)
        header.addStretch()
        self.scan_btn = QPushButton("扫描设备")
        self.scan_btn.clicked.connect(self.scan_all_devices)
        header.addWidget(self.scan_btn)
        self.menu_btn = QPushButton("菜单")
        self.menu_btn.clicked.connect(self._show_main_menu)
        header.addWidget(self.menu_btn)
        self.theme_btn = QPushButton("深色模式")
        self.theme_btn.clicked.connect(self.toggle_theme)
        header.addWidget(self.theme_btn)
        outer.addLayout(header)

        self.summary_label = QLabel("正在准备工作区……")
        self.summary_label.setObjectName("subtitle")
        outer.addWidget(self.summary_label)
        self.toast_label = QLabel("")
        self.toast_label.setObjectName("subtitle")
        outer.addWidget(self.toast_label)

        splitter = QSplitter(Qt.Horizontal)
        outer.addWidget(splitter, 1)

        # -- left: devices ---------------------------------------------
        device_card = QFrame()
        device_card.setObjectName("card")
        dl = QVBoxLayout(device_card)
        dhead = QHBoxLayout()
        dhead.addWidget(QLabel("设备书签"))
        add_dev = QPushButton("+")
        add_dev.setFixedWidth(36)
        add_dev.clicked.connect(lambda: self._device_dialog(None))
        dhead.addWidget(add_dev)
        dl.addLayout(dhead)
        self.device_summary_label = QLabel("可勾选多个目标设备")
        self.device_summary_label.setObjectName("cardTitle")
        dl.addWidget(self.device_summary_label)
        # v8 B-M4: filter the device list by name / note / group.
        # Filtering never changes checks or the active device.
        self.device_search_entry = QLineEdit()
        self.device_search_entry.setPlaceholderText("搜索设备（名称/备注/分组）…")
        self.device_search_entry.textChanged.connect(self._on_device_search_changed)
        dl.addWidget(self.device_search_entry)
        dact = QHBoxLayout()
        for text, fn in [("全选", lambda: self.select_all_devices(True)),
                         ("清空", lambda: self.select_all_devices(False)),
                         ("刷新", self.scan_all_devices)]:
            b = QPushButton(text)
            b.clicked.connect(fn)
            dact.addWidget(b)
        dl.addLayout(dact)
        self.lan_scan_btn = QPushButton("扫描局域网 FTP")
        self.lan_scan_btn.clicked.connect(self._open_lan_scan)
        dl.addWidget(self.lan_scan_btn)
        self.device_empty_label = QLabel("还没有设备 — 点 + 添加设备，或点“扫描设备”。")
        self.device_empty_label.setObjectName("cardTitle")
        self.device_empty_label.setWordWrap(True)
        dl.addWidget(self.device_empty_label)
        self.device_list = QListWidget()
        self.device_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.device_list.customContextMenuRequested.connect(self._device_context_menu)
        dl.addWidget(self.device_list, 1)
        splitter.addWidget(device_card)

        # -- middle: local queue ----------------------------------------
        queue_card = QFrame()
        queue_card.setObjectName("card")
        ql = QVBoxLayout(queue_card)
        qhead = QHBoxLayout()
        qhead.addWidget(QLabel("本地待发送"))
        self.send_btn = QPushButton("⬆ 发送")
        self.send_btn.setObjectName("accent")
        self.send_btn.clicked.connect(self.upload_from_queue)
        for text, fn in [("添加", self.add_local_files),
                         ("添加文件夹", self.add_local_folder),
                         ("全选", lambda: self.set_all_queue_checked(True)),
                         ("移除", self.remove_selected_local_files),
                         ("重试", self.retry_failed_local_files),
                         ("全部重试", self._retry_all_failed),
                         ("全部暂停", self._pause_all_tasks),
                         ("全部继续", self._resume_all_tasks)]:
            b = QPushButton(text)
            b.clicked.connect(fn)
            qhead.addWidget(b)
        qhead.addWidget(self.send_btn)
        ql.addLayout(qhead)
        self.queue_summary_label = QLabel("将文件加入队列后，勾选项目并发送到已选设备。")
        self.queue_summary_label.setObjectName("subtitle")
        ql.addWidget(self.queue_summary_label)
        ql.addWidget(QLabel(f"本地目录：{LOCAL_ROOT}"))
        qsearch = QHBoxLayout()
        qsearch.addWidget(QLabel("搜索"))
        self.queue_search_entry = QLineEdit()
        self.queue_search_entry.setPlaceholderText("按文件名过滤队列…")
        self.queue_search_entry.textChanged.connect(
            lambda: self._queue_search_timer.start(200))
        qsearch.addWidget(self.queue_search_entry)
        # v6 S5: filter the queue by task status.
        qsearch.addWidget(QLabel("状态"))
        self.queue_status_combo = QComboBox()
        self.queue_status_combo.addItem("全部状态", None)
        for label, status in [("待发送", "pending"), ("上传中", "uploading"),
                              ("已暂停", "paused"), ("失败", "failed"),
                              ("待确认", "attention"), ("完成", "done"),
                              ("已跳过", "skipped")]:
            self.queue_status_combo.addItem(label, status)
        self.queue_status_combo.currentIndexChanged.connect(
            self._on_queue_filter_changed)
        qsearch.addWidget(self.queue_status_combo)
        ql.addLayout(qsearch)
        self.queue_empty_label = QLabel(
            "队列为空 — 把文件或文件夹拖到这里，或点“添加”/“添加文件夹”。")
        self.queue_empty_label.setObjectName("cardTitle")
        self.queue_empty_label.setWordWrap(True)
        ql.addWidget(self.queue_empty_label)
        self.queue_table = QTableWidget(0, len(QUEUE_HEADERS))
        self.queue_table.setHorizontalHeaderLabels(QUEUE_HEADERS)
        _qh = self.queue_table.horizontalHeaderItem(0)
        if _qh is not None:
            _qh.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            _qh.setCheckState(Qt.Unchecked)
        self.queue_table.setAlternatingRowColors(True)
        self.queue_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.queue_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.queue_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.queue_table.verticalHeader().setDefaultSectionSize(36)
        self.queue_table.horizontalHeader().setStretchLastSection(True)
        self.queue_table.setColumnWidth(0, 56)
        self.queue_table.setColumnWidth(1, 260)
        self.queue_table.setColumnWidth(2, 80)
        self.queue_table.setColumnWidth(3, 80)
        self.queue_table.setColumnWidth(4, 70)
        self.queue_table.itemChanged.connect(self._on_queue_checked)
        self.queue_table.cellClicked.connect(self._on_queue_cell_clicked)
        self.queue_table.cellDoubleClicked.connect(self._on_queue_double_clicked)
        self.queue_table.horizontalHeader().sectionClicked.connect(
            self._on_queue_header_clicked)
        self.queue_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.queue_table.customContextMenuRequested.connect(self._queue_context_menu)
        self.queue_table.installEventFilter(self)
        # v8 C-S4: drag rows to reorder the queue (same move_task
        # contract as the menu/shortcuts; Tk does not get this).
        self.queue_table.setDragEnabled(True)
        self.queue_table.setAcceptDrops(True)
        self.queue_table.setDragDropMode(QAbstractItemView.InternalMove)
        self.queue_table.setDefaultDropAction(Qt.MoveAction)
        self.queue_table.model().rowsMoved.connect(self._on_queue_rows_moved)
        ql.addWidget(self.queue_table, 1)
        splitter.addWidget(queue_card)

        # -- right: remote files ----------------------------------------
        remote_card = QFrame()
        remote_card.setObjectName("card")
        rl = QVBoxLayout(remote_card)
        rhead = QHBoxLayout()
        self.active_device_label = QLabel("未选择设备")
        rhead.addWidget(self.active_device_label)
        for text, fn in [("新建文件夹", self._create_remote_folder),
                         ("⬇ 取回", self.download_selected),
                         ("全选", lambda: self.set_all_files(True)),
                         ("刷新", self.refresh_active_device)]:
            b = QPushButton(text)
            if text.startswith("⬇"):
                b.setObjectName("accent")
            b.clicked.connect(fn)
            rhead.addWidget(b)
        rl.addLayout(rhead)
        # Breadcrumb: back button + clickable path segments.
        crumb = QHBoxLayout()
        self.back_btn = QPushButton("← 返回上级")
        self.back_btn.clicked.connect(self._go_remote_parent)
        crumb.addWidget(self.back_btn)
        self.breadcrumb_layout = QHBoxLayout()
        crumb.addLayout(self.breadcrumb_layout, 1)
        rl.addLayout(crumb)
        rctx = QHBoxLayout()
        self.remote_path_label = QLabel(f"远程目录：{REMOTE_ROOT}")
        rctx.addWidget(self.remote_path_label)
        # v6 S1: phone free space ("未知" when the server cannot say).
        self.free_space_label = QLabel(self._free_space_text)
        self.free_space_label.setObjectName("cardTitle")
        rctx.addWidget(self.free_space_label)
        # v8 C-S3: total size of the checked remote entries (folders
        # measured with folder_size; "正在统计…" while a worker runs).
        self.checked_total_label = QLabel("")
        self.checked_total_label.setObjectName("cardTitle")
        rctx.addWidget(self.checked_total_label)
        rctx.addStretch()
        rctx.addWidget(QLabel("搜索"))
        self.search_entry = QLineEdit()
        self.search_entry.setFixedWidth(160)
        self.search_entry.setPlaceholderText("当前目录内筛选…")
        self.search_entry.textChanged.connect(
            lambda: self._search_timer.start(200))
        rctx.addWidget(self.search_entry)
        # v6 M6: search the whole remote tree, not just this folder.
        self.search_all_check = QCheckBox("搜全部子目录")
        self.search_all_check.setToolTip(
            "勾选后按回车，在整棵远程目录树里按文件名搜索")
        self.search_all_check.toggled.connect(
            lambda checked: self.search_entry.setPlaceholderText(
                "搜全部子目录，按回车搜索…" if checked else "当前目录内筛选…"))
        rctx.addWidget(self.search_all_check)
        # v7 C-S7: match the folder path too, not just the file name.
        self.search_path_check = QCheckBox("含路径")
        self.search_path_check.setToolTip(
            "勾选后，全目录搜索同时匹配文件所在的路径")
        rctx.addWidget(self.search_path_check)
        # v7 C-S3: filter by file type — stacks with the name filter;
        # folders always stay visible so navigation is never blocked.
        self.remote_type_combo = QComboBox()
        for label, key in [("全部类型", "all"), ("图片", "image"),
                           ("视频", "video"), ("安装包", "apk"),
                           ("文档", "doc")]:
            self.remote_type_combo.addItem(label, key)
        self.remote_type_combo.currentIndexChanged.connect(
            self._on_remote_type_filter_changed)
        rctx.addWidget(self.remote_type_combo)
        self.search_entry.returnPressed.connect(self._on_remote_search_enter)
        rl.addLayout(rctx)
        self.remote_empty_label = ClickableLabel("此文件夹为空")
        self.remote_empty_label.setObjectName("cardTitle")
        # v5 M5: click the failure text to retry the listing.
        self.remote_empty_label.clicked.connect(self._on_remote_empty_clicked)
        rl.addWidget(self.remote_empty_label)
        self.remote_table = QTableWidget(0, len(REMOTE_HEADERS))
        self.remote_table.setHorizontalHeaderLabels(REMOTE_HEADERS)
        _rh = self.remote_table.horizontalHeaderItem(0)
        if _rh is not None:
            _rh.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            _rh.setCheckState(Qt.Unchecked)
        self.remote_table.setAlternatingRowColors(True)
        self.remote_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.remote_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.remote_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.remote_table.verticalHeader().setDefaultSectionSize(36)
        self.remote_table.horizontalHeader().setStretchLastSection(True)
        self.remote_table.horizontalHeader().setSortIndicatorShown(True)
        self.remote_table.setColumnWidth(0, 56)
        self.remote_table.setColumnWidth(1, 260)
        self.remote_table.setColumnWidth(2, 90)
        self.remote_table.setColumnWidth(3, 140)
        self.remote_table.setColumnWidth(4, 80)
        self.remote_table.horizontalHeader().sectionClicked.connect(self._on_remote_header_clicked)
        self.remote_table.itemChanged.connect(self._on_remote_checked)
        self.remote_table.cellClicked.connect(self._on_remote_cell_clicked)
        self.remote_table.cellDoubleClicked.connect(self._on_remote_double_clicked)
        self.remote_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.remote_table.customContextMenuRequested.connect(self._remote_context_menu)
        self.remote_table.installEventFilter(self)
        rl.addWidget(self.remote_table, 1)
        splitter.addWidget(remote_card)
        splitter.setSizes([240, 560, 560])

        # -- bottom: monitor --------------------------------------------
        monitor = QFrame()
        monitor.setObjectName("card")
        ml = QVBoxLayout(monitor)
        mhead = QHBoxLayout()
        mhead.addWidget(QLabel("传输监视器"))
        mhead.addStretch()
        for text, fn in [("本地目录", lambda: self._open_in_explorer(LOCAL_ROOT)),
                         ("历史", lambda: self.show_history(None)),
                         ("回收站", self._open_trash_dialog),
                         ("取消", self.engine.cancel_all)]:
            b = QPushButton(text)
            b.clicked.connect(fn)
            mhead.addWidget(b)
        ml.addLayout(mhead)
        self.transfer_label = QLabel("没有传输任务")
        self.transfer_label.setObjectName("subtitle")
        ml.addWidget(self.transfer_label)
        self.progress = QProgressBar()
        self.progress.setMaximum(100)
        self.progress.setValue(0)
        ml.addWidget(self.progress)
        outer.addWidget(monitor)

        # v5 S10: remember column widths (restored in __init__).
        for table in (self.queue_table, self.remote_table):
            table.horizontalHeader().sectionResized.connect(
                lambda *a: self._col_width_timer.start(500))

        self.statusBar().showMessage("就绪")

    # ------------------------------------------------------------------
    # Keyboard: Space toggles current row, Ctrl+A checks visible rows,
    # Delete (queue) removes checked items. Installed as an event
    # filter on both tables so no QTableWidget subclass is needed.
    # ------------------------------------------------------------------
    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress:
            table = obj if obj in (self.queue_table, self.remote_table) else None
            if table is not None:
                if event.key() == Qt.Key_Space:
                    row = table.currentRow()
                    if row >= 0:
                        self._flip_row_check(table, row)
                    return True
                if event.modifiers() & Qt.ControlModifier and event.key() == Qt.Key_A:
                    self._set_all_visible_checked(table, True)
                    return True
                # v7 B-M7: Ctrl+↑/↓/Home moves the current queue row.
                if obj is self.queue_table and event.modifiers() & Qt.ControlModifier:
                    if event.key() == Qt.Key_Up:
                        self._move_current_queue_row("up")
                        return True
                    if event.key() == Qt.Key_Down:
                        self._move_current_queue_row("down")
                        return True
                    if event.key() == Qt.Key_Home:
                        self._move_current_queue_row("top")
                        return True
                if obj is self.queue_table and event.key() == Qt.Key_Delete:
                    self.remove_selected_local_files()
                    return True
        return super().eventFilter(obj, event)

    def _flip_row_check(self, table, row: int):
        check = table.item(row, 0)
        if check is not None and check.flags() & Qt.ItemIsUserCheckable:
            check.setCheckState(
                Qt.Unchecked if check.checkState() == Qt.Checked else Qt.Checked)

    # ------------------------------------------------------------------
    # File-type icons (v4) — QFileIconProvider, cached by extension.
    # The icon goes on the name-column item (col 1) only, so it never
    # interferes with the checkbox column or row-click toggling.
    # ------------------------------------------------------------------
    def _file_icon(self, name: str, is_dir: bool = False,
                   local_path: Optional[str] = None) -> QIcon:
        if is_dir:
            icon = self._icon_cache.get("__dir__")
            if icon is None:
                icon = self._icon_provider.icon(QFileIconProvider.Folder)
                self._icon_cache["__dir__"] = icon
            return icon
        ext = Path(local_path or name).suffix.lower()
        icon = self._icon_cache.get(ext)
        if icon is None:
            if local_path:
                probe = local_path
            elif ext:
                # Remote file: probe with a real (empty) file of the
                # same extension — QFileIconProvider gives a null icon
                # for a path that does not exist.
                probe = str(self._icon_probe_dir / f"probe{ext}")
                try:
                    Path(probe).touch(exist_ok=True)
                except OSError:
                    probe = ""
            else:
                probe = ""
            if probe:
                icon = self._icon_provider.icon(QFileInfo(probe))
            if icon is None or icon.isNull():
                icon = self._icon_provider.icon(QFileIconProvider.File)
            self._icon_cache[ext] = icon
        return icon

    # ------------------------------------------------------------------
    # Paste to add (v4): Ctrl+V with file URLs on the clipboard adds
    # those files/folders to the queue (same expansion as drag-drop).
    # Text inputs handle Ctrl+V themselves, so this only fires when
    # the focus is on a table / the main window — never hijack a
    # search box or a dialog's paste.
    # ------------------------------------------------------------------
    def keyPressEvent(self, event):
        # v7 C-S9: F5 refreshes the remote listing; Ctrl+F focuses
        # the remote search box. (Ctrl+V paste-add is below.)
        if event.key() == Qt.Key_F5:
            self.refresh_active_device()
            event.accept()
            return
        if event.modifiers() & Qt.ControlModifier and event.key() == Qt.Key_F:
            self.search_entry.setFocus()
            self.search_entry.selectAll()
            event.accept()
            return
        if event.modifiers() & Qt.ControlModifier and event.key() == Qt.Key_V:
            focus = QApplication.focusWidget()
            if focus is not None and isinstance(
                    focus, (QLineEdit, QPlainTextEdit, QTextEdit, QComboBox)):
                super().keyPressEvent(event)
                return
            mime = QApplication.clipboard().mimeData()
            if mime is not None and mime.hasUrls():
                paths = [Path(url.toLocalFile()) for url in mime.urls()
                         if url.toLocalFile()]
                if paths:
                    threading.Thread(
                        target=self._expand_dropped_paths, args=(paths,),
                        daemon=True).start()
                    event.accept()
                    return
        super().keyPressEvent(event)

    def _set_all_visible_checked(self, table, value: bool):
        with self._signals_blocked(table):
            for row in range(table.rowCount()):
                if table.isRowHidden(row):
                    continue
                check = table.item(row, 0)
                if check is not None and check.flags() & Qt.ItemIsUserCheckable:
                    check.setCheckState(Qt.Checked if value else Qt.Unchecked)
        # itemChanged was blocked: sync the models directly.
        if table is self.queue_table:
            for item in self.local_files:
                row = self._queue_row_for_id(item.id)
                if row is not None and not table.isRowHidden(row):
                    item.checked = value
            self._repaint_queue_checked_rows()
        else:
            for row in range(table.rowCount()):
                if table.isRowHidden(row):
                    continue
                name_item = table.item(row, 1)
                if name_item:
                    self.file_checked[name_item.text()] = value
            self._repaint_remote_checked_rows()
        self._update_summary()

    # ------------------------------------------------------------------
    # Theme — one stylesheet swap, no rebuild, debounced save
    # ------------------------------------------------------------------
    def _apply_theme(self, dark: bool, save: bool = True):
        p = palette(dark)
        self._row_selected_color = QColor(p["ROW_SELECTED"])
        QApplication.instance().setStyleSheet(qt_stylesheet(p))
        self.theme_btn.setText("浅色模式" if dark else "深色模式")
        self.config_manager.theme_dark = dark
        self._repaint_checked_rows()
        if save:
            self._save_timer.start(500)

    def toggle_theme(self):
        # A manual toggle opts out of following the system theme.
        if self._follow_system_theme:
            self._follow_system_theme = False
            self.config_manager.settings["follow_system_theme"] = False
        self._apply_theme(not self.config_manager.theme_dark, save=True)
        self._notify("已切换为" + ("深色模式" if self.config_manager.theme_dark else "浅色模式"))

    def _save_config_now(self) -> bool:
        """Save config + queue. Returns False when the config save
        was refused (v8 U-P2-2: the R7 corrupt-guard) — callers that
        show a "saved" message must check this instead of assuming
        success. The queue save still runs either way."""
        saved = True
        try:
            self.config_manager.settings["last_dir"] = self._last_dir
            self.config_manager.settings["last_download_dir"] = \
                self._download_dir
            # v7 B-M2: save() rebuilds settings from the manager's
            # attributes — the attribute must be set too, or the
            # remembered download dir is lost on this very save.
            self.config_manager.last_download_dir = self._download_dir
            self.config_manager.settings["conflict_policy"] = self._conflict_policy
            self.config_manager.save(self.devices)
        except Exception as exc:
            saved = False
            debug_log(f"配置保存失败: {exc!r}")
        # v5 M2: persist the queue (pending + paused tasks) alongside
        # the config.
        try:
            self.engine.save_queue_to_disk()
        except Exception as exc:
            debug_log(f"队列落盘失败: {exc!r}")
        return saved

    def _find_usable_backup(self) -> Optional[Path]:
        """v8 B-M8 fallback: the newest parseable devices.json.bak.N
        next to the config file (bak.1 is the newest rotation slot).
        Prefers the core's ConfigManager.find_usable_backup() when
        it has landed."""
        fn = getattr(self.config_manager, "find_usable_backup", None)
        if callable(fn):
            try:
                found = fn()
            except Exception as exc:
                debug_log(f"查找配置备份失败: {exc!r}")
                found = None
            if found is not None:
                return Path(found)
        try:
            base = Path(self.config_manager.path)
        except Exception:
            return None
        for n in (1, 2, 3):
            candidate = base.with_name(f"{base.name}.bak.{n}")
            try:
                json.loads(candidate.read_text(encoding="utf-8"))
                return candidate
            except Exception:
                continue
        return None

    def _maybe_offer_config_backup_restore(self):
        """v8 B-M8: at startup, when the main config file could not
        be read (load_warning) but a backup is intact, offer to
        restore it. Runs once, only after the window is shown
        (QTimer.singleShot(0, ...) in __init__) — never modal during
        construction, so offscreen smoke tests are not blocked."""
        if self._backup_restore_offered:
            return
        self._backup_restore_offered = True
        if not getattr(self.config_manager, "load_warning", ""):
            return
        backup = self._find_usable_backup()
        if backup is None:
            return
        if QMessageBox.question(
                self, "配置文件损坏，是否用备份恢复？",
                f"主配置文件读取失败（已按默认设置启动）：\n"
                f"{self.config_manager.load_warning}\n\n"
                f"发现完好的备份：{backup.name}，是否用它恢复设备列表？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes) != QMessageBox.Yes:
            return
        try:
            shutil.copyfile(backup, self.config_manager.path)
            # load() returns the device list — assign it, or the
            # window keeps showing the defaults it started with.
            self.devices = self.config_manager.load()
            self.connections.update_devices(self.devices)
            self._rebuild_device_list()
            self._notify(f"已从备份 {backup.name} 恢复配置")
        except Exception as exc:
            debug_log(f"用备份恢复配置失败: {exc!r}")
            QMessageBox.warning(self, "恢复失败", f"无法用备份恢复配置：{compact_error(exc)}")

    def _queue_changed(self):
        """A queue mutation: schedule the debounced save (config +
        v5 queue persistence)."""
        self._save_timer.start(500)

    # ------------------------------------------------------------------
    # v5 helpers
    # ------------------------------------------------------------------
    def _is_busy_error(self, exc: BaseException) -> bool:
        """True when the core refused because the connection is busy
        with a transfer — not a real failure (v5 P1-6)."""
        text = str(exc or "")
        return "正忙" in text or "busy" in text.lower()

    def _classify(self, error_text: str):
        """(category, hint) for an error string, or (None, None) when
        there is nothing to classify (v5 S6)."""
        if not error_text:
            return None, None
        try:
            category, hint = classify_error(Exception(error_text))
            return str(category or ""), str(hint or "")
        except Exception:
            return None, None

    def _speed_limit_kbps(self) -> int:
        # v5 M10: the core ConfigManager keeps this as an attribute
        # (and in settings); the attribute is the source of truth.
        try:
            return max(0, int(self.config_manager.speed_limit_kbps or 0))
        except (TypeError, ValueError):
            return 0

    def _set_speed_limit_kbps(self, kbps: int):
        """Store the limit where the core expects it: the attribute
        and the settings dict, both."""
        kbps = max(0, int(kbps))
        self.config_manager.speed_limit_kbps = kbps
        self.config_manager.settings["speed_limit_kbps"] = kbps

    def _retry_settings_from_config(self):
        """(download_attempts, upload_attempts, backoff_seconds) —
        total attempts, 1 = no retry (core v5 config model)."""
        def _int_attr(value, default):
            try:
                return max(1, min(5, int(value or default)))
            except (TypeError, ValueError):
                return default

        def _float_attr(value, default):
            try:
                return max(0.1, float(value or default))
            except (TypeError, ValueError):
                return default

        return (_int_attr(self.config_manager.retry_download_attempts, 3),
                _int_attr(self.config_manager.retry_upload_attempts, 2),
                _float_attr(self.config_manager.retry_base_seconds, 0.5))

    def _apply_retry_settings(self, download_attempts: int,
                              upload_attempts: int, backoff_seconds: float):
        """v5 S7: persist the retry policy and push it to the engine.
        The core clamps the backoff to >= 0.1 s, so the UI does too."""
        download_attempts = max(1, min(5, int(download_attempts)))
        upload_attempts = max(1, min(5, int(upload_attempts)))
        backoff_seconds = max(0.1, float(backoff_seconds))
        self.config_manager.retry_download_attempts = download_attempts
        self.config_manager.retry_upload_attempts = upload_attempts
        self.config_manager.retry_base_seconds = backoff_seconds
        self.config_manager.settings["retry_download_attempts"] = download_attempts
        self.config_manager.settings["retry_upload_attempts"] = upload_attempts
        self.config_manager.settings["retry_backoff_seconds"] = backoff_seconds
        try:
            self.engine.set_retry_settings(download_attempts,
                                           upload_attempts, backoff_seconds)
        except Exception as exc:
            debug_log(f"设置重试策略失败: {exc!r}")

    def _apply_speed_limit(self, kbps: int):
        """v5 M10: global speed limit (0 = unlimited)."""
        try:
            self.engine.set_speed_limit(max(0, int(kbps)))
        except Exception as exc:
            debug_log(f"设置限速失败: {exc!r}")

    def _system_theme_dark(self) -> Optional[bool]:
        """System light/dark, or None when Qt cannot tell (v5 S10)."""
        try:
            hints = QApplication.instance().styleHints()
            scheme = getattr(hints, "colorScheme", None)
            if callable(scheme):
                return scheme() == Qt.ColorScheme.Dark
        except Exception:
            pass
        return None

    def _apply_follow_system_theme(self):
        """Apply the OS theme now and follow later changes, when the
        user enabled it (v5 S10)."""
        if not self._follow_system_theme:
            return
        dark = self._system_theme_dark()
        if dark is not None and dark != self.config_manager.theme_dark:
            self._apply_theme(dark, save=False)
        if not self._system_theme_connected:
            try:
                hints = QApplication.instance().styleHints()
                signal = getattr(hints, "colorSchemeChanged", None)
                if signal is not None:
                    signal.connect(self._on_system_theme_changed)
                    self._system_theme_connected = True
            except Exception:
                pass

    def _on_system_theme_changed(self, *args):
        if not self._follow_system_theme or self._closing:
            return
        dark = self._system_theme_dark()
        if dark is not None and dark != self.config_manager.theme_dark:
            self._apply_theme(dark, save=True)
            self._notify("已跟随系统切换为" + ("深色模式" if dark else "浅色模式"))

    def _save_column_widths(self):
        """v5 S10: remember table column widths."""
        try:
            self._settings.setValue(
                "queueColWidths",
                [self.queue_table.columnWidth(c)
                 for c in range(self.queue_table.columnCount())])
            self._settings.setValue(
                "remoteColWidths",
                [self.remote_table.columnWidth(c)
                 for c in range(self.remote_table.columnCount())])
        except Exception as exc:
            debug_log(f"保存列宽失败: {exc!r}")

    def _restore_column_widths(self):
        """v5 S10: restore remembered column widths."""
        try:
            widths = self._settings.value("queueColWidths", None)
            if isinstance(widths, list):
                for col, width in enumerate(widths):
                    if col < self.queue_table.columnCount() and int(width) > 0:
                        self.queue_table.setColumnWidth(col, int(width))
            widths = self._settings.value("remoteColWidths", None)
            if isinstance(widths, list):
                for col, width in enumerate(widths):
                    if col < self.remote_table.columnCount() and int(width) > 0:
                        self.remote_table.setColumnWidth(col, int(width))
        except Exception as exc:
            debug_log(f"恢复列宽失败: {exc!r}")

    # ------------------------------------------------------------------
    # Runtime settings — actually applied (v2 left TTL / flush delay
    # as placebos).
    # ------------------------------------------------------------------
    def _apply_runtime_settings(self, runtime: Dict):
        validated = self.config_manager._validated_runtime_settings(runtime)
        self.config_manager.runtime_settings = validated
        self.engine.apply_runtime(validated["max_parallel_transfers"],
                                  validated["progress_ui_interval_ms"])
        delay = validated["history_flush_delay_ms"] / 1000.0
        self.history_manager.set_flush_delay(delay)
        ttl = validated["connection_health_ttl_seconds"]
        for conn in list(self.connections.connections.values()):
            if hasattr(conn, "set_health_ttl"):
                conn.set_health_ttl(ttl)
            else:
                setattr(conn, "health_ttl_seconds", ttl)

    def _apply_conflict_policy(self, policy: str):
        """Apply a conflict policy everywhere: engine (live), config
        (persisted on save), and this window's copy.

        v7 B-M6: "newer" is only real from core v7 on — an older
        core silently validates it back to "rename". Read the value
        back and, when it was refused, say so and keep the actual
        policy instead of showing a lie in the settings."""
        if policy not in CONFLICT_LABELS:
            policy = "rename"
        self._conflict_policy = policy
        self.config_manager.settings["conflict_policy"] = policy
        self.engine.set_conflict_policy(policy)
        self.config_manager.set_conflict_policy(policy)
        actual = getattr(self.engine, "conflict_policy", policy)
        if actual != policy:
            self._conflict_policy = actual
            self.config_manager.settings["conflict_policy"] = actual
            self.config_manager.set_conflict_policy(actual)
            self._notify(
                f"核心暂不支持“{CONFLICT_LABELS[policy]}”，已保持"
                f"“{CONFLICT_LABELS.get(actual, actual)}”")

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------
    def _notify(self, text: str, timeout_ms: int = 4000):
        """Toast queue: at most 3 messages, shown one after another
        (v2 kept only the latest and silently dropped the rest)."""
        if self._closing:
            return
        self._toast_queue.append((text, timeout_ms))
        # Max 3 toasts total, counting the one currently showing.
        limit = 2 if self._toast_showing else 3
        while len(self._toast_queue) > limit:
            self._toast_queue.pop(0)
        debug_log(text)
        self._show_next_toast()

    def _show_next_toast(self):
        if self._toast_showing or not self._toast_queue or self._closing:
            return
        text, timeout_ms = self._toast_queue.pop(0)
        self._toast_showing = True
        self.statusBar().showMessage(text, timeout_ms)
        self.toast_label.setText(text)
        self._toast_timer.start(timeout_ms)

    def _on_toast_timeout(self):
        self._toast_showing = False
        self.toast_label.setText("")
        self._show_next_toast()

    def _open_in_explorer(self, path: Path):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _sync_header_check(self, table):
        """Tri-state col-0 header: all checked / none / partial."""
        header_item = table.horizontalHeaderItem(0)
        if header_item is None:
            return
        checks = []
        for row in range(table.rowCount()):
            if table.isRowHidden(row):
                continue
            item = table.item(row, 0)
            if item is not None and item.flags() & Qt.ItemIsUserCheckable:
                checks.append(item.checkState() == Qt.Checked)
        if not checks or not any(checks):
            state = Qt.Unchecked
        elif all(checks):
            state = Qt.Checked
        else:
            state = Qt.PartiallyChecked
        if header_item.checkState() != state:
            header_item.setCheckState(state)

    def _update_summary(self):
        self._sync_header_check(self.queue_table)
        self._sync_header_check(self.remote_table)
        # v6 P1-2: "在线" in s also matched "● 离线 · 上次在线 …" —
        # an offline device was counted as online.
        online = sum(1 for s in self.device_status.values()
                     if s.startswith("● 在线"))
        selected = len(self.selected_devices())
        active = sum(1 for i in self.local_files if i.status != "done")
        checked = sum(1 for i in self.local_files if i.checked)
        self.summary_label.setText(
            f"局域网 Android ↔ Windows · 已选 {selected} 台设备 · 在线 {online} 台 · "
            f"远程 {len(self.remote_files)} 项 · 队列 {active} 项")
        self.device_summary_label.setText(f"已选 {selected} 台 · 在线 {online} 台 · 可多选发送")
        counts = {"pending": 0, "uploading": 0, "failed": 0, "attention": 0,
                  "paused": 0}
        for item in self.local_files:
            if item.status in counts:
                counts[item.status] += 1
        self.queue_summary_label.setText(
            f"已勾选 {checked} 个文件 · 待发送 {counts['pending']} · 上传中 {counts['uploading']} · "
            f"已暂停 {counts['paused']} · 失败 {counts['failed']} · 待确认 {counts['attention']}")

    def _update_empty_states(self):
        self.queue_empty_label.setVisible(len(self.local_files) == 0)
        # v6 P2: with no device selected the remote area used to be a
        # blank table — say so and what to do about it.
        if not self.active_device_id:
            self.remote_empty_label.setText(
                "未选择设备 — 请先在左侧勾选一台设备")
            self.remote_empty_label.setVisible(True)
        else:
            if not self._remote_load_failed:
                self.remote_empty_label.setText("此文件夹为空")
            self.remote_empty_label.setVisible(len(self.remote_files) == 0)
        self.device_empty_label.setVisible(len(self.devices) == 0)

    # ------------------------------------------------------------------
    # Row painting: checked rows get ROW_SELECTED across the whole row.
    # ------------------------------------------------------------------
    def _paint_row_checked(self, table, row: int, checked: bool):
        brush = QBrush(self._row_selected_color) if checked else QBrush()
        for col in range(table.columnCount()):
            item = table.item(row, col)
            if item is not None:
                item.setBackground(brush)

    def _repaint_checked_rows(self):
        for item in self.local_files:
            row = self._queue_row_for_id(item.id)
            if row is not None:
                self._paint_row_checked(self.queue_table, row, item.checked)
        for row in range(self.remote_table.rowCount()):
            name_item = self.remote_table.item(row, 1)
            if name_item:
                self._paint_row_checked(
                    self.remote_table, row,
                    bool(self.file_checked.get(name_item.text(), False)))

    def _repaint_queue_checked_rows(self):
        for item in self.local_files:
            row = self._queue_row_for_id(item.id)
            if row is not None:
                self._paint_row_checked(self.queue_table, row, item.checked)

    def _repaint_remote_checked_rows(self):
        for row in range(self.remote_table.rowCount()):
            name_item = self.remote_table.item(row, 1)
            if name_item:
                self._paint_row_checked(
                    self.remote_table, row,
                    bool(self.file_checked.get(name_item.text(), False)))

    # ------------------------------------------------------------------
    # Overall progress (status bar): total x/y, speed, ETA.
    # ------------------------------------------------------------------
    def _reset_overall(self):
        self._task_bytes.clear()
        self._overall = {"total_bytes": 0, "task_count": 0, "done_count": 0,
                         "active": 0, "started_at": 0.0}
        self._overall_notified = False

    def _update_overall_status(self, current_speed: float = 0.0):
        total = self._overall["total_bytes"]
        if total <= 0 and self._overall["task_count"] == 0:
            self.statusBar().showMessage("就绪")
            return
        # v6 P2: once a batch is fully done the status bar goes back
        # to "就绪" instead of showing the finished totals forever;
        # v6 M10: that same moment fires one completion notification.
        if self._overall["active"] == 0 \
                and self._overall["done_count"] > 0 \
                and self._overall["done_count"] >= self._overall["task_count"]:
            self.statusBar().showMessage("就绪")
            if not self._overall_notified:
                self._overall_notified = True
                self._notify_completion(
                    f"传输完成：{self._overall['done_count']} 个任务，"
                    f"共 {format_size(total)}")
                # v8 C-S5: one beep per finished batch, when enabled.
                if self._completion_sound_enabled():
                    self._play_completion_sound()
            return
        done = sum(self._task_bytes.values())
        elapsed = max(time.monotonic() - self._overall["started_at"], 0.001) \
            if self._overall["started_at"] else 0.001
        speed = done / elapsed if done else current_speed
        remaining = total - done
        eta = format_eta(remaining / speed if speed > 0 and remaining > 0 else 0)
        self.statusBar().showMessage(
            f"总计 {self._overall['done_count']}/{self._overall['task_count']} · "
            f"{format_size(done)}/{format_size(total)} · {format_speed(speed)} · 剩余{eta}")

    # ------------------------------------------------------------------
    # Drag & drop — Qt native, no WndProc, worker-thread expansion.
    # Folders keep their structure via remote_rel_path.
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        paths = []
        for url in event.mimeData().urls():
            local = url.toLocalFile()
            if local:
                paths.append(Path(local))
        event.acceptProposedAction()
        if paths:
            threading.Thread(target=self._expand_dropped_paths, args=(paths,),
                             daemon=True).start()

    def _collect_entries(self, paths: List[Path]) -> Tuple[List[Tuple[Path, str]], bool]:
        """(local path, remote relative path) pairs + whether the
        input was cut off at MAX_DROP_FILES. A dropped folder expands
        to its files with paths relative to that folder, so the folder
        structure survives the upload instead of being flattened (v2
        flattened everything to bare filenames). Truncated is True
        only when an entry past the cap was actually seen — exactly
        MAX_DROP_FILES files is a complete drop, not a cut-off."""
        entries: List[Tuple[Path, str]] = []
        truncated = False
        for path in paths:
            try:
                if path.is_file():
                    if len(entries) >= MAX_DROP_FILES:
                        truncated = True
                    else:
                        entries.append((path, path.name))
                elif path.is_dir():
                    for root, dirs, names in os.walk(path, followlinks=False):
                        dirs[:] = [d for d in dirs
                                   if not (Path(root) / d).is_symlink()]
                        for name in names:
                            if len(entries) >= MAX_DROP_FILES:
                                truncated = True
                                break
                            child = Path(root) / name
                            entries.append((child, child.relative_to(path).as_posix()))
                        if truncated:
                            break
            except Exception as exc:
                debug_log(f"处理拖拽路径出错: {path} {exc}")
        return entries, truncated

    def _expand_dropped_paths(self, paths: List[Path]):
        entries, truncated = self._collect_entries(paths)
        # v6 P2: exactly 5000 files is a complete drop, not a cut-off
        # — only warn when the input was actually truncated.
        if truncated:
            self.bridge.invoke.emit(
                lambda: self._notify(f"拖入文件过多，仅加入前 {MAX_DROP_FILES} 个", 6000))
        if entries:
            self.bridge.invoke.emit(lambda e=entries: self.add_file_entries(e))
        else:
            self.bridge.invoke.emit(
                lambda: self._notify("拖入的文件夹为空或无法读取，没有加入任何文件", 5000))

    def _expand_folder(self, folder: Path):
        entries, truncated = self._collect_entries([folder])
        if truncated:
            self.bridge.invoke.emit(
                lambda: self._notify(f"文件夹文件过多，仅加入前 {MAX_DROP_FILES} 个", 6000))
        if entries:
            self.bridge.invoke.emit(lambda e=entries: self.add_file_entries(e))
        else:
            self.bridge.invoke.emit(
                lambda: self._notify("选择的文件夹为空或无法读取，没有加入任何文件", 5000))

    # ------------------------------------------------------------------
    # Devices — custom setItemWidget rows. QCheckBox.toggled is the
    # sole check entry; row clicks toggle the checkbox (see
    # _DeviceRowWidget); there is no itemClicked activation any more.
    # ------------------------------------------------------------------
    def _rebuild_device_list(self):
        checked_before = dict(self.device_checked)
        active_before = self.active_device_id
        with self._signals_blocked(self.device_list):
            self.device_list.clear()
            self.device_widgets.clear()
            # v6 S3: pinned devices first, then by group, then name.
            # Display order only — self.devices keeps its stored order.
            for device in sorted(
                    self.devices,
                    key=lambda d: (not d.pinned, d.group or "", d.display_name)):
                if not device.enabled:
                    self.device_status[device.id] = "● 已停用"
                item = QListWidgetItem()
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                item.setData(Qt.UserRole, device.id)
                item.setSizeHint(QSize(0, 64))
                self.device_list.addItem(item)
                checkbox = QCheckBox()
                checkbox.setChecked(checked_before.get(device.id, False))
                checkbox.toggled.connect(
                    lambda checked, did=device.id: self._on_device_toggled(did, checked))
                pin = "📌 " if device.pinned else ""
                group = f" · {device.group}" if device.group else ""
                name_label = QLabel(f"{pin}{device.display_name}{group}")
                name_label.setStyleSheet("font-weight: bold;")
                if device.note:
                    name_label.setToolTip(device.note)
                addr_label = QLabel(f"{device.host} : {device.port}")
                # v8 B-M6: the configured IP differs from the last
                # IP this device was seen online at — say so on the
                # row instead of failing silently on connect.
                last_ip = getattr(device, "last_seen_ip", "") or ""
                if last_ip and last_ip != device.host:
                    addr_label.setText(
                        f"{device.host} : {device.port} · "
                        f"IP 已变（上次 {last_ip}）")
                addr_label.setObjectName("cardTitle")
                if device.note:
                    addr_label.setToolTip(device.note)
                status_label = QLabel(
                    self._device_status_label(device.id))
                text_col = QVBoxLayout()
                text_col.setContentsMargins(0, 0, 0, 0)
                text_col.setSpacing(1)
                text_col.addWidget(name_label)
                text_col.addWidget(addr_label)
                text_col.addWidget(status_label)
                row_layout = QHBoxLayout()
                row_layout.setContentsMargins(4, 4, 4, 4)
                row_layout.addWidget(checkbox)
                row_layout.addLayout(text_col, 1)
                row_widget = _DeviceRowWidget(checkbox)
                row_widget.setLayout(row_layout)
                self.device_list.setItemWidget(item, row_widget)
                self.device_widgets[device.id] = {
                    "item": item, "widget": row_widget, "checkbox": checkbox,
                    "name_label": name_label, "addr_label": addr_label,
                    "status_label": status_label}
                self.device_checked[device.id] = checked_before.get(device.id, False)
                if self.device_checked[device.id]:
                    item.setBackground(QBrush(self._row_selected_color))
        # v5 M9: offline rows stay greyed out across rebuilds.
        for device in self.devices:
            if "离线" in self.device_status.get(device.id, ""):
                self._apply_device_grey(device.id, True)
        # v8 B-M4: a rebuild must not drop the user's filter text.
        self._apply_device_filter()
        # Restore the active device if it still exists and is checked;
        # otherwise fall back to the first checked device, else none.
        if active_before and active_before in self.device_checked \
                and self.device_checked.get(active_before):
            self.active_device_id = active_before
        elif any(self.device_checked.values()):
            self.active_device_id = next(
                d.id for d in self.devices if self.device_checked.get(d.id))
        else:
            self.active_device_id = None
        self._refresh_active_label()
        self._update_empty_states()

    def _on_device_search_changed(self, text: str):
        """v8 B-M4: live device filter (name / note / group)."""
        self._device_filter_text = str(text or "").strip().lower()
        self._apply_device_filter()

    def _apply_device_filter(self):
        """Hide device rows that do not match the filter text.
        Checks and the active device are never touched by filtering
        — a hidden row stays checked and stays current."""
        needle = self._device_filter_text
        for device in self.devices:
            entry = self.device_widgets.get(device.id)
            if not entry:
                continue
            if not needle:
                entry["item"].setHidden(False)
                continue
            haystack = " ".join([
                device.display_name, getattr(device, "note", "") or "",
                getattr(device, "group", "") or "", device.host,
            ]).lower()
            entry["item"].setHidden(needle not in haystack)

    def _refresh_active_label(self):
        if not self.active_device_id:
            self.active_device_label.setText("未选择设备")
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        self.active_device_label.setText(
            f"当前：{device.display_name}" if device else "未选择设备")

    def _set_device_checked(self, device_id: str, value: bool):
        """Programmatic check change (probe auto-check, select-all,
        rebuild restore): updates the model without emitting toggled."""
        self.device_checked[device_id] = bool(value)
        entry = self.device_widgets.get(device_id)
        if entry:
            with self._signals_blocked(entry["checkbox"]):
                entry["checkbox"].setChecked(bool(value))
            entry["item"].setBackground(
                QBrush(self._row_selected_color) if value else QBrush())

    def _on_device_toggled(self, device_id: str, checked: bool):
        # Sole check entry point.
        self.device_checked[device_id] = bool(checked)
        entry = self.device_widgets.get(device_id)
        if entry:
            entry["item"].setBackground(
                QBrush(self._row_selected_color) if checked else QBrush())
        if checked:
            device = next((d for d in self.devices if d.id == device_id), None)
            if device:
                self._set_active_device(device)
        elif self.active_device_id == device_id:
            remaining = self.selected_devices()
            if remaining:
                self._set_active_device(remaining[0])
            else:
                self.active_device_id = None
                self._refresh_active_label()
                self._clear_remote_files()
        self._update_summary()

    def _mark_device_seen(self, device_id: str):
        """v5 M9: record when a device was last seen online
        (Device.last_seen, "YYYY-MM-DD HH:MM")."""
        device = next((d for d in self.devices if d.id == device_id), None)
        if device is None:
            return
        device.last_seen = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        self._save_timer.start(500)

    def _mark_device_ip_seen(self, device: Device):
        """v8 B-M6: record the IP this device was just reached at
        (Device.last_seen_ip). Every successful contact counts as a
        sighting — probe, 30 s auto-refresh, manual refresh/listing,
        LAN scan — so a phone that changed Wi-Fi is noticed. The
        field is set with setattr (and persisted by the core once it
        owns the field); without it the row marker just stays empty.
        """
        try:
            if getattr(device, "last_seen_ip", "") != device.host:
                setattr(device, "last_seen_ip", device.host)
                self._save_timer.start(500)
        except Exception:
            pass

    def _apply_device_grey(self, device_id: str, grey: bool):
        entry = self.device_widgets.get(device_id)
        if not entry:
            return
        entry["name_label"].setStyleSheet(
            "font-weight: bold; color: gray;" if grey else "font-weight: bold;")
        entry["addr_label"].setStyleSheet("color: gray;" if grey else "")
        entry["status_label"].setStyleSheet("color: gray;" if grey else "")

    def _device_status_label(self, device_id: str) -> str:
        """Status text for the device row — a device imported
        without a password (v7 B-M9) carries a "需补密码" marker
        until one is filled in; a device this scan just discovered
        (v8 B-M5) carries a "新发现" marker for the session."""
        text = self.device_status.get(device_id, "● 未连接")
        if device_id in self._devices_need_password:
            text += " · 需补密码"
        if device_id in self._scan_new_device_ids:
            text += " · 新发现"
        return text

    def _set_device_status(self, device_id: str, status: str):
        # v5 M9: an offline device shows when it was last seen, and
        # its row is greyed out so it is easy to spot at a glance.
        if "离线" in status and "上次在线" not in status:
            device = next((d for d in self.devices if d.id == device_id), None)
            last = device.last_seen if device else ""
            if last:
                status = f"● 离线 · 上次在线 {last}"
        self.device_status[device_id] = status
        entry = self.device_widgets.get(device_id)
        if entry:
            entry["status_label"].setText(self._device_status_label(device_id))
        self._apply_device_grey(device_id, "离线" in status)
        # v6 M9: remember the offline→online edge for auto-resume.
        if "离线" in status:
            self._device_was_offline[device_id] = True
        elif status.startswith("● 在线"):
            self._device_was_offline[device_id] = False
        self._update_summary()

    def _set_active_device(self, device: Device):
        self.active_device_id = device.id
        self._refresh_active_label()
        # v4: restore the device's last remote directory; a device
        # with no remembered directory starts at the root.
        last = device.last_remote_dir or ""
        if last.startswith(REMOTE_ROOT):
            self._navigate_remote_dir(last)
        else:
            if self.current_remote_dir != REMOTE_ROOT:
                self.current_remote_dir = REMOTE_ROOT
                self._update_breadcrumb()
            self.refresh_active_device()

    def selected_devices(self) -> List[Device]:
        return [d for d in self.devices
                if d.enabled and self.device_checked.get(d.id, False)]

    def select_all_devices(self, value: bool):
        for device in self.devices:
            self._set_device_checked(device.id, value and device.enabled)
        selected = self.selected_devices()
        if selected:
            self._set_active_device(selected[0])
        else:
            self.active_device_id = None
            self._refresh_active_label()
            self._clear_remote_files()
        self._update_summary()

    def scan_all_devices(self):
        if self._closing:
            return
        if not self.devices:
            self.statusBar().showMessage("没有设备。点击“+”创建设备。")
            return
        self.statusBar().showMessage("正在并行检测设备……")
        for device in self.devices:
            if not device.enabled:
                self._set_device_status(device.id, "● 已停用")
                continue
            if device.id in self._probing:
                continue  # re-entrancy guard: already probing this device
            self._probing.add(device.id)
            self._set_device_status(device.id, "● 连接中…")
            threading.Thread(target=self._probe_device, args=(device,),
                             daemon=True).start()

    def _probe_device(self, device: Device):
        started = time.perf_counter()
        conn = self.connections.get(device.id)
        try:
            conn.connect()
            elapsed = (time.perf_counter() - started) * 1000
            self.bridge.invoke.emit(
                lambda d=device, e=elapsed: self._on_probe_ok(d, e))
        except Exception as exc:
            debug_log(f"设备 {device.id} 探测失败: {exc}")
            # v5 P1-6: "连接正忙" means the device is mid-transfer,
            # not offline — keep the old status and, above all, do
            # NOT close the connection (that would kill the transfer).
            if self._is_busy_error(exc):
                return
            conn.close()
            # v6 S4: say WHY it looks offline, in human words, not
            # just "● 离线" — the classified category is the reason.
            category, _hint = self._classify(str(exc))
            reason = f"（{category}）" if category and category != "未知" else ""
            self.bridge.invoke.emit(
                lambda did=device.id, r=reason:
                    self._set_device_status(did, f"● 离线{r}"))
        finally:
            self._probing.discard(device.id)

    def _on_probe_ok(self, device: Device, elapsed_ms: float):
        debug_log(f"设备 {device.id} 在线，探测耗时 {elapsed_ms:.0f} ms")
        # v6 M9: a device that was offline and is back — retry the
        # tasks that failed because the connection dropped.
        was_offline = self._device_was_offline.get(device.id, False)
        self._device_was_offline[device.id] = False
        self._mark_device_seen(device.id)
        # v8 B-M6: a successful probe is a sighting — remember the IP.
        self._mark_device_ip_seen(device)
        self._set_device_status(device.id, "● 在线")
        self._maybe_update_device_name(device)
        if was_offline:
            self._maybe_auto_resume(device)
        # v6 M1: sweep this device's expired remote *.uploading temps
        # once per session (runs in a worker thread).
        self._sweep_stale_temps(device)
        # Auto-activate only once, at startup. If the user has already
        # unchecked everything, do not re-check a device for them.
        if not self._auto_activated_done and self.active_device_id is None:
            self._auto_activated_done = True
            self._set_device_checked(device.id, True)
            self._set_active_device(device)
        self._update_summary()

    def _maybe_auto_resume(self, device: Device):
        """v6 M9: when a device comes back online, retry the tasks
        that failed because the connection dropped. Manually cancelled
        or paused tasks are never touched (the engine only retries
        failures classified as "断线").

        v7 A-6/R8: pass the device that came back online, so one
        device's recovery never retries another device's tasks.
        The core takes device_id from v7; an older core gets the
        no-arg call (whole table)."""
        # v7 A-11: the retry re-enqueues transfers at once — free the
        # connection from any in-flight thumbnail first.
        self._stop_thumbnails_before_transfer()
        try:
            retried = int(
                self.engine.retry_disconnected_failed(device_id=device.id)
                or 0)
        except TypeError:
            try:
                retried = int(self.engine.retry_disconnected_failed() or 0)
            except Exception as exc:
                debug_log(f"断线自动续传失败: {exc!r}")
                return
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
        max_age = max(1, int(self.config_manager.temp_max_age_days or 7))

        def _run():
            try:
                removed = int(self.engine.cleanup_stale_temps(device, max_age) or 0)
            except Exception as exc:
                debug_log(f"清理过期临时文件失败: {exc!r}")
                return
            if removed > 0:
                self.bridge.invoke.emit(
                    lambda n=removed, d=device: self._notify(
                        f"已清理 {d.display_name} 上 {n} 个过期临时文件"))

        threading.Thread(target=_run, daemon=True).start()

    def _cleanup_remote_stale_temps(self):
        """v6 M1: manual trigger for the active device."""
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            QMessageBox.warning(self, "没有当前设备", "请先选择一个在线设备。")
            return
        self._stale_temp_swept.discard(device.id)
        self._sweep_stale_temps(device)
        self._notify(f"正在清理 {device.display_name} 上的过期临时文件……")

    def _maybe_update_device_name(self, device: Device):
        if device.name:
            return
        conn = self.connections.get(device.id)
        text = f"{conn.server_banner} {conn.system_name}".lower()
        for hint in DEVICE_NAME_HINTS:
            if hint in text:
                device.name = f"{hint.strip().title()} {device.host_suffix}"
                entry = self.device_widgets.get(device.id)
                if entry:
                    entry["name_label"].setText(device.display_name)
                self._save_timer.start(500)
                debug_log(f"自动识别设备名称: {device.name}")
                break

    def _auto_refresh_tick(self):
        if self._closing or not self.isVisible():
            return
        for device in self.devices:
            if not device.enabled:
                continue
            conn = self.connections.get(device.id)
            if conn.is_busy:
                continue
            threading.Thread(target=self._auto_refresh_single, args=(device,),
                             daemon=True).start()

    def _auto_refresh_single(self, device: Device):
        conn = self.connections.get(device.id)
        if conn.is_busy:
            return
        try:
            conn.ensure_connected()
            self.bridge.invoke.emit(
                lambda did=device.id: self._on_auto_refresh_ok(did))
        except Exception as exc:
            # v5 P1-6: a transfer that started between the is_busy
            # check and the probe is "busy", not "offline" — and the
            # connection must not be closed under a live transfer.
            if self._is_busy_error(exc):
                return
            conn.close()
            self.bridge.invoke.emit(
                lambda did=device.id: self._set_device_status(did, "● 离线"))

    def _on_auto_refresh_ok(self, device_id: str):
        # v7 D-P2-10/A-6: the auto-refresh is an M9 trigger too, like
        # the probe — a device the 30 s refresh finds online again
        # resumes its disconnected tasks. Capture the offline edge
        # BEFORE _set_device_status clears it.
        was_offline = self._device_was_offline.get(device_id, False)
        self._set_device_status(device_id, "● 在线")
        self._mark_device_seen(device_id)
        device = next((d for d in self.devices if d.id == device_id), None)
        if device is not None:
            # v8 B-M6: a successful auto-refresh is a sighting too.
            self._mark_device_ip_seen(device)
        if was_offline:
            if device is not None:
                self._maybe_auto_resume(device)
            # v8 B-M2: a device that just came back online refreshes
            # its remote listing when it is the current device, so a
            # user staring at "加载失败" does not have to press F5.
            # Other devices' listings are never touched here. If a
            # resumed transfer already holds the connection, skip
            # quietly — the next manual refresh picks it up.
            if device_id == self.active_device_id:
                conn = self.connections.get(device_id)
                if conn is not None and not conn.is_busy:
                    self.refresh_active_device()

    def _device_context_menu(self, pos):
        item = self.device_list.itemAt(pos)
        if not item:
            return
        device = next((d for d in self.devices
                       if d.id == item.data(Qt.UserRole)), None)
        if not device:
            return
        menu = QMenu(self)
        menu.addAction("设为当前设备", lambda: self._set_active_device(device))
        menu.addAction("编辑设备", lambda: self._device_dialog(device))
        menu.addAction("查看历史", lambda: self.show_history(device.id))
        # v8 B-M6: the configured IP differs from the last IP this
        # device answered at — offer to switch to the last-seen IP.
        last_ip = getattr(device, "last_seen_ip", "") or ""
        if last_ip and last_ip != device.host:
            menu.addAction(f"用上次在线 IP 更新（{last_ip}）",
                           lambda: self._update_device_ip_from_last_seen(device))
        menu.exec(self.device_list.mapToGlobal(pos))

    def _update_device_ip_from_last_seen(self, device: Device):
        """v8 B-M6: switch a device's configured IP to the last IP
        it was seen online at (same port). The marker clears itself
        on the next rebuild because host == last_seen_ip again."""
        last_ip = getattr(device, "last_seen_ip", "") or ""
        if not last_ip or last_ip == device.host:
            return
        parts = last_ip.rsplit(".", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            self._notify(f"上次在线 IP {last_ip} 无法解析，无法更新")
            return
        device.prefix = parts[0] + "."
        device.host_suffix = parts[1]
        self._save_config_now()
        self.connections.update_devices(self.devices)
        self._rebuild_device_list()
        self._update_summary()
        self._notify(f"{device.display_name} 的 IP 已更新为 {last_ip}")
        if device.enabled:
            threading.Thread(target=self._probe_device, args=(device,),
                             daemon=True).start()

    def _device_dialog(self, device: Optional[Device]):
        dlg = DeviceDialog(self, device, self.config_manager.current_prefix_presets)
        if dlg.exec() != QDialog.Accepted:
            return
        new_device = dlg.build_device()
        if new_device.password:
            # v7 B-M9: a password was filled in — clear the marker.
            self._devices_need_password.discard(new_device.id)
        if device is None:
            self.devices.append(new_device)
        if new_device.prefix not in self.config_manager.current_prefix_presets:
            self.config_manager.current_prefix_presets.append(new_device.prefix)
        self._save_config_now()
        self.connections.update_devices(self.devices)
        # Preserve checks + active across the rebuild (P0-4). No full
        # rescan — only the device just saved is probed (v5 P1-3),
        # the rest is covered by the 30 s auto-refresh / user scan.
        self._rebuild_device_list()
        self._update_summary()
        # v5 P1-3: probe a newly saved device right away, so a device
        # the user just added can be sent to without waiting for a
        # scan or the 30 s auto-refresh.
        if new_device.enabled:
            threading.Thread(target=self._probe_device, args=(new_device,),
                             daemon=True).start()

    # ------------------------------------------------------------------
    # LAN scan (v4) — finds FTP servers on the local /24. The dialog
    # owns the worker thread; results arrive via its signals, so this
    # side always runs on the GUI thread.
    # ------------------------------------------------------------------
    def _load_lan_scan(self):
        """(scan_fn, default_prefix), or (None, fallback prefix) when
        the core module has not landed yet — never crash the UI."""
        try:
            from ..lan_scan import default_prefix_for_local_ip, scan_lan_ftp
        except ImportError:
            return None, "192.168.101."
        try:
            prefix = default_prefix_for_local_ip()
        except Exception:
            prefix = "192.168.101."
        return scan_lan_ftp, prefix

    def _open_lan_scan(self):
        if self._lan_scan_dialog is not None:
            self._lan_scan_dialog.show()
            self._lan_scan_dialog.raise_()
            self._lan_scan_dialog.activateWindow()
            return
        scan_fn, prefix = self._load_lan_scan()
        if scan_fn is None:
            QMessageBox.warning(
                self, "局域网扫描不可用", "核心模块 lan_scan 未提供，无法扫描局域网。")
            return
        self._lan_scan_first_found = False
        # v8 B-M5: snapshot the library before this scan — servers
        # not in it are "新发现" (in the dialog list and on the
        # device row); the previous scan's marks do not carry over.
        self._scan_known_keys = {(d.host, d.port) for d in self.devices}
        self._scan_new_device_ids = set()
        # v6 S2: recently used scan prefixes (at most 3, newest first).
        recent = self._recent_scan_prefixes()
        dlg = LanScanDialog(self, prefix, scan_fn,
                            self._on_lan_found, self._on_lan_scan_finished,
                            recent_prefixes=recent,
                            known_keys=self._scan_known_keys)
        self._lan_scan_dialog = dlg
        dlg.finished.connect(lambda _r: setattr(self, "_lan_scan_dialog", None))
        dlg.show()
        # v5 U3: no auto-scan — the dialog has a 开始扫描 button so
        # the user can edit the prefix first.

    def _recent_scan_prefixes(self) -> List[str]:
        try:
            value = self._settings.value("recentScanPrefixes", [])
        except Exception:
            return []
        if isinstance(value, str):
            value = [value]
        return [str(p) for p in (value or []) if p][:3]

    def _remember_scan_prefix(self, prefix: str):
        if not prefix:
            return
        recent = [p for p in self._recent_scan_prefixes() if p != prefix]
        recent.insert(0, prefix)
        try:
            self._settings.setValue("recentScanPrefixes", recent[:3])
        except Exception as exc:
            debug_log(f"保存扫描网段失败: {exc!r}")

    def _schedule_device_rebuild(self):
        """v5: rebuild the device list 400 ms after the last found
        server, not once per found server (no flicker on a /24 with
        many FTP servers)."""
        self._device_rebuild_timer.start(400)

    def _on_lan_found(self, server, prefix: str):
        """One confirmed FTP server (GUI thread). Dedupe by
        host:port — an existing device is marked online, a new one
        is added immediately with name "FTP <host>"."""
        host = str(getattr(server, "host", "") or "")
        try:
            port = int(getattr(server, "port", 2121) or 2121)
        except (TypeError, ValueError):
            port = 2121
        if not host:
            return
        existing = next((d for d in self.devices
                         if d.host == host and d.port == port), None)
        if existing is not None:
            if existing.enabled:
                # v8 B-S7: keep the previous last_seen for the row —
                # "上次在线 …" is what the scan shows for a device
                # the library already knew.
                old_seen = existing.last_seen or ""
                self._set_device_status(existing.id, "● 在线")
                # v6 P2: a scan that finds an already-known device is
                # still a sighting — update its last_seen too.
                self._mark_device_seen(existing.id)
                # v8 B-M6: a scan sighting is a sighting — remember
                # the IP it answered at.
                self._mark_device_ip_seen(existing)
                if old_seen:
                    self._set_device_status(
                        existing.id, f"● 在线 · 上次在线 {old_seen}")
            target = existing
        else:
            # Suffix must be a plain 0–255 octet (Device validates it):
            # for a /24 scan it is the last octet of the scanned prefix;
            # otherwise derive the prefix from the host itself.
            suffix = host.rsplit(".", 1)[-1] if "." in host else ""
            if not host.startswith(prefix or "") or not suffix.isdigit():
                prefix = host.rsplit(".", 1)[0] + "." if "." in host else prefix
                suffix = host.rsplit(".", 1)[-1] if "." in host else ""
            if not suffix.isdigit():
                debug_log(f"局域网扫描：跳过无法解析的地址 {host}")
                return
            try:
                device = Device(id="device_" + uuid.uuid4().hex[:10],
                                host_suffix=suffix, name=f"FTP {host}",
                                prefix=prefix, port=port, enabled=True)
            except ValueError as exc:
                debug_log(f"局域网扫描：跳过无效设备 {host}:{port}: {exc}")
                return
            self.devices.append(device)
            self.device_status[device.id] = "● 在线"
            # v8 B-M5: this scan just discovered this device — mark
            # it "新发现" for the session (cleared at the next scan).
            self._scan_new_device_ids.add(device.id)
            self._mark_device_seen(device.id)
            self._mark_device_ip_seen(device)
            self.connections.update_devices(self.devices)
            self._schedule_device_rebuild()
            target = device
        # v5: auto-check and activate the first device found by this
        # scan — but only when nothing is active yet, so a scan never
        # hijacks a device the user already picked.
        if not self._lan_scan_first_found and self.active_device_id is None \
                and target.enabled:
            self._lan_scan_first_found = True
            self._set_device_checked(target.id, True)
            self._set_active_device(target)
        self._update_summary()

    def _on_lan_scan_finished(self, count: int, cancelled: bool):
        # One rebuild for the whole scan (the throttled timer may
        # still be pending) — then save and report.
        self._device_rebuild_timer.stop()
        self._rebuild_device_list()
        self._save_config_now()
        # v6 S2: remember the prefixes that were just scanned.
        dlg = self._lan_scan_dialog
        if dlg is not None:
            scanned = []
            try:
                scanned = list(dlg.scanned_prefixes())
            except Exception:
                scanned = []
            if not scanned and getattr(dlg, "_prefix", None):
                scanned = [dlg._prefix]
            for prefix in scanned:
                self._remember_scan_prefix(prefix)
        if cancelled:
            self._notify(f"扫描已取消，已发现 {count} 台 FTP 设备")
        else:
            self._notify(f"发现 {count} 台 FTP 设备")

    # ------------------------------------------------------------------
    # Remote files + folder navigation
    # ------------------------------------------------------------------
    def _remote_full_path(self, name: str) -> str:
        return self.current_remote_dir.rstrip("/") + "/" + name

    def _remote_rel_dir(self) -> str:
        """Current remote directory, relative to REMOTE_ROOT
        ("" at the root, e.g. "docs" one level down)."""
        return self.current_remote_dir[len(REMOTE_ROOT):].strip("/")

    def _update_breadcrumb(self):
        while self.breadcrumb_layout.count():
            child = self.breadcrumb_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        root = REMOTE_ROOT.rstrip("/")
        rel = self.current_remote_dir[len(REMOTE_ROOT):].strip("/")
        segments = [s for s in rel.split("/") if s] if rel else []
        root_btn = QPushButton("windows_ftp")
        root_btn.setFlat(True)
        root_btn.clicked.connect(lambda: self._navigate_remote_dir(REMOTE_ROOT))
        self.breadcrumb_layout.addWidget(root_btn)
        prefix = REMOTE_ROOT
        for seg in segments:
            self.breadcrumb_layout.addWidget(QLabel("/"))
            prefix = prefix.rstrip("/") + "/" + seg + "/"
            btn = QPushButton(seg)
            btn.setFlat(True)
            btn.clicked.connect(
                lambda checked=False, p=prefix: self._navigate_remote_dir(p))
            self.breadcrumb_layout.addWidget(btn)
        self.breadcrumb_layout.addStretch()
        self.remote_path_label.setText(f"远程目录：{self.current_remote_dir}")
        self.back_btn.setEnabled(self.current_remote_dir.rstrip("/") != root)

    def _go_remote_parent(self):
        if self.current_remote_dir.rstrip("/") == REMOTE_ROOT.rstrip("/"):
            return
        parent = self.current_remote_dir.rstrip("/").rsplit("/", 1)[0] + "/"
        if not parent.startswith(REMOTE_ROOT):
            parent = REMOTE_ROOT
        self._navigate_remote_dir(parent)

    def _navigate_remote_dir(self, remote_dir: str):
        if not remote_dir.startswith(REMOTE_ROOT):
            remote_dir = REMOTE_ROOT
        if not remote_dir.endswith("/"):
            remote_dir += "/"
        self.current_remote_dir = remote_dir
        self._update_breadcrumb()
        # v4: remember where this device was, so switching back
        # returns to the same folder. Debounced save, like the theme.
        device = next((d for d in self.devices
                       if d.id == self.active_device_id), None)
        if device is not None:
            device.last_remote_dir = remote_dir
            self._save_timer.start(500)
        self.refresh_active_device()

    def _clear_remote_files(self):
        self.remote_files.clear()
        self.file_checked.clear()
        self.remote_table.setRowCount(0)
        self._remote_load_failed = False
        self.remote_empty_label.setText("此文件夹为空")
        self._update_summary()
        self._update_empty_states()

    def _on_remote_empty_clicked(self):
        # v5 M5: "加载失败，点我重试" — click retries the listing.
        if self._remote_load_failed:
            self.refresh_active_device()

    def refresh_active_device(self):
        if not self.active_device_id:
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        conn = self.connections.get(device.id)
        if conn.is_busy:
            self._notify("设备正在传输，稍后再刷新")
            return
        self._refresh_active_label()
        self.statusBar().showMessage(f"正在读取 {device.display_name} 的远程目录……")
        remote_dir = self.current_remote_dir
        threading.Thread(target=self._list_remote_worker,
                         args=(device, remote_dir), daemon=True).start()

    def _list_remote_files(self, conn, remote_dir: str) -> List[RemoteFile]:
        return conn.list_files(remote_dir)

    def _list_remote_worker(self, device: Device, remote_dir: str):
        try:
            conn = self.connections.get(device.id)
            started = time.perf_counter()
            # v8 B-M9: a transient failure (dropped connection /
            # timeout) is retried once, quietly, before the user ever
            # sees "加载失败". Busy and non-transient errors (auth,
            # permission) are never retried.
            files = None
            for attempt in (1, 2):
                try:
                    files = self._list_remote_files(conn, remote_dir)
                    break
                except Exception as exc:
                    if attempt == 1 and not self._is_busy_error(exc):
                        category, _hint = self._classify(str(exc))
                        if category in ("断线", "超时"):
                            self.bridge.invoke.emit(
                                lambda: self.statusBar().showMessage(
                                    "正在重试…"))
                            time.sleep(0.2)
                            continue
                    raise
            elapsed = (time.perf_counter() - started) * 1000
            # v6 S1: phone free space, best-effort — None means the
            # server cannot say, and the UI shows "未知", never a
            # made-up number.
            free_space = None
            try:
                free_space = conn.free_space()
            except Exception as exc:
                debug_log(f"读取剩余空间失败: {exc!r}")
            self.bridge.invoke.emit(
                lambda f=files, d=device, e=elapsed, rd=remote_dir,
                fs=free_space:
                    self._display_remote_files(f, d, e, rd, fs))
        except Exception as exc:
            debug_log(f"列出远程文件失败: {exc!r}")
            self.bridge.invoke.emit(
                lambda ex=exc, did=device.id, rd=remote_dir:
                    self._on_remote_list_failed(ex, did, rd))

    def _on_remote_list_failed(self, exc: Exception, device_id: str,
                               remote_dir: str):
        """A remote listing failed (runs on the UI thread).

        v5 U4: a late failure from a device that is no longer active
        must not touch the current view. v5 M5: a failure is shown as
        "加载失败，点我重试" — never as "此文件夹为空". v5 P1-6: a
        "busy" failure is not offline and never kicks the directory.
        """
        if device_id != self.active_device_id:
            return  # stale failure for a device we already left
        if self._is_busy_error(exc):
            self._notify("设备正在传输，稍后再刷新")
            return
        self.statusBar().showMessage(f"读取失败：{compact_error(exc)}")
        # The listing failed — the device itself is not necessarily
        # offline (e.g. the data connection was firewalled while the
        # control connection is fine); the probe owns online state.
        self._remote_load_failed = True
        self.remote_empty_label.setText("加载失败，点我重试")
        self.remote_empty_label.setCursor(Qt.PointingHandCursor)
        self._update_empty_states()
        if remote_dir != REMOTE_ROOT:
            # v6 P2: only leave the directory when the failure says
            # the directory itself is gone; a transient failure
            # (dropped connection / timeout) keeps the user where
            # they were, so a retry can succeed in place.
            category, _hint = self._classify(str(exc))
            if category in ("断线", "超时"):
                return
            device = next((d for d in self.devices if d.id == device_id), None)
            if device is not None and device.last_remote_dir == remote_dir:
                device.last_remote_dir = ""
            self._notify(f"上次目录 {remote_dir} 不可用，已回到根目录", 5000)
            self._navigate_remote_dir(REMOTE_ROOT)
        else:
            # Same directory, genuinely failed: show the stale table
            # no longer — the failure label is the view now.
            self.remote_files = []
            self.file_checked = {}
            self.remote_table.setRowCount(0)
            self._update_summary()
            self._update_empty_states()

    def _display_remote_files(self, files, device: Device, elapsed_ms: float,
                              remote_dir: Optional[str] = None,
                              free_space: Optional[int] = None):
        if remote_dir is None:
            remote_dir = self.current_remote_dir
        if remote_dir != self.current_remote_dir:
            return  # stale response for a directory we already left
        # v5 U4: a late listing from another device must not overwrite
        # this device's table (downloading the wrong file otherwise).
        if device.id != self.active_device_id:
            return
        self._remote_load_failed = False
        self.remote_empty_label.setText("此文件夹为空")
        self.remote_empty_label.setCursor(Qt.ArrowCursor)
        # v6 S1: free space for THIS device (stale listings are
        # rejected above, so this cannot show another device's space).
        if isinstance(free_space, (int, float)) and free_space >= 0:
            self._free_space_text = f"手机剩余空间：{format_size(free_space)}"
            self._free_space_bytes = int(free_space)
        else:
            self._free_space_text = "手机剩余空间：未知"
            self._free_space_bytes = None
        self.free_space_label.setText(self._free_space_text)
        old_checked = dict(self.file_checked)
        self.remote_files = files
        # Preserve checks across refreshes, restored by filename.
        # Folders are included: checking a folder selects it for a
        # whole-folder download.
        self.file_checked = {f.name: old_checked.get(f.name, False)
                             for f in files}
        # v5 S10: re-apply the remembered sort on every listing.
        self._sort_remote_files()
        self._rebuild_remote_table()
        # v8 C-S3: a fresh listing invalidates the cached folder
        # sizes used by the checked-total label.
        self._checked_folder_sizes.clear()
        self._update_checked_total()
        self.statusBar().showMessage(
            f"{device.display_name} · {len(files)} 个项目 · {elapsed_ms:.0f} ms")
        self._set_device_status(device.id, "● 在线")
        self._mark_device_seen(device.id)
        # v8 B-M6: a listing that came back is a sighting too.
        self._mark_device_ip_seen(device)
        self._update_summary()
        self._update_empty_states()
        # v5 S9: fetch thumbnails for image files in this listing.
        self._request_thumbnails(device, remote_dir, files)

    def _rebuild_remote_table(self):
        with self._signals_blocked(self.remote_table):
            self.remote_table.setRowCount(0)
            for f in self.remote_files:
                row = self.remote_table.rowCount()
                self.remote_table.insertRow(row)
                # Folders are checkable too: checking one selects it
                # for a whole-folder download (right-click / 取回).
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled
                               | Qt.ItemIsSelectable)
                check.setCheckState(
                    Qt.Checked if self.file_checked.get(f.name) else Qt.Unchecked)
                typ = "文件夹" if f.is_dir else get_file_type(f.name)
                self.remote_table.setItem(row, 0, check)
                name_item = QTableWidgetItem(f.name)
                name_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                name_item.setData(Qt.UserRole, f.name)
                name_item.setToolTip(f.name)
                name_item.setIcon(self._file_icon(f.name, f.is_dir))
                self.remote_table.setItem(row, 1, name_item)
                size_item = QTableWidgetItem(format_size(f.size) if not f.is_dir else "")
                size_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                size_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.remote_table.setItem(row, 2, size_item)
                mod_item = QTableWidgetItem(format_remote_time(f.modified))
                mod_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.remote_table.setItem(row, 3, mod_item)
                type_item = QTableWidgetItem(typ)
                type_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.remote_table.setItem(row, 4, type_item)
                if self.file_checked.get(f.name):
                    self._paint_row_checked(self.remote_table, row, True)
        self._apply_remote_filter()
        self._update_breadcrumb()

    def _remote_row_for_name(self, name: str) -> Optional[int]:
        for row in range(self.remote_table.rowCount()):
            name_item = self.remote_table.item(row, 1)
            if name_item and name_item.text() == name:
                return row
        return None

    def _set_remote_row_checked(self, name: str, value: bool):
        """Check/uncheck exactly one remote row, no table rebuild."""
        row = self._remote_row_for_name(name)
        if row is None:
            return
        check = self.remote_table.item(row, 0)
        if check is None or not (check.flags() & Qt.ItemIsUserCheckable):
            return
        with self._signals_blocked(self.remote_table):
            check.setCheckState(Qt.Checked if value else Qt.Unchecked)
        self.file_checked[name] = value
        self._paint_row_checked(self.remote_table, row, value)

    def _on_remote_type_filter_changed(self):
        self._remote_type_filter = (
            self.remote_type_combo.currentData() or "all")
        self._apply_remote_filter()

    def _apply_remote_filter(self):
        query = self.search_entry.text().strip().lower()
        # v7 C-S3: type filter stacks with the name filter. Folders
        # always stay visible so navigation is never blocked.
        type_key = getattr(self, "_remote_type_filter", "all")
        exts = REMOTE_TYPE_FILTERS.get(type_key)
        by_name = {}
        for entry in self.remote_files:
            by_name.setdefault(entry.name, entry)
        for row in range(self.remote_table.rowCount()):
            name_item = self.remote_table.item(row, 1)
            name = name_item.text().lower() if name_item else ""
            hidden = bool(query and query not in name)
            if not hidden and exts is not None:
                entry = by_name.get(name_item.text() if name_item else "")
                if entry is not None and not entry.is_dir:
                    suffix = Path(entry.name).suffix.lower()
                    hidden = suffix not in exts
            self.remote_table.setRowHidden(row, hidden)

    # ------------------------------------------------------------------
    # Remote image thumbnails (v5 S9, Qt only) — fetched on demand,
    # cached under data_dir/thumb_cache, one worker thread per
    # listing. Never fights a transfer: thumbnails are skipped while
    # any transfer is active or the connection is busy, and the next
    # listing retries them.
    # ------------------------------------------------------------------
    def _thumb_cache_path(self, device: Device, rel_path: str,
                          size: int, modified: str) -> Path:
        key = hashlib.sha1(
            f"{device.host}|{rel_path}|{size}|{modified}".encode("utf-8",
                                                                 "ignore")
        ).hexdigest()
        return self._thumb_cache_dir / f"{key}.jpg"

    def _prune_thumb_cache(self):
        try:
            files = [(p.stat().st_mtime, p)
                     for p in self._thumb_cache_dir.iterdir()
                     if p.is_file()]
        except Exception:
            return
        if len(files) <= THUMB_CACHE_MAX_FILES:
            return
        files.sort()
        for _, path in files[:len(files) - THUMB_CACHE_MAX_FILES]:
            try:
                path.unlink()
            except OSError:
                pass

    def _request_thumbnails(self, device: Device, remote_dir: str,
                            files: List[RemoteFile]):
        # A new listing invalidates the previous worker (generation
        # counter — the old thread checks it before every UI update).
        self._thumb_gen += 1
        self._thumb_stop.set()
        self._thumb_stop = threading.Event()
        rel_dir = remote_dir[len(REMOTE_ROOT):].strip("/")
        images = []
        for f in files:
            if f.is_dir:
                continue
            if Path(f.name).suffix.lower() not in THUMB_EXTS:
                continue
            if f.size and f.size > THUMB_MAX_BYTES:
                continue
            rel = f"{rel_dir}/{f.name}" if rel_dir else f.name
            images.append((f, rel))
            if len(images) >= THUMB_MAX_FILES:
                break
        if not images:
            return
        self._prune_thumb_cache()
        gen = self._thumb_gen
        stop = self._thumb_stop
        threading.Thread(target=self._thumbnail_worker,
                         args=(device, remote_dir, images, gen, stop),
                         daemon=True).start()

    def _thumbnail_worker(self, device: Device, remote_dir: str,
                          images, gen: int, stop: threading.Event):
        self._thumb_running += 1
        try:
            self._thumbnail_worker_body(device, remote_dir, images, gen, stop)
        finally:
            self._thumb_running -= 1

    def _thumbnail_worker_body(self, device: Device, remote_dir: str,
                               images, gen: int, stop: threading.Event):
        conn = self.connections.get(device.id)
        for entry, rel in images:
            if stop.is_set() or gen != self._thumb_gen or self._closing:
                return
            cache_path = self._thumb_cache_path(
                device, rel, entry.size, entry.modified)
            if cache_path.exists():
                self.bridge.invoke.emit(
                    lambda cp=str(cache_path), n=entry.name, rd=remote_dir,
                    g=gen: self._apply_thumbnail(cp, n, rd, g))
                continue
            # Never download while a transfer is running: the FTP
            # control connection is shared with the engine.
            if self._overall["active"] > 0 or conn.is_busy:
                return
            # v6 P1-5: the temp file carries the worker generation, so
            # two generations can never share (and clobber) one .tmp.
            tmp_path = cache_path.with_name(
                f"{cache_path.stem}.g{gen}.tmp")
            try:
                conn.download(rel, tmp_path, lambda *a: None,
                              remote_size=entry.size)
            except Exception as exc:
                # v7 A-11: the connection layer (core v7) refuses a
                # download while another thread owns the transfer —
                # that is a quiet skip, never a crash or an error
                # popup. The next listing retries the thumbnail.
                if self._is_busy_error(exc):
                    debug_log(f"缩略图跳过（连接正忙）: {rel}")
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return
                debug_log(f"缩略图下载失败 {rel}: {exc!r}")
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            try:
                image = QImage(str(tmp_path))
                if image.isNull():
                    continue
                scaled = image.scaled(THUMB_SIZE, THUMB_SIZE,
                                      Qt.KeepAspectRatio,
                                      Qt.SmoothTransformation)
                scaled.save(str(cache_path), "JPG", 85)
            except Exception as exc:
                debug_log(f"缩略图生成失败 {rel}: {exc!r}")
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if cache_path.exists():
                self.bridge.invoke.emit(
                    lambda cp=str(cache_path), n=entry.name, rd=remote_dir,
                    g=gen: self._apply_thumbnail(cp, n, rd, g))

    def _apply_thumbnail(self, cache_path: str, name: str,
                         remote_dir: str, gen: int):
        if gen != self._thumb_gen or remote_dir != self.current_remote_dir:
            return  # stale: the user already left this directory
        row = self._remote_row_for_name(name)
        if row is None:
            return
        name_item = self.remote_table.item(row, 1)
        if name_item is not None and Path(cache_path).exists():
            name_item.setIcon(QIcon(cache_path))

    # ------------------------------------------------------------------
    # Remote large-image preview (v7 C-S1, Qt only) — double-click an
    # image opens the full-size picture in a dialog, downloaded
    # through the same thumbnail chain (one connection, busy = quiet
    # skip) into a capped preview cache.
    # ------------------------------------------------------------------
    def _preview_cache_path(self, device: Device, rel_path: str,
                            size: int, modified: str) -> Path:
        key = hashlib.sha1(
            f"preview|{device.host}|{rel_path}|{size}|{modified}".encode(
                "utf-8", "ignore")).hexdigest()
        suffix = Path(rel_path).suffix.lower() or ".jpg"
        return self._preview_cache_dir / f"{key}{suffix}"

    def _prune_preview_cache(self):
        try:
            files = [(p.stat().st_mtime, p.stat().st_size, p)
                     for p in self._preview_cache_dir.iterdir()
                     if p.is_file()]
        except Exception:
            return
        total = sum(size for _, size, _ in files)
        if total <= PREVIEW_CACHE_MAX_BYTES:
            return
        files.sort()
        for _, size, path in files:
            if total <= PREVIEW_CACHE_MAX_BYTES:
                break
            try:
                path.unlink()
                total -= size
            except OSError:
                pass

    def _preview_remote_image(self, device: Device, entry: RemoteFile):
        """Download the full image (worker thread) and open it."""
        rel_dir = self.current_remote_dir[len(REMOTE_ROOT):].strip("/")
        rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
        cache_path = self._preview_cache_path(
            device, rel, entry.size, entry.modified)
        if cache_path.exists():
            self._open_preview_dialog(entry, cache_path)
            return
        conn = self.connections.get(device.id)
        if conn.is_busy or self._overall["active"] > 0:
            self._notify("传输进行中，稍后再预览")
            return
        self.statusBar().showMessage(f"正在加载大图“{entry.name}”……")

        def _run():
            tmp_path = cache_path.with_name(cache_path.stem + ".tmp")
            try:
                conn.download(entry.rel_path or rel, tmp_path,
                              lambda *a: None, remote_size=entry.size)
            except Exception as exc:
                debug_log(f"大图下载失败 {rel}: {exc!r}")
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                if self._is_busy_error(exc):
                    self.bridge.invoke.emit(
                        lambda: self._notify("传输进行中，稍后再预览"))
                else:
                    self.bridge.invoke.emit(
                        lambda ex=exc: self._notify(
                            f"大图加载失败：{compact_error(ex)}"))
                return
            try:
                image = QImage(str(tmp_path))
                if image.isNull():
                    raise ValueError("图片文件无法解析")
                self._prune_preview_cache()
                tmp_path.replace(cache_path)
            except Exception as exc:
                debug_log(f"大图保存失败 {rel}: {exc!r}")
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                self.bridge.invoke.emit(
                    lambda ex=exc: self._notify(
                        f"大图加载失败：{compact_error(ex)}"))
                return
            self.bridge.invoke.emit(
                lambda cp=cache_path, e=entry:
                    self._open_preview_dialog(e, cp))

        threading.Thread(target=_run, daemon=True).start()

    def _open_preview_dialog(self, entry: RemoteFile, cache_path: Path):
        if self._closing:
            return
        self.statusBar().showMessage("就绪", 1000)
        dlg = ImagePreviewDialog(
            self, f"预览：{entry.name}", cache_path,
            on_download=lambda: self.download_specific_file(entry.name))
        dlg.exec()

    def _preview_remote_entry(self, name: str):
        device = next((d for d in self.devices
                       if d.id == self.active_device_id), None)
        entry = next((x for x in self.remote_files if x.name == name), None)
        if device is not None and entry is not None:
            self._preview_remote_image(device, entry)

    def _sort_remote_files(self):
        """Apply the current remembered sort to self.remote_files
        (v5 S10: sort survives restarts and re-listings)."""
        key = self._remote_sort_key
        if key is None:
            return

        def sort_key(f):
            if key == "name":
                return f.name.lower()
            if key == "size":
                return f.size
            if key == "modified":
                # MLSD "modify" is YYYYMMDDHHMMSS: lexicographic order
                # is chronological; LIST fallback is "" — tie-break by name.
                return (f.modified or "", f.name.lower())
            if key == "type":
                return get_file_type(f.name)
            return f.name.lower()

        self.remote_files.sort(key=sort_key, reverse=self._remote_sort_reverse)

    def _on_remote_header_clicked(self, col: int):
        if col == 0:
            # Header select-all: check all visible rows, or uncheck all
            # if every visible row is already checked.
            visible = [r for r in range(self.remote_table.rowCount())
                       if not self.remote_table.isRowHidden(r)
                       and self.remote_table.item(r, 0) is not None
                       and self.remote_table.item(r, 0).flags() & Qt.ItemIsUserCheckable]
            all_checked = visible and all(
                self.remote_table.item(r, 0).checkState() == Qt.Checked for r in visible)
            self._set_all_visible_checked(self.remote_table, not all_checked)
            return
        keys = {1: "name", 2: "size", 3: "modified", 4: "type"}
        key = keys.get(col, "name")
        if self._remote_sort_key == key:
            self._remote_sort_reverse = not self._remote_sort_reverse
        else:
            self._remote_sort_key = key
            self._remote_sort_reverse = False
        self.remote_table.horizontalHeader().setSortIndicator(
            col, Qt.DescendingOrder if self._remote_sort_reverse else Qt.AscendingOrder)
        # v5 S10: remember the sort for the next listing / restart.
        try:
            self._settings.setValue("remoteSortKey", self._remote_sort_key)
            self._settings.setValue("remoteSortReverse", self._remote_sort_reverse)
        except Exception:
            pass
        self._sort_remote_files()
        self._rebuild_remote_table()

    def _on_remote_checked(self, item: QTableWidgetItem):
        if item.column() != 0:
            return
        row = item.row()
        name_item = self.remote_table.item(row, 1)
        if name_item:
            checked = item.checkState() == Qt.Checked
            self.file_checked[name_item.text()] = checked
            self._paint_row_checked(self.remote_table, row, checked)
            self._update_summary()
            # v8 C-S3: the checked-total label follows every check.
            self._update_checked_total()

    def _on_remote_cell_clicked(self, row: int, col: int):
        if col == 0:
            return  # Qt already toggled the checkbox
        check = self.remote_table.item(row, 0)
        if check is not None and check.flags() & Qt.ItemIsUserCheckable:
            check.setCheckState(
                Qt.Unchecked if check.checkState() == Qt.Checked else Qt.Checked)

    def _on_remote_double_clicked(self, row: int, col: int):
        name_item = self.remote_table.item(row, 1)
        if not name_item:
            return
        name = name_item.text()
        entry = next((x for x in self.remote_files if x.name == name), None)
        if entry is None:
            return
        # Double-click fires two cellClicked first (net-zero toggle for
        # files); do NOT toggle again here.
        if entry.is_dir:
            self._navigate_remote_dir(self._remote_full_path(name) + "/")
        elif Path(name).suffix.lower() in THUMB_EXTS:
            # v7 C-S1: double-click an image previews it large
            # instead of downloading it.
            self._preview_remote_entry(name)
        else:
            self.download_specific_file(name)

    def _remote_context_menu(self, pos):
        item = self.remote_table.itemAt(pos)
        if not item:
            return
        name_item = self.remote_table.item(item.row(), 1)
        if not name_item:
            return
        name = name_item.text()
        entry = next((x for x in self.remote_files if x.name == name), None)
        if entry is None:
            return
        menu = QMenu(self)
        if entry.is_dir:
            menu.addAction("下载文件夹", lambda: self.download_specific_file(name))
            menu.addAction("删除文件夹", lambda: self._delete_remote_entry(name, True))
        else:
            menu.addAction("下载", lambda: self.download_specific_file(name))
            if Path(name).suffix.lower() in THUMB_EXTS:
                # v7 C-S1: large preview for images.
                menu.addAction("预览大图",
                               lambda: self._preview_remote_entry(name))
            menu.addAction("删除", lambda: self._delete_remote_entry(name, False))
            menu.addAction("复制远程路径",
                           lambda: self._copy_remote_path(name))
        # v7 B-M2: download the checked entries to a chosen folder.
        menu.addAction("下载到…（选目录）", self._download_selected_to_dir)
        menu.addAction("重命名", lambda: self._rename_remote_entry(name))
        # v6 M4/M5: batch operations on the checked remote entries.
        menu.addSeparator()
        menu.addAction("批量重命名选中…", self._batch_rename_remote)
        menu.addAction("移动选中到文件夹…", self._move_remote_selected)
        menu.addAction("删除选中", self._delete_remote_selected)
        menu.addSeparator()
        # v8 B-M3: clean up empty folders under the current directory.
        menu.addAction("清理空文件夹…", self._clean_empty_remote_folders)
        menu.addSeparator()
        menu.addAction("全选", lambda: self.set_all_files(True))
        menu.addAction("全不选", lambda: self.set_all_files(False))
        menu.exec(self.remote_table.mapToGlobal(pos))

    def _find_empty_folders(self, conn, rel: str) -> List[str]:
        """v8 B-M3: empty remote folders under ``rel`` (rel is
        relative to REMOTE_ROOT, "" = root). Uses the core's
        find_empty_folders() when it has landed; otherwise the same
        answer from one list_recursive() walk. Returned paths are
        relative to REMOTE_ROOT, deepest first.

        NOTE on the definition of "empty" (v8-plan.md said
        leaf-only, but the core that landed defines it as
        subtree-empty — a folder counts when it holds no files
        anywhere below it, so a chain of empty folders is reported
        deepest-first and the UI can delete the whole chain in one
        pass, in list order). The Qt side follows the landed core:
        a folder that contains only empty folders is empty too, and
        a folder holding any file — at any depth — is never listed
        and never touched."""
        fn = getattr(conn, "find_empty_folders", None)
        if callable(fn):
            return [str(p) for p in (fn(rel) or [])]
        entries = conn.list_recursive(REMOTE_ROOT + rel)
        dirs = set()
        file_ancestors = set()
        for entry in entries:
            p = entry.rel_path or entry.name
            full = (rel.strip("/") + "/" + p) if rel else p
            if entry.is_dir:
                dirs.add(full)
            else:
                parts = full.split("/")[:-1]
                for i in range(1, len(parts) + 1):
                    file_ancestors.add("/".join(parts[:i]))
        empty = [d for d in dirs if d not in file_ancestors]
        return sorted(empty, key=lambda d: (-d.count("/"), d.lower()))

    def _clean_empty_remote_folders(self):
        """v8 B-M3: list the empty folders under the current remote
        directory (worker thread — list_recursive is FTP I/O), show
        the list for confirmation, then delete them one by one. The
        delete results reuse the v7 batch tracker, so the table
        refreshes once and one summary toast appears at the end."""
        if not self.active_device_id:
            QMessageBox.warning(self, "没有当前设备", "请先选择一个在线设备。")
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        rel = self._remote_rel_dir()
        self.statusBar().showMessage("正在查找空文件夹……")

        def _run():
            try:
                conn = self.connections.get(device.id)
                found = self._find_empty_folders(conn, rel)
            except Exception as exc:
                debug_log(f"查找空文件夹失败: {exc!r}")
                self.bridge.invoke.emit(
                    lambda e=exc: QMessageBox.warning(
                        self, "查找失败", f"无法列出空文件夹：{compact_error(e)}"))
                return
            self.bridge.invoke.emit(
                lambda f=found: self._confirm_clean_empty_folders(device, f))

        threading.Thread(target=_run, daemon=True).start()

    def _confirm_clean_empty_folders(self, device: Device, found: List[str]):
        if not found:
            self._notify("当前目录下没有空文件夹")
            return
        shown = "\n".join(f"· {p}" for p in found[:20])
        if len(found) > 20:
            shown += f"\n……等共 {len(found)} 个"
        if QMessageBox.question(
                self, "清理空文件夹",
                f"以下 {len(found)} 个空文件夹将被删除，非空文件夹不会动：\n{shown}",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return
        entries = [RemoteFile(name=p.rsplit("/", 1)[-1], rel_path=p,
                              is_dir=True) for p in found]
        self._remote_batch = {"kind": "delete", "total": len(entries),
                              "done": 0, "async_failed": 0, "failed": [],
                              "device_id": device.id}
        try:
            self.engine.delete_remote_files(device, entries)
        except Exception as exc:
            self._remote_batch = None
            QMessageBox.warning(self, "删除失败", f"无法删除空文件夹：{compact_error(exc)}")

    def _update_checked_total(self):
        """v8 C-S3: total size of the checked remote entries, shown
        in the header label. Files sum instantly; folders use the
        cached folder_size (filled by the download sizing worker or
        by the worker below). While a folder size is unknown the
        label says "正在统计…" and a worker fetches it in the
        background — never FTP I/O on the GUI thread."""
        checked = self._checked_remote_entries()
        if not checked:
            self.checked_total_label.setText("")
            return
        total = 0
        truncated = False
        missing = []
        for entry in checked:
            if entry.is_dir:
                rel = entry.rel_path or entry.name
                cached = self._checked_folder_sizes.get(rel)
                if cached is None:
                    missing.append(entry)
                else:
                    total += int(cached[0] or 0)
                    truncated = truncated or bool(cached[1])
            else:
                total += int(entry.size or 0)
        if missing:
            self.checked_total_label.setText(
                f"已选 {len(checked)} 项 · 正在统计…")
            if not self._checked_total_busy:
                self._checked_total_busy = True
                threading.Thread(target=self._fetch_checked_folder_sizes,
                                 args=(list(missing),), daemon=True).start()
            return
        text = f"已选 {len(checked)} 项 · 共 {format_size(total)}"
        if truncated:
            text += "（未计全）"
        self.checked_total_label.setText(text)

    def _fetch_checked_folder_sizes(self, entries):
        try:
            device = next(
                (d for d in self.devices if d.id == self.active_device_id),
                None)
            if device is None:
                return
            conn = self.connections.get(device.id)
            for entry in entries:
                rel = entry.rel_path or entry.name
                try:
                    self._checked_folder_sizes[rel] = \
                        self._remote_folder_size(conn, rel)
                except Exception as exc:
                    debug_log(f"统计勾选文件夹大小失败 {rel}: {exc!r}")
                    self._checked_folder_sizes[rel] = (0, True)
        finally:
            self._checked_total_busy = False
            self.bridge.invoke.emit(self._update_checked_total)

    def _checked_remote_entries(self) -> List[RemoteFile]:
        """Checked remote entries (files and folders)."""
        return [f for f in self.remote_files if self.file_checked.get(f.name, False)]

    def _batch_rename_remote(self):
        """v6 M4: rename every checked remote entry in one dialog.
        New names come from utils.rename_with_rule; each rename goes
        through engine.rename_remote; a failure is reported per file
        and never aborts the rest of the batch. Conflicts follow the
        global conflict policy (the engine applies it).

        v7 D-P2-3: the batch refreshes the table once and toasts once
        at the end (see _on_remote_operation / _finish_remote_batch),
        instead of one refresh + one toast per rename."""
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            QMessageBox.warning(self, "没有当前设备", "请先选择一个在线设备。")
            return
        entries = self._checked_remote_entries()
        if not entries:
            QMessageBox.warning(self, "没有选择文件", "请先勾选要重命名的文件或文件夹。")
            return
        dlg = BatchRenameDialog(self, [e.name for e in entries])
        if dlg.exec() != QDialog.Accepted:
            return
        pairs = dlg.pairs()
        if not pairs:
            self._notify("没有名称需要改动")
            return
        failures = []
        submitted = 0
        for old_name, new_name in pairs:
            try:
                self.engine.rename_remote(
                    device, self._remote_full_path(old_name), new_name)
                submitted += 1
            except ValueError as exc:
                failures.append(f"{old_name}：{exc}")
            except Exception as exc:
                failures.append(f"{old_name}：{compact_error(exc)}")
        if submitted:
            # The per-item callbacks land in _on_remote_operation;
            # the batch tracker collects them and refreshes + toasts
            # once, when the last one arrives.
            self._remote_batch = {
                "kind": "rename", "device_id": device.id,
                "total": submitted, "done": 0, "async_failed": 0,
                "failed": list(failures)}
        elif failures:
            QMessageBox.warning(
                self, "部分重命名失败",
                "以下项目重命名失败，其余已提交：\n" + "\n".join(failures))

    def _move_remote_selected(self):
        """v6 M5: move every checked remote entry into another folder
        (RNFR/RNTO across directories, via engine.move_remote).

        v7 D-P2-4: per-item failures are collected and summarised at
        the end of the batch instead of aborting on the first one.
        Moving into the folder the files are already in is refused
        by the dialog before it confirms (see MoveRemoteDialog); the
        check here is only a safety net."""
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            QMessageBox.warning(self, "没有当前设备", "请先选择一个在线设备。")
            return
        entries = self._checked_remote_entries()
        if not entries:
            QMessageBox.warning(self, "没有选择文件", "请先勾选要移动的文件或文件夹。")
            return
        subdirs = [f.name for f in self.remote_files if f.is_dir]
        dlg = MoveRemoteDialog(self, self._remote_rel_dir(), subdirs,
                               [e.name for e in entries])
        if dlg.exec() != QDialog.Accepted:
            return
        target_dir = dlg.target_dir()
        if target_dir == self._remote_rel_dir():
            self._notify("目标文件夹就是当前文件夹，无需移动")
            return
        failures = []
        submitted = 0
        skipped_same = 0
        for entry in entries:
            old_path = self._remote_full_path(entry.name)
            new_path = (f"{REMOTE_ROOT}{target_dir}/{entry.name}"
                        if target_dir else f"{REMOTE_ROOT}{entry.name}")
            if old_path == new_path:
                # Already where it would go: the engine returns
                # silently with no callback, so do not count it in
                # the batch (the tracker would wait forever).
                skipped_same += 1
                continue
            try:
                self.engine.move_remote(device, old_path, new_path)
                submitted += 1
            except ValueError as exc:
                failures.append(f"{entry.name}：{exc}")
            except Exception as exc:
                failures.append(f"{entry.name}：{compact_error(exc)}")
        if submitted:
            self._remote_batch = {
                "kind": "move", "device_id": device.id,
                "total": submitted, "done": 0, "async_failed": 0,
                "failed": list(failures), "skipped_same": skipped_same}
        elif failures:
            QMessageBox.warning(
                self, "移动失败",
                "以下项目移动失败：\n" + "\n".join(failures))
        elif skipped_same:
            self._notify("选中的项目已在目标文件夹，无需移动")

    def _delete_remote_selected(self):
        """v6 S8: delete every checked remote entry, with the count
        and total size in the confirm dialog (v7 B-M4: folders are
        sized first, so their size shows too)."""
        entries = self._checked_remote_entries()
        if not entries:
            QMessageBox.warning(self, "没有选择文件", "请先勾选要删除的文件或文件夹。")
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        self._confirm_delete_remote(device, entries)

    def _rename_remote_entry(self, name: str):
        """v4: rename a remote file or folder. The engine validates
        and does the FTP work in a worker thread; the result comes
        back via _on_remote_operation("rename", ...)."""
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            QMessageBox.warning(self, "没有当前设备", "请先选择一个在线设备。")
            return
        new_name, ok = QInputDialog.getText(
            self, "重命名", "新名称：", QLineEdit.Normal, name)
        if not ok:
            return
        new_name = new_name.strip()
        if not new_name or "/" in new_name or "\\" in new_name \
                or new_name in (".", ".."):
            QMessageBox.warning(self, "名称无效",
                                "名称不能为空，也不能包含 / 或 \\。")
            return
        if new_name == name:
            return
        try:
            self.engine.rename_remote(device, self._remote_full_path(name),
                                      new_name)
        except ValueError as exc:
            QMessageBox.warning(self, "名称无效", str(exc))

    def _copy_remote_path(self, name: str):
        QApplication.clipboard().setText(self._remote_full_path(name))
        self._notify(f"已复制远程路径：{self._remote_full_path(name)}")

    def set_all_files(self, value: bool):
        # Only visible (not search-hidden) rows.
        self._set_all_visible_checked(self.remote_table, value)

    def selected_remote_files(self) -> List[RemoteFile]:
        return [f for f in self.remote_files
                if not f.is_dir and self.file_checked.get(f.name, False)]

    def selected_remote_entries(self) -> List[RemoteFile]:
        """Checked files AND folders (for whole-folder download)."""
        return [f for f in self.remote_files if self.file_checked.get(f.name, False)]

    def download_specific_file(self, name: str):
        entry = next((x for x in self.remote_files if x.name == name), None)
        if not entry:
            return
        self._set_remote_row_checked(name, True)
        self.download_selected()

    def download_selected(self, download_dir=None):
        if not self.active_device_id:
            QMessageBox.warning(self, "没有当前设备", "请先选择一个在线设备。")
            return
        entries = self.selected_remote_entries()
        if not entries:
            QMessageBox.warning(self, "没有选择文件", "请先勾选要取回的文件或文件夹。")
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        # v7 B-M2: the download target dir (remembered, or the one
        # the user just picked via "下载到…"). Defaults to LOCAL_ROOT.
        # v8 C-S2: a per-device remembered dir wins over the global one.
        target_dir = download_dir or self._download_dir_for(device)
        self._download_with_folder_sizes(device, list(entries), target_dir)

    def _download_dir_for(self, device: Device) -> str:
        """v8 C-S2: per-device download dir first, then the global
        remembered dir, then LOCAL_ROOT. Read with getattr so the
        window also works before the core Device gains the field."""
        per_device = getattr(device, "last_download_dir", "") or ""
        if per_device:
            return per_device
        return self._download_dir or str(LOCAL_ROOT)

    def _download_selected_to_dir(self):
        """v7 B-M2: pick a download folder first, remember it, then
        download the checked entries there."""
        if not self.active_device_id:
            QMessageBox.warning(self, "没有当前设备", "请先选择一个在线设备。")
            return
        if not self.selected_remote_entries():
            QMessageBox.warning(self, "没有选择文件", "请先勾选要取回的文件或文件夹。")
            return
        folder = QFileDialog.getExistingDirectory(
            self, "选择下载目录", self._download_dir)
        if not folder:
            return
        self._download_dir = folder
        self.config_manager.settings["last_download_dir"] = folder
        # v8 C-S2: remember it on this device too (the core persists
        # the field once it owns it; setattr keeps it working now).
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if device is not None:
            setattr(device, "last_download_dir", folder)
        self._save_config_now()
        self.download_selected(download_dir=folder)

    def _remote_folder_size(self, conn, rel: str):
        """(total_bytes, truncated) for a remote folder.

        v7 B-M4: the core's folder_size() when it has landed; before
        that, the same numbers from one list_recursive() walk."""
        fn = getattr(conn, "folder_size", None)
        if callable(fn):
            return fn(rel)
        files = conn.list_recursive(REMOTE_ROOT + rel)
        total = sum(int(f.size or 0) for f in files if not f.is_dir)
        return total, bool(getattr(conn, "list_truncated", False))

    def _local_disk_check(self, path, needed_bytes: int):
        """v7 B-M10: (ok, free_bytes, missing_bytes) for a download
        target. Uses the core's check_free_space when it has landed,
        else shutil.disk_usage directly. When the free space cannot
        be read at all, do not block the download."""
        fn = getattr(_core_utils, "check_free_space", None)
        if callable(fn):
            try:
                return fn(str(path), int(needed_bytes))
            except Exception:
                pass
        try:
            free = int(shutil.disk_usage(str(path)).free)
        except Exception:
            return (True, 0, 0)
        needed = int(needed_bytes)
        return (free >= needed, free, max(0, needed - free))

    def _enqueue_downloads(self, device, entries, download_dir):
        """enqueue_downloads() with the v7 download_dir kwarg; an
        older core gets the plain call (files land in LOCAL_ROOT).
        v8 U-P1-1: the engine raises ValueError when this batch plus
        the already-pending downloads no longer fit on disk — that
        is a user-facing "磁盘空间不足", not a crash. Catch it here
        (the single choke point for every download enqueue) and
        return 0."""
        try:
            return self.engine.enqueue_downloads(
                list(entries), device, download_dir=download_dir)
        except ValueError as exc:
            QMessageBox.warning(self, "磁盘空间不足", str(exc))
            return 0
        except TypeError:
            return self.engine.enqueue_downloads(list(entries), device)

    def _pending_download_bytes(self, download_dir: str) -> int:
        """v8 U-P1-1: bytes of downloads already pending (waiting /
        transferring / retrying) into the same target directory, so
        the pre-check sees the same total the engine will enforce.
        Paths are compared after abspath normalisation."""
        try:
            target = os.path.abspath(str(download_dir or LOCAL_ROOT))
        except Exception:
            target = str(download_dir or LOCAL_ROOT)
        total = 0
        try:
            tasks = list(self.engine.tasks.values())
        except Exception:
            return 0
        for task in tasks:
            if task.direction != "download":
                continue
            if task.status not in ("等待", "传输中", "重试中"):
                continue
            eff = getattr(task, "download_dir", "") or str(LOCAL_ROOT)
            try:
                eff = os.path.abspath(str(eff))
            except Exception:
                pass
            if eff == target:
                total += int(getattr(task, "size", 0) or 0)
        return total

    def _download_with_folder_sizes(self, device, entries, download_dir):
        """Download entries, sizing folders first (worker thread) so
        the estimate and the disk-space check see the real total.
        Plain files go straight through, as before.

        v8 U-P1-2/U-P2-4: same re-entrancy guard as
        upload_from_queue — a second click inside the thumbnail-stop
        pump in _finish_download_enqueue must not start a second
        sizing worker / enqueue. The flag is cleared in
        _finish_download_enqueue (finally), which runs for both the
        sync and the worker path."""
        if self._enqueue_busy:
            return
        self._enqueue_busy = True
        folders = [e for e in entries if e.is_dir]
        if not folders:
            self._finish_download_enqueue(device, entries, download_dir, {})
            return
        self.statusBar().showMessage("正在统计文件夹大小……")

        def _run():
            sizes = {}
            try:
                conn = self.connections.get(device.id)
                for folder in folders:
                    rel = folder.rel_path or folder.name
                    try:
                        sizes[folder.name] = self._remote_folder_size(conn, rel)
                    except Exception as exc:
                        debug_log(f"统计文件夹大小失败 {rel}: {exc!r}")
                        sizes[folder.name] = (0, True)
            except Exception as exc:
                debug_log(f"统计文件夹大小失败: {exc!r}")
            self.bridge.invoke.emit(
                lambda: self._finish_download_enqueue(
                    device, entries, download_dir, sizes))

        try:
            threading.Thread(target=_run, daemon=True).start()
        except Exception as exc:
            self._enqueue_busy = False
            debug_log(f"启动文件夹大小统计失败: {exc!r}")
            self._notify("下载失败，无法启动后台任务")

    def _finish_download_enqueue(self, device, entries, download_dir,
                                 folder_sizes):
        """v8 U-P1-2: the guard set in _download_with_folder_sizes
        is cleared here (finally) — the finish runs for both the
        sync path and the worker path, so this is the one place that
        can release it."""
        try:
            self._finish_download_enqueue_impl(
                device, entries, download_dir, folder_sizes)
        finally:
            self._enqueue_busy = False

    def _finish_download_enqueue_impl(self, device, entries, download_dir,
                                      folder_sizes):
        """Enqueue after the folder sizes are known: disk-space check
        (v7 B-M10) first, then the real total in the toast (v7 B-M4)."""
        # Pass the entries as listed by the core: each carries
        # rel_path (relative to REMOTE_ROOT, e.g. "docs/a.jpg"), which
        # enqueue_downloads() uses for the remote path and the local
        # destination — copying them would lose rel_path and break
        # downloads from a subdirectory.
        total_bytes = sum(e.size for e in entries if not e.is_dir)
        total_bytes += sum(size for size, _ in folder_sizes.values())
        truncated = any(t for _, t in folder_sizes.values())
        # v8 U-P1-1: the pre-check counts this batch PLUS the
        # downloads already pending into the same directory — the
        # same total the engine enforces (a single batch can fit
        # while two stacked batches cannot).
        check_bytes = total_bytes + self._pending_download_bytes(download_dir)
        ok, free, missing = self._local_disk_check(download_dir, check_bytes)
        if not ok:
            QMessageBox.warning(
                self, "磁盘空间不足",
                f"下载需要约 {format_size(check_bytes)}，"
                f"“{download_dir}”剩余 {format_size(free)}，"
                f"还缺 {format_size(missing)}。\n请清理磁盘或换一个下载目录。")
            return
        if self._overall["active"] == 0:
            self._reset_overall()
        # v7 A-11: free the connection from any in-flight thumbnail
        # before the engine's first attempt (see the helper).
        self._stop_thumbnails_before_transfer()
        total = self._enqueue_downloads(device, entries, download_dir)
        self._overall["task_count"] += total
        extra = "（文件夹内容在后台展开入队）" if any(e.is_dir for e in entries) else ""
        # v6 S7 / v7 B-M4: pre-transfer estimate — folders are now
        # measured, so the total is real ("约" when the walk stopped
        # early and part of a folder went uncounted).
        size_text = f"，共约 {format_size(total_bytes)}（未计全）" if truncated \
            else f"，共 {format_size(total_bytes)}"
        self._notify(f"已加入 {total} 个下载任务{extra}{size_text}")

    # -- remote create / delete (worker thread, UI never blocks) ---------
    def _create_remote_folder(self):
        if not self.active_device_id:
            QMessageBox.warning(self, "没有当前设备", "请先选择一个在线设备。")
            return
        name, ok = QInputDialog.getText(
            self, "新建文件夹", "文件夹名称（可用 / 一次建多级，如 照片/2026）：")
        if not ok:
            return
        # v7 C-S8: "a/b/c" creates the whole chain at once (the
        # engine's ensure_remote_dir makes every level). Each level
        # is validated — no empty level, no "." / "..", no "\\".
        name = name.strip().strip("/")
        parts = [p.strip() for p in name.split("/")] if name else []
        if not parts or "\\" in name or any(
                not p or p in (".", "..") for p in parts):
            QMessageBox.warning(self, "名称无效",
                                "文件夹名称不能为空，每一级都不能是 . 或 ..，"
                                "也不能包含 \\。可用 / 一次建多级，如 照片/2026。")
            return
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        # Engine API (v3 core): create_remote_folder(device, name)
        # takes the path relative to REMOTE_ROOT and runs in a worker
        # thread; the result comes back via on_remote_operation.
        rel_dir = self._remote_rel_dir()
        rel_name = f"{rel_dir}/{name}" if rel_dir else name
        self.engine.create_remote_folder(device, rel_name)

    def _delete_remote_entry(self, name: str, is_dir: bool):
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            return
        entry = next((x for x in self.remote_files if x.name == name), None)
        if entry is None:
            entry = RemoteFile(name, 0, "", is_dir)
        self._confirm_delete_remote(device, [entry])

    def _confirm_delete_remote(self, device: Device, entries):
        """Confirm a remote delete. Folders are sized first (worker
        thread, v7 B-M4) so the confirm shows their real size."""
        folders = [e for e in entries if e.is_dir]
        if not folders:
            self._show_delete_confirm(device, entries, {})
            return
        self.statusBar().showMessage("正在统计文件夹大小……")

        def _run():
            sizes = {}
            try:
                conn = self.connections.get(device.id)
                for folder in folders:
                    rel = folder.rel_path or folder.name
                    try:
                        sizes[folder.name] = self._remote_folder_size(conn, rel)
                    except Exception as exc:
                        debug_log(f"统计文件夹大小失败 {rel}: {exc!r}")
                        sizes[folder.name] = (0, True)
            except Exception as exc:
                debug_log(f"统计文件夹大小失败: {exc!r}")
            self.bridge.invoke.emit(
                lambda: self._show_delete_confirm(device, entries, sizes))

        threading.Thread(target=_run, daemon=True).start()

    def _show_delete_confirm(self, device: Device, entries, folder_sizes):
        # v6 S8 / v7 B-M4: the confirm names the count and the size,
        # so deleting a 2 GB video does not feel like deleting a
        # 2 KB text file. A truncated folder walk is marked
        # "约 X（未计全）".
        lines = []
        for entry in entries:
            if entry.is_dir:
                size, truncated = folder_sizes.get(entry.name, (0, True))
                if size:
                    size_text = (f"约 {format_size(size)}（未计全）" if truncated
                                 else format_size(size))
                else:
                    size_text = "大小未知"
                lines.append(f"文件夹“{entry.name}”（{size_text}）")
            elif entry.size:
                lines.append(f"文件“{entry.name}”（{format_size(entry.size)}）")
            else:
                lines.append(f"文件“{entry.name}”")
        files = [e for e in entries if not e.is_dir]
        dirs = [e for e in entries if e.is_dir]
        total = sum(e.size for e in files)
        if len(entries) > 1:
            head = (f"确定删除选中的 {len(entries)} 个项目吗？"
                    f"（文件 {len(files)} 个，共 {format_size(total)}"
                    + (f"；文件夹 {len(dirs)} 个" if dirs else "") + "）")
        else:
            head = (f"确定删除远程{'文件夹' if dirs else '文件'}"
                    f"“{entries[0].name}”吗？")
        hint = "\n只能删除空文件夹，非空文件夹会被服务器拒绝。" if dirs else ""
        backup_note = "\n删除前会先备份文件到本地回收站（文件夹不备份）。" if files else ""
        text = head + "\n" + "\n".join(lines) + hint + backup_note
        if QMessageBox.question(self, "删除远程项目", text) != QMessageBox.Yes:
            return
        self._delete_remote_entries_async(device, entries)

    def _delete_remote_entry_confirmed(self, device: Device, entry: RemoteFile):
        """Delete one remote entry, backing a file up to the local
        trash first (v6 M8). If the backup fails, the delete does not
        happen — the file is safer on the phone than in a half-written
        trash copy. Non-empty directories are still refused by the
        server (RMD), as before.

        v7 A-12: the backup runs in a worker thread — a large file
        used to freeze the UI while trash_backup downloaded it on
        the GUI thread."""
        self._delete_remote_entries_async(device, [entry])

    def _delete_remote_entries_async(self, device: Device, entries):
        """Back up (files) + delete, one entry at a time, in a worker
        thread. Sequential on purpose: the backups share one FTP
        connection, and the core refuses a second transfer while one
        is active. The status bar shows progress; the result lands
        back on the UI thread."""
        self.statusBar().showMessage("正在备份到回收站……")

        def _run():
            failures = []
            deleted = 0
            for entry in entries:
                if entry.is_dir:
                    try:
                        self.engine.delete_remote_files(device, [entry])
                        deleted += 1
                    except Exception as exc:
                        failures.append((entry.name, compact_error(exc)))
                    continue
                try:
                    trash_id = self.engine.trash_backup(
                        device, [entry.rel_path or entry.name])
                except Exception as exc:
                    failures.append((entry.name, self._trash_busy_message(exc)))
                    continue
                if not trash_id:
                    failures.append((entry.name, "备份到回收站失败"))
                    continue
                try:
                    self.engine.delete_remote_files(device, [entry])
                    deleted += 1
                except Exception as exc:
                    failures.append((entry.name, compact_error(exc)))
            self.bridge.invoke.emit(
                lambda: self._on_remote_delete_batch_done(deleted, failures))

        threading.Thread(target=_run, daemon=True).start()

    @staticmethod
    def _trash_busy_message(exc: BaseException) -> str:
        # v7 A-12: the core refuses trash work while a transfer is
        # active — surface that as "传输进行中，稍后再删".
        if "传输进行中" in str(exc) or "正忙" in str(exc):
            return "传输进行中，稍后再删"
        return compact_error(exc)

    def _on_remote_delete_batch_done(self, deleted: int, failures):
        self.statusBar().showMessage("就绪", 2000)
        # Successes report one by one via on_remote_operation
        # ("已删除：…") as they land; only failures need a summary.
        if failures:
            QMessageBox.warning(
                self, "部分删除失败",
                "以下项目未删除：\n" + "\n".join(
                    f"{name}：{reason}" for name, reason in failures))

    def _on_remote_operation(self, kind: str, device_id: str, target: str,
                             ok: bool, error: str):
        """Engine callback (v3 core, already on the UI thread):
        delete / create_folder / expand / rename / move results."""
        # v7 D-P2-3/D-P2-4: while a batch rename/move is running,
        # collect the per-item results and report once at the end
        # instead of refreshing the table and toasting per item.
        # (Each submitted rename/move emits exactly one callback, so
        # done == total is the reliable end of the batch.)
        batch = self._remote_batch
        if batch is not None and kind == batch["kind"]:
            batch["done"] += 1
            if not ok:
                batch["async_failed"] += 1
                batch["failed"].append(f"{target}：{error or '失败'}")
            if batch["done"] >= batch["total"]:
                self._remote_batch = None
                self._finish_remote_batch(batch)
            return
        if ok:
            if kind == "delete":
                self._notify(f"已删除：{target}")
            elif kind == "create_folder":
                self._notify(f"已创建文件夹：{target}")
            elif kind == "expand":
                self._notify(f"已展开远程文件夹：{target}")
            elif kind == "rename":
                self._notify(f"已重命名：{target}")
            elif kind == "move":
                self._notify(f"已移动：{target}")
            else:
                self._notify(f"操作完成：{target}")
            if device_id == self.active_device_id and kind in (
                    "delete", "create_folder", "rename", "move"):
                self.refresh_active_device()
            return
        # Failure: show the server's own error verbatim (e.g. a
        # non-empty folder refused by RMD) — never a generic message.
        title = {"delete": "删除失败", "create_folder": "创建文件夹失败",
                 "expand": "展开远程文件夹失败",
                 "rename": "重命名失败",
                 "move": "移动失败"}.get(kind, "远程操作失败")
        QMessageBox.critical(self, title, f"服务器返回：\n{error or target}")

    def _finish_remote_batch(self, batch: dict):
        """One refresh + one summary at the end of a batch rename/move
        (v7 D-P2-3/D-P2-4). ``failed`` mixes the synchronous submit
        failures with the async ones; ``async_failed`` counts only
        the callbacks that failed, so the success count is exact."""
        kind = batch["kind"]
        # v8 B-M3: the empty-folder cleanup reuses this tracker with
        # kind "delete" — same one-refresh + one-summary behaviour.
        verb = {"rename": "重命名", "move": "移动",
                "delete": "删除"}.get(kind, "处理")
        failed = batch.get("failed") or []
        succeeded = batch["total"] - batch.get("async_failed", 0)
        if batch.get("device_id") == self.active_device_id:
            self.refresh_active_device()
        if failed:
            QMessageBox.warning(
                self, f"部分{verb}失败",
                f"已{verb} {succeeded} 个，以下 {len(failed)} 个失败：\n"
                + "\n".join(failed))
        else:
            extra = ""
            if batch.get("skipped_same"):
                extra = f"（{batch['skipped_same']} 个已在目标文件夹）"
            self._notify(f"已{verb} {succeeded} 个{extra}")

    # ------------------------------------------------------------------
    # Remote search (v6 M6) — recursive, whole-tree, by file name.
    # The search box filters the current folder while typing; with
    # "搜全部子目录" checked, Enter searches the whole tree in a
    # worker thread and shows the matches in a dialog (the folder
    # listing underneath is left untouched).
    # ------------------------------------------------------------------
    def _on_remote_search_enter(self):
        query = self.search_entry.text().strip()
        if not query:
            return
        if not self.search_all_check.isChecked():
            return  # plain in-folder filter, already applied live
        device = next((d for d in self.devices if d.id == self.active_device_id), None)
        if not device:
            QMessageBox.warning(self, "没有当前设备", "请先选择一个在线设备。")
            return
        conn = self.connections.get(device.id)
        # v7 D-P2-5: a search shares the device's connection — never
        # start one while a transfer owns it.
        if conn.is_busy or self._overall["active"] > 0:
            self._notify("传输进行中，稍后再搜")
            return
        self.statusBar().showMessage(f"正在全目录搜索“{query}”……")
        threading.Thread(target=self._search_remote_worker,
                         args=(conn, query, device), daemon=True).start()

    def _search_remote_worker(self, conn, query: str, device: Device):
        # v7 C-S7: "含路径" also matches the folder path. The core
        # takes match_path from v7; an older core gets the plain
        # name-only call (and the user is told once).
        match_path = bool(
            getattr(self, "search_path_check", None) is not None
            and self.search_path_check.isChecked())
        try:
            try:
                matches, truncated = conn.search_remote(
                    query, match_path=match_path)
            except TypeError:
                matches, truncated = conn.search_remote(query)
                if match_path:
                    self.bridge.invoke.emit(
                        lambda: self._notify(
                            "核心暂不支持按路径搜索，已按文件名搜索"))
        except Exception as exc:
            debug_log(f"远程搜索失败: {exc!r}")
            # v7 D-P2-5: "连接正忙" is not a failure — the transfer
            # owns the connection; say so and stay quiet otherwise.
            if self._is_busy_error(exc):
                self.bridge.invoke.emit(
                    lambda: self._notify("传输进行中，稍后再搜"))
            else:
                self.bridge.invoke.emit(
                    lambda ex=exc: self._notify(f"搜索失败：{compact_error(ex)}"))
            return
        self.bridge.invoke.emit(
            lambda m=list(matches), t=bool(truncated), q=query, d=device:
                self._show_search_results(m, t, q, d))

    def _show_search_results(self, matches, truncated: bool, query: str,
                             device: Device):
        if self._closing:
            return
        self.statusBar().showMessage(
            f"搜索“{query}”：找到 {len(matches)} 项"
            + ("（结果可能不全）" if truncated else ""))
        dlg = RemoteSearchDialog(
            self, query, matches, truncated,
            on_download=lambda entries: self._download_search_results(entries, device),
            on_open_folder=lambda entry: self._open_search_result_folder(entry))
        dlg.exec()

    def _download_search_results(self, entries, device: Device):
        self._download_with_folder_sizes(device, list(entries),
                                         self._download_dir)

    def _open_search_result_folder(self, entry: RemoteFile):
        rel = entry.rel_path or entry.name
        folder = rel.rsplit("/", 1)[0] if "/" in rel else ""
        target = f"{REMOTE_ROOT}{folder}/" if folder else REMOTE_ROOT
        self._navigate_remote_dir(target)

    # ------------------------------------------------------------------
    # Trash (v6 M8) — files deleted from the phone were backed up
    # locally first. The dialog lists the backups and restores or
    # clears them.
    # ------------------------------------------------------------------
    def _open_trash_dialog(self):
        # v7 B-M5: expire over-age / over-cap backups when the trash
        # is opened. The core provides prune_trash from v7; before
        # that the dialog just lists what is there.
        prune = getattr(self.engine, "prune_trash", None)
        if callable(prune):
            try:
                settings = self.config_manager.settings
                max_age = int(settings.get(
                    "trash_max_age_days", TRASH_DEFAULT_MAX_AGE_DAYS) or 0)
                max_total = int(settings.get(
                    "trash_max_total_bytes",
                    TRASH_DEFAULT_MAX_TOTAL_BYTES) or 0)
                removed = prune(max_age_days=max_age,
                                max_total_bytes=max_total)
                if removed:
                    debug_log(f"回收站已清理 {removed} 份过期/超量备份")
            except Exception as exc:
                debug_log(f"回收站清理失败: {exc!r}")
        try:
            entries = list(self.engine.list_trash() or [])
        except Exception as exc:
            debug_log(f"读取回收站失败: {exc!r}")
            QMessageBox.warning(self, "回收站不可用",
                                f"读取回收站失败：{compact_error(exc)}")
            return
        dlg = TrashDialog(self, entries,
                          on_restore=self._restore_trash_entry,
                          on_delete=self._delete_trash_entry,
                          on_clear_all=self._clear_trash)
        self._trash_dialog = dlg
        dlg.exec()
        self._trash_dialog = None

    def _refresh_trash_dialog(self):
        dlg = getattr(self, "_trash_dialog", None)
        if dlg is not None:
            dlg.set_entries(self._trash_dialog_entries())

    def _trash_dialog_entries(self):
        try:
            return list(self.engine.list_trash() or [])
        except Exception as exc:
            debug_log(f"读取回收站失败: {exc!r}")
            return []

    def _restore_trash_entry(self, trash_id: str):
        # v7 A-12: restore uploads back to the phone — FTP I/O, so
        # never on the GUI thread.
        self.statusBar().showMessage("正在从回收站还原……")

        def _run():
            try:
                ok = bool(self.engine.restore_trash(trash_id))
                err = None
            except Exception as exc:
                ok, err = False, exc
            self.bridge.invoke.emit(
                lambda: self._on_trash_restore_done(trash_id, ok, err))

        threading.Thread(target=_run, daemon=True).start()

    def _on_trash_restore_done(self, trash_id: str, ok: bool, err):
        self.statusBar().showMessage("就绪", 2000)
        if err is not None:
            debug_log(f"还原回收站失败: {err!r}")
            QMessageBox.critical(self, "还原失败", f"服务器返回：\n{err}")
            return
        if ok:
            self._notify("已还原到手机")
            self._refresh_trash_dialog()
            self.refresh_active_device()
        else:
            QMessageBox.warning(self, "还原失败", "找不到这份备份，可能已被清理。")

    def _delete_trash_entry(self, trash_id: str):
        try:
            self.engine.delete_trash(trash_id)
        except Exception as exc:
            debug_log(f"删除回收站备份失败: {exc!r}")
        self._refresh_trash_dialog()

    def _clear_trash(self):
        for entry in self._trash_dialog_entries():
            try:
                self.engine.delete_trash(entry.get("trash_id"))
            except Exception as exc:
                debug_log(f"清空回收站失败: {exc!r}")
        self._refresh_trash_dialog()

    # ------------------------------------------------------------------
    # Local queue
    # ------------------------------------------------------------------
    def add_local_files(self):
        # QFileDialog — native, parented, multi-select. This replaces
        # v1's ctypes OPENFILENAMEW (hwndOwner=None, dialog could open
        # behind the main window and look unresponsive).
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择要发送到设备的文件", self._last_dir,
            "所有文件 (*.*);;图片 (*.jpg *.jpeg *.png *.webp);;"
            "视频 (*.mp4 *.mkv *.mov *.avi);;文档 (*.txt *.pdf *.doc *.docx)")
        if files:
            self._last_dir = str(Path(files[0]).parent)
            self.add_files_to_queue([Path(f) for f in files])

    def add_local_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "选择要发送的文件夹", self._last_dir)
        if not folder:
            return
        self._last_dir = folder
        threading.Thread(target=self._expand_folder, args=(Path(folder),),
                         daemon=True).start()

    def add_files_to_queue(self, paths: List[Path]):
        self.add_file_entries([(p, p.name) for p in paths])

    def add_file_entries(self, entries: List[Tuple[Path, str]]):
        """entries: (local path, remote relative path)."""
        existing = {normalise_path_key(item.path) for item in self.local_files}
        added = skipped = failed = 0
        for path, rel in entries:
            key = normalise_path_key(str(path))
            if key in existing:
                skipped += 1
                continue
            try:
                size = path.stat().st_size
            except Exception as exc:
                debug_log(f"无法获取文件大小: {path} {exc}")
                failed += 1
                continue
            item = LocalFileItem(id=uuid.uuid4().hex, path=str(path),
                                 size=size, checked=True)
            _set_rel(item, rel)
            self.local_files.append(item)
            existing.add(key)
            self._insert_queue_row(item)
            added += 1
        if added:
            self._notify(f"已添加 {added} 个文件到待发送队列")
        elif skipped or failed:
            self._notify(
                f"没有新文件加入（已在队列中 {skipped} 个，无法读取 {failed} 个）", 5000)
        self._update_summary()
        self._update_empty_states()
        if added:
            self._queue_changed()

    # ------------------------------------------------------------------
    # Queue persistence (v5 M2) — restore pending + paused tasks at
    # startup; the debounced _save_config_now() persists them.
    #
    # v6 U1: the rows are built from the ENGINE's restored tasks, not
    # from fresh uuids. A row's id IS the task's local_file_id and its
    # task_ids are the restored task ids, so "继续" resumes the real
    # task, "移除" cancels it, and a finished task updates the row —
    # the v5 orphan-row chain (restore → row appears → resume does
    # nothing → restart resurrects it) is gone. Only entries the
    # engine did not restore (e.g. a queue.json the loader rejected)
    # fall back to the raw dict — and even then the row reuses
    # raw["local_file_id"] / raw["task_id"], never a fresh uuid.
    # ------------------------------------------------------------------
    def _restore_queue_from_disk(self):
        """Call the engine's loader (contract), then rebuild the
        visible queue rows from the restored engine tasks."""
        restored = missing = 0
        try:
            result = self.engine.load_queue_from_disk()
        except Exception as exc:
            debug_log(f"队列恢复失败: {exc!r}")
            self._notify(f"队列恢复失败：{exc}")
            return
        if isinstance(result, tuple) and len(result) == 2:
            try:
                restored, missing = int(result[0]), int(result[1])
            except (TypeError, ValueError):
                restored = missing = 0
        added = 0
        # 1) Rows from the engine's restored tasks (uploads only — a
        # download task has no local queue row; it re-runs in the
        # background and reports via the task callbacks).
        tasks_by_file: Dict[str, list] = {}
        for task in list(self.engine.tasks.values()):
            if task.direction != "upload":
                continue
            key = task.local_file_id or f"path:{task.local_path}"
            tasks_by_file.setdefault(key, []).append(task)
        existing = {normalise_path_key(item.path) for item in self.local_files}
        for key, tasks in tasks_by_file.items():
            first = tasks[0]
            if normalise_path_key(first.local_path) in existing:
                continue
            item = self._local_item_from_engine_tasks(tasks)
            if item is None:
                continue
            existing.add(normalise_path_key(item.path))
            self.local_files.append(item)
            self._insert_queue_row(item)
            added += 1
        # 2) Dict fallback: entries the engine did not restore. The
        # row still reuses the saved ids — never a fresh uuid.
        raw_items = self._read_queue_file()
        restored_ids = {t.task_id for t in self.engine.tasks.values()}
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            if raw.get("task_id") in restored_ids:
                continue  # already covered by (1)
            item = self._local_item_from_restored(raw)
            if item is None:
                continue
            if normalise_path_key(item.path) in existing:
                # Same file restored for a second device: merge the
                # task id into the existing row instead of dropping it.
                target = next(
                    (x for x in self.local_files
                     if normalise_path_key(x.path)
                     == normalise_path_key(item.path)), None)
                if target is not None:
                    for tid in item.task_ids:
                        if tid not in target.task_ids:
                            target.task_ids.append(tid)
                continue
            existing.add(normalise_path_key(item.path))
            self.local_files.append(item)
            self._insert_queue_row(item)
            added += 1
        if added or missing:
            gone = sum(1 for x in self.local_files
                       if x.status == "attention"
                       and x.error == "本地文件已不存在")
            note = f"已恢复队列 {added} 项" if added else "队列恢复完成"
            if gone:
                note += f"，其中 {gone} 项本地文件已不存在，已标为待注意"
            self._notify(note, 6000)
        # v8 C-S1: restored paused tasks were paused before this
        # session — the queue file's mtime is the best-known (and
        # conservative) pause time, so the expiry marker can still
        # fire for a task that has been paused for days.
        try:
            qpath = self.data_dir / "queue.json"
            qmtime = qpath.stat().st_mtime if qpath.exists() else time.time()
        except Exception:
            qmtime = time.time()
        for item in self.local_files:
            if item.status != "paused":
                continue
            for task in self._item_engine_tasks(item):
                if task.paused:
                    self._paused_since.setdefault(task.task_id, qmtime)
        self._update_summary()
        self._update_empty_states()

    def _local_item_from_engine_tasks(self, tasks) -> Optional[LocalFileItem]:
        """One row for a group of restored engine tasks that share a
        local file (one per device). The row id is the saved
        local_file_id; task_ids are the real restored task ids."""
        first = tasks[0]
        local = Path(first.local_path)
        item_id = first.local_file_id or uuid.uuid4().hex
        if local.exists():
            try:
                size = int(first.size or local.stat().st_size)
            except (TypeError, ValueError, OSError):
                size = 0
            if any(t.status == "已暂停" or t.paused for t in tasks):
                status = "paused"
            elif any(t.status == "attention" for t in tasks):
                status = "attention"
            else:
                status = "pending"
            item = LocalFileItem(id=item_id, path=first.local_path, size=size,
                                 checked=False, status=status,
                                 transferred=max(
                                     (int(t.transferred or 0) for t in tasks),
                                     default=0))
        else:
            # The engine already marked these tasks "attention" with
            # error "本地文件已不存在" — mirror that on the row.
            item = LocalFileItem(id=item_id, path=first.local_path,
                                 size=int(first.size or 0),
                                 checked=False, status="attention",
                                 error="本地文件已不存在",
                                 transferred=0)
        item.task_ids = [t.task_id for t in tasks]
        for task in tasks:
            if task.error:
                item.error = task.error
                break
        item.device_results = {t.device_id: t.status for t in tasks}
        # task.remote_path is REMOTE_ROOT + rel — strip the root back
        # off so the row shows the relative path (subfolders included).
        rel = first.remote_path or ""
        if rel.startswith(REMOTE_ROOT):
            rel = rel[len(REMOTE_ROOT):].strip("/")
        _set_rel(item, rel or local.name)
        return item

    def _read_queue_file(self) -> list:
        """Read data_dir/queue.json in the v5 contract shape.
        Returns [] when the file is absent or unreadable."""
        import json
        path = self.data_dir / "queue.json"
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            debug_log(f"读取队列文件失败: {exc!r}")
            return []
        if isinstance(data, dict):
            for key in ("tasks", "queue", "items"):
                if isinstance(data.get(key), list):
                    return data[key]
            return []
        return data if isinstance(data, list) else []

    def _local_item_from_restored(self, raw) -> Optional[LocalFileItem]:
        """One queue.json entry (or a restored LocalFileItem) ->
        a LocalFileItem row, or None when the entry is unusable.
        The row reuses the saved local_file_id / task_id — never a
        fresh uuid (v6 U1)."""
        if isinstance(raw, LocalFileItem):
            return raw
        if not isinstance(raw, dict):
            return None
        # v7 D-P2-8: the dict fallback only accepts real upload
        # records — direction == "upload" with a local path AND a
        # task id. A download record (or a half-written dict) must
        # never become a queue row: downloads have no local file to
        # send, and a row without a task id is a dead row that can
        # neither resume nor be removed.
        if raw.get("direction") != "upload":
            return None
        if not raw.get("task_id"):
            return None
        path = raw.get("local_path") or raw.get("path") or ""
        if not path:
            return None
        path = str(path)
        rel = raw.get("remote_rel_path") or raw.get("rel_path") or ""
        item_id = str(raw.get("local_file_id") or raw.get("task_id")
                      or uuid.uuid4().hex)
        task_ids = [str(raw["task_id"])] if raw.get("task_id") else []
        transferred = 0
        try:
            transferred = max(0, int(raw.get("transferred", 0) or 0))
        except (TypeError, ValueError):
            transferred = 0
        local = Path(path)
        if local.exists():
            try:
                size = int(raw.get("size") or local.stat().st_size)
            except (TypeError, ValueError, OSError):
                size = 0
            # A local file whose size/mtime changed since the save
            # cannot resume from the old offset: restart from zero.
            try:
                mtime = raw.get("mtime")
                if mtime is not None and abs(
                        float(mtime) - local.stat().st_mtime) > 1.0:
                    transferred = 0
                elif size and int(raw.get("size") or 0) \
                        and int(raw.get("size")) != local.stat().st_size:
                    transferred = 0
            except (TypeError, ValueError, OSError):
                pass
            status = "paused" if raw.get("paused") \
                or raw.get("status") == "paused" else "pending"
            item = LocalFileItem(id=item_id, path=path, size=size,
                                 checked=False, status=status,
                                 transferred=transferred)
        else:
            # v5 M2: missing local file — "待注意", never a crash.
            try:
                size = int(raw.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            item = LocalFileItem(id=item_id, path=path, size=size,
                                 checked=False, status="attention",
                                 error="本地文件已不存在",
                                 transferred=0)
        item.task_ids = task_ids
        _set_rel(item, str(rel) if rel else local.name)
        return item

    def _insert_queue_row(self, item: LocalFileItem):
        with self._signals_blocked(self.queue_table):
            row = self.queue_table.rowCount()
            self.queue_table.insertRow(row)
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled
                           | Qt.ItemIsSelectable)
            check.setCheckState(Qt.Checked if item.checked else Qt.Unchecked)
            self.queue_table.setItem(row, 0, check)
            name_item = QTableWidgetItem(_rel_display(item))
            name_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            name_item.setToolTip(item.path)
            name_item.setData(Qt.UserRole, item.id)
            name_item.setIcon(self._file_icon(
                _rel_display(item), False, item.path))
            self.queue_table.setItem(row, 1, name_item)
            size_item = QTableWidgetItem(format_size(item.size))
            size_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            size_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.queue_table.setItem(row, 2, size_item)
            for col in (3, 4, 5):
                cell = QTableWidgetItem("")
                cell.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.queue_table.setItem(row, col, cell)
            self._refresh_queue_row(item)

    def _rebuild_queue_table(self):
        with self._signals_blocked(self.queue_table):
            self.queue_table.setRowCount(0)
            for item in self.local_files:
                self._insert_queue_row(item)
        self._apply_queue_filter()

    def _queue_row_for_id(self, item_id: str) -> Optional[int]:
        for row in range(self.queue_table.rowCount()):
            name_item = self.queue_table.item(row, 1)
            if name_item and name_item.data(Qt.UserRole) == item_id:
                return row
        return None

    def _refresh_queue_row(self, item: LocalFileItem):
        """Update ONE row in place — never rebuild the table for a
        progress tick (v1 rebuilt the whole table every 120 ms)."""
        row = self._queue_row_for_id(item.id)
        if row is None:
            return
        with self._signals_blocked(self.queue_table):
            name_item = self.queue_table.item(row, 1)
            if name_item:
                name_item.setText(_rel_display(item))
                name_item.setToolTip(item.path)
            status_item = self.queue_table.item(row, 3)
            if status_item:
                # v5 M2: a restored queue item whose local file is
                # gone is "待注意", not the generic "待确认".
                if item.status == "attention" \
                        and item.error == "本地文件已不存在":
                    status_text = "待注意"
                else:
                    status_text = STATUS_TEXT.get(item.status, item.status)
                # v7 B-M6: a skipped row shows why — "已跳过（已是最新）"
                # instead of a bare "已跳过".
                if item.status == "skipped":
                    reason = getattr(item, "skip_reason", "") or ""
                    if reason:
                        status_text += f"（{reason}）"
                # v8 C-S1: a paused row whose server temp is about to
                # expire says so in the status cell.
                if item.status == "paused" and self._paused_temp_expiring(item):
                    status_text += " · 断点将失效"
                # v5 S1: a size-verified transfer shows "已校验".
                if item.status == "done" and item.id in self._verified_items:
                    status_text += " · 已校验"
                status_item.setText(status_text)
            progress_item = self.queue_table.item(row, 4)
            if progress_item:
                # v6 S6: live speed next to the percent while a task
                # is running (speeds arrive via _on_task_progress).
                speed_text = ""
                for tid in item.task_ids:
                    speed = self._task_speeds.get(tid)
                    if speed:
                        speed_text = f" · {format_speed(speed)}"
                        break
                if item.status == "uploading" and item.size > 0:
                    progress_item.setText(
                        f"{format_percent(item.transferred, item.size):.0f}%"
                        f"{speed_text}")
                elif item.status == "paused":
                    # v4: keep the resume offset visible next to the
                    # "已暂停" status: "12.5 MB/100 MB".
                    progress_item.setText(
                        f"{format_size(item.transferred)}/{format_size(item.size)}")
                elif item.status == "done":
                    progress_item.setText("100%")
                else:
                    progress_item.setText("")
            error_item = self.queue_table.item(row, 5)
            if error_item:
                # Short cell text, FULL text in the tooltip (v1 clipped it
                # with no way to see the rest). v5 S6: a classified
                # failure also shows its category + what to do next.
                error_item.setText(
                    display_error(compact_error(Exception(item.error))
                                  if item.error else "", item.error)
                    if item.error else "")
                if item.error:
                    category, hint = self._classify(item.error)
                    if category and hint:
                        error_item.setToolTip(f"【{category}】{hint}\n{item.error}")
                    elif category:
                        error_item.setToolTip(f"【{category}】\n{item.error}")
                    else:
                        error_item.setToolTip(item.error)
                else:
                    error_item.setToolTip("")
            check_item = self.queue_table.item(row, 0)
            if check_item:
                check_item.setCheckState(
                    Qt.Checked if item.checked else Qt.Unchecked)
            self._paint_row_checked(self.queue_table, row, item.checked)

    def _on_queue_filter_changed(self):
        self._queue_filter_status = self.queue_status_combo.currentData()
        self._apply_queue_filter()

    def _apply_queue_filter(self):
        # v6 S5: name text + status filter combine; a hidden row is
        # hidden by either.
        query = self.queue_search_entry.text().strip().lower()
        wanted = self._queue_filter_status
        for row in range(self.queue_table.rowCount()):
            name_item = self.queue_table.item(row, 1)
            name = name_item.text().lower() if name_item else ""
            item = self._find_local(
                name_item.data(Qt.UserRole)) if name_item else None
            hidden = bool(query and query not in name)
            if not hidden and wanted and item is not None:
                hidden = item.status != wanted
            self.queue_table.setRowHidden(row, hidden)

    def _on_queue_checked(self, item: QTableWidgetItem):
        if item.column() != 0:
            return
        row = item.row()
        name_item = self.queue_table.item(row, 1)
        if not name_item:
            return
        target = self._find_local(name_item.data(Qt.UserRole))
        if target:
            target.checked = item.checkState() == Qt.Checked
            self._paint_row_checked(self.queue_table, row, target.checked)
            self._update_summary()

    def _on_queue_cell_clicked(self, row: int, col: int):
        if col == 0:
            return  # Qt already toggled the checkbox
        check = self.queue_table.item(row, 0)
        if check is not None and check.flags() & Qt.ItemIsUserCheckable:
            check.setCheckState(
                Qt.Unchecked if check.checkState() == Qt.Checked else Qt.Checked)

    def _on_queue_header_clicked(self, col: int):
        if col != 0:
            return
        visible = [r for r in range(self.queue_table.rowCount())
                   if not self.queue_table.isRowHidden(r)]
        all_checked = visible and all(
            self.queue_table.item(r, 0) is not None
            and self.queue_table.item(r, 0).checkState() == Qt.Checked
            for r in visible)
        self._set_all_visible_checked(self.queue_table, not all_checked)

    def set_all_queue_checked(self, value: bool):
        self._set_all_visible_checked(self.queue_table, value)

    def _on_queue_double_clicked(self, row: int, col: int):
        name_item = self.queue_table.item(row, 1)
        if not name_item:
            return
        item = self._find_local(name_item.data(Qt.UserRole))
        if not item:
            return
        # Two cellClicked events already fired (net-zero toggle); do
        # NOT toggle again here.
        if col == 5 and item.error:
            category, hint = self._classify(item.error)
            full = item.error
            if category and hint:
                full = f"【{category}】{hint}\n\n{item.error}"
            elif category:
                full = f"【{category}】\n\n{item.error}"
            show_error_details(self, "传输错误详情",
                               compact_error(Exception(item.error)), full)
        else:
            # v6 P2: double-clicking a row whose local file is gone
            # used to open the folder silently (or fail silently) —
            # say so instead.
            path = Path(item.path)
            if not path.exists():
                QMessageBox.information(
                    self, "文件不存在",
                    f"本地文件已不存在：\n{item.path}\n\n请从队列中移除，或重新添加。")
                return
            self._open_in_explorer(path.parent)

    def _queue_context_menu(self, pos):
        item = self.queue_table.itemAt(pos)
        if not item:
            return
        name_item = self.queue_table.item(item.row(), 1)
        if not name_item:
            return
        item_id = name_item.data(Qt.UserRole)
        menu = self._build_queue_context_menu(item_id)
        if menu is not None:
            menu.exec(self.queue_table.mapToGlobal(pos))

    def _build_queue_context_menu(self, item_id: str) -> Optional[QMenu]:
        """Build the queue row's context menu without showing it.
        Split out of _queue_context_menu so tests can inspect and
        trigger its actions (a modal QMenu.exec cannot be driven
        offscreen — and its C++ loop cannot be mocked away)."""
        target = self._find_local(item_id)
        menu = QMenu(self)
        # v4 pause / resume: only the action that makes sense for
        # this item's tasks.
        if target is not None:
            tasks = self._item_engine_tasks(target)
            if any(t.paused for t in tasks):
                menu.addAction("继续", lambda: self._resume_local_file(item_id))
            elif any(t.status in ("等待", "传输中", "重试中") for t in tasks):
                menu.addAction("暂停", lambda: self._pause_local_file(item_id))
            # v8 B-M1: retarget a failed/paused task to another
            # checked device — a phone that died mid-queue no longer
            # forces the user to delete and re-add the file.
            failed_tasks = [t for t in tasks
                            if t.status in ("失败", "已暂停")]
            if failed_tasks:
                submenu = menu.addMenu("换一台设备重试")
                added = False
                for task in failed_tasks:
                    for dev in self.selected_devices():
                        if dev.id == task.device_id:
                            continue
                        submenu.addAction(
                            f"从 {task.device_name} 改投 {dev.display_name}",
                            lambda t=task, d=dev:
                                self._retarget_task(t, d))
                        added = True
                if not added:
                    action = submenu.addAction("没有其他已勾选设备")
                    action.setEnabled(False)
        # v7 B-M7: move the row in the queue (execution order =
        # queue order). Only when the core supports move_task, and
        # only the directions that make sense at this position.
        if target is not None and callable(
                getattr(self.engine, "move_task", None)):
            try:
                idx = self.local_files.index(target)
            except ValueError:
                idx = -1
            if idx > 0:
                menu.addAction("上移",
                               lambda: self._move_queue_item(item_id, "up"))
                menu.addAction("移到顶部",
                               lambda: self._move_queue_item(item_id, "top"))
            if 0 <= idx < len(self.local_files) - 1:
                menu.addAction("下移",
                               lambda: self._move_queue_item(item_id, "down"))
            if idx >= 0:
                menu.addSeparator()
        menu.addAction("移除", lambda: self.remove_specific_local_file(item_id))
        menu.addAction("打开文件位置",
                       lambda: self._open_in_explorer(
                           Path(next(x.path for x in self.local_files if x.id == item_id)).parent))
        if target is not None:
            # v6 P2: a row whose local file is gone has no retry —
            # offer to re-add the file instead.
            if target.status == "attention" \
                    and target.error == "本地文件已不存在":
                menu.addAction("重新添加文件…",
                               lambda: self._readd_local_file(item_id))
            elif target.status == "done":
                menu.addAction("重新发送", lambda: self.retry_specific_local_file(item_id))
            else:
                menu.addAction("重试失败项", lambda: self.retry_specific_local_file(item_id))
            # v6 M7: per-task conflict-policy override ("" = follow
            # the global policy). Applied to this row's live tasks
            # and remembered on the row for the next enqueue.
            # (The field lives on TransferTask; the row keeps a copy
            # as a plain attribute so a re-send can re-apply it.)
            policy_menu = menu.addMenu("冲突策略")
            current = getattr(target, "conflict_policy_override", "") or ""
            for label, value in [("跟随全局", ""), ("重命名", "rename"),
                                 ("覆盖", "overwrite"), ("跳过", "skip"),
                                 # v7 B-M6: only overwrite when the
                                 # local file is newer.
                                 ("仅更新较新", "newer")]:
                action = policy_menu.addAction(label)
                action.setCheckable(True)
                action.setChecked(current == value)
                action.triggered.connect(
                    lambda _checked=False, v=value:
                        self._set_item_conflict_policy(item_id, v))
        menu.addAction("选择所有失败项", self.select_all_failed_local_files)
        return menu

    def _set_item_conflict_policy(self, item_id: str, policy: str):
        """v6 M7: apply a per-task conflict policy override."""
        item = self._find_local(item_id)
        if not item:
            return
        # v6 M7: apply the override to this row's live tasks, and
        # keep it on the row so the next Send re-applies it to the
        # fresh tasks (see upload_from_queue).
        # v7 B-M6: "newer" is only real from core v7 on — an older
        # core returns False for it. Never record an override the
        # engine cannot honour: the row would display "· 仅更新较新"
        # while the transfer silently used the global policy.
        if policy == "newer" and not self._core_supports_newer_policy():
            self._notify("核心暂不支持“仅更新较新”，已保持原策略")
            return
        ok = False
        for tid in item.task_ids:
            try:
                ok = bool(self.engine.set_task_conflict_policy(tid, policy)) or ok
            except Exception as exc:
                debug_log(f"设置任务冲突策略失败: {exc!r}")
        item.conflict_policy_override = policy
        self._refresh_queue_row(item)
        label = {"": "跟随全局", "rename": "重命名",
                 "overwrite": "覆盖", "skip": "跳过",
                 "newer": "仅更新较新"}.get(policy, policy)
        self._notify(f"“{Path(item.path).name}”冲突策略：{label}")

    def _core_supports_newer_policy(self) -> bool:
        """True when the engine accepts the "newer" conflict policy
        (core v7). Probed through the engine's own validator — no
        state is changed, and an older core answers False."""
        validate = getattr(self.engine, "_validate_policy", None)
        if callable(validate):
            try:
                return validate("newer") == "newer"
            except Exception:
                return False
        return False

    def _move_queue_item(self, item_id: str, direction: str):
        """v7 B-M7: move a queue row up / down / to the top. The
        engine moves its live tasks (only not-yet-started tasks can
        move — a running task refuses); the row moves in
        self.local_files, which IS the execution order at send time.
        A row with no engine tasks yet (never sent) just reorders
        in the UI."""
        item = self._find_local(item_id)
        if item is None:
            return
        move_task = getattr(self.engine, "move_task", None)
        if not callable(move_task):
            self._notify("核心暂不支持队列排序")
            return
        tasks = self._item_engine_tasks(item)
        if any(t.status in ("传输中", "重试中") for t in tasks):
            self._notify("正在传输的任务不能移动")
            return
        moved = False
        for task in tasks:
            try:
                if move_task(task.task_id, direction):
                    moved = True
            except Exception as exc:
                debug_log(f"移动队列任务失败: {exc!r}")
        if tasks and not moved:
            self._notify("该任务无法移动（可能已开始传输）")
            return
        idx = self.local_files.index(item)
        if direction == "up" and idx > 0:
            self.local_files[idx - 1], self.local_files[idx] = \
                self.local_files[idx], self.local_files[idx - 1]
        elif direction == "down" and idx < len(self.local_files) - 1:
            self.local_files[idx + 1], self.local_files[idx] = \
                self.local_files[idx], self.local_files[idx + 1]
        elif direction == "top" and idx > 0:
            self.local_files.pop(idx)
            self.local_files.insert(0, item)
        else:
            return
        self._rebuild_queue_table()
        self._queue_changed()

    def _retarget_task(self, task: TransferTask, new_device: Device) -> bool:
        """v8 B-M1: move a failed/paused task to another device.
        Uses the core's retarget_task() when it has landed; otherwise
        a UI-side fallback (re-enqueue the same file on the new
        device, mark the old task "已转移"). Either way the old task
        never runs again and the new one restarts the transfer with
        the row's conflict-policy override re-applied."""
        retarget = getattr(self.engine, "retarget_task", None)
        if callable(retarget):
            before = set(self.engine.tasks)
            try:
                ok = bool(retarget(task.task_id, new_device.id))
            except Exception as exc:
                debug_log(f"换设备重试失败: {exc!r}")
                self._notify(f"换设备重试失败：{compact_error(exc)}")
                return False
            if ok:
                # The core moved the task, but the queue row still
                # points at the retired task id — re-point it at the
                # new task (found by diffing the task table) so the
                # row keeps working (pause / remove / status).
                item = self._find_local(task.local_file_id) \
                    if task.local_file_id else None
                if item is not None:
                    new_ids = [tid for tid in self.engine.tasks
                               if tid not in before]
                    if new_ids:
                        item.task_ids = [
                            t if t != task.task_id else new_ids[0]
                            for t in item.task_ids]
                        item.device_results[task.device_id] = "已转移"
                        item.device_results[new_device.id] = "上传中"
                        item.status = "pending"
                        self._refresh_queue_row(item)
                        try:
                            self.engine.save_queue_to_disk()
                        except Exception as exc:
                            debug_log(f"改投后队列落盘失败: {exc!r}")
                self._notify(f"已改投 {new_device.display_name}，正在重试")
                self._update_summary()
            else:
                self._notify("该任务现在不能换设备重试（可能已在传输中）")
            return ok
        # Fallback (core without retarget_task): rebuild the task on
        # the new device. Queue rows are uploads only, so the
        # direction is always "upload" here.
        if task.status not in ("失败", "已暂停"):
            self._notify("该任务现在不能换设备重试（可能已在传输中）")
            return False
        item = self._find_local(task.local_file_id) if task.local_file_id else None
        new_task = TransferTask(
            task_id=uuid.uuid4().hex, direction=task.direction,
            device_id=new_device.id,
            device_name=new_device.display_name,
            local_path=task.local_path, remote_path=task.remote_path,
            size=task.size, local_file_id=task.local_file_id,
            is_dir=task.is_dir, local_mtime=task.local_mtime,
            conflict_policy_override=getattr(
                task, "conflict_policy_override", "") or "")
        try:
            if not self.engine.enqueue(new_task):
                self._notify(f"{new_device.display_name} 上已有相同任务")
                return False
        except Exception as exc:
            debug_log(f"换设备重试失败: {exc!r}")
            self._notify(f"换设备重试失败：{compact_error(exc)}")
            return False
        task.status = "已转移"
        task.paused = False
        if item is not None:
            item.task_ids = [t if t != task.task_id else new_task.task_id
                             for t in item.task_ids]
            item.device_results[task.device_id] = "已转移"
            item.device_results[new_device.id] = "上传中"
            item.status = "pending"
            self._refresh_queue_row(item)
        try:
            self.engine.save_queue_to_disk()
        except Exception as exc:
            debug_log(f"改投后队列落盘失败: {exc!r}")
        self._notify(f"已改投 {new_device.display_name}，正在重试")
        self._update_summary()
        return True

    def _on_queue_rows_moved(self, parent, start, end, destination, row):
        """v8 C-S4: a drag moved queue rows in the view — make the
        model match (self.local_files order IS the execution order
        at send time), then sync the engine's per-device queues to
        the same order via move_task. Only the view order is trusted
        here; the drag source/destination math is Qt's, not ours."""
        new_order = []
        for r in range(self.queue_table.rowCount()):
            name_item = self.queue_table.item(r, 1)
            if name_item is None:
                continue
            item = self._find_local(name_item.data(Qt.UserRole))
            if item is not None:
                new_order.append(item)
        if len(new_order) != len(self.local_files):
            # A row vanished mid-drag — rebuild the table from the
            # model instead of trusting the view.
            self._rebuild_queue_table()
            return
        self.local_files = new_order
        self._sync_engine_order_from_view()
        self._queue_changed()

    def _sync_engine_order_from_view(self):
        """Push the view order into the engine's per-device queues.
        Only waiting tasks can move (same rule as the menu moves);
        a task already running stays where it is. Bounded bubble
        loop: each move_task call pulls one task one step toward its
        place, so the loop always terminates."""
        move_task = getattr(self.engine, "move_task", None)
        if not callable(move_task):
            return
        try:
            queues = getattr(self.engine, "device_queues", None) or {}
        except Exception:
            return
        for device_id, queue in list(queues.items()):
            try:
                with queue.mutex:
                    current = list(queue.queue)
            except Exception:
                continue
            if len(current) < 2:
                continue
            # Desired order: tasks sorted by their row's position in
            # the view; tasks whose row is gone keep their place.
            pos = {}
            for idx, item in enumerate(self.local_files):
                for tid in item.task_ids:
                    pos[tid] = idx
            desired = sorted(current,
                             key=lambda t: pos.get(t.task_id, 1 << 30))
            for _ in range(len(current) * len(current) + 1):
                if [t.task_id for t in current] == \
                        [t.task_id for t in desired]:
                    break
                moved = False
                for i, task in enumerate(current):
                    if task.task_id != desired[i].task_id:
                        try:
                            if move_task(desired[i].task_id, "up"):
                                moved = True
                        except Exception as exc:
                            debug_log(f"拖拽排序同步失败: {exc!r}")
                        break
                if not moved:
                    break
                try:
                    with queue.mutex:
                        current = list(queue.queue)
                except Exception:
                    break
        try:
            self.engine.save_queue_to_disk()
        except Exception as exc:
            debug_log(f"拖拽排序后队列落盘失败: {exc!r}")

    def _move_current_queue_row(self, direction: str):
        """v7 B-M7: Ctrl+↑/↓/Home on the queue table (see
        eventFilter)."""
        row = self.queue_table.currentRow()
        if row < 0:
            return
        name_item = self.queue_table.item(row, 1)
        if name_item is None:
            return
        item_id = name_item.data(Qt.UserRole)
        if item_id:
            self._move_queue_item(item_id, direction)

    def _readd_local_file(self, item_id: str):
        """v6 P2: replace a missing local file by picking it again —
        the row keeps its id (and its restored tasks, if any)."""
        item = self._find_local(item_id)
        if not item:
            return
        files, _ = QFileDialog.getOpenFileNames(
            self, "重新选择文件", self._last_dir, "所有文件 (*.*)")
        if not files:
            return
        path = Path(files[0])
        try:
            size = path.stat().st_size
        except OSError as exc:
            QMessageBox.warning(self, "无法读取文件", str(exc))
            return
        item.path = str(path)
        item.size = size
        item.status = "pending"
        item.error = ""
        item.transferred = 0
        item.task_ids = []
        item.device_results = {}
        _set_rel(item, path.name)
        self._refresh_queue_row(item)
        self._update_summary()
        self._notify(f"已重新添加：{path.name}")
        self._queue_changed()

    # ------------------------------------------------------------------
    # Pause / resume (v4) — the engine keeps the same task object and
    # task.transferred as the resume offset; the UI only flips the
    # row to "paused" / back to "pending" (progress callbacks flip it
    # to "uploading" again once bytes flow).
    # ------------------------------------------------------------------
    def _item_engine_tasks(self, item: LocalFileItem) -> List[TransferTask]:
        tasks = []
        for task_id in item.task_ids:
            task = self.engine.tasks.get(task_id)
            if task is not None:
                tasks.append(task)
        return tasks

    def _paused_temp_expiring(self, item: LocalFileItem) -> bool:
        """v8 C-S1: True when a paused item's server temp is within
        one day of expiry (temp_max_age_days from config, default 7).
        Pause time is tracked per session; restored tasks use the
        queue file's mtime (see _restore_queue_from_disk). Unknown
        pause times never warn — no false positives."""
        tasks = [t for t in self._item_engine_tasks(item) if t.paused]
        if not tasks:
            return False
        try:
            max_age = max(1, int(self.config_manager.temp_max_age_days or 7))
        except (TypeError, ValueError):
            max_age = 7
        now = time.time()
        for task in tasks:
            since = self._paused_since.get(task.task_id)
            if since is None:
                continue
            if now - since > (max_age - 1) * 86400.0:
                return True
        return False

    def _pause_local_file(self, item_id: str):
        item = self._find_local(item_id)
        if not item:
            return
        paused = 0
        for task in self._item_engine_tasks(item):
            try:
                if self.engine.pause_task(task.task_id):
                    paused += 1
            except Exception as exc:
                debug_log(f"暂停任务失败: {exc!r}")
        if paused:
            # v8 C-S1: remember when each task paused, for the temp
            # expiry marker.
            now = time.time()
            for task in self._item_engine_tasks(item):
                if task.paused:
                    self._paused_since.setdefault(task.task_id, now)
            # A queued task gets no engine callback (the worker just
            # skips it), so the row is flipped here; a running task
            # also reports back via _on_task_finished.
            item.status = "paused"
            self._refresh_queue_row(item)
            self._update_summary()
            self._notify(f"已暂停 {paused} 个任务")
        else:
            # v7 D-P2-2: a failed pause is not silent — say why.
            # No engine tasks at all: the task is gone (pruned or
            # never sent); tasks exist but none paused: they are
            # already pausing / paused.
            if not self._item_engine_tasks(item):
                self._notify("任务已不存在")
            else:
                self._notify("正在暂停中，请稍候")

    def _resume_local_file(self, item_id: str):
        item = self._find_local(item_id)
        if not item:
            return
        # v8 C-S1: a temp about to expire means the resume restarts
        # from zero — say so before the user commits to it.
        if self._paused_temp_expiring(item):
            if QMessageBox.question(
                    self, "断点将失效",
                    "该任务的断点（服务器临时文件）即将过期，继续将从零开始重新传输。\n仍要继续吗？",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No) != QMessageBox.Yes:
                return
        resumed = 0
        for task in self._item_engine_tasks(item):
            if not task.paused:
                continue
            try:
                if self.engine.resume_task(task.task_id):
                    resumed += 1
            except Exception as exc:
                debug_log(f"继续任务失败: {exc!r}")
        if resumed:
            item.status = "pending"
            self._refresh_queue_row(item)
            self._update_summary()
            self._notify(f"已继续 {resumed} 个任务")
        else:
            # v7 D-P2-2: a failed resume is not silent (Tk wording).
            # The pause may still be aborting the transfer in the
            # worker thread (task.paused but not yet "已暂停"); the
            # engine only accepts a resume once the abort lands.
            tasks = self._item_engine_tasks(item)
            if not tasks:
                self._notify("任务已不存在")
            elif any(t.paused for t in tasks):
                self._notify("任务正在暂停，稍等片刻再点“继续”。")
            else:
                self._notify("没有可继续的已暂停任务")

    def _pause_all_tasks(self):
        try:
            count = self.engine.pause_all()
        except Exception as exc:
            debug_log(f"全部暂停失败: {exc!r}")
            return
        if not isinstance(count, int):
            count = 1 if count else 0
        for item in self.local_files:
            if any(t.paused for t in self._item_engine_tasks(item)):
                item.status = "paused"
                self._refresh_queue_row(item)
        self._update_summary()
        self._notify(f"已暂停 {count} 个任务" if count else "没有可暂停的任务")

    def _resume_all_tasks(self):
        try:
            count = self.engine.resume_all()
        except Exception as exc:
            debug_log(f"全部继续失败: {exc!r}")
            return
        if not isinstance(count, int):
            count = 1 if count else 0
        for item in self.local_files:
            if item.status == "paused":
                item.status = "pending"
                self._refresh_queue_row(item)
        self._update_summary()
        self._notify(f"已继续 {count} 个任务" if count else "没有已暂停的任务")

    def _find_local(self, item_id: str) -> Optional[LocalFileItem]:
        return next((x for x in self.local_files if x.id == item_id), None)

    def _remove_engine_tasks(self, item: LocalFileItem):
        """v7 A-9/R9: drop a row's engine tasks so a deleted row can
        never resurrect on the next restart. A live task is cancelled
        first (remove_task refuses live tasks); a paused task is
        dropped outright, which also deletes its server temp."""
        for task_id in list(item.task_ids):
            task = self.engine.tasks.get(task_id)
            if task is None:
                continue
            try:
                if task.status in ("等待", "传输中", "重试中"):
                    self.engine.cancel_task(task_id)
                self.engine.remove_task(task_id)
            except Exception as exc:
                debug_log(f"移除引擎任务失败 {task_id}: {exc!r}")

    def remove_specific_local_file(self, item_id: str):
        item = self._find_local(item_id)
        if not item:
            return
        if item.status == "uploading":
            if QMessageBox.question(self, "取消并移除",
                                    "该文件正在上传。是否取消当前传输并移除队列项？") != QMessageBox.Yes:
                return
        self._remove_engine_tasks(item)
        self.local_files = [x for x in self.local_files if x.id != item_id]
        self._verified_items.discard(item_id)
        self._rebuild_queue_table()
        self._update_summary()
        self._update_empty_states()
        self._queue_changed()

    def remove_selected_local_files(self):
        items = [x for x in self.local_files if x.checked]
        if not items:
            self._notify("没有勾选要移除的队列项")
            return
        uploading = [x for x in items if x.status == "uploading"]
        # v6 P2: one confirm, not two — the single dialog names the
        # uploading ones (removing them cancels their transfers).
        text = f"确定移除已勾选的 {len(items)} 个队列项吗？"
        if uploading:
            text += f"\n其中 {len(uploading)} 个正在上传，移除会取消当前传输。"
        if QMessageBox.question(self, "移除队列项", text) != QMessageBox.Yes:
            return
        for item in items:
            self._remove_engine_tasks(item)
        ids = {x.id for x in items}
        self.local_files = [x for x in self.local_files if x.id not in ids]
        self._verified_items.difference_update(ids)
        self._rebuild_queue_table()
        self._update_summary()
        self._update_empty_states()
        self._queue_changed()

    def retry_specific_local_file(self, item_id: str):
        item = self._find_local(item_id)
        if not item or item.status not in ("failed", "canceled", "attention", "done"):
            return
        # v6 P2: a row whose local file is gone has no retry — the
        # context menu offers "重新添加文件…" instead.
        if item.status == "attention" \
                and item.error == "本地文件已不存在":
            self._notify("本地文件已不存在，请右键“重新添加文件…”")
            return
        if item.status == "attention":
            if QMessageBox.question(
                    self, "确认重试",
                    "该项目的上传结果未获服务器确认。您已确认远程目录中不存在该文件或文件不完整吗？继续将再次上传。") != QMessageBox.Yes:
                return
        # "done" here is the resend path: a finished file can be sent again.
        item.status = "pending"; item.error = ""; item.transferred = 0
        item.skip_reason = ""
        item.checked = True
        self._verified_items.discard(item.id)
        self._refresh_queue_row(item)
        self._update_summary()
        self._queue_changed()

    def retry_failed_local_files(self):
        for item in self.local_files:
            if item.status == "failed":
                item.status = "pending"; item.error = ""; item.checked = True
                self._verified_items.discard(item.id)
                self._refresh_queue_row(item)
        self._update_summary()
        self._queue_changed()

    def _retry_all_failed(self):
        """v5 M6: retry every failed task in one click."""
        # v7 A-11: the retry re-enqueues transfers at once — free the
        # connection from any in-flight thumbnail first.
        self._stop_thumbnails_before_transfer()
        try:
            count = self.engine.retry_all_failed()
        except Exception as exc:
            debug_log(f"全部重试失败: {exc!r}")
            QMessageBox.warning(self, "全部重试失败", str(exc))
            return
        failed = [x for x in self.local_files if x.status == "failed"]
        for item in failed:
            item.status = "pending"; item.error = ""; item.checked = True
            self._verified_items.discard(item.id)
            self._refresh_queue_row(item)
        self._update_summary()
        self._queue_changed()
        if isinstance(count, int):
            self._notify(f"已重试 {count} 个失败任务" if count
                         else "没有可重试的失败任务")
        else:
            self._notify("已重试失败任务")

    def select_all_failed_local_files(self):
        for item in self.local_files:
            if item.status == "failed":
                item.checked = True
        self._rebuild_queue_table()
        self._update_summary()

    def clear_completed_local_files(self):
        gone = [x for x in self.local_files
                if x.status in ("done", "failed", "attention", "canceled", "skipped")]
        for item in gone:
            self._remove_engine_tasks(item)
        self.local_files = [x for x in self.local_files
                            if x.status not in ("done", "failed", "attention", "canceled", "skipped")]
        self._rebuild_queue_table()
        self._update_summary()
        self._update_empty_states()
        self._queue_changed()

    def clear_queue(self):
        if QMessageBox.question(self, "清空队列",
                                "确定要清空所有传输队列吗？正在传输的项目也会被取消。") != QMessageBox.Yes:
            return
        for item in self.local_files:
            self._remove_engine_tasks(item)
        self.local_files.clear()
        self._verified_items.clear()
        self._rebuild_queue_table()
        self._update_summary()
        self._update_empty_states()
        self._queue_changed()

    def selected_local_items(self) -> List[LocalFileItem]:
        # "done" is included: a finished file can be resent by
        # checking it again and pressing Send.
        return [x for x in self.local_files
                if x.checked and x.status in ("pending", "failed", "canceled", "done")]

    # ------------------------------------------------------------------
    # Transfer (UI side) — engine does the work, these are callbacks
    # ------------------------------------------------------------------
    def upload_from_queue(self):
        devices = self.selected_devices()
        if not devices:
            QMessageBox.warning(self, "没有选择设备", "请先勾选至少一个目标设备。")
            return
        items = self.selected_local_items()
        if not items:
            QMessageBox.warning(self, "没有选择文件", "请勾选待发送队列中的文件。")
            return
        # v5 P1-3: no "online" gate — the cached status string may be
        # stale (a device added seconds ago is "● 未连接" until its
        # probe returns); let the engine report the real failure.
        # v7 B-M10: when the phone's free space is KNOWN (the last
        # listing probed it) and this batch does not fit, ask first.
        # Unknown ("未知") never blocks — the probe is best-effort.
        if len(devices) == 1 and devices[0].id == self.active_device_id \
                and self._free_space_bytes is not None:
            need_bytes = sum(i.size for i in items)
            if need_bytes > self._free_space_bytes:
                if QMessageBox.question(
                        self, "手机剩余空间不足",
                        f"手机剩余空间 {format_size(self._free_space_bytes)}，"
                        f"本次要发送 {format_size(need_bytes)}，可能装不下。"
                        "\n仍要发送吗？") != QMessageBox.Yes:
                    return
        if self._overall["active"] == 0:
            self._reset_overall()
        # v8 U-P1-2/U-P2-4: re-entrancy guard — the thumbnail-stop
        # below pumps the event loop, so a second click lands INSIDE
        # this call and would enqueue the same batch twice (the first
        # call's tasks may already be "完成" by then, so the engine
        # dedup no longer recognises them). While an enqueue is in
        # flight, a second entry just returns.
        if self._enqueue_busy:
            return
        self._enqueue_busy = True
        self.send_btn.setEnabled(False)
        try:
            # v7 A-11: free the connection from any in-flight thumbnail
            # before the engine's first attempt (see the helper).
            self._stop_thumbnails_before_transfer()
            total = self.engine.enqueue_uploads(items, devices)
            self._overall["task_count"] += total
            # v6 M7: re-apply each row's remembered conflict override to
            # the fresh tasks (enqueue_uploads builds new task objects).
            for item in items:
                override = getattr(item, "conflict_policy_override", "") or ""
                if override:
                    for tid in item.task_ids:
                        try:
                            self.engine.set_task_conflict_policy(tid, override)
                        except Exception as exc:
                            debug_log(f"应用任务冲突策略失败: {exc!r}")
                self._refresh_queue_row(item)
            # v6 S7: pre-transfer estimate — how much is about to move.
            total_bytes = sum(i.size for i in items) * len(devices)
            self._notify(
                f"已加入 {total} 个上传任务（每个任务仅提交一次），"
                f"共 {format_size(total_bytes)}")
            self._update_summary()
        finally:
            self._enqueue_busy = False
            self.send_btn.setEnabled(True)

    def _stop_thumbnails_before_transfer(self):
        """v7 A-11 (UI half): stop the thumbnail worker BEFORE a
        transfer is enqueued — not in _on_task_started, which runs on
        a queued signal AFTER the engine worker already called
        upload()/download(). With the v7 core's connection-layer busy
        check, a transfer that starts while a thumbnail download still
        holds the connection fails at once with "连接正忙于传输"
        (the engine does not retry busy errors). Waiting here — bounded
        1 s, same pattern as _on_task_started — lets the in-flight
        thumbnail finish and frees the connection before the first
        transfer attempt. Only engages while a thumbnail is actually
        in flight; otherwise it returns immediately. The residual gap
        (a search worker in flight, or a thumbnail starting in the
        milliseconds between this wait and the engine's first attempt)
        still needs the engine to wait/retry on busy — see the v7
        integration report."""
        self._thumb_gen += 1
        self._thumb_stop.set()
        deadline = time.monotonic() + 1.0
        while self._thumb_running > 0 and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)

    def _on_task_started(self, task: TransferTask):
        # v6 P1-5: a transfer starting stops the thumbnail worker
        # first — thumbnails and transfers share one FTP connection,
        # and a thumbnail download racing a transfer corrupts both.
        # The generation bump makes any late thumbnail UI update a
        # no-op even if the worker is still winding down; the wait
        # below is bounded (1 s) so the UI can never hang on it.
        self._thumb_gen += 1
        self._thumb_stop.set()
        deadline = time.monotonic() + 1.0
        while self._thumb_running > 0 and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        self.transfer_label.setText(f"开始 {task.device_name} · {Path(task.local_path).name}")
        self.progress.setValue(0)
        if self._overall["started_at"] == 0.0:
            self._overall["started_at"] = time.monotonic()
        self._overall["active"] += 1
        self._running_task_ids.add(task.task_id)
        # v4: a resumed task re-emits started for the SAME task id —
        # count its bytes once, not once per resume.
        if task.task_id not in self._counted_task_ids:
            self._counted_task_ids.add(task.task_id)
            self._overall["total_bytes"] += task.size
        self._task_bytes.setdefault(task.task_id, 0)
        # Folder downloads expand in a background thread, so tasks can
        # start that enqueue_downloads() never counted; keep the total
        # at least as large as started+done so "总计 x/y" never inverts.
        started_total = self._overall["done_count"] + self._overall["active"]
        if started_total > self._overall["task_count"]:
            self._overall["task_count"] = started_total

    def _on_task_progress(self, task: TransferTask, done: int, total: int,
                          speed: float):
        # v3 core signature: (task, done_bytes, total_bytes,
        # speed_bytes_per_sec). Percent / ETA are derived here from
        # done/total — never re-read mutable task.transferred.
        transferred = max(0, int(done))
        total_bytes = int(total) if total else task.size
        percent = (transferred / total_bytes * 100.0) if total_bytes > 0 else 0.0
        self._task_bytes[task.task_id] = transferred
        # v6 S6: remember the live speed for the queue row.
        self._task_speeds[task.task_id] = float(speed or 0.0)
        self.progress.setValue(int(percent))
        name = Path(task.local_path).name
        direction = "⬆" if task.direction == "upload" else "⬇"
        eta = format_eta((total_bytes - transferred) / speed
                         if speed > 0 and total_bytes > 0 else 0)
        self.transfer_label.setText(
            f"{direction} {task.device_name} · {name} · {percent:.0f}% · "
            f"{format_size(transferred)}/{format_size(total_bytes)} · "
            f"{format_speed(speed)} · 剩余{eta}")
        self._update_overall_status(speed)
        if task.local_file_id:
            item = self._find_local(task.local_file_id)
            if item:
                item.transferred = transferred
                # v4: a progress tick racing a pause must not flip the
                # row back to "uploading" after the user paused it.
                item.status = "paused" if task.paused else "uploading"
                self._refresh_queue_row(item)

    def _on_task_finished(self, task: TransferTask):
        # v6 S6: the live speed is no longer needed once the task ends.
        self._task_speeds.pop(task.task_id, None)
        # v4 pause: the engine emits finished for a paused task —
        # either it was paused between dequeue and start (never
        # started, no active count to drop) or its running transfer
        # was aborted for the pause (started, so drop one active).
        # Either way the task is still alive and resumable: no done
        # count, no history-style aggregation, no remote refresh.
        if task.paused or task.status == "已暂停":
            if task.task_id in self._running_task_ids:
                self._running_task_ids.discard(task.task_id)
                self._overall["active"] = max(0, self._overall["active"] - 1)
            # v8 C-S1: a task that paused mid-transfer records its
            # pause time for the temp expiry marker.
            self._paused_since.setdefault(task.task_id, time.time())
            self._update_overall_status()
            if task.local_file_id:
                item = self._find_local(task.local_file_id)
                if item:
                    item.device_results[task.device_id] = "已暂停"
                    item.status = "paused"
                    self._refresh_queue_row(item)
            self._update_summary()
            return
        # Skipped (conflict policy "skip"): status is still "完成"
        # but task.skipped=True — show "已跳过", never as a failure
        # and never as an ordinary completion.
        skipped = bool(task.skipped)
        # v5 S1: a size-verified transfer is marked on the item and
        # in the status bar.
        verified = bool(task.verified)
        if verified and task.local_file_id:
            self._verified_items.add(task.local_file_id)
        status_text = "已跳过" if skipped else {
            "完成": "完成", "已取消": "已取消", "待确认": "待确认",
            "跳过": "已跳过", "已跳过": "已跳过"}.get(task.status, "失败")
        short = compact_error(Exception(task.error)) if task.error else ""
        # v5 S6: append the actionable hint for a classified failure.
        hint_suffix = ""
        if task.error:
            _category, hint = self._classify(task.error)
            if hint:
                hint_suffix = f"（{hint}）"
        self.statusBar().showMessage(
            f"{status_text}：{task.device_name} · {Path(task.local_path).name}"
            + (" · 已校验" if verified and not skipped else "")
            + (f" · {short}" if short else "") + hint_suffix, 8000)
        self._overall["done_count"] += 1
        self._overall["active"] = max(0, self._overall["active"] - 1)
        self._running_task_ids.discard(task.task_id)
        if task.status == "完成" and not skipped:
            # A skipped file sent no bytes; counting its size would
            # inflate the total-progress bar.
            self._task_bytes[task.task_id] = task.size
        self._update_overall_status()
        if task.local_file_id:
            item = self._find_local(task.local_file_id)
            if item:
                item.device_results[task.device_id] = (
                    "已跳过" if skipped else task.status)
                # v7 B-M6: remember why this row was skipped so the
                # status cell can show it ("已是最新" / "未改动" /
                # "无法判断").
                if skipped:
                    item.skip_reason = getattr(task, "skip_reason", "") or ""
                pending = [self.engine.tasks.get(tid) for tid in item.task_ids]
                if any(t is not None and t.status == "已暂停" for t in pending):
                    # One leg is paused and can still resume; the item
                    # stays paused until every leg reaches a terminal
                    # state (a later finish re-runs this aggregation).
                    item.status = "paused"
                elif all(t is None or t.status not in ("等待", "传输中", "重试中", "已暂停")
                       for t in pending):
                    statuses = set(item.device_results.values())
                    if statuses and all(s in ("完成", "已跳过", "跳过") for s in statuses):
                        item.status = "done" if "完成" in statuses else "skipped"
                    elif any(s == "待确认" for s in statuses):
                        item.status = "attention"
                        item.error = "；".join(
                            f"{t.device_name}：{t.error}"
                            for tid in item.task_ids
                            if (t := self.engine.tasks.get(tid)) and t.error)
                    elif statuses and all(s in ("失败", "已取消", "已跳过", "跳过")
                                          for s in statuses):
                        if statuses <= {"已跳过", "跳过"}:
                            item.status = "skipped"
                        else:
                            item.status = "failed"
                        item.error = "；".join(
                            f"{t.device_name}：{t.error}"
                            for tid in item.task_ids
                            if (t := self.engine.tasks.get(tid)) and t.error)
                    else:
                        # v6 P2: "部分设备传输失败" said nothing — name
                        # each failed device and its error.
                        item.status = "failed"
                        item.error = "；".join(
                            f"{t.device_name}：{t.error or t.status}"
                            for tid in item.task_ids
                            if (t := self.engine.tasks.get(tid))
                            and t.status in ("失败", "已取消")) or "部分设备传输失败"
                    item.checked = False
                self._refresh_queue_row(item)
        self._update_summary()
        # One debounced remote refresh after uploads to the active device,
        # not one per finished task (v1 refreshed on every task).
        if task.direction == "upload" and task.device_id == self.active_device_id:
            if not self._remote_refresh_timer.isActive():
                self._remote_refresh_timer.start(800)

    # ------------------------------------------------------------------
    # Menus, dialogs, history
    # ------------------------------------------------------------------
    def _show_main_menu(self):
        menu = QMenu(self)
        menu.addAction("管理 IP 前缀套餐", self.manage_prefix_presets)
        menu.addAction("导出设备…", self._export_devices)
        menu.addAction("导入设备…", self._import_devices)
        menu.addSeparator()
        # v8 B-M10: queue export/import — the pending list as a
        # portable file (local path + target host + target dir +
        # conflict policy, no passwords, no credentials of any kind).
        menu.addAction("导出待传清单…", self._export_queue)
        menu.addAction("导入待传清单…", self._import_queue)
        menu.addAction("传输历史记录", lambda: self.show_history(None))
        menu.addAction("回收站", self._open_trash_dialog)
        menu.addAction("运行性能设置", self.show_runtime_settings_dialog)
        menu.addAction("清理过期临时文件", self._cleanup_remote_stale_temps)
        menu.addSeparator()
        menu.addAction("取消当前传输", self.engine.cancel_all)
        menu.addAction("清空传输队列", self.clear_queue)
        menu.addAction("清空已完成队列", self.clear_completed_local_files)
        menu.addAction("重试失败队列", self.retry_failed_local_files)
        menu.addAction("重试全部失败", self._retry_all_failed)
        menu.addSeparator()
        menu.addAction("设备全选", lambda: self.select_all_devices(True))
        menu.addAction("设备全不选", lambda: self.select_all_devices(False))
        menu.addAction("查看诊断日志", self._show_log_viewer)
        menu.addAction("打开诊断日志目录", lambda: self._open_in_explorer(self.data_dir / "logs"))
        menu.exec(self.menu_btn.mapToGlobal(self.menu_btn.rect().bottomLeft()))

    def manage_prefix_presets(self):
        dlg = PrefixDialog(self, self.config_manager.current_prefix_presets)
        if dlg.exec() != QDialog.Accepted:
            return
        self.config_manager.current_prefix_presets = dlg.presets
        self._save_config_now()

    # ------------------------------------------------------------------
    # Device import / export (v7 B-M9) — passwords are NEVER exported
    # in plaintext: the exported file leaves the password empty, and
    # the dialog says so. Imported devices without a password are
    # marked "需补密码" in the device list.
    # ------------------------------------------------------------------
    def _export_devices(self):
        if not self.devices:
            QMessageBox.information(self, "没有设备", "还没有设备可以导出。")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出设备", "winftpx-devices.json", "JSON 文件 (*.json)")
        if not path:
            return
        data = {"version": 2, "devices": [{
            "host_suffix": d.host_suffix, "name": d.name,
            "prefix": d.prefix, "port": d.port, "enabled": d.enabled,
            "username": d.username, "password": "",
            "group": d.group, "pinned": d.pinned, "note": d.note,
        } for d in self.devices]}
        try:
            Path(path).write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, "导出失败", str(exc))
            return
        QMessageBox.information(
            self, "导出完成",
            f"已导出 {len(self.devices)} 台设备到：{path}\n\n"
            "密码不导出，导入后需重填。")

    def _import_devices(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "导入设备", self._last_dir, "JSON 文件 (*.json)")
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as exc:
            QMessageBox.critical(
                self, "导入失败", f"文件不是有效的 JSON：{exc}")
            return
        if not isinstance(data, dict) or not isinstance(data.get("devices"), list):
            QMessageBox.critical(
                self, "导入失败", "文件格式不对：需要 {\"devices\": [...]}。")
            return
        existing_keys = {(d.host, d.port) for d in self.devices}
        added, skipped_dup, invalid, need_password = [], 0, 0, []
        for raw in data["devices"]:
            if not isinstance(raw, dict):
                invalid += 1
                continue
            try:
                device = Device(
                    id="device_" + uuid.uuid4().hex[:10],
                    host_suffix=str(raw.get("host_suffix") or ""),
                    name=str(raw.get("name") or ""),
                    prefix=str(raw.get("prefix") or "192.168.101."),
                    port=int(raw.get("port") or 2121),
                    enabled=bool(raw.get("enabled", True)),
                    username=str(raw.get("username") or ""),
                    password=str(raw.get("password") or ""),
                    group=str(raw.get("group") or ""),
                    pinned=bool(raw.get("pinned", False)),
                    note=str(raw.get("note") or ""))
            except (ValueError, TypeError):
                invalid += 1
                continue
            if (device.host, device.port) in existing_keys:
                skipped_dup += 1
                continue
            existing_keys.add((device.host, device.port))
            self.devices.append(device)
            added.append(device)
            if not device.password:
                need_password.append(device)
                self._devices_need_password.add(device.id)
        if added:
            self.connections.update_devices(self.devices)
            self._rebuild_device_list()
            self._save_config_now()
        summary = f"已导入 {len(added)} 台设备"
        if skipped_dup:
            summary += f"，{skipped_dup} 台已存在（同地址）已跳过"
        if invalid:
            summary += f"，{invalid} 条记录无效已跳过"
        if need_password:
            names = "、".join(d.display_name for d in need_password)
            summary += (f"\n\n以下设备没有密码，标为“需补密码”，"
                        f"请在设备编辑里补填：\n{names}")
        QMessageBox.information(self, "导入完成", summary)

    # ------------------------------------------------------------------
    # Queue export / import (v8 B-M10) — the pending list as a
    # portable JSON file: local path + direction + target host/port +
    # target dir + conflict policy. No passwords, no credentials of
    # any kind. Import never crashes on a bad file: missing local
    # files become "待注意" rows and an unmatched device makes the
    # user pick one of the checked devices to take the task.
    # ------------------------------------------------------------------
    def _export_queue(self):
        tasks = [t for t in self.engine.tasks.values()
                 if t.status in ("等待", "传输中", "重试中", "已暂停")]
        if not tasks:
            QMessageBox.information(self, "没有待传任务",
                                    "当前没有等待、传输中、重试中或已暂停的任务。")
            return
        records = []
        for task in tasks:
            # Canonical v8 M10 format, shared with Tk (see
            # impl-v8-integration.md): local_path + direction +
            # device_host/device_port + remote_rel_path/remote_dir +
            # conflict_policy. The target_* keys are kept as aliases
            # for older readers. No passwords, ever.
            rel = task.remote_path
            if rel.startswith(REMOTE_ROOT):
                rel = rel[len(REMOTE_ROOT):]
            records.append({
                "local_path": task.local_path,
                "direction": task.direction,
                "target_host": task.device_name,
                "target_port": None,
                "target_dir": task.remote_path,
                "device_host": task.device_name,
                "device_port": None,
                "remote_rel_path": rel,
                "remote_dir": "/".join(rel.split("/")[:-1]),
                "conflict_policy": getattr(
                    task, "conflict_policy_override", "") or "",
                "is_dir": bool(task.is_dir),
                "size": task.size,
            })
        # target_host is the device NAME at export time; the host/port
        # pair is resolved from the live device list by display name
        # and stored back into the record before writing.
        for record, task in zip(records, tasks):
            device = next((d for d in self.devices
                           if d.id == task.device_id), None)
            if device is not None:
                record["target_host"] = device.host
                record["target_port"] = device.port
                record["device_host"] = device.host
                record["device_port"] = device.port
        path, _ = QFileDialog.getSaveFileName(
            self, "导出待传清单", "winftpx-queue.json", "JSON 文件 (*.json)")
        if not path:
            return
        try:
            Path(path).write_text(
                json.dumps({"version": 1, "kind": "winftpx-queue",
                            "exported_at": datetime.datetime.now().strftime(
                                "%Y-%m-%d %H:%M:%S"),
                            "tasks": records},
                           ensure_ascii=False, indent=2),
                encoding="utf-8")
        except Exception as exc:
            QMessageBox.critical(self, "导出失败", str(exc))
            return
        QMessageBox.information(
            self, "导出完成", f"已导出 {len(records)} 个待传任务到：{path}")

    def _import_queue(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "导入待传清单", self._last_dir, "JSON 文件 (*.json)")
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as exc:
            QMessageBox.critical(
                self, "导入失败", f"文件不是有效的 JSON：{exc}")
            return
        if not isinstance(data, dict) or not isinstance(
                data.get("tasks"), list):
            QMessageBox.critical(
                self, "导入失败",
                "文件格式不对：需要 {\"tasks\": [...]}。")
            return
        checked = self.selected_devices()
        if not checked:
            QMessageBox.warning(self, "没有勾选设备",
                                "请先勾选至少一台设备来承接导入的任务。")
            return
        imported = 0
        attention = []
        picked = {}
        for record in data["tasks"]:
            if not isinstance(record, dict):
                continue
            local_path = str(record.get("local_path") or "")
            direction = str(record.get("direction") or "upload")
            policy = str(record.get("conflict_policy") or "")
            # Canonical v8 M10 keys first, target_* aliases second
            # (Tk writes device_host/remote_rel_path; older Qt files
            # only have target_host/target_dir).
            host = str(record.get("device_host")
                       or record.get("target_host") or "")
            port = record.get("device_port")
            if port is None:
                port = record.get("target_port")
            rel = str(record.get("remote_rel_path")
                      or record.get("target_dir") or "")
            if rel.startswith(REMOTE_ROOT):
                rel = rel[len(REMOTE_ROOT):]
            if not local_path:
                continue
            if direction != "download" and not Path(local_path).exists():
                attention.append(local_path)
                continue
            device = next(
                (d for d in self.devices
                 if d.host == host
                 and (port is None or d.port == port)), None)
            if device is None:
                key = (host, port)
                if key not in picked:
                    names = [d.display_name for d in checked]
                    chosen, ok = QInputDialog.getItem(
                        self, "选择承接设备",
                        f"清单里的设备 {host}:{port or ''} 不在本机列表中，\n"
                        "请选一台已勾选设备承接该任务：",
                        names, 0, False)
                    if not ok:
                        attention.append(local_path)
                        continue
                    picked[key] = next(
                        d for d in checked if d.display_name == chosen)
                device = picked[key]
            if direction == "download":
                # A pending download's destination usually does not
                # exist yet — that is the point of importing it, not
                # a reason to flag it. Rebuild the download dir from
                # the recorded destination so the file lands where the
                # export said, not in today's global download dir.
                if rel and local_path.endswith(rel):
                    base = local_path[:len(local_path) - len(rel)]
                    base = base.rstrip("/\\") or "/"
                else:
                    base = str(Path(local_path).parent)
                try:
                    Path(base).mkdir(parents=True, exist_ok=True)
                except OSError:
                    base = self._download_dir_for(device)
                name = (rel.rsplit("/", 1)[-1]
                        or Path(local_path).name)
                self._enqueue_downloads(
                    device,
                    [RemoteFile(name=name, rel_path=rel,
                                is_dir=bool(record.get("is_dir")))],
                    base)
            else:
                before = {normalise_path_key(x.path)
                          for x in self.local_files}
                self.add_file_entries(
                    [(Path(local_path), Path(local_path).name)])
                item = next(
                    (x for x in self.local_files
                     if normalise_path_key(x.path)
                     == normalise_path_key(local_path)), None)
                if item is None:
                    attention.append(local_path)
                    continue
                # v8 M10 (integration): the recorded remote subfolder
                # must survive the import — without this every imported
                # upload lands in the phone root with its basename.
                if rel:
                    item.remote_rel_path = rel
                item.conflict_policy_override = policy
                self._refresh_queue_row(item)
                total = self.engine.enqueue_uploads([item], [device])
                if policy:
                    for tid in item.task_ids:
                        try:
                            self.engine.set_task_conflict_policy(tid, policy)
                        except Exception as exc:
                            debug_log(f"应用导入任务冲突策略失败: {exc!r}")
                if total == 0 and \
                        normalise_path_key(local_path) in before:
                    # Already in the queue with a live task — the
                    # engine deduped it; still counts as imported.
                    pass
            imported += 1
        summary = f"已导入 {imported} 个任务"
        if attention:
            summary += (f"，{len(attention)} 项本地文件不存在或未承接，"
                        "已标为待注意：\n" +
                        "\n".join(f"· {p}" for p in attention[:10]))
            if len(attention) > 10:
                summary += f"\n……等共 {len(attention)} 项"
        for missing in attention:
            if Path(missing).exists():
                continue
            item = LocalFileItem(id=uuid.uuid4().hex, path=missing, size=0)
            item.status = "attention"
            item.error = "本地文件已不存在（导入清单）"
            self.local_files.append(item)
            self._insert_queue_row(item)
        self._update_summary()
        QMessageBox.information(self, "导入完成", summary)

    def _show_log_viewer(self):
        """v7 C-S4: in-app log viewer (logs/winftpx.log tail)."""
        dlg = LogViewerDialog(self, self.data_dir / "logs" / "winftpx.log")
        dlg.exec()

    def _trash_settings(self):
        """v7 D-P2-7: (trash_max_age_days, trash_max_total_bytes,
        stall_timeout_seconds) from settings, with the v7 defaults.
        0 = no expiry / no cap for the trash values."""
        settings = self.config_manager.settings
        try:
            age = max(0, min(365, int(settings.get(
                "trash_max_age_days", TRASH_DEFAULT_MAX_AGE_DAYS) or 0)))
        except (TypeError, ValueError):
            age = TRASH_DEFAULT_MAX_AGE_DAYS
        try:
            total = max(0, int(settings.get(
                "trash_max_total_bytes", TRASH_DEFAULT_MAX_TOTAL_BYTES) or 0))
        except (TypeError, ValueError):
            total = TRASH_DEFAULT_MAX_TOTAL_BYTES
        try:
            stall = max(1, min(600, int(settings.get(
                "stall_timeout_seconds", STALL_TIMEOUT_DEFAULT_SECONDS) or 0)))
        except (TypeError, ValueError):
            stall = STALL_TIMEOUT_DEFAULT_SECONDS
        return age, total, stall

    def show_runtime_settings_dialog(self):
        dl_attempts, ul_attempts, backoff = \
            self._retry_settings_from_config()
        trash_age, trash_total, stall_timeout = self._trash_settings()
        dlg = RuntimeSettingsDialog(
            self, self.config_manager.runtime_settings,
            self.config_manager.interaction_settings.get("reduce_motion", False),
            self._conflict_policy,
            speed_limit_kbps=self._speed_limit_kbps(),
            retry_download_attempts=dl_attempts,
            retry_upload_attempts=ul_attempts,
            retry_backoff_seconds=backoff,
            follow_system_theme=self._follow_system_theme,
            temp_max_age_days=max(
                1, min(365, int(self.config_manager.temp_max_age_days or 7))),
            trash_max_age_days=trash_age,
            trash_max_total_mb=trash_total // (1024 * 1024),
            stall_timeout_seconds=stall_timeout,
            # v8 C-S5: completion sound toggle, default off.
            completion_sound=self._completion_sound_enabled())
        if dlg.exec() != QDialog.Accepted:
            return
        validated = self.config_manager._validated_runtime_settings(dlg.values())
        self.config_manager.interaction_settings = {"reduce_motion": dlg.reduce_motion()}
        self._apply_runtime_settings(validated)
        self._apply_conflict_policy(dlg.conflict_policy())
        # v5 M10: global speed limit (KB/s, 0 = unlimited).
        self._set_speed_limit_kbps(dlg.speed_limit_kbps())
        self._apply_speed_limit(dlg.speed_limit_kbps())
        # v5 S7: retry policy (total attempts per direction + backoff).
        self._apply_retry_settings(dlg.retry_download_attempts(),
                                   dlg.retry_upload_attempts(),
                                   dlg.retry_backoff_seconds())
        # v7 D-P2-7: temp expiry + trash caps + stall watchdog.
        # temp_max_age_days has a core attribute (v6 M1); the trash
        # and stall values live in settings until the core owns them.
        # NOTE: ConfigManager.save() rebuilds the settings dict from
        # its dedicated attributes — writing only settings[...] would
        # be silently discarded by the very next save. Set the
        # attributes too (temp already did this; trash/stall did not,
        # so 0/60 came back as the 30-day / 30-second defaults).
        self.config_manager.temp_max_age_days = dlg.temp_max_age_days()
        self.config_manager.settings["temp_max_age_days"] = \
            dlg.temp_max_age_days()
        self.config_manager.trash_max_age_days = dlg.trash_max_age_days()
        self.config_manager.settings["trash_max_age_days"] = \
            dlg.trash_max_age_days()
        self.config_manager.trash_max_total_bytes = \
            dlg.trash_max_total_bytes()
        self.config_manager.settings["trash_max_total_bytes"] = \
            dlg.trash_max_total_bytes()
        self.config_manager.stall_timeout_seconds = \
            dlg.stall_timeout_seconds()
        self.config_manager.settings["stall_timeout_seconds"] = \
            dlg.stall_timeout_seconds()
        # The engine takes the watchdog timeout at construction; a
        # live engine that already has the attribute picks the new
        # value up, an older one keeps its default.
        if hasattr(self.engine, "stall_timeout_seconds"):
            self.engine.stall_timeout_seconds = dlg.stall_timeout_seconds()
        # v5 S10: follow the OS theme.
        self._follow_system_theme = dlg.follow_system_theme()
        self.config_manager.settings["follow_system_theme"] = \
            self._follow_system_theme
        self._apply_follow_system_theme()
        # v8 C-S5: the sound toggle is an unknown settings key —
        # ConfigManager.save() deep-copies unknown keys, so writing
        # it into settings[...] survives the save. getattr, not a
        # direct call, so older test doubles of the dialog (v7
        # D-P2-7's StubSettings) keep working — the real dialog
        # always has completion_sound().
        self.config_manager.settings["completion_sound"] = \
            getattr(dlg, "completion_sound", lambda: False)()
        # v8 A-U4: a refused config save must not be reported as
        # "已保存" — say so instead, and stop there.
        if not self._save_config_now():
            QMessageBox.warning(
                self, "配置保存失败",
                "配置文件曾因损坏加载默认值，已拒绝覆盖以保护原有设备列表。\n"
                "请先检查隔离的 devices.corrupt.*.json 文件。")
            return
        limit = self._speed_limit_kbps()
        limit_text = f"；限速：{limit} KB/s" if limit else "；限速：不限"
        self.statusBar().showMessage(
            f"运行性能设置已保存；冲突策略：{CONFLICT_LABELS[self._conflict_policy]}{limit_text}。")

    def show_history(self, device_id: Optional[str] = None):
        # v3 core: get_*() raises TimeoutError / RuntimeError when the
        # history file failed to load or loading timed out — never
        # assume it returns a list.
        try:
            if device_id:
                records = self.history_manager.get_records_by_device(device_id)
                title = f"设备：{next((d.display_name for d in self.devices if d.id == device_id), device_id)} 的历史"
            else:
                records = self.history_manager.get_all_records()
                title = "全部设备传输历史"
        except (TimeoutError, RuntimeError) as exc:
            QMessageBox.warning(
                self, "历史记录不可用",
                f"历史记录加载失败，无法显示：\n{exc}\n\n稍后可再试一次。")
            return
        dlg = HistoryDialog(self, title, records,
                            on_clear=self.history_manager.clear_all,
                            on_open_folder=self._open_history_folder)
        dlg.exec()

    def _open_history_folder(self, rec):
        """v6 M10: open the folder a downloaded file landed in
        (LOCAL_ROOT, where every download goes)."""
        self._open_in_explorer(LOCAL_ROOT)

    # ------------------------------------------------------------------
    def closeEvent(self, event):
        # A second close event (e.g. the test harness closing an
        # already-closed window) must not re-run the shutdown path:
        # saving after shutdown would persist an empty task list and
        # wipe the queue that the first close just saved (v6 P1-1).
        if self._closing:
            event.accept()
            return
        self._closing = True
        # v5 P1-1: stop a running LAN scan FIRST, and wait briefly
        # for its worker to finish — its final signal must not land
        # on a dialog destroyed with the main window.
        dlg = self._lan_scan_dialog
        if dlg is not None and not dlg._done:
            try:
                dlg.stop_scan()
            except Exception:
                pass
            deadline = time.monotonic() + 2.0
            while not dlg._done and time.monotonic() < deadline:
                QApplication.processEvents()
                time.sleep(0.05)
        self._thumb_stop.set()
        for timer in (self._auto_refresh_timer, self._save_timer,
                      self._remote_refresh_timer, self._search_timer,
                      self._queue_search_timer, self._toast_timer,
                      self._device_rebuild_timer, self._col_width_timer):
            timer.stop()
        try:
            self._settings.setValue("geometry", self.saveGeometry())
            self._settings.setValue("windowState", self.saveState())
        except Exception as exc:
            debug_log(f"保存窗口状态失败: {exc!r}")
        # v6 P2: save column widths explicitly on close (the debounced
        # timer may not have fired yet).
        self._save_column_widths()
        # v6 P1-1: SAVE before shutdown — the old order (shutdown
        # first, then save) dropped in-flight tasks: shutdown prunes
        # the engine's task list, so the save that ran after it saw
        # nothing left to persist. Tk already saves first.
        self._save_config_now()
        self.engine.shutdown()
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception:
                pass
        try:
            shutil.rmtree(self._icon_probe_dir, ignore_errors=True)
        except Exception:
            pass
        try:
            self.history_manager.close()
        except Exception:
            pass
        self.connections.close_all()
        event.accept()
