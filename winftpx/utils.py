# -*- coding: utf-8 -*-
"""Pure helpers: formatting, error text, path helpers. No UI, no I/O."""
from __future__ import annotations

import datetime
import ftplib
import math
import re
import socket
from pathlib import Path
from typing import Optional

from .models import TransferOutcomeUncertain

TEMP_SUFFIX = ".uploading"


def unique_local_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    index = 1
    while True:
        candidate = path.with_name(f"{stem} ({index}){suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def format_size(size) -> str:
    """Never raises on None / str / negative input (v1 crashed on bad types)."""
    try:
        size = float(size)
    except (TypeError, ValueError):
        return "--"
    if not math.isfinite(size):
        return "--"
    if size < 0:
        size = 0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PB"


def format_speed(bytes_per_sec: float) -> str:
    try:
        if bytes_per_sec is None or float(bytes_per_sec) <= 0:
            return "--"
    except (TypeError, ValueError):
        return "--"
    return f"{format_size(bytes_per_sec)}/s"


def format_eta(seconds) -> str:
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return "--"
    # Audit #22: nan / inf used to raise in int() / comparisons.
    if not math.isfinite(seconds) or seconds <= 0:
        return "--"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}秒"
    if seconds < 3600:
        return f"{seconds // 60}分{seconds % 60}秒"
    return f"{seconds // 3600}时{(seconds % 3600) // 60}分"


def format_percent(done, total) -> float:
    try:
        done, total = float(done), float(total)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(done) or not math.isfinite(total) or total <= 0:
        return 0.0
    return max(0.0, min(100.0, done / total * 100.0))


def get_file_type(name: str) -> str:
    ext = Path(str(name)).suffix.lower()
    return {
        ".jpg": "图片", ".jpeg": "图片", ".png": "图片", ".gif": "图片",
        ".webp": "图片", ".bmp": "图片",
        ".mp4": "视频", ".mkv": "视频", ".mov": "视频", ".avi": "视频",
        ".webm": "视频",
        ".mp3": "音频", ".wav": "音频", ".flac": "音频", ".m4a": "音频",
        ".aac": "音频",
        ".zip": "压缩包", ".rar": "压缩包", ".7z": "压缩包",
        ".tar": "压缩包", ".gz": "压缩包",
        ".txt": "文本", ".md": "文本", ".log": "文本",
        ".pdf": "文档", ".doc": "文档", ".docx": "文档", ".xls": "文档",
        ".xlsx": "文档", ".ppt": "文档", ".pptx": "文档",
    }.get(ext, ext[1:].upper() if ext else "文件")


def format_remote_time(value: str) -> str:
    if not value:
        return ""
    try:
        return datetime.datetime.strptime(str(value)[:14], "%Y%m%d%H%M%S").strftime(
            "%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(value)


def is_transient_transfer_error(exc: BaseException) -> bool:
    return isinstance(exc, (
        socket.timeout, TimeoutError, ConnectionError, ConnectionResetError,
        ConnectionAbortedError, BrokenPipeError, EOFError, ftplib.error_temp,
    ))


def _truncate(text: str, limit: int) -> str:
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def compact_error(exc: BaseException, limit: int = 220) -> str:
    """Short, user-readable summary for a one-line status display.

    NOTE: this is only for the short display. The full ``str(exc)`` is
    always kept in ``task.error`` / the log, and the UI must offer the
    full text (tooltip + details dialog). v1 truncated the stored error
    itself, which is why users only ever saw "can only concatenate…"
    with the rest cut off.

    Audit #22: EVERY branch is truncated to ``limit`` now (v2 left the
    error_perm / error_temp branches untruncated).
    """
    raw = re.sub(r"\s+", " ", str(exc).replace("\x00", " ")).strip()
    if isinstance(exc, TransferOutcomeUncertain):
        result = raw or "服务器没有确认最终结果，已停止自动重传以避免重复发送。"
    elif isinstance(exc, socket.timeout):
        result = "连接或传输超时。"
    elif isinstance(exc, (ConnectionRefusedError, ConnectionAbortedError,
                          ConnectionResetError, BrokenPipeError)):
        result = "连接被设备拒绝或中断。"
    elif isinstance(exc, ftplib.error_perm):
        result = f"FTP 服务器拒绝该操作：{raw or '未提供说明'}"
    elif isinstance(exc, ftplib.error_temp):
        result = f"FTP 服务器暂时不可用：{raw or '未提供说明'}"
    elif isinstance(exc, (ftplib.error_proto, ftplib.error_reply)):
        result = "FTP 服务器返回非标准协议响应；传输结果需核对（原始响应已写入调试日志）。"
    elif isinstance(exc, FileNotFoundError):
        result = "本地文件已不存在或无法读取。"
    else:
        result = raw or exc.__class__.__name__
    return _truncate(result, limit)


def full_error_text(exc: BaseException) -> str:
    """The complete error text, for tooltips / details dialogs / logs.

    Audit #15: walks the ``__cause__`` / ``__context__`` chain so the
    original error is not lost behind a wrapper (e.g. a
    TransferOutcomeUncertain raised ``from`` a socket error).
    """
    parts = []
    seen = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        raw = re.sub(r"\s+", " ", str(current).replace("\x00", " ")).strip()
        parts.append(raw or current.__class__.__name__)
        nxt = getattr(current, "__cause__", None)
        if nxt is not None:
            parts.append("原因：")
            current = nxt
            continue
        nxt = getattr(current, "__context__", None)
        # __context__ is set implicitly on every raise-inside-except;
        # only follow it when it actually adds information.
        if nxt is not None and nxt is not current:
            parts.append("上下文：")
            current = nxt
            continue
        break
    return " ".join(p for p in parts if p)


def display_error(short: str, full: str, limit: int = 80) -> str:
    """Cell text: short, but never silently hide that there is more."""
    text = (short or full or "").strip()
    if len(text) > limit:
        return text[: limit - 1] + "…（双击查看完整错误）"
    return text


def normalise_path_key(path: str) -> str:
    """Windows duplicate detection must be case-insensitive."""
    return str(path).strip().lower().replace("/", "\\")


def normalise_remote_rel_path(path: str, remote_root: str = "") -> str:
    """Normalise any remote path to a '/'-separated path relative to
    the remote root. Strips a leading remote-root prefix and leading
    '/', collapses '.' segments, and rejects '..' (returns "" for an
    empty / root path). Used by upload / delete / list_recursive so a
    crafted name can never escape REMOTE_ROOT."""
    raw = str(path or "").replace("\\", "/").strip()
    if remote_root:
        root = remote_root.strip("/").strip()
        if raw.startswith("/" + root + "/"):
            raw = raw[len(root) + 2:]
        elif raw.startswith(root + "/"):
            raw = raw[len(root) + 1:]
        elif raw in ("/" + root, root):
            return ""
    parts = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return ""  # refuse traversal outright; caller treats as root
        parts.append(part)
    return "/".join(parts)
