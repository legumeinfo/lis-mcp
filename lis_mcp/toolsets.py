"""Toolsets, and the served-set-aware wording of the instructions and tool replies.

Two toolsets:

- **public**: the fixed set the hosted server (mcp.legumeinfo.org) serves and the
  Anthropic and OpenAI directory listings describe. Every tool in it is read-only. It is
  an allowlist, so a tool added to the codebase is not public until its name is added
  here, deliberately, in review.
- **full**: everything, writing into the workspace. For a local or self-hosted server,
  where the workspace is the user's own; new and experimental tools live here.

The toolset is the only thing that decides writes: there is no separate write flag.

The instructions (`instructions.md`) and the hints tool replies carry ("->
read_paper") must name only tools the server actually serves, or the model is sent
to a dead end. Both are written against *capabilities*: a slot such as `{{lit.doi}}`
renders as the tool's name when it is served and as a description of what to use from
another connector when it is not. `render` also keeps or drops lines and blocks by which
tools are served:

    a line ending in <!-- requires: a, b -->    kept only when every named tool is served
    a line ending in <!-- any: a, b -->         kept when at least one is served
    a line ending in <!-- unless: a -->         kept only when none is served

    <!-- requires: a, b -->                     the same three, for every line up to
    ...                                         <!-- end --> (blocks do not nest)
    <!-- end -->

`build_server` records what it served (`set_served`); until then every tool counts as
served, so a handler called directly (as the unit tests do) names its full set of
follow-ups.
"""

import contextvars
import os
import re
from contextlib import contextmanager

TOOLSETS = ("public", "full")

# The hosted server's toolset. Changing it changes what the directory listings describe:
# update docs/marketplace-submission.md and the listings' test cases with it.
PUBLIC_TOOLS = frozenset({
    # LIS Data Store
    "lis_find", "lis_files", "lis_gene", "lis_gene_function", "lis_synteny",
    "extract_features", "jbrowse_link", "gcv_link",
    # LIS mines
    "mine_search", "mine_gene_description", "mine_gene_symbol", "mine_gene",
    "mine_gene_family_members", "mine_trait", "mine_marker_position",
    # Reading inside LIS's indexed files (read subcommands only: public never writes)
    "samtools", "bcftools", "read_region",
    # Checking
    "verify_ids",
    # Literature and NCBI: no official hosted connector covers these as they are used
    # here (see docs/marketplace-submission.md). Candidates to move to full only.
    "paper_search", "read_paper",
    "ncbi_datasets", "ncbi_entrez",
})

# Tools that exist only in the full toolset. Listed so the instructions' tests can tell
# a tool the template must mention from a typo.
FULL_ONLY_TOOLS = frozenset({"tabix_index", "report_data_issue"})


def resolve(toolset: str | None, transport: str = "stdio") -> str:
    """The toolset to serve: the argument, else LIS_MCP_TOOLSET, else `public` over
    HTTP (a server other people reach) and `full` over stdio (a server the user's own
    client spawns). Raises SystemExit on an unknown name."""
    value = (toolset or os.environ.get("LIS_MCP_TOOLSET") or "").strip().lower()
    if not value:
        return "public" if transport == "http" else "full"
    if value not in TOOLSETS:
        raise SystemExit(f"unknown toolset {value!r}: use one of {', '.join(TOOLSETS)}")
    return value


def writes(toolset: str) -> bool:
    """Whether a toolset's genomics tools may write into the workspace."""
    return toolset == "full"


def select(tools: list, toolset: str) -> list:
    """The tools a toolset serves, in their original order."""
    if toolset == "full":
        return list(tools)
    if toolset == "public":
        return [t for t in tools if t.name in PUBLIC_TOOLS]
    raise ValueError(f"unknown toolset {toolset!r}")


# --- what the running server serves -----------------------------------------------------

_served: frozenset | None = None
# The set for the call being answered. A process can hold two servers with different
# toolsets, and each one's replies must name its own tools.
_serving: contextvars.ContextVar = contextvars.ContextVar("serving", default=None)


def set_served(names) -> None:
    """Record the tool names the server serves (None: forget, treat all as served)."""
    global _served
    _served = None if names is None else frozenset(names)


@contextmanager
def serving(names):
    """Answer the calls inside as the server that serves `names`."""
    token = _serving.set(frozenset(names))
    try:
        yield
    finally:
        _serving.reset(token)


def is_served(name: str) -> bool:
    served = _serving.get()
    served = _served if served is None else served
    return served is None or name in served


# --- capabilities -----------------------------------------------------------------------

# A capability's tool, and what to say when that tool is not served. The wording sends
# the model to the client's other connectors without naming their tools, which this
# server cannot see and which change without notice.
CAPABILITIES: dict[str, tuple[str, str]] = {
    "lit.search": ("paper_search", "another connector's literature search (OpenAlex, PubMed)"),
    "lit.doi": ("read_paper", "another connector's DOI lookup (OpenAlex, Crossref)"),
    "lit.fulltext": ("read_paper", "another connector's full-text reader"),
    "ncbi.assembly": ("ncbi_datasets", "another connector's NCBI assembly search"),
    "ncbi.sra": ("ncbi_entrez", "another connector's SRA or Entrez search"),
    "ncbi.gene": ("ncbi_entrez", "another connector's NCBI Gene search"),
    "index": ("tabix_index", "The LIS MCP server run locally with the full toolset, which can "
                             "build indexes"),
}


def ref(cap: str, served_text: str | None = None) -> str:
    """How to name a capability: `served_text` (default: the tool's name in backticks)
    when its tool is served, otherwise the description of what to use instead."""
    tool, absent = CAPABILITIES[cap]
    if is_served(tool):
        return served_text if served_text is not None else f"`{tool}`"
    return absent


def hint(*caps: str) -> str:
    """A tool reply's pointer to its follow-ups, `->` style: the served tools' bare names
    joined by ' / ', or, when none is served, the first capability's description."""
    # Deduplicated: two capabilities can be one tool (read_paper looks a DOI up and
    # reads its text), and "read_paper / read_paper" would read as two steps.
    names = list(dict.fromkeys(CAPABILITIES[c][0] for c in caps
                               if is_served(CAPABILITIES[c][0])))
    return " / ".join(names) if names else CAPABILITIES[caps[0]][1]


# --- rendering the instructions ---------------------------------------------------------

_SLOT = re.compile(r"\{\{\s*([a-z]+\.[a-z]+)\s*\}\}")
_MARK = re.compile(r"<!--\s*(requires|any|unless)\s*:\s*([^>]*?)\s*-->")
_END = re.compile(r"^\s*<!--\s*end\s*-->\s*$")


def _keep(kind: str, names: list, served) -> bool:
    hits = [n in served for n in names]
    return all(hits) if kind == "requires" else any(hits) if kind == "any" else not any(hits)


def render(template: str, served) -> str:
    """The instructions for a server serving `served` (an iterable of tool names). Raises
    ValueError on a malformed template (unknown slot, nested or unclosed block), so a
    template mistake fails the tests rather than reaching a client."""
    served = frozenset(served)
    out, block = [], None          # block: (kind, names) while inside one
    for number, line in enumerate(template.splitlines(), 1):
        if _END.match(line):
            if block is None:
                raise ValueError(f"line {number}: <!-- end --> without a block")
            block = None
            continue
        mark = _MARK.search(line)
        if mark and line.strip() == mark.group(0):             # a block opener
            if block is not None:
                raise ValueError(f"line {number}: blocks do not nest")
            block = (mark.group(1), _names(mark.group(2)))
            continue
        if block is not None and not _keep(*block, served):
            continue
        if mark:                                               # a line marker
            if not _keep(mark.group(1), _names(mark.group(2)), served):
                continue
            line = (line[:mark.start()] + line[mark.end():]).rstrip()
        out.append(_SLOT.sub(lambda m: _slot(m.group(1), served, number), line))
    if block is not None:
        raise ValueError("a block is not closed with <!-- end -->")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"


def _names(raw: str) -> list:
    return [n.strip() for n in raw.split(",") if n.strip()]


def _slot(cap: str, served: frozenset, number: int) -> str:
    if cap not in CAPABILITIES:
        raise ValueError(f"line {number}: unknown slot {{{{{cap}}}}}")
    tool, absent = CAPABILITIES[cap]
    return f"`{tool}`" if tool in served else absent


def template_tool_names(template: str) -> set:
    """Every tool name a template's markers name: they must all be real tools."""
    return {n for m in _MARK.finditer(template) for n in _names(m.group(2))}
