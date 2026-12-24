# Structured results

A tool can return its result as typed JSON beside the readable text: MCP's
`structuredContent`, valid against the `outputSchema` the tool advertises. This page is
for people who run the server, write a program that reads its results, or change a tool.

Structured results are **off by default**. With `LIS_MCP_STRUCTURED_TOOLS` unset, every
tool replies with one text block and advertises no output schema, as before.

- [Turning it on](#turning-it-on), [moving a client over](#migration) and
  [going back](#rollback)
- [The result](#the-result) and [what each mode returns](#what-each-mode-returns)
- [Changing a contract](#changing-a-contract)
- [Differences from the design draft](#differences-from-the-design-draft)
- [Known gaps](#known-gaps)

## Turning it on

| Variable | Default | Effect |
| --- | --- | --- |
| `LIS_MCP_STRUCTURED_TOOLS` | unset | `all`, or tool names separated by commas. Unset, `none` or `off`: text only. A name that is no tool's stops the server at startup. |
| `LIS_MCP_STRUCTURED_MAX_BYTES` | `200000` | The largest structured result, in bytes of JSON. Records that do not fit are left out whole, and the result says so. |

It is the operator's setting, read when the server starts. A request cannot change it, and
two servers in one process each keep their own.

An enabled tool sends two text blocks and the structured result:

1. the readable reply, the same text as without the setting (one exception: see
   [Migration](#migration));
2. the structured result again, as JSON text, for clients that show a model only text;
3. `structuredContent`, equal to the second block.

**What it costs.** The structured result is sent twice, so a reply can carry up to twice
`LIS_MCP_STRUCTURED_MAX_BYTES` on top of its text. The 25 output schemas add about 230 KB
to the tool list. Some clients put output schemas, and every text block, in the model's
context. So enable a few tools first, and look at what your clients do with them.

### Deploying

1. Build and start the server with the setting unset. Nothing a client sees changes.
2. Set `LIS_MCP_STRUCTURED_TOOLS` to the tools of one group (below) in `.env`, and restart.
   The startup log says `structured output: 4 of 23 tools, contract 1.0.0-rc.3`.
3. Watch the server's error log (`errors.log`, with `LIS_MCP_LOG_DIR`). A line with
   `no structured result for`, `rejected` or `quarantined` is a defect in the server. The
   request log does not change. Each structured call also makes a record of its mode,
   outcome and counts, never an argument or a record's content, at level INFO on the
   logger `lis_mcp.mcp_server`. The server does not print that level by default.
4. Add the next group. `all` enables everything the toolset serves.

| Group | Tools |
| --- | --- |
| A | `lis_find`, `lis_files`, `mine_gene_symbol`, `lis_gene` |
| B | `mine_gene`, `mine_gene_family_members`, `lis_synteny` |
| C | `lis_gene_function`, `mine_gene_description`, `mine_search`, `mine_trait`, `mine_marker_position` |
| D | `paper_search`, `read_paper`, `ncbi_datasets`, `ncbi_entrez`, `verify_ids` |
| E | `extract_features`, `read_region`, `samtools`, `bcftools`, `jbrowse_link`, `gcv_link` |
| F (full toolset only) | `tabix_index`, `report_data_issue` |

The setting never adds a tool or a permission: the toolset alone decides what is served
and what may write.

A server with structured tools checks their schemas before it serves anything. A schema
that is missing, or does not match its digest in the manifest, stops the server. With the
setting unset, no schema is read.

### Migration

For a client that reads the text, nothing changes until the setting is on. Then:

- `content` holds two blocks. Read the first, or `structuredContent`; do not join them.
- `isError` is true exactly when `outcome` is `error`. A few replies that were plain text
  become errors, because they answer no question: a question sent to a mine that does not
  exist for that taxon, for example. The text is the same.
- When the server cannot express a result in its schema, the reply is an error with the
  code `contract.violation`. Its first text block still holds the whole readable reply.

These changed for text-only clients too, in the same release:

- `paper_search` counts all of a paper's authors, not the first few a source returned.
- `verify_ids` gives a DOI cited under several titles one line per title. Before, only
  the last title was checked.
- A mine that could not be reached when the server first looked for it is looked for
  again, instead of being treated as missing until a restart.
- A mine's answers are cached for 6 hours (`LIS_MCP_MINE_CACHE_SECONDS`), and no longer
  than the catalog they were read with. Before, they were kept until a restart.
- `mine_search` lists the best text matches first, in the mine's own relevance order.
  Before, it sorted by category and identifier. A search with more than 10,000 results in
  a mine (`LIS_MCP_MINE_SEARCH_WHOLE_MAX`) is no longer fetched whole before the first reply: it
  gives each mine's total and the best matches, each marked with the mines it matches in,
  but not how many records the mines share. Its `page.total` is null when two mines answer.
- A result cut at a fetch limit is cached like any other, so its next page does not fetch
  it again.
- `report_data_issue` says that an issue's fate is unknown when GitHub's answer to the
  filing was lost. Before, it said that nothing was filed.

### Rollback

Unset `LIS_MCP_STRUCTURED_TOOLS`, or remove a tool from it, and restart the server. The
server stores nothing in a new format, so there is nothing to convert. Clients that
stay connected may hold the old tool list until they reconnect.

To go back to an earlier release, deploy its image. An older server ignores the new
variables.

## The result

Every tool returns the same envelope:

| Field | Meaning |
| --- | --- |
| `schema_version` | The contract version, the same for every tool. |
| `tool` | The tool's name. |
| `outcome` | `ok`: every source the answer needs answered. `partial`: some did not, and the records stand. `pending`: a large fetch is still running; make the same call again. `error`: no answer. |
| `query` | How the call was understood: `mode`, the `selectors` used, the `route` and the `sort` of the records. |
| `sources` | Every source asked: `system`, `release`, `snapshot` (such as a file's path in the Data Store), `retrieved_at` (UTC; of the original fetch when the answer was cached), `state`, and whether it was `required`. |
| `page` | How the records relate to the whole: `total` (null when unknown), `next_offset`, and `end`. |
| `records` | The records. `kind` says what each is. |
| `resolutions` | One entry per name given, in order and duplicates included: each route tried, what it found, and what was selected. |
| `diagnostics` | What a reader must know to use the result, each with a stable `code`, a `level` and whether a retry can help. |

`mine_search` adds `facets` (counts by category and organism). `mine_trait` adds
`sections`, because QTLs and GWAS associations page separately and one can fail alone.
The five tools that can write or file add `effect`.

### Reading it correctly

- **An empty `records` is an absence only when `outcome` is `ok`.** With `partial`, look
  at `sources` for the one that did not answer. A source's `state` of `failed` or
  `not_checked` never means "none".
- **`page.end`**: `more` (continue at `next_offset`), `exhausted` (this is the end),
  `capped` (there is more, and no offset reaches it: narrow the request), `unknown` (the
  source did not say).
- **A null is explained.** Each missing value has an entry in the record's `field_gaps`:
  `not_available` (the source has none), `failed` (it could not be read), `not_requested`,
  and others in the schema.
- **`source_refs`** on a record, a location or a link name the `sources` that state it.
- **Several candidates are never reduced to one.** A resolution lists every candidate. A
  tool that had to choose says which it chose.
- **Coordinates name their convention.** Locations are 1-based and closed unless their
  `convention` says otherwise. They belong to the `assembly` beside them.
- **Figures keep their text.** A quantity has `raw`, as published, and `value`, its number
  when it has one. A p-value of `1e-11` keeps those characters.
- **`annotation`** is a collection ID (`<strain>.gnmN.annN.<key>`) when the catalog or a
  Data Store file is the source. A mine gives only the stem, `<strain>.gnmN.annN`.
- **`effect`** appears in every reply of the tools that can write. `none`: nothing
  changed. `committed`: the files in `artifacts` were written (with size and SHA-256), or
  the issue in `external_id` was filed. `partial` or `unknown`: something may have changed,
  so check before you call again. No diagnostic of such a reply is marked retryable.

A result carries no server path, credential, raw command line or request URL. A
confirmation token for `report_data_issue` is only in the readable text.

### An example

`lis_gene` for a gene whose GFF3 file could not be read, shortened, with placeholders for
identifiers:

```json
{
  "schema_version": "1.0.0-rc.3",
  "tool": "lis_gene",
  "outcome": "partial",
  "query": {"mode": "ids", "route": "ids", "sort": "…",
            "selectors": [{"key": "ids", "values": ["<name>"]}]},
  "sources": [
    {"ref": "s1", "system": "LIS catalog", "state": "answered", "required": true, "…": "…"},
    {"ref": "s3", "system": "LIS Data Store", "state": "failed", "required": true,
     "snapshot": "…/<annotation>.gene_models_main.gff3.gz", "reason": "timed out", "…": "…"}],
  "page": {"unit": "gene", "offset": 0, "returned": 1, "total": 1, "end": "exhausted", "…": "…"},
  "records": [
    {"kind": "gene", "ref": "r1", "gene_id": "<abbrev>.<strain>.gnmN.annN.<name>",
     "gene_span": {"state": "unavailable", "value": null, "…": "…"},
     "coding_extent": {"state": "reported", "value": {"…": "…"}, "…": "…"}, "…": "…"}],
  "resolutions": [
    {"ordinal": 0, "label": "<name>", "state": "resolved",
     "selected_ids": ["<abbrev>.<strain>.gnmN.annN.<name>"], "attempts": ["…"]}],
  "diagnostics": [
    {"code": "gene_span.unavailable", "level": "warning", "retryable": true, "…": "…"}]
}
```

## What each mode returns

`query.mode` says which question was answered, and so which records to expect.
`lis_mcp/schemas/<tool>.json` has every field, and `lis_mcp/schemas/manifest.json` lists
each tool's modes, record kinds, toolsets and schema digest. A server advertises
exactly the content of that file, so the digest identifies the contract a client was given.

| Tool | Mode | Records |
| --- | --- | --- |
| `lis_find` | `survey` | One `inventory` per species: its collections by type. A missing type is zero. |
| | `taxon`, `collections`, `search`, `needs` | The species' inventory, or the matching `collection` records or species. |
| `lis_files` | `collection` | The `collection`, each `file` with whether it can be read in part, and the works to cite. |
| `lis_gene` | `gene`, `ids`, `region`, `family`, `ncbi` | One `gene` per gene: whole span and coding extent apart. `ids`, `gene` and `ncbi` account for every input in `resolutions`. |
| `lis_synteny` | `assemblies`, `partners`, `blocks` | The assemblies with data, one assembly's partners, or the blocks. `reoriented` marks a file read in the opposite direction. |
| `lis_gene_function` | `overview`, `search`, `gene`, `family` | Coverage by species, or curated records with confidence and references. No record means not curated, not no function. |
| `mine_gene_symbol` | `symbol` | One `symbol` per gene, with the evidence for it and how it matched. |
| `mine_gene` | `families`, `ontology`, `proteins`, `expression`, `pangenes` | One record per row. An expression value has its study and unit; a missing one is `missing`, never 0. |
| `mine_gene_family_members` | `gene`, `family` | Family members. These are homologs, not orthologs. |
| `mine_gene_description` | `genes`, `families` | Description matches: candidates. |
| `mine_search` | `keyword` | Hits, with `facets`. |
| `mine_trait` | `both`, `qtl`, `gwas` | `qtl` and `gwas` records. With `both`, use each section's own `page`. |
| `mine_marker_position` | `marker` | One `placement` per assembly. An unplaced marker has a null location. |
| `paper_search` | `fused`, `fielded` | One `work` per paper, with its rank in each source and any retraction notice. |
| `read_paper` | `metadata`, `pages`, `matches` | The `document`, then its text or matching passages with page numbers. A document alone in `matches` means that nothing matched. |
| `ncbi_datasets` | `assemblies`, `summary`, `taxonomy`, `version` | Assemblies, or a record's values by JSON Pointer. |
| `ncbi_entrez` | `sra`, `gene`, `esummary`, `efetch` | Runs, genes (1-based locations), or raw records' values. |
| `verify_ids` | `text`, `explicit`, `mixed` | One `check` per identifier. `unchecked` is not `not_found`. |
| `extract_features` | `inline`, `dry_run`, `files` (full) | One `feature_sequence` per sequence with the genomic pieces it was cut from. A gene without one has a `failure`. In `files` the sequence is null and `artifact_id` names its file. |
| `read_region` | `fasta`, `indexed`, `names` | A sequence, a file's lines by column, or what the index lists. |
| `samtools`, `bcftools` | `read`, `write` (full) | One `command`, then the output by its format: `alignment`, `variant`, `statistic`, `tabular`, `sequence`, `header`. Output in no known format is a `document_part`. |
| `jbrowse_link` | `linear`, `dotplot` | One `browser` per link. `availability` is `verified` when the catalog records that the instance has the assembly, else `predicted`. |
| `gcv_link` | `context`, `figure` | One `context_view`. |
| `tabix_index` | `index` (full) | One `index`; both files are in `effect.artifacts`. |
| `report_data_issue` | `report` (full) | One `issue`: `preview`, `declined`, `duplicate` or `filed`. |

## Changing a contract

`lis_mcp/contract.py` is the one editable source. `python -m lis_mcp.contract` writes the
schemas and the manifest from it; never edit those by hand.

- **A new tool** needs an entry in `TOOLS` (its record kinds), `MODES` (its modes and
  selectors) and `GROUPS`, and in `EFFECTS` and `FULL_MODES` if it can write. Its handler
  records what it established in a function marked `@projection`, called where the reply
  is made. A served tool without a contract fails the tests, and stops a server set to
  `all`.
- **Record facts, not text.** Take values from the data the handler renders its reply
  from, never from the reply. Put a value in a field that names what it is. A gap needs a
  reason: pass `gaps=`. A source that did not answer is recorded as such.
- **Every path records.** A path that returns without `rec.page(...)` is an error in a
  structured server, because an empty result would read as an absence.
- **Tests.** `tests/structured_shadow.py` checks every tool call the suite makes against
  the tool's schema and the rules in `packets.check`. So a test of the text also tests the
  structure. A run of the whole suite fails if a declared mode was never produced. Mark a
  test `stubbed_results` only when it replaces the code that establishes the facts.
- **Versions.** All tools share one version. Once 1.0.0 is released: a new optional
  meaning, mode or record kind is a minor version; a field removed, renamed or given
  another meaning is a major one. Schemas are closed (`additionalProperties: false`), so a
  client that validates must take the schema from the server it is talking to.

## Differences from the design draft

The contract began as a draft of 25 schemas (`1.0.0-rc.2`). It is `rc.3` because the data
and the code called for changes:

- **Envelope.** A resolution can say `unprefixed`: an ID matched without its
  assembly prefix. A `check` that is `unchecked` needs no source that answered.
- **Catalog.** `collection` gained its path, synopsis, release date, license, lineage and
  GCV sources. `inventory` gained names and synteny partners. `file` lists every index.
- **Genes.** A gene's neighbours have locations and say what the location is of. Protein
  length says which model it is of. `symbol` says how the text matched, and lists the
  same gene in the strain's other annotations.
- **Synteny.** Scores and median Ks are quantities with their text. A block says whether
  its file was read in the opposite direction.
- **Function and traits.** Citations became structured references. A trait's relation has
  its ontology ID.
- **Literature.** Works and documents have the access, type, abstract and citation counts
  the text already showed.
- **Sequence.** `feature_sequence` has a `failure`, so a gene without a sequence is a
  record rather than a warning. `read_region` gained the mode `names`, which the draft
  had missed. Long rows and text say when they were cut.
- **Links.** `browser` names the instance and the mark; `context_view` has the family
  base, and `neighbors` can be null (the viewer's own default).
- **How text and structure relate.** The draft asked for text rendered from the
  structured result. Here each handler establishes the facts once, and both the readable
  text and the packet are made from them. The text is not generated from the packet. That
  keeps the text the same for existing clients. The tests check both from the same call.

## Known gaps

- `samtools` and `bcftools` have hundreds of output formats. The common ones become typed
  rows. The rest are kept as text in a `document_part`, or as numbered columns.
- A write by `samtools` or `bcftools` is reported by comparing the workspace files that
  share a name with its arguments, before and after. If a command writes elsewhere,
  `effect.state` is `unknown`.
- `extract_features` and the two link tools page by the selector's offset, which counts
  genes. So a result that continues has `page.end` = `capped` and the diagnostic
  `selection.continues` with the offset to use.
- The mines give no release identifier, so their `release` is null and `retrieved_at` is
  the only record of when an answer was true.
- `ncbi_datasets` and `ncbi_entrez` records in NCBI's own formats keep at most 400 values
  each; `fields.capped` says when some were left out.
- `page.set_sha256`, a digest of the whole result set, is reserved and always null.
