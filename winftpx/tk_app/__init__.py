"""Tk fallback frontend. Used only when PySide6 is not installed.

Deliberately safe where v1 was not:
- file chooser is ``filedialog.askopenfilenames`` (stdlib), never a
  hand-rolled ctypes OPENFILENAMEW;
- there is NO drag-and-drop here at all — stdlib Tk has no reliable
  Windows drop target, and v1's ctypes WndProc subclassing is what
  crashed the process. The Add button is the way in; the UI says so.
- theme switching only reconfigures styles + tree tags; tables are
  not rebuilt and config is saved on a 500 ms debounce.
"""
from __future__ import annotations
