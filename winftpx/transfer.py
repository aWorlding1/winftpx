# -*- coding: utf-8 -*-
"""Transfer engine — toolkit-agnostic, thread-based.

Replaces v1's ``_transfer_worker`` / ``_needed_workers_locked`` /
``device_inflight`` machinery, which had races (workers could exit
while tasks were still queued, ``active_worker_count`` could drift,
and a task for one device could block workers for all devices).

Design:
- One daemon worker thread per device, pulling only that device's
  queue → same device is strictly serial, different devices run in
  parallel.
- A Condition-based concurrency limiter bounds total concurrency
  (default 3, configurable in runtime settings). Unlike v2's
  semaphore, changing the bound never creates a second semaphore,
  so in-flight permits are never double-counted (audit #17).
- Progress callbacks are throttled in the engine (default 120 ms per
  task) and now receive done/total bytes, not just a percent (v3):
  ``on_task_progress(task, done, total, speed)``. The UI derives
  percent / ETA from done/total itself.
- All UI contact goes through ``post_to_ui(fn)`` supplied by the
  frontend (Qt: a signal; Tk: a queue + ``after``). The engine never
  touches a widget directly, so it cannot crash the UI thread.
- A worker thread can never die on a callback exception (audit #6):
  the per-task body is wrapped, a failed task is marked failed and
  finished, and the worker keeps pulling.
- shutdown() joins device workers with a timeout (audit #7).
- Upload result handling is the regression test for the v1 bug:
  ``FTPConnection.upload`` returns a plain ``str`` final name, and
  the engine does ``final_name = conn.upload(...)`` — no tuple.
- Folder transfer (v3): LocalFileItem.remote_rel_path preserves the
  folder structure on upload; downloading a directory expands it
  recursively into one task per file.
- Conflict policy (v3, UX convergence): rename / overwrite / skip,
  read from the engine's ``conflict_policy`` (set from config).
- Remote operations (v3, UX convergence): delete_remote_files() /
  create_remote_folder() run in a worker thread and report through
  ``on_remote_operation(kind, device_id, target, ok, error)``.
- v4: rename_remote() (same pattern, kind="rename"); pause/resume
  (task.paused, task.transferred kept as the resume offset, upload
  REST-resume via FTPConnection.upload(resume_from=...), download
  resume from its temp file); Device.last_remote_dir is persisted
  by ConfigManager, not by this engine.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .config import (
    DEFAULT_CONFLICT_POLICY, DEFAULT_RETRY_DOWNLOAD_ATTEMPTS,
    DEFAULT_RETRY_UPLOAD_ATTEMPTS, DOWNLOAD_RETRY_BASE_SECONDS,
    MAX_PARALLEL_TRANSFERS, MAX_RETAINED_TASKS, PROGRESS_UI_INTERVAL_MS,
    REMOTE_ROOT, atomic_write_json,
)
from .ftp_client import FTPConnection, FTPConnectionManager, TokenBucket
from .history import HistoryManager
from .logging_setup import debug_log
from .models import (
    HistoryRecord, LocalFileItem, RemoteFile, ResumeFallbackRequired,
    TransferCancelled, TransferOutcomeUncertain, TransferSkipped,
    TransferTask,
)
from .utils import (
    TEMP_SUFFIX, check_free_space, classify_error, compare_mtime,
    compact_error, format_size, full_error_text,
    is_transient_transfer_error, normalise_remote_rel_path,
    parse_remote_time, sanitise_filename, sanitise_rel_path,
)


class _ConcurrencyLimiter:
    """Condition-based limiter (audit #17).

    ``set_limit`` only changes the bound; permits already held by
    in-flight transfers stay valid, so the effective bound can never
    become ~2x the configured value the way replacing a Semaphore did.
    """

    def __init__(self, limit: int):
        self._cond = threading.Condition()
        self._limit = max(1, int(limit))
        self._active = 0

    def set_limit(self, limit: int) -> None:
        with self._cond:
            self._limit = max(1, int(limit))
            self._cond.notify_all()

    @contextmanager
    def acquire(self, cancelled=None):
        """v8 P1-1: ``cancelled`` is an optional callable; while
        waiting for a slot it is polled every 50 ms, and a True result
        raises TransferCancelled instead of letting the task run to
        completion after its cancel. (The old Condition.wait() never
        returned early, so a task cancelled while queued behind a slow
        transfer still uploaded in full — and shutdown() could not
        stop a task that had just won the permit either.)
        """
        with self._cond:
            while self._active >= self._limit:
                if cancelled is not None:
                    try:
                        if cancelled():
                            raise TransferCancelled("用户取消")
                    except TransferCancelled:
                        raise
                    except Exception:
                        pass  # a broken predicate must not wedge the queue
                self._cond.wait(timeout=0.05)
            self._active += 1
        try:
            yield
        finally:
            with self._cond:
                self._active = max(0, self._active - 1)
                self._cond.notify_all()


# v7 integration (A-11 residual): how long a transfer attempt waits
# for a background thumbnail/search worker to release the device
# connection before giving up and hitting the busy entry check.
# Thumbnails are small and short-lived; 2 s covers them without
# stalling a user-initiated transfer noticeably.
BUSY_WAIT_SECONDS = 2.0


class TransferEngine:
    def __init__(self, connections: FTPConnectionManager,
                 history: HistoryManager,
                 post_to_ui: Callable[[Callable[[], None]], None],
                 max_parallel: int = MAX_PARALLEL_TRANSFERS,
                 progress_interval_ms: int = PROGRESS_UI_INTERVAL_MS,
                 conflict_policy: str = DEFAULT_CONFLICT_POLICY,
                 max_attempts_download: int = DEFAULT_RETRY_DOWNLOAD_ATTEMPTS,
                 max_attempts_upload: int = DEFAULT_RETRY_UPLOAD_ATTEMPTS,
                 retry_base_seconds: float = DOWNLOAD_RETRY_BASE_SECONDS,
                 queue_path: Optional[Path] = None,
                 stall_timeout_seconds: int = 30):
        self.connections = connections
        self.history = history
        self.post_to_ui = post_to_ui
        self.max_parallel = max(1, int(max_parallel))
        self.progress_interval_s = max(0.05, progress_interval_ms / 1000.0)
        self.limiter = _ConcurrencyLimiter(self.max_parallel)
        self.conflict_policy = self._validate_policy(conflict_policy)
        # v5 S2/S7: TOTAL attempts per direction (1 = no retry).
        self.max_attempts_download = max(1, int(max_attempts_download))
        self.max_attempts_upload = max(1, int(max_attempts_upload))
        self.retry_base_seconds = max(0.1, float(retry_base_seconds))
        # v5 M2: queue persistence. Defaults to <history dir>/queue.json;
        # an explicit path (tests) overrides it.
        self._queue_path = (Path(queue_path) if queue_path is not None
                            else Path(history.path).parent / "queue.json")
        # v6 M8: trash lives next to queue.json / history.
        self._data_dir = Path(history.path).parent
        # v6 M1: drop local download temps left by a crashed run
        # (older than the default 7 days; the UI re-runs this with
        # the configured temp_max_age_days at startup too). A deleted
        # temp only costs a restart-from-zero — resume re-validates
        # the temp size before trusting it.
        try:
            self.cleanup_local_temps()
        except Exception as exc:
            debug_log(f"启动清理本地临时文件失败: {exc!r}")
        # v5 M10: shared token bucket for the global speed limit.
        self._rate_limiter: Optional[TokenBucket] = None
        self._speed_limit_kbps = 0
        # v7 S2: one token bucket per speed-limited device (keyed by
        # device id); devices with speed_limit_kbps == 0 use the
        # global bucket above.
        self._device_limiters: Dict[str, TokenBucket] = {}
        # v7 M1: stall watchdog — a task with no progress for this
        # many seconds is interrupted and retried as a disconnection.
        # Config key: settings["stall_timeout_seconds"], default 30.
        self.stall_timeout_seconds = max(1, int(stall_timeout_seconds))
        # v5 S3: when True, an upload whose remote file is provably
        # identical (size + mtime) is skipped at run time with
        # skip_reason "未改动" instead of being sent again.
        self.incremental_skip = False
        self.tasks: Dict[str, TransferTask] = {}
        self.device_queues: Dict[str, queue.Queue] = {}
        self.device_workers: Dict[str, threading.Thread] = {}
        self.cancel_events: Dict[str, threading.Event] = {}
        self.cancelled_task_ids: set = set()
        self._lock = threading.RLock()
        self._closing = False
        self._last_progress_emit: Dict[str, float] = {}
        # v5 §2.5: background threads (dir expansion, remote ops) are
        # tracked so shutdown() can wait for them too.
        self._bg_threads: set = set()
        self._bg_lock = threading.Lock()
        # UI callbacks, set by the frontend. All are invoked on the UI
        # thread via post_to_ui, never directly from a worker.
        self.on_task_started: Optional[Callable[[TransferTask], None]] = None
        # v3 signature: (task, done_bytes, total_bytes, speed_bytes_per_sec)
        self.on_task_progress: Optional[
            Callable[[TransferTask, int, int, float], None]] = None
        self.on_task_finished: Optional[Callable[[TransferTask], None]] = None
        # Remote operations: (kind, device_id, target, ok, error).
        # kind is "delete", "create_folder", "rename" or "expand".
        self.on_remote_operation: Optional[
            Callable[[str, str, str, bool, str], None]] = None

    # -- configuration --------------------------------------------------
    @staticmethod
    def _validate_policy(policy: str) -> str:
        policy = str(policy or "").strip().lower()
        return policy if policy in ("rename", "overwrite", "skip", "newer") \
            else DEFAULT_CONFLICT_POLICY

    def set_conflict_policy(self, policy: str) -> str:
        self.conflict_policy = self._validate_policy(policy)
        return self.conflict_policy

    def set_speed_limit(self, kbps: int) -> int:
        """v5 M10: set the global speed limit in KB/s (0 = unlimited).

        One token bucket is shared by every transfer; the engine
        passes it to each upload/download call and also installs it
        on the live connections so direct calls are throttled too.
        Returns the stored value.
        """
        kbps = max(0, int(kbps))
        self._speed_limit_kbps = kbps
        if kbps <= 0:
            self._rate_limiter = None
        elif self._rate_limiter is None:
            self._rate_limiter = TokenBucket(kbps * 1024)
        else:
            self._rate_limiter.set_rate(kbps * 1024)
        for conn in list(self.connections.connections.values()):
            conn.rate_limiter = self._rate_limiter
        return kbps

    def _limiter_for(self, device_id: str) -> Optional[TokenBucket]:
        """v7 S2: the token bucket a task on this device is throttled
        with. A device with speed_limit_kbps > 0 gets its own bucket
        (created on first use, rate updated when the setting
        changes); 0 means "follow the global limit" (the shared
        bucket, None when unlimited)."""
        try:
            conn = self.connections.get(device_id)
            kbps = int(getattr(conn.device, "speed_limit_kbps", 0) or 0) \
                if conn is not None else 0
        except Exception:
            kbps = 0
        if kbps <= 0:
            return self._rate_limiter
        bucket = self._device_limiters.get(device_id)
        if bucket is None:
            bucket = TokenBucket(kbps * 1024)
            self._device_limiters[device_id] = bucket
        elif int(bucket.rate) != kbps * 1024:
            bucket.set_rate(kbps * 1024)
        return bucket

    def set_retry_settings(self, download_attempts: Optional[int] = None,
                           upload_attempts: Optional[int] = None,
                           base_seconds: Optional[float] = None) -> None:
        """v5 S7: retry policy. Attempts are TOTAL attempts per
        direction (1 = no retry); base_seconds is the first backoff
        delay, doubled on each further attempt."""
        if download_attempts is not None:
            self.max_attempts_download = max(1, min(5, int(download_attempts)))
        if upload_attempts is not None:
            self.max_attempts_upload = max(1, min(5, int(upload_attempts)))
        if base_seconds is not None:
            self.retry_base_seconds = max(0.1, min(10.0, float(base_seconds)))

    def _start_bg_thread(self, target, args, name: str) -> threading.Thread:
        """Start a tracked daemon thread (dir expansion / remote ops).

        Tracked threads are joined by shutdown() (v5 audit §2.5) so
        they cannot reconnect or enqueue after the UI has closed.
        """
        def _run():
            try:
                target(*args)
            finally:
                with self._bg_lock:
                    self._bg_threads.discard(threading.current_thread())

        thread = threading.Thread(target=_run, name=name, daemon=True)
        with self._bg_lock:
            self._bg_threads.add(thread)
        thread.start()
        return thread

    def apply_runtime(self, max_parallel: int, progress_interval_ms: int) -> None:
        with self._lock:
            self.max_parallel = max(1, int(max_parallel))
            self.progress_interval_s = max(0.05, int(progress_interval_ms) / 1000.0)
            # Audit #17: adjust the bound in place; do NOT replace the
            # limiter (in-flight permits keep counting against it).
            self.limiter.set_limit(self.max_parallel)

    # -- enqueue ----------------------------------------------------------
    def enqueue(self, task: TransferTask) -> bool:
        """Enqueue a task for its device worker. Returns False when an
        identical live task (same device, direction, local and remote
        path) is already queued/running — v5 audit §2.1: without this,
        two identical downloads share one temp file and two identical
        uploads race each other. A re-enqueue of the SAME task object
        (resume) is never treated as a duplicate.
        """
        with self._lock:
            if self._closing:
                return False
            for other in self.tasks.values():
                if other.task_id == task.task_id:
                    continue
                if (other.device_id == task.device_id
                        and other.direction == task.direction
                        and other.local_path == task.local_path
                        and other.remote_path == task.remote_path
                        and other.status in ("等待", "传输中", "重试中", "已暂停")):
                    debug_log(f"重复任务已忽略（已有相同任务在队列中）: {task.task_id}")
                    return False
            self.tasks[task.task_id] = task
            q = self.device_queues.setdefault(task.device_id, queue.Queue())
            q.put(task)
            if task.device_id not in self.device_workers or \
                    not self.device_workers[task.device_id].is_alive():
                worker = threading.Thread(
                    target=self._device_worker, args=(task.device_id,),
                    name=f"ftp-device-{task.device_id}", daemon=True)
                self.device_workers[task.device_id] = worker
                worker.start()
            return True

    def enqueue_uploads(self, items: List[LocalFileItem], devices) -> int:
        """Build one task per (item, device). Returns task count.

        v3: ``item.remote_rel_path`` (e.g. "照片/2026/a.jpg") is used
        when set, so a queued folder keeps its structure on the
        device; otherwise the basename is uploaded to the root.
        v5 M7: ``item.is_dir`` creates a directory-only task (no bytes
        sent). v5 §2.1: the local mtime is captured per item so a
        resume can tell whether the file changed while paused.
        """
        total = 0
        for item in items:
            item.status = "uploading"
            item.error = ""
            item.transferred = 0
            # v8 A-U2 (integration): do NOT clear task_ids before the
            # dedup below. Clearing drops the row's link to a live
            # task on another device that this call does not touch
            # (e.g. re-sending to device B orphans device A's live
            # task). Keep only ids that still point at a live task;
            # stale (completed/failed/...) ids are dropped, and the
            # dedup branch below re-adds the live duplicate instead
            # of creating a second task.
            with self._lock:
                live = {tid: self.tasks.get(tid) for tid in item.task_ids}
            kept = [tid for tid, t in live.items()
                    if t is not None and t.status in (
                        "等待", "传输中", "重试中", "已暂停")]
            item.task_ids = kept
            item.device_results = {
                t.device_id: t.status
                for t in (live[tid] for tid in kept)
                if t is not None}
            item.checked = False
            rel = None
            try:
                rel = normalise_remote_rel_path(
                    item.remote_rel_path or Path(item.path).name, REMOTE_ROOT)
            except ValueError as exc:
                # v8 P3-4(a): a ".." in the queued path is refused by
                # normalise now — fall back to the bare filename
                # instead of dropping the upload or misplacing it.
                debug_log(f"上传路径含 '..'，改用文件名: {exc!r}")
                rel = None
            if not rel:
                rel = Path(item.path).name
            try:
                local_mtime = Path(item.path).stat().st_mtime
            except OSError:
                local_mtime = 0.0
            for device in devices:
                task = TransferTask(
                    task_id=uuid.uuid4().hex, direction="upload",
                    device_id=device.id,
                    device_name=device.display_name,
                    local_path=item.path,
                    remote_path=REMOTE_ROOT + rel,
                    size=0 if item.is_dir else item.size,
                    local_file_id=item.id, is_dir=item.is_dir,
                    local_mtime=local_mtime)
                if self.enqueue(task):
                    item.task_ids.append(task.task_id)
                    item.device_results[device.id] = "上传中"
                    total += 1
                else:
                    # v5 §2.1: deduped — keep the item pointing at the
                    # live task it duplicates, so the UI can still
                    # track the running transfer. (enqueue_uploads
                    # clears item.task_ids / device_results above, so
                    # without this the item would lose its live task.)
                    # v6 U1: also point the live task at THIS row —
                    # engine callbacks find rows by local_file_id, so
                    # a re-queued row must not leave the task pointing
                    # at the old (possibly gone) row id.
                    with self._lock:
                        for other in self.tasks.values():
                            if (other.task_id != task.task_id
                                    and other.device_id == task.device_id
                                    and other.direction == task.direction
                                    and other.local_path == task.local_path
                                    and other.remote_path == task.remote_path
                                    and other.status in ("等待", "传输中",
                                                         "重试中", "已暂停")):
                                if other.task_id not in item.task_ids:
                                    item.task_ids.append(other.task_id)
                                item.device_results[device.id] = "上传中"
                                other.local_file_id = item.id
                                break
        return total

    def enqueue_downloads(self, remote_files, device,
                          download_dir: str = "") -> int:
        """Enqueue downloads; directories are expanded recursively.

        Directory expansion does FTP I/O, so it runs in a worker
        thread instead of blocking the UI thread that called this.
        The returned count is the number of plain-file tasks enqueued
        immediately; expanded files are enqueued by the worker thread
        as they are discovered.

        v5 §2.8: the local relative path is normalised (a crafted
        server name can no longer escape LOCAL_ROOT with "..") and
        sanitised per segment (v5 M3), so a remote name with Windows
        -illegal characters lands under a legal local name.

        v7 M2: ``download_dir`` is the destination directory for
        this batch ("" = the default LOCAL_ROOT); it is stored on
        each task (``task.download_dir``) and persisted in queue.json.
        v7 M10: when the target disk cannot hold this batch plus the
        downloads already pending for the same directory, this raises
        ValueError naming the missing amount (the UI catches it and
        shows the message) and enqueues nothing. Directory
        expansions are checked again per file at send time (their
        sizes are unknown here) — see _run_task.
        """
        from .config import LOCAL_ROOT
        base = Path(download_dir) if download_dir else LOCAL_ROOT
        # v8 P3-1: a relative download_dir is relative to LOCAL_ROOT
        # (the download root), not to the process cwd — the UI only
        # ever passes absolute paths, so this only affects hand-made
        # or restored values, and it makes the pending-bytes
        # comparison below meaningful.
        if not base.is_absolute():
            base = Path(LOCAL_ROOT) / base
        total = 0
        dirs = []
        pending_tasks = []
        for remote in remote_files:
            try:
                rel = normalise_remote_rel_path(remote.rel_path or remote.name,
                                                REMOTE_ROOT)
            except ValueError as exc:
                # v8 P3-4(a): a ".." in a server-supplied name is
                # refused by normalise now — skip that file.
                debug_log(f"下载跳过含 '..' 的远程路径: {exc!r}")
                continue
            if not rel:
                debug_log(f"下载跳过无效远程路径: {remote.rel_path or remote.name!r}")
                continue
            rel = sanitise_rel_path(rel)
            if remote.is_dir:
                dirs.append((remote, rel))
                continue
            task = TransferTask(
                task_id=uuid.uuid4().hex, direction="download",
                device_id=device.id, device_name=device.display_name,
                local_path=str(base / rel),
                remote_path=REMOTE_ROOT + rel,
                size=remote.size,
                download_dir=str(download_dir or ""))
            pending_tasks.append(task)
        if pending_tasks:
            # v8 P3-1: pending bytes include PAUSED downloads (they
            # still need their bytes on resume), and directories are
            # compared by resolved path, not by string — "relsub" and
            # "/tmp/x/relsub" for the same folder must match.
            target_key = self._dir_key(str(base))
            pending_bytes = sum(
                t.size for t in self.tasks.values()
                if t.direction == "download"
                and t.status in ("等待", "传输中", "重试中", "已暂停")
                and self._dir_key(t.download_dir) == target_key)
            needed = pending_bytes + sum(t.size for t in pending_tasks)
            ok, free, missing = check_free_space(base, needed)
            if not ok:
                raise ValueError(
                    f"本地空间不足，还缺 {format_size(missing)}"
                    f"（需要 {format_size(needed)}，"
                    f"可用 {format_size(free)}）")
        for task in pending_tasks:
            if self.enqueue(task):
                total += 1
        for remote, rel in dirs:
            self._start_bg_thread(
                self._expand_download_dir,
                (remote, device, rel, str(download_dir or "")),
                f"ftp-expand-{remote.name}")
        return total

    def _expand_download_dir(self, remote, device, rel: str = "",
                             download_dir: str = "") -> None:
        """Worker thread: list a remote directory recursively and
        enqueue one download task per file, preserving structure.
        v7 M2: expanded files land in ``download_dir`` ("" = default),
        same as a direct download."""
        from .config import LOCAL_ROOT
        base = Path(download_dir) if download_dir else LOCAL_ROOT
        # v8 P3-1: same relative-to-LOCAL_ROOT rule as
        # enqueue_downloads.
        if not base.is_absolute():
            base = Path(LOCAL_ROOT) / base
        try:
            conn = self.connections.get(device.id)
            rel = rel or normalise_remote_rel_path(
                remote.rel_path or remote.name, REMOTE_ROOT)
            files = conn.list_recursive(REMOTE_ROOT + rel)
        except Exception as exc:
            debug_log(f"展开远程文件夹失败 {remote.name}: {exc!r}")
            self._ui_post(lambda: self._report_expand_failure(device, remote, exc))
            return
        for entry in files:
            try:
                entry_rel = sanitise_rel_path(
                    normalise_remote_rel_path(entry.rel_path, REMOTE_ROOT))
            except ValueError as exc:
                # v8 P3-4(a): a ".." in a server-supplied name is
                # refused by normalise now — skip that entry.
                debug_log(f"展开跳过含 '..' 的远程路径: {exc!r}")
                continue
            if not entry_rel:
                continue
            task = TransferTask(
                task_id=uuid.uuid4().hex, direction="download",
                device_id=device.id, device_name=device.display_name,
                local_path=str(base / entry_rel),
                remote_path=REMOTE_ROOT + entry_rel,
                size=entry.size,
                download_dir=str(download_dir or ""))
            self.enqueue(task)
        debug_log(f"展开远程文件夹 {remote.name}: {len(files)} 个文件已入队")

    @staticmethod
    def _dir_key(path_str: str) -> str:
        """v8 P3-1: canonical key for a download directory, for the
        pending-bytes comparison in enqueue_downloads. A relative path
        is relative to LOCAL_ROOT (the download root), not to the
        process cwd — a batch enqueued with download_dir="relsub" and
        a later batch for the same folder spelled absolute must count
        as the same directory. resolve() falls back to absolute()
        when the path cannot be resolved."""
        from .config import LOCAL_ROOT
        try:
            p = Path(str(path_str or ""))
            if not p.is_absolute():
                p = Path(LOCAL_ROOT) / p
            return str(p.resolve())
        except Exception:
            try:
                p = Path(str(path_str or ""))
                if not p.is_absolute():
                    p = Path(LOCAL_ROOT) / p
                return str(p.absolute())
            except Exception:
                return str(path_str or "")

    def _report_expand_failure(self, device, remote, exc) -> None:
        # UI hook point: surfaced through on_remote_operation so the
        # frontend can toast it without a dedicated callback.
        if self.on_remote_operation:
            self.on_remote_operation("expand", device.id, remote.name,
                                     False, full_error_text(exc))

    # -- remote operations (UX v3) ----------------------------------------
    def delete_remote_files(self, device, files) -> None:
        """Delete remote files / empty dirs in a worker thread.

        ``files`` is a list of RemoteFile (or plain names). Each result
        is reported via on_remote_operation("delete", ...). Non-empty
        directories are refused by the server (RMD fails) and reported
        as errors, never silently deleted.
        """
        self._start_bg_thread(
            self._delete_remote_files_worker, (device, list(files)),
            f"ftp-delete-{device.id}")

    def _delete_remote_files_worker(self, device, files) -> None:
        try:
            conn = self.connections.get(device.id)
        except Exception as exc:
            # v5 §2.4: the device may have been removed while the
            # worker was starting; report the failure instead of
            # dying silently with no callback at all.
            debug_log(f"删除远程：设备已不存在 {device.id}: {exc!r}")
            for entry in files:
                target = entry.name if isinstance(entry, RemoteFile) else str(entry)
                self._emit_remote_operation(
                    "delete", device.id, target, False, full_error_text(exc))
            return
        for entry in files:
            if isinstance(entry, RemoteFile):
                rel = entry.rel_path or entry.name
                is_dir = entry.is_dir
                target = entry.name
            else:
                rel, is_dir, target = str(entry), False, str(entry)
            try:
                conn.delete_remote(rel, is_dir=is_dir)
                self._emit_remote_operation("delete", device.id, target, True, "")
            except Exception as exc:
                debug_log(f"删除远程失败 {rel}: {exc!r}")
                self._emit_remote_operation(
                    "delete", device.id, target, False, full_error_text(exc))

    def create_remote_folder(self, device, name: str) -> None:
        """Create a remote folder (possibly nested) in a worker thread."""
        self._start_bg_thread(
            self._create_remote_folder_worker, (device, name),
            f"ftp-mkdir-{device.id}")

    def _create_remote_folder_worker(self, device, name: str) -> None:
        try:
            conn = self.connections.get(device.id)
        except Exception as exc:
            debug_log(f"新建远程文件夹：设备已不存在 {device.id}: {exc!r}")
            self._emit_remote_operation(
                "create_folder", device.id, name, False, full_error_text(exc))
            return
        try:
            conn.ensure_remote_dir(name)
            self._emit_remote_operation("create_folder", device.id, name, True, "")
        except Exception as exc:
            debug_log(f"新建远程文件夹失败 {name}: {exc!r}")
            self._emit_remote_operation(
                "create_folder", device.id, name, False, full_error_text(exc))

    def _emit_remote_operation(self, kind: str, device_id: str, target: str,
                               ok: bool, error: str) -> None:
        if self.on_remote_operation:
            cb = self.on_remote_operation
            self._ui_post(lambda: cb(kind, device_id, target, ok, error))

    # -- remote rename (v4) ----------------------------------------------
    def rename_remote(self, device, old_path: str, new_name: str) -> None:
        """Rename a remote file or directory in a worker thread.

        ``old_path`` may be absolute (REMOTE_ROOT + rel) or relative
        to REMOTE_ROOT; the new path stays in the same directory.
        Validation errors raise ValueError synchronously, before any
        thread is started; the FTP work and its result go through
        on_remote_operation("rename", device_id, target, ok, error).
        """
        new_name = str(new_name or "").strip()
        if not new_name or "/" in new_name or "\\" in new_name:
            raise ValueError("新名称不能为空，也不能包含 / 或 \\")
        old_rel = normalise_remote_rel_path(old_path, REMOTE_ROOT)
        if not old_rel:
            raise ValueError("重命名路径无效（不能是远程根目录）")
        self._start_bg_thread(
            self._rename_remote_worker, (device, old_rel, new_name),
            f"ftp-rename-{device.id}")

    def _rename_remote_worker(self, device, old_rel: str, new_name: str) -> None:
        parent = old_rel.rsplit("/", 1)[0] if "/" in old_rel else ""
        new_rel = f"{parent}/{new_name}" if parent else new_name
        try:
            conn = self.connections.get(device.id)
        except Exception as exc:
            debug_log(f"重命名远程：设备已不存在 {device.id}: {exc!r}")
            self._emit_remote_operation(
                "rename", device.id, old_rel, False, full_error_text(exc))
            return
        try:
            conn.rename(old_rel, new_rel)
            self._emit_remote_operation("rename", device.id, old_rel, True, "")
        except Exception as exc:
            debug_log(f"重命名远程失败 {old_rel} -> {new_rel}: {exc!r}")
            self._emit_remote_operation(
                "rename", device.id, old_rel, False, full_error_text(exc))

    # -- remote move (v6 M5) ----------------------------------------------
    def move_remote(self, device, old_path: str, new_path: str) -> None:
        """Move a remote file or directory to another folder, in a
        worker thread. ``new_path`` is the full destination path
        (relative to REMOTE_ROOT or absolute under it). The result
        goes through on_remote_operation("move", ...)."""
        old_rel = normalise_remote_rel_path(old_path, REMOTE_ROOT)
        new_rel = normalise_remote_rel_path(new_path, REMOTE_ROOT)
        if not old_rel or not new_rel:
            raise ValueError("移动路径无效（不能是远程根目录）")
        if old_rel == new_rel:
            # v7 E: moving a file onto itself is a no-op, but the UI
            # still needs its one success callback — the old silent
            # return left the move dialog with no response at all.
            self._emit_remote_operation("move", device.id, old_rel,
                                        True, "")
            return
        self._start_bg_thread(
            self._move_remote_worker, (device, old_rel, new_rel),
            f"ftp-move-{device.id}")

    def _move_remote_worker(self, device, old_rel: str, new_rel: str) -> None:
        try:
            conn = self.connections.get(device.id)
        except Exception as exc:
            debug_log(f"移动远程：设备已不存在 {device.id}: {exc!r}")
            self._emit_remote_operation(
                "move", device.id, old_rel, False, full_error_text(exc))
            return
        try:
            conn.move_remote(old_rel, new_rel)
            self._emit_remote_operation("move", device.id, old_rel, True, "")
        except Exception as exc:
            debug_log(f"移动远程失败 {old_rel} -> {new_rel}: {exc!r}")
            self._emit_remote_operation(
                "move", device.id, old_rel, False, full_error_text(exc))

    # -- pause / resume (v4) ----------------------------------------------
    def _remove_from_queue(self, device_id: str, task_id: str) -> bool:
        """Drop a still-queued task from its device queue (pause path).

        Uses the queue's own mutex; the worker may already have taken
        the task, in which case this returns False and the running
        task is paused via the abort path instead. Nothing in the
        engine calls queue.join(), so removing an item without a
        matching task_done() is harmless.
        """
        q = self.device_queues.get(device_id)
        if q is None:
            return False
        with q.mutex:
            items = [t for t in q.queue if t.task_id != task_id]
            if len(items) == len(q.queue):
                return False
            q.queue.clear()
            q.queue.extend(items)
            return True

    def pause_task(self, task_id: str) -> bool:
        """Pause a queued or running task.

        A running transfer is aborted the same way a cancel aborts
        it, but the task is marked "已暂停" (not failed/canceled),
        task.transferred is kept as the resume offset, and no retry
        attempt is consumed. A queued task is pulled out of its
        device queue. Returns True if something was paused.
        """
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None or task.paused:
                return False
            if task.status not in ("等待", "传输中", "重试中"):
                return False
            task.paused = True
        if task.status == "等待":
            self._remove_from_queue(task.device_id, task_id)
            with self._lock:
                if task.status == "等待":
                    # Still queued (or the worker only just took it
                    # and will see task.paused at the _run_task entry
                    # check, so no bytes are ever sent).
                    task.status = "已暂停"
                    return True
            # The worker started it in the meantime; fall through to abort.
        event = self.cancel_events.get(task_id)
        if event is None:
            # v6 P1-1: the worker may have created the event but not
            # registered it yet (or the dict entry was already
            # popped) — the task object itself always holds it.
            event = getattr(task, "cancel_event", None)
        if event is not None:
            event.set()
        self._abort_device(task.device_id)
        with self._lock:
            # v5 §2.11: the worker may have finished the task between
            # the status check above and the abort — a completed task
            # must not be left flagged paused.
            if task.status == "完成":
                task.paused = False
                return False
        return True

    def _refresh_local_state_for_retry(self, task: TransferTask) -> None:
        """v6 P0-2: re-stat the local file before ANY re-run of an
        upload (resume_task, retry_all_failed, retry_disconnected_
        failed, and the engine's automatic retry). If the file's size
        or mtime changed since enqueue, the server temp holds STALE
        bytes: discard the resume offset, restart from zero
        (force_restart) and record the new size/mtime. Without this,
        a same-size edit between attempts would be "committed" from
        the old temp — the STOR is skipped entirely when
        resume_offset >= size. Downloads keep their offset (the local
        file is the not-yet-written target, not the source).
        """
        if task.direction == "upload" and not task.is_dir:
            try:
                current = Path(task.local_path).stat()
            except OSError:
                current = None
            if current is not None and (
                    current.st_size != task.size
                    or (task.local_mtime
                        and abs(current.st_mtime - task.local_mtime) > 0.001)):
                debug_log(f"重试前本地文件已变（{task.local_path}），"
                          f"丢弃断点从零开始")
                task.resume_from = 0
                task.transferred = 0
                task.size = current.st_size
                task.local_mtime = current.st_mtime
                task.force_restart = True
                return
            if current is not None and not task.local_mtime:
                # First sighting (direct enqueue / old queue file):
                # seed the mtime so later attempts can detect edits.
                task.local_mtime = current.st_mtime
        task.resume_from = max(0, int(task.transferred or 0))
        task.force_restart = False

    def resume_task(self, task_id: str) -> bool:
        """Resume a paused task, reusing the same task object/id — no
        duplicate TransferTask is created. The resume offset is
        captured from task.transferred and passed to the FTP layer on
        re-run. Returns True if something was resumed.

        v5 §2.1 / v6 P0-2: for uploads, the local file is re-statted
        first (see _refresh_local_state_for_retry) — a changed local
        file discards the server temp and restarts from zero so stale
        bytes can never be committed as the new file's content.
        """
        with self._lock:
            if self._closing:
                return False
            task = self.tasks.get(task_id)
            if task is None or not task.paused or task.status != "已暂停":
                return False
            task.paused = False
            self._refresh_local_state_for_retry(task)
            task.error = ""
            task.status = "等待"
        self.enqueue(task)
        return True

    def pause_all(self) -> int:
        """Pause every pausable task. Returns how many were paused."""
        with self._lock:
            task_ids = [t.task_id for t in self.tasks.values()
                        if not t.paused
                        and t.status in ("等待", "传输中", "重试中")]
        count = 0
        for task_id in task_ids:
            if self.pause_task(task_id):
                count += 1
        return count

    def resume_all(self) -> int:
        """Resume every paused task. Returns how many were resumed."""
        with self._lock:
            task_ids = [t.task_id for t in self.tasks.values()
                        if t.paused and t.status == "已暂停"]
        count = 0
        for task_id in task_ids:
            if self.resume_task(task_id):
                count += 1
        return count

    def retry_all_failed(self) -> int:
        """v5 M6: retry every failed task at once. Returns how many
        tasks were re-queued. "待确认" tasks are NOT retried — the
        server never confirmed their outcome, and re-sending could
        create duplicates. Paused tasks are untouched. The resume
        offset is kept, so a retry continues from the transferred
        bytes when the server temp still matches (otherwise the FTP
        layer restarts from zero on its own).

        v6 P0-2: the local file is re-statted first (see
        _refresh_local_state_for_retry) — a same-size edit after the
        failure no longer gets "committed" from the stale temp.
        """
        with self._lock:
            task_ids = [t.task_id for t in self.tasks.values()
                        if t.status == "失败"]
        count = 0
        for task_id in task_ids:
            with self._lock:
                task = self.tasks.get(task_id)
                if task is None or task.status != "失败":
                    continue
                task.error = ""
                task.paused = False
                self._refresh_local_state_for_retry(task)
                task.status = "等待"
            if self.enqueue(task):
                count += 1
        return count

    def retry_disconnected_failed(self, device_id: Optional[str] = None) -> int:
        """v6 M9: retry only the failed tasks whose last error was a
        disconnection (classify_error category "断线"). The UI calls
        this when a device is probed online again after a drop, so a
        Wi-Fi outage resumes on its own. Manually cancelled / paused
        tasks are untouched, and "待确认" tasks are never retried.
        v7 R8: ``device_id`` scopes the retry to one device (the one
        that just came back online); None keeps the old whole-table
        behaviour. Without the scope, one device coming online would
        re-queue still-offline devices' tasks, which fail again and
        get retried on every later reconnect.
        Returns how many tasks were re-queued.
        """
        with self._lock:
            task_ids = [t.task_id for t in self.tasks.values()
                        if t.status == "失败"
                        and classify_error(t.error)[0] == "断线"
                        and (device_id is None
                             or t.device_id == device_id)]
        count = 0
        for task_id in task_ids:
            with self._lock:
                task = self.tasks.get(task_id)
                if task is None or task.status != "失败":
                    continue
                task.error = ""
                task.paused = False
                self._refresh_local_state_for_retry(task)
                task.status = "等待"
            if self.enqueue(task):
                count += 1
        return count

    def set_task_conflict_policy(self, task_id: str, policy: str) -> bool:
        """v6 M7: per-task conflict-policy override ("" clears it and
        the task uses the engine's global policy again). Only live
        (not yet finished) tasks can be changed. Returns True when
        the task was found and updated."""
        policy = str(policy or "").strip().lower()
        if policy and policy not in ("rename", "overwrite", "skip", "newer"):
            return False
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None or task.status in ("完成", "已取消", "待确认",
                                              "已转移"):
                return False
            task.conflict_policy_override = policy
            return True

    def move_task(self, task_id: str, direction: str) -> bool:
        """v7 M7: move a not-yet-started task within its device's
        queue ("up" / "down" / "top"). Only waiting tasks move — a
        running task is already dequeued and returns False. The new
        order is persisted to queue.json, and the device worker pulls
        from the reordered queue, so execution order == queue order.
        Returns True when the task moved; False when it is already at
        the edge, the task is not waiting, or the direction is
        invalid.
        """
        direction = str(direction or "").strip().lower()
        if direction not in ("up", "down", "top"):
            return False
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None or task.status != "等待":
                return False
            q = self.device_queues.get(task.device_id)
            if q is None:
                return False
            with q.mutex:
                items = list(q.queue)
                idx = next((i for i, t in enumerate(items)
                            if t.task_id == task_id), None)
                if idx is None:
                    return False
                if direction == "up":
                    if idx == 0:
                        return False
                    items[idx - 1], items[idx] = items[idx], items[idx - 1]
                elif direction == "down":
                    if idx == len(items) - 1:
                        return False
                    items[idx + 1], items[idx] = items[idx], items[idx + 1]
                else:  # "top"
                    if idx == 0:
                        return False
                    items.insert(0, items.pop(idx))
                q.queue.clear()
                q.queue.extend(items)
            # Mirror the new queue order in self.tasks (dict order is
            # what save_queue_to_disk writes), so the move survives a
            # restart: the device's waiting tasks are re-emitted in
            # queue order at the position of the first one.
            # v8 P1-2: only tasks ACTUALLY in the queue snapshot are
            # skipped here — a dequeued-but-not-started task (waiting
            # for a limiter slot, status still "等待") is not in
            # ``items`` and must be kept in place, not dropped. The
            # old code skipped every "waiting" task of the device, so
            # one move silently deleted such a task from the books
            # (pause/dedup/restart all lost it).
            rebuilt: Dict[str, TransferTask] = {}
            inserted = False
            queued_ids = {t.task_id for t in items}
            for tid, t in self.tasks.items():
                if t.device_id == task.device_id and t.status == "等待":
                    if t.task_id in queued_ids:
                        if not inserted:
                            for wt in items:
                                rebuilt[wt.task_id] = wt
                            inserted = True
                        continue
                    rebuilt[tid] = t
                    continue
                rebuilt[tid] = t
            if not inserted:
                for wt in items:
                    rebuilt[wt.task_id] = wt
            self.tasks = rebuilt
        self.save_queue_to_disk()
        return True

    def retarget_task(self, task_id: str, new_device_id: str) -> bool:
        """v8 M1: move a FAILED or PAUSED task to another device.

        The original task is marked "已转移" (a terminal marker, like
        "失败" — visible in this session, not persisted to queue.json;
        save_queue_to_disk only stores tasks that still have work to
        do) and a fresh task for the new device is enqueued (new id,
        "等待", resume offset 0 — the old device's temp is useless on
        the new device: the upload temp key and the download temp key
        both include the device id). The new task keeps direction,
        paths, size, conflict-policy override and download dir; the
        remote mtime is NOT carried over (it described the old
        device's file — the new attempt captures it fresh). Returns
        True when the new task was enqueued; False when the task is
        not failed/paused, the new device does not exist or is the
        same device, or an identical live task already exists there
        (in which case the "已转移" marker is rolled back so the
        original stays retryable). The new task is a normal queue
        entry — the UI finds it by (device_id, direction, local_path,
        remote_path, status "等待") — and its order is persisted by
        save_queue_to_disk like any enqueue.
        """
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None or task.status not in ("失败", "已暂停"):
                return False
            if not new_device_id or new_device_id == task.device_id:
                return False
            new_conn = self.connections.get(new_device_id)
            if new_conn is None:
                return False
            new_task = TransferTask(
                task_id=uuid.uuid4().hex, direction=task.direction,
                device_id=new_device_id,
                device_name=new_conn.device.display_name,
                local_path=task.local_path, remote_path=task.remote_path,
                size=task.size, local_file_id=task.local_file_id,
                is_dir=task.is_dir, local_mtime=task.local_mtime,
                conflict_policy_override=task.conflict_policy_override,
                download_dir=task.download_dir)
            task.status = "已转移"
            task.error = ""
        if not self.enqueue(new_task):
            with self._lock:
                if task.status == "已转移":
                    task.status = "失败"
            return False
        self.save_queue_to_disk()
        return True

    def verify_task(self, task_id: str) -> bool:
        """v8 S8: post-transfer spot check — re-download the remote
        file to a temp file and compare sha256 with the local file.
        Off by default; the UI calls it only when the user taps
        "校验" on a completed task (from a worker thread — this runs
        synchronously and does network I/O). Upload tasks compare the
        local source against the remote file; download tasks compare
        the downloaded local file against the remote file. Returns
        True only when the hashes match. Returns False when the task
        is not completed, is a directory task, was skipped (nothing
        was transferred to check), either side is missing, or the
        hashes differ. A busy connection raises RuntimeError("连接正
        忙于传输") instead of returning False, so the UI can tell
        "try again later" apart from "mismatch"."""
        with self._lock:
            task = self.tasks.get(task_id)
            if (task is None or task.status != "完成" or task.is_dir
                    or task.skipped):
                return False
            local_path = Path(task.local_path)
            remote_path = task.remote_path
            device_id = task.device_id
            size = task.size
        if not local_path.is_file():
            return False
        conn = self.connections.get(device_id)
        if conn is None:
            return False
        try:
            rel = normalise_remote_rel_path(
                remote_path[len(REMOTE_ROOT):]
                if remote_path.startswith(REMOTE_ROOT) else remote_path,
                REMOTE_ROOT)
        except ValueError:
            return False
        if not rel:
            return False
        # A unique name that does not exist yet — download() would
        # rename away from a pre-created file (unique_local_path).
        tmp = local_path.parent / (".verify-" + uuid.uuid4().hex[:8])
        try:
            conn.download(rel, tmp, lambda done, total: None,
                          remote_size=size)
            h_local = hashlib.sha256()
            with local_path.open("rb") as fp:
                for chunk in iter(lambda: fp.read(1024 * 1024), b""):
                    h_local.update(chunk)
            h_remote = hashlib.sha256()
            with tmp.open("rb") as fp:
                for chunk in iter(lambda: fp.read(1024 * 1024), b""):
                    h_remote.update(chunk)
            return h_local.digest() == h_remote.digest()
        except RuntimeError as exc:
            if "连接正忙于传输" in str(exc):
                raise
            debug_log(f"校验任务失败 {task_id}: {exc!r}")
            return False
        except Exception as exc:
            debug_log(f"校验任务失败 {task_id}: {exc!r}")
            return False
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    # -- stale temp cleanup (v6 M1) -------------------------------------
    def cleanup_temp_for_task(self, task: TransferTask) -> bool:
        """Delete the server temp file for one upload task (best
        effort; returns True when the delete was issued — the server
        may still report "not there"). The temp name is deterministic
        (FTPConnection.temp_name_for), so no upload needs to run.
        Downloads have no server temp; their local temp is pruned by
        cleanup_local_temps()."""
        if task.direction != "upload" or task.is_dir:
            return False
        conn = self.connections.get(task.device_id)
        if conn is None:
            return False
        rel = normalise_remote_rel_path(
            task.remote_path[len(REMOTE_ROOT):]
            if task.remote_path.startswith(REMOTE_ROOT)
            else task.remote_path, REMOTE_ROOT)
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        target_dir = REMOTE_ROOT + (parent + "/" if parent else "")
        temp_name = FTPConnection.temp_name_for(
            task.device_id, rel, Path(task.local_path), task.task_id)
        try:
            conn.delete_temp_file(temp_name, target_dir)
            return True
        except Exception as exc:
            debug_log(f"清理任务临时文件失败 {temp_name}: {exc!r}")
            return False

    def cleanup_stale_temps(self, device, max_age_days: int = 7) -> int:
        """v6 M1: delete server temp files (``*.uploading``) in the
        device's remote tree that are older than ``max_age_days``
        (default 7, from config key ``temp_max_age_days``). Listing
        failures are logged and return 0 — never a crash. Returns how
        many temps were deleted.
        v7 R4: the whole remote tree is scanned via list_recursive()
        (the v6 version only listed the root, so temps next to folder
        uploads were never cleaned). v7 R5: temps belonging to a live
        task of this device (waiting / transferring / retrying) are
        skipped even when old — deleting one mid-transfer breaks the
        commit. A paused task's expired temp is still cleared by
        design (resume restarts from zero and self-heals).
        """
        conn = self.connections.get(device.id)
        if conn is None:
            return 0
        try:
            max_age_days = int(max_age_days)
        except (TypeError, ValueError):
            max_age_days = 7
        max_age_days = max(1, min(365, max_age_days))
        cutoff = time.time() - max_age_days * 86400.0
        # v7 R5: temp paths (root-relative) owned by live tasks.
        live_temps = set()
        with self._lock:
            for task in self.tasks.values():
                if (task.device_id != device.id
                        or task.direction != "upload" or task.is_dir
                        or task.status not in ("等待", "传输中", "重试中")):
                    continue
                rel = normalise_remote_rel_path(
                    task.remote_path[len(REMOTE_ROOT):]
                    if task.remote_path.startswith(REMOTE_ROOT)
                    else task.remote_path, REMOTE_ROOT)
                parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
                temp_name = FTPConnection.temp_name_for(
                    task.device_id, rel, Path(task.local_path),
                    task.task_id)
                live_temps.add(f"{parent}/{temp_name}"
                               if parent else temp_name)
        removed = 0
        try:
            entries = conn.list_recursive(REMOTE_ROOT)
        except Exception as exc:
            debug_log(f"清理过期临时文件：远程列表失败: {exc!r}")
            return 0
        for entry in entries:
            if not entry.name.endswith(TEMP_SUFFIX):
                continue
            entry_rel = entry.rel_path or entry.name
            if entry_rel in live_temps:
                continue
            mtime = parse_remote_time(entry.modified) or 0.0
            if mtime and mtime >= cutoff:
                continue
            # No timestamp at all: only delete when the file is
            # definitely old — the listing gave no date, so skip it
            # rather than deleting a live transfer's temp.
            if not mtime:
                continue
            parent_rel = (entry_rel.rsplit("/", 1)[0]
                          if "/" in entry_rel else "")
            remote_dir = REMOTE_ROOT + (parent_rel + "/"
                                        if parent_rel else "")
            try:
                conn.delete_temp_file(entry.name, remote_dir)
                removed += 1
            except Exception as exc:
                debug_log(f"清理过期临时文件失败 {entry_rel}: {exc!r}")
        return removed

    def cleanup_local_temps(self, max_age_days: int = 7) -> int:
        """v6 M1: delete local download temps (``*.uploading`` under
        LOCAL_ROOT) older than ``max_age_days``. Called at startup so
        a crashed run does not leave stale prefixes on disk. Returns
        how many files were deleted."""
        from .config import LOCAL_ROOT
        try:
            max_age_days = int(max_age_days)
        except (TypeError, ValueError):
            max_age_days = 7
        max_age_days = max(1, min(365, max_age_days))
        cutoff = time.time() - max_age_days * 86400.0
        removed = 0
        root = Path(LOCAL_ROOT)
        if not root.exists():
            return 0
        for temp in root.rglob(f"*{TEMP_SUFFIX}"):
            try:
                if temp.is_file() and temp.stat().st_mtime < cutoff:
                    temp.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        return removed

    # -- trash (v6 M8) ---------------------------------------------------
    def trash_backup(self, device, remote_paths) -> str:
        """Back up remote files into the local trash before they are
        deleted, so an undo is possible. ``remote_paths`` are paths
        relative to REMOTE_ROOT (or absolute under it). Only FILES are
        backed up — directories are not (their contents would need a
        recursive download; the UI deletes them directly). Returns the
        trash id (a timestamp + random hex). The backup lives in
        ``data_dir/trash/<trash_id>/`` with a ``manifest.json`` that
        records device id/name, each file's remote path and size, and
        the backup time. A download failure for one file is logged and
        skipped; the trash id is still returned when at least one
        file was backed up ("" when nothing could be backed up)."""
        conn = self.connections.get(device.id)
        if conn is None:
            return ""
        # v7 R6: the backup downloads on this device's connection —
        # starting one while another thread is transferring on it
        # would interleave two data streams on one control connection
        # (and the old code even cleared the live transfer's busy
        # flag when the backup finished). Refuse loudly so the UI can
        # say "传输进行中，稍后再删".
        if conn.is_busy:
            raise RuntimeError("传输进行中，稍后再删")
        # v7 D-P2-1: connect first so the size probe below has a
        # connection to ask (a bare assert used to crash it); a
        # failed connect is logged and the per-file downloads fail
        # the same way, so nothing is lost.
        try:
            conn.ensure_connected()
        except Exception as exc:
            debug_log(f"回收站备份：建立连接失败: {exc!r}")
        trash_id = (time.strftime("%Y%m%d%H%M%S")
                    + "-" + uuid.uuid4().hex[:8])
        trash_dir = self._data_dir / "trash" / trash_id
        trash_dir.mkdir(parents=True, exist_ok=True)
        manifest_files = []
        for raw in remote_paths:
            rel = normalise_remote_rel_path(raw, REMOTE_ROOT)
            if not rel:
                continue
            try:
                size = conn.remote_size(rel) or 0
            except Exception:
                size = 0
            local = trash_dir / sanitise_filename(
                rel.rsplit("/", 1)[-1] or "file")
            # Avoid collisions inside one trash dir.
            if local.exists():
                local = trash_dir / sanitise_filename(
                    f"{local.stem}-{uuid.uuid4().hex[:6]}{local.suffix}")
            try:
                conn.download(rel, local,
                              lambda done, total: None,
                              remote_size=size)
            except Exception as exc:
                debug_log(f"回收站备份失败 {rel}: {exc!r}")
                continue
            manifest_files.append({
                "remote_path": REMOTE_ROOT + rel,
                "local_name": local.name,
                "size": size,
            })
        if not manifest_files:
            shutil.rmtree(trash_dir, ignore_errors=True)
            return ""
        manifest = {
            "trash_id": trash_id,
            "device_id": device.id,
            "device_name": getattr(device, "name", ""),
            "created_at": time.time(),
            "files": manifest_files,
        }
        atomic_write_json(trash_dir / "manifest.json", manifest)
        return trash_id

    def list_trash(self) -> list:
        """List trash entries (newest first). Each dict: trash_id,
        device_id, device_name, created_at, file_count, total_size,
        manifest_missing (v8 P2-3).

        v8 P2-3: ``total_size`` is the ACTUAL disk bytes of the
        backed-up files (the manifest "size" is display-only — with
        SIZE unsupported it is 0, so the size cap used to be blind).
        Manifest-less directories (unrestorable — there is no
        manifest.json) are listed too, with the directory mtime as
        the ``created_at`` fallback and ``manifest_missing`` True; a
        manifest whose ``created_at`` is missing/0 falls back to the
        directory mtime the same way. Manifest.json itself is never
        counted in total_size.
        """
        root = self._data_dir / "trash"
        out = []
        if not root.exists():
            return out
        for entry in sorted(root.iterdir(), reverse=True):
            if not entry.is_dir():
                continue
            manifest = None
            manifest_path = entry / "manifest.json"
            try:
                manifest = json.loads(
                    manifest_path.read_text(encoding="utf-8"))
                if not isinstance(manifest, dict):
                    manifest = None
            except Exception:
                manifest = None
            try:
                dir_mtime = entry.stat().st_mtime
            except OSError:
                dir_mtime = 0.0
            if manifest is None:
                # No usable manifest: unrestorable, but still trash —
                # list it so prune_trash can remove it (see below).
                total = 0
                count = 0
                try:
                    children = [p for p in entry.iterdir()
                                if p.is_file()
                                and p.name != "manifest.json"]
                except OSError:
                    children = []
                for p in children:
                    try:
                        total += p.stat().st_size
                        count += 1
                    except OSError:
                        pass
                out.append({
                    "trash_id": entry.name,
                    "device_id": "",
                    "device_name": "",
                    "created_at": dir_mtime,
                    "file_count": count,
                    "total_size": total,
                    "manifest_missing": True,
                })
                continue
            files = manifest.get("files") or []
            total = 0
            for f in files:
                name = f.get("local_name", "")
                if not name:
                    continue
                try:
                    p = entry / name
                    if p.is_file():
                        total += p.stat().st_size
                except OSError:
                    pass
            created = manifest.get("created_at") or 0.0
            if not created:
                created = dir_mtime
            out.append({
                "trash_id": entry.name,
                "device_id": manifest.get("device_id", ""),
                "device_name": manifest.get("device_name", ""),
                "created_at": created,
                "file_count": len(files),
                "total_size": total,
                "manifest_missing": False,
            })
        return out

    def restore_trash(self, trash_id: str, cancel_event=None,
                      stall_event=None) -> bool:
        """Restore every file in a trash entry to its original remote
        path (upload, rename conflict policy — a newer file is never
        overwritten silently). Returns True when at least one file was
        restored; the trash entry is kept so a partial restore can be
        retried (delete_trash() removes it).

        v8 P3-5: ``cancel_event`` / ``stall_event`` are wired through
        to conn.upload() (the UI passes the restore worker's events),
        and the upload is throttled by this device's rate limiter —
        a big restore can now be cancelled, stalls are retried, and
        it honours the speed limit. A TransferCancelled for one file
        stops the whole restore (it is re-raised, not swallowed).
        """
        trash_dir = self._data_dir / "trash" / trash_id
        try:
            manifest = json.loads(
                (trash_dir / "manifest.json").read_text(encoding="utf-8"))
        except Exception as exc:
            debug_log(f"恢复回收站失败（清单不可读）{trash_id}: {exc!r}")
            return False
        device_id = manifest.get("device_id", "")
        conn = self.connections.get(device_id)
        if conn is None:
            return False
        # v7 R6: same guard as trash_backup — a restore uploads on
        # this device's connection and must not race a live transfer.
        if conn.is_busy:
            raise RuntimeError("传输进行中，稍后再恢复")
        restored = 0
        for item in manifest.get("files") or []:
            local = trash_dir / item.get("local_name", "")
            rel = normalise_remote_rel_path(
                item.get("remote_path", ""), REMOTE_ROOT)
            if not local.is_file() or not rel:
                continue
            try:
                conn.upload(local, lambda done, total: None,
                            cancel_event=cancel_event,
                            remote_name=rel, conflict_policy="rename",
                            task_id=f"restore-{trash_id}",
                            rate_limiter=self._limiter_for(device_id),
                            stall_event=stall_event)
                restored += 1
            except TransferCancelled:
                raise
            except Exception as exc:
                debug_log(f"恢复回收站文件失败 {rel}: {exc!r}")
        return restored > 0

    def delete_trash(self, trash_id: str) -> bool:
        """Permanently delete one trash entry (its manifest + files).
        Returns True when the directory was removed."""
        trash_dir = self._data_dir / "trash" / trash_id
        if not trash_dir.is_dir():
            return False
        shutil.rmtree(trash_dir, ignore_errors=True)
        return not trash_dir.exists()

    def prune_trash(self, max_age_days: int = 30,
                    max_total_bytes: int = 2 * 1024 ** 3) -> int:
        """v7 M5: prune the local trash — backup entries only, never
        the original remote files. Deletes entries older than
        ``max_age_days`` (0 = never expire by age), then — if the
        trash is still over ``max_total_bytes`` (0 = no cap) — the
        oldest entries first until it fits. Returns how many backup
        entries were deleted. Called at startup / when the trash is
        opened; the UI passes the configured values (config keys
        ``trash_max_age_days`` / ``trash_max_total_bytes``).

        v8 P2-3: totals are real disk bytes (list_trash), and
        manifest-less entries are deleted as soon as age pruning is
        enabled at all — they are unrestorable, so keeping them 30
        days serves nothing.
        """
        try:
            max_age_days = int(max_age_days)
        except (TypeError, ValueError):
            max_age_days = 30
        try:
            max_total_bytes = int(max_total_bytes)
        except (TypeError, ValueError):
            max_total_bytes = 2 * 1024 ** 3
        max_age_days = max(0, min(365, max_age_days))
        max_total_bytes = max(0, max_total_bytes)
        # v7 M5: oldest-first must be by creation time, NOT by
        # reversing list_trash() — trash ids share a one-second
        # timestamp plus a random suffix, so same-second entries
        # sort by the random part, not by age. (Caught by
        # test_m5_prune_trash_by_age_and_size: the size cap deleted
        # the NEWEST entry instead of the oldest.)
        oldest_first = sorted(self.list_trash(),
                              key=lambda e: e.get("created_at") or 0.0)
        cutoff = (time.time() - max_age_days * 86400.0
                  if max_age_days > 0 else 0.0)
        removed = 0
        remaining = []
        for entry in oldest_first:
            created = entry.get("created_at") or 0.0
            # v8 P2-3: a manifest-less entry is unrestorable (no
            # manifest.json, restore_trash cannot use it), so when
            # age pruning is enabled at all it goes immediately —
            # keeping it 30 days serves nothing, and its directory
            # mtime (the creation time of a crashed backup) says
            # nothing about when the files were deleted. Manifest
            # entries use their created_at (or the dir-mtime fallback
            # from list_trash when the manifest lacks it).
            if cutoff and entry.get("manifest_missing"):
                if self.delete_trash(entry["trash_id"]):
                    removed += 1
                continue
            if cutoff and created and created < cutoff:
                if self.delete_trash(entry["trash_id"]):
                    removed += 1
                continue
            remaining.append(entry)
        if max_total_bytes > 0:
            total = sum(int(e.get("total_size") or 0) for e in remaining)
            for entry in remaining:
                if total <= max_total_bytes:
                    break
                if self.delete_trash(entry["trash_id"]):
                    removed += 1
                    total -= int(entry.get("total_size") or 0)
        return removed

    # -- queue persistence (v5 M2) --------------------------------------
    def save_queue_to_disk(self) -> int:
        """Persist pending + paused tasks to queue.json (atomic write).

        Only tasks that still have work to do are stored ("等待",
        "传输中", "重试中", "已暂停") — finished / failed / cancelled
        tasks are history, not queue. The resume offset and the local
        file's size/mtime are stored with each task so a restart can
        tell whether the file changed meanwhile. Returns how many
        tasks were saved. Safe to call from the UI thread.
        """
        with self._lock:
            records = []
            for task in self.tasks.values():
                if task.status not in ("等待", "传输中", "重试中", "已暂停"):
                    continue
                records.append({
                    "task_id": task.task_id,
                    "direction": task.direction,
                    "device_id": task.device_id,
                    "device_name": task.device_name,
                    "local_path": task.local_path,
                    "remote_path": task.remote_path,
                    "size": task.size,
                    "transferred": task.transferred,
                    "resume_from": task.resume_from,
                    "paused": bool(task.paused),
                    "local_file_id": task.local_file_id,
                    "is_dir": bool(task.is_dir),
                    "local_mtime": task.local_mtime,
                    "status": task.status,
                    # v6 M7/M2: per-task conflict override + the
                    # remote mtime captured for the download resume
                    # guard — both survive a restart.
                    "conflict_policy_override": task.conflict_policy_override,
                    "remote_mtime": task.remote_mtime,
                    # v7 M2: the download destination directory.
                    "download_dir": task.download_dir,
                })
        atomic_write_json(self._queue_path,
                          {"version": 1, "tasks": records})
        return len(records)

    def load_queue_from_disk(self) -> Tuple[int, int]:
        """Restore tasks saved by save_queue_to_disk().

        Returns (restored, missing). Restored waiting tasks are
        re-queued; restored paused tasks stay paused (same task
        objects, ready for resume). A task whose local file is gone
        (uploads only — a download's local file is its not-yet-written
        target) or whose device no longer exists is kept in
        ``self.tasks`` with status "attention" and error text, and
        counted in ``missing`` — never enqueued, never crashing the
        startup. A corrupt queue file is logged and treated as empty.
        """
        path = self._queue_path
        if not path.exists():
            return (0, 0)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            debug_log(f"队列文件损坏，忽略: {exc!r}")
            return (0, 0)
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
            debug_log("队列文件结构损坏，忽略")
            return (0, 0)
        restored = 0
        missing = 0
        for raw in data["tasks"]:
            if not isinstance(raw, dict):
                continue
            try:
                task_id = str(raw.get("task_id") or uuid.uuid4().hex)
                direction = str(raw.get("direction") or "upload")
                if direction not in ("upload", "download"):
                    continue
                device_id = str(raw.get("device_id") or "")
                task = TransferTask(
                    task_id=task_id, direction=direction,
                    device_id=device_id,
                    device_name=str(raw.get("device_name") or ""),
                    local_path=str(raw.get("local_path") or ""),
                    remote_path=str(raw.get("remote_path") or ""),
                    size=int(raw.get("size") or 0),
                    local_file_id=raw.get("local_file_id"),
                    is_dir=bool(raw.get("is_dir", False)),
                    local_mtime=float(raw.get("local_mtime") or 0.0),
                    conflict_policy_override=str(
                        raw.get("conflict_policy_override") or ""),
                    remote_mtime=float(raw.get("remote_mtime") or 0.0),
                    download_dir=str(raw.get("download_dir") or ""))
                task.transferred = max(0, int(raw.get("transferred") or 0))
                task.resume_from = max(0, int(raw.get("resume_from") or 0))
                task.paused = bool(raw.get("paused", False))
            except (TypeError, ValueError) as exc:
                debug_log(f"队列记录无效，跳过: {exc!r}")
                continue
            with self._lock:
                if task.task_id in self.tasks:
                    continue
                problem = ""
                if device_id not in self.connections.connections:
                    problem = "设备不存在"
                elif task.direction == "upload" and not Path(task.local_path).exists():
                    problem = "本地文件已不存在"
                if problem:
                    task.status = "attention"
                    task.error = problem
                    self.tasks[task.task_id] = task
                    missing += 1
                    continue
                if task.paused:
                    task.status = "已暂停"
                    self.tasks[task.task_id] = task
                    restored += 1
                else:
                    task.status = "等待"
                    self.tasks[task.task_id] = task
                    restored += 1
                    # Enqueue outside the lock (enqueue takes it).
                    enqueue_later = task
            if not problem and not task.paused:
                self.enqueue(enqueue_later)
        return (restored, missing)

    # -- cancel / shutdown -------------------------------------------------
    def _abort_device(self, device_id: str) -> None:
        """Ask the connection to unblock a stalled transfer (#2)."""
        try:
            self.connections.get(device_id).request_abort()
        except Exception:
            pass

    def cancel_task(self, task_id: str) -> None:
        with self._lock:
            self.cancelled_task_ids.add(task_id)
            event = self.cancel_events.get(task_id)
            task = self.tasks.get(task_id)
        if event is None and task is not None:
            # v6 P1-1: same fallback as pause_task — the event may
            # exist on the task before it is registered in the dict.
            event = getattr(task, "cancel_event", None)
        if event:
            event.set()
        if task is not None:
            self._abort_device(task.device_id)

    def cancel_all(self) -> None:
        with self._lock:
            events = list(self.cancel_events.values())
            for task_id in list(self.tasks):
                self.cancelled_task_ids.add(task_id)
            device_ids = {t.device_id for t in self.tasks.values()}
        for event in events:
            event.set()
        for device_id in device_ids:
            self._abort_device(device_id)

    def remove_task(self, task_id: str) -> bool:
        """v6 M1: drop a task from the engine (the UI "删除任务" row
        action). A live task ("等待"/"传输中"/"重试中") cannot be
        removed — cancel or pause it first. Dropping an upload also
        deletes its server temp, and dropping a download deletes its
        local temp; a "待确认" task keeps its temp (the outcome is
        unknown, the file may actually be on the server). Returns
        True when a task was dropped."""
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None:
                return False
            if task.status in ("等待", "传输中", "重试中"):
                return False
            self.tasks.pop(task_id, None)
            self.cancelled_task_ids.discard(task_id)
            self.cancel_events.pop(task_id, None)
        if task.status != "待确认":
            if task.direction == "upload":
                self.cleanup_temp_for_task(task)
            else:
                temp = self._local_temp_path(task)
                if temp is not None:
                    try:
                        temp.unlink(missing_ok=True)
                    except OSError:
                        pass
        return True

    @staticmethod
    def _local_temp_path(task: TransferTask) -> Optional[Path]:
        """The download temp for a task (same key as
        FTPConnection.download builds it: device + remote + local)."""
        if task.direction != "download" or task.is_dir:
            return None
        rel = normalise_remote_rel_path(
            task.remote_path[len(REMOTE_ROOT):]
            if task.remote_path.startswith(REMOTE_ROOT)
            else task.remote_path, REMOTE_ROOT)
        local_path = Path(task.local_path)
        temp_key = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"{task.device_id}|{rel}|{local_path}").hex[:8]
        return local_path.with_name(
            local_path.name + f".{temp_key}{TEMP_SUFFIX}")

    def shutdown(self, join_timeout: float = 5.0) -> None:
        """Stop accepting work, cancel in-flight transfers, and join
        device workers (audit #7) so the UI can then safely close
        history and connections without racing a live worker.

        v5 §2.5: background threads (dir expansion, remote ops) are
        joined too, within the same deadline — they can no longer
        reconnect or enqueue after the UI has closed.
        """
        with self._lock:
            self._closing = True
            workers = [t for t in self.device_workers.values() if t.is_alive()]
        self.cancel_all()
        deadline = time.monotonic() + max(0.0, float(join_timeout))
        for worker in workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            worker.join(timeout=remaining)
        alive = [w.name for w in workers if w.is_alive()]
        if alive:
            debug_log(f"shutdown 超时，仍有工作线程存活: {alive}")
        with self._bg_lock:
            bg = [t for t in self._bg_threads if t.is_alive()]
        for thread in bg:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
        alive_bg = [t.name for t in bg if t.is_alive()]
        if alive_bg:
            debug_log(f"shutdown 超时，仍有后台线程存活: {alive_bg}")

    # -- workers ------------------------------------------------------------
    def _device_worker(self, device_id: str) -> None:
        q = self.device_queues[device_id]
        while True:
            try:
                task = q.get(timeout=1.0)
            except queue.Empty:
                with self._lock:
                    if self._closing or q.empty():
                        self.device_workers.pop(device_id, None)
                        return
                    continue
            # Audit #6: the per-task body must never kill the worker.
            try:
                if task.paused and task.status == "已暂停":
                    # v4: paused while queued — pause_task already
                    # removed it from the queue when possible; this is
                    # the safety net for the race where the worker took
                    # it first. No history, no UI callback: pause_task
                    # already reported the pause to its caller.
                    continue
                if task.task_id in self.cancelled_task_ids:
                    task.status = "已取消"
                    task.error = task.error or "用户取消"
                    self._emit_finished(task)
                else:
                    try:
                        with self.limiter.acquire(
                                cancelled=lambda: (
                                    task.task_id in self.cancelled_task_ids)):
                            self._run_task(task)
                    except TransferCancelled:
                        # v8 P1-1: cancelled while waiting for a
                        # limiter slot — the task never started, so it
                        # ends "已取消", not "失败". (_run_task handles
                        # its own cancellations internally and never
                        # propagates them, so this only catches the
                        # acquire() wait.)
                        task.status = "已取消"
                        task.error = task.error or "用户取消"
                        self._emit_finished(task)
            except Exception as exc:
                # A callback / engine bug must not stall this device's
                # queue: mark the task failed and keep going.
                debug_log(f"工作线程异常（任务 {task.task_id}）: {exc!r}")
                try:
                    task.status = "失败"
                    task.error = task.error or full_error_text(exc)
                    self._emit_finished(task)
                except Exception:
                    pass
            finally:
                q.task_done()

    def _ui_post(self, fn) -> None:
        """Post a callable to the UI thread; never raise into a worker.

        After shutdown() starts, UI callbacks are dropped — the UI is
        going away, but history recording (done in _emit_finished
        directly) still happens.
        """
        if self._closing:
            return
        # A UI callback exception must never fail the task or kill the
        # worker: wrap the callable itself, not just the posting.
        # (Qt's UiBridge also catches, but post_to_ui may run the
        # callable synchronously, e.g. in tests.)
        def safe():
            try:
                fn()
            except Exception as exc:
                debug_log(f"UI 回调异常: {exc!r}")
        try:
            self.post_to_ui(safe)
        except Exception as exc:
            debug_log(f"投递 UI 回调失败: {exc!r}")

    def _emit_started(self, task: TransferTask) -> None:
        if self.on_task_started:
            cb = self.on_task_started
            self._ui_post(lambda: cb(task))

    def _emit_progress(self, task: TransferTask, done: int, total: int,
                       speed: float, force: bool = False) -> None:
        now = time.monotonic()
        last = self._last_progress_emit.get(task.task_id, 0.0)
        if not force and now - last < self.progress_interval_s:
            return
        self._last_progress_emit[task.task_id] = now
        if self.on_task_progress:
            cb = self.on_task_progress
            self._ui_post(lambda: cb(task, done, total, speed))

    def _emit_finished(self, task: TransferTask) -> None:
        self._last_progress_emit.pop(task.task_id, None)
        if self.on_task_finished:
            cb = self.on_task_finished
            self._ui_post(lambda: cb(task))
        if task.status == "已暂停":
            # v4: a pause is not a terminal outcome — no history
            # record, and the task stays in self.tasks for resume.
            self._prune_tasks()
            return
        # History is written from the worker thread; HistoryManager is
        # thread-safe and debounces its own disk writes.
        if task.skipped:
            status_text = "已跳过"
        else:
            status_text = {"完成": "完成", "已取消": "已取消",
                           "待确认": "待确认"}.get(task.status, "失败")
        try:
            self.history.add_record(HistoryRecord(
                timestamp=time.time(), direction=task.direction,
                device_id=task.device_id, device_name=task.device_name,
                file_name=Path(task.local_path).name, size=task.size,
                status=status_text, error=task.error,
                verified=bool(task.verified)))
        except Exception as exc:
            debug_log(f"历史记录写入失败: {exc!r}")
        self._prune_tasks()

    def _prune_tasks(self) -> None:
        """Audit #19: keep at most MAX_RETAINED_TASKS tasks; drop the
        oldest terminal ones first (dicts preserve insertion order).

        v6 M1: a pruned FAILED or CANCELLED upload also has its server
        temp deleted — otherwise abandoned temps pile up on the phone.
        Completed tasks have no temp (renamed away); "待确认" tasks
        keep theirs (the outcome is unknown, the file may be there).
        The deletes run after the lock is released, so no network I/O
        happens while the engine lock is held.
        """
        to_clean = []
        with self._lock:
            overflow = len(self.tasks) - MAX_RETAINED_TASKS
            if overflow <= 0:
                return
            terminal = {"完成", "失败", "已取消", "待确认", "attention",
                        "已转移"}
            for task_id, task in list(self.tasks.items()):
                if overflow <= 0:
                    break
                if task.status in terminal:
                    self.tasks.pop(task_id, None)
                    self.cancelled_task_ids.discard(task_id)
                    self.cancel_events.pop(task_id, None)
                    if task.status in ("失败", "已取消"):
                        to_clean.append(task)
                    overflow -= 1
        for task in to_clean:
            # v7 R1: a cleanup failure (e.g. the device was deleted
            # while the task was being pruned) must never propagate
            # into _emit_finished and re-mark the just-finished task
            # as failed.
            try:
                self.cleanup_temp_for_task(task)
            except Exception as exc:
                debug_log(f"剪枝清理临时文件失败 {task.task_id}: {exc!r}")

    def _task_progress(self, task: TransferTask, done: int, total: int,
                       started: float) -> None:
        task.transferred = done
        elapsed = max(time.perf_counter() - started, 0.001)
        speed = done / elapsed if done else 0.0
        self._emit_progress(task, done, total, speed)

    def _progress_snapshot(self, task: TransferTask):
        """(transferred, socket bytes) — the watchdog's notion of
        "progress" for one task."""
        try:
            conn = self.connections.get(task.device_id)
            extra = getattr(conn, "_watchdog_bytes", 0) if conn else 0
        except Exception:
            extra = 0
        return (task.transferred, extra)

    def _stall_watchdog(self, task: TransferTask,
                        stall_event: threading.Event,
                        stop_event: threading.Event,
                        data_phase: Optional[threading.Event] = None,
                        worker_ident: Optional[int] = None) -> None:
        """v7 M1: stall watchdog for one running task.

        Runs on its own thread while _run_task is blocked inside the
        transfer. Progress is any movement of task.transferred (the
        per-block progress callback) OR of the connection's
        _watchdog_bytes (bytes moved through the interruptible data
        socket inside one large block). While the task is in its data
        phase ("传输中") and neither counter moves for
        stall_timeout_seconds, the watchdog sets stall_event — the
        wrapped socket then raises ConnectionResetError, so the
        attempt fails as a disconnection and the engine retries it —
        and asks the connection to abort (which also releases a
        stalled fake / real socket). During retry backoff ("重试中")
        the clock is reset, never fired. Never raises.

        v8 P2-2: the clock only runs during the DATA phase
        (``data_phase`` set — _run_task sets it immediately before
        conn.upload()/conn.download() and clears it after). While the
        task waits for the connection (_wait_for_connection_free) or
        probes, the clock is suspended — the old code fired during
        the busy-wait and aborted the thumbnail worker's connection.
        On firing, the connection is only aborted when this task's
        own worker owns it (``_transfer_owner == worker_ident``) —
        never another thread's transfer.
        """
        last_seen = self._progress_snapshot(task)
        last_change = time.monotonic()
        while not stop_event.wait(0.2):
            if task.status != "传输中":
                last_seen = self._progress_snapshot(task)
                last_change = time.monotonic()
                continue
            if data_phase is not None and not data_phase.is_set():
                # Not in the data phase yet (busy-wait / probes) —
                # suspend the clock instead of timing the wait.
                last_seen = self._progress_snapshot(task)
                last_change = time.monotonic()
                continue
            snapshot = self._progress_snapshot(task)
            if snapshot != last_seen:
                last_seen = snapshot
                last_change = time.monotonic()
                continue
            if time.monotonic() - last_change >= self.stall_timeout_seconds:
                conn = self.connections.get(task.device_id)
                owner = (getattr(conn, "_transfer_owner", None)
                         if conn is not None else None)
                if (owner is not None and worker_ident is not None
                        and owner != worker_ident):
                    # The connection belongs to another thread (a
                    # thumbnail/search worker grabbed it after the
                    # data phase started) — do not abort it, just
                    # reset the clock and keep watching.
                    last_seen = snapshot
                    last_change = time.monotonic()
                    continue
                stall_event.set()
                try:
                    if conn is not None:
                        conn.request_abort()
                except Exception:
                    pass
                # Do not fire again for the same stall episode; the
                # attempt is ending, and the next attempt clears the
                # event while the backoff resets the clock (status
                # flips to "重试中" first).
                last_change = time.monotonic()

    def _wait_for_connection_free(self, conn, cancel_event,
                                  timeout: float = BUSY_WAIT_SECONDS) -> bool:
        """v7 integration (A-11 residual): wait for a background
        thumbnail/search worker to release this device's connection
        before an attempt starts. Returns True when the connection
        is free, False on timeout (the caller then hits the busy
        entry check, which is transient and retried). Raises
        TransferCancelled promptly when the user cancels/pauses.
        The engine worker itself never holds the flag at this point
        — it only becomes the owner inside upload()/download() —
        so any set flag means another thread."""
        deadline = time.monotonic() + max(0.0, timeout)
        while conn.is_busy:  # property, not a method
            if cancel_event.is_set():
                raise TransferCancelled("用户取消")
            if time.monotonic() >= deadline:
                return False
            if cancel_event.wait(0.05):
                raise TransferCancelled("用户取消")
        return True

    def _run_task(self, task: TransferTask) -> None:
        # v4: a duplicate queue entry for an already-finished task
        # (pause + resume racing the worker) is a no-op — never
        # transfer the same bytes twice.
        if task.status == "完成":
            return
        if task.task_id in self.cancelled_task_ids:
            # v8 P1-1: cancelled between dequeue and start (the worker
            # checked before acquire(), the cancel landed during the
            # wait, and acquire() let it through because the permit
            # freed first). Never transfer; the worker's acquire path
            # covers the same case, this is the direct-call safety net.
            task.status = "已取消"
            task.error = task.error or "用户取消"
            self._emit_finished(task)
            return
        if task.paused:
            # Paused between dequeue and start: never transfer, just
            # tell the UI (history is skipped for paused tasks).
            task.status = "已暂停"
            self._emit_finished(task)
            return
        # v6 P1-1 race fix: the cancel event is created AND registered
        # BEFORE the status flips to "传输中". The old order (status
        # first, event second, with a lock in between) let a
        # cancel/pause issued the moment the UI saw "传输中" miss the
        # event entirely — the transfer then ran to completion
        # un-cancellable. Any observer of "传输中" can now rely on
        # the event being registered.
        cancel_event = threading.Event()
        task.cancel_event = cancel_event
        with self._lock:
            self.cancel_events[task.task_id] = cancel_event
        task.status = "传输中"
        self._emit_started(task)
        started = time.perf_counter()
        # v7 M1: the stall watchdog watches this task's progress from
        # a separate thread (the worker is blocked inside the
        # transfer). It sets stall_event on a stall and asks the
        # connection to abort; see _stall_watchdog.
        stall_event = threading.Event()
        task.stall_event = stall_event
        watchdog_stop = threading.Event()
        # v8 P2-2: the watchdog only times the DATA phase — set
        # immediately before conn.upload()/conn.download(), cleared
        # after. While the task waits for the connection or probes,
        # the clock is suspended (see _stall_watchdog).
        data_phase = threading.Event()
        watchdog = threading.Thread(
            target=self._stall_watchdog,
            args=(task, stall_event, watchdog_stop, data_phase,
                  threading.get_ident()),
            name=f"ftp-watchdog-{task.task_id[:8]}", daemon=True)
        watchdog.start()
        # v5 S2: uploads get recovery attempts too (they used to have
        # none while downloads had two). Attempts are TOTAL attempts.
        max_attempts = (self.max_attempts_download
                        if task.direction == "download"
                        else self.max_attempts_upload)
        try:
            for attempt in range(1, max_attempts + 1):
                if cancel_event.is_set():
                    raise TransferCancelled("用户取消")
                try:
                    task.attempt = attempt
                    # A new attempt starts with a clean stall signal.
                    stall_event.clear()
                    conn = self.connections.get(task.device_id)
                    if conn is None:
                        # v7 R1: the device was deleted mid-queue —
                        # a clear error, not a KeyError / AttributeError.
                        raise RuntimeError("设备不存在")
                    # v7 integration (A-11 residual): a thumbnail or
                    # search worker may still hold this connection
                    # (the user opened a photo folder and hit send
                    # while thumbnails were loading). Wait briefly
                    # for it to finish instead of failing at once;
                    # a timeout falls through to the busy entry
                    # check, which is transient and retried.
                    self._wait_for_connection_free(conn, cancel_event)
                    if task.direction == "upload":
                        # v6 P0-2: re-stat the local file before EVERY
                        # attempt — not only on resume/retry. A task
                        # restored from queue.json after a crash
                        # carries a stale resume_from, and a local edit
                        # meanwhile must never be committed from the
                        # old server temp (the STOR is skipped entirely
                        # when resume_from >= size). _refresh_... also
                        # covers resume_task / retry_all_failed /
                        # retry_disconnected_failed / auto-retry, which
                        # all funnel through here.
                        self._refresh_local_state_for_retry(task)
                        path = Path(task.local_path)
                        rel = normalise_remote_rel_path(
                            task.remote_path[len(REMOTE_ROOT):]
                            if task.remote_path.startswith(REMOTE_ROOT)
                            else task.remote_path, REMOTE_ROOT)
                        if task.is_dir:
                            # v5 M7: empty folder — create the remote
                            # directory, send no bytes.
                            conn.ensure_remote_dir(rel)
                            with self._lock:
                                task.status = "完成"
                                task.transferred = 0
                                task.resume_from = 0
                                task.paused = False
                                task.verified = True
                            break
                        if self.incremental_skip:
                            # v5 S3: identical remote content — skip
                            # at run time instead of sending it again.
                            try:
                                if conn.remote_file_matches(path, rel):
                                    task.skipped = True
                                    task.skip_reason = "未改动"
                                    task.verified = True
                                    with self._lock:
                                        task.status = "完成"
                                        task.transferred = 0
                                        task.resume_from = 0
                                        task.paused = False
                                    debug_log(f"增量跳过（未改动）: {task.task_id} {rel}")
                                    break
                            except Exception as exc:
                                # A failed check must not fail the
                                # transfer — fall through and upload.
                                debug_log(f"增量比对失败，按正常上传: {exc!r}")
                        # *** v1 bug was here: upload() returned a tuple
                        # and the caller stored the tuple as final_name.
                        # v2 upload() returns a plain str; assert it.
                        # v6 M7: the task's own conflict-policy override
                        # wins over the engine's global policy.
                        # v7 M10 (upload side): one free-space probe
                        # before sending. A number smaller than the
                        # file blocks early with the missing amount;
                        # None ("未知") never blocks, only logs.
                        try:
                            conn.ensure_connected()
                            free = conn.free_space()
                            if free is not None and task.size > free:
                                raise IOError(
                                    f"手机空间不足，还缺 "
                                    f"{format_size(task.size - free)}"
                                    f"（需要 {format_size(task.size)}，"
                                    f"可用 {format_size(free)}）")
                            if free is None:
                                debug_log("手机剩余空间未知（探针无返回），"
                                          "不拦截上传")
                        except IOError:
                            raise
                        except Exception as exc:
                            debug_log(f"上传前空间探针失败（不拦截）: {exc!r}")
                        # v8 P2-2: the data phase starts here — the
                        # watchdog times this call only.
                        data_phase.set()
                        try:
                            final_name = conn.upload(
                                path,
                                lambda done, total: self._task_progress(
                                    task, done, total, started),
                                cancel_event,
                                remote_name=rel or None,
                                conflict_policy=(task.conflict_policy_override
                                                 or self.conflict_policy),
                                resume_from=task.resume_from,
                                is_paused=lambda: task.paused,
                                task_id=task.task_id,
                                rate_limiter=self._limiter_for(task.device_id),
                                force_restart=task.force_restart,
                                local_mtime=task.local_mtime,
                                stall_event=stall_event)
                        finally:
                            data_phase.clear()
                        assert isinstance(final_name, str), \
                            f"upload() must return str, got {type(final_name)}"
                        task.remote_path = REMOTE_ROOT + final_name
                        task.verified = getattr(
                            conn, "last_upload_verified", True)
                        with self._lock:
                            task.status = "完成"
                            task.transferred = task.size
                            task.resume_from = 0
                            task.force_restart = False
                            task.paused = False
                    else:
                        rel = normalise_remote_rel_path(
                            task.remote_path[len(REMOTE_ROOT):]
                            if task.remote_path.startswith(REMOTE_ROOT)
                            else task.remote_path, REMOTE_ROOT)
                        # v6 M2 / v8 A3: the remote file's mtime.
                        # The FIRST capture is kept as the resume
                        # guard's reference (expected_remote_mtime):
                        # a later resume must prove the server file is
                        # still the same file the temp was written
                        # from. The "newer" gate itself uses a FRESH
                        # reading on EVERY attempt (v7 captured it
                        # once and reused a stale value after a retry
                        # or a restart), compared with the shared
                        # three-way rule (utils.compare_mtime) — the
                        # same rule the upload gate uses. The fresh
                        # value is also what task.remote_mtime (and
                        # the queue) is updated to.
                        expected_mtime = task.remote_mtime or None
                        try:
                            # v8 A3: the connection is closed between
                            # attempts, so probe only AFTER reconnecting
                            # — _remote_mtime_candidates returns []
                            # when self.ftp is None, and without this
                            # every retry degrades to rename ("远端时间
                            # 不可读") instead of reading the fresh
                            # mtime. A failed reconnect is caught
                            # below (candidates=[] -> rename-download
                            # -> download() raises the same error and
                            # the engine retries).
                            conn.ensure_connected()
                            candidates = conn.remote_mtime_candidates(rel)
                        except Exception:
                            candidates = []
                        if (candidates
                                and candidates[0] != task.remote_mtime):
                            task.remote_mtime = candidates[0]
                            self.save_queue_to_disk()
                        # v7 M6 (download side): only download when
                        # the remote file is newer than the local one.
                        # A missing local file, or an unreadable
                        # remote timestamp, downloads normally (the
                        # latter degrades to "rename", i.e. a plain
                        # download, and logs the hint).
                        policy = (task.conflict_policy_override
                                  or self.conflict_policy)
                        # v7 M6: when the "newer" gate passes with a
                        # real timestamp comparison (remote strictly
                        # newer), the download UPDATES the local file
                        # in place; when the timestamps are unreadable
                        # it degrades to the rename behaviour and the
                        # hint is recorded on the connection (same
                        # last_policy_degraded the upload path uses).
                        # v8 A3: the verdict is compare_mtime's —
                        # "ambiguous" (the readings straddle local)
                        # also degrades to rename, never guesses.
                        newer_overwrite = False
                        if policy == "newer":
                            try:
                                local_mtime = (
                                    Path(task.local_path).stat().st_mtime
                                    if Path(task.local_path).exists() else 0.0)
                            except OSError:
                                local_mtime = 0.0
                            if candidates and local_mtime:
                                verdict = compare_mtime(
                                    local_mtime, candidates, 2)
                                if verdict in ("same", "local_newer"):
                                    task.skipped = True
                                    task.skip_reason = "已是最新"
                                    task.verified = True
                                    with self._lock:
                                        task.status = "完成"
                                        task.transferred = 0
                                        task.resume_from = 0
                                        task.paused = False
                                    task.error = ""
                                    debug_log(f"newer 策略：本地文件已是最新，"
                                              f"跳过下载: {task.task_id}")
                                    break
                                if verdict == "remote_newer":
                                    newer_overwrite = True
                                else:  # "ambiguous"
                                    conn.last_policy_degraded = (
                                        "newer→rename（远端时间不确定）")
                                    debug_log("newer 策略：远端时间不确定，"
                                              "改按重命名下载")
                            elif not candidates:
                                conn.last_policy_degraded = (
                                    "newer→rename（远端时间不可读）")
                                debug_log("newer 策略：远端时间不可读，"
                                          "改按重命名下载")
                        # v7 M10: block before sending when the target
                        # disk cannot hold this file; the message names
                        # the missing amount. (The enqueue-time check
                        # covers whole batches; this one also covers
                        # directory expansions and restarts.)
                        ok, free, missing = check_free_space(
                            Path(task.local_path).parent, task.size)
                        if not ok:
                            raise IOError(
                                f"本地空间不足，还缺 {format_size(missing)}"
                                f"（需要 {format_size(task.size)}，"
                                f"可用 {format_size(free)}）")
                        # v8 P2-2: the data phase starts here — the
                        # watchdog times this call only.
                        data_phase.set()
                        try:
                            final_path = conn.download(
                                rel, Path(task.local_path),
                                lambda done, total: self._task_progress(
                                    task, done, total or task.size, started),
                                task.size, cancel_event,
                                resume_from=task.resume_from,
                                is_paused=lambda: task.paused,
                                rate_limiter=self._limiter_for(task.device_id),
                                expected_remote_mtime=expected_mtime,
                                stall_event=stall_event,
                                overwrite_existing=newer_overwrite)
                        finally:
                            data_phase.clear()
                        task.local_path = str(final_path)
                        # v7 M3: keep the remote file's mtime on the
                        # downloaded file (photos sort by date again).
                        # v8 A3: only when the candidates are
                        # unambiguous — a single reading, or all within
                        # tolerance. With two disagreeing readings the
                        # true mtime is unknown, and writing the UTC
                        # reading would stamp the file up to a timezone
                        # off; no timestamp is better than a wrong one.
                        if (task.remote_mtime and candidates and all(
                                abs(c - candidates[0]) <= 2
                                for c in candidates)):
                            try:
                                os.utime(final_path,
                                         (task.remote_mtime,
                                          task.remote_mtime))
                            except OSError as exc:
                                debug_log(f"下载后保留远端时间失败: {exc!r}")
                        task.verified = getattr(
                            conn, "last_download_verified", task.size > 0)
                        with self._lock:
                            task.status = "完成"
                            task.transferred = task.size
                            task.resume_from = 0
                            task.paused = False
                    break
                except TransferCancelled:
                    raise
                except TransferOutcomeUncertain:
                    raise
                except TransferSkipped as exc:
                    task.skipped = True
                    # v6 P2-2: three states — "未改动" (verified,
                    # identical content), "无法判断" (unverified: the
                    # remote file exists but its content could not be
                    # compared — SIZE/MDTM unsupported, listing
                    # failed, ...). verified stays False for the
                    # unverified state; the UI shows it differently.
                    # v7 M6: an explicit skip_reason from the FTP
                    # layer (e.g. "已是最新") wins over the derived one.
                    task.verified = bool(exc.unchanged)
                    if getattr(exc, "skip_reason", ""):
                        task.skip_reason = exc.skip_reason
                    elif exc.unchanged:
                        task.skip_reason = "未改动"
                    elif getattr(exc, "unverified", False):
                        task.skip_reason = "无法判断"
                        task.verified = False
                    with self._lock:
                        task.status = "完成"
                        task.transferred = 0
                        task.paused = False
                    task.error = ""
                    if exc.final_name:
                        task.remote_path = REMOTE_ROOT + exc.final_name
                    debug_log(f"任务已跳过（冲突策略 skip）: {task.task_id}; {exc}")
                    break
                except ResumeFallbackRequired as exc:
                    # v5 §2.11: download() already deleted its temp;
                    # also reset the stale transferred value so the
                    # UI does not show the old offset meanwhile.
                    task.transferred = 0
                    self._emit_progress(task, 0, task.size, 0.0, force=True)
                    if attempt >= max_attempts:
                        raise
                    debug_log(f"下载续传不受支持，任务 {task.task_id} 将从零重试: {exc!r}")
                except Exception as exc:
                    if cancel_event.is_set():
                        raise TransferCancelled("用户取消") from exc
                    if (not is_transient_transfer_error(exc)
                            or attempt >= max_attempts):
                        raise
                    debug_log(f"传输瞬态失败，任务 {task.task_id} 第 {attempt}/{max_attempts} 次恢复: {exc!r}")
                    # v6 P0-2: the local file is re-statted at the
                    # start of the next attempt (see _run_task) — no
                    # separate handling is needed here.
                delay = self.retry_base_seconds * (2 ** (attempt - 1))
                task.status = "重试中"
                task.error = f"第 {attempt} 次恢复将在 {delay:.1f} 秒后继续"
                deadline = time.monotonic() + delay
                while time.monotonic() < deadline:
                    if cancel_event.wait(0.05):
                        raise TransferCancelled("用户取消")
                _retry_conn = self.connections.get(task.device_id)
                if _retry_conn is not None:
                    _retry_conn.close()
                task.status = "传输中"
            else:
                raise RuntimeError("传输恢复循环异常结束")
        except TransferCancelled:
            if task.paused:
                # v4 pause, not a cancel: keep task.transferred as the
                # resume offset and consume no retry attempt.
                task.status = "已暂停"
                task.error = ""
            else:
                task.status = "已取消"
                task.error = "用户取消"
        except TransferOutcomeUncertain as exc:
            task.status = "待确认"
            # Audit #15: keep the FULL chained error text, not just the
            # generic wrapper message.
            task.error = full_error_text(exc) or compact_error(exc)
            if exc.final_name:
                task.remote_path = REMOTE_ROOT + exc.final_name
            debug_log(f"任务结果待确认（禁止自动重传）: {task.task_id}; {exc!r}")
        except Exception as exc:
            task.status = "失败"
            task.error = full_error_text(exc)
            debug_log(f"任务失败: {task.task_id}; 尝试次数={task.attempt}; "
                      f"简述={compact_error(exc)}; 完整={exc!r}")
        finally:
            watchdog_stop.set()
            with self._lock:
                self.cancel_events.pop(task.task_id, None)
            # Final progress emit so the monitor ends at the real value.
            if task.status == "完成" and not task.skipped:
                self._emit_progress(task, task.size, task.size, 0.0, force=True)
            else:
                self._emit_progress(task, task.transferred, task.size, 0.0,
                                    force=True)
        self._emit_finished(task)
