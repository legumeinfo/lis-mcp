"""report_data_issue's confirmation dialog, driven through a real FastMCP client on both
protocol revisions. Separate from test_tools_report.py, which needs dscensor and stubs the
dialog out; this needs neither."""
import asyncio

import pytest

pytest.importorskip("fastmcp", reason="fastmcp is a legumista dependency — reinstall the package")

from legumista import tools_report as R  # noqa: E402


def _dialog_answer(mode, answer=None):
    """What `_ask_user` returns inside a tool call from a FastMCP client speaking `mode`
    ('legacy' = 2025-11-25 handshake, 'auto' = 2026-07-28), whose user gives `answer`
    (None: the client offers no dialog at all)."""
    from fastmcp import Client, FastMCP

    server = FastMCP("t")

    @server.tool
    async def ask() -> str:
        return repr(await R._ask_user("Title", "Body"))

    async def handler(message, response_type, params, context):
        return answer

    async def run():
        kw = {"elicitation_handler": handler} if answer is not None else {}
        async with Client(server, mode=mode, **kw) as c:
            return (await c.call_tool("ask", {})).content[0].text

    return asyncio.run(run())


def test_a_yes_in_the_dialog_files_and_a_no_does_not():
    """fastmcp 4 names the result class `AcceptedElicitation[Any]`; matching on the class
    name read every yes as a no."""
    assert _dialog_answer("legacy", "File this issue") == "True"
    assert _dialog_answer("legacy", "Do not file") == "False"


def test_without_a_dialog_the_preview_path_takes_over():
    """No elicitation on the client, or a 2026-07-28 connection (where fastmcp 4 has no
    `ctx.elicit`): `_ask_user` says it cannot ask, so the preview-and-token path runs."""
    assert _dialog_answer("legacy") == "None"
    assert _dialog_answer("auto", "File this issue") == "None"
