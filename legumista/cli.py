#!/usr/bin/env python3
"""`legumista` — command-line entry point for the legumista MCP server.

One command, `legumista mcp`, which serves the legume-genomics toolset over the Model
Context Protocol. There is no project, config file, or working directory to set up: the
server downloads the collection catalog at startup and caches it (or reads the file
LEGUMISTA_CATALOG_PATH pins).

    legumista mcp                          # stdio, full toolset (writes)
    legumista mcp -t http --port 8000      # HTTP, public toolset (read-only)
    legumista mcp -t http --toolset full   # HTTP, every tool (writes)
    legumista mcp --allow-report           # full toolset: also serve report_data_issue

The toolset defaults to `public` over HTTP and `full` over stdio; LEGUMISTA_TOOLSET or
--toolset overrides it. It alone decides writes: the full toolset writes into the
workspace, the public one never does.
"""

import os
import sys

import typer

app = typer.Typer(
    add_completion=False,
    help="Serve legume-genomics, literature and NCBI tools over MCP.",
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _out(msg: str) -> None:
    print(msg, flush=True)


@app.callback()
def _root() -> None:
    """Typer collapses a single-command app into a bare `legumista [OPTIONS]`. This
    no-op callback keeps `mcp` addressable as a subcommand, which is what every existing
    client config and the container ENTRYPOINT invoke."""


@app.command()
def mcp(
    transport: str = typer.Option("stdio", "--transport", "-t",
        help="Transport: 'stdio' (default; how MCP clients spawn a server) or 'http'."),
    host: str = typer.Option("127.0.0.1", help="Bind host (http transport only)."),
    port: int = typer.Option(8000, help="Bind port (http transport only)."),
    root: str = typer.Option(None, "--root", "-C", metavar="DIR",
        help="Directory local file arguments are confined to. Default: the launch "
             "directory. Only matters for the genomics tools' file paths."),
    toolset: str = typer.Option(None, "--toolset", metavar="public|full",
        help="Which tools to serve. 'public': the fixed, read-only set the hosted server "
             "serves. 'full': every tool, writing into the workspace (samtools sort/index, "
             "bcftools call, tabix_index, large extract_features output). Default: "
             "LEGUMISTA_TOOLSET, else 'public' over http and 'full' over stdio."),
    allow_report: bool = typer.Option(
        False, "--allow-report",
        help="Serve report_data_issue, which files data defects as GitHub issues. Full "
             "toolset only; also needs a GitHub App (LEGUMISTA_GITHUB_APP_ID and "
             "_KEY_FILE). Off by default."),
):
    """Start a spec-compliant FastMCP server exposing legumista's tools: the LIS Data
    Store catalog (lis_find/lis_files/lis_gene/lis_synteny),
    InterMine queries against the LIS mines, scholarly search and read_paper, NCBI
    datasets + EDirect, and the pysam genomics suite (samtools, bcftools,
    read_region, tabix_index)."""
    if transport not in ("stdio", "http"):
        _err(f"[!] unknown transport {transport!r} — use 'stdio' or 'http'.")
        raise typer.Exit(1)
    # config reads LEGUMISTA_HOME at import time, so set it before the import below.
    if root:
        os.environ["LEGUMISTA_HOME"] = os.path.abspath(root)

    from legumista import toolsets
    from legumista.mcp_server import serve

    try:
        toolset = toolsets.resolve(toolset, transport)
    except SystemExit as exc:
        _err(f"[!] {exc}")
        raise typer.Exit(1)
    if toolset == "public" and allow_report:
        _err("[!] report_data_issue is not in the public toolset: drop --allow-report, "
             "or serve --toolset full.")
        raise typer.Exit(1)
    writes = toolsets.writes(toolset)

    # stdio speaks the protocol on stdout, so status must go to stderr to avoid
    # corrupting the JSON-RPC stream; http is a plain server, so stdout is fine.
    log = _err if transport == "stdio" else _out
    log(f"[*] legumista MCP server (transport={transport}"
        + (f", http://{host}:{port}/mcp" if transport == "http" else "")
        + f", toolset={toolset}"
        + (", writes ENABLED" if writes else ", read-only")
        + (", issue reports ENABLED" if allow_report else "") + ") …")
    if transport == "http" and writes:
        log("[!] the full toolset writes, and over HTTP every client of this server "
            "shares one workspace and can read or replace the others' files. Serve the "
            "public toolset if other people can reach it.")
    try:
        serve(transport=transport, host=host, port=port, toolset=toolset,
              allow_report=allow_report, log=log)
    except KeyboardInterrupt:
        log("[*] stopped.")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
