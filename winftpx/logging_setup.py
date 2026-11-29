# -*- coding: utf-8 -*-
"""Logging: console + rotating file. No credentials are ever logged.

Audit #22: configure_logging() must not raise when the log directory
cannot be created (read-only disk, bad path, …) — it falls back to a
console-only logger. debug_log()'s print() is wrapped so a
UnicodeEncodeError on a weird console can never propagate into the
transfer / UI code that called it.
"""
from __future__ import annotations

import datetime
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_LOGGER = logging.getLogger("winftpx")


def configure_logging(log_dir: Path) -> logging.Logger:
    """Idempotent: calling twice does not add a second handler."""
    if APP_LOGGER.handlers:
        return APP_LOGGER
    APP_LOGGER.setLevel(logging.INFO)
    APP_LOGGER.propagate = False
    try:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_dir / "winftpx.log", maxBytes=2 * 1024 * 1024,
            backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s.%(msecs)03d %(levelname)s %(threadName)s %(message)s",
            "%Y-%m-%d %H:%M:%S"))
        APP_LOGGER.addHandler(handler)
    except Exception as exc:
        # Console-only fallback; logging must never break the app.
        try:
            fallback = logging.StreamHandler(sys.stderr)
            fallback.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
            APP_LOGGER.addHandler(fallback)
            APP_LOGGER.warning("日志文件不可用，仅输出到控制台: %r", exc)
        except Exception:
            APP_LOGGER.addHandler(logging.NullHandler())
    return APP_LOGGER


def debug_log(msg: str, level: int = logging.INFO) -> None:
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    try:
        print(f"[{timestamp}] {msg}", flush=True)
    except Exception:
        try:
            print(f"[{timestamp}] <unprintable log message>", flush=True)
        except Exception:
            pass
    try:
        APP_LOGGER.log(level, msg)
    except Exception:
        pass
