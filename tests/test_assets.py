"""Packaged assets must be discoverable via importlib.resources and non-empty.

Only one prompt survives the pipeline's removal — prompts/tools_native.md, which is
served as the MCP server's `instructions`. It is package data, so a packaging mistake
makes it silently absent rather than raising, and the server then falls back to a
one-line description that costs the client the whole tool-use doctrine.
"""
from importlib import resources

import pytest


def _read(traversable):
    return traversable.read_text(encoding="utf-8")


def test_tools_native_prompt_is_bundled():
    spec = resources.files("legumista_assets") / "prompts" / "tools_native.md"
    assert spec.is_file(), "prompts/tools_native.md is not packaged"
    assert len(_read(spec).strip()) > 1000, "the served instructions look truncated"


def test_no_orphaned_pipeline_prompts_remain():
    """The pipeline prompts were removed with the pipeline; a stray one would ship dead
    weight to every install and re-suggest a workflow the package no longer has."""
    prompts = resources.files("legumista_assets") / "prompts"
    names = {p.name for p in prompts.iterdir() if p.name.endswith(".md")}
    assert names == {"tools_native.md"}, f"unexpected bundled prompts: {names}"


# The instructions are sent at initialize and stay in the client model's context for the
# whole session; the full toolset appends the catalog map (~1,700 tokens). Growing them
# should be a decision made in review, not drift: raise this in the same PR, with a reason.
# ~2,500 tokens (at ~4 characters a token), measured on the largest rendering (the full
# toolset with report_data_issue). Cut from 25,000 when the per-tool detail moved into
# the tool descriptions, which reach the model with the tool it is about to call; the
# instructions keep only what spans tools.
INSTRUCTIONS_BUDGET_CHARS = 10_000

# Claude Code cuts server instructions, and the descriptions of tools it loads upfront,
# at 4,096 characters (since 2.1.296; 2,048 before). The Rules, the section on moving
# between sources and the routing table must all come before that.
CLIENT_CUT_CHARS = 4_096

# Every combination of settings a server can be started with: the toolset, and whether
# report_data_issue is on (full toolset only).
CONFIGS = [("public", False), ("full", False), ("full", True)]


def _template() -> str:
    return _read(resources.files("legumista_assets") / "prompts" / "tools_native.md")


def _served(toolset, allow_report) -> set:
    """The tool names a server with these settings serves. report_data_issue also needs
    a GitHub App, faked here."""
    from legumista_agent import tools_report
    from legumista_agent.mcp_server import served_tools
    real = tools_report._app_configured
    tools_report._app_configured = lambda: True
    try:
        return {t.name for t in served_tools(toolset, allow_report=allow_report)}
    finally:
        tools_report._app_configured = real


def _rendered(config) -> tuple:
    from legumista_agent.toolsets import render
    served = _served(*config)
    return served, render(_template(), served)


def _all_tool_names() -> set:
    return _served("full", True)


@pytest.mark.parametrize("config", CONFIGS, ids=lambda c: "-".join(map(str, c)))
def test_instructions_name_every_served_tool(config):
    """A tool the instructions never mention has no doctrine: the model learns its caveats
    (units, homology vs orthology, "no gene" vs "no rows") only from its description, if at
    all. Word boundaries matter — `lis_gene` must not be satisfied by `lis_gene_symbol`."""
    import re
    served, text = _rendered(config)
    missing = sorted(name for name in served
                     if not re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text))
    assert not missing, f"served tools the instructions never name: {missing}"


@pytest.mark.parametrize("config", CONFIGS, ids=lambda c: "-".join(map(str, c)))
def test_instructions_stay_within_budget(config):
    size = len(_rendered(config)[1])
    assert size <= INSTRUCTIONS_BUDGET_CHARS, (
        f"the instructions for {config} are {size} characters (budget "
        f"{INSTRUCTIONS_BUDGET_CHARS}); cut something or raise the budget deliberately")


@pytest.mark.parametrize("config", CONFIGS, ids=lambda c: "-".join(map(str, c)))
def test_instructions_name_only_tools_that_are_served(config):
    """Instructions that name a tool this server does not serve send the model to a dead
    end: a renamed or removed tool, or one outside the toolset."""
    import re
    served, text = _rendered(config)
    # browser_ catches the old name of jbrowse_link.
    prefixes = ("lis_", "mine_", "ncbi_", "tabix_", "fasta_", "extract_", "jbrowse_", "gcv_",
                "browser_", "report_", "verify_", "paper_", "europepmc_", "openalex_",
                "read_", "web_", "sra_")
    named = {w for w in re.findall(r"(?<![\w.-])([a-z]+_[a-z_]+)(?![\w(-])", text)
             if w.startswith(prefixes) and not w.endswith("_")}
    named |= {w for w in ("samtools", "bcftools")
              if re.search(rf"`{w}`", text)}
    unknown = sorted(w for w in named if w not in served
                     and not any(t.startswith(w) for t in served))
    assert not unknown, f"the instructions name tools that are not served: {unknown}"


@pytest.mark.parametrize("config", CONFIGS, ids=lambda c: "-".join(map(str, c)))
def test_essentials_come_before_a_client_would_cut_them(config):
    _, text = _rendered(config)
    essentials_end = text.index("## LIS conventions")
    assert essentials_end <= CLIENT_CUT_CHARS, (
        f"the Rules, the section on moving between sources and the routing table end at "
        f"{essentials_end} characters; keep them within {CLIENT_CUT_CHARS}")
    head = text[:essentials_end]
    # Each of these guards a failure the instructions exist to prevent, and Claude Code
    # passes only the first 4,096 characters: none may drift past the cut.
    for must in ("LIS first", "verify_ids", "error:", "lis_survey", "publication_doi",
                 "## Where to start",
                 "taxon",                                   # else only legumemine answers
                 "where they differ",                       # report each mine
                 "State only what a tool result supports",  # grounding
                 "showing N", "page, or say so",            # a page is not the total
                 "web search",                              # confirm before citing
                 "not orthologs", "one assembly",           # biology caveats
                 "a selector", "with `genes`",              # gene-list routing
                 "URL from `lis_files`"):                   # resolve, then read
        assert must in head, f"{must!r} is not among the essentials"


def test_public_descriptions_suit_a_hosted_server():
    """The hosted server has no workspace the user can reach and installs nothing, so
    its descriptions must not invite local paths, install advice or internal jargon."""
    for name, text in _served_descriptions(("public", False)).items():
        for wrong in ("workspace", "install link", "full toolset"):
            assert wrong not in text, f"{name}: {wrong!r} in a public description"


def test_mine_descriptions_ask_for_taxon_early():
    """Passing taxon is the most common mine miss, so it comes right after the tool's
    first sentence, not after the detail; the which-mine facts appear only where they
    apply, and each merged tool says it once."""
    for name, text in _served_descriptions(("public", False)).items():
        if name.startswith("mine_") and name not in (
                "mine_trait_qtls", "mine_trait_gwas", "mine_marker_position"):
            assert text.count("Give taxon for one species or genus") == 1, name
            assert text.index("Give taxon") < 400, f"{name}: taxon note comes late"
        if "lupinusmine" in text:
            assert name == "mine_gene_expression", f"{name}: expression coverage"


def _served_descriptions(config) -> dict:
    """Each served tool's description as the server sends it (rendered for the tools
    served). report_data_issue needs a GitHub App, faked here."""
    import asyncio

    from fastmcp import Client

    from legumista_agent import tools_report
    from legumista_agent.mcp_server import build_server
    toolset, allow_report = config
    real = tools_report._app_configured
    tools_report._app_configured = lambda: True
    try:
        server = build_server(toolset=toolset, allow_report=allow_report)
    finally:
        tools_report._app_configured = real

    async def collect():
        async with Client(server) as c:
            return {t.name: t.description or "" for t in await c.list_tools()}
    return asyncio.run(collect())


@pytest.mark.parametrize("config", CONFIGS, ids=lambda c: "-".join(map(str, c)))
def test_descriptions_fit_and_name_only_served_tools(config):
    """Per-tool detail lives in the descriptions, so they must survive a client's cut
    (Claude Code: 4,096 characters for a tool loaded upfront) and must not send the model
    to a tool this server does not serve."""
    import re
    served = _served(*config)
    every = _all_tool_names()
    for name, text in _served_descriptions(config).items():
        assert len(text) <= CLIENT_CUT_CHARS, f"{name}'s description is {len(text)} chars"
        named = {t for t in every if re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", text)}
        assert named <= served, f"{name}'s description names unserved {named - served}"


def test_template_markers_name_only_real_tools():
    from legumista_agent.toolsets import template_tool_names
    unknown = template_tool_names(_template()) - _all_tool_names()
    assert not unknown, f"the template's markers name tools that do not exist: {unknown}"


def test_capabilities_name_only_real_tools():
    from legumista_agent.toolsets import CAPABILITIES
    unknown = {tool for tool, _ in CAPABILITIES.values()} - _all_tool_names()
    assert not unknown, f"capabilities name tools that do not exist: {unknown}"


def test_without_the_outside_tools_the_instructions_point_to_other_connectors():
    """A toolset without the literature and NCBI tools still says what to carry to them,
    and from where, without naming tools this server lacks."""
    from legumista_agent.toolsets import render
    lis_only = {n for n in _served("public", False)
                if n.startswith(("lis_", "mine_")) or n in (
                    "verify_ids", "samtools", "bcftools", "fasta_fetch", "tabix_query",
                    "extract_features", "jbrowse_link", "gcv_link")}
    text = render(_template(), lis_only)
    assert "another connector's DOI lookup" in text
    assert "another connector's NCBI Gene search" in text
    for gone in ("paper_search", "read_paper",
                 "ncbi_entrez", "ncbi_datasets", "## Literature", "## NCBI"):
        assert gone not in text, gone
