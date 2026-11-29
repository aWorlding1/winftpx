# -*- coding: utf-8 -*-
"""Light / dark palettes shared by the Qt and Tk frontends.

Theme switching in v1 was slow because ``toggle_theme`` did, on the
UI thread, in order: a synchronous atomic config save (fsync), a
~30-style ttk reconfigure, a full rebuild of the remote table, a full
rebuild of the queue table, and a toast animation.  In v2 the switch
is:

- Qt: one ``QApplication.setPalette`` + one ``setStyleSheet`` call.
  Models are untouched — no table is rebuilt, nothing is re-read
  from disk.  The config save is debounced (500 ms) off the critical
  path.
- Tk: reconfigure ttk styles + tree tags only; tables are not rebuilt.

So a theme switch is a repaint, not a data reload.
"""
from __future__ import annotations

LIGHT = dict(
    BG="#f5f7fa", CARD_BG="#ffffff", CARD_BORDER="#dde0e6",
    ACCENT="#2f6fed", ACCENT_DARK="#2457c4",
    TEXT_PRIMARY="#1a1d23", TEXT_SECONDARY="#555b66",
    ROW_EVEN="#ffffff", ROW_ODD="#f7f9fc", ROW_SELECTED="#d6e4ff",
    HEADING_BG="#e8edf5", HEADING_ACTIVE="#d0d9e8",
    SECONDARY_ACTIVE="#eef3ff", TROUGH="#d5dbe7",
    DANGER="#d64545", SUCCESS="#2e8b57", WARNING="#c07c29",
)
DARK = dict(
    BG="#1e2128", CARD_BG="#282c34", CARD_BORDER="#3a3f4a",
    ACCENT="#5b9bff", ACCENT_DARK="#4a82d1",
    TEXT_PRIMARY="#e6e9ef", TEXT_SECONDARY="#b0b6c0",
    ROW_EVEN="#282c34", ROW_ODD="#2f343d", ROW_SELECTED="#3a5070",
    HEADING_BG="#353a45", HEADING_ACTIVE="#414855",
    SECONDARY_ACTIVE="#353a45", TROUGH="#3a3f4a",
    DANGER="#ff6b6b", SUCCESS="#63c88b", WARNING="#e0a44c",
)
FONT_FAMILY = "Microsoft YaHei UI"


def palette(dark: bool) -> dict:
    return dict(DARK if dark else LIGHT)


def _mix_hex(a: str, b: str, ratio: float) -> str:
    """Blend two #rrggbb colours; ratio is the share of ``b``."""
    a, b = a.lstrip("#"), b.lstrip("#")
    values = [round(int(a[i:i + 2], 16) * (1 - ratio)
                    + int(b[i:i + 2], 16) * ratio) for i in (0, 2, 4)]
    return "#" + "".join(f"{v:02x}" for v in values)


def qt_stylesheet(p: dict) -> str:
    """One stylesheet for the whole Qt window; swapping it is instant."""
    # Disabled accent is derived from the palette (v2 hard-coded the
    # light-theme #9db6f0, which looked wrong in dark mode).
    disabled_accent = _mix_hex(p["ACCENT"], p["CARD_BG"], 0.55)
    return f"""
    QMainWindow, QWidget {{ background: {p['BG']}; color: {p['TEXT_PRIMARY']};
        font-family: "{FONT_FAMILY}", "Segoe UI", sans-serif; font-size: 10pt; }}
    QFrame#card {{ background: {p['CARD_BG']}; border: 1px solid {p['CARD_BORDER']};
        border-radius: 6px; }}
    QLabel#title {{ font-size: 18pt; font-weight: bold; }}
    QLabel#subtitle {{ color: {p['TEXT_SECONDARY']}; font-size: 9pt; }}
    QLabel#cardTitle {{ color: {p['TEXT_SECONDARY']}; font-size: 9pt; }}
    QLabel#cardValue {{ font-size: 13pt; font-weight: bold; }}
    QPushButton#accent {{ background: {p['ACCENT']}; color: white; font-weight: bold;
        border: none; border-radius: 4px; padding: 8px 14px; }}
    QPushButton#accent:hover {{ background: {p['ACCENT_DARK']}; }}
    QPushButton#accent:disabled {{ background: {disabled_accent}; }}
    QTableWidget::indicator, QListWidget::indicator, QCheckBox::indicator {{
        width: 22px; height: 22px; }}
    QPushButton {{ background: {p['CARD_BG']}; color: {p['ACCENT']}; font-weight: bold;
        border: 1px solid {p['CARD_BORDER']}; border-radius: 4px; padding: 7px 10px; }}
    QPushButton:hover {{ background: {p['SECONDARY_ACTIVE']}; }}
    QTableWidget {{ background: {p['ROW_EVEN']}; alternate-background-color: {p['ROW_ODD']};
        gridline-color: {p['CARD_BORDER']}; selection-background-color: {p['ROW_SELECTED']};
        selection-color: {p['TEXT_PRIMARY']}; border: 1px solid {p['CARD_BORDER']}; }}
    QHeaderView::section {{ background: {p['HEADING_BG']}; color: {p['TEXT_PRIMARY']};
        font-weight: bold; padding: 6px; border: none; }}
    QProgressBar {{ background: {p['TROUGH']}; border: none; height: 8px; border-radius: 4px; }}
    QProgressBar::chunk {{ background: {p['ACCENT']}; border-radius: 4px; }}
    QLineEdit, QComboBox, QSpinBox {{ background: {p['CARD_BG']}; color: {p['TEXT_PRIMARY']};
        border: 1px solid {p['CARD_BORDER']}; border-radius: 4px; padding: 5px; }}
    QStatusBar {{ color: {p['TEXT_SECONDARY']}; }}
    QMenu {{ background: {p['CARD_BG']}; color: {p['TEXT_PRIMARY']};
        border: 1px solid {p['CARD_BORDER']}; }}
    QMenu::item:selected {{ background: {p['ROW_SELECTED']}; }}
    QToolTip {{ background: {p['CARD_BG']}; color: {p['TEXT_PRIMARY']};
        border: 1px solid {p['CARD_BORDER']}; }}
    """
