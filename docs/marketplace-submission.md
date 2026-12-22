# Listing the Legume Information System plugin in Anthropic's and OpenAI's plugin directories

A checklist for getting the Legume Information System plugin (formerly Legumista) accepted into two directories:

- **Anthropic:** the Claude directory, for claude.ai, Claude Desktop, mobile, Cowork and Claude Code.
- **OpenAI:** the ChatGPT and Codex plugin directory.

Both listings point at the same public server, `https://mcp.legumeinfo.org`. Most of the work is shared.

Compiled 2026-12-14 from three kinds of source:

- the official documentation pages listed under [Sources](#sources), read that day
- the Legumista source code at that day's working tree, with an uncommitted `Dockerfile` change
- the live server at mcp.legumeinfo.org, queried that day: version 4.2.9, 36 tools

The plan for OpenAI builds on an earlier draft patch, `legumista-plugin.patch`. That patch adds `plugins/lis/`, `.agents/plugins/marketplace.json`, `docs/openai-plugin.md` and `scripts/build_openai_plugin.py`.

Each item is tagged with the directory it applies to:

- **[A]** Anthropic
- **[O]** OpenAI
- **[A+O]** both

Where a requirement wasn't documented, the item says so.

---

## 1. Summary

| | Anthropic | OpenAI |
|---|---|---|
| What is listed | An **MCP connector**, a **plugin**, or both. They are separate submissions. | A **plugin** (a ZIP of `plugins/lis/`) that wraps the MCP server |
| Where | Developer portal, claude.ai/directory/manage | OpenAI developer dashboard |
| Who submits | A paid plan. On Team or Enterprise, an Owner or someone with the "Directory" role. | An organisation owner, or a member with "Apps Management Write". Identity must be verified. |
| Authentication | None is supported by default | Declare `auth.type: "none"` in the ZIP's `mcp.json` |
| Tool annotations | A title, plus `readOnlyHint` or `destructiveHint`, on every tool | `readOnlyHint`, `destructiveHint` **and** `openWorldHint`, each set explicitly, on every tool |
| Web scraping | No explicit rule. Your own APIs or ones you proxy legitimately. You must control outside content. | Explicitly forbidden: scraping without authorisation (G 3.5a), and unofficial pass-through intermediaries (G 3.5b) |
| Privacy policy | Required | Required, along with terms of service, website and support URLs |
| Testing evidence | A checkbox: you tested every tool as a custom connector | Exactly 5 positive and 3 negative test cases, plus a demo video |
| Domain proof | Only for the "Verified" label | A challenge file at `https://mcp.legumeinfo.org/.well-known/openai-apps-challenge` |
| Server changes after listing | No resubmission. You must tell Anthropic about material changes. | Scanned daily. New tools stay unavailable until approved. |

**What the stricter platform demands, by topic:**

- **Annotations:** OpenAI's rules are stricter, so set all three hints and a title on every tool.
- **Web tools:** OpenAI's rules are stricter. `web_search` scraped search engines through `ddgs`. Both web tools have now been removed from the server entirely (2026-12-21).
- **Testing:** OpenAI requires more evidence.
- **Icon:** Anthropic's size rule is stricter.

---

## 2. Decisions for people

Status 2026-12-21: the first three are decided, and so is the toolset split.

- **Owner:** the NCGR Team/business account owns the listings on both platforms.
- **Approver:** Matt Wiese approves the privacy policy and terms of service.
- **Writes:** the public server stays read-only. Both hosted-scratch designs (per-call temporary folders labelled read-only; expiring per-conversation folders labelled as writes) were considered and rejected.
- **Toolsets:** the public server serves a fixed `public` toolset; self-hosted servers default to `full`, where writes and new tools live. See §3.5.

The original questions:

- [x] **[A+O] Which account submits?**
  - **[A]** The listing belongs to the account or organisation that submits it. Its URL name (slug) can never be changed. The "Verified" label needs an organisation that has proven it owns its domain.
  - **[O]** You publish under a verified individual or business identity. The developer name shown on the listing comes from that identity.
  - Pick one owner (the Legume Information System, or NCGR) and use it on both platforms.
- [x] **[A+O] Who approves the privacy policy and terms of service** before they're published (see §5)?
- [x] **[A+O] Should the public server allow writes?** The recommendation is no, which keeps every public tool read-only. If yes, every user shares one workspace (`/work`), which raises a privacy question for both reviews.
- [ ] **[O] Which countries to make it available in** (`publication.countries`). If you leave it out, the current targeting stays.

---

## 3. Server changes in `lis_mcp`

Status 2026-12-21: everything here is done on the `marketplace-plugins` branch (commits `fced722` and `1af7a67`, plus the error handling, titles and drafts since, uncommitted) except the `read_paper` decision in 3.3. The two paid eval runs are declined. The full suite passes (740 tests).

These apply to both directories. Both reviews look at whatever the public server lists, and neither plugin format can hide a server's tools.

### 3.1 The `tabix_index` write gate (bug)

- [x] **[A+O]** `_tabix_index` (`lis_mcp/tools_pysam.py`) never checks `allow_write`.
  - `read_only=not allow_write` (line 1058) only changes the label the tool advertises.
  - I reproduced it on 2026-12-14 against a scratch copy: with `allow_write=False`, the tool was still served, still labelled read-only, created `<file>.gz` and overwrote an existing `<file>.gz.tbi`. The cause is `force=True` at line 978.
  - `samtools` and `bcftools` are gated correctly, in `_dispatch` at line 863.
  - **Fix:**
    - Refuse without `--allow-write`, the same way `_dispatch` does.
    - Only register the tool when writes are on, following the pattern of `report_tools(allow_report=…)`.
    - Fix the docstrings in `bio_tools` and `build_server`, which say writes "fail closed".
    - Add a test for the overwrite case.

### 3.2 Honest annotations on every tool

- [x] **[A+O]** Remove the `or public` override at `lis_mcp/mcp_server.py`. With 3.1 and 3.3 done, every tool the public server lists is read-only, so the label stays true and public users still aren't asked for permission.
- [x] **[O]** Set `destructiveHint` and `openWorldHint` explicitly on every tool (G 6.3). Done: closed-world are `lis_find`, `lis_files`, `lis_synteny`, every `mine_*` tool and `tabix_index`. Everything else is open-world, including `lis_gene`, `extract_features`, `jbrowse_link` and `gcv_link`, because a gene selector may ask NCBI. Destructive only when writes are on: `samtools`, `bcftools`, `tabix_index`. The reasoning is in the code (`Tool.open_world`, `_CLOSED_WORLD` in `tools_lis.py`).
  - For a read-only tool, `destructiveHint` is `false`.
  - `openWorldHint` should be `true` for tools that reach outside services or arbitrary addresses: NCBI and EDirect, OpenAlex, Crossref, Europe PMC, Unpaywall, `read_paper`, and the htslib tools when given a URL.
  - Decide per tool whether the LIS-only tools (the Data Store catalogue and the LIS mines) count as open-world. Write the reasoning down, because OpenAI appeals cover annotation findings.
- [x] **[A]** Keep a `title` on every tool. A test now checks it. Since 2026-12-21 each title is written (`TITLES` in `mcp_server.py`, served as the tool's title and in its annotations) instead of FastMCP's derived "Ncbi Datasets" or "Lis Find"; a test requires one for every tool.
- [x] **[A+O]** Every tool description must match what the tool does. **[O]** It must also say what the tool is for, when to use it, and its limits and side effects (G 6.1). Done 2026-12-21: the 22 public descriptions and their argument texts read as served. Each says what the tool is for, its limits and that it writes nothing; one argument text was corrected (`read_region`'s `path` listed `.bai`, which it does not read). Originally: review the 33 public descriptions against this, especially `samtools`, `bcftools` and `extract_features`, whose wording depends on the toolset. Most of the per-tool detail moved into the descriptions on 2026-12-21 (§3.5), so this review is now a read-through rather than a rewrite.

### 3.3 Web tools removed

- [x] **[A+O]** Remove `web_search` and `web_fetch`. Done 2026-12-21: both tools, `legumista_agent/tools_local.py`, the `ddgs` dependency and every mention in the instructions and docs are gone, for self-hosted servers too. (An earlier `LIS_MCP_WEB_TOOLS` switch was dropped in favour of this.) The reasons:
  - **`web_search`** used `ddgs`, which scraped search engines rather than calling an official API. OpenAI's G 3.5(a) forbids this outright, and it's hard to defend under Anthropic's "own or legitimately proxied APIs" rule.
  - **`web_fetch`** fetched any URL as text. It couldn't read PDFs: it decoded them as UTF-8 and returned garbage. `read_paper` reads open-access PDFs, and never depended on `web_fetch`.
- [x] **[A+O]** Make the server instructions match the tools actually served. The web-tool lines are removed from the instructions (now `lis_mcp/instructions.md`), and the section is now titled "Literature".
- [x] **[A+O] Judgement call:** `read_paper` also fetches any URL you pass as `url`. Decided 2026-12-21: on the public server it stays open to any public host but returns **only PDFs**, which is what keeps it a paper reader rather than a general web fetch (OpenAI G 3.5). To reach as many papers as possible within that, an article's web page is now read as the PDF it names in `citation_pdf_url` (the tag publishers set so Google Scholar finds the PDF), and a DOI with no open-access copy listed by OpenAlex or Unpaywall is tried at its publisher's page the same way. Checked live on Frontiers and PLOS article pages. The full toolset also reads any other web page as text. Say in both submissions that `url` serves papers found by other connectors. Originally: Consider limiting that parameter on the public server to the hosts OpenAlex and Unpaywall return, or to an allowlist. `LIS_MCP_PYSAM_ALLOWED_URLS` sets a pattern you could follow. Otherwise, explain in both submissions why it's needed.

### 3.4 Other server points

- [x] **[A+O]** Errors must be useful, not a bare "Internal Server Error" ([A] review criteria; [O] G 1.2b: "stable, responsive, and complete"). Done 2026-12-21: a probe with wrongly typed arguments found seven public tools crashing with Python messages ("'int' object has no attribute 'strip'"). The bridge now checks every call against the tool's own schema and names the argument ("'gene' must be text, not an integer"; unknown arguments are refused with the list of real ones; numbers sent as text are accepted), and turns any unexpected failure into a plain error reply, logged with its traceback but not its arguments. Missing arguments are still explained by each tool.
- [x] **[A]** Be frugal with tokens. Status 2026-12-21: public essentials end at 3,982 characters (4,057 without the NCBI tools, the tightest case); 23 tools with 41,863 characters of descriptions and schemas. The server instructions were 30,898 characters on the live server (2026-12-14); the public rendering on the branch is about 7,600 before the catalogue map, since the per-tool detail moved into the tool descriptions (§3.5). Claude Code cuts instructions and upfront tool descriptions at 4,096 characters (2.1.296), and the Rules, the section on moving between sources and the routing table fit within that. Decided 2026-12-21: the public toolset no longer appends the catalogue map (about 6,800 characters with the 2026-12-08 catalogue); `lis_find` with no arguments returns it (it was `lis_survey`'s), and the instructions point there. The full toolset keeps it.
- [x] **[A+O]** Tests: cover 3.1–3.3, then run the full suite.

### 3.5 Public and full toolsets

- [x] **[A+O]** `lis_mcp/toolsets.py`: `public` is a fixed allowlist of 23 read-only tools; `full` is everything, and writes into the workspace. The toolset alone decides writes: the `--allow-write` flag is gone, and there is no `--read-only`. `report_data_issue` is full-only (`--allow-report` with `public` is refused). HTTP defaults to `public`, stdio to `full`; `LIS_MCP_TOOLSET` or `--toolset` overrides. A tool added to the code is not public until its name is added to the allowlist. Tests: `tests/test_toolsets.py`, `tests/test_cli.py`.
  - Why: writes on a hosted server need a shared or per-conversation workspace, and labelling persistent scratch files read-only would likely fail OpenAI's §6.3 ("persisting artifacts"). Keeping writes local avoids both. The public toolset can stay fixed while new tools are added to `full`.
  - Kept public, because no official hosted connector covers them as used here (checked 2026-12-21): OpenAlex's own connector (`mcp.openalex.org`, by OurResearch) is in Claude's directory but needs each user's OAuth sign-in and daily budget, fetches no PDFs, and is "coming soon" for ChatGPT. NCBI/NLM publish no MCP server; Claude has Anthropic's PubMed connector, and OpenAI's Life Science Research plugin calls NCBI APIs from Codex skills, without SRA. Candidates to move to `full` later: `paper_search`, `ncbi_datasets`, `ncbi_entrez`.
- [x] **[A+O]** The instructions are a template rendered for the tools served: line and block markers (`requires`, `any`, `unless`) and capability slots (`{{lit.doi}}`) that name the tool when served and otherwise point to another connector. Tool replies word their follow-up hints the same way (`toolsets.hint`). Tests check, for every toolset and setting, that the instructions name every served tool and no other, stay within budget, and keep the Rules, the section on moving between sources and the routing table within 4,096 characters; and that every description fits in 4,096 characters and names no unserved tool.
- [x] **[A+O]** Per-tool detail moved from the instructions into the tool descriptions (2026-12-21): instructions 23,594 → about 7,600 characters; descriptions about 8,900 → 21,800 across the 33 public tools. The gene selector's rules are in its schema, and each mine tool carries a short note on reading mine replies. This bears on the G 6.1 description review below: the descriptions now say what each tool is for, its limits and its side effects.
- [x] **[A+O]** New sections for steering with other connectors: "Rules" (LIS first; an error or another server's empty result is not an absence; `verify_ids` for identifiers found by other connectors too) and "Between LIS and other sources" (`publication_doi` and `lis_lineage` DOIs; `genbank_accession`, `bioproject`, `sraproject`; gene names in papers; NCBI Gene IDs).
- [–] **[A+O]** ~~Run the eval suite against `--toolset public` before submitting, and compare with the last full run.~~ Declined 2026-12-21: no paid eval run. Instead: the test suite, and the example prompts and OpenAI test cases run by hand against production after the deploy (§7, §8).

---

- [x] **[A+O]** Review of the model-facing text against production (2026-12-21): restored the guards the rewrite dropped. In the first 4,096 characters: "State only what a tool result supports", paging ("showing N of M"), confirming a web-search paper before citing it, pass `taxon` and report each mine, a Rule 6 on biology (descriptions are candidates, families are not orthologs, one assembly), the gene-list (selector) and resolve-then-read rows. Public descriptions no longer mention a workspace, install links or "the full toolset"; mine notes put `taxon` first and keep which-mine facts only where they apply (descriptions 26,586 → 22,936 characters). `tests/test_assets.py` pins each guard before the cut.
- [x] **[A+O]** Literature search consolidated into `paper_search` (2026-12-21). `europepmc_search` is removed: Europe PMC's default search already includes Agricola, and a `paper_search` query in Europe PMC field syntax (`SRC:AGR`, `AUTH:` …) now goes to Europe PMC alone. Preprints are on by default and flagged, from all three sources; `include_preprints: false` drops them everywhere. The separate bioRxiv/medRxiv source is removed: it filtered Crossref on Cold Spring Harbor (member 246), but openRxiv (member 54368) registers bioRxiv and medRxiv now, so it returned nothing and reported that as a search that ran. Europe PMC had all 15 newest openRxiv preprints for "soybean" and "cowpea". A hidden `ORGANISM:` filter was tested and rejected: Europe PMC's organism field returned 3–11 mostly irrelevant records for four of five legume queries.
- [x] **[A+O]** `openalex_by_doi` merged into `read_paper` (2026-12-21). By DOI alone it returns the record (abstract, identifiers, retraction status from OpenAlex and Crossref, and whether an open-access PDF is listed), with no download; `text: true` or `pattern` reads the PDF under a header naming the paper and its retraction status. Before, a full-text read never checked retraction, and both tools fetched the same OpenAlex record. `verify_ids` stays separate: it checks a whole draft before answering.
- [x] **[A+O]** NCBI tools consolidated (2026-12-21): `ncbi_assembly_status` merged into `ncbi_datasets` (`taxon` gives the ranked assembly table; `args` runs the program, and args asking for a taxon's genomes get the table too), and `sra_runs` merged into `edirect`, renamed `ncbi_entrez` (db `sra` gives the run table; db `gene` gives a new table with GeneID, symbol, 1-based location and aliases). Measured: the raw paths returned 20,000 characters of truncated JSON or XML for the questions the curated tools answered in about 1,200. Each tool is served only where its programs are installed, so the descriptions lost their "if not installed" sentence and the replies their install links. Raw `datasets` output is cut on whole records and counted; its upgrade notice is filtered. An empty NCBI Gene search by a dotted locus name (Phvul.003G044400) now points to the locus-tag form (PHAVU_003G044400), which NCBI does index. Three NCBI eval cases added (`evals/cases/ncbi.yaml`). The Dockerfile's smoke check was updated to match.
- [x] **[A+O]** Mine tools consolidated (2026-12-21): `mine_gene_proteins`, `mine_gene_families`, `mine_gene_ontology` and `mine_gene_expression` became `mine_gene` with a required `about`; expression now honours `assembly` and `annotation` too (a `CONTAINS` filter on the feature ID, not yet checked live: the mines served a Cloudflare challenge that day). `mine_trait_qtls` and `mine_trait_gwas` became `mine_trait`, both kinds by default; with both, a continuation names its kind, and a failed section never opens the reply. The pysam-absent sentence left the four file tools' descriptions (pysam is a required dependency), and the gene selector schema shrank from 1,809 to 1,354 characters in each of its four tools. Public: 25 tools; descriptions and schemas 47,679 → 40,882 characters.
- [x] **[A+O]** Catalog tools consolidated (2026-12-21). `lis_survey` merged into `lis_find`, one discovery tool drilled into by its arguments: none gives the full catalog map, `taxon` a species' or genus' counts, synteny partners, taxid and abbreviation (or a genus' species), `type` collections (now also across a genus or the whole catalog, which used to be ignored), `needs` the species holding several types, `query` an id search; `genus`/`species` gave way to `taxon`. Rule 5 now names `lis_find`. `lis_lineage` removed: `lis_files` lists what to cite along a collection's derived_from chain, from the catalog alone, and says to verify each DOI with `verify_ids` or `read_paper` (the catalog records no retraction status for any of its 547 DOIs, so `lis_lineage` had been making a live Crossref call per DOI). Public: 23 tools; 39,803 characters of descriptions and schemas.
- [x] **[A+O]** File readers merged (2026-12-21). `fasta_fetch` and `tabix_query` became `read_region`: the model asks for a locus in a file, and the file decides the reader (a FASTA, compressed or not, gives sequence by its .fai; any bgzip+tabix file, GFF, BED or VCF, gives lines by its .tbi or .csi). With no region either kind lists what it holds. `lis_files` and `lis_gene` hand out `read_region` calls for every indexed table, VCF included; `samtools` and `bcftools` describe themselves as the analysis tools and point plain locus reads at `read_region`. Public: 22 tools; 39,236 characters. Not yet checked against live Data Store files (HTTP 522 on 2026-12-21).
- [x] **[A+O]** `mine_gene_search` renamed `mine_gene_description` (2026-12-21). In LIS, "gene function" means curated, literature-backed records (the Data Store's `gene_functions` collections); this tool matches automated, homology-derived descriptions, so its name and title ("Find genes by description") now say so.
- [x] **[A+O]** `lis_gene_function` added (2026-12-21): the Gene Function Registry's literature-curated gene-trait records, searchable by words, trait (ontology accession or name), gene or symbol (classical loci included), or Legume.fam3 family. For a gene it adds the records on its pangene set (the same locus in other accessions and annotation versions) and on other curated genes of its family, labelled candidates, not evidence. Records below confidence 3 are counted, not shown. Records come from a new optional catalog key, `gene_functions` (LIS-autocontent `extend-collections`; schema 1 unchanged); families and pangenes from LegumeMine. With pangenes: `mine_gene` gains `about='pangenes'`, and a selector's `translate_to` goes through pangene sets between accessions of a genus that has them, before gene families. `lis_gene`, `mine_gene_symbol` and `mine_gene_description` point to the curated records. Public: 23 tools. Needs a catalog built with the new key: the current release lacks it, and the tool says so. Checked live against LegumeMine; `translate_to` across accessions is checked only by unit tests (Data Store HTTP 522 on 2026-12-21).
- [–] **[A+O]** ~~Run `evals/run.py --client claude-code` against production and public, and compare.~~ Declined 2026-12-21, as above.

## 4. Public deployment (production)

These are changes to mcp.legumeinfo.org. Each needs explicit approval from whoever runs it.

- [ ] **[A+O]** Deploy the server with the changes in §3.
- [ ] **[A+O]** Serve the `public` toolset. Compose runs the server over HTTP, which defaults to `public`; make sure production's `.env` does not set `LIS_MCP_TOOLSET=full`. The startup log line shows `toolset=public, read-only`.
- [ ] **[O]** Domain verification: serve OpenAI's challenge token as plain text at `https://mcp.legumeinfo.org/.well-known/openai-apps-challenge`. That means either a server route or a Cloudflare rule.
- [ ] **[A]** No firewall change is needed. Anthropic's connector traffic comes from `160.79.104.0/21` and `153.61.208.0/20`, which only matters if the server ever restricts who can reach it.
- [ ] **[A+O]** Uptime: neither platform publishes a number. Anthropic shows a health badge: "Healthy" at an error rate of 2% or less, "Degraded" above 5%.

---

## 5. Pages to publish

- [ ] **[A+O] Privacy policy (HTTPS URL).** Draft 2026-12-21: `lis_mcp/pages/privacy-policy.md`, awaiting approval; operator NCGR, contact mwiese@ncgr.org, effective 2027-01-01, logs kept 14 days. Since 2026-12-22 the server publishes it at `https://mcp.legumeinfo.org/privacy-policy` once its draft banner is removed, and enforces the 14 days itself (`LIS_MCP_LOG_DIR`: daily files, deleted by age). It must cover what you collect, how you use it, how you store it and how long you keep it, who else receives data, and a contact. Write it from what the code actually does:
  - **The request log.** According to `lis_mcp/request_log.py`, it records each caller's IP address as reported by Cloudflare, the browser string, the JSON-RPC method and the tool name.
  - **Cloudflare**, which sits in front of the server.
  - **Outside services that receive users' queries:** NCBI and EDirect, OpenAlex, Crossref (including the contact email sent for the polite pool), Europe PMC, Unpaywall, and remote data hosts reached through htslib.
  - **How long logs are kept.** 14 days, enforced by the server's daily log files (set in `compose.yaml`).
  - **[O]** No undisclosed tracking or metadata collection (G 4.3).
- [ ] **[O] Terms of service (HTTPS URL).** Required by OpenAI for MCP review (all four listing URLs are: website, support, privacy policy, terms). Anthropic's form doesn't ask for one. Draft 2026-12-21: `lis_mcp/pages/terms-of-service.md`, awaiting approval, published at `https://mcp.legumeinfo.org/terms-of-service` once its banner is removed; governing law New Mexico (added 2026-12-22, following NCGR's website terms of use).
- [ ] **[A+O] Support contact.** The OpenAI draft uses `https://github.com/legumeinfo/lis-mcp/issues`. The docs don't say whether Anthropic accepts a URL or needs an email address.
- [ ] **[A+O] Public documentation.** The GitHub README and `docs/tools.md` probably qualify. Neither platform says what counts.
- [ ] **[A+O] Website:** `https://www.legumeinfo.org`, as in the OpenAI draft.

---

## 6. Packaging: one plugin folder for both platforms

Status 2026-12-21: the layout below exists on the `marketplace-plugins` branch. `claude plugin validate` passes for both the marketplace and the plugin, with the two expected warnings (no icon, no privacy policy URL). The original patch file was gone from `/tmp`, so its text files were recreated from an earlier reading. Its binary icon couldn't be recovered.

On 2026-12-14 I applied the OpenAI patch to an empty scratch repository and added the Claude plugin files next to the OpenAI ones. `claude plugin validate` passed for both the marketplace and the plugin folder. Claude Code ignored the OpenAI-format `plugin.json` and `mcp.json`, and loaded exactly one server, from `.mcp.json`. The two formats can share a folder:

```
lis_mcp/
├── .agents/plugins/marketplace.json     [O] Codex marketplace (from the patch)
├── .claude-plugin/marketplace.json      [A] Claude marketplace → "source": "./plugins/lis"
├── plugins/lis/
│   ├── plugin.json                      [O] agent-plugins schema with the com.openai extension
│   ├── mcp.json                         [O] "type": "streamable-http"
│   ├── .claude-plugin/plugin.json       [A] Claude manifest
│   ├── .mcp.json                        [A] "type": "http"
│   ├── README.md                        [A] plugin listings need a README
│   ├── LICENSE
│   └── assets/icon.png             [A+O] icon
├── scripts/build_openai_plugin.py       [O] builds dist/lis.zip from HEAD
└── .mcp.json                            the dev server, unchanged
```

- [x] **[A+O]** Add the Claude files above to the OpenAI layout, using the files in `~/git/legumista-claude-plugin` as the starting point. Give both marketplaces the same name, `ncgr` (it was `legumeinfo` until 2026-12-22, when the user chose NCGR, the organization with both team accounts).
- [x] **[A+O]** Keep `name`, `version` and `description` the same in both manifests. Done: `build_openai_plugin.py` refuses to build when they differ, and `tests/test_plugin_manifests.py` checks it. The plugin's version is separate from the server's.
  - **[A]** If `version` is set, Claude Code only updates users' copies when it changes. `claude plugin tag` creates matching `lis--v<version>` git tags.
- [x] **[A] Icon too small for Anthropic.** Done 2026-12-22: `plugins/lis/assets/icon.png` is a 512 × 512 PNG of 497 KB. The patch's `assets/icon.png` was 364 × 364 px, and it is now missing altogether (see the status note above). That's fine for OpenAI (square, 48–4096 px, at most 5 MiB), but Anthropic wants a square PNG of **512–2048 px** under 2 MB. Make it at least 512 × 512 and use it for both. Anthropic uses it as the listing icon only the **first** time the plugin is saved or submitted, so get it right before then. (`~/Downloads/legumeinfo-logo-32x.png` is also too small.)
- [ ] **[A]** Add `privacyPolicyUrl` to `.claude-plugin/plugin.json` once §5 is published. The validator warns until then.
- [ ] **[O]** Add `privacyPolicyURL` and `termsOfServiceURL` to `interface` in `plugin.json`. The build script reports both as missing.
- [ ] **[O]** Optionally add `brandColor` (`#RRGGBB`, at least 2:1 contrast against white) and `brandColorDark` (2:1 against `#212121`; derived if left out).
- [x] **[O]** Fill in `capabilities`: up to 20 strings of up to 120 characters, required in the Codex format, optional in the Agent Plugins format we use. Done 2026-12-21: 13 in `plugin.json`, listed in `docs/listing-drafts.md`.
- [x] **[O] Check against the docs:** `.agents/plugins/marketplace.json` sets `"authentication": "ON_INSTALL"` for a server that has no login. Checked 2026-12-21: the docs say only that `policy.authentication` decides "whether auth happens on install or first use", and show no value but `ON_INSTALL`. Whether a server needs sign-in is said in `mcp.json` instead (`auth.type: "none"`, which the build script adds), so `ON_INSTALL` stays. `policy.installation` takes values "such as `AVAILABLE`, `INSTALLED_BY_DEFAULT`, or `NOT_AVAILABLE`".
- [ ] **[A+O]** Run `claude plugin validate .`, run `python3 scripts/build_openai_plugin.py` after committing, and inspect the ZIP.

---

## 7. Listing content

Draft values come from the OpenAI patch. Reuse them on both platforms where the limits allow. Fuller drafts (2026-12-21), including Anthropic's description, use cases and data-handling answers: `docs/listing-drafts.md`.

| Field | Anthropic limit | OpenAI limit | Draft |
|---|---|---|---|
| Name | ≤100 characters | `displayName` ≤30; must not end in "MCP" or "Server" | Legume Information System |
| Short description | One-liner ≤200 | `shortDescription` ≤30 | "Explore legume genomics" (OpenAI). For Anthropic: "Search the Legume Information System, NCBI and research literature for evidence about legume genes, genomes and traits." |
| Long description | ≤2,000 | `longDescription` ≤4,000 | "Find genome assemblies, look up genes and compare chromosome regions across legumes. Search the LIS Data Store and InterMine databases for trait associations, markers and gene families. Trace findings to published studies and check identifiers against source records." |
| Category | 1–5 categories (list not documented) | e.g. "Scientific Research" | Science / Scientific Research |
| Example prompts | At least 3 that work (policy) | `defaultPrompt`: up to 3, ≤128 characters each | "Which Lupinus genome assemblies are available in LIS?" · "Which soybean white mold resistance QTLs recur across independent studies?" · "Is there a chickpea region syntenic with soybean Rhg1? Show the evidence." |
| Developer | Company name and website | `developerName` ≤80, from your verified identity | Legume Information System |
| Use cases | Required step in the portal | Not stated | Drafted in `listing-drafts.md` |
| Data handling | Required step in the portal | Test cases and attestations | Drafted in `listing-drafts.md`, from the privacy policy draft |

- [ ] **[A+O]** Run each example prompt against the production server **after** the §3 changes, and check the answers against the tool results.
- [x] **[A+O]** Once the web tools are gone, make sure no description, prompt or listing text mentions web search. A test checks the instructions.

---

## 8. Testing before you submit

- [ ] **[A+O]** `npx @modelcontextprotocol/inspector --cli https://mcp.legumeinfo.org --transport http --method tools/list`. Confirm the tool list, titles and all three annotations.
- [ ] **[A]** Add the server as a custom connector on claude.ai and call **every** tool in a chat. Then tick the "Test & launch" box. No evidence upload is asked for.
- [ ] **[A]** Install the plugin from the Claude marketplace in Claude Code: `/plugin marketplace add legumeinfo/lis-mcp`, then `/plugin install lis@ncgr`. Check that `/mcp` shows `plugin:lis:lis` connected.
- [ ] **[O]** Test with Codex in a temporary `CODEX_HOME`, as `docs/openai-plugin.md` describes.
- [ ] **[O]** Write **exactly 5 positive** test cases, each with `tools_triggered` and `expected_behavior`, and **3 negative** ones, such as requests the plugin should decline or pass on. Run them against the draft in the dashboard. Drafted 2026-12-21 in `plugin.json` (`extensions.com.openai.review.test_cases`, where OpenAI imports them from; read-only in the dashboard) and `listing-drafts.md`. Still to do: run them against production after the deploy.
- [ ] **[O]** Record a demo video that reviewers can open, and fill in `review.demo_recording_url`.

---

## 9. Submitting

### Anthropic (claude.ai/directory/manage)

1. Submit new → **MCP connector**. The steps are:
   1. Connection (the HTTPS URL)
   2. Tools (pulled from the server automatically, with missing titles or annotations flagged)
   3. Listing (name, one-liner, description, categories, documentation URL, privacy policy URL, support contact, icon, permanent slug)
   4. Use cases
   5. Company details and primary contact
   6. Authentication (none)
   7. Data handling
   8. Test & launch
   9. Seven compliance statements, all required
   10. Review and submit
2. Optionally, submit a **plugin** listing as well. It needs a public GitHub repo, `claude plugin validate`, a README and data-handling answers. Directory plugins appear in claude.ai, Cowork and Claude Code as `<name>@synced`. Each organisation can make up to 10 submissions per 24 hours.
3. Review: an automatic policy scan, sometimes followed by a person's review. The statuses are Draft → In review → Changes requested / Not approved / Approved → (you click Publish) → Published. Timelines aren't documented. Contact: mcp-review@anthropic.com.
4. Listings start as "Community". "Verified" can't be applied for; Anthropic upgrades listings it finds especially useful.

### OpenAI (developer dashboard)

1. Verify your identity (§2) and the domain (§4).
2. Upload `dist/lis.zip`, built from a commit. The build script adds `auth.type: "none"` to the ZIP's `mcp.json` only, because Codex 0.175.0 skips the server if the local file has it.
3. Fill in the listing, test cases, demo URL, release notes and countries. Complete the attestations and submit. Only one review can be active at a time. Feedback arrives by email, and you can appeal by replying.
4. After approval, you choose when to publish.

---

## 10. After publishing

| Change | Anthropic | OpenAI |
|---|---|---|
| A tool's behaviour or description changes on the server | No resubmission. Tell Anthropic about material changes. | Scanned daily. Eligible updates go live after automated checks. |
| A new tool | Synced automatically. Listing edits are reviewed again. | Unavailable until approved |
| Listing text or icon | Edits reviewed again. The slug is permanent. The icon is set only at the first save. | New ZIP and a new review |
| Server URL | Not documented | Needs OpenAI support |
| Delisting | Email mcp-review@anthropic.com | Not stated |

- [ ] **[A+O]** Add a release note to your server's changelog whenever it adds a tool, since that triggers a review on OpenAI.

---

## 11. Still unknown

- **[A]** Review timelines, icon specifications beyond the validator's message, the category list, whether a support URL is accepted, and limits on response size or timeouts.
- **[A]** Whether a directory connector counts toward the Free plan's one-custom-connector limit.
- **[A]** Whether Anthropic's privacy-policy content requirements apply to remote connectors. One page lists them for local connectors only, while the directory policy applies them to any software that collects user data. Treat them as required.
- **[O]** Review timelines and uptime expectations. I didn't read OpenAI's security, privacy and submission-errors pages.
- **[A+O]** How reviewers will judge `read_paper`'s arbitrary-URL parameter (3.3).
- **[O]** Where a negative test case's expected refusal goes: the docs ask for one, but their field table has only `description` and `prompt`. The drafts put the reason in `description`.

---

## Sources

Anthropic (read 2026-12-14):
- claude.com/docs/connectors/building/submission, review-criteria, testing, authentication, managing-your-listing, after-publishing, troubleshooting
- claude.com/docs/connectors/verification and claude.com/docs/connectors/directory
- claude.com/docs/directory/publish and submission-status
- claude.com/docs/plugins/overview
- support.claude.com articles 13145358 (Software Directory Policy) and 11175166 (custom connectors)
- platform.claude.com/docs/en/api/ip-addresses
- code.claude.com/docs/en/plugins: install, loading, marketplace-reference, manifest-reference

OpenAI (read 2026-12-14):
- developers.openai.com/plugins/deploy/submission
- developers.openai.com/plugins/plugin-guidelines (cited here as G x.y)
- developers.openai.com/plugins/build/plugins
