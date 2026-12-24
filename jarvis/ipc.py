"""Private local IPC: newline-delimited JSON over a Unix socket.

Security properties
-------------------
* socket lives in $XDG_RUNTIME_DIR/jarvis-rk-800 (0700)
* socket file mode 0600
* peer credentials checked (same UID only)
* no TCP listener anywhere
* 1 MiB message cap, 64 client cap
"""
from __future__ import annotations

import json
import os
import socket
import struct
import threading
import time
from typing import Any, Callable

MAX_LINE = 1 << 20
MAX_CLIENTS = 64

SO_PEERCRED = 17  # linux


class ProtocolError(Exception):
    pass


def _encode(msg: dict) -> bytes:
    return (json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def _readline(sock: socket.socket, buf: bytearray) -> bytes | None:
    """Read one newline-terminated message, keeping leftovers in buf."""
    while True:
        nl = buf.find(b"\n")
        if nl >= 0:
            line = bytes(buf[:nl])
            del buf[: nl + 1]
            return line
        chunk = sock.recv(65536)
        if not chunk:
            return None
        buf.extend(chunk)
        if len(buf) > MAX_LINE:
            raise ProtocolError("message too large")


class Server:
    """Accept loop + broadcast. Thread-safe."""

    def __init__(self, path: str, on_message: Callable[[dict, "Client"], None] | None = None):
        self.path = path
        self.on_message = on_message
        self._clients: set[Client] = set()
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    # ------------------------------------------------------------------
    def start(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.path)
        os.chmod(self.path, 0o600)
        s.listen(16)
        s.settimeout(0.5)
        self._sock = s
        self._thread = threading.Thread(target=self._accept_loop, name="ipc-accept", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
        with self._lock:
            clients = list(self._clients)
        for c in clients:
            c.close()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    # ------------------------------------------------------------------
    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                if not self._same_uid(conn):
                    conn.close()
                    continue
            except Exception:
                conn.close()
                continue
            with self._lock:
                if len(self._clients) >= MAX_CLIENTS:
                    conn.close()
                    continue
            client = Client(conn, self)
            with self._lock:
                self._clients.add(client)
            client.start()

    @staticmethod
    def _same_uid(conn: socket.socket) -> bool:
        try:
            creds = conn.getsockopt(socket.SOL_SOCKET, SO_PEERCRED, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", creds)
            return uid == os.getuid()
        except OSError:
            return False

    # ------------------------------------------------------------------
    def broadcast(self, msg: dict) -> None:
        data = _encode(msg)
        with self._lock:
            clients = list(self._clients)
        dead = []
        for c in clients:
            if not c.send_raw(data):
                dead.append(c)
        if dead:
            with self._lock:
                for c in dead:
                    self._clients.discard(c)

    def _drop(self, client: "Client") -> None:
        with self._lock:
            self._clients.discard(client)

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)


class Client:
    """One connected peer."""

    def __init__(self, conn: socket.socket, server: Server):
        self.conn = conn
        self.server = server
        self._send_lock = threading.Lock()
        self._buf = bytearray()
        self._closed = False

    def start(self) -> None:
        threading.Thread(target=self._read_loop, name="ipc-client", daemon=True).start()

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                line = _readline(self.conn, self._buf)
                if line is None:
                    break
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    self.send({"type": "error", "error": "bad json"})
                    continue
                if not isinstance(msg, dict):
                    continue
                if self.server.on_message:
                    try:
                        self.server.on_message(msg, self)
                    except Exception as exc:  # a handler bug must not kill the peer
                        self.send({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
        except (ProtocolError, OSError):
            pass
        finally:
            self.close()

    def send(self, msg: dict) -> bool:
        return self.send_raw(_encode(msg))

    def send_raw(self, data: bytes) -> bool:
        if self._closed:
            return False
        try:
            with self._send_lock:
                self.conn.sendall(data)
            return True
        except OSError:
            self.close()
            return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.conn.close()
        except OSError:
            pass
        self.server._drop(self)


class ClientConn:
    """Blocking client used by the UI and CLI, with optional push callback."""

    def __init__(self, path: str, on_push: Callable[[dict], None] | None = None):
        self.path = path
        self.on_push = on_push
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self._stop = threading.Event()

    def connect(self, timeout: float = 3.0) -> bool:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect(self.path)
            s.settimeout(None)
            self._sock = s
            if self.on_push:
                threading.Thread(target=self._read_loop, name="ipc-push", daemon=True).start()
            return True
        except OSError:
            self._sock = None
            return False

    def _read_loop(self) -> None:
        assert self._sock is not None
        try:
            while not self._stop.is_set():
                line = _readline(self._sock, self._buf)
                if line is None:
                    break
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if self.on_push and isinstance(msg, dict):
                    self.on_push(msg)
        except (ProtocolError, OSError):
            pass

    def send(self, msg: dict) -> bool:
        if not self._sock:
            return False
        try:
            with self._send_lock:
                self._sock.sendall(_encode(msg))
            return True
        except OSError:
            return False

    def request(self, msg: dict, timeout: float = 5.0) -> dict | None:
        """One-shot request/response (skips unsolicited 10Hz state broadcasts)."""
        if not self._sock:
            return None
        old = self._sock.gettimeout()
        skip_types = {"state", "wake", "barge_in", "interject", "relay", "transcript"}
        deadline = time.monotonic() + timeout
        try:
            with self._send_lock:
                self._sock.sendall(_encode(msg))
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                self._sock.settimeout(rem)
                line = _readline(self._sock, self._buf)
                if line is None:
                    return None
                if not line.strip():
                    continue
                parsed = json.loads(line)
                if isinstance(parsed, dict) and parsed.get("type") in skip_types:
                    continue
                return parsed
        except (OSError, json.JSONDecodeError):
            return None
        finally:
            if self._sock:
                try:
                    self._sock.settimeout(old)
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def ping(path: str, timeout: float = 1.0) -> bool:
    c = ClientConn(path)
    if not c.connect(timeout):
        return False
    try:
        r = c.request({"cmd": "ping"}, timeout=timeout)
        return bool(r and r.get("ok"))
    finally:
        c.close()
