"""Request-log tests: the `[req]` line must say what reached the server and how the reply
ended, and must never write down a session id itself.

The integration tests drive a small FastMCP server through Starlette's TestClient with the
same middleware, health route and settings `serve` installs (`mcp_server.http_options`).
"""
import asyncio
import json

import pytest

from legumista import request_log as R
from legumista import mcp_server as M

INIT = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "1"}}}
ACCEPT = {"Accept": "application/json, text/event-stream",
          "Content-Type": "application/json"}


# --- pieces ---------------------------------------------------------------------------
@pytest.mark.parametrize("body, expected", [
    (INIT, "initialize#0"),
    ({"jsonrpc": "2.0", "method": "notifications/initialized"}, "notifications/initialized"),
    ({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
      "params": {"name": "lis_gene", "arguments": {}}}, "tools/call:lis_gene#7"),
    ([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
      {"jsonrpc": "2.0", "id": 2, "method": "ping"}], "tools/list#1,ping#2"),
    ({"jsonrpc": "2.0", "id": 3, "result": {}}, "response#3"),
])
def test_rpc_methods_are_named(body, expected):
    assert R.describe_rpc(json.dumps(body).encode()) == expected


def test_a_non_json_body_is_marked_and_an_empty_one_is_blank():
    assert R.describe_rpc(b"{not json") == "unparsed"
    assert R.describe_rpc(b"") == ""


@pytest.mark.parametrize("headers, peer, expected", [
    ([(b"cf-connecting-ip", b"203.0.113.7"), (b"x-forwarded-for", b"198.51.100.1")],
     ("172.19.0.1", 1), "203.0.113.7"),
    ([(b"x-forwarded-for", b"198.51.100.1, 172.19.0.1")], ("172.19.0.1", 1), "198.51.100.1"),
    ([], ("172.19.0.1", 1), "172.19.0.1"),
    ([], None, "-"),
])
def test_client_ip_prefers_what_the_proxy_reports(headers, peer, expected):
    assert R.client_ip({"headers": headers, "client": peer}) == expected


def test_session_tags_are_stable_short_and_not_the_id():
    sid = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    tag = R.session_tag(sid)
    assert tag == R.session_tag(sid) and len(tag) == 8 and tag not in sid
    assert R.session_tag("") == ""


# --- how a response ends --------------------------------------------------------------
def _run(app, *, disconnect_first=False):
    lines = []
    mw = R.RequestLogMiddleware(app, log=lines.append)
    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": [],
             "client": ("127.0.0.1", 5)}
    sent = []

    async def receive():
        if disconnect_first:
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": b'{"jsonrpc":"2.0","id":1,"method":"ping"}'}

    async def send(msg):
        sent.append(msg)

    try:
        asyncio.run(mw(scope, receive, send))
    except RuntimeError:
        pass
    return lines


def test_a_finished_reply_logs_complete_with_its_size():
    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b"x" * 10, "more_body": True})
        await send({"type": "http.response.body", "body": b"y" * 5})

    [line] = _run(app)
    assert " POST /mcp 200 json rpc=ping#1 " in line
    assert "bytes=15" in line and line.endswith("end=complete")


def test_a_reply_left_unfinished_logs_incomplete():
    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")]})
        await send({"type": "http.response.body", "body": b"data: {}\n\n", "more_body": True})

    [line] = _run(app)
    assert " 200 sse " in line and line.endswith("end=incomplete")


def test_an_app_error_logs_error_and_still_raises():
    async def app(scope, receive, send):
        raise RuntimeError("boom")

    [line] = _run(app)
    assert " POST /mcp - - " in line and line.endswith("end=error")


def test_a_broken_logger_never_breaks_the_request():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    def bad_log(_line):
        raise OSError("disk full")

    mw = R.RequestLogMiddleware(app, log=bad_log)

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(_msg):
        pass

    asyncio.run(mw({"type": "http", "method": "GET", "path": "/x", "headers": []},
                   receive, send))


# --- through a real FastMCP app -------------------------------------------------------
@pytest.fixture
def served(monkeypatch):
    import fastmcp
    from fastmcp import FastMCP
    from starlette.testclient import TestClient

    monkeypatch.setattr(fastmcp.settings, "http_session_idle_timeout",
                        fastmcp.settings.http_session_idle_timeout)    # restored after
    monkeypatch.delenv("LEGUMISTA_SESSION_IDLE_TIMEOUT", raising=False)
    server = FastMCP("t")

    @server.tool
    def echo(text: str) -> str:
        return text

    lines = []
    kwargs = M.http_options(server, lines.append)
    assert kwargs["uvicorn_config"] == {"access_log": False}
    assert "dropped after 7 days" in lines[0]
    lines.clear()                       # drop the startup notice
    app = server.http_app(middleware=kwargs["middleware"])
    with TestClient(app) as client:
        client.app_under_test = app
        yield client, lines


def test_health_answers_ok_and_is_not_logged(served):
    client, lines = served
    res = client.get(R.HEALTH_PATH)
    assert res.status_code == 200 and res.json() == {"status": "ok"}
    assert lines == []


def test_a_session_is_followed_from_initialize_to_delete(served):
    client, lines = served
    res = client.post("/mcp", json=INIT,
                      headers={**ACCEPT, "User-Agent": "pi-test/1", "CF-Connecting-IP": "203.0.113.7"})
    assert res.status_code == 200
    sid = res.headers["mcp-session-id"]
    tag = R.session_tag(sid)
    h = {**ACCEPT, "mcp-session-id": sid, "mcp-protocol-version": "2025-06-18"}
    client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=h)
    client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=h)
    client.delete("/mcp", headers=h)

    init, notified, listed, deleted = lines
    assert "POST /mcp 200 " in init and "rpc=initialize#0" in init
    assert f"sess=new:{tag}" in init and "open=1" in init
    assert "ip=203.0.113.7" in init and 'ua="pi-test/1"' in init and "end=complete" in init
    assert "rpc=notifications/initialized" in notified and f"sess={tag}" in notified
    assert "rpc=tools/list#1" in listed and "end=complete" in listed
    assert "DELETE /mcp 200 " in deleted and "open=0" in deleted
    assert all(sid not in line for line in lines)



def _transports():
    import gc

    from mcp.server.streamable_http import StreamableHTTPServerTransport
    gc.collect()
    return sum(isinstance(o, StreamableHTTPServerTransport) for o in gc.get_objects())


def test_a_refused_request_leaves_no_session_behind(served):
    """mcp < 2.2 kept a session for every request without a session id, even one it
    refused; a health probe on GET /mcp left one behind every 30 s. fastmcp >= 4.2.7
    brings an SDK that discards them, and the log must not count them as opened."""
    client, lines = served
    before = _transports()
    for _ in range(5):
        assert client.get("/mcp").status_code >= 400
        assert client.get("/mcp", headers={"Accept": "text/event-stream"}).status_code >= 400
        assert client.delete("/mcp").status_code >= 400
    assert _transports() == before
    assert len(lines) == 15 and all("open=0" in line and "sess=-" in line for line in lines)


def test_initialize_opens_a_session_that_keeps_the_7_day_timeout(served):
    client, _ = served
    res = client.post("/mcp", json=INIT, headers=ACCEPT)
    assert res.status_code == 200 and res.headers.get("mcp-session-id")
    from fastmcp.server.http import StreamableHTTPASGIApp
    [manager] = [r.app.session_manager for r in client.app_under_test.routes
                 if isinstance(getattr(r, "app", None), StreamableHTTPASGIApp)]
    assert manager.session_idle_timeout == M.DEFAULT_SESSION_IDLE_TIMEOUT == 604800


@pytest.mark.parametrize("value, expected", [
    (None, 604800.0), ("", 604800.0), ("3600", 3600.0), ("none", None), ("0", None),
    ("OFF", None),
])
def test_the_idle_timeout_comes_from_the_environment(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("LEGUMISTA_SESSION_IDLE_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("LEGUMISTA_SESSION_IDLE_TIMEOUT", value)
    assert M.session_idle_timeout() == expected


@pytest.mark.parametrize("value", ["soon", "-5"])
def test_a_bad_idle_timeout_stops_the_server(monkeypatch, value):
    monkeypatch.setenv("LEGUMISTA_SESSION_IDLE_TIMEOUT", value)
    with pytest.raises(SystemExit):
        M.session_idle_timeout()
