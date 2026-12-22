"""The web pages beside MCP (/privacy-policy, /terms-of-service), the routing of
`/`, and the request log's daily files."""
import logging
import time

import pytest

from lis_mcp import mcp_server as M
from lis_mcp import pages as P
from lis_mcp import request_log as R

INIT = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "0"}}}
ACCEPT = {"Accept": "application/json, text/event-stream"}


# --- pages ----------------------------------------------------------------------------
def test_a_page_still_marked_draft_is_not_published():
    """Deploying the code must not publish legal text that has not been approved."""
    for path in ("/privacy-policy", "/terms-of-service"):
        if P.DRAFT_MARK in (P.PAGES_DIR / P.PAGES[path]).read_text():
            status, html = P.render(path)
            assert status == 404 and "Not published yet" in html


def test_an_approved_page_is_served(tmp_path, monkeypatch):
    (tmp_path / "privacy-policy.md").write_text(
        "# Privacy policy\n\nSee the [terms](terms-of-service.md). <script>x</script>\n")
    monkeypatch.setattr(P, "PAGES_DIR", tmp_path)
    status, html = P.render("/privacy-policy")
    assert status == 200
    assert "<title>Privacy policy | Legume Information System MCP Server</title>" in html
    assert 'href="/terms-of-service"' in html
    assert f'href="{P.HOME}"' in html
    assert "<script>" not in html               # raw HTML in the Markdown is escaped


def test_an_unknown_page_is_not_found():
    assert P.render("/nope")[0] == 404


@pytest.mark.parametrize("method, headers, browser", [
    ("GET", {"accept": "text/html"}, True),
    ("HEAD", {}, True),
    ("GET", {"accept": "text/event-stream"}, False),            # MCP's server stream
    ("GET", {"accept": "*/*", "mcp-session-id": "abc"}, False),
    ("POST", {"accept": "text/html"}, False),                   # MCP requests are POSTs
    ("DELETE", {}, False),
])
def test_what_counts_as_a_browser(method, headers, browser):
    scope = {"method": method,
             "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
    assert P.is_browser(scope) is browser


# --- through a real FastMCP app -------------------------------------------------------
@pytest.fixture
def served(monkeypatch):
    import fastmcp
    from fastmcp import FastMCP
    from starlette.testclient import TestClient

    monkeypatch.setattr(fastmcp.settings, "http_session_idle_timeout",
                        fastmcp.settings.http_session_idle_timeout)
    monkeypatch.delenv("LIS_MCP_LOG_DIR", raising=False)
    server = FastMCP("t")
    lines = []
    kwargs = M.http_options(server, lines.append)
    lines.clear()
    app = server.http_app(middleware=kwargs["middleware"])
    with TestClient(app, follow_redirects=False) as client:
        yield client, lines


def test_a_browser_at_the_root_is_sent_to_the_repository(served):
    client, lines = served
    res = client.get("/", headers={"Accept": "text/html"})
    assert res.status_code == 302
    assert res.headers["location"] == "https://github.com/legumeinfo/lis-mcp"
    assert " GET / 302 " in lines[0]


def test_the_approved_policies_are_published(served):
    client, _ = served
    for path in P.PAGES:
        res = client.get(path)
        assert res.status_code == 200, path
        assert "text/html" in res.headers["content-type"]
    assert client.get("/about").status_code == 404


def test_mcp_is_served_at_the_root_and_at_its_own_path(served):
    client, lines = served
    for path in ("/", "/mcp"):
        res = client.post(path, json=INIT, headers=ACCEPT)
        assert res.status_code == 200, path
        assert res.headers.get("mcp-session-id")
    assert " POST / 200 " in lines[0]           # the log keeps the path the client used


# --- daily log files ------------------------------------------------------------------
@pytest.fixture
def log_files(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "_keep_rolling", lambda handlers: None)
    package, requests = logging.getLogger("lis_mcp"), logging.getLogger("lis_mcp.requests")
    saved = [(lg, list(lg.handlers), lg.propagate, lg.level) for lg in (package, requests)]
    yield tmp_path
    for lg, handlers, propagate, level in saved:
        for h in lg.handlers:
            if h not in handlers:
                h.close()
        lg.handlers[:] = handlers
        lg.propagate, lg.level = propagate, level


def test_request_lines_and_errors_go_to_daily_files(log_files):
    write = R.file_logging(str(log_files), days=14)
    write("[req] one line")
    logging.getLogger("lis_mcp.tools_mine").error("a fault")
    assert (log_files / "requests.log").read_text() == "[req] one line\n"
    assert "ERROR lis_mcp.tools_mine: a fault" in (log_files / "errors.log").read_text()
    handler = logging.getLogger("lis_mcp.requests").handlers[-1]
    assert handler.when == "MIDNIGHT" and handler.utc and handler.backupCount == 13


def test_old_files_are_removed_even_on_a_day_without_requests(log_files):
    """Rotation normally happens only when a line is written; the hourly check does it
    regardless, so a quiet day cannot keep a file past its age."""
    for day in ("2026-11-01", "2026-11-02", "2026-11-03"):     # files from weeks ago
        (log_files / f"requests.log.{day}").write_text("[req] old\n")
    R.file_logging(str(log_files), days=2)
    handler = logging.getLogger("lis_mcp.requests").handlers[-1]
    handler.rolloverAt = int(time.time()) - 1                  # midnight has passed
    R.roll_if_due([handler])                                   # no line written
    kept = sorted(p.name for p in log_files.iterdir() if p.name.startswith("requests"))
    assert len(kept) == 2, kept               # today's file plus days - 1 earlier one
    assert "requests.log" in kept and not any("2026-11" in name for name in kept)


def test_log_days_must_be_a_positive_whole_number(monkeypatch):
    monkeypatch.setenv("LIS_MCP_LOG_DAYS", "0")
    with pytest.raises(SystemExit):
        R.log_days()
    monkeypatch.setenv("LIS_MCP_LOG_DAYS", "7")
    assert R.log_days() == 7


def test_the_plugin_manifests_link_the_served_policies():
    """The listings' policy URLs must be pages this server serves at its public address."""
    import json
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1] / "plugins" / "lis"
    openai = json.loads((root / "plugin.json").read_text())["extensions"]["com.openai"]["interface"]
    claude = json.loads((root / ".claude-plugin" / "plugin.json").read_text())
    base = "https://mcp.legumeinfo.org"
    assert openai["privacyPolicyURL"] == claude["privacyPolicyUrl"] == base + "/privacy-policy"
    assert openai["termsOfServiceURL"] == base + "/terms-of-service"
    assert {"/privacy-policy", "/terms-of-service"} == set(P.PAGES)
