# -*- coding: utf-8 -*-
"""Entry point: ``python -m winftpx``.

PySide6 first; if it cannot be imported, fall back to Tk automatically.
No pywin32 is required in either mode.

Two phases, deliberately separate (audit #2): only a genuine import
failure counts as "PySide6 未安装". If PySide6 imports fine but the
Qt app itself fails to construct (bad display, broken Qt install,
...), that is a runtime failure — and it also falls through to Tk.
"""
from __future__ import annotations

import os
import platform
import shutil
import sys
from pathlib import Path

from . import __version__


def _is_frozen() -> bool:
    """True when running from a packaged EXE.

    PyInstaller sets ``sys.frozen`` / ``sys._MEIPASS``; Nuitka injects
    ``__compiled__`` into the main module (and also sets ``sys.frozen``
    in standalone builds). Checking all three keeps this working no
    matter which packager produced the binary.
    """
    if getattr(sys, "frozen", False):
        return True
    if hasattr(sys, "_MEIPASS"):
        return True
    return "__compiled__" in globals()


def _migrate_legacy_data(data_dir: Path) -> None:
    """One-time migration: if the frozen data dir has no devices.json
    yet, copy it (and the transfer history) from next to the EXE, so
    users upgrading from the portable .py version keep their devices.
    Never raises — a failed migration must not stop startup.
    """
    try:
        target = data_dir / "devices.json"
        if target.exists():
            return
        exe_dir = Path(sys.executable).resolve().parent
        for name in ("devices.json", "transfer_history.json"):
            src = exe_dir / name
            if src.is_file() and not (data_dir / name).exists():
                shutil.copy2(src, data_dir / name)
    except Exception:
        pass


def _data_dir() -> Path:
    """Where devices.json / history / logs live.

    Source runs (``python run.py`` / ``python -m winftpx``): next to
    the project, exactly like v1–v8 always did.

    Packaged EXE (Nuitka onefile / PyInstaller): the bundle extracts
    to a temp dir, so writing next to ``__file__`` would lose data on
    exit — and Program Files is not writable without elevation. Use
    the per-user app-data dir instead:

    - Windows: ``%APPDATA%\\WinFTPx``
    - macOS: ``~/Library/Application Support/WinFTPx``
    - Linux: ``$XDG_DATA_HOME/winftpx`` or ``~/.local/share/winftpx``
    """
    if not _is_frozen():
        here = Path(__file__).resolve().parent.parent
        return here
    system = platform.system()
    if system == "Windows":
        base = Path(os.environ.get("APPDATA", "")) or (
            Path.home() / "AppData" / "Roaming")
        data = base / "WinFTPx"
    elif system == "Darwin":
        data = Path.home() / "Library" / "Application Support" / "WinFTPx"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", "")) or (
            Path.home() / ".local" / "share")
        data = Path(base) / "winftpx"
    data.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_data(data)
    return data


def _run_tk(data_dir: Path) -> int:
    """Tk fallback. Returns 1 on failure; prints to stderr instead of
    showing a messagebox, because when Tk itself fails there may be
    no root window for a dialog to attach to (audit #3)."""
    import tkinter as tk

    from .logging_setup import debug_log
    from .tk_app.main_window import TkApp

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"Tk 界面无法启动：{exc}\n请安装 PySide6 后重试：pip install PySide6",
              file=sys.stderr)
        return 1
    try:
        from .config import ConfigManager
        config = ConfigManager(data_dir / "devices.json")
        TkApp(root, config, data_dir)
    except Exception as exc:
        debug_log(f"Tk 界面启动失败: {exc!r}")
        print(f"Tk 界面启动失败：{exc}", file=sys.stderr)
        try:
            root.destroy()
        except tk.TclError:
            pass
        return 1
    root.mainloop()
    return 0


def main() -> int:
    from .config import ConfigManager
    from .logging_setup import configure_logging, debug_log

    data_dir = _data_dir()
    configure_logging(data_dir / "logs")
    debug_log(f"程序启动 (winftpx v{__version__})")

    if platform.system() != "Windows":
        # The FTP logic itself is cross-platform (tests run on Linux),
        # but the shipped UI targets Windows, like v1.
        print("提示：本程序面向 Windows；当前系统为 "
              f"{platform.system()}，仍可启动界面进行测试。")

    # --- Phase (a): import PySide6 --------------------------------------
    try:
        from PySide6.QtWidgets import QApplication
        from .qt_app.main_window import MainWindow
    except ImportError as exc:
        debug_log(f"PySide6 不可用，自动降级到 Tk：{exc!r}")
        print(f"PySide6 未安装（{exc}），自动使用 Tk 兼容模式。")
        print("要使用完整版请运行：pip install PySide6")
        return _run_tk(data_dir)

    # --- Phase (b): construct the Qt app ----------------------------------
    try:
        app = QApplication(sys.argv)
        config = ConfigManager(data_dir / "devices.json")
        window = MainWindow(config, data_dir)
        window.show()
    except Exception as exc:
        debug_log(f"Qt 界面启动失败，自动降级到 Tk：{exc!r}")
        print(f"Qt 界面启动失败（{exc}），自动使用 Tk 兼容模式。")
        return _run_tk(data_dir)

    try:
        return app.exec()
    except Exception as exc:
        # v5 audit P1-5: the Qt engine must be stopped BEFORE falling
        # back to Tk, or two engines would run at once (both writing
        # devices.json / transfer_history.json and connecting to the
        # same phones).
        debug_log(f"Qt 主循环异常退出，自动降级到 Tk：{exc!r}")
        print(f"Qt 主循环异常（{exc}），自动使用 Tk 兼容模式。")
        try:
            window.close()
        except Exception:
            pass
        try:
            window.engine.shutdown()
        except Exception:
            pass
        return _run_tk(data_dir)


if __name__ == "__main__":
    raise SystemExit(main())
