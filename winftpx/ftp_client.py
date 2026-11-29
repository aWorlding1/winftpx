# -*- coding: utf-8 -*-
"""FTP client. Toolkit-independent; used by both frontends.

Key fix vs v1 (the "can only concatenate" bug):
    v1 ``FTPConnection.upload`` returned ``(True, final_name)`` — a tuple —
    but the only caller did ``final_name = conn.upload(...)`` and then
    ``REMOTE_ROOT + final_name``.  ``str + tuple`` raises
    ``TypeError: can only concatenate str (not "tuple") to str`` on
    EVERY upload, so nothing could ever be sent.

    In v2 ``upload()`` returns just the final remote name (``str``) and
    raises on failure.  There is no tuple to unpack wrongly any more,
    and the transfer engine asserts the return type in tests.

v3 audit fixes:
- #1  rename collision: existence is re-checked immediately before
  rename; if the name was taken meanwhile a new unique name is picked
  instead of silently overwriting a same-size file.
- #2/#3 cancel can unblock a stalled transfer: the data transfer no
  longer holds the connection lock, and ``request_abort()`` shuts the
  socket down from the cancelling thread; after a cancel the
  connection is closed and reconnected before any cleanup.
- #4  download() deletes its OWN temp file before raising
  ResumeFallbackRequired (the engine used to delete the wrong path).
- #5  concurrent downloads of the same name: unique temp per
  (device, remote, local) key, and the final name is resolved under a
  lock at replace() time.
- #8  passive/active retry once on a data-connection failure when no
  data has flowed yet.
- #9  LIST fallback: partial MLSD results are discarded, NLST is the
  last resort, and the LIST parser handles symlinks, "total" lines
  and Windows-style listings.
- #10 upload no longer requires a listing: if listing fails, unique
  names fall back to per-candidate SIZE probes.
- #20 timeouts: CONNECT 5s, COMMAND 10s; quit() gets a short 2s timeout.
- #21 REST-ignored servers are detected (received == resume + size)
  and retried from zero; remote_size==0 is logged as unverified.
- Folder transfer: upload() accepts sub-directory remote names and
  creates the parent directories; list_recursive() walks a tree.
- UX v3: delete_remote() (DELE / RMD, empty dirs only) and
  ensure_remote_dir() (used by "新建文件夹").
"""
from __future__ import annotations

import ftplib
import os
import re
import select
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import List, Optional

from .config import (
    BUFFER_SIZE, COMMAND_TIMEOUT, CONNECT_TIMEOUT, CONNECTION_HEALTH_TTL_SECONDS,
    REMOTE_ROOT, TRANSFER_TIMEOUT,
)
from .logging_setup import debug_log
from .models import (
    Device, RemoteFile, ResumeFallbackRequired, TransferCancelled,
    TransferOutcomeUncertain, TransferSkipped,
)
from .utils import (
    TEMP_SUFFIX, compare_mtime, is_transient_transfer_error,
    normalise_remote_rel_path, parse_remote_time,
    parse_remote_time_candidates, unique_local_path,
)

# Serialises the check-then-rename of a download's final local name
# across ALL connections/devices (audit #5).
_LOCAL_RESOLVE_LOCK = threading.Lock()

_MAX_RECURSIVE_FILES = 10000
_MAX_RECURSIVE_DEPTH = 32

# v5 M8/S3: mtime tolerance for "same file" comparison. LIST only
# gives minute precision and phone/PC clocks can drift a little.
_MTIME_TOLERANCE_SECONDS = 120  # LIST "YYYY-MM-DD HH:MM" (minute precision)
_MTIME_TOLERANCE_PRECISE_SECONDS = 2  # MDTM / MLSD (second precision)


class TokenBucket:
    """Thread-safe token bucket for the global speed limit (v5 M10).

    One bucket is shared by all transfers (the engine owns it); the
    rate is bytes/second, the burst capacity is one second's worth.
    ``wait(n)`` blocks until ``n`` bytes may flow.
    """

    def __init__(self, rate_bytes_per_sec: float):
        self._lock = threading.Lock()
        self.rate = max(1.0, float(rate_bytes_per_sec))
        self.capacity = self.rate
        self._tokens = self.capacity
        self._updated = time.monotonic()

    def set_rate(self, rate_bytes_per_sec: float) -> None:
        with self._lock:
            self.rate = max(1.0, float(rate_bytes_per_sec))
            self.capacity = self.rate
            self._tokens = min(self._tokens, self.capacity)

    def wait(self, nbytes: int, cancel_event=None) -> None:
        """Block until ``nbytes`` may flow.

        v6 P1-1: the old code slept the whole deficit in one
        ``time.sleep`` — at 10 KB/s a 1 MB chunk slept ~100 s and no
        cancel / pause / shutdown could interrupt it. The sleep is
        now sliced into ≤50 ms pieces; each slice checks
        ``cancel_event`` and raises TransferCancelled when it is set.
        Callers pass the task's cancel event; without one the wait
        still slices (so a stuck bucket never blocks forever on a
        single huge sleep) but cannot be interrupted.
        """
        if nbytes <= 0:
            return
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._updated
            self._updated = now
            self._tokens = min(self.capacity,
                               self._tokens + elapsed * self.rate)
            if self._tokens >= nbytes:
                self._tokens -= nbytes
                return
            deficit = nbytes - self._tokens
            self._tokens = 0
            sleep_s = deficit / self.rate
        deadline = time.monotonic() + sleep_s
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise TransferCancelled("用户取消")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.05, remaining))


def _throttled_blocksize(limiter: Optional[TokenBucket]) -> int:
    """v6 P1-1: with a speed limit, one callback chunk should cost at
    most ~1 s of transfer — otherwise a single limiter.wait() sleeps
    for minutes even though it is interruptible now. Without a limit
    the full 1 MB block is used, as before."""
    if limiter is None:
        return BUFFER_SIZE
    return max(8192, min(BUFFER_SIZE, int(limiter.rate)))


class _InterruptibleSocket:
    """v7 M1: wraps a real data socket so a stalled recv/send can be
    interrupted without waiting out the socket timeout (up to 60 s).

    recv/send wait in select() slices of <=100 ms, checking two
    events on every slice: the task's cancel event (user cancel /
    pause -> TransferCancelled) and the engine watchdog's stall
    event (no progress for stall_timeout_seconds -> a
    ConnectionResetError, so the engine retries the attempt as a
    disconnection instead of cancelling the task). The socket's own
    timeout is preserved as an overall deadline. Every other
    attribute (fileno, makefile, shutdown, ...) delegates to the
    wrapped socket, and the object works as a context manager the
    way ftplib's ``with self.transfercmd(...) as conn`` expects.
    ``on_progress`` (optional) is called with the byte count of
    every partial send / receive, so the watchdog can see progress
    inside one large block instead of only at block boundaries.
    """

    _SLICE_SECONDS = 0.1

    def __init__(self, sock, cancel_event=None, stall_event=None,
                 on_progress=None):
        self._sock = sock
        self._cancel_event = cancel_event
        self._stall_event = stall_event
        self._on_progress = on_progress

    def _check_events(self) -> None:
        if (self._cancel_event is not None
                and self._cancel_event.is_set()):
            raise TransferCancelled("用户取消")
        if (self._stall_event is not None
                and self._stall_event.is_set()):
            raise ConnectionResetError("数据传输停滞，连接已中断")

    def _bump(self, nbytes: int) -> None:
        if nbytes and self._on_progress is not None:
            try:
                self._on_progress(nbytes)
            except Exception:
                pass

    def _wait(self, want_read: bool) -> None:
        """Wait until the socket is readable / writable, or an event
        fires, or the socket's own timeout expires."""
        timeout = self._sock.gettimeout()
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            self._check_events()
            wait = self._SLICE_SECONDS
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout("timed out")
                wait = min(wait, remaining)
            if want_read:
                ready, _, _ = select.select([self._sock], [], [], wait)
            else:
                ready, _, _ = select.select([], [self._sock], [], wait)
            if ready:
                return
            if deadline is not None and time.monotonic() >= deadline:
                raise socket.timeout("timed out")

    def recv(self, nbytes: int, flags: int = 0) -> bytes:
        self._wait(want_read=True)
        self._check_events()
        data = self._sock.recv(nbytes, flags)
        self._bump(len(data))
        return data

    def recv_into(self, buffer, nbytes: int = 0, flags: int = 0) -> int:
        self._wait(want_read=True)
        self._check_events()
        n = self._sock.recv_into(buffer, nbytes, flags)
        self._bump(n)
        return n

    def send(self, data, flags: int = 0) -> int:
        self._wait(want_read=False)
        self._check_events()
        sent = self._sock.send(data, flags)
        self._bump(sent)
        return sent

    def sendall(self, data, flags: int = 0) -> None:
        view = memoryview(data)
        while view:
            self._wait(want_read=False)
            self._check_events()
            sent = self._sock.send(view, flags)
            if sent == 0:
                raise ConnectionResetError("connection closed while sending")
            self._bump(sent)
            view = view[sent:]

    def makefile(self, *args, **kwargs):
        return self._sock.makefile(*args, **kwargs)

    def close(self):
        return self._sock.close()

    def shutdown(self, *args, **kwargs):
        return self._sock.shutdown(*args, **kwargs)

    def settimeout(self, *args, **kwargs):
        return self._sock.settimeout(*args, **kwargs)

    def gettimeout(self):
        return self._sock.gettimeout()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            self._sock.close()
        except Exception:
            pass
        return False

    def __getattr__(self, name):
        return getattr(self._sock, name)


def wrap_socket_interruptible(sock, cancel_event, stall_event=None,
                              on_progress=None):
    """v7 M1: wrap a data socket so a stalled transfer can be
    interrupted. ``cancel_event`` set -> the next recv/send raises
    TransferCancelled; ``stall_event`` set (engine watchdog) -> the
    next recv/send raises ConnectionResetError. ``on_progress`` is
    called with the byte count of every partial send / receive.
    Returns the wrapped socket (a plain-socket stand-in)."""
    return _InterruptibleSocket(sock, cancel_event, stall_event,
                                on_progress)


def _is_not_supported_error(exc: BaseException) -> bool:
    """True when an FTP error means "this command is not supported"
    (500/501/502/504), as opposed to "understood, but failed"."""
    text = str(exc)
    return bool(re.search(r"(?:^|[\s(])(?:500|501|502|504)(?![0-9])", text))


def _is_not_found_error(exc: BaseException) -> bool:
    """True when an FTP error means "no such file" (550) — the command
    itself was understood, only the probe target does not exist."""
    text = str(exc)
    return bool(re.search(r"(?:^|[\s(])550(?![0-9])", text))


class FTPConnection:
    def __init__(self, device: Device):
        self.device = device
        self.ftp: Optional[ftplib.FTP] = None
        # Short control-plane operations (connect / cwd / list / rename /
        # size) take this lock. The DATA transfer itself does NOT hold
        # it (audit #2): a cancelling thread must be able to shut the
        # socket down while storbinary/retrbinary is blocked.
        self.lock = threading.RLock()
        self.last_error = ""
        self.server_banner = ""
        self.system_name = ""
        self.last_activity_at = 0.0
        self.transfer_active = threading.Event()
        # Thread currently owning a transfer on this connection, if any.
        # connect()/close() refuse to disturb another thread's transfer.
        self._transfer_owner: Optional[int] = None
        self._abort_requested = False
        # v5 S1: set by upload()/download() after each transfer — True
        # only when the final size was actually verified against the
        # server. False means "not verified" (e.g. SIZE unsupported),
        # not "failed". The engine copies these to task.verified.
        self.last_upload_verified = True
        self.last_download_verified = True
        # v5 §2.11: True when the last list_recursive() stopped early
        # (file-count or depth limit) — the UI must tell the user the
        # listing is incomplete instead of silently dropping files.
        self.list_truncated = False
        # v5 M10: optional shared TokenBucket (set by the engine via
        # set_speed_limit, or passed per call). None = unlimited.
        self.rate_limiter: Optional[TokenBucket] = None
        # v7 M1: bytes moved through the interruptible data socket of
        # the current transfer (bumped per partial send / receive).
        # The engine watchdog reads it so a slow-but-moving transfer
        # is never mistaken for a stalled one.
        self._watchdog_bytes = 0
        # v7 M6: set when a "newer" policy had to degrade to "rename"
        # because the remote timestamp could not be read; the engine
        # logs it and the UI may show it as a hint.
        self.last_policy_degraded = ""
        # v6 M3: server capability cache — True / False once probed,
        # None while unknown. probe_capabilities() fills it after
        # connect(); _remote_size / _remote_mtime / list_files consult
        # it so a command the server does not support is never issued
        # twice. Unknown (None) always means "try it, find out".
        self.capabilities: dict = {
            "size": None, "mdtm": None, "mlsd": None, "rest": None,
        }

    def probe_capabilities(self) -> dict:
        """Probe SIZE / MDTM / MLSD / REST support once, cache it.

        FEAT is tried first (one round trip): a feature listed there
        is supported. When FEAT fails or is silent, SIZE and MDTM are
        probed individually against a name that does not exist — a
        "550 not found" proves the command is UNDERSTOOD (only
        500/501/502/504 mean "not supported"). MLSD is probed by
        pulling one entry. REST cannot be probed without a transfer,
        so it stays None unless FEAT lists "REST STREAM". Never
        raises: any failure just leaves the entry unknown.
        """
        if self.ftp is None:
            return dict(self.capabilities)
        feats = set()
        try:
            reply = self.ftp.sendcmd("FEAT")
            for line in str(reply or "").splitlines():
                feats.add(line.strip().upper())
        except Exception:
            feats = set()
        # v6 M3: only trust FEAT when the reply really is one (211…).
        # Some servers answer any unknown command with a SYST-style
        # "215 …" line — treating that as a feature list would mark
        # every command unsupported. When FEAT is absent or junk,
        # fall through to the individual probes below.
        # v7 R2: FEAT is only trusted for POSITIVE answers. Plenty of
        # phone / embedded servers list one or two features (e.g.
        # only UTF8) while SIZE / MDTM actually work — RFC 3659 only
        # requires listing extensions, never "unlisted = unsupported".
        # A feature that IS listed is marked True; anything unlisted
        # stays None and is probed individually below. The old code
        # marked every unlisted feature False and returned early,
        # which silently disabled verification, skip-compare and the
        # M2 resume guard on such servers.
        if feats and any(f.startswith("211") for f in feats):
            if "SIZE" in feats:
                self.capabilities["size"] = True
            if "MDTM" in feats:
                self.capabilities["mdtm"] = True
            if "MLSD" in feats:
                self.capabilities["mlsd"] = True
            if "REST STREAM" in feats or "REST" in feats:
                self.capabilities["rest"] = True
        if self.capabilities.get("size") is None:
            self.capabilities["size"] = self._probe_command_known(
                lambda: self.ftp.size("__winftpx_probe__"))
        if self.capabilities.get("mdtm") is None:
            self.capabilities["mdtm"] = self._probe_command_known(
                lambda: self.ftp.sendcmd("MDTM __winftpx_probe__"))
        if self.capabilities.get("mlsd") is None:
            try:
                next(iter(self.ftp.mlsd()))
                self.capabilities["mlsd"] = True
            except StopIteration:
                self.capabilities["mlsd"] = True  # empty dir, MLSD works
            except Exception as exc:
                if _is_not_supported_error(exc):
                    self.capabilities["mlsd"] = False
                # Any other error (e.g. empty root listing quirk)
                # leaves it unknown — list_files will find out.
        return dict(self.capabilities)

    @staticmethod
    def _probe_command_known(action) -> Optional[bool]:
        """True when the server understands the command (even if the
        probe target does not exist), False when it answers
        500/501/502/504, None when the answer cannot be classified."""
        try:
            action()
            return True
        except Exception as exc:
            if _is_not_supported_error(exc):
                return False
            if _is_not_found_error(exc):
                return True
            return None

    @property
    def connected(self) -> bool:
        return self.ftp is not None

    @property
    def is_busy(self) -> bool:
        return self.transfer_active.is_set()

    def _touch(self):
        self.last_activity_at = time.monotonic()

    def _bump_watchdog_bytes(self, nbytes: int) -> None:
        """v7 M1: count bytes moved through the interruptible data
        socket of the current transfer (called from the transfer
        thread only; the engine watchdog only reads it)."""
        self._watchdog_bytes += nbytes

    def _is_transfer_owner(self) -> bool:
        return (self.transfer_active.is_set()
                and self._transfer_owner == threading.get_ident())

    # -- cancel -----------------------------------------------------------
    def request_abort(self) -> None:
        """Unblock a stalled transfer from another thread (audit #2).

        Shuts the control socket down; the transfer thread's blocked
        storbinary/retrbinary then raises, notices the cancel event
        and resets the connection. Never takes ``self.lock``.
        """
        self._abort_requested = True
        ftp = self.ftp
        if ftp is None:
            return
        try:
            sock = getattr(ftp, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            ftp.close()
        except Exception:
            pass

    def _reset_after_cancel(self) -> bool:
        """Close + reconnect after a cancel, before any cleanup (#3).

        Returns True when a fresh connection is available for cleanup.
        """
        self._abort_requested = False
        try:
            self.close()
        except Exception:
            pass
        try:
            self.connect()
            return True
        except Exception as exc:
            debug_log(f"取消后重连失败，跳过清理: {exc!r}")
            return False

    # -- connect --------------------------------------------------------
    def connect(self) -> bool:
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输，无法重连")
        with self.lock:
            self.close()
            ftp = ftplib.FTP()
            try:
                debug_log(f"正在连接 {self.device.host}:{self.device.port} ...")
                ftp.connect(self.device.host, self.device.port, timeout=CONNECT_TIMEOUT)
                try:
                    ftp.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except Exception as e:
                    debug_log(f"设置 TCP_NODELAY 失败: {e}")
                # v5 M1: use the device's account when one is set,
                # anonymous otherwise. The password is never logged.
                if self.device.username:
                    ftp.login(self.device.username, self.device.password)
                else:
                    ftp.login("anonymous", "anonymous@example.com")
                ftp.encoding = "utf-8"
                ftp.timeout = COMMAND_TIMEOUT
                try:
                    ftp.set_pasv(True)
                except Exception:
                    pass
                self.ftp = ftp
                self._abort_requested = False
                # v6 M3: a fresh connection means fresh capabilities.
                self.capabilities = {k: None for k in self.capabilities}
                self.server_banner = getattr(ftp, "welcome", "") or ""
                try:
                    self.system_name = ftp.sendcmd("SYST")
                except Exception:
                    self.system_name = ""
                # v6 P2-5: a phone that cannot create REMOTE_ROOT
                # (different path, read-only server) must not make
                # the whole device unconnectable — log it and defer
                # directory creation to the first real transfer /
                # listing, which will surface a clear error then.
                try:
                    self.ensure_remote_root()
                except Exception as root_exc:
                    debug_log(f"远程根目录创建失败，连接继续（稍后重试）: {root_exc!r}")
                # v6 M3: probe server capabilities once per connection.
                try:
                    self.probe_capabilities()
                except Exception as exc:
                    debug_log(f"能力探测失败（按未知处理）: {exc!r}")
                self.last_error = ""
                self._touch()
                # v5 M9: remember when this device was last seen
                # online (the UI persists it via the debounced save).
                self.device.last_seen = time.strftime(
                    "%Y-%m-%d %H:%M", time.localtime())
                debug_log(f"连接成功: {self.device.host}:{self.device.port}")
                return True
            except Exception as e:
                debug_log(f"连接失败: {self.device.host}:{self.device.port} 错误: {e}")
                self.close()
                raise

    def ensure_connected(self, force_health_check: bool = False) -> bool:
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            # Another thread owns a transfer on this connection; the
            # connection is alive by definition — do not touch it.
            return True
        with self.lock:
            if self.ftp is None:
                return self.connect()
            idle_for = time.monotonic() - self.last_activity_at
            if not force_health_check and idle_for < CONNECTION_HEALTH_TTL_SECONDS:
                return True
            try:
                self.ftp.voidcmd("NOOP")
                self._touch()
                return True
            except Exception as exc:
                debug_log(f"NOOP 失败，尝试重连: {exc!r}")
                self.close()
                return self.connect()

    def _ensure_dir_parts(self, absolute_dir: str) -> None:
        """Create nested directories for an absolute remote path."""
        assert self.ftp is not None
        try:
            self.ftp.cwd(absolute_dir)
            return
        except Exception:
            pass
        parts = [p for p in absolute_dir.split("/") if p]
        current = ""
        for part in parts:
            current += "/" + part
            try:
                self.ftp.cwd(current)
            except Exception:
                try:
                    self.ftp.mkd(current)
                except Exception as e:
                    debug_log(f"创建目录失败: {current} 错误: {e}")
                # mkd may have failed because another client created it;
                # cwd() will tell us for real — and its failure propagates
                # with a clear error instead of being swallowed.
                self.ftp.cwd(current)

    def ensure_remote_root(self) -> None:
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            self._ensure_dir_parts(REMOTE_ROOT)

    def ensure_remote_dir(self, remote_dir: str) -> str:
        """Create a directory (possibly nested) under REMOTE_ROOT.

        ``remote_dir`` is a '/'-separated path relative to the root,
        e.g. "照片/2026" or "新建文件夹". Returns the absolute remote
        directory with a trailing '/'. Used by folder uploads and by
        the engine's create_remote_folder().

        v8 P3-3: same busy entry check as the other control methods —
        without it an MKD could interleave with another thread's data
        transfer on this connection (ftplib would read the wrong
        reply). upload()'s prepare phase calls this as the transfer
        owner, so it passes the check.
        """
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输，无法创建远程目录")
        rel = normalise_remote_rel_path(remote_dir, REMOTE_ROOT)
        if not rel:
            self.ensure_remote_root()
            return REMOTE_ROOT
        absolute = REMOTE_ROOT + rel + "/"
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            self._ensure_dir_parts(absolute)
            self._touch()
        return absolute

    @staticmethod
    def temp_name_for(device_id: str, final_rel: str, local_path,
                      task_id: str = "") -> str:
        """Deterministic temp name for an upload (v5 §2.1 key: the
        temp is keyed by device + remote + local + task so two
        concurrent uploads of the same file never share one). The
        engine uses it to clean up a task's server temp (v6 M1)
        without re-running an upload."""
        key_src = (f"{device_id}|{final_rel}|{local_path}|{task_id}"
                   if task_id else f"{device_id}|{final_rel}|{local_path}")
        temp_key = uuid.uuid5(uuid.NAMESPACE_URL, key_src).hex[:8]
        stem = final_rel.rsplit("/", 1)[-1]
        return f"{stem}.{temp_key}{TEMP_SUFFIX}"

    def rename(self, remote_old: str, remote_new: str) -> None:
        """Rename a remote file or directory (RNFR then RNTO, v4).

        Both paths are '/'-separated, relative to REMOTE_ROOT or
        absolute under it. The ftplib error propagates on failure —
        it is never swallowed, so the UI can show the server's
        reason. Renaming the remote root is refused.
        """
        old_rel = normalise_remote_rel_path(remote_old, REMOTE_ROOT)
        new_rel = normalise_remote_rel_path(remote_new, REMOTE_ROOT)
        if not old_rel or not new_rel:
            raise ValueError("重命名路径无效（不能是远程根目录）")
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输，无法重命名")
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            self.ftp.cwd(REMOTE_ROOT)
            self.ftp.rename(old_rel, new_rel)
            self._touch()
            debug_log(f"已重命名远程: {old_rel} -> {new_rel}")

    def move_remote(self, remote_old: str, remote_new: str) -> None:
        """Move a remote file or directory to another folder (v6 M5).

        RNFR/RNTO across directories — the new path may be in a
        different folder; the parent directory is created first.
        Both paths are '/'-separated, relative to REMOTE_ROOT or
        absolute under it. Moving the remote root is refused.
        """
        old_rel = normalise_remote_rel_path(remote_old, REMOTE_ROOT)
        new_rel = normalise_remote_rel_path(remote_new, REMOTE_ROOT)
        if not old_rel or not new_rel:
            raise ValueError("移动路径无效（不能是远程根目录）")
        if old_rel == new_rel:
            return
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输，无法移动")
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            parent = new_rel.rsplit("/", 1)[0] if "/" in new_rel else ""
            if parent:
                self.ensure_remote_dir(parent)
            self.ftp.cwd(REMOTE_ROOT)
            self.ftp.rename(old_rel, new_rel)
            self._touch()
            debug_log(f"已移动远程: {old_rel} -> {new_rel}")

    def search_remote(self, query: str,
                      root: str = REMOTE_ROOT,
                      match_path: bool = False) -> Tuple[List[RemoteFile], bool]:
        """v6 M6: search the whole remote tree by file name.

        Walks with list_recursive() and matches the query as a
        case-insensitive substring of the file NAME (not the path).
        v7 S7: with ``match_path=True`` the query is matched against
        the full relative path (``display_path``), so directory names
        count too. Returns (matches, truncated) — truncated is True
        when list_recursive() stopped early, so the UI can warn that
        the results may be incomplete.
        """
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输，无法搜索")
        needle = str(query or "").strip().lower()
        if not needle:
            return ([], False)
        files = self.list_recursive(root)
        if match_path:
            matches = [f for f in files
                       if needle in f.display_path.lower()]
        else:
            matches = [f for f in files if needle in f.name.lower()]
        return matches, self.list_truncated

    def folder_size(self, rel: str) -> Tuple[int, bool]:
        """v7 M4: total size of a remote folder (recursive), plus a
        truncated flag. ``rel`` is relative to REMOTE_ROOT ("" = the
        root itself). Sums list_recursive(); when the walk stopped
        early (file-count / depth limit) ``truncated`` is True and the
        UI must show "约 X（未计全）" instead of a precise number.
        Raises when the listing itself fails.
        """
        folder_rel = normalise_remote_rel_path(rel, REMOTE_ROOT)
        target = REMOTE_ROOT + (folder_rel + "/" if folder_rel else "")
        files = self.list_recursive(target)
        return sum(f.size for f in files), self.list_truncated

    def find_empty_folders(self, rel: str = "") -> List[str]:
        """v8 M3: empty folders under ``rel`` ("" = the remote root),
        as '/'-separated paths relative to REMOTE_ROOT.

        "Empty" means the folder holds no files anywhere in its
        subtree — a folder that contains only empty folders DOES
        count ("只含空目录的才算"). The result is ordered deepest
        first, so the UI can delete in list order in one pass (RMD
        fails on a non-empty directory, so a parent is only deleted
        after its empty children are gone) and then re-scan if it
        wants to confirm. The queried folder itself is never
        reported. A truncated walk sets ``self.list_truncated`` and
        the result stays sound: folders whose subtree was not fully
        explored are never reported empty. Raises when the listing
        itself fails.
        """
        root_rel = normalise_remote_rel_path(rel, REMOTE_ROOT)
        self.list_truncated = False
        all_dirs: set = set()
        file_ancestors: set = set()
        unexplored: set = set()
        file_count = 0
        stack = [root_rel]
        seen = set()
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            if current.count("/") >= _MAX_RECURSIVE_DEPTH:
                self.list_truncated = True
                unexplored.add(current)
                continue
            entries = self.list_files(
                REMOTE_ROOT + (current + "/" if current else ""))
            for entry in entries:
                if entry.is_dir:
                    all_dirs.add(entry.rel_path)
                    stack.append(entry.rel_path)
                else:
                    file_count += 1
                    parts = entry.rel_path.split("/")[:-1]
                    for i in range(1, len(parts) + 1):
                        file_ancestors.add("/".join(parts[:i]))
            if file_count >= _MAX_RECURSIVE_FILES:
                self.list_truncated = True
                unexplored.update(stack)
                break
        empty = [d for d in all_dirs
                 if d not in file_ancestors
                 and not any(d == u or u.startswith(d + "/")
                             for u in unexplored)]
        return sorted(empty, key=lambda d: (-d.count("/"), d.lower()))

    def free_space(self) -> Optional[int]:
        """v6 S1: phone free space in bytes, or None when unknown.

        Best-effort only: tries "SITE DF" then "STAT" and parses a
        "<number> <unit> free/available" fragment. Most phone FTP
        servers answer neither — None is the honest answer then, and
        the UI shows "未知". Never invents a number.

        v7 E: refuses to run while another thread owns a transfer
        (a STAT sent mid-transfer could interleave with the data
        connection's replies, same family as R6).
        """
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输，无法查询剩余空间")
        if self.ftp is None:
            return None
        for cmd in ("SITE DF", "STAT"):
            try:
                reply = self.ftp.sendcmd(cmd)
            except Exception:
                continue
            free = _parse_free_space(str(reply or ""))
            if free is not None:
                return free
        return None

    def delete_temp_file(self, name: str,
                         remote_dir: str = REMOTE_ROOT) -> None:
        """Delete one server temp file (v6 M1: stale-temp expiry,
        per-task cleanup). ``name`` is the bare temp file name inside
        ``remote_dir``. A temp that is already gone is not an error;
        any other failure propagates so the caller can log it."""
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输，无法删除临时文件")
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            self.ftp.cwd(remote_dir)
            try:
                self.ftp.delete(name)
            except Exception as exc:
                if _is_not_found_error(exc):
                    return
                raise
            self._touch()

    def delete_remote(self, remote_path: str, is_dir: bool = False) -> None:
        """Delete a remote file (DELE) or an empty directory (RMD).

        UX v3: only files and EMPTY directories can be deleted; RMD on
        a non-empty directory fails and the error propagates so the UI
        can explain it. Deleting the remote root is refused.
        """
        rel = normalise_remote_rel_path(remote_path, REMOTE_ROOT)
        if not rel:
            raise ValueError("不能删除远程根目录")
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输，无法删除")
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            self.ftp.cwd(REMOTE_ROOT)
            if is_dir:
                self.ftp.rmd(rel)
            else:
                self.ftp.delete(rel)
            self._touch()
            debug_log(f"已删除远程{'目录' if is_dir else '文件'}: {rel}")

    # -- listing --------------------------------------------------------
    def list_files(self, remote_dir: str = REMOTE_ROOT) -> List[RemoteFile]:
        """List one remote directory.

        v5 C1/M5: when MLSD, LIST and NLST ALL fail, this raises
        RuntimeError("远程列表…") instead of returning [] — the caller
        must be able to tell "the listing failed" apart from "the
        directory is empty". An empty directory still returns [].
        """
        rel_dir = normalise_remote_rel_path(remote_dir, REMOTE_ROOT)
        target = REMOTE_ROOT + (rel_dir + "/" if rel_dir else "")
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输，无法列出远程文件")
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            self.ftp.cwd(target)
            errors = []
            # MLSD: collect into a scratch list first; if it raises
            # mid-iteration the partial results are discarded (#9)
            # instead of being duplicated by the LIST fallback.
            # v6 M3: when the capability cache already knows MLSD is
            # unsupported, skip it and go straight to LIST.
            if self.capabilities.get("mlsd") is not False:
                try:
                    mlsd_files: List[RemoteFile] = []
                    for name, facts in self.ftp.mlsd():
                        if name in (".", ".."):
                            continue
                        typ = facts.get("type", "file")
                        if typ in ("cdir", "pdir"):
                            continue
                        try:
                            size = int(facts.get("size", "0") or 0)
                        except ValueError:
                            size = 0
                        rel_path = f"{rel_dir}/{name}" if rel_dir else name
                        mlsd_files.append(RemoteFile(
                            name=name, size=size, modified=facts.get("modify", ""),
                            is_dir=(typ == "dir"), rel_path=rel_path))
                    self._touch()
                    return sorted(mlsd_files,
                                  key=lambda x: (not x.is_dir, x.name.lower()))
                except Exception as e:
                    errors.append(f"MLSD: {e}")
                    debug_log(f"MLSD 失败: {e}，回退到 LIST 解析")
            else:
                errors.append("MLSD: 已知不支持（能力缓存）")
            files: List[RemoteFile] = []
            try:
                lines: List[str] = []
                self.ftp.retrlines("LIST", lines.append)
                for line in lines:
                    parsed = _parse_list_line(line)
                    if parsed:
                        if rel_dir:
                            parsed.rel_path = f"{rel_dir}/{parsed.name}"
                        else:
                            parsed.rel_path = parsed.name
                        files.append(parsed)
                self._touch()
                return sorted(files, key=lambda x: (not x.is_dir, x.name.lower()))
            except Exception as e:
                errors.append(f"LIST: {e}")
                debug_log(f"LIST 失败: {e}，回退到 NLST")
            # NLST last resort. SIZE fails on directories, so a SIZE
            # failure is followed by a cwd probe to tell a directory
            # from a file (v5 audit §2.11) — the probe restores cwd.
            try:
                for raw in self.ftp.nlst():
                    name = os.path.basename(raw.rstrip("/"))
                    if not name or name in (".", ".."):
                        continue
                    is_dir = False
                    try:
                        size = self.ftp.size(name) or 0
                    except Exception:
                        try:
                            self.ftp.cwd(name)
                            is_dir = True
                            size = 0
                            self.ftp.cwd(target)
                        except Exception:
                            size = 0
                    rel_path = f"{rel_dir}/{name}" if rel_dir else name
                    files.append(RemoteFile(name=name, size=int(size),
                                            modified="", is_dir=is_dir,
                                            rel_path=rel_path))
            except Exception as e2:
                errors.append(f"NLST: {e2}")
                debug_log(f"NLST 也失败: {e2}")
                # v5 C1: all three listing routes failed — the caller
                # must NOT mistake this for an empty directory.
                raise RuntimeError(
                    "远程列表加载失败：MLSD、LIST、NLST 均失败（"
                    + "；".join(errors) + "）") from e2
            self._touch()
            return sorted(files, key=lambda x: (not x.is_dir, x.name.lower()))

    def list_recursive(self, remote_dir: str = REMOTE_ROOT) -> List[RemoteFile]:
        """Recursively list a remote directory (files only).

        Each returned RemoteFile has ``rel_path`` relative to
        ``remote_dir``'s parent (i.e. to REMOTE_ROOT when called with
        the default). Symlink cycles are prevented with a visited set;
        depth and file count are bounded. When a bound stops the walk
        early, ``self.list_truncated`` is set True so the caller can
        tell the user the listing is incomplete (v5 audit §2.11).
        """
        self.list_truncated = False
        root_rel = normalise_remote_rel_path(remote_dir, REMOTE_ROOT)
        result: List[RemoteFile] = []
        seen: set = set()
        stack = [root_rel]
        while stack:
            rel = stack.pop()
            if rel in seen:
                continue
            seen.add(rel)
            if rel.count("/") >= _MAX_RECURSIVE_DEPTH:
                self.list_truncated = True
                debug_log(f"递归列出：目录深度达到上限 {_MAX_RECURSIVE_DEPTH}，"
                          f"跳过 {rel}")
                continue
            entries = self.list_files(REMOTE_ROOT + (rel + "/" if rel else ""))
            for entry in entries:
                if entry.is_dir:
                    stack.append(entry.rel_path)
                else:
                    result.append(entry)
                if len(result) >= _MAX_RECURSIVE_FILES:
                    self.list_truncated = True
                    debug_log(f"递归列出达到上限 {_MAX_RECURSIVE_FILES} 个文件，停止")
                    return sorted(result, key=lambda x: x.rel_path.lower())
        return sorted(result, key=lambda x: x.rel_path.lower())

    def _remote_names(self, remote_dir: str = REMOTE_ROOT) -> set:
        """One listing, reused for existence / unique-name checks."""
        return {f.name for f in self.list_files(remote_dir)}

    def remote_exists(self, name: str, names: Optional[set] = None,
                      remote_dir: str = REMOTE_ROOT) -> bool:
        """``name`` may be a bare filename or a '/'-separated path
        relative to REMOTE_ROOT (e.g. "照片/a.jpg").

        v5 audit §2.7: the SIZE probe must not change cwd (the old
        code did ``cwd(REMOTE_ROOT)`` first, so a caller uploading
        into a subdirectory would then STOR its temp into the root).

        v6 P0-1: the old code then probed the RELATIVE path — but
        SIZE resolves relative to the CURRENT cwd, and callers
        (unique_remote_name) run with cwd already inside the target
        subdirectory, so "照片/a.txt" was probed as
        "照片/照片/a.txt" and always reported "not there". The probe
        now uses the ABSOLUTE path (REMOTE_ROOT + rel), which is
        correct regardless of cwd.
        """
        if names is not None:
            return name in names
        rel = normalise_remote_rel_path(name, REMOTE_ROOT)
        if not rel:
            return False
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            # v7 E: "busy" is not "absent" — the old silent False
            # could make unique_remote_name hand out a name that is
            # actually taken. Callers that must not disturb a live
            # transfer catch this RuntimeError.
            raise RuntimeError("连接正忙于传输，无法确认文件是否存在")
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            # v6 M3: go through _remote_size (absolute probe, honours
            # the capability cache) instead of issuing SIZE directly —
            # a known-unsupported SIZE must not be re-sent on every
            # existence check.
            if self._remote_size(REMOTE_ROOT + rel) is not None:
                return True
            if self.capabilities.get("size") is False:
                # SIZE is unsupported, so None means "unknown", not
                # "absent" — fall back to the parent listing.
                parent_rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
                parent_dir = REMOTE_ROOT + (parent_rel + "/"
                                            if parent_rel else "")
                try:
                    return (rel.rsplit("/", 1)[-1]
                            in self._remote_names(parent_dir))
                except Exception:
                    return False
            return False

    def unique_remote_name(self, filename: str, names: Optional[set] = None,
                           remote_dir: str = REMOTE_ROOT) -> str:
        # A filename that itself contains a directory part is split so
        # uniqueness is always decided inside one directory.
        if "/" in filename:
            sub, filename = filename.rsplit("/", 1)
            base_dir = normalise_remote_rel_path(remote_dir, REMOTE_ROOT)
            remote_dir = (f"{base_dir}/{sub}" if base_dir else sub)
        if names is None:
            try:
                names = self._remote_names(remote_dir)
            except Exception:
                # Audit #10: listing failure must not make upload
                # impossible — fall back to per-candidate SIZE probes.
                names = None
        stem, ext = Path(filename).stem, Path(filename).suffix
        if filename.endswith(ext) and ext:
            stem = filename[: -len(ext)]
        candidate, index = filename, 1
        if names is not None:
            while candidate in names:
                candidate = f"{stem} ({index}){ext}"
                index += 1
            return candidate
        dir_rel = normalise_remote_rel_path(remote_dir, REMOTE_ROOT)
        while True:
            probe = f"{dir_rel}/{candidate}" if dir_rel else candidate
            if not self.remote_exists(probe):
                return candidate
            candidate = f"{stem} ({index}){ext}"
            index += 1
            if index > 1000:
                raise IOError(f"无法为 {filename} 生成唯一名称")

    # -- upload / download ----------------------------------------------
    def remote_size(self, name: str) -> Optional[int]:
        # v6 integration fix: trash_backup calls the public name;
        # _remote_size is the cached implementation.
        # v7 R3: the probe is always issued against the ABSOLUTE path
        # (REMOTE_ROOT + rel) — a relative path would resolve against
        # whatever cwd the UI last left the connection in, so a
        # size probed from inside a subdirectory came back wrong
        # (or 0) in the common browse-then-delete flow.
        rel = normalise_remote_rel_path(name, REMOTE_ROOT)
        if not rel:
            return None
        return self._remote_size(REMOTE_ROOT + rel)

    def _remote_size(self, name: str) -> Optional[int]:
        # v6 M3: when the capability cache already knows SIZE is
        # unsupported, do not issue the command again.
        if self.capabilities.get("size") is False:
            return None
        # v7 D-P2-1: the old bare assert crashed callers (trash size
        # probe) when no connection was established yet; "no
        # connection" simply means "unknown size" here.
        if self.ftp is None:
            return None
        try:
            size = self.ftp.size(name)
            return int(size) if size is not None else None
        except Exception:
            return None

    def _remote_mtime(self, name: str) -> Optional[float]:
        """MDTM probe for one remote file, epoch seconds or None when
        the server does not support it. Best-effort only."""
        # v6 M3: known-unsupported MDTM is never re-issued.
        if self.capabilities.get("mdtm") is False:
            return None
        # v7 D-P2-1: same as _remote_size — no connection means
        # "unknown", not a crash.
        if self.ftp is None:
            return None
        try:
            reply = self.ftp.sendcmd(f"MDTM {name}")
            match = re.search(r"(\d{14})", str(reply or ""))
            if not match:
                return None
            return parse_remote_time(match.group(1))
        except Exception:
            return None

    def _remote_mtime_candidates(self, name: str) -> List[float]:
        """All plausible readings of a remote file's MDTM timestamp
        (v6 P2-1: UTC and local — servers disagree about which one
        they send). Empty when MDTM is unavailable."""
        if self.capabilities.get("mdtm") is False:
            return []
        if self.ftp is None:
            return []
        try:
            reply = self.ftp.sendcmd(f"MDTM {name}")
            match = re.search(r"(\d{14})", str(reply or ""))
            if not match:
                return []
            return parse_remote_time_candidates(match.group(1))
        except Exception:
            return []

    def remote_mtime(self, name: str) -> Optional[float]:
        """Public wrapper for _remote_mtime (engine use: M2 resume
        guard, M1 stale-temp cleanup). ``name`` is relative to
        REMOTE_ROOT (or absolute under it); the probe is always
        issued against the absolute path (v7 R3, same fix as
        remote_size). The caller must have connected already;
        without a connection this returns None."""
        rel = normalise_remote_rel_path(name, REMOTE_ROOT)
        if not rel:
            return None
        return self._remote_mtime(REMOTE_ROOT + rel)

    def remote_mtime_candidates(self, name: str) -> List[float]:
        """v8 A3: public wrapper for _remote_mtime_candidates — all
        plausible readings of a remote file's MDTM timestamp (UTC and
        local; [] when MDTM is unavailable). The engine's download
        "newer" gate uses this (fresh on every attempt) instead of
        the single UTC reading remote_mtime() returns. Same absolute
        -path rule as remote_mtime (v7 R3)."""
        rel = normalise_remote_rel_path(name, REMOTE_ROOT)
        if not rel:
            return []
        return self._remote_mtime_candidates(REMOTE_ROOT + rel)

    def _compare_remote(self, filename: str, local_size: int,
                        local_mtime: float,
                        target_dir: str = REMOTE_ROOT) -> str:
        """Compare a local file with the remote one of the same name.

        Returns "identical" (same size, and same mtime when a
        timestamp is available), "different", "absent",
        "exists_unverified" (the name is listed but its size/mtime
        could not be read — e.g. SIZE is unsupported — so the content
        cannot be judged), or "unknown" (neither listing nor SIZE
        could say anything at all).
        """
        remote_size = self._remote_size(filename)
        if remote_size is None:
            try:
                names = self._remote_names(target_dir)
            except Exception:
                return "unknown"  # listing failed too; cannot judge
            return "exists_unverified" if filename in names else "absent"
        if remote_size != local_size:
            return "different"
        # Same size: compare mtime when one is available. The
        # tolerance depends on the timestamp's precision: MDTM / MLSD
        # are second-accurate (2 s), LIST "YYYY-MM-DD HH:MM" is
        # minute-accurate (120 s). A loose tolerance on a precise
        # clock would skip a file the user changed minutes ago.
        # v6 P2-1: a remote timestamp may be UTC or local time (phone
        # servers disagree) — try every reading; any one within
        # tolerance means "same".
        candidates = self._remote_mtime_candidates(filename)
        tolerance = _MTIME_TOLERANCE_PRECISE_SECONDS
        if not candidates:
            try:
                for entry in self.list_files(target_dir):
                    if entry.name == filename:
                        candidates = parse_remote_time_candidates(
                            entry.modified)
                        if (entry.modified
                                and re.fullmatch(r"\d{14}",
                                                 entry.modified.strip())):
                            tolerance = _MTIME_TOLERANCE_PRECISE_SECONDS
                        else:
                            tolerance = _MTIME_TOLERANCE_SECONDS
                        break
            except Exception:
                candidates = []
        if not candidates or not local_mtime:
            # Size match is the best evidence available.
            return "identical"
        if any(abs(c - local_mtime) <= tolerance for c in candidates):
            return "identical"
        return "different"

    def _skip_verdict(self, filename: str, local_size: int,
                      local_path: Path,
                      target_dir: str = REMOTE_ROOT) -> str:
        """v5 M8: decide what the 'skip' policy does for this file.

        "skip" (remote content is identical), "skip_unverified" (it
        exists but its content could not be judged at all — v6 P2-2:
        still skipped, but the caller must NOT call it "未改动" or
        mark it verified), "changed" (it exists but differs — the
        caller uploads it under the rename policy instead of silently
        dropping the new version), "absent" (nothing there, or
        nothing could be confirmed — upload normally).
        """
        try:
            local_mtime = Path(local_path).stat().st_mtime
        except OSError:
            local_mtime = 0.0
        verdict = self._compare_remote(filename, local_size, local_mtime,
                                       target_dir)
        if verdict == "identical":
            return "skip"
        if verdict == "exists_unverified":
            return "skip_unverified"
        if verdict == "different":
            return "changed"
        return "absent"

    def remote_file_matches(self, local_path: Path, remote_rel: str) -> bool:
        """True when the remote file exists with the same size and
        (when a timestamp is available) the same mtime — the check
        behind S3 incremental skip. False for absent / different /
        unjudgeable files. Raises only on connection errors."""
        rel = normalise_remote_rel_path(remote_rel, REMOTE_ROOT)
        if not rel:
            return False
        filename = rel.rsplit("/", 1)[-1]
        parent_rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
        target_dir = REMOTE_ROOT + (parent_rel + "/" if parent_rel else "")
        try:
            local_stat = Path(local_path).stat()
        except OSError:
            return False
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            self.ftp.cwd(target_dir)
            return self._compare_remote(
                filename, local_stat.st_size, local_stat.st_mtime,
                target_dir) == "identical"

    def _nothing_landed(self, temp_name: str, final_name: str,
                        remote_dir: str = REMOTE_ROOT) -> bool:
        """True only when a listing positively shows that neither the
        final file nor the temp exists on the server — i.e. the failed
        STOR left nothing behind, so re-sending from zero cannot
        create a duplicate. Any failure to list (or to tell) returns
        False: the caller must then stay "待确认". This is what makes
        the engine's upload retry (S2) reachable at all — without it,
        every STOR error would become TransferOutcomeUncertain and
        no upload could ever be retried."""
        try:
            names = self._remote_names(remote_dir)
        except Exception:
            return False
        return temp_name not in names and final_name not in names

    def _confirm_upload_after_error(self, temp_name: str, final_name: str,
                                    expected_size: int, original_error: Exception,
                                    remote_dir: str = REMOTE_ROOT,
                                    since_epoch: float = 0) -> bool:
        """v5 C5: after a STOR error, decide whether the file actually
        landed — WITHOUT trusting size alone.

        True only when BOTH hold: the final file has the expected
        size AND the temp file is gone (i.e. the rename really
        happened). A same-size foreign file can no longer be mistaken
        for ours while our temp is still sitting there. When an MDTM
        timestamp is available it must also be no older than this
        upload's start (``since_epoch``). Anything else returns False
        and the caller reports TransferOutcomeUncertain.
        """
        debug_log(f"上传响应异常，开始核对服务端文件: final={final_name}, temp={temp_name}; 原始异常={original_error!r}")
        try:
            self.close()
            self.connect()
            assert self.ftp is not None
            self.ftp.cwd(remote_dir)
            final_size = self._remote_size(final_name)
            temp_size = self._remote_size(temp_name)
            if final_size == expected_size and temp_size is None:
                if since_epoch:
                    mtime = self._remote_mtime(final_name)
                    if mtime is not None and mtime < since_epoch - 2:
                        debug_log("核对：同名文件的时间戳早于本次上传，拒绝认领")
                        return False
                return True
            if temp_size == expected_size and final_size is None:
                self.ftp.rename(temp_name, final_name)
                if (self._remote_size(final_name) == expected_size
                        and self._remote_size(temp_name) is None):
                    return True
        except Exception as verify_exc:
            debug_log(f"上传异常后的服务端核对也失败: {verify_exc!r}")
        return False

    def _delete_temp_unconditional(self, temp_name: str,
                                   remote_dir: str = REMOTE_ROOT) -> None:
        """Best-effort delete of a temp file (used when a resume
        restart-from-zero is needed). Failures are ignored — a
        following STOR truncates the temp anyway."""
        try:
            assert self.ftp is not None
            self.ftp.cwd(remote_dir)
            self.ftp.delete(temp_name)
            debug_log(f"已删除临时文件: {temp_name}")
        except Exception as cleanup_exc:
            debug_log(f"临时文件删除跳过/失败: {cleanup_exc!r}")

    def _delete_temp_if_safe(self, temp_name: str, expected_size: int,
                             remote_dir: str = REMOTE_ROOT) -> None:
        """Delete a temp file that is known to be unusable (cancelled /
        failed transfer).

        v8 P3-2: when SIZE is unsupported (temp_size is None) the temp
        is KEPT — its size cannot be read, so "unusable" cannot be
        proven, and deleting it destroys the evidence for a
        "待确认" outcome (the user can neither tell whether the bytes
        landed nor resume from the complete temp). The v5 rationale
        ("delete even when unreadable") only ever served this one
        caller — the upload error path before TransferOutcomeUncertain
        — and it is wrong there: a complete temp must survive for
        inspection/resume, exactly as it does on the SIZE-supported
        path (temp_size == size protects it).
        """
        try:
            assert self.ftp is not None
            self.ftp.cwd(remote_dir)
            temp_size = self._remote_size(temp_name)
            if temp_size is not None and temp_size != expected_size:
                self.ftp.delete(temp_name)
                debug_log(f"已清理临时文件: {temp_name}")
        except Exception as cleanup_exc:
            debug_log(f"临时文件清理跳过/失败: {cleanup_exc!r}")

    def _with_pasv_retry(self, action, data_flowed, cancel_event) -> None:
        """Run one data transfer, retrying once with the opposite
        passive/active mode when the data connection fails before any
        byte has flowed (audit #8)."""
        for attempt in (1, 2):
            try:
                action()
                return
            except TransferCancelled:
                raise
            except Exception as exc:
                if attempt == 2 or data_flowed():
                    raise
                if cancel_event is not None and cancel_event.is_set():
                    raise TransferCancelled("用户取消") from exc
                if not isinstance(exc, (socket.error, EOFError,
                                        ftplib.error_temp, ftplib.error_reply,
                                        ftplib.error_proto)):
                    raise
                try:
                    assert self.ftp is not None
                    self.ftp.set_pasv(not self.ftp.passive)
                    debug_log(f"数据连接失败，切换被动/主动模式重试: {exc!r}")
                except Exception:
                    raise

    def upload(self, local_path: Path, progress_callback,
               cancel_event=None, remote_name: Optional[str] = None,
               conflict_policy: str = "rename", resume_from: int = 0,
               is_paused=None, task_id: str = "",
               rate_limiter: Optional[TokenBucket] = None,
               force_restart: bool = False,
               local_mtime: float = 0.0,
               stall_event=None) -> str:
        """Upload once via a temp file + rename. Returns the final remote
        name as a '/'-separated path relative to REMOTE_ROOT (str).

        ``remote_name`` may contain subdirectories ("照片/2026/a.jpg");
        the parent directories are created first. ``conflict_policy``:
        "rename" (default, auto-rename on collision), "overwrite"
        (replace the existing file), "skip" (raise TransferSkipped
        without sending any data when the remote file is identical —
        v5 M8 compares size and, when available, mtime; a same-name
        file with different content is uploaded under a new name
        instead of being silently dropped).

        v4 resume: ``resume_from`` > 0 appends to the existing temp
        file — but only when the server temp exists with exactly that
        size (REST + STOR with rest=resume_from). A missing temp or a
        size mismatch deletes the temp and restarts from 0; a server
        that rejects REST also restarts from 0 once. The temp name is
        deterministic per (device, remote, local, task) so a resumed
        upload finds the SAME temp file (v3 used a random uuid each
        call) and two concurrent uploads of the same file never share
        one (v5 audit §2.1 — ``task_id`` keeps them apart).
        ``is_paused`` is an optional callable returning True when the
        cancel was a pause: the temp file is then KEPT for resume
        instead of being deleted. ``force_restart`` (v5 §2.1) deletes
        any stale temp first: the engine sets it when the local file
        changed since the task was enqueued. ``rate_limiter`` (v5 M10)
        throttles the data flow; ``self.rate_limiter`` is the fallback.

        v5 C2: before the rename, the temp file's size is verified
        (SIZE); a mismatch means the server silently ignored REST and
        the temp holds only a tail — the temp is deleted and nothing
        is renamed. When SIZE is unsupported the upload still
        completes but ``self.last_upload_verified`` stays False.

        Raises TransferCancelled / TransferSkipped /
        TransferOutcomeUncertain / OSError / ftplib errors.
        Never returns a tuple.
        """
        from .utils import format_size
        self.last_upload_verified = True
        self.last_policy_degraded = ""
        # v7 M1: reset the watchdog byte counter for this transfer;
        # the interruptible data socket bumps it on every partial
        # send, so the engine watchdog can see progress inside one
        # large block (not only at block boundaries).
        self._watchdog_bytes = 0
        local_path = Path(local_path)
        rel = normalise_remote_rel_path(remote_name or local_path.name, REMOTE_ROOT)
        if not rel:
            rel = local_path.name
        remote_dir_rel, filename = (rel.rsplit("/", 1) if "/" in rel else ("", rel))
        target_dir = REMOTE_ROOT + (remote_dir_rel + "/" if remote_dir_rel else "")
        policy = str(conflict_policy or "rename").strip().lower()
        if policy not in ("rename", "overwrite", "skip", "newer"):
            policy = "rename"

        # v7 R6 / U-P1-1 (connection-layer serialisation): an upload
        # must never start on a connection another thread is already
        # transferring on — the two data streams would interleave on
        # the one control connection. Thumbnail / search workers treat
        # this as "quietly skip". The trash / restore paths check
        # this first and report it in plainer words.
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输")
        self.transfer_active.set()
        self._transfer_owner = threading.get_ident()
        try:
            # -- prepare (locked, short) --------------------------------
            with self.lock:
                self.ensure_connected()
                assert self.ftp is not None
                if remote_dir_rel:
                    self.ensure_remote_dir(remote_dir_rel)
                self.ftp.cwd(target_dir)
                size = local_path.stat().st_size
                if policy == "skip":
                    # v5 M8: skip only when the remote content is
                    # identical; a changed file is uploaded under a
                    # new name (policy falls through to rename).
                    verdict = self._skip_verdict(filename, size, local_path,
                                                 target_dir)
                    if verdict == "skip":
                        raise TransferSkipped(
                            f"远程已有相同文件，已跳过：{rel}", final_name=rel,
                            unchanged=True)
                    if verdict == "skip_unverified":
                        # v6 P2-2: still skipped (conservative), but
                        # the content was never compared — unverified.
                        raise TransferSkipped(
                            f"远程已有同名文件，但无法核对内容，已跳过：{rel}",
                            final_name=rel, unverified=True)
                    if verdict == "changed":
                        debug_log(f"跳过策略：远程文件内容已变，改按重命名上传: {rel}")
                        policy = "rename"
                if policy == "newer":
                    # v8 A3: the verdict comes from utils.compare_mtime
                    # (shared with the download gate in transfer.py):
                    # only when EVERY candidate reading agrees is the
                    # verdict decisive. "same" / "remote_newer" ->
                    # skip as "已是最新"; "local_newer" -> overwrite
                    # in place; "ambiguous" (the readings straddle
                    # local — a 1 h difference is undecidable when the
                    # server's clock convention is unknown) -> degrade
                    # to "rename" and keep both copies instead of
                    # guessing. The v7 rule (local must beat
                    # candidates[0], the UTC reading) overwrote a
                    # newer remote file in negative timezones and
                    # wrongly skipped in positive ones.
                    try:
                        local_mtime_live = local_path.stat().st_mtime
                    except OSError:
                        local_mtime_live = 0.0
                    candidates = self._remote_mtime_candidates(filename)
                    if not candidates:
                        try:
                            remote_present = (filename in
                                              self._remote_names(target_dir))
                        except Exception:
                            remote_present = False
                        if not remote_present:
                            policy = "overwrite"
                        else:
                            self.last_policy_degraded = (
                                "newer→rename（远端时间不可读）")
                            debug_log(f"newer 策略：远端时间不可读，改按重命名上传: {rel}")
                            policy = "rename"
                    elif not local_mtime_live:
                        self.last_policy_degraded = (
                            "newer→rename（本地时间不可读）")
                        debug_log(f"newer 策略：本地时间不可读，改按重命名上传: {rel}")
                        policy = "rename"
                    else:
                        verdict = compare_mtime(
                            local_mtime_live, candidates,
                            _MTIME_TOLERANCE_PRECISE_SECONDS)
                        if verdict in ("same", "remote_newer"):
                            raise TransferSkipped(
                                f"远端文件已是最新，已跳过：{rel}",
                                final_name=rel, unchanged=True,
                                skip_reason="已是最新")
                        if verdict == "local_newer":
                            policy = "overwrite"  # local is newer: update in place
                        else:  # "ambiguous"
                            self.last_policy_degraded = (
                                "newer→rename（远端时间不确定）")
                            debug_log(f"newer 策略：远端时间不确定（候选 "
                                      f"{candidates} 与本地 "
                                      f"{local_mtime_live} 交错），"
                                      f"改按重命名上传: {rel}")
                            policy = "rename"
                if policy == "overwrite":
                    final_name = filename
                else:
                    try:
                        names = self._remote_names(target_dir)
                    except Exception:
                        names = None
                    final_name = self.unique_remote_name(filename, names, target_dir)
                final_rel = f"{remote_dir_rel}/{final_name}" if remote_dir_rel else final_name
                # v5 §2.1: the temp key includes the task id, so two
                # concurrent uploads of the same file (same device,
                # remote, local) never share one temp. Direct callers
                # without a task id keep the v4 key.
                temp_name = self.temp_name_for(self.device.id, final_rel,
                                               local_path, task_id)
                if force_restart:
                    # v5 §2.1: the local file changed since enqueue —
                    # the server temp holds stale bytes; drop it.
                    debug_log(f"上传强制从零开始（本地文件已变），删除旧临时文件: {temp_name}")
                    self._delete_temp_unconditional(temp_name, target_dir)
                    resume_from = 0
                old_timeout = self.ftp.timeout
                ftp_snapshot = self.ftp
                # v6 P0-2 (defence in depth, engine-level guard is in
                # transfer.py): a resume offset is only trustworthy
                # while the local file is the same file the temp was
                # written from. If the live mtime differs from the
                # enqueue-time mtime the engine passes in, the temp
                # holds stale bytes — drop it and start from zero.
                # (Without this, a same-size edit between attempts
                # would be "committed" from the old temp, since the
                # STOR is skipped entirely when resume_offset >= size.)
                if resume_from and resume_from > 0 and local_mtime:
                    try:
                        live_mtime = local_path.stat().st_mtime
                    except OSError:
                        live_mtime = 0.0
                    if live_mtime and abs(live_mtime - local_mtime) > 0.001:
                        debug_log("上传续传：本地文件在排队后被改过，"
                                  "丢弃临时文件后从零重传")
                        self._delete_temp_unconditional(temp_name, target_dir)
                        resume_from = 0
                # v4 resume: append only when the server temp exists
                # with exactly the expected size.
                resume_offset = 0
                if resume_from and resume_from > 0:
                    temp_size = self._remote_size(temp_name)
                    if temp_size is None:
                        debug_log("上传续传：临时文件大小读不到"
                                  "（不存在或 SIZE 不支持），从零开始: "
                                  f"{temp_name}")
                    elif temp_size == resume_from:
                        resume_offset = resume_from
                        debug_log(f"上传续传：从 {resume_offset} 字节继续: {temp_name}")
                    else:
                        debug_log(f"上传续传：临时文件大小 {temp_size} 与期望 "
                                  f"{resume_from} 不符，删除后从零开始")
                        try:
                            self.ftp.delete(temp_name)
                        except Exception:
                            pass
                    if resume_offset >= size:
                        resume_offset = size
            sent = resume_offset
            stor_started = time.time()
            debug_log(f"开始上传: {local_path.name} -> {self.device.host}:{REMOTE_ROOT}{final_rel} "
                      f"(临时名: {temp_name}; 大小: {format_size(size)}; 策略: {policy})")

            # -- data transfer (NOT holding the lock, audit #2) ---------
            limiter = rate_limiter if rate_limiter is not None else self.rate_limiter

            def do_stor():
                nonlocal sent
                assert ftp_snapshot is not None
                ftp_snapshot.timeout = TRANSFER_TIMEOUT
                ftp_snapshot.voidcmd("TYPE I")
                with local_path.open("rb") as fp:
                    if sent:
                        fp.seek(sent)
                    def callback(data):
                        nonlocal sent
                        if cancel_event and cancel_event.is_set():
                            raise TransferCancelled("用户取消")
                        if limiter is not None:
                            limiter.wait(len(data), cancel_event)
                        sent += len(data)
                        progress_callback(sent, size)
                    # v7 M1: the data socket ftplib opens inside
                    # storbinary is wrapped so a stalled send can be
                    # interrupted (cancel -> TransferCancelled, watchdog
                    # stall -> ConnectionResetError). Fake servers have
                    # no transfercmd — they are left alone.
                    orig_transfercmd = getattr(ftp_snapshot, "transfercmd",
                                               None)
                    if orig_transfercmd is not None:
                        def _wrapped_transfercmd(cmd, rest=None,
                                                 _orig=orig_transfercmd):
                            sock = _orig(cmd, rest)
                            return wrap_socket_interruptible(
                                sock, cancel_event, stall_event,
                                self._bump_watchdog_bytes)
                        ftp_snapshot.transfercmd = _wrapped_transfercmd
                    try:
                        ftp_snapshot.storbinary(f"STOR {temp_name}", fp,
                                                blocksize=_throttled_blocksize(limiter),
                                                callback=callback,
                                                rest=sent or None)
                    finally:
                        if orig_transfercmd is not None:
                            ftp_snapshot.transfercmd = orig_transfercmd

            def _paused_now() -> bool:
                try:
                    return bool(is_paused and is_paused())
                except Exception:
                    return False

            def _cleanup_temp_after_cancel() -> None:
                # v4: a pause KEEPS the temp file so the upload can be
                # resumed; a real cancel deletes it (v3 behaviour).
                # v5: the delete is unconditional — a cancelled upload
                # must not leave its temp behind even when the temp
                # already holds the full file (e.g. cancelled during
                # the commit, after STOR finished).
                if _paused_now():
                    debug_log(f"上传已暂停，保留临时文件以便续传: {temp_name}")
                    return
                if self._reset_after_cancel():
                    self._delete_temp_unconditional(temp_name, target_dir)

            def _stor_once(offset: int) -> None:
                """One STOR attempt starting at ``offset`` (pasv retry
                included). ``sent`` is reset to the offset first."""
                nonlocal sent
                sent = offset
                self._with_pasv_retry(do_stor, lambda: sent > offset, cancel_event)

            # Nothing to send only when a resumed temp already holds
            # the whole file (and the file is non-empty — an empty
            # file still needs a STOR to create its temp).
            needs_stor = size == 0 or sent < size
            try:
                if needs_stor:
                    try:
                        _stor_once(resume_offset)
                    except TransferCancelled:
                        raise
                    except Exception as exc:
                        if cancel_event is not None and cancel_event.is_set():
                            raise TransferCancelled("用户取消") from exc
                        if stall_event is not None and stall_event.is_set():
                            # v7 M1 watchdog: do not burn the from-zero
                            # retry inside this call — the engine
                            # retries the whole attempt as a disconnect.
                            raise
                        if resume_offset > 0:
                            # REST rejected (or another mid-resume
                            # failure): drop the temp and send the
                            # whole file once, from zero.
                            debug_log(f"上传续传失败，删除临时文件后从零重试: {exc!r}")
                            self._delete_temp_unconditional(temp_name, target_dir)
                            _stor_once(0)
                        else:
                            raise
            except TransferCancelled:
                _cleanup_temp_after_cancel()
                raise
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    _cleanup_temp_after_cancel()
                    raise TransferCancelled("用户取消") from exc
                if stall_event is not None and stall_event.is_set():
                    # v7 M1 watchdog: a stall is a disconnection, not
                    # an uncertain outcome — re-raise the original
                    # error so the engine retries it. (Without this
                    # the code below would turn the stall into
                    # TransferOutcomeUncertain, which the engine must
                    # never retry.) The partial temp is deliberately
                    # KEPT: the retry resumes from it, and the resume
                    # logic re-validates the temp size first — a
                    # short temp restarts from zero on its own.
                    raise exc
                debug_log(f"上传或提交收到异常响应: {exc!r}")
                if self._confirm_upload_after_error(temp_name, final_name, size,
                                                    exc, target_dir,
                                                    since_epoch=stor_started):
                    return final_rel
                if is_transient_transfer_error(exc) and self._nothing_landed(
                        temp_name, final_name, target_dir):
                    # The STOR failed transiently AND the server holds
                    # nothing of ours: re-raise the original error so
                    # the engine can retry it from zero (S2). Anything
                    # else stays "待确认" — never re-send blindly.
                    debug_log("上传瞬态失败且服务端无残留，交由引擎重试")
                    raise exc
                # _confirm reconnected (or failed to); clean up if possible.
                try:
                    self._delete_temp_if_safe(temp_name, size, target_dir)
                except Exception:
                    pass
                raise TransferOutcomeUncertain(
                    "服务器未确认上传结果，已停止自动重传以避免产生重复文件。"
                    "请刷新远程列表核对后再决定是否重试。",
                    final_name=final_rel) from exc
            finally:
                try:
                    if ftp_snapshot is not None:
                        ftp_snapshot.timeout = old_timeout
                except Exception:
                    pass

            # -- commit (locked, short): re-check before rename (#1) ---
            # v5 §2.1: a cancel/pause landing exactly here must not
            # leave a temp behind, and a rename that already happened
            # must not be reported as "paused" (the resume would
            # upload a duplicate under a new name).
            backup_name = None
            try:
                with self.lock:
                    if self.ftp is not ftp_snapshot:
                        # The connection was replaced mid-transfer (abort /
                        # reconnect); the temp file belongs to the old one.
                        raise TransferOutcomeUncertain(
                            "上传过程中连接被重置，未确认提交结果。",
                            final_name=final_rel)
                    assert self.ftp is not None
                    self.ftp.cwd(target_dir)
                    if cancel_event is not None and cancel_event.is_set():
                        # Rename has NOT happened yet: safe to pause /
                        # cancel; the temp is cleaned up below.
                        raise TransferCancelled("用户取消")
                    # v5 C2: verify the TEMP size BEFORE the rename. A
                    # server that silently ignored REST leaves a temp
                    # holding only the tail bytes; renaming it would
                    # leave a truncated "finished" file on the phone.
                    temp_size = self._remote_size(temp_name)
                    if temp_size is not None and temp_size != size:
                        self._delete_temp_unconditional(temp_name, target_dir)
                        raise IOError(
                            f"提交前大小核验不一致：临时文件期望 {size}，"
                            f"实际 {temp_size}，已取消提交、删除临时文件")
                    if temp_size is None:
                        # SIZE unsupported: cannot verify this upload.
                        self.last_upload_verified = False
                        debug_log("服务器不支持 SIZE，本次上传无法核验大小")
                    backup_name = None
                    if policy == "overwrite":
                        if self._remote_size(final_name) is not None:
                            # v5 §2.11: atomic-ish overwrite — move the
                            # old file aside first, put the temp in
                            # place, then delete the backup. A failure
                            # mid-way restores the old file instead of
                            # losing it (the old code deleted first).
                            backup_name = (f"{final_name}.old-"
                                           f"{uuid.uuid4().hex[:8]}")
                            self.ftp.rename(final_name, backup_name)
                    elif self._remote_size(final_name) is not None:
                        # Taken between the listing and the rename: pick a
                        # fresh unique name instead of overwriting (#1).
                        final_name = self.unique_remote_name(filename, None, target_dir)
                        final_rel = f"{remote_dir_rel}/{final_name}" if remote_dir_rel else final_name
                        debug_log(f"提交前发现同名文件，改用新名称: {final_rel}")
                    if cancel_event is not None and cancel_event.is_set():
                        # Second check: the re-checks above do FTP I/O,
                        # so a cancel may have landed while they ran.
                        # The old file (if any) is still only moved
                        # aside under backup_name — restored below.
                        raise TransferCancelled("用户取消")
                    try:
                        self.ftp.rename(temp_name, final_name)
                    except Exception:
                        if backup_name is not None:
                            try:
                                self.ftp.rename(backup_name, final_name)
                                debug_log("提交失败，已把旧文件恢复原位")
                            except Exception:
                                pass
                        raise
                    final_size = self._remote_size(final_name)
                    if final_size is not None and final_size != size:
                        # The rename already happened; try to put the
                        # old file back for the overwrite case.
                        if backup_name is not None:
                            try:
                                self.ftp.delete(final_name)
                                self.ftp.rename(backup_name, final_name)
                            except Exception:
                                pass
                            backup_name = None
                        else:
                            # v8 P3-5: rename policy — there is no
                            # backup to restore, so delete the
                            # wrong-size file instead of leaving it on
                            # the phone (a retry uploads under a fresh
                            # name and the bad file would linger
                            # forever, looking like a finished upload).
                            try:
                                self.ftp.delete(final_name)
                            except Exception:
                                pass
                        raise IOError(f"提交后大小核验不一致：期望 {size}，实际 {final_size}")
                    if final_size is None:
                        self.last_upload_verified = False
                    else:
                        self.last_upload_verified = True
                    if backup_name is not None:
                        try:
                            self.ftp.delete(backup_name)
                        except Exception:
                            debug_log(f"旧文件备份删除失败（可忽略）: {backup_name}")
                    self._touch()
                    debug_log(f"上传完成并重命名成功: {final_rel}")
                    return final_rel
            except TransferCancelled:
                # Commit-phase cancel/pause before any rename: clean
                # the temp (unless this is a pause, which keeps it).
                # If the old file was already moved aside for an
                # overwrite, put it back first.
                if backup_name is not None:
                    try:
                        assert self.ftp is not None
                        self.ftp.rename(backup_name, final_name)
                        debug_log("提交取消，已把旧文件恢复原位")
                    except Exception:
                        pass
                if not _paused_now():
                    if self._reset_after_cancel():
                        # v5: unconditional — a real cancel must not
                        # leave the temp behind even when it already
                        # holds the full file (cancelled in commit).
                        self._delete_temp_unconditional(temp_name, target_dir)
                raise
        finally:
            # v7 R6: only the owning thread clears the flag — a
            # concurrent transfer that (wrongly) ran on this
            # connection must not clear the flag out from under the
            # live transfer (the v6 bug: trash_backup's download
            # cleared it while the worker's upload was still running).
            if self._is_transfer_owner():
                self.transfer_active.clear()
                self._transfer_owner = None

    def download(self, remote_name: str, local_path: Path, progress_callback,
                 remote_size: int = 0, cancel_event=None,
                 resume_from: int = 0, is_paused=None,
                 rate_limiter: Optional[TokenBucket] = None,
                 expected_remote_mtime: Optional[float] = None,
                 stall_event=None, overwrite_existing: bool = False) -> Path:
        """Download with resume from the temp file.

        ``resume_from`` is the offset the caller (engine) believes
        the download had reached; the temp file's actual size is
        authoritative — a mismatch is logged and the temp size wins.
        ``is_paused`` is an optional callable returning True when the
        cancel was a pause: the temp file is then KEPT (v4) instead of
        being deleted, so a later resume continues from it.
        ``rate_limiter`` (v5 M10) throttles the data flow;
        ``self.rate_limiter`` is the fallback.

        v5 C3: when resuming (``resume_from`` > 0) with an unknown
        remote size (``remote_size`` == 0), the size is probed with
        SIZE first; if it cannot be read, the temp is deleted and the
        download restarts from zero — a server that silently ignores
        REST must never append a full copy onto a stale prefix.
        v5 §2.9: a size mismatch deletes the temp and retries once
        from zero instead of leaving a dirty temp for the next run.
        ``self.last_download_verified`` is True only when the remote
        size was known and matched.

        v6 M2: ``expected_remote_mtime`` is the remote file's mtime
        captured on the first attempt (the engine passes it). Before
        resuming onto an existing temp, the live remote mtime is
        probed (MDTM first, then the listing timestamp); when it
        differs beyond tolerance — or cannot be read at all — the
        temp is deleted and the download restarts from zero, so a
        same-size file swapped in between attempts can never be
        spliced onto the old prefix. When no expected mtime was
        supplied (legacy callers), the size-only resume of v5 is
        kept.
        """
        rel = normalise_remote_rel_path(remote_name, REMOTE_ROOT)
        if not rel:
            raise ValueError("远程文件名无效")
        local_path = Path(local_path)
        self.last_download_verified = True
        self._watchdog_bytes = 0
        try:
            local_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        # Unique temp per (device, remote, local) — stable across
        # retries of the same task (so resume works) but distinct for
        # parallel downloads of the same name from other devices (#5).
        resume_key = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"{self.device.id}|{rel}|{local_path}").hex[:8]
        temp_path = local_path.parent / (local_path.name + "." + resume_key + TEMP_SUFFIX)
        # v4: the engine's resume offset (task.transferred) is a hint;
        # the temp file's size is authoritative. Log a mismatch so a
        # stale offset never silently truncates or duplicates data.
        if resume_from and resume_from > 0 and temp_path.exists():
            actual = temp_path.stat().st_size
            if actual != resume_from:
                debug_log(f"下载续传偏移与临时文件不符（期望 {resume_from}，"
                          f"实际 {actual}），以临时文件为准")

        def _paused_now() -> bool:
            try:
                return bool(is_paused and is_paused())
            except Exception:
                return False

        def _drop_temp_on_cancel() -> None:
            # v4: a pause KEEPS the temp file for resume; a real
            # cancel deletes it (v3 behaviour).
            if _paused_now():
                debug_log(f"下载已暂停，保留临时文件以便续传: {temp_path}")
                return
            temp_path.unlink(missing_ok=True)

        # v7 R6 / U-P1-1 (connection-layer serialisation): same guard
        # as upload() — a download must never start on a connection
        # another thread is already transferring on.
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输")
        self.transfer_active.set()
        self._transfer_owner = threading.get_ident()
        try:
            with self.lock:
                self.ensure_connected()
                assert self.ftp is not None
                self.ftp.cwd(REMOTE_ROOT)
                old_timeout = self.ftp.timeout
                ftp_snapshot = self.ftp
                # v5 C3: resuming onto an existing temp with an unknown
                # remote size — probe SIZE once; if the size cannot be
                # read, drop the temp and start from zero (never append
                # onto a stale prefix when the server may ignore REST).
                # The temp file's actual size is authoritative here,
                # not the caller's resume_from hint.
                temp_size_now = (temp_path.stat().st_size
                                 if temp_path.exists() else 0)
                if temp_size_now > 0 and not remote_size:
                    probed = self._remote_size(rel)
                    if probed is not None:
                        remote_size = probed
                        debug_log(f"下载续传：SIZE 探得远程大小 {probed}: {rel}")
                    else:
                        debug_log("下载续传：远程大小未知且 SIZE 不支持，"
                                  "删除临时文件后从零下载")
                        temp_path.unlink(missing_ok=True)
                        resume_from = 0
                # v6 M2: resume guard — the remote file must still be
                # the same file the temp was written from. Compare
                # the live remote mtime against the expected one
                # (MDTM first, listing timestamp as fallback); any
                # mismatch — or no timestamp at all — restarts from
                # zero instead of splicing new bytes onto an old
                # prefix. Only applies when the caller supplied an
                # expected mtime.
                if temp_size_now > 0 and expected_remote_mtime:
                    live = self._remote_mtime_candidates(rel)
                    tolerance = _MTIME_TOLERANCE_PRECISE_SECONDS
                    if not live:
                        parent_rel = (rel.rsplit("/", 1)[0]
                                      if "/" in rel else "")
                        parent_dir = REMOTE_ROOT + (parent_rel + "/"
                                                    if parent_rel else "")
                        try:
                            for entry in self.list_files(parent_dir):
                                if entry.name == rel.rsplit("/", 1)[-1]:
                                    live = parse_remote_time_candidates(
                                        entry.modified)
                                    if not (entry.modified and re.fullmatch(
                                            r"\d{14}",
                                            entry.modified.strip())):
                                        tolerance = _MTIME_TOLERANCE_SECONDS
                                    break
                        except Exception:
                            live = []
                    if (not live or not any(
                            abs(c - expected_remote_mtime) <= tolerance
                            for c in live)):
                        debug_log("下载续传：远端文件已被替换或时间戳不可读，"
                                  "删除临时文件后从零下载")
                        temp_path.unlink(missing_ok=True)
                        resume_from = 0
            received = 0
            for attempt in (1, 2):
                resume_from = temp_path.stat().st_size if temp_path.exists() else 0
                if remote_size and resume_from >= remote_size:
                    temp_path.unlink(missing_ok=True)
                    resume_from = 0
                received = resume_from
                debug_log(f"开始下载: {rel} -> {local_path}; 续传偏移={resume_from} (第 {attempt} 次)")
                try:
                    def do_retr():
                        nonlocal received
                        assert ftp_snapshot is not None
                        ftp_snapshot.timeout = TRANSFER_TIMEOUT
                        ftp_snapshot.voidcmd("TYPE I")
                        limiter = (rate_limiter if rate_limiter is not None
                                   else self.rate_limiter)
                        with temp_path.open("ab" if resume_from else "wb") as fp:
                            def callback(data):
                                nonlocal received
                                if cancel_event and cancel_event.is_set():
                                    raise TransferCancelled("用户取消")
                                if limiter is not None:
                                    limiter.wait(len(data), cancel_event)
                                fp.write(data)
                                received += len(data)
                                progress_callback(received, remote_size)
                            # v7 M1: wrap the data socket ftplib opens
                            # inside retrbinary (see do_stor for the
                            # same pattern). Fake servers have no
                            # transfercmd — left alone.
                            orig_transfercmd = getattr(
                                ftp_snapshot, "transfercmd", None)
                            if orig_transfercmd is not None:
                                def _wrapped_transfercmd(
                                        cmd, rest=None,
                                        _orig=orig_transfercmd):
                                    sock = _orig(cmd, rest)
                                    return wrap_socket_interruptible(
                                        sock, cancel_event, stall_event,
                                        self._bump_watchdog_bytes)
                                ftp_snapshot.transfercmd = _wrapped_transfercmd
                            try:
                                ftp_snapshot.retrbinary(
                                    f"RETR {rel}", callback,
                                    blocksize=_throttled_blocksize(limiter),
                                    rest=resume_from or None)
                            finally:
                                if orig_transfercmd is not None:
                                    ftp_snapshot.transfercmd = orig_transfercmd
                            fp.flush()
                            os.fsync(fp.fileno())
                    self._with_pasv_retry(do_retr, lambda: received > resume_from,
                                          cancel_event)
                except TransferCancelled:
                    _drop_temp_on_cancel()
                    self._reset_after_cancel()
                    raise
                except (ftplib.error_perm, ftplib.error_reply) as exc:
                    if resume_from:
                        # Audit #4: delete OUR OWN temp file before
                        # raising — the engine used to delete the wrong
                        # (non-unique) temp path.
                        temp_path.unlink(missing_ok=True)
                        raise ResumeFallbackRequired(str(exc)) from exc
                    temp_path.unlink(missing_ok=True)
                    raise
                except Exception as exc:
                    if cancel_event is not None and cancel_event.is_set():
                        _drop_temp_on_cancel()
                        self._reset_after_cancel()
                        raise TransferCancelled("用户取消") from exc
                    # Transient errors keep the temp file for resume;
                    # other errors clean it up.
                    if not is_transient_transfer_error(exc):
                        temp_path.unlink(missing_ok=True)
                    debug_log(f"下载失败: {exc!r}")
                    raise
                finally:
                    try:
                        if ftp_snapshot is not None:
                            ftp_snapshot.timeout = old_timeout
                    except Exception:
                        pass
                # -- size verification (#21) ----------------------------
                if remote_size:
                    if (resume_from and received == resume_from + remote_size):
                        # Server ignored REST and sent the whole file;
                        # we appended it onto the resumed prefix.
                        debug_log("服务器忽略了 REST 续传，删除临时文件后从零重试")
                        temp_path.unlink(missing_ok=True)
                        if attempt == 1:
                            continue
                        raise IOError("服务器忽略续传且从零重试仍不一致")
                    if received != remote_size:
                        # v8 P3-5: the check used the enqueue-time
                        # listing size — if the remote file changed
                        # between listing and download, correct bytes
                        # failed verification. Re-probe SIZE first: a
                        # live size equal to what arrived means the
                        # download is complete after all (accept it);
                        # SIZE unsupported (None) keeps the old path.
                        live_size = self.remote_size(rel)
                        if (live_size is not None
                                and live_size == received):
                            debug_log(f"下载大小核验：远端文件在列表后变为 "
                                      f"{live_size} 字节，与已收一致，接受下载")
                            self.last_download_verified = True
                            break
                        # v5 §2.9: a size mismatch leaves a dirty temp
                        # behind; delete it and retry once from zero
                        # instead of letting the next run resume from
                        # bytes that may no longer match the server.
                        debug_log(f"下载大小核验不一致：期望 {remote_size}，"
                                  f"实际 {received}，删除临时文件后重试")
                        temp_path.unlink(missing_ok=True)
                        if attempt == 1:
                            continue
                        raise IOError(f"下载大小核验不一致：期望 {remote_size}，实际 {received}")
                    self.last_download_verified = True
                else:
                    self.last_download_verified = False
                    debug_log("远程大小未知（0），本次下载无法按大小核验")
                break
            else:
                raise IOError("下载重试后仍未完成")
            # Resolve the final name under a lock at replace() time (#5):
            # two parallel downloads of the same name cannot both
            # claim the same final path. v7 M6: when the caller passed
            # overwrite_existing (the "newer" policy with a real
            # timestamp comparison that said the remote is newer),
            # the download UPDATES the local file in place instead of
            # landing as "a (1).txt" — the rename is only the degraded
            # path for unreadable timestamps.
            with _LOCAL_RESOLVE_LOCK:
                final_path = (local_path if overwrite_existing
                              else unique_local_path(local_path))
                temp_path.replace(final_path)
            self._touch()
            debug_log(f"下载完成: {final_path}")
            return final_path
        finally:
            # v7 R6: only the owning thread clears the flag (see
            # upload()).
            if self._is_transfer_owner():
                self.transfer_active.clear()
                self._transfer_owner = None

    def close(self):
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            # Another thread owns a transfer: unblock it instead of
            # yanking its connection out from under it.
            self.request_abort()
            return
        with self.lock:
            if self.ftp is not None:
                try:
                    # Audit #20: quit() must not stall for up to the
                    # 60 s transfer timeout.
                    self.ftp.timeout = 2
                    self.ftp.quit()
                except Exception:
                    try:
                        self.ftp.close()
                    except Exception:
                        pass
                self.ftp = None


# -- helpers ------------------------------------------------------------
def _parse_free_space(reply: str) -> Optional[int]:
    """Parse "<number> <unit> free|available" from a STAT / SITE DF
    reply. Units B/KB/MB/GB/TB (1024-based); a bare number is bytes.
    Returns None when nothing parseable is found."""
    match = re.search(
        r"(\d+(?:[.,]\d+)?)\s*(B|KB|MB|GB|TB|K|M|G)?\s*(?:bytes?)?\s*"
        r"(?:free|available)",
        reply, re.IGNORECASE)
    if not match:
        return None
    try:
        value = float(match.group(1).replace(",", "."))
    except ValueError:
        return None
    unit = (match.group(2) or "B").upper()
    factor = {"B": 1, "K": 1024, "KB": 1024, "M": 1024 ** 2,
              "MB": 1024 ** 2, "G": 1024 ** 3, "GB": 1024 ** 3,
              "TB": 1024 ** 4}.get(unit, 1)
    return int(value * factor)


_MONTHS = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
           "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}


def _parse_unix_list_time(month: str, day: str, time_or_year: str) -> str:
    """Best-effort 'Jan  1 12:00' / 'Jan  1  2024' -> 'YYYY-MM-DD HH:MM'.

    v6 P3: a time without a year is "within the last 6 months" in
    Unix LIST output — a December file listed in January belongs to
    LAST year, not this one (the old code always took the current
    year, so the mtime compare then misjudged it as "different").
    """
    try:
        mon = _MONTHS.get(month, 1)
        day_i = int(day)
        if ":" in time_or_year:
            now = time.localtime()
            year = now.tm_year
            if mon > now.tm_mon:
                year -= 1
            hh, mm = time_or_year.split(":", 1)
            return f"{year:04d}-{mon:02d}-{day_i:02d} {int(hh):02d}:{int(mm):02d}"
        return f"{int(time_or_year):04d}-{mon:02d}-{day_i:02d} 00:00"
    except Exception:
        return ""


def _parse_list_line(line: str) -> Optional[RemoteFile]:
    """Parse one LIST line (audit #9).

    Handles Unix lines (incl. symlinks 'name -> target' and the
    'total N' header), and Windows-style lines
    ('01-02-26  03:04PM  <DIR>  name' / '...  1234  file.txt').
    """
    line = line.rstrip("\r\n")
    if not line.strip() or line.startswith("total "):
        return None
    win = re.match(r"^\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}[AP]M\s+(<DIR>|\d+)\s+(.+)$", line)
    if win:
        # group(1) is "<DIR>" or the size, group(2) is the name.
        is_dir = win.group(1) == "<DIR>"
        size = 0 if is_dir else int(win.group(1))
        name = win.group(2).strip()
        if name in (".", ".."):
            return None
        return RemoteFile(name=name, size=size, modified="", is_dir=is_dir)
    parts = line.split(None, 8)
    if len(parts) < 9:
        return None
    perms, size_s, name = parts[0], parts[4], parts[8]
    if " -> " in name:  # symlink: keep the link name, drop the target
        name = name.split(" -> ", 1)[0]
    if name in (".", ".."):
        return None
    try:
        size = int(size_s)
    except ValueError:
        size = 0
    modified = _parse_unix_list_time(parts[5], parts[6], parts[7])
    return RemoteFile(name=name, size=size, modified=modified,
                      is_dir=perms.startswith("d"))


class FTPConnectionManager:
    def __init__(self, devices: List[Device]):
        # v8 P3-4(d): two devices sharing one id used to collapse into
        # a single connection (the dict kept only the last one) with
        # no warning — the second device was unreachable. Duplicates
        # get a fresh id (the Device object itself is updated, so the
        # UI's list and the manager stay in sync) and a warning is
        # logged. ConfigManager.load() applies the same rule at parse
        # time; this is the defence for devices built any other way.
        self.connections = {}
        for device in self._dedupe_devices(list(devices)):
            self.connections[device.id] = FTPConnection(device)
        self.lock = threading.RLock()

    @staticmethod
    def _dedupe_devices(devices: List[Device]) -> List[Device]:
        seen = set()
        for device in devices:
            if device.id in seen:
                new_id = uuid.uuid4().hex[:12]
                while new_id in seen:
                    new_id = uuid.uuid4().hex[:12]
                debug_log(f"设备 id 重复，已自动改 id: {device.id!r} -> "
                          f"{new_id!r}（设备 {device.display_name}）")
                device.id = new_id
            seen.add(device.id)
        return devices

    def update_devices(self, devices: List[Device]):
        with self.lock:
            devices = self._dedupe_devices(list(devices))
            current, wanted = set(self.connections), {d.id for d in devices}
            for device_id in current - wanted:
                self.connections[device_id].close()
                del self.connections[device_id]
            for device in devices:
                if device.id not in self.connections:
                    self.connections[device.id] = FTPConnection(device)
                else:
                    self.connections[device.id].device = device

    def get(self, device_id: str) -> Optional[FTPConnection]:
        # v7 R1: an unknown (deleted) device returns None instead of
        # raising KeyError — every caller (cleanup, trash, restore,
        # remove_task, workers) already codes for the None case.
        return self.connections.get(device_id)

    def close_all(self):
        for conn in list(self.connections.values()):
            conn.close()
