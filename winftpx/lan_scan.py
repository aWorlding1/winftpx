# -*- coding: utf-8 -*-
"""LAN scan for FTP servers (v4).

Finds phones / PCs running an FTP server on the local network by
probing every host in a /24 prefix. A host only counts when it
answers with a real FTP greeting (a line starting with "220") —
a merely open TCP port is NOT enough, so e.g. a phone's other
services never show up as false positives.

Toolkit-independent: the UI runs this in a worker thread and gets
results through the ``on_found`` callback (called from worker
threads — the UI must only post it onward, never touch widgets in
it) plus the returned list. ``stop_event`` aborts the scan early.
"""
from __future__ import annotations

import socket
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

from .logging_setup import debug_log

DEFAULT_PREFIX = "192.168.101."
DEFAULT_PORTS = (2121, 21)


@dataclass
class FoundServer:
    host: str
    port: int
    banner: str = ""
    # Display name; defaults to "FTP <host>" when not given.
    name: str = ""

    def __post_init__(self):
        self.host = str(self.host)
        try:
            self.port = int(self.port)
        except (TypeError, ValueError):
            self.port = 0
        self.banner = str(self.banner or "")
        if not self.name:
            self.name = f"FTP {self.host}"


def _host_key(host: str):
    """Numeric sort key for an IPv4 address (so .9 sorts before .10)."""
    try:
        return tuple(int(part) for part in str(host).split("."))
    except ValueError:
        return (str(host),)


def _probe_host(host: str, ports, timeout: float,
                stop_event: "threading.Event | None") -> "FoundServer | None":
    """Try each port in order; return a FoundServer only on a "220"
    FTP greeting. Every socket is closed, success or failure.

    v5 audit §5: a silent port used to end the probe for that host
    (``return None``) without trying the next port — a host answering
    nothing on 2121 but serving FTP on 21 was missed. Every
    non-220 outcome now falls through to the next port.
    """
    for port in ports:
        if stop_event is not None and stop_event.is_set():
            return None
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect((host, port))
            try:
                raw = sock.recv(1024)
            except (socket.timeout, OSError):
                continue  # silent port: try the next one
            if not raw:
                continue  # connected but said nothing: try next port
            banner = raw.decode("utf-8", errors="replace").strip()
            # Multi-line greetings start with "220-" and single-line
            # ones with "220 "; both are FTP servers.
            if banner.startswith("220"):
                return FoundServer(host=host, port=int(port), banner=banner)
            continue  # answered, but not FTP: try the next port
        except (OSError, ValueError):
            continue
        finally:
            try:
                sock.close()
            except Exception:
                pass
    return None


def probe_ftp_port(host: str, port: int, timeout: float = 2.0) -> tuple:
    """v8 M7: probe ONE host:port for an FTP service (manual device
    add). Returns ``(True, banner)`` on a "220" greeting, else
    ``(False, reason)`` — reason is a short Chinese string the UI can
    show as-is ("端口未开放" / "连接超时" / "无响应" / "不是 FTP 服务…").
    The socket is always closed. Unlike _probe_host (which tries
    several ports for a scan), this checks exactly the port given, so
    the UI can tell the user which port answered."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        try:
            sock.connect((host, int(port)))
        except ConnectionRefusedError:
            return (False, "端口未开放")
        except socket.timeout:
            return (False, "连接超时")
        except (OSError, ValueError) as exc:
            return (False, f"无法连接（{exc}）")
        try:
            raw = sock.recv(1024)
        except (socket.timeout, OSError):
            return (False, "无响应")
        if not raw:
            return (False, "无响应")
        banner = raw.decode("utf-8", errors="replace").strip()
        if banner.startswith("220"):
            return (True, banner)
        return (False, f"不是 FTP 服务（{banner[:40]}）")
    finally:
        try:
            sock.close()
        except Exception:
            pass


def scan_lan_ftp(prefix: str = DEFAULT_PREFIX, ports=(2121, 21),
                 timeout: float = 0.5, max_workers: int = 64,
                 on_found=None, stop_event: "threading.Event | None" = None,
                 on_progress=None) \
        -> list:
    """Scan ``prefix`` + 1 .. 255 for FTP servers.

    ``ports`` are tried in order per host. ``on_found(server)`` is
    invoked as soon as each server is confirmed (from a worker
    thread — it must be thread-safe and must not touch UI state).
    ``on_progress(done, total)`` (v5 M4) is invoked after every host
    finishes probing, with ``total`` == 255 — the UI no longer has to
    estimate progress from elapsed time. Both callbacks run on worker
    threads; the UI must only post them onward.
    ``stop_event`` (threading.Event) aborts the scan early.
    Returns the confirmed servers sorted by host IP numeric order.
    """
    prefix = str(prefix or DEFAULT_PREFIX)
    if not prefix.endswith("."):
        prefix += "."
    ports = tuple(int(p) for p in (ports or DEFAULT_PORTS))
    timeout = max(0.05, float(timeout))
    max_workers = max(1, int(max_workers))
    found: list = []
    found_lock = threading.Lock()
    hosts = [f"{prefix}{i}" for i in range(1, 256)]
    total = len(hosts)
    done = 0
    done_lock = threading.Lock()

    def _report_progress():
        if on_progress is None:
            return
        with done_lock:
            current = done
        try:
            on_progress(current, total)
        except Exception as exc:
            debug_log(f"LAN 扫描 on_progress 回调异常: {exc!r}")

    def probe(host: str):
        nonlocal done
        if stop_event is not None and stop_event.is_set():
            return None
        server = _probe_host(host, ports, timeout, stop_event)
        with done_lock:
            done += 1
        _report_progress()
        if server is not None:
            with found_lock:
                found.append(server)
            if on_found is not None:
                try:
                    on_found(server)
                except Exception as exc:
                    debug_log(f"LAN 扫描 on_found 回调异常: {exc!r}")
        return server

    # Explicit executor (not a `with` block): on early abort we must
    # NOT wait for the queued probes — the `with` exit would
    # shutdown(wait=True) and defeat the abort.
    pool = ThreadPoolExecutor(max_workers=max_workers)
    try:
        futures = [pool.submit(probe, host) for host in hosts]
        for future in as_completed(futures):
            if stop_event is not None and stop_event.is_set():
                break
            try:
                future.result()
            except Exception as exc:
                debug_log(f"LAN 扫描探针异常: {exc!r}")
    finally:
        # Cancel queued probes; running ones finish on their own
        # (each is bounded by the socket timeout).
        pool.shutdown(wait=False, cancel_futures=True)
    found.sort(key=lambda s: _host_key(s.host))
    return found


def default_prefix_for_local_ip() -> str:
    """Return this machine's /24 prefix (e.g. "192.168.101.").

    Uses the address the OS would use for outbound traffic (a UDP
    connect that sends nothing), falling back to enumerating local
    IPv4 addresses, and finally to "192.168.101.".
    """
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
        finally:
            sock.close()
        if ip and not ip.startswith("127."):
            parts = ip.split(".")
            if len(parts) == 4:
                return ".".join(parts[:3]) + "."
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET, socket.SOCK_DGRAM):
            ip = info[4][0]
            if ip and not ip.startswith("127."):
                parts = ip.split(".")
                if len(parts) == 4:
                    return ".".join(parts[:3]) + "."
    except OSError:
        pass
    return DEFAULT_PREFIX
