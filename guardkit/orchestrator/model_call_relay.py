"""The factory's model, seen from the factory's side, during the whole-feature check.

WHY THIS EXISTS (12 December 2026)
----------------------------------
Build FEAT-0DC9 failed its whole-feature check twice because the model server
refused the product's call: a 400 reply saying "System message must be at the
beginning". The product turned that reply into its own sentence ("the local
model could not be reached"), so the check's output never held the server's
words, the repair's instructions never held them, and the repair changed an
error message instead of the call. The words existed only in the model
gateway's own records, which nothing in a build can read.

GuardKit is the one that tells the check where the model is
(``FACTORY_MODEL_URL``). So the check is pointed at a small pass-through on
this machine's loopback, which sends every call on to that address unchanged
and keeps, for each reply in the 400s or 500s (and for a call it could not
pass on at all), the status, the method and path, and the server's own
message. The whole-feature check's record, the repair's instructions and the
failure the owner reads then carry the server's words, whatever the product
printed.

WHAT IT IS AND IS NOT
---------------------
* It names no stack, product or error class. It knows one thing about the
  replies: the address is OpenAI-compatible (the promise ``FACTORY_MODEL_URL``
  already makes), so an error body's ``error.message`` is read when it is
  there, and otherwise the body itself is kept.
* It changes nothing the product sends or receives: the method, path, query,
  headers and body go on as they came, except that ``Host`` names the real
  address and the hop-by-hop headers are not copied (as any HTTP proxy does),
  and ``Accept-Encoding`` is not sent, so an error body is plain text. Every
  reply, a streamed one included, is passed back as it arrives.
* It never reads, keeps or prints a request body, and it keeps nothing of a
  reply that succeeded beyond counting it.
* A call it cannot pass on (the address does not answer) gets a 502 reply
  with an OpenAI-shaped error naming why, and is recorded as such.
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

#: How much of one error reply is kept. The server's reason is a sentence; this
#: bound only stops a very large error page from filling a record.
MESSAGE_LIMIT = 2000

#: How many different refusals (status, call and message) one attempt keeps.
#: The same refusal repeated is one entry with its count, so this bounds a
#: product that tries many different things, never the count.
DISTINCT_LIMIT = 20

#: Headers that belong to one connection, not to the call (RFC 9110 7.6.1),
#: plus ``Host`` (set for the real address) and ``Accept-Encoding`` (so an
#: error body comes back as text the record can carry).
_NOT_FORWARDED = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-connection",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
        "accept-encoding",
        "content-length",
        "expect",
    }
)

_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


def server_message(body: bytes) -> str:
    """The server's own words from an error reply's body.

    ``error.message`` when the body is the OpenAI-compatible error shape, the
    body's text otherwise; at most :data:`MESSAGE_LIMIT` characters, marked
    when cut. Never raises.
    """
    text = body.decode("utf-8", errors="replace").strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            text = error["message"].strip()
        elif isinstance(error, str):
            text = error.strip()
        elif isinstance(data.get("message"), str):
            text = data["message"].strip()
    if len(text) > MESSAGE_LIMIT:
        text = text[:MESSAGE_LIMIT] + " …[cut]"
    return text


class _Record:
    """What the relay saw, shared by its handler threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls = 0
        self.failed = 0
        self.refusals: List[Dict[str, Any]] = []
        self.not_kept = 0

    def count(self) -> None:
        with self._lock:
            self.calls += 1

    def failure(self, status: Optional[int], method: str, path: str, message: str) -> None:
        with self._lock:
            self.failed += 1
            for entry in self.refusals:
                if (
                    entry["status"] == status
                    and entry["method"] == method
                    and entry["path"] == path
                    and entry["message"] == message
                ):
                    entry["count"] += 1
                    return
            if len(self.refusals) >= DISTINCT_LIMIT:
                self.not_kept += 1
                return
            self.refusals.append(
                {
                    "status": status,
                    "method": method,
                    "path": path,
                    "message": message,
                    "count": 1,
                    "first_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            )

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "calls": self.calls,
                "failed": self.failed,
                "refusals": [dict(entry) for entry in self.refusals],
                "refusals_not_kept": self.not_kept,
            }


def _handler(upstream: Tuple[str, str, int], timeout: float, record: _Record):
    scheme, host, port = upstream
    host_header = host if port in (80, 443) else f"{host}:{port}"

    class Relay(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # noqa: D401 — keep stderr quiet
            return

        def _read_body(self) -> bytes:
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                parts = []
                while True:
                    size_line = self.rfile.readline()
                    size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
                    if size == 0:
                        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                            pass
                        break
                    parts.append(self.rfile.read(size))
                    self.rfile.readline()
                return b"".join(parts)
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _relay(self) -> None:
            record.count()
            method = self.command
            path = self.path
            shown_path = urlsplit(path).path or "/"
            self.close_connection = True
            try:
                body = self._read_body()
            except (OSError, ValueError):
                return
            headers = {
                name: value
                for name, value in self.headers.items()
                if name.lower() not in _NOT_FORWARDED
            }
            headers["Host"] = host_header
            if body or method in ("POST", "PUT", "PATCH"):
                headers["Content-Length"] = str(len(body))
            connection_class = (
                http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
            )
            conn = connection_class(host, port, timeout=timeout)
            try:
                conn.request(method, path, body=body or None, headers=headers)
                reply = conn.getresponse()
            except (OSError, http.client.HTTPException) as exc:
                conn.close()
                reason = (
                    "the factory's model address could not be reached: "
                    f"{type(exc).__name__}: {exc}"
                )
                record.failure(None, method, shown_path, reason)
                payload = json.dumps({"error": {"message": reason, "type": "relay_error"}}).encode()
                try:
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass
                return
            try:
                self._pass_back(reply, method, shown_path)
            finally:
                conn.close()

        def _pass_back(self, reply: http.client.HTTPResponse, method: str, shown_path: str) -> None:
            failed = reply.status >= 400
            kept = bytearray()
            length = reply.getheader("Content-Length")
            no_body = method == "HEAD" or reply.status in (204, 304) or reply.status < 200
            try:
                self.send_response(reply.status, reply.reason)
                for name, value in reply.getheaders():
                    if name.lower() in _NOT_FORWARDED:
                        continue
                    self.send_header(name, value)
                if length is not None:
                    self.send_header("Content-Length", length)
                elif not no_body:
                    self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                while not no_body:
                    chunk = reply.read1(65536) if hasattr(reply, "read1") else reply.read(65536)
                    if not chunk:
                        break
                    if failed and len(kept) < MESSAGE_LIMIT * 4:
                        kept.extend(chunk)
                    if length is not None:
                        self.wfile.write(chunk)
                    else:
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                if length is None and not no_body:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
            except OSError:
                # The product hung up first; what the server said is still kept.
                pass
            finally:
                if failed:
                    record.failure(reply.status, method, shown_path, server_message(bytes(kept)))

        do_GET = _relay
        do_POST = _relay
        do_PUT = _relay
        do_PATCH = _relay
        do_DELETE = _relay
        do_HEAD = _relay
        do_OPTIONS = _relay

    return Relay


class ModelCallRelay:
    """A pass-through on 127.0.0.1 to one model address, for one check run.

    ``url`` is the address to hand the check: the same path as the real one,
    on this machine's loopback. :meth:`stop` ends it and returns what it saw:
    ``calls``, ``failed``, ``refusals`` (each ``status`` (None when the
    address did not answer), ``method``, ``path``, ``message``, ``count``,
    ``first_at``) and ``refusals_not_kept``.
    """

    def __init__(self, upstream_url: str, *, timeout: float) -> None:
        parts = urlsplit(upstream_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("the model address is not an http or https address")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        self._record = _Record()
        self._server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            _handler((parts.scheme, parts.hostname, port), max(float(timeout), 1.0), self._record),
        )
        self._server.daemon_threads = True
        local_port = self._server.server_address[1]
        self.url = urlunsplit(("http", f"127.0.0.1:{local_port}", parts.path, parts.query, ""))
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="guardkit-model-call-relay", daemon=True
        )
        self._thread.start()

    def stop(self) -> Dict[str, Any]:
        try:
            self._server.shutdown()
            self._server.server_close()
        except OSError:
            pass
        return self._record.snapshot()


def start_model_call_relay(upstream_url: str, *, timeout: float) -> Optional[ModelCallRelay]:
    """A started relay, or ``None`` when one cannot be started here.

    ``None`` leaves the check pointed straight at the model, exactly as
    before; the reason is logged by its type only. Never raises.
    """
    try:
        return ModelCallRelay(upstream_url, timeout=timeout)
    except (OSError, ValueError, socket.error) as exc:
        logger.warning(
            "The whole-feature check's calls to the factory's model will not be "
            "recorded: the pass-through could not start (%s)",
            type(exc).__name__,
        )
        return None


def loopback_proxy_bypass(environ: Dict[str, str]) -> Dict[str, str]:
    """``NO_PROXY``/``no_proxy`` values that let a check reach the relay.

    Only when GuardKit's own environment names a proxy (which the check's
    environment copies) and its no-proxy list does not already name
    127.0.0.1; otherwise ``{}``, and nothing about the check changes.
    """
    if not any(environ.get(name) or environ.get(name.lower()) for name in _PROXY_NAMES):
        return {}
    current = environ.get("NO_PROXY") or environ.get("no_proxy") or ""
    entries = [entry.strip() for entry in current.split(",") if entry.strip()]
    if "127.0.0.1" in entries:
        return {}
    value = ",".join(entries + ["127.0.0.1"])
    return {"NO_PROXY": value, "no_proxy": value}


__all__ = [
    "DISTINCT_LIMIT",
    "MESSAGE_LIMIT",
    "ModelCallRelay",
    "loopback_proxy_bypass",
    "server_message",
    "start_model_call_relay",
]
