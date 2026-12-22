"""The few web pages the HTTP server serves beside MCP, and the routing of `/`.

The directory listings need public pages for the privacy policy and terms of service, and
a browser that opens the server's address should land somewhere readable. So, over HTTP:

    GET /privacy-policy, /terms-of-service   the Markdown files in pages/, as HTML
    /                                        MCP, served in place; a browser is redirected
                                             to the project on GitHub (HOME)

`/` is the address every listing and client config gives (`https://mcp.legumeinfo.org`).
An MCP request there is rewritten to the MCP endpoint rather than redirected: clients do
not reliably repeat a POST after a redirect. What counts as a browser is a GET or HEAD
that neither asks for an event stream nor names an MCP session; MCP's own GET (the
server-to-client stream) always asks for `text/event-stream`.

A page whose Markdown still carries the "**DRAFT" approval banner is not served: deploying
the code must not publish legal text nobody has approved. Remove the banner to publish it.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import config

PAGES_DIR = Path(config.PKG_DIR) / "pages"
PAGES = {"/privacy-policy": "privacy-policy.md", "/terms-of-service": "terms-of-service.md"}
HOME = "https://github.com/legumeinfo/lis-mcp"
DRAFT_MARK = "**DRAFT"
SITE = "Legume Information System MCP Server"

_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ max-width: 44rem; margin: 2rem auto; padding: 0 1rem; color: #222;
       font: 16px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; }}
a {{ color: #2a6f3f; }}
code {{ background: #f3f3f3; padding: 0 .2em; }}
nav {{ margin-bottom: 2rem; font-size: .95rem; }}
nav a {{ margin-right: 1.2rem; }}
</style>
</head>
<body>
<nav><a href="{home}">LIS MCP server</a><a href="/privacy-policy">Privacy policy</a><a href="/terms-of-service">Terms of service</a></nav>
<main>
{body}
</main>
</body>
</html>
"""

# Links between the pages are written as Markdown files, so they also work on GitHub.
_PAGE_LINK = re.compile(r"\]\((" + "|".join(re.escape(f[:-3]) for f in PAGES.values())
                        + r")\.md\)")


def render(path: str) -> tuple[int, str]:
    """(status, HTML) for one page path: 200, or 404 for an unknown or unpublished page."""
    name = PAGES.get(path)
    text = (PAGES_DIR / name).read_text(encoding="utf-8") if name else ""
    if not text or DRAFT_MARK in text:
        body = ("<h1>Not found</h1>" if not name else
                "<h1>Not published yet</h1><p>This page is awaiting approval.</p>")
        return 404, _TEMPLATE.format(title=SITE, body=body, home=HOME)
    from markdown_it import MarkdownIt
    text = _PAGE_LINK.sub(lambda m: f"](/{m.group(1)})", text)
    heading = next((line[2:].strip() for line in text.splitlines()
                    if line.startswith("# ")), SITE)
    title = heading if heading == SITE else f"{heading} | {SITE}"
    html = MarkdownIt("commonmark", {"html": False}).enable("table").render(text)
    return 200, _TEMPLATE.format(title=title.replace("<", "&lt;"), body=html, home=HOME)


def register(server) -> None:
    """Add the page routes to a FastMCP server's HTTP app."""
    from starlette.responses import HTMLResponse

    async def page(request):                    # noqa: ANN001 - starlette Request
        status, html = render(request.url.path)
        return HTMLResponse(html, status_code=status,
                            headers={"Cache-Control": "public, max-age=300"})

    for path in PAGES:
        server.custom_route(path, methods=["GET", "HEAD"])(page)


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or ():
        if k == name:
            return v.decode("latin-1")
    return ""


def is_browser(scope) -> bool:
    """A page request rather than MCP: GET or HEAD, no event stream asked for, no
    MCP session named."""
    return (scope.get("method") in ("GET", "HEAD")
            and "text/event-stream" not in _header(scope, b"accept")
            and not _header(scope, b"mcp-session-id"))


class RootRouter:
    """Pure ASGI: `/` is MCP for MCP clients and a redirect to HOME for browsers."""

    def __init__(self, app, mcp_path: str = "/mcp", page: str = HOME):
        self.app, self.mcp_path, self.page = app, mcp_path, page

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/":
            if is_browser(scope):
                await send({"type": "http.response.start", "status": 302,
                            "headers": [(b"location", self.page.encode()),
                                        (b"content-length", b"0")]})
                await send({"type": "http.response.body", "body": b""})
                return
            scope = dict(scope, path=self.mcp_path, raw_path=self.mcp_path.encode())
        await self.app(scope, receive, send)
