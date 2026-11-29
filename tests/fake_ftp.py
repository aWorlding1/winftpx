# -*- coding: utf-8 -*-
"""Shared in-memory FTP stand-in for core tests.

Models a tiny remote filesystem under REMOTE_ROOT: files are stored
by '/'-separated relative path, directories in a set. Supports MLSD
(generator, so partial-MLSD failures can be simulated), LIST, NLST,
STOR (chunked callbacks, like a real server), RETR with REST, RMD,
DELE, MKD, SIZE, and set_pasv() for the passive/active retry test.
"""
from __future__ import annotations

import ftplib
import posixpath
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from winftpx.config import REMOTE_ROOT
from winftpx.ftp_client import FTPConnection


def _clean(rel: str) -> str:
    rel = rel.replace("\\", "/").strip("/")
    if rel.startswith(REMOTE_ROOT.strip("/")):
        rel = rel[len(REMOTE_ROOT.strip("/")):].strip("/")
    return posixpath.normpath(rel) if rel not in ("", ".") else ""


class FakeFTP:
    def __init__(self):
        self.files = {}          # rel path -> bytes
        self.dirs = set()        # rel paths of directories
        self.cwd_rel = ""
        self.welcome = "Fake FTP"
        self.timeout = 10.0
        self.sock = None
        self.passive = True
        # Fault-injection switches used by tests.
        self.mlsd_fail = False
        self.mlsd_partial_after = None  # yield N entries, then raise
        self.list_fail = False
        self.stor_fail_when_pasv = False
        self.fail_retr_rest = False
        self.ignore_rest = False
        # v4: reject REST on STOR (server does not support resume),
        # and sleep this long per STOR chunk (slow-upload tests).
        self.stor_fail_rest = False
        self.stor_chunk_delay = 0.0

    # -- path helpers -----------------------------------------------------
    def _resolve(self, name: str) -> str:
        name = str(name).replace("\\", "/")
        if name.startswith("/"):
            return _clean(name)
        if self.cwd_rel:
            return _clean(f"{self.cwd_rel}/{name}")
        return _clean(name)

    def _children(self, rel: str):
        """Immediate (name, is_dir, size) children of directory rel."""
        out = {}
        prefix = f"{rel}/" if rel else ""
        for path, data in self.files.items():
            if path.startswith(prefix):
                rest = path[len(prefix):]
                if "/" not in rest:
                    out[rest] = (False, len(data))
        for d in self.dirs:
            if d.startswith(prefix):
                rest = d[len(prefix):]
                if rest and "/" not in rest:
                    out[rest] = (True, 0)
        return out

    # -- control commands ---------------------------------------------------
    def connect(self, *a, **k):
        return "220 ok"

    def login(self, *a, **k):
        return "230 ok"

    def sendcmd(self, cmd):
        return "215 UNIX Type: L8"

    def voidcmd(self, cmd):
        return "200 ok"

    def set_pasv(self, value):
        self.passive = bool(value)

    def cwd(self, path):
        rel = _clean(path)
        if rel and rel not in self.dirs:
            raise Exception(f"550 no such directory: {path}")
        self.cwd_rel = rel
        return "250 ok"

    def mkd(self, path):
        rel = _clean(path)
        if not rel:
            raise Exception("550 cannot create root")
        parent = posixpath.dirname(rel)
        if parent and parent not in self.dirs:
            raise Exception("550 parent does not exist")
        self.dirs.add(rel)
        return "257 ok"

    def mlsd(self, path=None):
        rel = _clean(path) if path else self.cwd_rel
        if self.mlsd_fail:
            raise Exception("500 MLSD not supported")
        count = 0
        for name, (is_dir, size) in sorted(self._children(rel).items()):
            if (self.mlsd_partial_after is not None
                    and count >= self.mlsd_partial_after):
                raise Exception("500 MLSD aborted mid-listing")
            count += 1
            yield name, {"type": "dir" if is_dir else "file",
                         "size": str(size), "modify": "20261129090000"}

    def retrlines(self, cmd, callback):
        if self.list_fail:
            raise Exception("500 LIST failed")
        for name, (is_dir, size) in sorted(self._children(self.cwd_rel).items()):
            perms = "drwxr-xr-x" if is_dir else "-rw-r--r--"
            callback(f"{perms} 1 u g {size} Jan 29 09:00 {name}")

    def nlst(self, path=None):
        rel = _clean(path) if path else self.cwd_rel
        prefix = f"{rel}/" if rel else ""
        return [prefix + name for name in sorted(self._children(rel))]

    def size(self, name):
        rel = self._resolve(name)
        if rel in self.files:
            return len(self.files[rel])
        raise Exception("550 not found")

    # -- data commands -------------------------------------------------------
    def storbinary(self, cmd, fp, blocksize=8192, callback=None, rest=None):
        if self.stor_fail_when_pasv and self.passive:
            raise ConnectionResetError("data connection failed (passive)")
        if rest and self.stor_fail_rest:
            raise ftplib.error_perm("550 REST not supported")
        name = cmd.split(None, 1)[1]
        rel = self._resolve(name)
        parent = posixpath.dirname(rel)
        if parent and parent not in self.dirs:
            raise Exception("550 directory does not exist")
        # v4: REST appends to the existing temp file (from ``rest``);
        # without rest the file is replaced, as before. Bytes are
        # persisted per chunk, like a real server accumulating the
        # temp file — so an aborted/ paused upload leaves a partial
        # temp behind (only chunks whose callback returned count).
        existing = self.files.get(rel, b"") if rest else b""
        base = existing[:rest] if rest else b""
        chunks = []
        while True:
            data = fp.read(blocksize)
            if not data:
                break
            chunks.append(data)
            if callback:
                callback(data)
            self.files[rel] = base + b"".join(chunks)
            if self.stor_chunk_delay:
                time.sleep(self.stor_chunk_delay)
        self.files[rel] = base + b"".join(chunks)
        return "226 ok"

    def retrbinary(self, cmd, callback, blocksize=8192, rest=None):
        name = cmd.split(None, 1)[1]
        rel = self._resolve(name)
        if rel not in self.files:
            raise Exception("550 not found")
        if rest and self.fail_retr_rest:
            raise ftplib.error_perm("550 REST not supported")
        data = self.files[rel]
        start = 0 if self.ignore_rest else (rest or 0)
        for i in range(start, len(data), blocksize):
            callback(data[i:i + blocksize])
        return "226 ok"

    def rename(self, src, dst):
        s, d = self._resolve(src), self._resolve(dst)
        if s not in self.files:
            raise Exception("550 source not found")
        self.files[d] = self.files.pop(s)
        return "250 ok"

    def delete(self, name):
        rel = self._resolve(name)
        if rel not in self.files:
            raise Exception("550 not found")
        del self.files[rel]
        return "250 ok"

    def rmd(self, name):
        rel = self._resolve(name)
        if rel not in self.dirs:
            raise Exception("550 no such directory")
        if any(p == rel or p.startswith(rel + "/") for p in self.files) or \
                any(d.startswith(rel + "/") for d in self.dirs):
            raise ftplib.error_perm("550 Directory not empty")
        self.dirs.discard(rel)
        return "250 ok"

    def quit(self):
        return "221 bye"

    def close(self):
        pass


def patch_connection(conn: FTPConnection, fake: FakeFTP) -> FTPConnection:
    """Point a real FTPConnection at the fake server (bypassing connect).

    The monkey-patch is restored in a finally block (audit: the old
    helper patched globally without try/finally).
    """
    orig_connect = FTPConnection.connect

    def fake_connect(self):
        self.ftp = fake
        self.server_banner = "Fake FTP"
        self.system_name = "215 UNIX"
        self._touch()
        return True

    FTPConnection.connect = fake_connect
    try:
        conn.connect()
    finally:
        FTPConnection.connect = orig_connect
    return conn
