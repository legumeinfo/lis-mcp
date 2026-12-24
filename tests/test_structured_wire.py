"""Structured results as a client receives them, over FastMCP's in-memory transport.

Off by default; then what an enabled tool advertises and returns, that a server keeps its
own setting and toolset, and what happens when a contract or a result is not sound."""
import asyncio
import json
import shutil

import pytest

pytest.importorskip("fastmcp", reason="fastmcp is a lis-mcp dependency — reinstall the package")

from fastmcp import Client  # noqa: E402
from test_gene_tools import GM12, world  # noqa: E402,F401
from test_tools_pysam import fixtures  # noqa: E402,F401

from lis_mcp import contract, mcp_server, packets, toolsets  # noqa: E402
from lis_mcp.mcp_server import build_server  # noqa: E402


def serve(monkeypatch, setting="all", toolset="full"):
    monkeypatch.setenv("LIS_MCP_STRUCTURED_TOOLS", setting)
    return build_server(toolset=toolset)


def call(server, tool, args):
    async def go():
        async with Client(server) as c:
            return await c.call_tool(tool, args, raise_on_error=False)
    return asyncio.run(go())


def listed(server):
    async def go():
        async with Client(server) as c:
            return {t.name: t for t in await c.list_tools()}
    return asyncio.run(go())


def output_schema(tool):
    return tool.output_schema if hasattr(tool, "output_schema") else tool.outputSchema


def packet(result):
    """The structured result, checked for what every one must satisfy on the wire."""
    text, mirror = result.content
    p = result.structured_content
    assert json.loads(mirror.text) == p
    assert result.is_error == (p["outcome"] == "error")
    assert p["schema_version"] == contract.VERSION
    return p


# --- the default --------------------------------------------------------------------------
def test_without_the_setting_nothing_changes(world, monkeypatch):
    monkeypatch.delenv("LIS_MCP_STRUCTURED_TOOLS", raising=False)
    server = build_server(toolset="full")
    assert all(output_schema(t) is None for t in listed(server).values())
    out = call(server, "lis_find", {})
    assert len(out.content) == 1 and out.structured_content is None


# --- what an enabled tool advertises and returns --------------------------------------------
def test_every_served_tool_has_a_contract_and_advertises_it(monkeypatch):
    """A new tool needs one: its output is part of what the server promises."""
    tools = listed(serve(monkeypatch))
    assert set(tools) <= set(contract.TOOLS)
    assert set(contract.TOOLS) - set(tools) <= {"report_data_issue", "ncbi_datasets",
                                                "ncbi_entrez"}     # served when configured
    for name, tool in tools.items():
        released = json.loads((contract.SCHEMAS / f"{name}.json").read_bytes())
        assert output_schema(tool) == released, name


def test_the_text_is_the_same_with_and_without_structure(world, monkeypatch):
    args = {"region": f"{GM12}:1-3000"}
    plain = call(serve(monkeypatch, "none"), "lis_gene", {"genes": args})
    typed = call(serve(monkeypatch), "lis_gene", {"genes": args})
    assert typed.content[0].text == plain.content[0].text
    p = packet(typed)
    assert p["outcome"] == "ok" and p["records"] and p["query"]["mode"] == "region"


def test_only_the_tools_named_are_structured(world, monkeypatch):
    server = serve(monkeypatch, "lis_find, lis_files")
    assert {n for n, t in listed(server).items() if output_schema(t)} == {
        "lis_find", "lis_files"}
    assert call(server, "lis_gene", {"gene": "GmNARK"}).structured_content is None


def test_bad_arguments_are_a_typed_error(monkeypatch):
    p = packet(call(serve(monkeypatch), "lis_files", {"collection": "x", "nonsense": 1}))
    assert p["outcome"] == "error" and p["diagnostics"][0]["code"] == "input.invalid"
    assert not p["records"]


def test_a_crash_is_a_server_fault_not_an_absence(monkeypatch):
    from lis_mcp import tools_lis

    def boom(_args):
        raise RuntimeError("/srv/secret/path")
    monkeypatch.setattr(tools_lis, "_find", boom)
    p = packet(call(serve(monkeypatch), "lis_find", {}))
    assert p["diagnostics"][0]["code"] == "server.fault"
    assert "/srv/secret" not in json.dumps(p)


# --- isolation ----------------------------------------------------------------------------
def test_two_servers_in_one_process_keep_their_own_settings(fixtures, monkeypatch):
    public = serve(monkeypatch, "all", "public")
    full = serve(monkeypatch, "none", "full")
    argv = {"args": ["sort", "-o", "s.bam", "reads.bam"]}
    refused = packet(call(public, "samtools", argv))
    assert refused["outcome"] == "error"
    assert refused["diagnostics"][0]["code"] == "access.refused"
    assert refused["effect"]["state"] == "none" and not (fixtures / "s.bam").exists()
    done = call(full, "samtools", argv)
    assert done.structured_content is None and not done.is_error
    assert (fixtures / "s.bam").exists()
    assert packet(call(public, "samtools", argv))["outcome"] == "error"


def test_the_public_toolset_never_serves_a_writing_tool(monkeypatch):
    tools = listed(serve(monkeypatch, toolset="public"))
    assert set(tools) == set(toolsets.PUBLIC_TOOLS) & set(tools)
    for name in tools:
        entry = contract.entry(name)
        assert "public" in entry["profiles"]


# --- contracts that are not sound ---------------------------------------------------------
def test_the_released_schemas_are_the_ones_the_source_generates():
    for name, data in contract.artifacts().items():
        assert (contract.SCHEMAS / name).read_bytes() == data, \
            f"{name} is stale: run `python -m lis_mcp.contract`"


def test_a_name_that_is_no_tools_stops_the_server(monkeypatch):
    with pytest.raises(ValueError, match="lis_fnid"):
        serve(monkeypatch, "lis_find,lis_fnid")


@pytest.mark.parametrize("damage", ["alter", "remove", "version"])
def test_a_damaged_contract_stops_the_server(tmp_path, monkeypatch, damage):
    copy = tmp_path / "schemas"
    shutil.copytree(contract.SCHEMAS, copy)
    if damage == "alter":
        (copy / "lis_find.json").write_bytes((copy / "lis_find.json").read_bytes() + b" ")
    elif damage == "remove":
        (copy / "lis_find.json").unlink()
    else:
        manifest = json.loads((copy / "manifest.json").read_bytes())
        (copy / "manifest.json").write_text(json.dumps({**manifest, "version": "0.0.1"}))
    monkeypatch.setattr(contract, "SCHEMAS", copy)
    with pytest.raises(packets.ContractError):
        serve(monkeypatch, "lis_find")
    assert output_schema(listed(serve(monkeypatch, "none"))["lis_find"]) is None


# --- results that are not sound -----------------------------------------------------------
def test_a_result_past_the_size_limit_pages_without_losing_a_record(world, monkeypatch):
    server = serve(monkeypatch)
    genes = {"region": f"{GM12}:1-3000"}
    whole = packet(call(server, "lis_gene", {"genes": genes}))
    wanted = [r["gene_id"] for r in whole["records"]]
    assert len(wanted) >= 3
    monkeypatch.setattr(packets, "MAX_BYTES", len(packets.dumps(whole).encode()) - 200)
    got, offset, pages = [], 0, 0
    while offset is not None:
        p = packet(call(server, "lis_gene", {"genes": {**genes, "offset": offset}}))
        assert len(packets.dumps(p).encode()) <= packets.MAX_BYTES
        got += [r["gene_id"] for r in p["records"]]
        offset, pages = p["page"]["next_offset"], pages + 1
    assert got == wanted and pages > 1


def test_a_first_record_too_large_is_an_error_not_an_empty_page(world, monkeypatch):
    server = serve(monkeypatch)
    monkeypatch.setattr(packets, "MAX_BYTES", 1500)
    p = packet(call(server, "lis_gene", {"genes": {"region": f"{GM12}:1-3000"}}))
    assert p["diagnostics"][0]["code"] == "result.too_large"


def test_a_projection_that_fails_still_reports_what_was_written(fixtures, monkeypatch):
    from lis_mcp import tools_pysam as P

    server = serve(monkeypatch)

    def broken(*_a, **_kw):
        raise KeyError("x")
    monkeypatch.setattr(P, "_project_command", packets.projection(broken))
    out = call(server, "samtools", {"args": ["sort", "-o", "s.bam", "reads.bam"]})
    p = packet(out)
    assert p["diagnostics"][0]["code"] == "contract.violation"
    assert p["effect"]["state"] == "committed"
    assert [a["id"] for a in p["effect"]["artifacts"]] == ["s.bam"]
    assert not any(d["retryable"] for d in p["diagnostics"])
    assert "readable reply" in out.content[0].text


def test_the_log_carries_counts_and_no_content(world, monkeypatch, caplog):
    server = serve(monkeypatch)
    with caplog.at_level("INFO", logger=mcp_server._log.name):
        call(server, "lis_gene", {"gene": "GmNARK"})
    lines = [r.getMessage() for r in caplog.records if "structured lis_gene" in r.getMessage()]
    assert lines and "outcome=" in lines[0] and "GmNARK" not in lines[0]
