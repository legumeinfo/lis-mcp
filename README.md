# Legume Information System MCP Server

This is the official [MCP](https://modelcontextprotocol.io) server of the [Legume Information System (LIS)](https://www.legumeinfo.org), for legume genetics and genomics. It lets AI agents such as Claude and ChatGPT look things up in:

- the [Legume Information System (LIS) Datastore](https://data.legumeinfo.org):
  genomes, annotations, gene families, synteny, diversity and GWAS data;
- the [LIS InterMine databases](https://mines.legumeinfo.org/): LegumeMine and the genus mines like GlycineMine;
- the scholarly literature, through OpenAlex, Crossref and Europe PMC;
- NCBI's genome, gene and sequencing-run records.

It can also read part of an indexed genomics file, such as one region of a VCF, without
downloading the whole file.

With the MCP server, you can ask AI a question like: *"Does chickpea have a region orthologous to soybean's Rhg1 locus and what is the evidence?"*

## Connect to the hosted server

LIS hosts the MCP server publicly. There is nothing to install and it needs no account
or key:

```
https://mcp.legumeinfo.org
```

### Claude (claude.ai and Claude Desktop)

1. Open **Customize → Connectors**.
2. Click **+ Add**, then **Add custom connector**.
3. Enter `https://mcp.legumeinfo.org` and click **Continue**.
4. Under **Sign-in method**, choose **No sign-in**, then click **Add**.

To use it, click **+** at the lower left of a chat, open **Connectors**, and switch
**Legume Information System** on.

Connectors belong to your Claude account, so the MCP server also appears in Claude Desktop.
The Free plan allows one custom connector. On Team and Enterprise plans, an owner must
first add it under **Organization settings → Connectors**. Each member then finds it
under **Customize → Connectors** and clicks **Connect**. See Anthropic's
[guide to custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

### Claude Code

```bash
claude mcp add --transport http --scope user lis https://mcp.legumeinfo.org
```

`--scope user` makes the MCP server available in all your projects. Without it, it is
added to the current project only. Run `/mcp` inside Claude Code to check the
connection. See the [Claude Code MCP documentation](https://code.claude.com/docs/en/mcp).

### ChatGPT

From OpenAI's
[help article](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt):

1. Go to **Plugins** ([chatgpt.com/plugins](https://chatgpt.com/plugins)), click **+**,
   and choose **Add custom MCP server**.
2. Name it Legume Information System, and enter `https://mcp.legumeinfo.org` as its URL.
3. For authentication, choose **No authentication**.
4. Tick **I understand and want to continue**, then click **Create as a plugin**.

Once the
plugin is installed, start a new conversation, type `@` in the prompt box and choose
Legume Information System.

### Codex

Run:

```bash
codex mcp add lis --url https://mcp.legumeinfo.org
```

Or add these lines to `~/.codex/config.toml`:

```toml
[mcp_servers.lis]
url = "https://mcp.legumeinfo.org"
```

The Codex CLI, IDE extension and desktop app share this file. In the desktop app you
can also open **Settings → MCP servers**, click **Add server**, choose
**Streamable HTTP** and enter the URL. See the
[Codex MCP documentation](https://developers.openai.com/codex/mcp).

### Other

Many clients have a config file but field names vary between them, so check its documentation. For example, [OpenCode](https://opencode.ai/docs/mcp-servers/) looks like this:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "lis": {
      "type": "remote",
      "url": "https://mcp.legumeinfo.org"
    }
  }
}
```

Some also have a dedicated command:

```bash
opencode mcp add lis --url https://mcp.legumeinfo.org
```

## What it can do

The assistant chooses which tools to call. You do not need to name them. They fall into
these groups:

- **Data Store**: find collections and their files, look up genes and their curated
  functions, trace a dataset to the papers behind it, and compare assemblies through
  synteny.
- **InterMine**: search genes by function, and look up gene families, pangene sets,
  homologs, GO terms, expression, QTLs, GWAS results and marker positions.
- **Gene lists**: extract sequences for a set of genes, and link to them in JBrowse or
  the Genome Context Viewer.
- **Indexed files**: samtools, bcftools and tabix on remote BAM, VCF, FASTA and GFF3
  files.
- **Literature and NCBI**: search for papers, read open-access full text, and query
  NCBI.
- **Checking**: confirm that the DOIs, gene IDs and accessions in an answer exist.

Please see [docs/tools.md](docs/tools.md) for more detail.

## Run your own server

You can run the MCP server on your own computer or server with Docker, for example to
read genomics files on your own disk. See [docs/self-hosting.md](docs/self-hosting.md).
A server you run can also return typed JSON beside its text, for programs: see
[docs/structured-output.md](docs/structured-output.md).

## License

MIT. See [`LICENSE`](LICENSE).
