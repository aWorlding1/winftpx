# -*- coding: utf-8 -*-
"""双击 / 命令行启动入口。

    python run.py
    python -m winftpx

优先 PySide6，缺失时自动降级 Tk，无需任何参数。
"""
import os
import sys

_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)

from winftpx.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
