"""lis_mcp — the Legume Information System (LIS) MCP server: the tools it serves, and
the bridge.

  cli.py              the `lis-mcp` command:    transport, toolset, workspace root
  config.py           environment-driven settings: workspace, contact email, User-Agent,
                      deployment, the instructions file
  instructions.md     the server's `instructions`, rendered per toolset by toolsets.render
  mcp_server.py       the FastMCP bridge: assembles every family below and serves it
  toolsets.py         the public and full toolsets; served-set-aware instructions and hints
  tool.py             the Tool interface every tool is built from (name, description,
                      JSON-schema parameters, read_only flag, async run, MCP hint fields)

  results.py          result conventions: fail/ToolOutput, count_phrase, source reports,
                      the MAX_CHARS cap
  contract.py         what each tool's structured result may hold: the one source of the
                      schemas/ it generates (python -m lis_mcp.contract)
  packets.py          records what a call established and makes the structured result from
                      it: paging, size limit, validation, minimal errors
  records.py          the records and sources tools share: genes, collections, taxa, papers
  net.py              outbound HTTP through the SSRF guard (_get, _get_bytes, _get_doc)
  workspace.py        the sandbox every local file argument is resolved through
  egress_proxy.py     the loopback proxy that keeps htslib's own HTTP off non-public hosts
  catalog_source.py   where catalog.json comes from (pinned file, cache, download) and the
                      background poller
  request_log.py      one [req] line per HTTP request, and the daily log files
  pages.py            /privacy-policy, /terms-of-service; MCP or a redirect at /
  pubstatus.py        a DOI's existence and retraction status (Crossref, then doi.org)
  genes.py            gene selectors: IDs, a region, a family or NCBI Gene IDs, and
                      translate_to between annotations

  tools_catalog.py    the resident LIS catalog: the CatalogController the lis_* tools
                      read through, and the survey views lis_find answers with
  tools_lis.py        lis_find, lis_files, lis_gene, lis_synteny
  tools_function.py   lis_gene_function, from the LIS Gene Function Registry
  tools_mine.py       the mine_* tools: PathQueries against LegumeMine and the genus mines
  tools_literature.py paper_search and read_paper (OpenAlex, Crossref, Europe PMC,
                      Unpaywall)
  tools_ncbi.py       ncbi_datasets and ncbi_entrez (NCBI's datasets program and EDirect)
  tools_pysam.py      samtools, bcftools, read_region, tabix_index
  _pysam_worker.py    the child process each htslib operation runs in
  htslib_text.py      what samtools, bcftools and tabix files print, as typed rows
  tools_extract.py    extract_features: strand-correct sequence for a gene list
  tools_browser.py    jbrowse_link and gcv_link
  tools_verify.py     verify_ids: a draft's identifiers checked against their sources
  tools_report.py     report_data_issue (full toolset, with --allow-report only)

The full toolset (the default over stdio) writes into the workspace; the public toolset
(the default over HTTP) never writes. There is no separate write flag. Only the genomics
dispatchers, tabix_index and extract_features act on it.

The server was called Legumista until 2026-12, and its settings were LEGUMISTA_*. Each
old name still works when its LIS_MCP_* counterpart is unset (see _adopt_legacy_env).
"""
import os


def _adopt_legacy_env(environ=os.environ) -> list:
    """Copy each LEGUMISTA_<X> into LIS_MCP_<X> where the new name is unset; returns the
    names copied. Runs on import, before any module reads its settings, so deployments
    whose .env still uses the old names keep working, and child processes (the htslib
    workers) inherit the new names."""
    adopted = []
    for key in list(environ):
        if key.startswith("LEGUMISTA_"):
            new = "LIS_MCP_" + key[len("LEGUMISTA_"):]
            if new not in environ:
                environ[new] = environ[key]
                adopted.append(key)
    return adopted


LEGACY_ENV = _adopt_legacy_env()
