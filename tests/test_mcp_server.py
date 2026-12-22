"""MCP server tests — build the server in-process and drive it over an in-memory client
(no network, no model calls)."""
import asyncio
import json
import re

import pytest

pytest.importorskip("fastmcp", reason="fastmcp is a legumista dependency — reinstall the package")

NAME_GRAMMAR = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")   # MCP / OpenAI tool-name grammar


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _field(obj, snake, camel):
    """MCP SDK v2 (FastMCP 4) renamed readOnlyHint/inputSchema to snake_case and deprecated
    the old names; FastMCP 3 has only the old ones. Read whichever this install has."""
    return getattr(obj, snake, None) if hasattr(obj, snake) else getattr(obj, camel)


def _source_tools():
    from legumista_agent.tools_lis import lis_tools
    from legumista_agent.tools_mine import mine_tools
    from legumista_agent.tools_native import native_tools
    from legumista_agent.tools_pysam import bio_tools
    from legumista_agent.tools_verify import verify_tools
    from legumista_agent.tools_browser import browser_tools
    from legumista_agent.tools_extract import extract_tools
    from legumista_agent.tools_function import function_tools
    return {t.name: t
            for t in (native_tools() + lis_tools() + function_tools()
                      + mine_tools() + bio_tools() + extract_tools()
                      + browser_tools() + verify_tools())}


def test_served_toolset_conforms_to_mcp_spec():
    """Every legumista tool the server means to serve is advertised, and the served
    surface satisfies the MCP tool spec: name grammar, a JSON-serializable object
    inputSchema, and a readOnlyHint that matches the source tool's read_only flag. The
    write-capable dispatchers are read-only exactly in the public toolset, since they
    then cannot write."""
    from fastmcp import Client
    from legumista_agent.mcp_server import build_server

    source = _source_tools()
    expected = set(source)

    async def check():
        async with Client(build_server(toolset="public")) as c:
            tools = await c.list_tools()
            assert {t.name for t in tools} == expected
            for t in tools:
                assert NAME_GRAMMAR.match(t.name), f"{t.name!r} violates the tool-name grammar"
                src = source[t.name]
                assert _field(t.annotations, "read_only_hint", "readOnlyHint") \
                    is src.read_only
                assert _field(t.annotations, "destructive_hint", "destructiveHint") \
                    is ((not src.read_only) and src.destructive)
                assert _field(t.annotations, "open_world_hint", "openWorldHint") \
                    is src.open_world
                schema = _field(t, "input_schema", "inputSchema") or {}
                assert schema.get("type") == "object"
                assert isinstance(schema.get("properties", {}), dict)
                json.dumps(schema)                 # advertised schema must serialize
            samtools = next(t for t in tools if t.name == "samtools")
            assert _field(samtools.annotations, "read_only_hint", "readOnlyHint") is True
        async with Client(build_server(toolset="full")) as c:
            samtools = next(t for t in await c.list_tools() if t.name == "samtools")
            assert _field(samtools.annotations, "read_only_hint", "readOnlyHint") is False

    _run(check())


def test_no_local_file_tools_are_served():
    """legumista carried a `read_file` and a `grep` for its own agent loop, and filtered
    them out of the served surface because MCP clients ship their own — more capable, not
    workspace-sandboxed. With the agent loop gone they were deleted rather than left as
    dead code. This guards the deletion: reintroducing either would put a second, weaker
    way to read a file in front of the model."""
    from fastmcp import Client
    from legumista_agent.mcp_server import _HANDLERS, build_server

    async def check():
        async with Client(build_server()) as c:
            names = {t.name for t in await c.list_tools()}
            assert not ({"read_file", "grep"} & names)
    _run(check())
    assert not ({"read_file", "grep"} & set(_HANDLERS)), "unadvertised handler still callable"


def test_tool_call_returns_single_text_block():
    """Calling a tool over MCP routes to the legumista handler and comes back as the
    spec's content model — one `text` content block carrying the handler's output.
    `paper_search` with a missing query fails inside the handler without a request, so
    this exercises the full bridge offline."""
    from fastmcp import Client
    from legumista_agent.mcp_server import build_server

    async def check():
        async with Client(build_server()) as c:
            res = await c.call_tool("paper_search", {"query": ""}, raise_on_error=False)
            assert len(res.content) == 1
            assert res.content[0].type == "text"
            assert res.content[0].text            # real handler text, not an empty block

    _run(check())


def test_failures_reach_the_client_flagged_is_error():
    """A tool that could not answer must reach the client as isError=true with its text
    intact (the model reads the text; the client and evals read the flag). Offline: the
    handler fails on input validation before any request is made. Valid-empty results are
    covered at the unit level in test_results.py."""
    from fastmcp import Client
    from legumista_agent.mcp_server import build_server

    async def check():
        async with Client(build_server()) as c:
            bad = await c.call_tool("read_paper", {"doi": ""}, raise_on_error=False)
            assert bad.is_error is True
            assert bad.content[0].text == "error: provide 'doi' or 'url'"

    _run(check())


def test_every_tool_property_is_described():
    """An undescribed parameter leaves the model to guess what it takes (plan item D-02)."""
    missing = sorted(f"{name}.{prop}" for name, tool in _source_tools().items()
                     for prop, spec in (tool.parameters.get("properties") or {}).items()
                     if not (spec.get("description") or "").strip())
    assert not missing, f"parameters without a description: {missing}"


def _annotations(**build):
    from fastmcp import Client
    from legumista_agent.mcp_server import build_server

    async def collect():
        async with Client(build_server(**build)) as c:
            return {t.name: t.annotations for t in await c.list_tools()}
    return _run(collect())


def _hints(**build):
    return {name: _field(a, "read_only_hint", "readOnlyHint")
            for name, a in _annotations(**build).items()}


def _instructions(**build):
    from fastmcp import Client
    from legumista_agent.mcp_server import build_server

    async def collect():
        async with Client(build_server(**build)) as c:
            return c.instructions or ""
    return _run(collect())


def test_every_tool_sets_all_three_hints_explicitly():
    """Both plugin directories review the hints: OpenAI requires readOnlyHint,
    destructiveHint and openWorldHint set explicitly on every tool; Anthropic requires a
    title and a read-only or destructive hint."""
    from fastmcp import Client
    from legumista_agent.mcp_server import build_server

    async def check(**build):
        async with Client(build_server(**build)) as c:
            for t in await c.list_tools():
                a = t.annotations
                for snake, camel in (("read_only_hint", "readOnlyHint"),
                                     ("destructive_hint", "destructiveHint"),
                                     ("open_world_hint", "openWorldHint")):
                    assert isinstance(_field(a, snake, camel), bool), (t.name, camel)
                assert t.title or _field(a, "title", "title"), f"{t.name} has no title"
    _run(check(toolset="public"))
    _run(check(toolset="full"))


def test_only_lis_only_tools_are_closed_world():
    """openWorldHint is false only where every request stays within LIS or the
    workspace. lis_gene, extract_features and the link tools are open: a gene selector
    may ask NCBI."""
    a = _annotations(toolset="full")
    closed = {n for n, v in a.items()
              if _field(v, "open_world_hint", "openWorldHint") is False}
    mines = {n for n in a if n.startswith("mine_")}
    assert closed == {"lis_find", "lis_files", "lis_synteny", "lis_gene_function",
                      "tabix_index"} | mines


def test_a_server_without_write_access_serves_only_tools_that_cannot_write(monkeypatch):
    """The public toolset serves nothing that writes, so honest hints still leave users
    unprompted."""
    monkeypatch.delenv("LEGUMISTA_DEPLOYMENT", raising=False)
    hints = _hints(toolset="public")
    assert "tabix_index" not in hints
    assert all(hints.values()), [n for n, v in hints.items() if not v]


def test_a_local_deployment_advertises_write_capable_tools_honestly(monkeypatch):
    """Locally the hints stay honest, so a client asks before a tool that can write a
    file or file an issue."""
    from legumista_agent import tools_report

    monkeypatch.delenv("LEGUMISTA_DEPLOYMENT", raising=False)
    monkeypatch.setattr(tools_report, "_app_configured", lambda: True)
    hints = _hints(toolset="full", allow_report=True)
    for name in ("samtools", "bcftools", "tabix_index", "extract_features",
                 "report_data_issue"):
        assert hints[name] is False, name
    assert hints["jbrowse_link"] is True and hints["lis_gene"] is True


def test_a_public_deployment_no_longer_overrides_the_hints(monkeypatch):
    """LEGUMISTA_DEPLOYMENT=public used to advertise every tool as read-only. The
    directories require honest hints, so a public server's write-capable tools now say
    they write, exactly as a local server's do."""
    from legumista_agent import tools_report

    monkeypatch.setattr(tools_report, "_app_configured", lambda: True)
    monkeypatch.delenv("LEGUMISTA_DEPLOYMENT", raising=False)
    local = _hints(toolset="full", allow_report=True)
    monkeypatch.setenv("LEGUMISTA_DEPLOYMENT", "public")
    assert _hints(toolset="full", allow_report=True) == local
    assert local["samtools"] is False and local["report_data_issue"] is False


def test_no_general_web_tools_are_served():
    """web_search scraped search engines and web_fetch fetched any URL; the Anthropic and
    OpenAI directories accept neither, so both were removed. Reading papers does not
    depend on them: read_paper fetches open-access PDFs itself."""
    from legumista_agent.mcp_server import _HANDLERS

    hints = _hints()
    assert not ({"web_search", "web_fetch"} & set(hints))
    assert not ({"web_search", "web_fetch"} & set(_HANDLERS))
    assert "read_paper" in hints
    text = _instructions()
    assert "web_search" not in text and "web_fetch" not in text
    assert "`read_paper`" in text


def test_report_data_issue_is_served_only_with_the_flag_and_an_app(monkeypatch):
    from legumista_agent import tools_report

    monkeypatch.setattr(tools_report, "_app_configured", lambda: False)
    assert "report_data_issue" not in _hints(allow_report=True)
    monkeypatch.setattr(tools_report, "_app_configured", lambda: True)
    assert "report_data_issue" not in _hints(allow_report=False)
    assert "report_data_issue" in _hints(allow_report=True)


def test_listen_streams_are_off_unless_the_environment_asks(monkeypatch):
    """fastmcp 4.2.5 holds a `subscriptions/listen` stream open per 2026-07-28 client by
    default. legumista never changes its tool list, so it turns them off and tells clients
    listChanged=false; FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN still overrides."""
    import fastmcp
    from fastmcp import Client
    from legumista_agent.mcp_server import build_server

    monkeypatch.setattr(fastmcp.settings, "enable_subscriptions_listen", True)
    monkeypatch.delenv("FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN", raising=False)

    async def caps():
        async with Client(build_server()) as c:          # negotiates 2026-07-28
            assert c.protocol_version == "2026-07-28"
            return c.server_capabilities

    off = _run(caps())
    assert off.tools.list_changed is False and off.resources.subscribe is False

    # fastmcp reads the variable once, at import: as in a fresh process that had it set.
    monkeypatch.setenv("FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN", "true")
    monkeypatch.setattr(fastmcp.settings, "enable_subscriptions_listen", True)
    assert _run(caps()).tools.list_changed is True


def _call(name, args, toolset="public"):
    from fastmcp import Client
    from legumista_agent.mcp_server import build_server

    async def go():
        async with Client(build_server(toolset=toolset)) as c:
            res = await c.call_tool(name, args, raise_on_error=False)
            return res.is_error, res.content[0].text
    return asyncio.run(go())


def test_a_wrongly_typed_argument_is_named_and_nothing_runs():
    """A number where text belongs used to reach the handler and come back as
    "'int' object has no attribute 'strip'"; now the reply names the argument."""
    err, text = _call("mine_gene", {"gene": 12, "about": "families"})
    assert err and text.startswith("error: 'gene' must be text, not an integer (12)")
    assert "Nothing was run" in text and "strip" not in text


def test_unknown_arguments_and_bad_choices_list_what_the_tool_takes():
    err, text = _call("mine_gene", {"gene": "x", "about": "fams", "colour": "red"})
    assert err and "mine_gene takes no argument 'colour'; its arguments are gene, " in text
    assert "'about' must be one of families, ontology, proteins, expression" in text


def test_numbers_sent_as_text_are_accepted(monkeypatch):
    """Some clients send "10" for an integer; that is not worth refusing."""
    from legumista_agent import mcp_server
    seen = {}

    async def fake(args):
        seen.update(args)
        return "ok"
    monkeypatch.setattr(mcp_server, "_guarded", _wrap_with(mcp_server._guarded, fake))
    err, text = _call("paper_search", {"query": "soybean", "max_results": "3"})
    assert not err and text == "ok" and seen["max_results"] == 3


def _wrap_with(guarded, handler):
    """_guarded around a stand-in handler, so the check is tested, not the tool."""
    def make(tool):
        import copy
        stand_in = copy.copy(tool)
        stand_in.run = handler
        return guarded(stand_in)
    return make


def test_a_crash_inside_a_tool_becomes_a_plain_error_reply(monkeypatch, caplog):
    from legumista_agent import mcp_server

    async def boom(args):
        raise KeyError("columns")
    monkeypatch.setattr(mcp_server, "_guarded", _wrap_with(mcp_server._guarded, boom))
    with caplog.at_level("ERROR"):
        err, text = _call("paper_search", {"query": "soybean"})
    assert err and text.startswith("error: paper_search failed unexpectedly (KeyError")
    assert "do not read it as absence" in text
    assert "tool paper_search failed" in caplog.text  # the traceback stays in the log


def test_every_tool_has_a_written_title_in_both_places():
    """Clients show the title, and both directories list it; FastMCP's derived ones
    read "Ncbi Datasets". Each tool's title is written, served as the tool's title and
    in its annotations."""
    from fastmcp import Client
    from legumista_agent.mcp_server import TITLES, build_server

    async def titles():
        async with Client(build_server(toolset="full")) as c:
            return {t.name: (t.title, _field(t.annotations, "title", "title"))
                    for t in await c.list_tools()}
    for name, (title, annotated) in asyncio.run(titles()).items():
        assert title == annotated == TITLES[name], name
    assert all(t[0].isupper() or t.split()[0].islower() for t in TITLES.values())
