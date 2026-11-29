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
    TEMP_SUFFIX, is_transient_transfer_error, normalise_remote_rel_path,
    unique_local_path,
)

# Serialises the check-then-rename of a download's final local name
# across ALL connections/devices (audit #5).
_LOCAL_RESOLVE_LOCK = threading.Lock()

_MAX_RECURSIVE_FILES = 10000
_MAX_RECURSIVE_DEPTH = 32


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

    @property
    def connected(self) -> bool:
        return self.ftp is not None

    @property
    def is_busy(self) -> bool:
        return self.transfer_active.is_set()

    def _touch(self):
        self.last_activity_at = time.monotonic()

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
                ftp.login("anonymous", "anonymous@example.com")
                ftp.encoding = "utf-8"
                ftp.timeout = COMMAND_TIMEOUT
                try:
                    ftp.set_pasv(True)
                except Exception:
                    pass
                self.ftp = ftp
                self._abort_requested = False
                self.server_banner = getattr(ftp, "welcome", "") or ""
                try:
                    self.system_name = ftp.sendcmd("SYST")
                except Exception:
                    self.system_name = ""
                self.ensure_remote_root()
                self.last_error = ""
                self._touch()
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
        """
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
        rel_dir = normalise_remote_rel_path(remote_dir, REMOTE_ROOT)
        target = REMOTE_ROOT + (rel_dir + "/" if rel_dir else "")
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            raise RuntimeError("连接正忙于传输，无法列出远程文件")
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            self.ftp.cwd(target)
            files: List[RemoteFile] = []
            # MLSD: collect into a scratch list first; if it raises
            # mid-iteration the partial results are discarded (#9)
            # instead of being duplicated by the LIST fallback.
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
                files = mlsd_files
                self._touch()
                return sorted(files, key=lambda x: (not x.is_dir, x.name.lower()))
            except Exception as e:
                debug_log(f"MLSD 失败: {e}，回退到 LIST 解析")
            files = []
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
            except Exception as e:
                debug_log(f"LIST 失败: {e}，回退到 NLST")
                files = []
                try:
                    for raw in self.ftp.nlst():
                        name = os.path.basename(raw.rstrip("/"))
                        if not name or name in (".", ".."):
                            continue
                        try:
                            size = self.ftp.size(name) or 0
                        except Exception:
                            size = 0
                        rel_path = f"{rel_dir}/{name}" if rel_dir else name
                        files.append(RemoteFile(name=name, size=int(size),
                                                modified="", is_dir=False,
                                                rel_path=rel_path))
                except Exception as e2:
                    debug_log(f"NLST 也失败: {e2}")
            self._touch()
            return sorted(files, key=lambda x: (not x.is_dir, x.name.lower()))

    def list_recursive(self, remote_dir: str = REMOTE_ROOT) -> List[RemoteFile]:
        """Recursively list a remote directory (files only).

        Each returned RemoteFile has ``rel_path`` relative to
        ``remote_dir``'s parent (i.e. to REMOTE_ROOT when called with
        the default). Symlink cycles are prevented with a visited set;
        depth and file count are bounded.
        """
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
                continue
            entries = self.list_files(REMOTE_ROOT + (rel + "/" if rel else ""))
            for entry in entries:
                if entry.is_dir:
                    stack.append(entry.rel_path)
                else:
                    result.append(entry)
                if len(result) >= _MAX_RECURSIVE_FILES:
                    debug_log(f"递归列出达到上限 {_MAX_RECURSIVE_FILES} 个文件，停止")
                    return sorted(result, key=lambda x: x.rel_path.lower())
        return sorted(result, key=lambda x: x.rel_path.lower())

    def _remote_names(self, remote_dir: str = REMOTE_ROOT) -> set:
        """One listing, reused for existence / unique-name checks."""
        return {f.name for f in self.list_files(remote_dir)}

    def remote_exists(self, name: str, names: Optional[set] = None,
                      remote_dir: str = REMOTE_ROOT) -> bool:
        """``name`` may be a bare filename or a '/'-separated path
        relative to REMOTE_ROOT (e.g. "照片/a.jpg")."""
        if names is not None:
            return name in names
        rel = normalise_remote_rel_path(name, REMOTE_ROOT)
        if not rel:
            return False
        if self.transfer_active.is_set() and not self._is_transfer_owner():
            return False
        with self.lock:
            self.ensure_connected()
            assert self.ftp is not None
            self.ftp.cwd(REMOTE_ROOT)
            try:
                self.ftp.size(rel)
                return True
            except Exception:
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
    def _remote_size(self, name: str) -> Optional[int]:
        assert self.ftp is not None
        try:
            size = self.ftp.size(name)
            return int(size) if size is not None else None
        except Exception:
            return None

    def _confirm_upload_after_error(self, temp_name: str, final_name: str,
                                    expected_size: int, original_error: Exception,
                                    remote_dir: str = REMOTE_ROOT) -> bool:
        debug_log(f"上传响应异常，开始核对服务端文件: final={final_name}, temp={temp_name}; 原始异常={original_error!r}")
        try:
            self.close()
            self.connect()
            assert self.ftp is not None
            self.ftp.cwd(remote_dir)
            if self._remote_size(final_name) == expected_size:
                # Size-only confirmation: a same-size foreign file could
                # theoretically match, but the pre-rename re-check in
                # upload() already prevents overwriting one, so a match
                # here means our file (or its rename) landed.
                return True
            if self._remote_size(temp_name) == expected_size:
                if self._remote_size(final_name) is not None:
                    debug_log("核对时发现同名文件已存在，拒绝覆盖")
                    return False
                self.ftp.rename(temp_name, final_name)
                if self._remote_size(final_name) == expected_size:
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
        try:
            assert self.ftp is not None
            self.ftp.cwd(remote_dir)
            temp_size = self._remote_size(temp_name)
            if temp_size is not None and temp_size != expected_size:
                self.ftp.delete(temp_name)
                debug_log(f"已清理不完整临时文件: {temp_name}")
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
               is_paused=None) -> str:
        """Upload once via a temp file + rename. Returns the final remote
        name as a '/'-separated path relative to REMOTE_ROOT (str).

        ``remote_name`` may contain subdirectories ("照片/2026/a.jpg");
        the parent directories are created first. ``conflict_policy``:
        "rename" (default, auto-rename on collision), "overwrite"
        (replace the existing file), "skip" (raise TransferSkipped
        without sending any data when the file already exists).

        v4 resume: ``resume_from`` > 0 appends to the existing temp
        file — but only when the server temp exists with exactly that
        size (REST + STOR with rest=resume_from). A missing temp or a
        size mismatch deletes the temp and restarts from 0; a server
        that rejects REST also restarts from 0 once. The temp name is
        deterministic per (device, remote, local) so a resumed upload
        finds the SAME temp file (v3 used a random uuid each call).
        ``is_paused`` is an optional callable returning True when the
        cancel was a pause: the temp file is then KEPT for resume
        instead of being deleted.

        Raises TransferCancelled / TransferSkipped /
        TransferOutcomeUncertain / OSError / ftplib errors.
        Never returns a tuple.
        """
        from .utils import format_size
        local_path = Path(local_path)
        rel = normalise_remote_rel_path(remote_name or local_path.name, REMOTE_ROOT)
        if not rel:
            rel = local_path.name
        remote_dir_rel, filename = (rel.rsplit("/", 1) if "/" in rel else ("", rel))
        target_dir = REMOTE_ROOT + (remote_dir_rel + "/" if remote_dir_rel else "")
        policy = str(conflict_policy or "rename").strip().lower()
        if policy not in ("rename", "overwrite", "skip"):
            policy = "rename"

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
                if policy == "skip" and self._remote_size(filename) is not None:
                    raise TransferSkipped(
                        f"远程已存在同名文件，已跳过：{rel}", final_name=rel)
                if policy == "overwrite":
                    final_name = filename
                else:
                    try:
                        names = self._remote_names(target_dir)
                    except Exception:
                        names = None
                    final_name = self.unique_remote_name(filename, names, target_dir)
                final_rel = f"{remote_dir_rel}/{final_name}" if remote_dir_rel else final_name
                # v4: deterministic temp name per (device, remote,
                # local) — stable across retries of the same task, so
                # a resumed upload finds the SAME temp file.
                temp_key = uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"{self.device.id}|{final_rel}|{local_path}").hex[:8]
                temp_name = f"{final_name}.{temp_key}{TEMP_SUFFIX}"
                size = local_path.stat().st_size
                old_timeout = self.ftp.timeout
                ftp_snapshot = self.ftp
                # v4 resume: append only when the server temp exists
                # with exactly the expected size.
                resume_offset = 0
                if resume_from and resume_from > 0:
                    temp_size = self._remote_size(temp_name)
                    if temp_size is None:
                        debug_log(f"上传续传：临时文件已不在服务器，从零开始: {temp_name}")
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
            debug_log(f"开始上传: {local_path.name} -> {self.device.host}:{REMOTE_ROOT}{final_rel} "
                      f"(临时名: {temp_name}; 大小: {format_size(size)}; 策略: {policy})")

            # -- data transfer (NOT holding the lock, audit #2) ---------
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
                        sent += len(data)
                        progress_callback(sent, size)
                    ftp_snapshot.storbinary(f"STOR {temp_name}", fp,
                                            blocksize=BUFFER_SIZE, callback=callback,
                                            rest=sent or None)

            def _paused_now() -> bool:
                try:
                    return bool(is_paused and is_paused())
                except Exception:
                    return False

            def _cleanup_temp_after_cancel() -> None:
                # v4: a pause KEEPS the temp file so the upload can be
                # resumed; a real cancel deletes it (v3 behaviour).
                if _paused_now():
                    debug_log(f"上传已暂停，保留临时文件以便续传: {temp_name}")
                    return
                if self._reset_after_cancel():
                    self._delete_temp_if_safe(temp_name, size, target_dir)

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
                debug_log(f"上传或提交收到异常响应: {exc!r}")
                if self._confirm_upload_after_error(temp_name, final_name, size,
                                                    exc, target_dir):
                    return final_rel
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
            with self.lock:
                if self.ftp is not ftp_snapshot:
                    # The connection was replaced mid-transfer (abort /
                    # reconnect); the temp file belongs to the old one.
                    raise TransferOutcomeUncertain(
                        "上传过程中连接被重置，未确认提交结果。",
                        final_name=final_rel)
                assert self.ftp is not None
                self.ftp.cwd(target_dir)
                if policy == "overwrite":
                    if self._remote_size(final_name) is not None:
                        try:
                            self.ftp.delete(final_name)
                        except Exception as exc:
                            debug_log(f"覆盖前删除旧文件失败: {exc!r}")
                elif self._remote_size(final_name) is not None:
                    # Taken between the listing and the rename: pick a
                    # fresh unique name instead of overwriting (#1).
                    final_name = self.unique_remote_name(filename, None, target_dir)
                    final_rel = f"{remote_dir_rel}/{final_name}" if remote_dir_rel else final_name
                    debug_log(f"提交前发现同名文件，改用新名称: {final_rel}")
                self.ftp.rename(temp_name, final_name)
                final_size = self._remote_size(final_name)
                if final_size is not None and final_size != size:
                    raise IOError(f"提交后大小核验不一致：期望 {size}，实际 {final_size}")
                self._touch()
                debug_log(f"上传完成并重命名成功: {final_rel}")
                return final_rel
        finally:
            self.transfer_active.clear()
            self._transfer_owner = None

    def download(self, remote_name: str, local_path: Path, progress_callback,
                 remote_size: int = 0, cancel_event=None,
                 resume_from: int = 0, is_paused=None) -> Path:
        """Download with resume from the temp file.

        ``resume_from`` is the offset the caller (engine) believes
        the download had reached; the temp file's actual size is
        authoritative — a mismatch is logged and the temp size wins.
        ``is_paused`` is an optional callable returning True when the
        cancel was a pause: the temp file is then KEPT (v4) instead of
        being deleted, so a later resume continues from it.
        """
        rel = normalise_remote_rel_path(remote_name, REMOTE_ROOT)
        if not rel:
            raise ValueError("远程文件名无效")
        local_path = Path(local_path)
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

        self.transfer_active.set()
        self._transfer_owner = threading.get_ident()
        try:
            with self.lock:
                self.ensure_connected()
                assert self.ftp is not None
                self.ftp.cwd(REMOTE_ROOT)
                old_timeout = self.ftp.timeout
                ftp_snapshot = self.ftp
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
                        with temp_path.open("ab" if resume_from else "wb") as fp:
                            def callback(data):
                                nonlocal received
                                if cancel_event and cancel_event.is_set():
                                    raise TransferCancelled("用户取消")
                                fp.write(data)
                                received += len(data)
                                progress_callback(received, remote_size)
                            ftp_snapshot.retrbinary(
                                f"RETR {rel}", callback, blocksize=BUFFER_SIZE,
                                rest=resume_from or None)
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
                        raise IOError(f"下载大小核验不一致：期望 {remote_size}，实际 {received}")
                else:
                    debug_log("远程大小未知（0），本次下载无法按大小核验")
                break
            else:
                raise IOError("下载重试后仍未完成")
            # Resolve the final name under a lock at replace() time (#5):
            # two parallel downloads of the same name cannot both
            # claim the same final path.
            with _LOCAL_RESOLVE_LOCK:
                final_path = unique_local_path(local_path)
                temp_path.replace(final_path)
            self._touch()
            debug_log(f"下载完成: {final_path}")
            return final_path
        finally:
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
_MONTHS = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
           "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}


def _parse_unix_list_time(month: str, day: str, time_or_year: str) -> str:
    """Best-effort 'Jan  1 12:00' / 'Jan  1  2024' -> 'YYYY-MM-DD HH:MM'."""
    try:
        mon = _MONTHS.get(month, 1)
        day_i = int(day)
        if ":" in time_or_year:
            year = time.localtime().tm_year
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
        self.connections = {d.id: FTPConnection(d) for d in devices}
        self.lock = threading.RLock()

    def update_devices(self, devices: List[Device]):
        with self.lock:
            current, wanted = set(self.connections), {d.id for d in devices}
            for device_id in current - wanted:
                self.connections[device_id].close()
                del self.connections[device_id]
            for device in devices:
                if device.id not in self.connections:
                    self.connections[device.id] = FTPConnection(device)
                else:
                    self.connections[device.id].device = device

    def get(self, device_id: str) -> FTPConnection:
        return self.connections[device_id]

    def close_all(self):
        for conn in list(self.connections.values()):
            conn.close()
