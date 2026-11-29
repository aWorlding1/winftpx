# -*- coding: utf-8 -*-
"""Data models and transfer exceptions. No UI, no I/O here."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional


class TransferCancelled(Exception):
    pass


class TransferOutcomeUncertain(Exception):
    """Server did not confirm the final response; caller must NOT re-send."""

    def __init__(self, message: str, final_name: str = ""):
        super().__init__(message)
        self.final_name = final_name


class ResumeFallbackRequired(Exception):
    """Server does not support REST resume; caller should retry from zero once."""


class TransferSkipped(Exception):
    """Conflict policy is 'skip' and the remote file already exists.

    Not a failure: the engine marks the task complete with
    ``task.skipped = True`` so the UI can show "已跳过" instead of 失败.
    ``unchanged=True`` means the remote file was compared (size, and
    mtime when available) and found identical — the UI shows
    "已跳过（未改动）". ``unverified=True`` (v6 P2-2) means the file
    exists but its content could NEVER be compared (e.g. SIZE is
    unsupported) — the skip is conservative, ``verified`` stays False
    and the UI shows "已跳过（无法核对内容）" instead of claiming the
    file is unchanged.
    """

    def __init__(self, message: str, final_name: str = "",
                 unchanged: bool = False, unverified: bool = False,
                 skip_reason: str = ""):
        super().__init__(message)
        self.final_name = final_name
        self.unchanged = unchanged
        self.unverified = unverified
        # v7 M6: explicit skip reason (e.g. "已是最新" for the
        # "newer" policy) — the engine copies it to task.skip_reason
        # instead of deriving one from unchanged / unverified.
        self.skip_reason = skip_reason


@dataclass
class Device:
    id: str
    host_suffix: str
    name: str = ""
    # The IP prefix itself (e.g. "192.168.101."), resolved at load time.
    # The old file stored only prefix_index; keeping the resolved string
    # here removes the global CONFIG_MANAGER lookup the old Device.host
    # depended on (a crash / wrong-host source when the manager was None).
    prefix: str = "192.168.101."
    port: int = 2121
    enabled: bool = True
    # Last remote directory browsed on this device, as an absolute
    # remote path (e.g. "/storage/emulated/0/windows_ftp/照片") or ""
    # for the root. Persisted per device by ConfigManager (v4).
    last_remote_dir: str = ""
    # v5 M1: FTP account credentials (optional; empty = anonymous
    # login as before). Stored in devices.json as-is; NEVER logged —
    # see __repr__ below, which masks the password.
    username: str = ""
    password: str = ""
    # v5 M9: last time this device answered a probe / connected,
    # local time "YYYY-MM-DD HH:MM" or "" when never seen online.
    last_seen: str = ""
    # v6 S3: device organisation (all optional; old devices.json
    # files without them load exactly as before).
    group: str = ""
    pinned: bool = False
    note: str = ""
    # v7 S2: per-device speed limit in KB/s (0 = follow the global
    # limit). Old devices.json files without it load as 0.
    speed_limit_kbps: int = 0
    # v8 M6: last IP this device was seen online at (updated on scan
    # success, auto-refresh success and manual refresh / connect
    # success). "" = never seen. Used to warn when the IP changed.
    last_seen_ip: str = ""
    # v8 S2: per-device download folder; "" = follow the global
    # last_download_dir. The UI resolves per-device first, global
    # second, LOCAL_ROOT last.
    last_download_dir: str = ""

    def __repr__(self) -> str:
        # Passwords must never appear in logs via a dataclass repr.
        return (f"Device(id={self.id!r}, host_suffix={self.host_suffix!r}, "
                f"name={self.name!r}, prefix={self.prefix!r}, port={self.port!r}, "
                f"enabled={self.enabled!r}, last_remote_dir={self.last_remote_dir!r}, "
                f"username={self.username!r}, password={'***' if self.password else ''!r}, "
                f"last_seen={self.last_seen!r}, group={self.group!r}, "
                f"pinned={self.pinned!r}, note={self.note!r}, "
                f"speed_limit_kbps={self.speed_limit_kbps!r}, "
                f"last_seen_ip={self.last_seen_ip!r}, "
                f"last_download_dir={self.last_download_dir!r})")

    def __post_init__(self):
        # Audit #16: validate / normalise instead of silently building
        # a wrong host such as "192.168.10110" (prefix without '.').
        self.id = str(self.id)
        self.name = str(self.name or "")
        self.prefix = str(self.prefix or "").strip()
        if self.prefix and self.prefix[0].isdigit() and not self.prefix.endswith("."):
            # An IPv4-style prefix without its trailing dot.
            self.prefix += "."
        # v5 audit §2.11: a "prefix" that is already a complete IPv4
        # address ("192.168.101.5") would build a nonsense host
        # ("192.168.101.5.10"). Reject that at the model layer. A
        # letter-containing prefix is only rejected when a numeric
        # suffix will be appended ("example.com" + "10" =
        # "example.com10"); a bare hostname prefix with an empty
        # suffix IS the host, so it stays legal.
        if self.prefix:
            bare = self.prefix.rstrip(".")
            parts = bare.split(".")
            if all(p.isdigit() for p in parts) and len(parts) > 3:
                raise ValueError(
                    f"网段前缀无效: {self.prefix!r}（看起来像完整 IP，不是网段前缀）")
        suffix = str(self.host_suffix or "").strip()
        self.host_suffix = suffix
        if suffix and (not suffix.isdigit() or not 0 <= int(suffix) <= 255):
            raise ValueError(f"IP 最后一段无效: {suffix!r}（必须是 0–255）")
        if suffix == "0":
            # .0 is the network address of a /24, not a host.
            raise ValueError("IP 最后一段无效: '0' 是网络地址，不能作为设备地址")
        if suffix and self.prefix and any(c.isalpha() for c in self.prefix.rstrip(".")):
            # v6 P3: a letter prefix + a numeric suffix is never a
            # valid host, trailing dot or not ("example.com." + "10"
            # = "example.com.10"). A bare hostname prefix with an
            # EMPTY suffix is still legal — it IS the host.
            raise ValueError(
                f"网段前缀无效: {self.prefix!r}（主机名前缀不能再拼数字后缀，"
                f"否则会拼出 {self.prefix}{suffix} 这样的地址）")
        try:
            self.port = int(self.port)
        except (TypeError, ValueError):
            raise ValueError(f"端口无效: {self.port!r}") from None
        if not 1 <= self.port <= 65535:
            raise ValueError(f"端口超出范围: {self.port}")
        self.enabled = bool(self.enabled)
        # v4: last browsed remote dir. Must be "" or an absolute
        # remote path; anything else is reset (ConfigManager.load
        # also validates and reports it via load_warning).
        self.last_remote_dir = str(self.last_remote_dir or "")
        if self.last_remote_dir and not self.last_remote_dir.startswith("/"):
            self.last_remote_dir = ""
        # v5 M1 / M9: optional credentials + last-seen timestamp.
        self.username = str(self.username or "")
        self.password = str(self.password or "")
        self.last_seen = str(self.last_seen or "")
        if self.last_seen:
            import datetime as _dt
            import re as _re
            if not _re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}",
                                 self.last_seen):
                self.last_seen = ""
            else:
                # v6 P3: the format check alone accepted impossible
                # dates like "2026-13-45 99:99" — validate for real.
                try:
                    _dt.datetime.strptime(self.last_seen, "%Y-%m-%d %H:%M")
                except ValueError:
                    self.last_seen = ""
        # v6 S3: organisation fields (plain strings / bool).
        self.group = str(self.group or "")
        self.pinned = bool(self.pinned)
        self.note = str(self.note or "")
        # v7 S2: per-device speed limit, KB/s, 0 = follow global.
        try:
            self.speed_limit_kbps = max(0, int(self.speed_limit_kbps))
        except (TypeError, ValueError):
            self.speed_limit_kbps = 0
        # v8 M6 / S2: plain optional strings.
        self.last_seen_ip = str(self.last_seen_ip or "")
        self.last_download_dir = str(self.last_download_dir or "")

    @property
    def host(self) -> str:
        return f"{self.prefix}{self.host_suffix.strip()}"

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def display_name(self) -> str:
        return self.name or f"设备 {self.host_suffix}"


@dataclass
class RemoteFile:
    name: str
    size: int = 0
    modified: str = ""  # MLSD "modify" value, e.g. 20261128120000
    is_dir: bool = False
    # Relative path from the listed root, "/"-separated, e.g.
    # "照片/2026/a.jpg". For a root listing this equals ``name``.
    # Filled by list_recursive(); empty means "same as name".
    rel_path: str = ""

    def __post_init__(self):
        self.name = str(self.name)
        try:
            self.size = int(self.size)
        except (TypeError, ValueError):
            self.size = 0
        if self.size < 0:
            self.size = 0
        self.rel_path = str(self.rel_path or "")

    @property
    def display_path(self) -> str:
        return self.rel_path or self.name


@dataclass
class TransferTask:
    task_id: str
    direction: str  # "upload" | "download"
    device_id: str
    device_name: str
    local_path: str
    remote_path: str
    size: int
    status: str = "等待"
    transferred: int = 0
    error: str = ""  # FULL error text, never truncated in the model
    local_file_id: Optional[str] = None
    cancel_event: Optional[threading.Event] = None
    attempt: int = 1  # was a dynamic attribute in v1 (dataclass had no field)
    # True when the conflict policy skipped this upload (remote file
    # already existed). status is still "完成"; UI shows "已跳过".
    skipped: bool = False
    # v4 pause/resume: True while the task is paused. task.transferred
    # is kept as the resume offset; resume_from is set by resume_task()
    # from task.transferred and passed to the FTP layer on re-run.
    paused: bool = False
    resume_from: int = 0
    # v5 S1: True once the size check after the transfer passed (or
    # the file was proven identical and skipped). False means "not
    # verified" — e.g. the server does not support SIZE, or the
    # remote size was unknown — not "failed".
    verified: bool = False
    # v5 M8/S3: why this task was skipped, "" or "未改动" (content
    # compared identical). The UI shows "已跳过（未改动）" for the
    # latter instead of a plain "已跳过". v6 P2-2: "无法判断" means the
    # file exists but its content could not be compared at all.
    skip_reason: str = ""
    # v6 M7: per-task conflict-policy override ("" = use the engine's
    # global policy). Set by the UI via set_task_conflict_policy().
    conflict_policy_override: str = ""
    # v6 M2: remote mtime (epoch seconds) captured on the first
    # download attempt; a retry/resume compares the live remote
    # mtime against it and restarts from zero when the file changed.
    remote_mtime: float = 0.0
    # v7 M2: download destination directory chosen for this task
    # ("" = the default LOCAL_ROOT). Persisted in queue.json so a
    # restart resumes the download into the same directory.
    download_dir: str = ""
    # v7 M1: set by the engine while the task runs; the watchdog
    # sets it when the transfer stalls, and the interruptible data
    # socket raises on it. Not persisted.
    stall_event: Optional[threading.Event] = None
    # v5 M7: True when this task only creates a remote directory
    # (empty folder upload) — no bytes are sent.
    is_dir: bool = False
    # v5 §2.1: local file mtime (epoch seconds) captured at enqueue
    # time. resume_task() compares it with the live file: a changed
    # local file discards the server temp and restarts from zero.
    local_mtime: float = 0.0
    # v5 §2.1: set by resume_task() when the local file changed since
    # enqueue; upload() then deletes the stale temp and restarts.
    force_restart: bool = False


@dataclass
class LocalFileItem:
    id: str
    path: str
    size: int
    checked: bool = True
    status: str = "pending"  # pending|uploading|done|failed|attention|canceled
    error: str = ""  # FULL error text, never truncated in the model
    transferred: int = 0
    task_ids: List[str] = field(default_factory=list)
    device_results: Dict[str, str] = field(default_factory=dict)
    # Relative path under REMOTE_ROOT, "/"-separated, e.g.
    # "照片/2026/a.jpg" or "a.jpg" for a flat file. Set by the UI when
    # a whole folder is queued; empty means "basename under the root".
    remote_rel_path: str = ""
    # v5 M7: True when this item is a directory (an empty folder being
    # uploaded with its structure). The engine creates the remote
    # directory and sends no bytes.
    is_dir: bool = False


@dataclass
class HistoryRecord:
    timestamp: float
    direction: str
    device_id: str
    device_name: str
    file_name: str
    size: int
    status: str
    error: str = ""
    # v5 S1: the transfer's size check passed (or the file was proven
    # identical and skipped). The UI shows "已校验" for True.
    verified: bool = False

    def __post_init__(self):
        try:
            self.timestamp = float(self.timestamp)
        except (TypeError, ValueError):
            self.timestamp = 0.0
        try:
            self.size = int(self.size)
        except (TypeError, ValueError):
            self.size = 0
        for attr in ("direction", "device_id", "device_name", "file_name",
                     "status", "error"):
            setattr(self, attr, str(getattr(self, attr) or ""))
        self.verified = bool(self.verified)
