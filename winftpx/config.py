# -*- coding: utf-8 -*-
"""Configuration: devices.json + runtime / interaction settings.

Fixes vs v1:
- Device stores the resolved prefix string, not an index into a global
  manager (v1 ``Device.host`` read a module-global CONFIG_MANAGER).
- Corrupt JSON no longer wipes the device list: the bad file is isolated
  as ``devices.corrupt.<timestamp>.json`` and defaults are loaded, with
  the problem reported to the caller instead of raising out of the UI.
- Saves are atomic (temp file + os.replace + fsync) and debounced by
  the UI; this module itself never blocks the UI thread on fsync more
  than necessary, and ``save()`` is safe to call from any thread.
- Old v1 files (``prefix_index``) are migrated automatically.

v3 audit fixes:
- #11 save() preserves settings keys it does not know (e.g. last_dir,
  window geometry) instead of rebuilding a hardcoded dict.
- #12 load() validates the types of the top level, settings, presets
  and devices, and falls back per-part with load_warning instead of
  raising on well-formed-but-wrongly-typed JSON.
- #16 Device validation lives in models.Device.__post_init__; load()
  skips invalid devices (counted in load_warning) instead of dying.
- #20 timeouts raised for waking Android servers: CONNECT 5s, COMMAND 10s.
- conflict_policy (rename / overwrite / skip, default rename) is a
  validated, preserved setting; the transfer engine reads it.
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from .logging_setup import debug_log
from .models import Device

DEFAULT_PORT = 2121
REMOTE_ROOT = "/storage/emulated/0/windows_ftp/"
LOCAL_ROOT = Path.home() / "windows_ftp"

CONNECT_TIMEOUT = 5.0
COMMAND_TIMEOUT = 10.0
TRANSFER_TIMEOUT = 60.0
BUFFER_SIZE = 1024 * 1024

MAX_PARALLEL_TRANSFERS = 3
PROGRESS_UI_INTERVAL_MS = 120
HISTORY_FLUSH_DELAY_SECONDS = 0.75
CONNECTION_HEALTH_TTL_SECONDS = 8.0
MAX_RETAINED_TASKS = 2000
MAX_DOWNLOAD_RECOVERY_ATTEMPTS = 2
DOWNLOAD_RETRY_BASE_SECONDS = 0.5
# v5 S2/S7: upload gets one recovery attempt by default (it used to
# have none while downloads had two). All three are overridable via
# settings (retry_download_attempts / retry_upload_attempts are TOTAL
# attempts, 1 = no retry) and TransferEngine.set_retry_settings().
MAX_UPLOAD_RECOVERY_ATTEMPTS = 1
DEFAULT_RETRY_DOWNLOAD_ATTEMPTS = MAX_DOWNLOAD_RECOVERY_ATTEMPTS + 1
DEFAULT_RETRY_UPLOAD_ATTEMPTS = MAX_UPLOAD_RECOVERY_ATTEMPTS + 1
DEFAULT_SPEED_LIMIT_KBPS = 0  # v5 M10: 0 = unlimited
# v6 M1: server temp files older than this many days are treated as
# stale and cleaned up (task deleted / pruned / paused too long).
DEFAULT_TEMP_MAX_AGE_DAYS = 7
# v7 M1: a transfer with no progress for this many seconds is treated
# as stalled (watchdog interrupts the attempt, engine retries it).
DEFAULT_STALL_TIMEOUT_SECONDS = 30
# v7 M5: trash backups older than this many days are pruned
# automatically (0 = never expire by age); the trash is also capped
# at this total size (oldest first).
DEFAULT_TRASH_MAX_AGE_DAYS = 30
DEFAULT_TRASH_MAX_TOTAL_BYTES = 2 * 1024 ** 3

CONFLICT_POLICIES = ("rename", "overwrite", "skip", "newer")
DEFAULT_CONFLICT_POLICY = "rename"

DEFAULT_PREFIX_PRESETS = ["192.168.101.", "192.168.253.", "192.168."]

DEFAULT_RUNTIME_SETTINGS = {
    "max_parallel_transfers": MAX_PARALLEL_TRANSFERS,
    "progress_ui_interval_ms": PROGRESS_UI_INTERVAL_MS,
    "history_flush_delay_ms": int(HISTORY_FLUSH_DELAY_SECONDS * 1000),
    "connection_health_ttl_seconds": CONNECTION_HEALTH_TTL_SECONDS,
}
DEFAULT_INTERACTION_SETTINGS = {"reduce_motion": False}


def _recovery_path(path: Path, label: str) -> Path:
    # v5 audit §3.2: a seconds-only stamp lets two corruptions in the
    # same second overwrite each other's isolation file.
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return path.with_name(f"{path.stem}.{label}.{stamp}{path.suffix}")


def atomic_write_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            temp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


class ConfigManager:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.settings: Dict = {}
        self.current_prefix_presets = DEFAULT_PREFIX_PRESETS.copy()
        self.theme_dark = False
        self.conflict_policy = DEFAULT_CONFLICT_POLICY
        self.runtime_settings = DEFAULT_RUNTIME_SETTINGS.copy()
        self.interaction_settings = DEFAULT_INTERACTION_SETTINGS.copy()
        # Set by load() when a file had to be recovered; UI shows it once.
        self.load_warning: str = ""
        # v5 C4: True when load() fell back to defaults because the
        # file was corrupt/unreadable AND the original file is still
        # at self.path (isolation failed or was impossible). save()
        # refuses to overwrite in that state, so a later save can
        # never destroy the user's original device list.
        self._loaded_defaults_because_corrupt = False
        # v5 M10 / S7: validated in _apply_settings().
        self.speed_limit_kbps = DEFAULT_SPEED_LIMIT_KBPS
        self.retry_download_attempts = DEFAULT_RETRY_DOWNLOAD_ATTEMPTS
        self.retry_upload_attempts = DEFAULT_RETRY_UPLOAD_ATTEMPTS
        self.retry_base_seconds = DOWNLOAD_RETRY_BASE_SECONDS
        # v6 M1: stale server-temp age limit (days).
        self.temp_max_age_days = DEFAULT_TEMP_MAX_AGE_DAYS
        # v7 M1 / M5 / M2: stall watchdog timeout (seconds), trash
        # expiry (days, 0 = never) and trash size cap (bytes), and
        # the last download directory the user picked.
        self.stall_timeout_seconds = DEFAULT_STALL_TIMEOUT_SECONDS
        self.trash_max_age_days = DEFAULT_TRASH_MAX_AGE_DAYS
        self.trash_max_total_bytes = DEFAULT_TRASH_MAX_TOTAL_BYTES
        self.last_download_dir = ""

    # -- validation -----------------------------------------------------
    @staticmethod
    def _validated_runtime_settings(raw) -> Dict:
        raw = raw if isinstance(raw, dict) else {}

        def integer(key, low, high):
            try:
                return max(low, min(high, int(raw.get(key, DEFAULT_RUNTIME_SETTINGS[key]))))
            except (TypeError, ValueError):
                return DEFAULT_RUNTIME_SETTINGS[key]

        def decimal(key, low, high):
            try:
                return max(low, min(high, float(raw.get(key, DEFAULT_RUNTIME_SETTINGS[key]))))
            except (TypeError, ValueError):
                return DEFAULT_RUNTIME_SETTINGS[key]

        return {
            "max_parallel_transfers": integer("max_parallel_transfers", 1, 8),
            "progress_ui_interval_ms": integer("progress_ui_interval_ms", 60, 1000),
            "history_flush_delay_ms": integer("history_flush_delay_ms", 100, 5000),
            "connection_health_ttl_seconds": decimal("connection_health_ttl_seconds", 1.0, 120.0),
        }

    @staticmethod
    def _validated_interaction_settings(raw) -> Dict:
        raw = raw if isinstance(raw, dict) else {}
        return {"reduce_motion": bool(raw.get(
            "reduce_motion", DEFAULT_INTERACTION_SETTINGS["reduce_motion"]))}

    @staticmethod
    def _validated_conflict_policy(raw) -> str:
        policy = str(raw or "").strip().lower()
        return policy if policy in CONFLICT_POLICIES else DEFAULT_CONFLICT_POLICY

    @staticmethod
    def _validated_presets(raw) -> List[str]:
        # Audit #12: a presets *string* used to become a list of chars.
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, (list, tuple)):
            return DEFAULT_PREFIX_PRESETS.copy()
        presets = [str(p).strip() for p in raw if isinstance(p, str) and str(p).strip()]
        return presets or DEFAULT_PREFIX_PRESETS.copy()

    def _isolate_corrupt(self) -> Optional[Path]:
        """Move the corrupt config file aside; returns the new path,
        or None when the move failed (the original is still in place)."""
        recovered = _recovery_path(self.path, "corrupt")
        try:
            self.path.replace(recovered)
            return recovered
        except Exception as move_exc:
            debug_log(f"配置损坏且隔离失败: {move_exc}")
            return None

    # -- load / save ----------------------------------------------------
    def _default_devices(self) -> List[Device]:
        return [
            Device("device_001", "10", prefix=DEFAULT_PREFIX_PRESETS[0]),
            Device("device_002", "11", prefix=DEFAULT_PREFIX_PRESETS[0]),
        ]

    def _default_settings(self) -> Dict:
        return {
            "version": 2,
            "port": DEFAULT_PORT,
            "remote_root": REMOTE_ROOT,
            "local_root": str(LOCAL_ROOT),
            "conflict_policy": DEFAULT_CONFLICT_POLICY,
            "connect_timeout": CONNECT_TIMEOUT,
            "prefix_presets": DEFAULT_PREFIX_PRESETS.copy(),
            "theme_dark": False,
            # v8 C-S5: completion sound, default off (both UIs read
            # settings.get("completion_sound", False); save() keeps
            # the key once written, so old files gain it on next save).
            "completion_sound": False,
        }

    def _apply_settings(self, settings) -> None:
        """Validate a settings dict into the manager's attributes."""
        if not isinstance(settings, dict):
            settings = {}
        self.settings = dict(settings)
        presets = self._validated_presets(settings.get("prefix_presets"))
        if "host_prefix" in settings:  # very old file
            old = settings.get("host_prefix")
            if isinstance(old, str) and old and old not in presets:
                presets.insert(0, old)
        self.current_prefix_presets = presets
        self.theme_dark = bool(settings.get("theme_dark", False))
        self.conflict_policy = self._validated_conflict_policy(
            settings.get("conflict_policy", DEFAULT_CONFLICT_POLICY))
        self.runtime_settings = self._validated_runtime_settings(
            settings.get("runtime", {}))
        self.interaction_settings = self._validated_interaction_settings(
            settings.get("interaction", {}))
        # v5 M10 / S7: global speed limit (KB/s, 0 = unlimited) and
        # retry policy (TOTAL attempts, 1 = no retry; base backoff).
        try:
            self.speed_limit_kbps = max(
                0, int(settings.get("speed_limit_kbps",
                                    DEFAULT_SPEED_LIMIT_KBPS)))
        except (TypeError, ValueError):
            self.speed_limit_kbps = DEFAULT_SPEED_LIMIT_KBPS
        try:
            self.retry_download_attempts = max(
                1, min(5, int(settings.get(
                    "retry_download_attempts",
                    DEFAULT_RETRY_DOWNLOAD_ATTEMPTS))))
        except (TypeError, ValueError):
            self.retry_download_attempts = DEFAULT_RETRY_DOWNLOAD_ATTEMPTS
        try:
            self.retry_upload_attempts = max(
                1, min(5, int(settings.get(
                    "retry_upload_attempts",
                    DEFAULT_RETRY_UPLOAD_ATTEMPTS))))
        except (TypeError, ValueError):
            self.retry_upload_attempts = DEFAULT_RETRY_UPLOAD_ATTEMPTS
        try:
            self.retry_base_seconds = max(
                0.1, min(10.0, float(settings.get(
                    "retry_base_seconds", DOWNLOAD_RETRY_BASE_SECONDS))))
        except (TypeError, ValueError):
            self.retry_base_seconds = DOWNLOAD_RETRY_BASE_SECONDS
        # v6 M1: stale-temp age limit, 1–365 days.
        try:
            self.temp_max_age_days = max(
                1, min(365, int(settings.get(
                    "temp_max_age_days", DEFAULT_TEMP_MAX_AGE_DAYS))))
        except (TypeError, ValueError):
            self.temp_max_age_days = DEFAULT_TEMP_MAX_AGE_DAYS
        # v7 M1: stall watchdog timeout, 1–600 seconds.
        try:
            self.stall_timeout_seconds = max(
                1, min(600, int(settings.get(
                    "stall_timeout_seconds", DEFAULT_STALL_TIMEOUT_SECONDS))))
        except (TypeError, ValueError):
            self.stall_timeout_seconds = DEFAULT_STALL_TIMEOUT_SECONDS
        # v7 M5: trash expiry, 0–365 days (0 = never expires by age);
        # trash total cap in bytes, 0 = no cap.
        try:
            self.trash_max_age_days = max(
                0, min(365, int(settings.get(
                    "trash_max_age_days", DEFAULT_TRASH_MAX_AGE_DAYS))))
        except (TypeError, ValueError):
            self.trash_max_age_days = DEFAULT_TRASH_MAX_AGE_DAYS
        try:
            self.trash_max_total_bytes = max(
                0, int(settings.get(
                    "trash_max_total_bytes", DEFAULT_TRASH_MAX_TOTAL_BYTES)))
        except (TypeError, ValueError):
            self.trash_max_total_bytes = DEFAULT_TRASH_MAX_TOTAL_BYTES
        # v7 M2: last download directory the user picked ("" = default).
        last_dir = settings.get("last_download_dir", "")
        self.last_download_dir = (str(last_dir)
                                  if isinstance(last_dir, str) else "")

    def load(self) -> List[Device]:
        with self.lock:
            self.load_warning = ""
            self._loaded_defaults_because_corrupt = False
            if not self.path.exists():
                devices = self._default_devices()
                self.settings = self._default_settings()
                self._apply_settings(self.settings)
                self.save(devices)
                debug_log("配置文件不存在，已创建默认设备")
                return devices
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                recovered = self._isolate_corrupt()
                self._loaded_defaults_because_corrupt = recovered is None
                self.settings = self._default_settings()
                self._apply_settings(self.settings)
                where = (f"已隔离为 {recovered.name}，" if recovered
                         else "隔离失败，原文件仍在，")
                self.load_warning = (
                    f"devices.json 已损坏，{where}已恢复默认设备。"
                    f"（损坏原因：{exc}）")
                debug_log(self.load_warning)
                return self._default_devices()
            except UnicodeDecodeError as exc:
                # v5 C4: non-UTF-8 bytes used to fall into the generic
                # branch below — defaults loaded, file NOT isolated,
                # and the next save silently destroyed the user's
                # device list. Treat it exactly like corrupt JSON.
                recovered = self._isolate_corrupt()
                self._loaded_defaults_because_corrupt = recovered is None
                self.settings = self._default_settings()
                self._apply_settings(self.settings)
                where = (f"已隔离为 {recovered.name}，" if recovered
                         else "隔离失败，原文件仍在，")
                self.load_warning = (
                    f"devices.json 编码损坏（非 UTF-8），{where}已恢复默认设备。"
                    f"（损坏原因：{exc}）")
                debug_log(self.load_warning)
                return self._default_devices()
            except Exception as exc:  # unreadable file, permission, …
                debug_log(f"读取配置失败: {exc}")
                # The original file is still in place and unreadable;
                # never let a later save overwrite it (v5 C4).
                self._loaded_defaults_because_corrupt = True
                self.load_warning = f"读取 devices.json 失败（{exc}），已使用默认设备。"
                self.settings = self._default_settings()
                self._apply_settings(self.settings)
                return self._default_devices()

            # Audit #12: well-formed JSON with the wrong top-level type
            # (a list, a string, …) used to raise in .get().
            # v6 P1-2: this is "the file's content is unusable", exactly
            # like corrupt JSON — set the guard so a later save can
            # never overwrite the user's original file. (The original
            # is still in place; nothing was isolated because the
            # bytes themselves are fine, only their shape is wrong.)
            if not isinstance(data, dict):
                self._loaded_defaults_because_corrupt = True
                self.load_warning = (
                    f"devices.json 顶层不是对象（是 {type(data).__name__}），"
                    "已恢复默认设备。")
                debug_log(self.load_warning)
                self.settings = self._default_settings()
                self._apply_settings(self.settings)
                return self._default_devices()

            settings = data.get("settings")
            if not isinstance(settings, dict):
                if settings is not None:
                    self.load_warning = (
                        "devices.json 的 settings 不是对象，已使用默认设置。")
                settings = {}
            self._apply_settings(settings)

            devices_key_present = "devices" in data
            raw_devices = data.get("devices")
            if raw_devices is None:
                raw_devices = []
            if not isinstance(raw_devices, list):
                # v6 P1-2: same guard as the corrupt-file branches —
                # the user's hand-written content must not be
                # overwritten by a save that follows this load.
                self._loaded_defaults_because_corrupt = True
                self.load_warning += " devices 不是列表，已忽略设备列表。"
                raw_devices = []
            devices = []
            skipped = 0
            for raw in raw_devices:
                if not isinstance(raw, dict):
                    skipped += 1
                    continue
                prefix = str(raw.get("prefix") or "")
                if not prefix:  # v1 file: resolve prefix_index
                    try:
                        idx = int(raw.get("prefix_index", 0))
                        prefix = self.current_prefix_presets[idx]
                    except Exception:
                        prefix = self.current_prefix_presets[0]
                try:
                    port = int(raw.get("port", DEFAULT_PORT))
                except (TypeError, ValueError):
                    port = DEFAULT_PORT
                # v4: last browsed remote dir, per device. Must be a
                # string that is "" or starts with "/" (REMOTE_ROOT is
                # such a value); anything else resets to "" with a
                # warning instead of being stored.
                raw_last = raw.get("last_remote_dir", "")
                if not isinstance(raw_last, str):
                    self.load_warning += (
                        " 某设备的 last_remote_dir 不是字符串，已重置为空。")
                    raw_last = ""
                elif raw_last and not raw_last.startswith("/"):
                    self.load_warning += (
                        f" 某设备的 last_remote_dir（{raw_last!r}）不是绝对路径，"
                        "已重置为空。")
                    raw_last = ""
                try:
                    devices.append(Device(
                        id=str(raw.get("id") or uuid.uuid4().hex[:12]),
                        host_suffix=str(raw.get("host_suffix", "")),
                        name=str(raw.get("name", "")),
                        prefix=prefix,
                        port=port,
                        enabled=bool(raw.get("enabled", True)),
                        last_remote_dir=raw_last,
                        # v5 M1/M9: optional fields; old files without
                        # them load exactly as before.
                        username=str(raw.get("username") or ""),
                        password=str(raw.get("password") or ""),
                        last_seen=str(raw.get("last_seen") or ""),
                        # v6 S3: organisation fields, same treatment.
                        group=str(raw.get("group") or ""),
                        pinned=bool(raw.get("pinned", False)),
                        note=str(raw.get("note") or ""),
                        # v7 S2: per-device speed limit (KB/s, 0 =
                        # follow global); Device.__post_init__ clamps
                        # garbage to 0.
                        speed_limit_kbps=raw.get("speed_limit_kbps") or 0,
                        # v8 M6 / S2: last seen IP + per-device
                        # download folder; old files without them
                        # load as "".
                        last_seen_ip=str(raw.get("last_seen_ip") or ""),
                        last_download_dir=str(
                            raw.get("last_download_dir") or ""),
                    ))
                except ValueError as exc:
                    # Audit #16: invalid device (bad suffix / port) is
                    # skipped, not fatal.
                    skipped += 1
                    debug_log(f"跳过无效设备记录: {exc!r}")
            if skipped:
                self.load_warning += f" 已跳过 {skipped} 条无效设备记录。"
            # v8 P3-4(d): two devices sharing one id used to silently
            # collapse into one connection (the second device was
            # unreachable in the UI and in FTPConnectionManager). The
            # duplicate keeps its settings but gets a fresh id, and
            # the rename is reported so the user can tell the devices
            # apart. FTPConnectionManager applies the same rule
            # defensively for devices built without going through
            # load().
            seen_ids = set()
            for dev in devices:
                if dev.id in seen_ids:
                    new_id = uuid.uuid4().hex[:12]
                    while new_id in seen_ids:
                        new_id = uuid.uuid4().hex[:12]
                    self.load_warning += (
                        f" 设备 {dev.display_name} 的 id 与另一台设备重复，"
                        f"已自动改为 {new_id}。")
                    debug_log(
                        f"设备 id 重复，已自动改 id: {dev.id!r} -> {new_id!r}")
                    dev.id = new_id
                seen_ids.add(dev.id)
            if not devices and devices_key_present:
                # v7 R7: the file HAD a devices list (explicitly empty
                # or every entry invalid) but nothing usable came out
                # of it — returning the defaults silently would let
                # the next save overwrite the user's hand-written file
                # with phantom devices. Same guard as the corrupt-file
                # branches: refuse to overwrite until the user deals
                # with the file (load_warning says so).
                self._loaded_defaults_because_corrupt = True
                self.load_warning += (
                    " 设备列表为空或全部无效，已恢复默认设备；"
                    "为保护原文件，本次启动禁止保存配置。")
            debug_log(f"加载配置成功，设备数量: {len(devices)}")
            return devices or self._default_devices()

    def save(self, devices: List[Device]) -> None:
        with self.lock:
            # v5 C4: after a corrupt load whose original file is still
            # in place, refuse to overwrite it — the user's device
            # list would be destroyed. The caller (UI) must surface
            # this and let the user deal with the isolated file first.
            if self._loaded_defaults_because_corrupt:
                raise RuntimeError(
                    "配置文件曾因损坏加载默认值，且原文件仍在原处，"
                    "已拒绝覆盖以保护原有设备列表。"
                    "请先检查隔离的 devices.corrupt.*.json 文件。")
            # Audit #11: start from the settings we loaded (deep copy)
            # so keys this code does not know — last_dir, window
            # geometry, future settings — survive a save.
            settings = copy.deepcopy(self.settings) if isinstance(self.settings, dict) else {}
            settings.update({
                "version": 2,
                "port": DEFAULT_PORT,
                "remote_root": REMOTE_ROOT,
                "local_root": str(LOCAL_ROOT),
                "conflict_policy": self.conflict_policy,
                "connect_timeout": CONNECT_TIMEOUT,
                "prefix_presets": self.current_prefix_presets,
                "theme_dark": self.theme_dark,
                "runtime": self.runtime_settings,
                "interaction": self.interaction_settings,
                # v5 M10 / S7
                "speed_limit_kbps": self.speed_limit_kbps,
                "retry_download_attempts": self.retry_download_attempts,
                "retry_upload_attempts": self.retry_upload_attempts,
                "retry_base_seconds": self.retry_base_seconds,
                # v6 M1
                "temp_max_age_days": self.temp_max_age_days,
                # v7 M1 / M5 / M2
                "stall_timeout_seconds": self.stall_timeout_seconds,
                "trash_max_age_days": self.trash_max_age_days,
                "trash_max_total_bytes": self.trash_max_total_bytes,
                "last_download_dir": self.last_download_dir,
            })
            self.settings = settings
            data = {
                "version": 2,
                "settings": settings,
                "devices": [{
                    "id": d.id, "host_suffix": d.host_suffix, "name": d.name,
                    "prefix": d.prefix, "port": d.port, "enabled": d.enabled,
                    "last_remote_dir": d.last_remote_dir,
                    "username": d.username, "password": d.password,
                    "last_seen": d.last_seen,
                    "group": d.group, "pinned": d.pinned, "note": d.note,
                    "speed_limit_kbps": d.speed_limit_kbps,
                    "last_seen_ip": d.last_seen_ip,
                    "last_download_dir": d.last_download_dir,
                } for d in devices],
            }
            # v8 M8: rotate backups BEFORE overwriting, so a bad save
            # (crash mid-write, disk full) can always be rolled back
            # to one of the last three good copies. A failed rotation
            # must never block the save itself.
            self._rotate_backups()
            atomic_write_json(self.path, data)
            debug_log("配置已原子保存")

    def _rotate_backups(self) -> None:
        """v8 M8: devices.json -> .bak.1 -> .bak.2 -> .bak.3 (oldest
        dropped). Only the current file is rotated; missing backups
        are simply skipped."""
        try:
            if not self.path.exists():
                return
            for i in (3, 2, 1):
                src = self.path.with_name(f"{self.path.name}.bak.{i}")
                if not src.exists():
                    continue
                if i == 3:
                    try:
                        src.unlink()
                    except OSError as exc:
                        debug_log(f"删除旧备份失败 {src}: {exc}")
                    continue
                dst = self.path.with_name(f"{self.path.name}.bak.{i + 1}")
                try:
                    os.replace(src, dst)
                except OSError as exc:
                    debug_log(f"轮换备份失败 {src} -> {dst}: {exc}")
            try:
                os.replace(self.path,
                           self.path.with_name(f"{self.path.name}.bak.1"))
            except OSError as exc:
                debug_log(f"备份当前配置失败: {exc}")
        except Exception as exc:  # rotation must never break save()
            debug_log(f"备份轮换异常（已忽略）: {exc}")

    def find_usable_backup(self) -> Optional[Path]:
        """v8 M8: newest backup (.bak.1 first) whose content parses
        as a JSON object; None when no backup is usable. The caller
        (UI) copies the returned file over devices.json and reloads —
        this method only finds, never restores."""
        for i in (1, 2, 3):
            cand = self.path.with_name(f"{self.path.name}.bak.{i}")
            try:
                if not cand.exists():
                    continue
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return cand
                debug_log(f"备份 {cand.name} 顶层不是对象，已跳过")
            except Exception as exc:
                debug_log(f"备份 {cand.name} 不可用: {exc}")
        return None

    def set_conflict_policy(self, policy: str) -> str:
        """Validate + store a conflict policy; returns the stored value."""
        self.conflict_policy = self._validated_conflict_policy(policy)
        return self.conflict_policy

    def add_prefix_preset(self, prefix: str) -> None:
        if prefix and prefix not in self.current_prefix_presets:
            self.current_prefix_presets.append(prefix)

    def remove_prefix_preset(self, prefix: str) -> None:
        if prefix in self.current_prefix_presets and len(self.current_prefix_presets) > 1:
            self.current_prefix_presets.remove(prefix)
