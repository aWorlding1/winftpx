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

import queue
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .config import (
    DEFAULT_CONFLICT_POLICY, DOWNLOAD_RETRY_BASE_SECONDS,
    MAX_DOWNLOAD_RECOVERY_ATTEMPTS, MAX_PARALLEL_TRANSFERS,
    MAX_RETAINED_TASKS, PROGRESS_UI_INTERVAL_MS, REMOTE_ROOT,
)
from .ftp_client import FTPConnectionManager
from .history import HistoryManager
from .logging_setup import debug_log
from .models import (
    HistoryRecord, LocalFileItem, RemoteFile, ResumeFallbackRequired,
    TransferCancelled, TransferOutcomeUncertain, TransferSkipped,
    TransferTask,
)
from .utils import (
    compact_error, full_error_text, is_transient_transfer_error,
    normalise_remote_rel_path,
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
                 conflict_policy: str = DEFAULT_CONFLICT_POLICY):
        self.connections = connections
        self.history = history
        self.post_to_ui = post_to_ui
        self.max_parallel = max(1, int(max_parallel))
        self.progress_interval_s = max(0.05, progress_interval_ms / 1000.0)
        self.limiter = _ConcurrencyLimiter(self.max_parallel)
        self.conflict_policy = self._validate_policy(conflict_policy)
        self.tasks: Dict[str, TransferTask] = {}
        self.device_queues: Dict[str, queue.Queue] = {}
        self.device_workers: Dict[str, threading.Thread] = {}
        self.cancel_events: Dict[str, threading.Event] = {}
        self.cancelled_task_ids: set = set()
        self._lock = threading.RLock()
        self._closing = False
        self._last_progress_emit: Dict[str, float] = {}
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

    def apply_runtime(self, max_parallel: int, progress_interval_ms: int) -> None:
        with self._lock:
            self.max_parallel = max(1, int(max_parallel))
            self.progress_interval_s = max(0.05, int(progress_interval_ms) / 1000.0)
            # Audit #17: adjust the bound in place; do NOT replace the
            # limiter (in-flight permits keep counting against it).
            self.limiter.set_limit(self.max_parallel)

    # -- enqueue ----------------------------------------------------------
    def enqueue(self, task: TransferTask) -> None:
        with self._lock:
            if self._closing:
                return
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

    def enqueue_uploads(self, items: List[LocalFileItem], devices) -> int:
        """Build one task per (item, device). Returns task count.

        v3: ``item.remote_rel_path`` (e.g. "照片/2026/a.jpg") is used
        when set, so a queued folder keeps its structure on the
        device; otherwise the basename is uploaded to the root.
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
            for device in devices:
                task = TransferTask(
                    task_id=uuid.uuid4().hex, direction="upload",
                    device_id=device.id,
                    device_name=device.display_name,
                    local_path=item.path,
                    remote_path=REMOTE_ROOT + rel,
                    size=item.size, local_file_id=item.id)
                self.enqueue(task)
                item.task_ids.append(task.task_id)
                item.device_results[device.id] = "上传中"
                total += 1
        return total

    def enqueue_downloads(self, remote_files, device) -> int:
        """Enqueue downloads; directories are expanded recursively.

        Directory expansion does FTP I/O, so it runs in a worker
        thread instead of blocking the UI thread that called this.
        The returned count is the number of plain-file tasks enqueued
        immediately; expanded files are enqueued by the worker thread
        as they are discovered.
        """
        from .config import LOCAL_ROOT
        total = 0
        dirs = []
        for remote in remote_files:
            rel = remote.rel_path or remote.name
            if remote.is_dir:
                dirs.append(remote)
                continue
            task = TransferTask(
                task_id=uuid.uuid4().hex, direction="download",
                device_id=device.id, device_name=device.display_name,
                local_path=str(LOCAL_ROOT / rel),
                remote_path=REMOTE_ROOT + rel,
                size=remote.size)
            self.enqueue(task)
            total += 1
        for remote in dirs:
            threading.Thread(
                target=self._expand_download_dir,
                args=(remote, device), name=f"ftp-expand-{remote.name}",
                daemon=True).start()
        return total

    def _expand_download_dir(self, remote, device) -> None:
        """Worker thread: list a remote directory recursively and
        enqueue one download task per file, preserving structure."""
        from .config import LOCAL_ROOT
        try:
            conn = self.connections.get(device.id)
            rel = remote.rel_path or remote.name
            files = conn.list_recursive(REMOTE_ROOT + rel)
        except Exception as exc:
            debug_log(f"展开远程文件夹失败 {remote.name}: {exc!r}")
            self._ui_post(lambda: self._report_expand_failure(device, remote, exc))
            return
        for entry in files:
            task = TransferTask(
                task_id=uuid.uuid4().hex, direction="download",
                device_id=device.id, device_name=device.display_name,
                local_path=str(LOCAL_ROOT / entry.rel_path),
                remote_path=REMOTE_ROOT + entry.rel_path,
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
        threading.Thread(
            target=self._delete_remote_files_worker, args=(device, list(files)),
            name=f"ftp-delete-{device.id}", daemon=True).start()

    def _delete_remote_files_worker(self, device, files) -> None:
        conn = self.connections.get(device.id)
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
        threading.Thread(
            target=self._create_remote_folder_worker, args=(device, name),
            name=f"ftp-mkdir-{device.id}", daemon=True).start()

    def _create_remote_folder_worker(self, device, name: str) -> None:
        conn = self.connections.get(device.id)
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
        threading.Thread(
            target=self._rename_remote_worker,
            args=(device, old_rel, new_name),
            name=f"ftp-rename-{device.id}", daemon=True).start()

    def _rename_remote_worker(self, device, old_rel: str, new_name: str) -> None:
        parent = old_rel.rsplit("/", 1)[0] if "/" in old_rel else ""
        new_rel = f"{parent}/{new_name}" if parent else new_name
        conn = self.connections.get(device.id)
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
        return True

    def resume_task(self, task_id: str) -> bool:
        """Resume a paused task, reusing the same task object/id — no
        duplicate TransferTask is created. The resume offset is
        captured from task.transferred and passed to the FTP layer on
        re-run. Returns True if something was resumed."""
        with self._lock:
            if self._closing:
                return False
            task = self.tasks.get(task_id)
            if task is None or not task.paused or task.status != "已暂停":
                return False
            task.paused = False
            task.resume_from = max(0, int(task.transferred or 0))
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
        history and connections without racing a live worker."""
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
                status=status_text, error=task.error))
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
        max_attempts = (MAX_DOWNLOAD_RECOVERY_ATTEMPTS + 1
                        if task.direction == "download" else 1)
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
                            is_paused=lambda: task.paused)
                        assert isinstance(final_name, str), \
                            f"upload() must return str, got {type(final_name)}"
                        task.remote_path = REMOTE_ROOT + final_name
                        task.status = "完成"
                        task.transferred = task.size
                        task.resume_from = 0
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
                            is_paused=lambda: task.paused)
                        task.local_path = str(final_path)
                        task.status = "完成"
                        task.transferred = task.size
                        task.resume_from = 0
                    break
                except TransferCancelled:
                    raise
                except TransferOutcomeUncertain:
                    raise
                except TransferSkipped as exc:
                    task.skipped = True
                    task.status = "完成"
                    task.transferred = 0
                    task.error = ""
                    if exc.final_name:
                        task.remote_path = REMOTE_ROOT + exc.final_name
                    debug_log(f"任务已跳过（冲突策略 skip）: {task.task_id}; {exc}")
                    break
                except ResumeFallbackRequired as exc:
                    if attempt >= max_attempts:
                        raise
                    # Audit #4: download() already deleted its own
                    # temp file before raising; nothing to clean here.
                    debug_log(f"下载续传不受支持，任务 {task.task_id} 将从零重试: {exc!r}")
                except Exception as exc:
                    if cancel_event.is_set():
                        raise TransferCancelled("用户取消") from exc
                    if (task.direction != "download"
                            or not is_transient_transfer_error(exc)
                            or attempt >= max_attempts):
                        raise
                    debug_log(f"下载瞬态失败，任务 {task.task_id} 第 {attempt}/{max_attempts} 次恢复: {exc!r}")
                delay = DOWNLOAD_RETRY_BASE_SECONDS * (2 ** (attempt - 1))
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
