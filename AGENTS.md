<!-- Repository guide for AI coding assistants and contributors. -->

# Legume Information System MCP Server — repository guide

**This is the Legume Information System (LIS) MCP server, for legume genomics.** It was
called Legumista until 2026-12; the old name survives only in the DSCensor branch
`legumista-interop`, the `legumista-fingerprint` marker in filed issues, and the
`LEGUMISTA_*` settings the package still accepts. It serves a resident snapshot (downloaded at startup) of the
[LIS Data Store](https://data.legumeinfo.org) catalog, InterMine queries against the LIS
mines, scholarly literature search and full-text read, NCBI datasets/EDirect, and a
samtools/bcftools/tabix suite — to any MCP-speaking client. `lis-mcp` is the only
command. [`README.md`](README.md) covers connecting a client, [`docs/tools.md`](docs/tools.md)
the tools, [`docs/self-hosting.md`](docs/self-hosting.md) running and configuring a server,
and [`docs/structured-output.md`](docs/structured-output.md) the typed JSON results.

The repository used to also hold an agentic research pipeline (crawl → corpus → ideation)
that drove these same tools from an internal loop. That is gone; the tools now have
exactly one consumer, the MCP server. If you find a reference to `legumista research`, a
`legumista.yml` project file, a phase prompt, an agent loop or its permission gate, or
the old package names (`legumista_agent`, `legumista_assets`, `tools_native`), it is
stale — delete or update it.

## Layout

Everything is one package, `lis_mcp/`:

- `cli.py` — the `lis-mcp` entry point. One command, no subcommands.
- `config.py` — what the server needs: `WORKSPACE` (the sandbox root for local file
  arguments), `contact_email()` (the scholarly-API polite-pool mailto), `user_agent()`
  (every outbound request's User-Agent, carrying the version `pyproject.toml` sets),
  `deployment()`, and `tools_spec()` (the served MCP `instructions`). Environment-driven;
  no config file.
- `instructions.md` — the guidance served as the MCP server's `instructions`. Package
  data; editing it changes what every client is told.
- `tool.py` — the `Tool` dataclass every tool is built from (name, description,
  JSON-schema parameters, `read_only`, async `run(args)` returning `str` or
  `results.ToolOutput`, optional per-call `writes(args)` classifier).
- `mcp_server.py` — the FastMCP bridge. Assembles every family's tools and serves them,
  sending failures with `isError: true`.
- `toolsets.py` — the `public` and `full` toolsets, and the rendering of the
  instructions, descriptions and hints for the tools actually served.
- `request_log.py` — HTTP only: the `[req]` line per request, replacing uvicorn's
  access log, and with `LIS_MCP_LOG_DIR` the daily log files kept `LIS_MCP_LOG_DAYS`
  (default 14, the privacy policy's promise). `mcp_server.http_options` installs it,
  with `GET /health`, the pages below and the session idle timeout
  (`LIS_MCP_SESSION_IDLE_TIMEOUT`, default 7 days).
- `pages.py`, `pages/` — HTTP only: `/privacy-policy` and `/terms-of-service` rendered
  from the Markdown in `pages/` (package data; a page with its DRAFT banner is not
  served), and `RootRouter`, which serves MCP at `/` and sends browsers to the GitHub
  repository.
- `results.py` — result conventions every tool uses: `fail`, `count_phrase`,
  `SourceSummary`, and `_cap` (`LIS_MCP_TOOL_MAX_CHARS`).
- `contract.py`, `schemas/` — structured results: what each tool's may hold.
  `contract.py` is the one editable source; `python -m lis_mcp.contract` writes the schemas
  and their manifest (`--check` reports stale ones, and a test runs it).
- `packets.py` — a call's `Recording`, the `@projection` functions that fill it, and
  `finish`, which makes a valid structured result of it or a minimal error.
- `lis_ids.py` — the grammar of genome, annotation and gene IDs, as the patterns every module
  uses. Never write another: haplotype and point-release IDs broke the copies.
- `records.py` — the sources and identity fields tools share in structured results.
- `net.py` — outbound HTTP (`_get`, `_get_bytes`, `_get_doc`) through the SSRF guard
  (`_validate_url`).
- `workspace.py` — `_sandbox_path`, the guard on local file arguments.
- `pubstatus.py` — DOI retraction and existence status (Crossref, then doi.org).
- `tools_catalog.py` — owns the catalog (the `CatalogController` the LIS tools read
  through, the survey views `lis_find` answers with, and the catalog map).
- `catalog_source.py` — where `catalog.json` comes from: the published URL, the
  on-disk cache, conditional GETs, and the background poller.
- `genes.py` — gene selectors (`ids`, `region`, `family`, `translate_to`): a gene list
  by definition, resolved on every call; nothing is stored, so nothing needs a session.
  `translate_to` goes by locus, name or synonym, LegumeMine's pangene sets, then gene
  families.
- The tool families:
  - `tools_lis.py` — `lis_find`, `lis_files`, `lis_gene`, `lis_synteny`.
  - `tools_function.py` — `lis_gene_function`: the Gene Function Registry records the
    catalog carries (`gene_functions`), with families and pangene sets from LegumeMine.
  - `tools_mine.py` — the `mine_*` tools: InterMine PathQueries against LegumeMine and
    the genus mines, merged.
  - `tools_literature.py` — `paper_search`, `read_paper`.
  - `tools_ncbi.py` — `ncbi_datasets`, `ncbi_entrez` (NCBI's own CLIs).
  - `tools_verify.py` — `verify_ids`.
  - `tools_pysam.py` — `samtools`, `bcftools`, `read_region`, `tabix_index`.
  - `tools_extract.py` (`extract_features`), `tools_browser.py` (`jbrowse_link`,
    `gcv_link`), `tools_report.py` (`report_data_issue`, served only with
    `--allow-report` and a GitHub App; it authenticates only as that App).
- `htslib_text.py` — what samtools, bcftools and tabix files print, as typed rows.
- `_pysam_worker.py` — runs one htslib operation (a `samtools`/`bcftools` call, or a
  `read_region` read) in a child process for `tools_pysam` (standalone: stdlib + pysam
  only).
- `egress_proxy.py` — the loopback proxy every worker's HTTP goes through; refuses
  non-public destinations on every connection, redirect hops included.

Beside it:

- `compose.yaml` / `.env.example` — the deployment path: builds the image from the
  checkout and runs it as an HTTP server. `.env` is gitignored (it holds local
  settings, possibly secrets); the compose file is meant to be used unedited.
- **The catalog is not in this repository.** It is a build artifact of
  [LIS-autocontent](https://github.com/legumeinfo/LIS-autocontent)'s `populate-catalog`,
  published as a release asset and downloaded at startup (`LIS_MCP_CATALOG_URL`), then
  cached. `LIS_MCP_CATALOG_PATH` pins the server to a local file — useful offline. The
  pin is never discovered from the cwd or checkout root: by default those are the
  workspace the write tools can write into.

## Working in this repository

- **Every tool is a `Tool`.** Adding one means appending to the relevant `*_tools()`
  factory; the MCP server picks it up with no registration step. `read_only`,
  `destructive` and `open_world` become the MCP `readOnlyHint`, `destructiveHint` and
  `openWorldHint` annotations, all three always sent, so set them honestly: the Anthropic
  and OpenAI plugin directories review them. `open_world` is False only for a tool whose
  every request stays within the LIS Data Store, the LIS mines or the workspace.
- **Toolsets.** `toolsets.py` defines two: `public`, the fixed allowlist the hosted
  server serves and the Claude and ChatGPT directory listings describe, and `full`,
  everything. A new tool joins `full` only. Adding it to `PUBLIC_TOOLS` is a deliberate
  change, made in review with `docs/marketplace-submission.md`, because it changes what
  the listings describe; nothing that writes files or files issues goes there
  (`tabix_index` and `report_data_issue` are full-only). The toolset defaults to
  `public` over HTTP and `full` over stdio (`LIS_MCP_TOOLSET`, `--toolset`).
- **Read vs write.** Read-only is the default everywhere. Write-capable tools declare a
  per-call `writes(args)` classifier, because a dispatcher like `samtools` reads on `view`
  and writes on `sort`. The MCP server has no permission gate, so the toolset is the
  only control: `full` writes, `public` never does, and there is no separate write
  flag. In `public`, write subcommands fail closed — and those tools are then advertised
  as read-only, because they cannot write (`bio_tools` sets `read_only` from
  `toolsets.writes`). A tool that only writes, like `tabix_index`, is not served at all
  in `public`, and its handler refuses too. Hints are honest on every deployment: there is
  no override. `LIS_MCP_DEPLOYMENT=public` only makes `report_data_issue` file after the
  user confirms in the client's dialog. There is no general web search or URL fetch:
  `web_search` (it scraped search engines through `ddgs`) and `web_fetch` (any URL) were
  removed, because the Anthropic and OpenAI directories do not accept them; clients bring
  their own. For the dispatchers a read is
  an **allowlist** (`_SAM_SPEC`/`_BCF_SPEC` in `tools_pysam.py`: each read subcommand's
  side-effect-free options, from the bundled CLI source); anything not listed is a write.
  Never turn it back into a denylist of output flags — `view -U`, `fastq -1` and getopt
  abbreviations like `--out` all slipped past one.
- **Local paths are sandboxed.** Every local file argument passes `_sandbox_path`
  (`workspace.py`), which confines it to `config.WORKSPACE`, refuses dotfiles,
  secret-like names and the server's own catalog/cache, and rewrites to absolute. Its
  consumers are `tools_pysam` and `tools_extract`. Do not bypass it when adding a tool that takes a path.
  htslib's `##idx##` syntax hides a second path inside one token, so it is refused.
  Every htslib operation runs in a `_pysam_worker.py` child process, with a timeout, a
  file-size rlimit, and htslib's scratch directory as cwd, so a bare name the guard
  could not recognise as a path never resolves against the workspace or the launch
  directory. That cwd is keyed by the call's remote URLs (`_worker_cwd`), because htslib
  reuses a cached index by filename alone. **Never open a remote file with pysam in the server process:** libcurl
  follows redirects and resolves hosts itself, so only the egress proxy, which the
  workers' environment names, can keep it off private addresses.
- **No metadata HTTP to data.legumeinfo.org.** The `lis_*` tools answer metadata
  questions from `catalog.json`, never by crawling the store. What the server still reads
  there is *data*, each at a URL the catalog supplies:
  - whole files: an annotation's gene-models BED and synonym file (`lis_gene`, selectors),
    its gene family assignment files (`family` selectors, cross-species `translate_to`),
    synteny block files (`lis_synteny`), and a genome's `.fai` (the `ncbi` selector's
    sequence-length check);
  - indexed regions, through the htslib workers: GFF3 gene rows (gene span and
    description), protein FASTA indexes (protein length), and whatever `read_region`,
    `samtools`, `bcftools` and `extract_features` are asked to read.

  Keep it that way: a metadata question the catalog cannot answer is a catalog bug, to be
  fixed in LIS-autocontent.
- **A failure is not a finding.** Return `results.fail(...)` when a tool could not
  answer. Never catch an exception and fall through to an empty or "none found" answer.
  `grep -rn -A1 --include='*.py' -E '^\s*except\b.*:' lis_mcp/ | grep -E
  '^[^:]+-[0-9]+-\s*pass\s*$'` lists every swallowed exception. None of the four left
  stands in for an answer: the CA-bundle fallback in `tools_pysam.py` (a configuration
  default), the request log's (logging must never break a request), argument coercion in
  `mcp_server.py` (an uncoercible value is left as sent, for validation to report), and an
  article page that fails to parse partway (`tools_literature.py` keeps what it parsed).
- **Every tool has a structured result.** A new tool or mode needs its entry in
  `contract.py` and a `@projection` that records what the handler established, on every
  path that returns. Record facts from the data, never by parsing the reply or wrapping
  its text. Served tools without a contract, stale schemas, calls whose structured result
  is invalid and modes no test produces all fail the suite. It is off by default
  (`LIS_MCP_STRUCTURED_TOOLS`), and the text must not depend on it. The rules are in
  [`docs/structured-output.md`](docs/structured-output.md#changing-a-contract).
- **Never present a cap as a total.** Any list that can be truncated is described with
  `results.count_phrase`.
- **Names go through `resolve_taxon`.** No tool splits a taxon string by hand.
- **Model-facing text follows one standard**: see [Model-facing text](#model-facing-text).
- **Producers derive, consumers are dumb.** Anything that can be computed once at
  catalog-build time belongs in LIS-autocontent, not here — LIS-autocontent's output feeds
  other projects too, so deriving it here would duplicate the logic in the wrong place.
- **A refresh must never be able to take the tools down.** `tools_catalog.refresh()`
  downloads, validates, and builds a new controller *before* rebinding the live one; every
  failure path leaves the previous catalog serving. If you touch that ordering, the tests
  that guard it are `test_a_bad_publish_does_not_clobber_a_good_cache` and
  `test_a_failed_refresh_keeps_serving_the_previous_catalog`.
- **One command, one package.** `lis-mcp` (the only `[project.scripts]` entry, with no
  subcommands) starts the server — there is deliberately no separate server binary. The
  package is not on PyPI: local users run the image the `Dockerfile` builds, which also
  bakes in the NCBI CLIs and DSCensor, and `compose.yaml` runs it as a service (see
  `docs/self-hosting.md`). [`server.json`](server.json) lists the hosted server
  (`https://mcp.legumeinfo.org`) in the official MCP Registry as
  `org.legumeinfo/mcp`, a name proved by a DNS TXT record on `legumeinfo.org`.
  `tests/test_distribution.py` keeps these in sync — notably `server.json`'s version must track `pyproject.toml`, so bump
  both on a release.

## Model-facing text

A design decision, applying to everything a model reads: the served instructions, tool and
parameter descriptions, and tool output.

- **Purpose.** The server is an efficient means for AI models to help themselves, not a
  tutor. Assume a capable consumer that makes its own decisions. Supply what it cannot
  know (LIS's data, conventions and traps) and leave the reasoning to it.
- **Style.** Clear and terse. No explanations of general biology or bioinformatics, which
  a capable model already has.
- **Identifiers are written as patterns, never as real values**:
  `<abbrev>.<strain>.gnmN.annN.<name>`, `<contig>:<start>-<end>`, `LOC<number>`. A model
  copies what it is shown: real example IDs turned up in calls (a marker ID in 11 runs of
  questions about other things) and in answers (a made-up soybean ID built from a peanut
  example). A copied pattern fails visibly instead of returning a real but unrelated
  record, and no answer can leak into the tools through an example. Where a pattern cannot
  show a convention, show a fragment that is not a whole identifier (`glyma`, `Gm12`,
  `…annN.<rest>`). Other examples are legume ones (`Glycine max`, a soybean trait), never
  generic ones (Homo sapiens, E. coli, `chr1`), which distract.
- **Each kind of text has one place.** Claude Code cuts server instructions, and the
  description of a tool it loads upfront, at 4,096 characters (since 2.1.296; 2,048
  before), and a tool it loads through tool search at 16,384. With tool search, on by
  default, a session starts with only tool names and the instructions; a tool's
  description arrives when the model loads that tool, and search matches only the first
  4,096 characters of it.
  - `instructions.md`, served as `instructions`: only what spans tools. The
    Rules, how to move identifiers between LIS and other sources, the routing table (a
    row naming every tool), the LIS conventions a model cannot know, and how to read a
    result. The first three must fit in the first 4,096 characters; anything past them
    is lost in Claude Code, so each convention that governs a tool is in that tool's
    description too. The full toolset appends the catalog map after it; the public
    toolset leaves the map to `lis_find` with no arguments, which returns the same
    text, and the Rules point there as a way to discover what LIS holds. It is a template, rendered for the tools the server serves: a line or
    block marked `<!-- requires: tool -->`, `<!-- any: … -->` or `<!-- unless: … -->`
    appears only when that holds, and a slot such as `{{lit.doi}}` names the tool when
    it is served and otherwise describes what to use from another connector
    (`toolsets.CAPABILITIES`). Mark anything about a tool outside the public toolset.
  - Tool descriptions: everything about one tool. What it returns, its argument forms,
    what its reply's markers mean, and the traps a capable model could not infer, with
    the words a search would use first. Under 4,096 characters, rendered like the
    instructions, so they may use the same markers and slots. Detail shared by several
    tools goes where each of them carries it: the gene selector's rules in
    `genes.SELECTOR_SCHEMA`, how a mine reply reads in the notes `tools_mine._mk`
    appends. No `Args:` lists the schema already carries, no internals, no promotion.
  - Tool output: what the result means, its scope and its caveats, where they apply.
- **Next-step hints.** A hint naming a tool that may not be served is worded by
  `toolsets.hint` or `toolsets.ref`, never a literal name. The model decides what to do
  next. A tool's output gets a hint
  only when the hint carries something the model could not otherwise know, and has
  little potential to mislead; a hint that is only marginally useful is left out. State
  a fact (which tool reads this file) rather than direct a step. Never repeat the
  routing table, and never guess a cause: a miss reports what was checked, not a theory
  of why. Every `lis_gene` miss once suggested the name might be from another assembly,
  and that guess sent an agent asking for "CHS" through collection after collection.
- **No case studies.** Examples illustrate a convention, never an answer: don't put
  findings from a real investigation (a gene's identity, a count, which paralog is which)
  in model-facing text, where they bias the next model asked the same question.
- **Enforced by `tests/test_assets.py`**, for every toolset and setting: the instructions
  name every served tool, name no tool that isn't served, stay within their budget, and
  keep the Rules, the section on moving between sources and the routing table within
  4,096 characters; every description fits in 4,096 characters and names no tool that
  isn't served. A new tool needs a row in the instructions' table, and its detail in its
  own description.

## Contributing

- **Dev install:** `pip install -e . pytest` (Python ≥3.12, the image's version, which CI tests).
- **DSCensor** is not on PyPI yet. `scripts/fetch-dscensor.sh` clones the
  `legumista-interop` branch of `legumeinfo/microservices` into `_deps/` (gitignored),
  where `tests/conftest.py` looks; or point `LIS_MCP_DSCENSOR_PATH` at a
  checkout's `dscensor/` subdirectory. Without it the `lis_*` tools report the catalog as
  unavailable rather than failing, and the test suite stops rather than skip about 290
  catalog-backed tests (`LIS_MCP_TEST_WITHOUT_DSCENSOR=1` runs without them).
- **Tests:** `python -m pytest -q` (suite in `tests/`). Every test is offline, and
  `tests/conftest.py` enforces it: a test that opens a TCP connection or resolves a
  hostname fails. Some tests check the toolset as deployed, so they need NCBI's
  `datasets` and EDirect on the PATH, as in the image. To run the suite exactly as CI
  does, inside the image:

  ```bash
  docker build -t lis-mcp:ci .
  docker run --rm --entrypoint sh -e HOME=/tmp lis-mcp:ci -c 'pip install -q --target /tmp/pytest pytest && cd /src && PYTHONPATH=/tmp/pytest python -m pytest -q -p no:cacheprovider'
  ```
- **CI:** `.github/workflows/ci.yml` builds the Docker image and runs the tests inside it,
  as the image's unprivileged user, for every push and pull request. Keep them green.
- **Evaluations:** `evals/` measures answer quality with a real model (see
  `evals/README.md`). It is not part of the test suite.
- Licensed MIT (see [`LICENSE`](LICENSE)).
