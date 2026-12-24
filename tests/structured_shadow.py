"""Every tool call the suite makes is also checked as a structured result.

The tests call handlers directly and read their text. `install` wraps each tool's handler
so the same call, with the same fixtures, is recorded and finished as the server would
finish it, and fails the test when the packet is not valid against the tool's released
schema and the rules in `packets.check`, or when a path records nothing. A new code path
is therefore covered by whatever test already exercises its text.
"""
import functools
import inspect
from importlib import import_module

from lis_mcp import contract, packets
from lis_mcp.results import coerce

# module -> {handler: tool}. A handler shared by two tools names the tool in its first
# argument.
HANDLERS = {
    "tools_lis": {"_find": "lis_find", "_files": "lis_files", "_gene": "lis_gene",
                  "_synteny": "lis_synteny"},
    "tools_function": {"_search": "lis_gene_function"},
    "tools_mine": {"_mine_gene": "mine_gene", "_gene_symbol": "mine_gene_symbol",
                   "_gene_family_members": "mine_gene_family_members",
                   "_gene_search": "mine_gene_description", "_keyword_search": "mine_search",
                   "_mine_trait": "mine_trait", "_marker_position": "mine_marker_position"},
    "tools_literature": {"_paper_search": "paper_search", "_read_paper": "read_paper"},
    "tools_ncbi": {"_ncbi_datasets": "ncbi_datasets", "_ncbi_entrez": "ncbi_entrez"},
    "tools_verify": {"_verify": "verify_ids"},
    "tools_pysam": {"_dispatch": None, "_read_region": "read_region",
                    "_tabix_index": "tabix_index"},
    "tools_extract": {"_extract": "extract_features"},
    "tools_browser": {"_jbrowse_link": "jbrowse_link", "_gcv_link": "gcv_link"},
    "tools_report": {"_report": "report_data_issue"},
}
PACKETS = []          # (tool, packet) of the running test, newest last
SEEN = set()          # (tool, mode) of every packet that is not an error, all session long
_BINDINGS = {}


def last(tool=None) -> dict:
    """The newest packet, of `tool` when named."""
    return next(p for t, p in reversed(PACKETS) if tool in (None, t))


def binding(tool, toolset="full"):
    if (tool, toolset) not in _BINDINGS:
        _BINDINGS[tool, toolset] = packets.load([tool], toolset)[tool]
    return _BINDINGS[tool, toolset]


def _check(tool, rec, result):
    packet = packets.finish(rec, coerce(result), binding(tool))
    codes = {d["code"] for d in packet["diagnostics"]}
    assert "contract.violation" not in codes, \
        f"{tool} has no valid structured result here: {rec.broken or rec.problem}"
    assert not rec.rejected, f"{tool} recorded facts its schema refuses: {rec.rejected}"
    PACKETS.append((tool, packet))
    if packet["outcome"] != "error":
        SEEN.add((tool, packet["query"]["mode"]))


def _wrap(fn, tool):
    def name(args):
        return tool or args[0]

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def run(*args, **kwargs):
            if packets.active():
                return await fn(*args, **kwargs)
            with packets.recording(name(args)) as rec:
                result = await fn(*args, **kwargs)
            _check(name(args), rec, result)
            return result
    else:
        @functools.wraps(fn)
        def run(*args, **kwargs):
            if packets.active():
                return fn(*args, **kwargs)
            with packets.recording(name(args)) as rec:
                result = fn(*args, **kwargs)
            _check(name(args), rec, result)
            return result
    return run


def unseen() -> list:
    """Modes a contract declares that no test produced."""
    return sorted(f"{tool} {mode}" for tool, (modes, _) in contract.MODES.items()
                  for mode in modes.split() if (tool, mode) not in SEEN)


def install(monkeypatch):
    PACKETS.clear()
    for module, handlers in HANDLERS.items():
        mod = import_module(f"lis_mcp.{module}")
        for handler, tool in handlers.items():
            monkeypatch.setattr(mod, handler, _wrap(getattr(mod, handler), tool))
