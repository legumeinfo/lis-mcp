#!/usr/bin/env python3
"""FastMCP server — legumista's entire product surface.

Serves the LIS Data Store catalog (lis_find/lis_files/lis_gene/lis_synteny), InterMine
queries against the LIS mines, scholarly search and read_paper, NCBI datasets + EDirect, and the pysam genomics suite, so any MCP-speaking client (Claude
Desktop, Claude Code, an IDE, another agent) can drive them. There is no general web
search or URL fetch: clients bring their own. Which tools are served is a toolset,
`public` or `full` (see `toolsets`), and the instructions are rendered to match.

Every tool is modelled as a `legumista_agent.tool.Tool` (name + JSON-schema parameters +
read-only flag + async `run(args) -> str`). This module bridges each one to a FastMCP
`Tool` subclass whose `run` calls back into the legumista handler and wraps the text
result in a spec-compliant `ToolResult` (a single text content block). The tool's
`read_only`, `destructive` and `open_world` fields become the MCP `readOnlyHint`,
`destructiveHint` and `openWorldHint` annotations, all three always set explicitly.

`fastmcp` is imported inside `build_server` (not at module top) so merely importing this
module stays cheap until you actually serve. The server is started via `legumista mcp`.
"""

import json
import logging
import os


# Registry mapping tool name -> the legumista async handler. Kept module-level (not a
# field on the pydantic FastMCP Tool model) so the bridge subclass stays a plain schema
# carrier and the handler lookup can't collide with pydantic's field machinery.
_HANDLERS: dict = {}


def _normalize_params(schema: dict) -> dict:
    """Guarantee a well-formed `{"type":"object","properties":{...}}` envelope with
    `additionalProperties:false` — the same normalization `Tool.to_openai()` applies for
    reliable function calling, so the MCP-advertised schema matches the agent's."""
    params = dict(schema or {})
    params.setdefault("type", "object")
    params.setdefault("properties", {})
    params.setdefault("additionalProperties", False)
    return params


_log = logging.getLogger(__name__)

# The title each client shows for a tool, and both directories list. Without one,
# FastMCP derives "Ncbi Datasets" or "Lis Find" from the name. Every tool needs an entry:
# a test checks it.
TITLES = {
    "lis_find": "Find LIS collections",
    "lis_files": "LIS collection record and files",
    "lis_gene": "Look up an LIS gene",
    "lis_synteny": "Synteny between LIS assemblies",
    "lis_gene_function": "Curated gene functions",
    "mine_gene": "Gene records in the LIS mines",
    "mine_gene_symbol": "Gene name to gene IDs",
    "mine_gene_family_members": "Gene family members",
    "mine_gene_description": "Find genes by description",
    "mine_search": "LIS mine keyword search",
    "mine_trait": "Trait QTLs and GWAS",
    "mine_marker_position": "Marker positions",
    "read_region": "Read a file at a locus",
    "samtools": "samtools (alignments)",
    "bcftools": "bcftools (variants)",
    "tabix_index": "Index a file (bgzip and tabix)",
    "extract_features": "Extract gene sequences",
    "jbrowse_link": "JBrowse genome browser link",
    "gcv_link": "Genome Context Viewer link",
    "paper_search": "Search the literature",
    "read_paper": "Read a paper",
    "verify_ids": "Verify identifiers",
    "ncbi_datasets": "NCBI genome assemblies",
    "ncbi_entrez": "NCBI Entrez search",
    "report_data_issue": "Report an LIS data issue",
}
_JSON_TYPE = {str: "text", bool: "true/false", int: "an integer", float: "a number",
              list: "a list", dict: "an object", type(None): "null"}
_SCHEMA_TYPE = {"string": "text", "integer": "an integer", "number": "a number",
                "boolean": "true or false", "array": "a list", "object": "an object"}


def _coerce_scalars(args: dict, props: dict) -> dict:
    """Numbers and booleans sent as strings ("10", "true"), as some clients send them,
    become what the schema asks for. Nothing else is guessed: a string where a list is
    wanted could be one item or a whole command line, so that is reported instead."""
    out = dict(args)
    for key, value in args.items():
        want = (props.get(key) or {}).get("type")
        if not isinstance(value, str):
            continue
        text = value.strip()
        try:
            if want == "integer" and text.lstrip("-").isdigit():
                out[key] = int(text)
            elif want == "number":
                out[key] = float(text)
            elif want == "boolean" and text.lower() in ("true", "false"):
                out[key] = text.lower() == "true"
        except ValueError:
            pass
    return out


def _argument_problems(name: str, validator, args: dict) -> list:
    """What is wrong with the arguments, in words a model can act on. Missing required
    arguments are left to the tool, whose own message says what the argument is for."""
    props = validator.schema.get("properties") or {}
    problems = []
    for err in sorted(validator.iter_errors(args), key=lambda e: list(e.path)):
        where = "".join(f"[{p}]" if isinstance(p, int) else (f".{p}" if i else p)
                        for i, p in enumerate(err.path))
        if err.validator == "required" and not err.path:
            continue
        if err.validator == "additionalProperties" and not err.path:
            extra = sorted(set(args) - set(props))
            problems.append(f"{name} takes no argument {', '.join(map(repr, extra))}; "
                            f"its arguments are {', '.join(props) or 'none'}")
        elif err.validator == "type":
            want = err.validator_value
            want = " or ".join(_SCHEMA_TYPE.get(w, w) for w in
                               (want if isinstance(want, list) else [want]))
            got = _JSON_TYPE.get(type(err.instance), type(err.instance).__name__)
            problems.append(f"'{where or 'arguments'}' must be {want}, not {got} "
                            f"({json.dumps(err.instance)[:60]})")
        elif err.validator == "enum":
            problems.append(f"'{where}' must be one of {', '.join(map(str, err.validator_value))}"
                            f" (got {json.dumps(err.instance)[:60]})")
        else:
            problems.append(f"'{where or 'arguments'}': {err.message[:200]}")
    return problems[:4]


def _guarded(tool):
    """The handler the server runs for a tool: arguments checked against the tool's own
    schema first, so a wrongly typed argument gets a reply naming it rather than a Python
    error, and anything the tool did not anticipate becomes a plain error reply, logged
    with its traceback here. Both reviews ask for errors a user can act on."""
    from jsonschema import Draft202012Validator

    from .results import fail

    validator = Draft202012Validator(_normalize_params(tool.parameters))
    props = validator.schema.get("properties") or {}

    async def run(arguments):
        if not isinstance(arguments, dict):
            return fail(f"error: {tool.name} takes an object of named arguments.")
        args = _coerce_scalars(arguments, props)
        problems = _argument_problems(tool.name, validator, args)
        if problems:
            return fail("error: " + "; ".join(problems) + ". Nothing was run; correct "
                        "the call and try again.")
        try:
            return await tool.run(args)
        except Exception as exc:  # noqa: BLE001 - every failure becomes a reply
            _log.exception("tool %s failed", tool.name)  # arguments are not logged
            return fail(f"error: {tool.name} failed unexpectedly ({type(exc).__name__}: "
                        f"{str(exc)[:200]}). This is a fault in Legumista, not a finding "
                        "about the data: tell the user, and do not read it as absence.")
    return run


def annotations_for(tool) -> dict:
    """The MCP tool annotations for a legumista `Tool`: all three hints, set explicitly,
    as both the Anthropic and OpenAI directories require. A tool that cannot write is
    never destructive."""
    read_only = bool(tool.read_only)
    return {"title": TITLES[tool.name], "readOnlyHint": read_only,
            "destructiveHint": (not read_only) and bool(tool.destructive),
            "openWorldHint": bool(tool.open_world)}


def _make_bridge_class():
    """Build the FastMCP Tool subclass lazily (needs fastmcp imported first)."""
    # From the `fastmcp.tools` package root: fastmcp 4.0 removed `fastmcp.tools.tool`.
    from fastmcp.tools import Tool as FastMCPTool, ToolResult
    from mcp.types import TextContent

    from .results import coerce

    class _BridgeTool(FastMCPTool):
        """A FastMCP tool that delegates execution to a legumista `Tool.run` handler."""

        async def run(self, arguments: dict) -> ToolResult:
            out = coerce(await _HANDLERS[self.name](arguments or {}))
            content = [TextContent(type="text", text=out.text)]
            # A failure is flagged on the result, not raised: no traceback in the log,
            # and the model sees our text (the SDK masks an exception's own message).
            return ToolResult(content=content, is_error=out.is_error)

    return _BridgeTool


def served_tools(toolset: str = "full", *, allow_report: bool = False) -> list:
    """The legumista `Tool`s a server with these settings serves, in registration order.
    The toolset alone decides writes: `full` writes into the workspace, `public` never
    does. Raises ValueError for an unknown toolset."""
    from . import toolsets
    from .tools_browser import browser_tools
    from .tools_extract import extract_tools
    from .tools_function import function_tools
    from .tools_lis import lis_tools
    from .tools_mine import mine_tools
    from .tools_native import native_tools
    from .tools_pysam import bio_tools
    from .tools_report import report_tools
    from .tools_verify import verify_tools

    if toolset not in toolsets.TOOLSETS:
        raise ValueError(f"unknown toolset {toolset!r}")
    allow_write = toolsets.writes(toolset)
    return toolsets.select(
        native_tools(web_pages=toolset == "full") + lis_tools() + function_tools()
        + mine_tools()
        + bio_tools(allow_write=allow_write) + extract_tools(allow_write=allow_write)
        + browser_tools() + report_tools(allow_report=allow_report) + verify_tools(),
        toolset)


def build_server(name: str = "legumista", *, toolset: str = "full",
                 allow_report: bool = False):
    """Assemble a FastMCP server exposing one of legumista's toolsets.

    Returns the `FastMCP` instance (not yet running). `toolset` is `full` (default:
    every tool, writing into the workspace) or `public` (the fixed, read-only set the
    hosted server serves; see `toolsets`). The MCP server has no permission gate, so the
    toolset is the sole control over writes: in `public` the genomics tools' write
    operations fail closed, only read subcommands run, and `tabix_index`, which only
    writes, is not served. Every tool is registered with its name, its description
    (rendered for the tools served, like the instructions), its JSON-schema parameters,
    and all three MCP hints (see `annotations_for`)."""
    import fastmcp
    from fastmcp import FastMCP

    import config
    from . import toolsets

    tools = served_tools(toolset, allow_report=allow_report)
    served = [tool.name for tool in tools]
    # Tool replies name their follow-ups ("-> read_paper") only if they are served.
    toolsets.set_served(served)

    Bridge = _make_bridge_class()
    # The native-tools usage doctrine (prompts/tools_native.md) doubles as server-level
    # `instructions` — client-facing guidance on how to use the toolset. Falls back to a
    # one-liner when the project ships no such prompt.
    spec = config.tools_spec()
    instructions = toolsets.render(spec, served) if spec else (
        "Legume genomics and literature tools: the LIS Data Store catalog, InterMine "
        "queries, scholarly search and full-text read, NCBI datasets & EDirect, and a "
        "read-only samtools/bcftools/tabix suite.")
    # The full toolset appends the catalog map (~1,700 tokens): every species, its names
    # and its counts per type, so exploratory questions cost no call and absence is
    # visible. It comes last, so a client that cuts the instructions short (Claude Code at
    # 4,096 characters unless CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH raises it) loses only
    # the map. The public toolset omits it: `lis_find` with no arguments returns the same
    # map in one call, in every client. Omitted without a catalog, so the instructions
    # never advertise knowledge the server does not have.
    from .tools_catalog import catalog_map
    resident_map = catalog_map() if toolset == "full" else ""
    if resident_map:
        instructions = f"{instructions}\n\n---\n\n{resident_map}"

    # No `subscriptions/listen` streams (on by default since fastmcp 4.2.5): each would
    # hold a connection open for a client's whole stay, and nothing here ever changes the
    # tool list. Clients are told listChanged=false. FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN,
    # when set, still decides.
    if "FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN" not in os.environ:
        fastmcp.settings.enable_subscriptions_listen = False

    server = FastMCP(name=name, instructions=instructions)

    # Hints are honest on every deployment. The public toolset serves only tools that
    # cannot write, so its users are not prompted.
    _HANDLERS.clear()
    for tool in tools:
        _HANDLERS[tool.name] = _guarded(tool)
        server.add_tool(Bridge(
            name=tool.name,
            title=TITLES[tool.name],
            description=toolsets.render(tool.description, served).strip(),
            parameters=_normalize_params(tool.parameters),
            annotations=annotations_for(tool),
        ))
    return server


def serve(transport: str = "stdio", host: str = "127.0.0.1", port: int = 8000,
          show_banner: bool = False, *, toolset: str = "full",
          allow_report: bool = False, log=None) -> None:
    """Build and run the server (blocking). `transport` is 'stdio' (default; how MCP
    clients spawn a server) or 'http' (a long-running HTTP endpoint on host:port).
    `toolset` is as in `build_server`; the CLI picks its default.

    Three things happen before the server starts, in this order for a reason:

    1. **The catalog is resolved** (pinned file, cache, or a download). It must come
       first because `build_server` projects the resident map into the server's
       `instructions`, and instructions are sent once at initialize.
    2. **The server is built**, with whatever catalog step 1 produced.
    3. **Refresh is armed** — the webhook (HTTP only, and only with a secret set) and the
       background poller, both of which hot-swap the catalog in place afterwards.
    """
    from . import catalog_source, tools_catalog, webhook

    log = log or (lambda _msg: None)

    report = tools_catalog.startup()
    detail = report.get("detail") or ""
    log(f"[*] catalog: {report.get('status')}" + (f" — {detail}" if detail else ""))
    if report.get("stamp"):
        log(f"    {report['stamp']}")

    server = build_server(toolset=toolset, allow_report=allow_report)

    if transport != "stdio":
        webhook.register(server, refresh_fn=tools_catalog.refresh, log=log)

    if tools_catalog.is_pinned():
        log("[*] catalog polling: off (LEGUMISTA_CATALOG_PATH pins a local catalog)")
    elif catalog_source.start_poller(tools_catalog.refresh, log=log):
        hours = catalog_source.poll_interval() / 3600
        log(f"[*] catalog polling: every {hours:g}h (conditional GET)")

    if transport == "stdio":
        server.run(transport="stdio", show_banner=show_banner)
    else:
        server.run(transport=transport, host=host, port=port, show_banner=show_banner,
                   **http_options(server, log))


DEFAULT_SESSION_IDLE_TIMEOUT = 7 * 24 * 3600


def session_idle_timeout() -> float | None:
    """Seconds a handshake-era HTTP session may sit idle before the server drops it:
    LEGUMISTA_SESSION_IDLE_TIMEOUT, default 7 days; 'none' or 0 keeps sessions until the
    client deletes them or the server restarts. The MCP SDK's own default is 30 minutes,
    which would make a client that pauses for lunch reconnect. A session with a request
    running or its GET stream open is never idle. Sessionless 2026-07-28 clients are
    not affected."""
    raw = os.environ.get("LEGUMISTA_SESSION_IDLE_TIMEOUT", "").strip().lower()
    if not raw:
        return float(DEFAULT_SESSION_IDLE_TIMEOUT)
    if raw in ("none", "off", "0"):
        return None
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(f"LEGUMISTA_SESSION_IDLE_TIMEOUT={raw!r} is not a number of "
                         "seconds or 'none'") from None
    if value < 0:
        raise SystemExit("LEGUMISTA_SESSION_IDLE_TIMEOUT must not be negative")
    return value


def http_options(server, log) -> dict:
    """What an HTTP server adds for operators: `GET /health` for the container's probe,
    one `[req]` line per request (see `request_log`) in place of uvicorn's access log,
    and the session idle timeout. Returns the keyword arguments for `FastMCP.run`."""
    import fastmcp
    from starlette.middleware import Middleware
    from starlette.responses import JSONResponse

    from .request_log import HEALTH_PATH, RequestLogMiddleware

    @server.custom_route(HEALTH_PATH, methods=["GET"])
    async def health(_request):                  # noqa: ANN001 - starlette Request
        return JSONResponse({"status": "ok"})

    # `run` takes no idle timeout; `http_app` reads this setting when it is given none.
    timeout = session_idle_timeout()
    fastmcp.settings.http_session_idle_timeout = timeout
    log(f"[*] request log: on ([req] lines); health check: GET {HEALTH_PATH}; idle "
        f"sessions: " + ("kept until deleted" if timeout is None
                         else f"dropped after {timeout / 86400:g} days"))
    return {"middleware": [Middleware(RequestLogMiddleware, log=log)],
            "uvicorn_config": {"access_log": False}}
