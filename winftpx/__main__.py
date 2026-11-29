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

import platform
import sys
from pathlib import Path


def _data_dir() -> Path:
    # Config / history / logs live next to the project (same place v1
    # kept devices.json, so an existing devices.json is migrated).
    here = Path(__file__).resolve().parent.parent
    return here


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
    debug_log("程序启动 (winftpx v7)")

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
