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
    """

    def __init__(self, message: str, final_name: str = ""):
        super().__init__(message)
        self.final_name = final_name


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

    def __post_init__(self):
        # Audit #16: validate / normalise instead of silently building
        # a wrong host such as "192.168.10110" (prefix without '.').
        self.id = str(self.id)
        self.name = str(self.name or "")
        self.prefix = str(self.prefix or "").strip()
        if self.prefix and self.prefix[0].isdigit() and not self.prefix.endswith("."):
            # An IPv4-style prefix without its trailing dot.
            self.prefix += "."
        suffix = str(self.host_suffix or "").strip()
        self.host_suffix = suffix
        if suffix and (not suffix.isdigit() or not 0 <= int(suffix) <= 255):
            raise ValueError(f"IP 最后一段无效: {suffix!r}（必须是 0–255）")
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
