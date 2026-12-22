# Legumista plugin

Legume genomics tools for Claude, ChatGPT and Codex. This plugin connects to the
public [Legumista](https://github.com/legumeinfo/legumista) MCP server at
`https://mcp.legumeinfo.org`. You don't need to install, sign in to, or set up
anything else.

With it, the assistant can:

- search the **Legume Information System (LIS) Data Store**: species, genome and
  annotation collections, gene models, synteny, dataset lineage for citation, and
  curated gene functions from the Gene Function Registry
- query **LegumeMine and the genus mines** for gene families, pangene sets, GO terms,
  proteins, expression, QTL, GWAS and marker positions
- read sequences, variants and regions from indexed files with **samtools,
  bcftools and tabix**
- build **JBrowse** and **Genome Context Viewer** links
- look up **NCBI** assemblies, SRA runs, Datasets and Entrez records, and the
  **scholarly literature** through OpenAlex, Crossref and Europe PMC, including
  open-access full text

The server searches LIS first. It turns to NCBI and the literature to back up what
LIS shows or to fill gaps. Every tool on the public server only reads.

## Install

**Claude Code**

```
/plugin marketplace add legumeinfo/legumista
/plugin install legumista@legumeinfo
```

**Codex**

```
codex plugin marketplace add legumeinfo/legumista
codex plugin add legumista@legumeinfo
```

**claude.ai and ChatGPT:** search for Legumista in the app's plugin or connector
directory once the listing is published. Until then, on claude.ai, add
`https://mcp.legumeinfo.org` as a custom connector.

## Example prompts

- "Which Lupinus genome assemblies are available in LIS?"
- "Which soybean white mold resistance QTLs recur across independent studies?"
- "Is there a chickpea region syntenic with soybean Rhg1? Show the evidence."

## Files

| File | For |
|---|---|
| `.claude-plugin/plugin.json`, `.mcp.json` | Claude |
| `plugin.json`, `mcp.json` | ChatGPT and Codex (agent-plugins format) |
| `assets/legumista.png` | Listing icon for both (to be added: a square PNG of at least 512 × 512 px) |

The two manifests must agree on `name`, `version` and `description`. A test in the
repository checks this. The plugin's version is separate from the server's.

## License

MIT, the same as Legumista.
