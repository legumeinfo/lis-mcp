"""The public and full toolsets, and the served-set-aware wording of instructions and
tool replies (lis_mcp/toolsets.py)."""
import pytest

from lis_mcp import toolsets


def test_the_public_toolset_is_a_fixed_allowlist_of_existing_read_only_tools():
    """The hosted server's toolset is what the directory listings describe. A tool added
    to the codebase must not join it silently, and none of its tools may write files."""
    from lis_mcp import tools_report
    from lis_mcp.mcp_server import served_tools
    real = tools_report._app_configured
    tools_report._app_configured = lambda: True
    try:
        every = served_tools("full", allow_report=True)
        public = served_tools("public", allow_report=True)
    finally:
        tools_report._app_configured = real
    assert toolsets.PUBLIC_TOOLS <= {t.name for t in every}, "a public tool does not exist"
    assert {t.name for t in public} == toolsets.PUBLIC_TOOLS
    assert all(t.read_only for t in public), [t.name for t in public if not t.read_only]
    assert "report_data_issue" not in {t.name for t in public}
    assert {t.name for t in every} == toolsets.PUBLIC_TOOLS | toolsets.FULL_ONLY_TOOLS, (
        "every tool is either public or listed as full-only")


def test_the_toolset_alone_decides_writes():
    """There is no write flag: public never writes, full always may."""
    import inspect

    from lis_mcp import mcp_server
    assert toolsets.writes("full") and not toolsets.writes("public")
    for fn in (mcp_server.served_tools, mcp_server.build_server, mcp_server.serve):
        assert "allow_write" not in inspect.signature(fn).parameters, fn.__name__
    full = {t.name: t for t in mcp_server.served_tools("full")}
    assert "tabix_index" in full and not full["samtools"].read_only


def test_an_unknown_toolset_is_refused():
    from lis_mcp.mcp_server import served_tools
    with pytest.raises(ValueError):
        served_tools("everything")
    with pytest.raises(SystemExit):
        toolsets.resolve("everything")


@pytest.mark.parametrize("arg, env, transport, expected", [
    (None, None, "http", "public"),        # a server other people reach
    (None, None, "stdio", "full"),         # a server the user's own client spawns
    (None, "full", "http", "full"),
    (None, "PUBLIC", "stdio", "public"),
    ("public", "full", "stdio", "public"), # the flag wins over the environment
])
def test_resolve_picks_the_toolset(monkeypatch, arg, env, transport, expected):
    if env is None:
        monkeypatch.delenv("LIS_MCP_TOOLSET", raising=False)
    else:
        monkeypatch.setenv("LIS_MCP_TOOLSET", env)
    assert toolsets.resolve(arg, transport) == expected


# --- rendering ----------------------------------------------------------------------------

def test_line_markers_keep_or_drop_a_line():
    template = ("a <!-- requires: x, y -->\n"
                "b <!-- any: x, z -->\n"
                "c <!-- unless: y -->\n"
                "d\n")
    assert toolsets.render(template, {"x", "y"}) == "a\nb\nd\n"
    assert toolsets.render(template, {"z"}) == "b\nc\nd\n"


def test_blocks_keep_or_drop_their_lines():
    template = ("<!-- requires: x -->\nwith x\n<!-- end -->\n"
                "<!-- unless: x -->\nwithout x\n<!-- end -->\n")
    assert toolsets.render(template, {"x"}) == "with x\n"
    assert toolsets.render(template, set()) == "without x\n"


def test_slots_name_the_tool_when_served_and_describe_it_otherwise():
    assert toolsets.render("use {{lit.doi}}", {"read_paper"}) == "use `read_paper`\n"
    assert toolsets.render("use {{lit.doi}}", set()) == (
        "use another connector's DOI lookup (OpenAlex, Crossref)\n")


@pytest.mark.parametrize("template, message", [
    ("{{no.such}}", "unknown slot"),
    ("<!-- requires: x -->\n<!-- any: y -->\n<!-- end -->", "do not nest"),
    ("<!-- requires: x -->\nopen", "not closed"),
    ("<!-- end -->", "without a block"),
])
def test_a_malformed_template_fails_loudly(template, message):
    with pytest.raises(ValueError, match=message):
        toolsets.render(template, set())


# --- hints in tool replies ----------------------------------------------------------------

def test_hints_name_only_served_tools():
    toolsets.set_served(None)                       # no server built: everything counts
    # Both capabilities are read_paper: named once, not "read_paper / read_paper".
    assert toolsets.hint("lit.doi", "lit.fulltext") == "read_paper"
    assert toolsets.hint("lit.search", "lit.doi") == "paper_search / read_paper"
    toolsets.set_served({"read_paper"})
    assert toolsets.hint("lit.doi", "lit.fulltext") == "read_paper"
    toolsets.set_served(set())
    assert toolsets.hint("lit.doi", "lit.fulltext") == (
        "another connector's DOI lookup (OpenAlex, Crossref)")
    assert toolsets.ref("ncbi.gene", "ncbi_entrez(db='gene')") == (
        "another connector's NCBI Gene search")


def test_build_server_records_what_it_serves():
    from lis_mcp.mcp_server import build_server
    build_server(toolset="public")
    assert toolsets.is_served("lis_find") and not toolsets.is_served("tabix_index")
    build_server(toolset="full")
    assert toolsets.is_served("tabix_index")


def test_a_missing_index_points_to_writes_only_where_they_exist():
    from lis_mcp import tools_pysam
    toolsets.set_served(toolsets.PUBLIC_TOOLS)
    assert "tabix_index" not in tools_pysam._index_route()
    assert "lis_files" in tools_pysam._index_route()
    toolsets.set_served(toolsets.PUBLIC_TOOLS | {"tabix_index"})
    assert "tabix_index" in tools_pysam._index_route()


def test_the_public_instructions_name_no_full_only_tool():
    import asyncio

    from fastmcp import Client

    from lis_mcp.mcp_server import build_server

    async def instructions():
        async with Client(build_server(toolset="public")) as c:
            return c.instructions or ""
    text = asyncio.run(instructions())
    for name in toolsets.FULL_ONLY_TOOLS:
        assert name not in text
    assert "This server does not write files." in text


def test_no_string_names_a_tool_the_full_server_lacks():
    """A reply that names a removed tool ("run verify_ids (or openalex_by_doi)") sends
    the model to a dead end. Every tool-shaped name in a string literal, docstrings
    aside, must be a tool the full toolset serves."""
    import ast
    import asyncio
    import pathlib
    import re
    from fastmcp import Client
    from lis_mcp.mcp_server import build_server

    async def names():
        async with Client(build_server(toolset="full")) as c:
            return {t.name for t in await c.list_tools()}
    served = asyncio.run(names())
    # Served only where an issue tracker is configured, or not tools at all.
    not_tools = {"report_data_issue", "read_only", "jbrowse_instances", "gcv_sources", "lis_mcp",
                 "gcv_instances", "ncbi_placement", "ncbi_id", "read_id",
                 "web_page", "mine_columns"}
    tool_shaped = re.compile(
        r"\b(?:lis|mine|ncbi|openalex|europepmc|biorxiv|web|paper|read|verify|sra|"
        r"fasta|tabix|extract|jbrowse|gcv|report)_[a-z_]+\b")
    package = pathlib.Path(__file__).resolve().parents[1] / "lis_mcp"
    stale = []
    for path in sorted(package.glob("*.py")):
        tree = ast.parse(path.read_text())
        docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                      if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef,
                                        ast.AsyncFunctionDef))
                      and n.body and isinstance(n.body[0], ast.Expr)
                      and isinstance(n.body[0].value, ast.Constant)}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and id(node) not in docstrings):
                stale += [f"{path.name}:{node.lineno} {m}"
                          for m in tool_shaped.findall(node.value)
                          if m not in served and m not in not_tools]
    assert not stale, stale
