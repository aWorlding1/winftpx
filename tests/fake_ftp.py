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
import threading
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
        # v5: auth + new fault-injection modes.
        self.require_auth = False
        self.auth_user = "user"
        self.auth_pass = "pass"
        # STOR silently ignores REST (truncates and writes from 0).
        self.ignore_rest_stor = False
        # SIZE always fails (server does not support it).
        self.size_unsupported = False
        # NLST fails (combined with mlsd_fail + list_fail = all three
        # listing routes down).
        self.nlst_fail = False
        # Raise ConnectionResetError on STOR: immediately (stor_raise)
        # or after writing all data (stor_raise_after_write — the
        # response was lost, the file may actually have landed).
        self.stor_raise = False
        self.stor_raise_after_write = False
        # Raise ConnectionResetError on the next N STOR / RETR calls,
        # then behave normally (transient-failure retry tests).
        self.stor_fail_times = 0
        self.retr_fail_times = 0
        # First RETR sends only the first half of the file, then
        # returns success (size-mismatch retry test).
        self.retr_short_first = False
        self._retr_calls = 0
        # Sleep this long in delete() (shutdown-waits-for-bg test).
        self.delete_delay = 0.0
        # Hooks: called with the resolved rel path before SIZE
        # (size_hook) and before rename (on_before_rename) — tests use
        # them to simulate another client acting mid-transfer.
        self.size_hook = None
        self.on_before_rename = None
        # Remote mtimes (epoch seconds), set by STOR / moved by
        # rename; files assigned directly have no entry, so MDTM
        # fails for them (like a server without MDTM for that file).
        self.mtimes = {}
        # v6 fault-injection modes.
        # MDTM always fails (server does not support it).
        self.mdtm_unsupported = False
        # MLSD omits the "modify" fact (no usable timestamp).
        self.mlsd_no_modify = False
        # The next data command (STOR or RETR) raises a disconnect,
        # then the server behaves normally again (disconnect-then-
        # reconnect: the engine must re-establish and continue).
        self.disconnect_next = False
        # RETR sends this many bytes, then raises a disconnect. When
        # retr_swap_on_fail[rel] is set, the remote file is replaced
        # with those (same-size) bytes at the same moment — another
        # client swapped the file mid-download.
        self.retr_fail_after_bytes = None
        self.retr_swap_on_fail = {}
        # The next N renames fail (commit-rename failure: the STOR
        # already landed, so a complete temp is left behind).
        self.rename_fail_times = 0
        # Command counts, keyed by verb ("FEAT", "SIZE", "MDTM",
        # "MLSD", "LIST", "NLST") — capability-probe tests assert a
        # command is only sent once.
        self.command_counts = {}
        # v7 fault-injection modes.
        # FEAT answers with this reply instead of 500 (a 211
        # partial-list reply, e.g. only UTF8, for the R2 probe test).
        self.feat_reply = None
        # STAT / SITE DF answer with this reply (free-space probe
        # test); None keeps the old "215 UNIX Type: L8" answer.
        self.df_reply = None
        # RETR / STOR send this many bytes, then stop making progress
        # until the connection is closed (watchdog abort), then fail
        # like a dropped connection. One-shot per FakeFTP: the retry
        # after the watchdog fires completes normally.
        self.stall_after_bytes = None
        self._stalled_once = False
        self._stall_release = threading.Event()
        # Sleep this long per RETR chunk (slow-download tests; the
        # STOR twin already exists as stor_chunk_delay).
        self.retr_chunk_delay = 0.0
        # v8 fault-injection modes.
        # MDTM answers with the mtime as LOCAL wall clock instead of
        # UTC (many phone FTP servers do this — the P1-3/P2-1 root
        # cause). MLSD "modify" stays UTC: the code paths that read
        # it only use it for an equality check (any candidate within
        # tolerance), never for ordering.
        self.mdtm_local_time = False
        # The next FULL listing attempt fails on every route (MLSD,
        # then LIST, then NLST) and the flag is consumed by that
        # attempt; the following listing succeeds. M9's "retry the
        # list load once" path. (Consumed in nlst, the last-resort
        # route — a direct mlsd-only caller would see it stay set.)
        self.list_fail_once = False

    def _stall_forever(self):
        """v7 M1: stop making progress until the connection is closed
        (the engine watchdog aborts it via request_abort -> close),
        then fail like a dropped connection — so the watchdog +
        auto-retry path can be tested end to end."""
        while not self._stall_release.wait(0.05):
            pass
        raise ConnectionResetError("connection stalled (injected)")

    def _count(self, verb: str) -> None:
        self.command_counts[verb] = self.command_counts.get(verb, 0) + 1

    def set_mtime(self, rel: str, epoch: float) -> None:
        """Set a remote file's mtime (as MDTM / MLSD will report it)."""
        self.mtimes[_clean(rel)] = float(epoch)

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

    def login(self, user="anonymous", password="anonymous@example.com"):
        # v5 M1: optional auth. Anonymous always passes unless the
        # server requires auth; wrong credentials are refused.
        if self.require_auth and (user != self.auth_user
                                  or password != self.auth_pass):
            raise ftplib.error_perm("530 Login incorrect.")
        return "230 ok"

    def sendcmd(self, cmd):
        self._count(str(cmd).split(None, 1)[0].upper())
        if str(cmd).upper().startswith("FEAT"):
            # v7: a configured FEAT reply (211 partial list) lets the
            # capability-probe test cover the 211 path; by default
            # most phone FTP servers do not implement FEAT.
            if self.feat_reply is not None:
                return self.feat_reply
            raise Exception("500 FEAT not understood")
        # v7: STAT / SITE DF success mode (free-space probe test).
        upper = str(cmd).upper()
        if ((upper.startswith("SITE DF") or upper == "STAT")
                and self.df_reply is not None):
            return self.df_reply
        # v5 C5: MDTM answers from the recorded mtimes (UTC); anything
        # else keeps the old fixed reply.
        if str(cmd).upper().startswith("MDTM "):
            if self.mdtm_unsupported:
                raise Exception("502 MDTM not implemented")
            # v7 R3: MDTM resolves relative to the CURRENT cwd, like
            # a real server (the old _clean ignored cwd, so the
            # subdir-mtime tests could never fail).
            rel = self._resolve(str(cmd).split(None, 1)[1])
            if rel in self.mtimes:
                import datetime
                if self.mdtm_local_time:
                    stamp = datetime.datetime.fromtimestamp(
                        self.mtimes[rel]).strftime("%Y%m%d%H%M%S")
                else:
                    stamp = datetime.datetime.fromtimestamp(
                        self.mtimes[rel], datetime.timezone.utc).strftime(
                            "%Y%m%d%H%M%S")
                return f"213 {stamp}"
            if rel not in self.files:
                raise Exception("550 not found")
            raise Exception("550 MDTM not available")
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
        # Count at entry: a failed MLSD was still SENT (the probe
        # counts attempts, not successes).
        self._count("MLSD")
        rel = _clean(path) if path else self.cwd_rel
        if self.mlsd_fail or self.list_fail_once:
            raise Exception("500 MLSD not supported")
        count = 0
        for name, (is_dir, size) in sorted(self._children(rel).items()):
            if (self.mlsd_partial_after is not None
                    and count >= self.mlsd_partial_after):
                raise Exception("500 MLSD aborted mid-listing")
            count += 1
            facts = {"type": "dir" if is_dir else "file",
                     "size": str(size)}
            if not self.mlsd_no_modify:
                # v6: report the recorded mtime when one exists, so
                # tests can move a file's timestamp.
                full = f"{rel}/{name}" if rel else name
                if full in self.mtimes:
                    import datetime
                    facts["modify"] = datetime.datetime.fromtimestamp(
                        self.mtimes[full],
                        datetime.timezone.utc).strftime("%Y%m%d%H%M%S")
                else:
                    facts["modify"] = "20261129090000"
            yield name, facts

    def retrlines(self, cmd, callback):
        self._count("LIST")
        if self.list_fail or self.list_fail_once:
            raise Exception("500 LIST failed")
        for name, (is_dir, size) in sorted(self._children(self.cwd_rel).items()):
            perms = "drwxr-xr-x" if is_dir else "-rw-r--r--"
            callback(f"{perms} 1 u g {size} Jan 29 09:00 {name}")

    def nlst(self, path=None):
        self._count("NLST")
        if self.nlst_fail:
            raise Exception("500 NLST failed")
        if self.list_fail_once:
            # Consumed by the first full listing attempt (see the
            # flag's comment): this attempt fails, the next succeeds.
            self.list_fail_once = False
            raise Exception("500 NLST failed")
        rel = _clean(path) if path else self.cwd_rel
        prefix = f"{rel}/" if rel else ""
        return [prefix + name for name in sorted(self._children(rel))]

    def size(self, name):
        self._count("SIZE")
        rel = self._resolve(name)
        if self.size_hook is not None:
            self.size_hook(rel)
        if self.size_unsupported:
            raise Exception("502 SIZE not implemented")
        if rel in self.files:
            return len(self.files[rel])
        raise Exception("550 not found")

    # -- data commands -------------------------------------------------------
    def storbinary(self, cmd, fp, blocksize=8192, callback=None, rest=None):
        if self.disconnect_next:
            self.disconnect_next = False
            raise ConnectionResetError("connection dropped (injected)")
        if self.stor_fail_when_pasv and self.passive:
            raise ConnectionResetError("data connection failed (passive)")
        if self.stor_fail_times > 0:
            self.stor_fail_times -= 1
            raise ConnectionResetError("transient STOR failure")
        if self.stor_raise:
            raise ConnectionResetError("connection lost during STOR")
        if rest and self.ignore_rest_stor:
            # v5 C2: the server accepts REST but silently ignores it —
            # the STOR truncates and writes from 0.
            rest = None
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
        sent = 0
        while True:
            data = fp.read(blocksize)
            if not data:
                break
            chunks.append(data)
            if callback:
                callback(data)
            sent += len(data)
            self.files[rel] = base + b"".join(chunks)
            if (self.stall_after_bytes is not None
                    and not self._stalled_once
                    and sent >= self.stall_after_bytes):
                # v7 M1: stop here; the watchdog must interrupt us.
                self._stalled_once = True
                self._stall_forever()
            if self.stor_chunk_delay:
                time.sleep(self.stor_chunk_delay)
        self.files[rel] = base + b"".join(chunks)
        self.mtimes[rel] = time.time()
        if self.stor_raise_after_write:
            raise ConnectionResetError("connection lost after STOR")
        return "226 ok"

    def retrbinary(self, cmd, callback, blocksize=8192, rest=None):
        name = cmd.split(None, 1)[1]
        rel = self._resolve(name)
        if rel not in self.files:
            raise Exception("550 not found")
        if self.disconnect_next:
            self.disconnect_next = False
            raise ConnectionResetError("connection dropped (injected)")
        if rest and self.fail_retr_rest:
            raise ftplib.error_perm("550 REST not supported")
        if self.retr_fail_times > 0:
            self.retr_fail_times -= 1
            raise ConnectionResetError("transient RETR failure")
        data = self.files[rel]
        start = 0 if self.ignore_rest else (rest or 0)
        self._retr_calls += 1
        if self.retr_short_first and self._retr_calls == 1:
            # Send only the first half, then report success: the
            # download's size check must catch this (v5 §2.9).
            data = data[:len(data) // 2]
        sent = 0
        for i in range(start, len(data), blocksize):
            chunk = data[i:i + blocksize]
            callback(chunk)
            sent += len(chunk)
            if (self.retr_fail_after_bytes is not None
                    and sent >= self.retr_fail_after_bytes):
                # v6: fail mid-download; another client may have
                # swapped the remote file at the same moment.
                if rel in self.retr_swap_on_fail:
                    self.files[rel] = self.retr_swap_on_fail[rel]
                    self.mtimes[rel] = time.time()
                raise ConnectionResetError("connection lost mid-RETR")
            if (self.stall_after_bytes is not None
                    and not self._stalled_once
                    and sent >= self.stall_after_bytes):
                # v7 M1: stop here; the watchdog must interrupt us.
                self._stalled_once = True
                self._stall_forever()
            if self.retr_chunk_delay:
                time.sleep(self.retr_chunk_delay)
        return "226 ok"

    def rename(self, src, dst):
        if self.rename_fail_times > 0:
            self.rename_fail_times -= 1
            raise Exception("550 rename failed (injected)")
        if self.on_before_rename is not None:
            self.on_before_rename(src, dst)
        s, d = self._resolve(src), self._resolve(dst)
        if s not in self.files:
            raise Exception("550 source not found")
        self.files[d] = self.files.pop(s)
        if s in self.mtimes:
            self.mtimes[d] = self.mtimes.pop(s)
        return "250 ok"

    def delete(self, name):
        if self.delete_delay:
            time.sleep(self.delete_delay)
        rel = self._resolve(name)
        if rel not in self.files:
            raise Exception("550 not found")
        del self.files[rel]
        self.mtimes.pop(rel, None)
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
        # v7 M1: closing the connection releases a stalled transfer
        # (the engine watchdog aborts via request_abort -> close).
        self._stall_release.set()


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
