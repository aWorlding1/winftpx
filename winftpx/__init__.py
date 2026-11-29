"""WinFTPx — Windows <-> Android FTP transfer tool.

Split from the original single-file script (winftpx_8_kc4g.py, 3256 lines)
into a real project:

    winftpx/
        logging_setup.py   logging to console + rotating file
        utils.py           formatting, error text, path helpers
        models.py          dataclasses + transfer exceptions
        config.py          devices.json, runtime / interaction settings
        history.py         transfer history, debounced atomic save
        ftp_client.py      FTPConnection / FTPConnectionManager
        transfer.py        toolkit-agnostic transfer engine (threads)
        theme.py           light/dark palettes (Qt + Tk share the values)
        qt_app/            PySide6 frontend (preferred)
        tk_app/            Tk fallback (used only if PySide6 is missing)

The core (everything except qt_app/ and tk_app/) knows nothing about
any UI toolkit, so both frontends share the same transfer logic and
the same bug fixes.
"""

__version__ = "2.0.0"
__all__ = ["__version__"]
