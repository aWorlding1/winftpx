# -*- coding: utf-8 -*-
"""Transfer history: async load, debounced atomic save.

Fixes vs v1:
- ``add_record`` no longer blocks the UI thread waiting up to 5 s for
  the load to finish; records arriving before load completes are queued
  and merged once loading is done.
- Flush timer is guarded by one lock; ``close()`` cancels the timer
  before flushing so a late timer cannot resurrect a closed manager.

v3 audit fixes:
- #13 per-record validation: one schema-drifted record no longer wipes
  the whole history; malformed records are skipped and counted, and a
  structurally broken file is isolated like a corrupt one.
- #14 get_*() never returns [] silently after a failed / stalled load:
  a load timeout raises TimeoutError, a failed load raises RuntimeError.
- #7 add_record() after close() flushes synchronously (best effort)
  instead of silently dropping the record.
- #18 the configured flush delay is honoured (constructor param +
  set_flush_delay()); the v2 default (0.75 s) is unchanged.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import List, Optional

from .config import atomic_write_json, _recovery_path
from .logging_setup import debug_log
from .models import HistoryRecord

MAX_HISTORY_RECORDS = 1000


def validate_history_record(raw) -> Optional[HistoryRecord]:
    """Validate one stored record; return None when it is unusable.

    Unknown extra keys are dropped; missing optional fields fall back
    to defaults; wrongly-typed required fields invalidate the record.
    """
    if not isinstance(raw, dict):
        return None
    try:
        timestamp = float(raw.get("timestamp", 0))
        size = int(raw.get("size", 0))
    except (TypeError, ValueError):
        return None
    direction = raw.get("direction")
    status = raw.get("status")
    if direction not in ("upload", "download") or not isinstance(status, str):
        return None
    for key in ("device_id", "device_name", "file_name"):
        if not isinstance(raw.get(key), str):
            return None
    error = raw.get("error", "")
    if not isinstance(error, str):
        error = str(error)
    # v5 S1: optional verified flag (old records without it read False).
    verified = raw.get("verified", False)
    if not isinstance(verified, bool):
        verified = bool(verified) if verified in (0, 1) else False
    return HistoryRecord(
        timestamp=timestamp, direction=direction,
        device_id=raw["device_id"], device_name=raw["device_name"],
        file_name=raw["file_name"], size=size, status=status, error=error,
        verified=verified)


class HistoryManager:
    def __init__(self, path: Path, flush_delay_seconds: float = 0.75):
        self.path = Path(path)
        self.flush_delay_seconds = max(0.05, float(flush_delay_seconds))
        self.lock = threading.RLock()
        self.io_lock = threading.Lock()
        self.records: List[HistoryRecord] = []
        self._pending_before_load: List[HistoryRecord] = []
        self.loaded = False
        self.load_failed = False
        self.load_warning: str = ""
        self.load_event = threading.Event()
        self._dirty = False
        self._flush_timer: Optional[threading.Timer] = None
        self._closed = False
        threading.Thread(target=self._load_async, name="history-loader",
                         daemon=True).start()

    def set_flush_delay(self, seconds: float) -> None:
        """Audit #18: apply the configured history_flush_delay_ms."""
        try:
            self.flush_delay_seconds = max(0.05, float(seconds))
        except (TypeError, ValueError):
            pass

    def _load_async(self):
        try:
            self._load()
        except Exception as exc:
            self.load_failed = True
            self.load_warning = f"历史记录加载失败：{exc}"
            debug_log(f"历史记录加载异常: {exc!r}")
        finally:
            with self.lock:
                pending = self._pending_before_load
                self._pending_before_load = []
                if pending:
                    self.records.extend(pending)
                    self._dirty = True
                if len(self.records) > MAX_HISTORY_RECORDS:
                    self.records = self.records[-MAX_HISTORY_RECORDS:]
                self.loaded = True
            self.load_event.set()

    def _load(self):
        with self.lock:
            if not self.path.exists():
                self.records = []
                return
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                # v5 C4: a non-UTF-8 history file used to raise out of
                # _load_async, leaving load_failed=True forever and the
                # file neither isolated nor recoverable. Treat it
                # exactly like corrupt JSON.
                recovered = _recovery_path(self.path, "corrupt")
                try:
                    self.path.replace(recovered)
                except Exception:
                    pass
                self.records = []
                self.load_warning = f"历史记录损坏，已隔离为: {recovered}（{exc}）"
                debug_log(self.load_warning)
                return
            if not isinstance(data, dict) or not isinstance(data.get("records"), list):
                recovered = _recovery_path(self.path, "corrupt")
                try:
                    self.path.replace(recovered)
                except Exception:
                    pass
                self.records = []
                self.load_warning = f"历史记录结构损坏，已隔离为: {recovered}"
                debug_log(self.load_warning)
                return
            records, skipped = [], 0
            for raw in data["records"]:
                record = validate_history_record(raw)
                if record is None:
                    skipped += 1
                else:
                    records.append(record)
            if skipped:
                debug_log(f"历史记录：跳过 {skipped} 条格式损坏的记录，保留 {len(records)} 条")
                self._dirty = True  # rewrite without the bad records
            self.records = records[-MAX_HISTORY_RECORDS:]

    def wait_loaded(self, timeout: float = 5.0) -> bool:
        return self.load_event.wait(timeout)

    def _mark_dirty_locked(self):
        self._dirty = True
        if self._closed:
            return
        if self._flush_timer and self._flush_timer.is_alive():
            return
        self._flush_timer = threading.Timer(
            self.flush_delay_seconds, self._flush_from_timer)
        self._flush_timer.daemon = True
        self._flush_timer.start()

    def _flush_from_timer(self):
        with self.lock:
            self._flush_timer = None
        self.flush()

    def add_record(self, record: HistoryRecord) -> None:
        with self.lock:
            if self._closed:
                # Audit #7: do not silently drop a record added after
                # close(); flush it synchronously, best effort.
                self.records.append(record)
                if len(self.records) > MAX_HISTORY_RECORDS:
                    self.records = self.records[-MAX_HISTORY_RECORDS:]
                self._dirty = True
                dirty = True
            elif not self.loaded:
                self._pending_before_load.append(record)
                return
            else:
                self.records.append(record)
                if len(self.records) > MAX_HISTORY_RECORDS:
                    self.records = self.records[-MAX_HISTORY_RECORDS:]
                self._mark_dirty_locked()
                return
        if dirty:
            try:
                self.flush(force=True)
            except Exception as exc:
                debug_log(f"关闭后历史记录保存失败: {exc!r}")

    def flush(self, force: bool = False) -> None:
        with self.io_lock:
            with self.lock:
                if not self._dirty and not force:
                    return
                snapshot = {"records": [r.__dict__ for r in self.records]}
                self._dirty = False
            try:
                atomic_write_json(self.path, snapshot)
            except Exception as exc:
                with self.lock:
                    self._dirty = True
                    if not self._closed:
                        self._mark_dirty_locked()
                debug_log(f"历史记录保存失败，将延后重试: {exc!r}")
                raise

    def save(self):
        self.flush(force=True)

    def clear_all(self) -> None:
        self.wait_loaded()
        with self.lock:
            self.records = []
            self._dirty = True
        self.flush(force=True)

    def _require_loaded(self) -> None:
        """Audit #14: never silently return [] after a failed load."""
        if not self.wait_loaded():
            raise TimeoutError("历史记录尚未加载完成（等待超时）")
        if self.load_failed:
            raise RuntimeError(self.load_warning or "历史记录加载失败")

    def get_records_by_device(self, device_id: str) -> List[HistoryRecord]:
        self._require_loaded()
        with self.lock:
            return [r for r in self.records if r.device_id == device_id]

    def get_all_records(self) -> List[HistoryRecord]:
        self._require_loaded()
        with self.lock:
            return list(self.records)

    def close(self) -> None:
        with self.lock:
            self._closed = True
            timer = self._flush_timer
            self._flush_timer = None
        if timer:
            timer.cancel()
        try:
            self.flush(force=True)
        except Exception as exc:
            # v5 audit §3.1: close() used to swallow the flush failure
            # and the records were lost with the process. Retry once
            # (a transient disk error may have cleared); if it still
            # fails, say so loudly — the records stay in memory with
            # _dirty True so a later manual flush can still save them.
            debug_log(f"历史记录关闭时保存失败，重试一次: {exc!r}")
            try:
                self.flush(force=True)
            except Exception as exc2:
                debug_log(f"历史记录关闭时保存仍失败，记录可能丢失: {exc2!r}")
