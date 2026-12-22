"""One log line per HTTP request, written when the response ends.

Uvicorn's access log prints at `http.response.start`, before a byte of body is sent, so a
"200 OK" there says nothing about whether the client received the reply. That gap hid the
cause of a fault in which clients occasionally started with no tools: the server logged
200 for `initialize`, and nothing showed whether the answer reached the client. This
middleware replaces that log (`serve` turns uvicorn's off) with a line written when the
response is finished or abandoned, carrying what is needed to follow one client through
one session:

    [req] 2026-12-08T22:25:58.123Z POST /mcp 200 sse rpc=initialize#0 sess=new:3fa2c1d9
          open=4 ip=203.0.113.7 ua="node" ms=812 bytes=5321 end=complete

- **start time and duration** (`ms`), so a slow or hung reply shows as one;
- **the JSON-RPC method** (`rpc=method#id`, with the tool name for `tools/call`), read
  from the body as the app consumes it, never ahead of it;
- **the session**: a short hash of the `mcp-session-id` (the id itself lets anyone who
  holds it talk on that session, so it is not logged), `new:` when this response created
  it, and `open`, the sessions this process has seen created and not deleted;
- **the client**: its address as Cloudflare or the proxy reports it, and its User-Agent;
- **the response**: status, `sse` or `json`, bytes of body sent, and how it ended —
  `complete`, `incomplete` (the last byte was never sent: usually the client left first, which is
  normal when it closes its GET event stream) or `error` (the app raised).

Requests to `HEALTH_PATH` are not logged: the container's probe calls it every 30 s.

Where the lines go: stdout by default. With LIS_MCP_LOG_DIR set (compose.yaml sets it),
they go to `requests.log` there instead, and the server's own error records to
`errors.log`, both rotated at midnight UTC and kept LIS_MCP_LOG_DAYS days (default 14),
which is what the privacy policy promises. Docker rotates its own logs only by size, so
the lines that carry client addresses must not reach stdout on a public host.
"""
from __future__ import annotations

import hashlib
import json
import logging
import logging.handlers
import os
import threading
import time
from datetime import datetime, timezone

HEALTH_PATH = "/health"
_BODY_CAP = 64 * 1024          # enough for any JSON-RPC envelope; tool arguments beyond
_UA_CAP = 80                   # it are not needed to name the method


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or ():
        if k == name:
            return v.decode("latin-1")
    return ""


def client_ip(scope) -> str:
    """The client's address: Cloudflare's header, then the first proxy hop, then the
    socket peer (the reverse proxy itself, when there is one)."""
    ip = _header(scope, b"cf-connecting-ip")
    if not ip:
        ip = _header(scope, b"x-forwarded-for").split(",")[0].strip()
    if not ip:
        ip = _header(scope, b"x-real-ip")
    if not ip and scope.get("client"):
        ip = scope["client"][0]
    return ip or "-"


def session_tag(session_id: str) -> str:
    """A stable 8-hex tag for a session id: enough to follow one session through the
    log, without writing down the id that grants access to it."""
    return hashlib.sha256(session_id.encode()).hexdigest()[:8] if session_id else ""


def describe_rpc(body: bytes) -> str:
    """`method#id` for a JSON-RPC request or notification (the tool name added for
    `tools/call`), comma-joined for a batch; '' when the body is not JSON-RPC."""
    if not body:
        return ""
    try:
        msg = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return "unparsed"
    parts = []
    for m in (msg if isinstance(msg, list) else [msg]):
        if not isinstance(m, dict):
            continue
        if "method" in m:
            s = str(m["method"])
            params = m.get("params")
            if s == "tools/call" and isinstance(params, dict) and params.get("name"):
                s += f":{params['name']}"
        elif "result" in m or "error" in m:
            s = "response"              # a client's reply to a server request
        else:
            continue
        if m.get("id") is not None:
            s += f"#{m['id']}"
        parts.append(s)
    return ",".join(parts)


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


DEFAULT_LOG_DAYS = 14
_ROLLOVER_CHECK_SECONDS = 3600


def log_days() -> int:
    """LIS_MCP_LOG_DAYS: how many days of log files to keep, default 14."""
    raw = os.environ.get("LIS_MCP_LOG_DAYS", "").strip()
    try:
        days = int(raw) if raw else DEFAULT_LOG_DAYS
    except ValueError:
        raise SystemExit(f"LIS_MCP_LOG_DAYS={raw!r} is not a whole number of days") from None
    if days < 1:
        raise SystemExit("LIS_MCP_LOG_DAYS must be at least 1")
    return days


def _rotating(path: str, days: int, fmt: str) -> logging.Handler:
    """A handler that starts a new file at midnight UTC and keeps today's plus
    `days - 1` earlier ones, so no line is older than `days` days when it is deleted."""
    handler = logging.handlers.TimedRotatingFileHandler(
        path, when="midnight", utc=True, backupCount=days - 1, encoding="utf-8")
    handler.setFormatter(logging.Formatter(fmt))
    return handler


def roll_if_due(handlers) -> None:
    """Rotate each handler whose midnight has passed, deleting files past their age."""
    for handler in handlers:
        handler.acquire()
        try:
            if handler.shouldRollover(None):
                handler.doRollover()
        except Exception:           # noqa: BLE001 - a failed check retries next hour
            pass
        finally:
            handler.release()


def _keep_rolling(handlers, interval=_ROLLOVER_CHECK_SECONDS) -> threading.Thread:
    """A file handler rotates only when a line is written, so on a day with no traffic
    the oldest file would outlive its date. Check every hour instead."""
    def loop():
        while True:
            time.sleep(interval)
            roll_if_due(handlers)
    thread = threading.Thread(target=loop, name="lis-mcp-log-rollover", daemon=True)
    thread.start()
    return thread


def file_logging(directory: str, days: int | None = None):
    """Send request lines to `<directory>/requests.log` and the package's error records
    to `<directory>/errors.log`, rotated daily and kept `days` days. Returns the function
    that writes one request line."""
    days = days or log_days()
    os.makedirs(directory, exist_ok=True)
    requests_handler = _rotating(os.path.join(directory, "requests.log"), days, "%(message)s")
    errors_handler = _rotating(os.path.join(directory, "errors.log"), days,
                               "%(asctime)s %(levelname)s %(name)s: %(message)s")
    errors_handler.setLevel(logging.WARNING)
    requests = logging.getLogger("lis_mcp.requests")
    requests.setLevel(logging.INFO)
    requests.propagate = False
    requests.addHandler(requests_handler)
    package = logging.getLogger("lis_mcp")
    package.addHandler(errors_handler)
    package.propagate = False           # an error can quote a request: keep it off stderr
    _keep_rolling([requests_handler, errors_handler])
    return requests.info


class RequestLogMiddleware:
    """Pure ASGI, so streamed (SSE) responses pass through unbuffered."""

    def __init__(self, app, log=None):
        self.app = app
        self.log = log or print
        self.open_sessions: set[str] = set()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == HEALTH_PATH:
            return await self.app(scope, receive, send)

        started = time.time()
        t0 = time.monotonic()
        body = bytearray()
        state = {"status": None, "type": "", "bytes": 0, "end": "incomplete",
                 "new_session": ""}

        async def receive_logged():
            msg = await receive()
            if msg["type"] == "http.request" and len(body) < _BODY_CAP:
                body.extend(msg.get("body", b"")[:_BODY_CAP - len(body)])
            return msg

        async def send_logged(msg):
            if msg["type"] == "http.response.start":
                state["status"] = msg["status"]
                for k, v in msg.get("headers") or ():
                    k = k.lower()
                    if k == b"content-type":
                        ct = v.decode("latin-1")
                        state["type"] = ("sse" if "event-stream" in ct
                                         else "json" if "json" in ct
                                         else ct.split(";")[0])
                    elif k == b"mcp-session-id":
                        state["new_session"] = v.decode("latin-1")
            elif msg["type"] == "http.response.body":
                state["bytes"] += len(msg.get("body", b""))
                if not msg.get("more_body", False):
                    state["end"] = "complete"
            await send(msg)

        try:
            await self.app(scope, receive_logged, send_logged)
        except BaseException:
            state["end"] = "error"
            raise
        finally:
            self._write(scope, started, t0, bytes(body), state)

    def _write(self, scope, started, t0, body, state):
        try:
            method = scope.get("method", "")
            sid = _header(scope, b"mcp-session-id")
            # Only a successful reply opens a session; a refused one is discarded.
            ok = state["status"] is not None and 200 <= state["status"] < 300
            new = state["new_session"] if ok and state["new_session"] != sid else ""
            if new:
                self.open_sessions.add(session_tag(new))
            if method == "DELETE" and sid and state["status"] == 200:
                self.open_sessions.discard(session_tag(sid))
            sess = (f"new:{session_tag(new)}" if new
                    else session_tag(sid) if sid else "-")
            when = datetime.fromtimestamp(started, timezone.utc)
            fields = [
                "[req]", when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z",
                method, scope.get("path", ""),
                str(state["status"] if state["status"] is not None else "-"),
                state["type"] or "-",
                f"rpc={describe_rpc(body) or '-'}",
                f"sess={sess}", f"open={len(self.open_sessions)}",
                f"ip={client_ip(scope)}",
                f"ua={_quote(_header(scope, b'user-agent')[:_UA_CAP])}",
                f"ms={(time.monotonic() - t0) * 1000:.0f}",
                f"bytes={state['bytes']}", f"end={state['end']}",
            ]
            self.log(" ".join(fields))
        except Exception:       # noqa: BLE001 - logging must never break a request
            pass
