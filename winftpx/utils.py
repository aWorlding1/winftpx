# -*- coding: utf-8 -*-
"""Pure helpers: formatting, error text, path helpers. No UI, no I/O."""
from __future__ import annotations

import datetime
import errno
import ftplib
import math
import re
import socket
from pathlib import Path
from typing import List, Optional, Tuple, Union

from .models import TransferCancelled, TransferOutcomeUncertain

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
    if isinstance(exc, (
        socket.timeout, TimeoutError, ConnectionError, ConnectionResetError,
        ConnectionAbortedError, BrokenPipeError, EOFError, ftplib.error_temp,
    )):
        return True
    # v5 audit §2.10: EHOSTUNREACH / ENETUNREACH / EHOSTDOWN arrive as
    # bare OSError (not ConnectionError subclasses) when the phone's
    # Wi-Fi drops or the network changes; they are transient too.
    if isinstance(exc, OSError) and exc.errno in (
            errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN,
            errno.ECONNABORTED, errno.ETIMEDOUT):
        return True
    # v7 integration (A-11 residual): a transfer that loses the race
    # with a background thumbnail/search worker fails at the
    # connection entry check with "连接正忙于传输". That holder is
    # always short-lived (thumbnails/searches, never another engine
    # task — same-device transfers are serial), so the attempt is
    # worth one retry after the backoff instead of failing the task
    # outright. The engine also waits for a free connection before
    # each attempt (see _wait_for_connection_free), so this only
    # fires for the millisecond window between the wait and the
    # transfer call.
    if isinstance(exc, RuntimeError) and "连接正忙于传输" in str(exc):
        return True
    return False


# ---------------------------------------------------------------- v5: filenames
# Windows-illegal filename characters. "/" and "\" are path separators,
# never part of a single filename component.
_ILLEGAL_FILENAME_CHARS = set(':?*"<>|/\\')


_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitise_filename(name: str) -> str:
    """Make one filename component safe to write on Windows (v5 M3).

    Illegal characters (``: ? * " < > |`` plus ``/`` ``\\`` and control
    characters) and trailing dots / spaces each become ``_``. Never
    returns "" (an empty or all-illegal name becomes "_").

    v6 P3: Windows reserved device names (CON / PRN / AUX / NUL /
    COM1–9 / LPT1–9, with or without an extension) cannot be created
    as files at all — the stem gets a "_" prefix (``CON`` → ``_CON``,
    ``nul.txt`` → ``_nul.txt``).
    """
    out = []
    for ch in str(name or ""):
        if ch in _ILLEGAL_FILENAME_CHARS or ord(ch) < 0x20:
            out.append("_")
        else:
            out.append(ch)
    name = "".join(out)
    # Trailing dots / spaces are illegal on Windows too.
    cut = len(name)
    while cut > 0 and name[cut - 1] in ". ":
        cut -= 1
    name = name[:cut] + "_" * (len(name) - cut)
    if not name:
        return "_"
    stem = name.split(".", 1)[0]
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        name = "_" + name
    return name


def sanitise_rel_path(rel: str) -> str:
    """Sanitise every '/'-separated component of a relative path.

    v6 P3: ".." segments are dropped too (defence in depth — the
    callers already reject ".." via normalise_remote_rel_path, but a
    "sanitise" helper must not let one through on its own).
    """
    return "/".join(sanitise_filename(part)
                    for part in str(rel or "").replace("\\", "/").split("/")
                    if part not in ("", ".", ".."))


def parse_remote_time(value: str) -> Optional[float]:
    """Parse a remote timestamp to epoch seconds, or None.

    MLSD "modify" is "YYYYMMDDHHMMSS" (UTC per RFC 3659); the LIST
    parser already normalised its output to local "YYYY-MM-DD HH:MM".
    """
    candidates = parse_remote_time_candidates(value)
    return candidates[0] if candidates else None


def parse_remote_time_candidates(value: str) -> List[float]:
    """All plausible readings of a remote timestamp, epoch seconds.

    v6 P2-1: RFC 3659 says MLSD "modify" is UTC, but plenty of phone /
    embedded FTP servers actually send LOCAL time. A 14-digit stamp is
    therefore tried both ways — [UTC, local] — and the caller accepts
    the file as "same" when EITHER reading is within tolerance of the
    local mtime. A LIST-format stamp ("YYYY-MM-DD HH:MM") is already
    local time, so it yields exactly one candidate.
    """
    s = str(value or "").strip()
    try:
        if re.fullmatch(r"\d{14}", s):
            dt = datetime.datetime.strptime(s, "%Y%m%d%H%M%S")
            utc = dt.replace(tzinfo=datetime.timezone.utc).timestamp()
            local = dt.timestamp()
            if abs(utc - local) < 1:
                return [utc]
            return [utc, local]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?", s):
            dt = datetime.datetime.strptime(s[:16], "%Y-%m-%d %H:%M")
            return [dt.timestamp()]  # local time, like the LIST parser
    except Exception:
        return []
    return []


def remote_time_matches(value: str, local_mtime: float,
                        tolerance: float) -> bool:
    """True when any reading of a remote timestamp is within
    ``tolerance`` seconds of ``local_mtime`` (v6 P2-1)."""
    if not local_mtime:
        return False
    return any(abs(c - local_mtime) <= tolerance
               for c in parse_remote_time_candidates(value))


def compare_mtime(local_mtime: float, candidates: List[float],
                  tolerance: float = 2.0) -> str:
    """v8 A3: compare a local mtime against remote-mtime candidates.

    A remote stamp may have been sent in UTC or in the server's local
    wall clock, so one stamp yields up to two candidate true times
    (see parse_remote_time_candidates). A verdict is only decisive
    when EVERY candidate agrees with it:

    - "same" — some candidate is within ``tolerance`` of local
      (the v6/v7 equality rule: after a previous transfer the local
      file's mtime was set from the same stamp, so it matches one
      candidate exactly).
    - "local_newer" — local is newer than the LATEST candidate.
    - "remote_newer" — the EARLIEST candidate is newer than local.
    - "ambiguous" — anything else: the candidates straddle local, so
      neither side can be proven newer. Callers must NOT guess; the
      safe fallback is to keep both copies (rename), never to
      overwrite either side. An empty candidate list is ambiguous
      too (mtime unreadable).

    The timezone offset makes the ambiguous zone up to 8 h wide, so
    a 1 h difference is genuinely undecidable — that is the point:
    guessing "newer" from one reading is what overwrote a newer file
    on the other side (v8 P1-3 / P2-1).
    """
    if not candidates:
        return "ambiguous"
    for cand in candidates:
        if abs(cand - local_mtime) <= tolerance:
            return "same"
    latest = max(candidates)
    earliest = min(candidates)
    if local_mtime > latest + tolerance:
        return "local_newer"
    if earliest > local_mtime + tolerance:
        return "remote_newer"
    return "ambiguous"


# ---------------------------------------------------------------- v5: error classification
def classify_error(exc: Union[BaseException, str]) -> Tuple[str, str]:
    """Map a failure to (category, actionable hint) for the UI (v5 S6).

    Categories: "空间不足" / "权限" / "断线" / "超时" / "认证失败" /
    "忙碌" / "未知". Accepts an exception or a plain error string (the
    UI only keeps the text). Matching is heuristic — the server's raw
    text is always kept in task.error for the details dialog.

    v8 P3-5: "忙碌" is its own category (the A-11 busy-wait raises
    RuntimeError("连接正忙于传输"), which used to be misread as
    "断线" because it contains "连接" — and retry_disconnected_failed
    only retries "断线", so a busy failure was never retried as
    "断线" either; is_transient_transfer_error still treats it as
    transient, so the normal retry path is unaffected).
    v8 P3-4(b): the "no space" phrases are matched only in the
    reason part of the message (after the first ": ", else the whole
    text) — a filename such as "no space.txt" before the colon must
    not trigger "空间不足". The 552 reply-code regex and ENOSPC
    errno are unchanged (already code-anchored, not text).
    """
    if isinstance(exc, str):
        text = exc
        err_no = None
        is_uncertain = False
    else:
        text = full_error_text(exc)
        err_no = getattr(exc, "errno", None)
        is_uncertain = isinstance(exc, TransferOutcomeUncertain)
    low = text.lower()
    if not isinstance(exc, str) and isinstance(exc, TransferCancelled):
        return ("未知", "任务已取消。")
    if "连接正忙于传输" in text:
        return ("忙碌", "另一路传输正在使用该连接，稍后会自动重试。")
    if is_uncertain:
        return ("未知", "服务器没有确认结果，请刷新远程列表核对后再决定是否重试。")
    if ("login incorrect" in low
            or "logon failure" in low or "authentication failed" in low
            or "账号密码" in text or "用户名或密码" in text
            # v6 P3: "530" as a bare substring also matched filenames
            # like file530.txt — only match it as an FTP reply code
            # (start of line / after whitespace / after a colon).
            or re.search(r"(?:^|[\s:\(\[])5(?:30|31)(?![0-9])", text)):
        return ("认证失败", "请检查设备里填的 FTP 账号密码是否正确。")
    # v8 P3-4(b): only the reason part (after the first ": ") can
    # carry a "no space" verdict; the part before it is usually a
    # filename or a reply code ("550 no space.txt: No such file").
    reason = text.split(": ", 1)[1] if ": " in text else text
    reason_low = reason.lower()
    if ("no space" in reason_low or "disk full" in reason_low
            or "空间不足" in reason or "存储空间不足" in reason
            or "quota exceeded" in reason_low or err_no == errno.ENOSPC
            # v7 E: "552" as a bare substring also matched filenames
            # like file552.txt — only match it as an FTP reply code,
            # same pattern as "530" above.
            or re.search(r"(?:^|[\s:\(\[])552(?![0-9])", text)):
        return ("空间不足", "手机存储可能满了，请清理手机空间后重试。")
    if ("permission denied" in low or "permission" in low
            or "access denied" in low or "550 permission" in low
            # v7 E: same reply-code treatment for "553".
            or re.search(r"(?:^|[\s:\(\[])553(?![0-9])", text)
            or "不允许" in text or "没有权限" in text
            or err_no in (errno.EACCES, errno.EPERM)):
        return ("权限", "请检查手机 FTP 的读写权限，或换一个有权限的目录。")
    if ("timed out" in low or "timeout" in low or "超时" in text
            or err_no == errno.ETIMEDOUT
            or (not isinstance(exc, str)
                and isinstance(exc, (socket.timeout, TimeoutError)))):
        return ("超时", "网络较慢或手机休眠了，请重试，或检查 Wi-Fi 是否稳定。")
    if ("connection" in low or "连接" in text or "reset by peer" in low
            or "broken pipe" in low or "eof" in low
            or (not isinstance(exc, str)
                and isinstance(exc, (ConnectionError, EOFError)))
            or err_no in (errno.EHOSTUNREACH, errno.ENETUNREACH,
                          errno.EHOSTDOWN, errno.ECONNABORTED,
                          errno.ECONNRESET)):
        return ("断线", "请检查手机 FTP 是否开启、Wi-Fi 是否还连着。")
    if "本地文件已不存在" in text or isinstance(exc, FileNotFoundError):
        return ("未知", "本地文件已不存在或无法读取，请重新添加。")
    return ("未知", "请查看完整错误，或重试一次；仍失败请把完整错误发回来。")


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


def check_free_space(path, needed_bytes) -> Tuple[bool, int, int]:
    """v7 M10: local disk-space check for a download target.

    Returns ``(ok, free_bytes, missing_bytes)`` — ``ok`` is True when
    the disk holding ``path`` has at least ``needed_bytes`` free;
    otherwise ``missing_bytes`` is how much more is needed (0 when
    ok). ``path`` need not exist yet: the nearest existing ancestor
    is measured instead. Uses shutil.disk_usage; a path that cannot
    be measured at all reports 0 free (i.e. "not ok" — the caller
    must not start a transfer it cannot account for).
    """
    import shutil

    try:
        needed = max(0, int(needed_bytes))
    except (TypeError, ValueError):
        needed = 0
    target = Path(str(path or "."))
    probe = target
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    try:
        free = int(shutil.disk_usage(str(probe)).free)
    except OSError:
        return (False, 0, needed)
    if free >= needed:
        return (True, free, 0)
    return (False, free, needed - free)


def normalise_path_key(path: str) -> str:
    """Windows duplicate detection must be case-insensitive."""
    return str(path).strip().lower().replace("/", "\\")


def rename_with_rule(name: str, *, prefix: str = "", suffix: str = "",
                     find: str = "", replace: str = "",
                     index: Optional[int] = None, digits: int = 2) -> str:
    """v6 M4: apply one batch-rename rule to a single filename.

    Pure function — the UI loops over the selected remote files with
    it and calls the existing rename_remote() per file. Rules compose:
    find/replace on the stem first, then prefix + stem + zero-padded
    index (when ``index`` is given) + suffix, extension untouched.
    ``digits`` is clamped to 1–6. Returns the new name (never "").
    """
    raw = str(name or "")
    if "." in raw and not raw.startswith("."):
        stem, dot, ext = raw.rpartition(".")
        ext = dot + ext
    else:
        stem, ext = raw, ""
    if find:
        stem = stem.replace(find, replace)
    if index is not None:
        try:
            digits = int(digits)
        except (TypeError, ValueError):
            digits = 2
        width = max(1, min(6, digits))
        stem = f"{stem}{int(index):0{width}d}"
    new = f"{prefix}{stem}{suffix}{ext}"
    return new or raw or "_"


def normalise_remote_rel_path(path: str, remote_root: str = "") -> str:
    """Normalise any remote path to a '/'-separated path relative to
    the remote root. Strips a leading remote-root prefix and leading
    '/', collapses '.' segments, and returns "" for an empty / root
    path. Used by upload / delete / list_recursive so a crafted name
    can never escape REMOTE_ROOT.

    v8 P3-4(a): a ".." segment now raises ValueError instead of
    silently returning "" (which callers treated as the remote root
    — a crafted name could land a file at the root, or a listing
    could silently show the root). Callers that normalise
    server-supplied or queue data must catch ValueError and skip
    that item (transfer.enqueue_uploads / enqueue_downloads /
    _expand_download_dir do so); direct user actions (rename / move)
    let it surface as a validation error.
    """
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
            raise ValueError(f"远程路径含 '..'，拒绝处理：{path!r}")
        parts.append(part)
    return "/".join(parts)
