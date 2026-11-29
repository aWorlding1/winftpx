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

import json
import queue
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
from .ftp_client import FTPConnectionManager, TokenBucket
from .history import HistoryManager
from .logging_setup import debug_log
from .models import (
    HistoryRecord, LocalFileItem, RemoteFile, ResumeFallbackRequired,
    TransferCancelled, TransferOutcomeUncertain, TransferSkipped,
    TransferTask,
)
from .utils import (
    compact_error, full_error_text, is_transient_transfer_error,
    normalise_remote_rel_path, sanitise_filename, sanitise_rel_path,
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
    def acquire(self):
        with self._cond:
            while self._active >= self._limit:
                self._cond.wait()
            self._active += 1
        try:
            yield
        finally:
            with self._cond:
                self._active = max(0, self._active - 1)
                self._cond.notify_all()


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
                 queue_path: Optional[Path] = None):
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
        # v5 M10: shared token bucket for the global speed limit.
        self._rate_limiter: Optional[TokenBucket] = None
        self._speed_limit_kbps = 0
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
        return policy if policy in ("rename", "overwrite", "skip") \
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
            item.task_ids.clear()
            item.device_results.clear()
            item.checked = False
            rel = normalise_remote_rel_path(
                item.remote_rel_path or Path(item.path).name, REMOTE_ROOT)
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
                    with self._lock:
                        for other in self.tasks.values():
                            if (other.task_id != task.task_id
                                    and other.device_id == task.device_id
                                    and other.direction == task.direction
                                    and other.local_path == task.local_path
                                    and other.remote_path == task.remote_path
                                    and other.status in ("等待", "传输中",
                                                         "重试中", "已暂停")):
                                item.task_ids.append(other.task_id)
                                item.device_results[device.id] = "上传中"
                                break
        return total

    def enqueue_downloads(self, remote_files, device) -> int:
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
        """
        from .config import LOCAL_ROOT
        total = 0
        dirs = []
        for remote in remote_files:
            rel = normalise_remote_rel_path(remote.rel_path or remote.name,
                                            REMOTE_ROOT)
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
                local_path=str(LOCAL_ROOT / rel),
                remote_path=REMOTE_ROOT + rel,
                size=remote.size)
            if self.enqueue(task):
                total += 1
        for remote, rel in dirs:
            self._start_bg_thread(
                self._expand_download_dir, (remote, device, rel),
                f"ftp-expand-{remote.name}")
        return total

    def _expand_download_dir(self, remote, device, rel: str = "") -> None:
        """Worker thread: list a remote directory recursively and
        enqueue one download task per file, preserving structure."""
        from .config import LOCAL_ROOT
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
            entry_rel = sanitise_rel_path(
                normalise_remote_rel_path(entry.rel_path, REMOTE_ROOT))
            if not entry_rel:
                continue
            task = TransferTask(
                task_id=uuid.uuid4().hex, direction="download",
                device_id=device.id, device_name=device.display_name,
                local_path=str(LOCAL_ROOT / entry_rel),
                remote_path=REMOTE_ROOT + entry_rel,
                size=entry.size)
            self.enqueue(task)
        debug_log(f"展开远程文件夹 {remote.name}: {len(files)} 个文件已入队")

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

    def resume_task(self, task_id: str) -> bool:
        """Resume a paused task, reusing the same task object/id — no
        duplicate TransferTask is created. The resume offset is
        captured from task.transferred and passed to the FTP layer on
        re-run. Returns True if something was resumed.

        v5 §2.1: for uploads, the local file is re-statted first. If
        its size or mtime changed while paused, the resume offset is
        discarded and the upload restarts from zero (force_restart)
        so stale server-temp bytes can never be committed as the
        new file's content.
        """
        with self._lock:
            if self._closing:
                return False
            task = self.tasks.get(task_id)
            if task is None or not task.paused or task.status != "已暂停":
                return False
            task.paused = False
            task.force_restart = False
            task.resume_from = max(0, int(task.transferred or 0))
            if task.direction == "upload" and not task.is_dir:
                try:
                    current = Path(task.local_path).stat()
                except OSError:
                    current = None
                if current is not None and (
                        current.st_size != task.size
                        or (task.local_mtime
                            and abs(current.st_mtime - task.local_mtime) > 0.001)):
                    debug_log(f"续传：本地文件已变（{task.local_path}），"
                              f"丢弃断点从零开始")
                    task.resume_from = 0
                    task.transferred = 0
                    task.size = current.st_size
                    task.local_mtime = current.st_mtime
                    task.force_restart = True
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
                task.resume_from = max(0, int(task.transferred or 0))
                task.status = "等待"
            if self.enqueue(task):
                count += 1
        return count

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
                    local_mtime=float(raw.get("local_mtime") or 0.0))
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
                    with self.limiter.acquire():
                        self._run_task(task)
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
        oldest terminal ones first (dicts preserve insertion order)."""
        with self._lock:
            overflow = len(self.tasks) - MAX_RETAINED_TASKS
            if overflow <= 0:
                return
            terminal = {"完成", "失败", "已取消", "待确认"}
            for task_id, task in list(self.tasks.items()):
                if overflow <= 0:
                    break
                if task.status in terminal:
                    self.tasks.pop(task_id, None)
                    self.cancelled_task_ids.discard(task_id)
                    self.cancel_events.pop(task_id, None)
                    overflow -= 1

    def _task_progress(self, task: TransferTask, done: int, total: int,
                       started: float) -> None:
        task.transferred = done
        elapsed = max(time.perf_counter() - started, 0.001)
        speed = done / elapsed if done else 0.0
        self._emit_progress(task, done, total, speed)

    def _run_task(self, task: TransferTask) -> None:
        # v4: a duplicate queue entry for an already-finished task
        # (pause + resume racing the worker) is a no-op — never
        # transfer the same bytes twice.
        if task.status == "完成":
            return
        if task.paused:
            # Paused between dequeue and start: never transfer, just
            # tell the UI (history is skipped for paused tasks).
            task.status = "已暂停"
            self._emit_finished(task)
            return
        task.status = "传输中"
        cancel_event = threading.Event()
        task.cancel_event = cancel_event
        with self._lock:
            self.cancel_events[task.task_id] = cancel_event
        self._emit_started(task)
        started = time.perf_counter()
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
                    conn = self.connections.get(task.device_id)
                    if task.direction == "upload":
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
                        final_name = conn.upload(
                            path,
                            lambda done, total: self._task_progress(
                                task, done, total, started),
                            cancel_event,
                            remote_name=rel or None,
                            conflict_policy=self.conflict_policy,
                            resume_from=task.resume_from,
                            is_paused=lambda: task.paused,
                            task_id=task.task_id,
                            rate_limiter=self._rate_limiter,
                            force_restart=task.force_restart)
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
                        final_path = conn.download(
                            rel, Path(task.local_path),
                            lambda done, total: self._task_progress(
                                task, done, total or task.size, started),
                            task.size, cancel_event,
                            resume_from=task.resume_from,
                            is_paused=lambda: task.paused,
                            rate_limiter=self._rate_limiter)
                        task.local_path = str(final_path)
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
                    task.verified = bool(exc.unchanged)
                    if exc.unchanged:
                        task.skip_reason = "未改动"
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
                    if task.direction == "upload":
                        # Retry resumes from the transferred offset
                        # when the server temp still matches; the FTP
                        # layer restarts from zero on its own when it
                        # does not.
                        task.resume_from = max(0, int(task.transferred or 0))
                delay = self.retry_base_seconds * (2 ** (attempt - 1))
                task.status = "重试中"
                task.error = f"第 {attempt} 次恢复将在 {delay:.1f} 秒后继续"
                deadline = time.monotonic() + delay
                while time.monotonic() < deadline:
                    if cancel_event.wait(0.05):
                        raise TransferCancelled("用户取消")
                self.connections.get(task.device_id).close()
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
            with self._lock:
                self.cancel_events.pop(task.task_id, None)
            # Final progress emit so the monitor ends at the real value.
            if task.status == "完成" and not task.skipped:
                self._emit_progress(task, task.size, task.size, 0.0, force=True)
            else:
                self._emit_progress(task, task.transferred, task.size, 0.0,
                                    force=True)
        self._emit_finished(task)
