# Running your own server

Most people should connect to the hosted server at `https://mcp.legumeinfo.org` (see
the [README](../README.md)). Run your own if you want to:

- read BAM, VCF or other files on your own disk;
- allow write operations, such as `samtools sort` or `tabix_index`;
- use a particular catalog, or work offline;
- offer Legumista to a group on your own network;
- work on Legumista itself.

## Requirements

- **Python 3.11 or later.** `pip install legumista` installs the server and every tool.
- **Outbound HTTPS.** The server downloads the catalog when it starts and caches it, so
  later restarts can use the cached copy.
- **DSCensor**, the catalog reader. It is not yet on PyPI. Check out the
  `legumista-interop` branch of `legumeinfo/microservices` and set
  `LEGUMISTA_DSCENSOR_PATH` to its `dscensor/` directory. The container image includes
  it.
- **NCBI's `datasets` and EDirect** on `PATH`, for `ncbi_datasets` and `ncbi_entrez`.
  They are optional: each tool is served only where its programs are found. An `NCBI_API_KEY`
  raises the Entrez rate limit from 3 to 10 requests a second. The container image
  includes both.

Without the catalog or DSCensor, the `lis_*` tools say that the catalog is
unavailable and name the URL they tried. The other tools still work, and `verify_ids`
marks collection IDs as unchecked.

## Run it on your computer

`uvx`, from [uv](https://docs.astral.sh/uv/), runs Legumista without a separate install
step. Most clients that start local servers accept this entry:

```json
{
  "mcpServers": {
    "legumista": {
      "command": "uvx",
      "args": ["legumista", "mcp", "-C", "/path/to/your/data"]
    }
  }
}
```

Claude Desktop reads it from `claude_desktop_config.json` (**Settings → Developer →
Edit Config**). In Claude Code and Codex, run one of these:

```bash
claude mcp add --scope user legumista -- uvx legumista mcp -C /path/to/your/data
codex mcp add legumista -- uvx legumista mcp -C /path/to/your/data
```

Tools that take a local file can open files only inside the directory that `-C` names.
Without `-C`, that directory is wherever the client starts the server, and a desktop
client may start it somewhere unexpected. If a desktop client cannot find `uvx`, give
its full path, which `which uvx` prints.

### Command-line options

```bash
legumista mcp                        # stdio, for a client to start: full toolset
legumista mcp -t http --port 8000    # an HTTP server at http://127.0.0.1:8000/mcp: public toolset
legumista mcp -t http --toolset full # an HTTP server with every tool
legumista mcp -C /data               # confine local file arguments to /data
legumista mcp --allow-report         # full toolset: offer report_data_issue (needs a GitHub App)
```

### Toolsets

The server serves one of two toolsets:

- **`public`**: the fixed set that the hosted server at `https://mcp.legumeinfo.org`
  serves and the Claude and ChatGPT directory listings describe. Nothing in it writes
  files. It is the default over HTTP.
- **`full`**: every tool, and the genomics tools write into the workspace. New tools
  join this toolset first, and `report_data_issue` is served only here. It is the
  default over stdio, where the client that starts the server is the only one using it.

`--toolset` or `LEGUMISTA_TOOLSET` chooses one. The toolset alone decides whether tools
can write; there is no separate write flag. Over HTTP, the full toolset logs a warning
that every client shares one workspace: anyone who can reach the server can read or
replace the others' files.

The instructions the server sends name only the tools it serves. Where a tool is not
served, such as an NCBI tool on a server without NCBI's programs, they tell the model
what to carry to the client's other connectors instead.

## Run it as a service

`compose.yaml` builds an image from this checkout and runs the server over HTTP at
`http://127.0.0.1:8000/mcp`:

```bash
cp .env.example .env            # optional: an empty .env works
docker compose up -d --build
docker compose logs -f
docker compose down
```

The image includes DSCensor and NCBI's command-line tools. It does not include the
catalog, which the server downloads when it starts and keeps in a named volume. You
therefore rebuild the image only when the code changes.

The container runs as an unprivileged user, on a read-only root filesystem, with every
Linux capability dropped. It can write only to the catalog volume and to two small
in-memory mounts: `/tmp` and the workspace `/work`, which is emptied on restart.

By default the port is open to this machine only. To serve other machines, set
`LEGUMISTA_BIND=0.0.0.0` in `.env`, and put the server behind a proxy that handles
TLS; otherwise traffic, including the webhook secret, travels unencrypted.

To run the image without Compose:

```bash
docker build -t legumista .
docker run --rm -i legumista                                   # stdio
docker run --rm -d -p 127.0.0.1:8000:8000 legumista -t http --host 0.0.0.0
```

The HTTP form needs `--host 0.0.0.0`. Otherwise the server listens only inside the
container, where the host cannot reach it.

## Write operations and file access

In the public toolset, `samtools` and
`bcftools` only read, `tabix_index` is not served, and `extract_features` returns only as
many sequences as fit in one reply. In the full toolset, these tools may write files
inside the workspace, and `extract_features` writes
large results to a FASTA file and a BED file there. `tabix_index` writes `<file>.gz` and
`<file>.gz.tbi` beside the file it indexes, replacing any existing pair.

The server decides what counts as a read from a fixed list: each read subcommand, and
the options known not to write anything. Any other subcommand or option, such as `-o`,
`view -U`, `fastq -1` or `--write-index`, counts as a write.

Each `samtools` and `bcftools` call runs in its own process, with a time limit and a
limit on the size of any file it writes. These processes reach the network only through
a proxy built into the server. The proxy refuses any address that is not public,
including the targets of redirects. This keeps the tools away from private services
such as a cloud provider's metadata endpoint. The tools never write to a remote host:
the server refuses output URLs, and the proxy limits how much a connection may send.

Every tool tells clients honestly whether it can write (`readOnlyHint`), whether a
write can replace existing data (`destructiveHint`), and whether it reaches services
outside LIS (`openWorldHint`). In the public toolset no tool can write files, so clients
have nothing to ask the user about.

`LEGUMISTA_DEPLOYMENT=public` changes one thing: `report_data_issue` files a report only
after the user confirms in the client's own dialog, never on the agent's word after a
preview. Set it on a shared server.

## Keeping the catalog current

`lis-autocontent populate-catalog` builds the catalog, and each build is published as
a release asset of
[datastore-metadata](https://github.com/matthewwiese/datastore-metadata/releases). A
running server picks up a new catalog in three ways.

1. **At startup.** The server asks for the catalog, sending the `ETag` and
   `Last-Modified` values it last saw. If the catalog has not changed, the reply is a
   `304` and nothing is downloaded.
2. **On a timer.** The same check runs every 24 hours. `LEGUMISTA_CATALOG_POLL` sets the
   interval in seconds; `0` turns the check off.
3. **When a catalog is published.** A webhook can tell the server to fetch the new
   catalog at once.

To turn on the webhook, start the server with a secret:

```bash
LEGUMISTA_WEBHOOK_SECRET=$(openssl rand -hex 32) legumista mcp -t http --host 0.0.0.0
```

This adds the route `POST /catalog/refresh`. Without a secret, the route does not exist.
The server checks each request with GitHub's `X-Hub-Signature-256` scheme: an
HMAC-SHA256 of the body, keyed with the secret.

In the datastore-metadata repository, add a webhook under **Settings → Webhooks**. Point
it at `https://<your-host>/catalog/refresh`, with the same secret and the content type
`application/json`. Each published release then refreshes the server. GitHub's `ping`
event gets an answer without a fetch.

To send the request yourself, for example from a CI system other than GitHub:

```bash
BODY='{"action":"published"}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$LEGUMISTA_WEBHOOK_SECRET" | awk '{print $2}')
curl -fsS -X POST http://127.0.0.1:8000/catalog/refresh \
  -H "X-Hub-Signature-256: sha256=$SIG" \
  -H 'Content-Type: application/json' \
  -d "$BODY"
```

The reply says `updated`, `unchanged`, `pinned` or `error`, with a reason. A failed
refresh answers `502`, so GitHub shows the delivery as failed.

**A bad catalog does not replace a good one.** The server swaps in a new catalog only
after it has parsed, contains a non-empty `collections` list and a `stats` object, and
has loaded in DSCensor. Otherwise the server keeps the catalog it had. The check exists
because a bad download often looks plausible: a login page, a storage error document, or
a cut-off transfer.

**A connected client keeps its old summary.** The server sends its catalog summary to a
client once, when the client connects. After a refresh, every tool reply uses the new
catalog, but a client that was already connected keeps the old summary until it
reconnects. The summary counts each species' collections by type, so any new
collection changes it.

### Using a fixed catalog

Set `LEGUMISTA_CATALOG_PATH` to a local `catalog.json` to use it as it is. The server
then downloads nothing and does not poll, and the webhook replies `pinned`. Use this to
work offline or to repeat an analysis on the same data.

```bash
docker run --rm -i -v /path/to/catalog.json:/etc/legumista/catalog.json:ro \
    -e LEGUMISTA_CATALOG_PATH=/etc/legumista/catalog.json legumista
```

With Compose, uncomment the `./catalog.json` mount in `compose.yaml` and set
`LEGUMISTA_CATALOG_PATH=/etc/legumista/catalog.json` in `.env`.

The server never picks up a `catalog.json` from its working directory on its own. That
directory is often the workspace the tools can write to, and a file a tool wrote there
could otherwise replace the catalog.

## Logs and sessions

Over HTTP, the server writes one line for each request when the reply ends, instead of
uvicorn's access log:

```text
[req] 2026-12-08T22:54:59.357Z POST /mcp 200 sse rpc=initialize#0 sess=new:19c23112 open=1 ip=198.51.100.9 ua="node" ms=2 bytes=30456 end=complete
```

The line gives:

- the time the request started (UTC), and how long it took;
- the JSON-RPC method, with the tool's name for a `tools/call`;
- a short hash of the session ID (the ID itself is never logged);
- the number of open sessions;
- the client's address, as Cloudflare or the proxy reports it, and its User-Agent;
- how the reply ended: `complete`, `error`, or `incomplete` when the client left first,
  which is normal when a client closes an event stream.

`GET /health` answers `200` and is not logged. The Compose health check uses it.

Clients on protocol version 2025-11-25 or earlier hold a session. The server drops a
session after 7 days without activity, and the client then opens a new one.
`LEGUMISTA_SESSION_IDLE_TIMEOUT` sets the limit in seconds; `none` keeps sessions until
the client closes them or the server restarts. Clients on protocol version 2026-07-28
hold no session.

The server does not offer `subscriptions/listen` streams, because its tool list does not
change while it runs. Set `FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN=true` to offer them.

## Configuration

All settings are environment variables. With Compose, put them in `.env`, which git
ignores because it holds the webhook secret. `.env.example` describes each one.

### Catalog

| Variable | Default | Effect |
| --- | --- | --- |
| `LEGUMISTA_CATALOG_URL` | the latest datastore-metadata release | Where to download the catalog. |
| `LEGUMISTA_CATALOG_PATH` | unset | Use this local `catalog.json`. Nothing is downloaded, and polling is off. |
| `LEGUMISTA_CACHE_DIR` | `~/.cache/legumista` (`/var/cache/legumista` in the image) | Where the downloaded catalog is kept. |
| `LEGUMISTA_CATALOG_POLL` | `86400` | Seconds between checks for a new catalog. `0` turns checks off. |
| `LEGUMISTA_WEBHOOK_SECRET` | unset | Turns on `POST /catalog/refresh`. |
| `LEGUMISTA_DSCENSOR_PATH` | unset | Where to find DSCensor. |

### Server

| Variable | Default | Effect |
| --- | --- | --- |
| `LEGUMISTA_HOME` | the launch directory | The only directory local file arguments may name. Same as `-C`. |
| `LEGUMISTA_TOOLSET` | `public` over HTTP, `full` over stdio | Which tools to serve. See [Toolsets](#toolsets). `--toolset` overrides it. |
| `LEGUMISTA_DEPLOYMENT` | `local` | `public` makes `report_data_issue` file only after the user confirms in the client's dialog. See [Write operations](#write-operations-and-file-access). |
| `LEGUMISTA_SESSION_IDLE_TIMEOUT` | `604800` (7 days) | Seconds before an idle session is dropped. `none` keeps sessions. |
| `LEGUMISTA_BIND`, `LEGUMISTA_PORT` | `127.0.0.1`, `8000` | Compose only: the host address and port to publish on. |

### Outside services

| Variable | Default | Effect |
| --- | --- | --- |
| `LEGUMISTA_CONTACT_EMAIL` | `you@example.org` | The address sent to OpenAlex, Crossref and Unpaywall, which give identified callers better rate limits, and to NCBI as EDirect's contact address (without it EDirect would send `<username>@<hostname>`). Set it on any shared server: `verify_ids` and retraction checks query Crossref once per DOI. |
| `NCBI_API_KEY` | unset | Raises the Entrez rate limit. |

### Genomics tools

| Variable | Default | Effect |
| --- | --- | --- |
| `LEGUMISTA_PYSAM_ALLOWED_URLS` | unset (any public host) | Comma-separated `scheme://host[/path]` prefixes the genomics tools may open, matched by host. |
| `LEGUMISTA_PYSAM_TIMEOUT` | `300` | Seconds before a `samtools` or `bcftools` call is stopped. |
| `LEGUMISTA_PYSAM_WORKERS` | `4` | How many `samtools` and `bcftools` calls may run at once. |
| `LEGUMISTA_PYSAM_MAX_FILE_BYTES` | 4 GiB | The largest file one write may produce. `0` removes the limit. Reads are limited to 64 MiB. |
| `LEGUMISTA_INDEX_TTL` | `3600` | Seconds a downloaded remote index (`.tbi`, `.bai`, `.csi`) is reused before it is fetched again. |
| `LEGUMISTA_EGRESS_PORTS` | `80,443` | Ports the genomics tools may connect to. |
| `LEGUMISTA_EGRESS_MAX_SEND_BYTES` | `65536` | The most a genomics connection may send. A read sends about 1 KB. |
| `LEGUMISTA_EGRESS_IDLE_SECONDS`, `LEGUMISTA_EGRESS_MAX_SECONDS` | `60`, `900` | When a genomics connection is closed: after this long idle, and after this long in total. |

### InterMine tools

| Variable | Default | Effect |
| --- | --- | --- |
| `LEGUMISTA_MINE_FETCH_MAX` | `300000` | The most rows fetched from one mine for one query. A reply that reaches the limit says so. |
| `LEGUMISTA_MINE_SEARCH_MAX` | `30000` | The most keyword-search results `mine_search` fetches from one mine, per organism. |
| `LEGUMISTA_MINE_FETCH_CHUNK`, `LEGUMISTA_MINE_FETCH_WORKERS` | `10000`, `6` | Rows per request to a mine, and requests run at once per mine. |
| `LEGUMISTA_MINE_TIME_BUDGET` | `45` | Seconds a call waits for a large fetch before it replies that the fetch is still running. The fetch continues, and the same call collects the result later. |
| `LEGUMISTA_MINE_CACHE_ROWS` | `500000` | How many rows of merged results are kept for paging. |

### Browser links

| Variable | Default | Effect |
| --- | --- | --- |
| `LEGUMISTA_JBROWSE_INSTANCE` | `all-genera` | The JBrowse instance `jbrowse_link` prefers when several have the assembly. |
| `LEGUMISTA_JBROWSE_URL` | LIS all-genera | The instance `jbrowse_link` uses when the catalog does not record which instances have an assembly. |
| `LEGUMISTA_GCV_URL` | `https://gcv2.legumeinfo.org/` | The Genome Context Viewer `gcv_link` opens when the catalog names none. |
| `LEGUMISTA_GCV_SOURCE` | `lis` | The GCV source `gcv_link` uses when the catalog does not record which sources have an annotation. |

### Issue reports

`report_data_issue` files issues as a GitHub App, never as a person. The server offers
it only when started with `--allow-report` and with an App configured. Give the App one
permission, Issues (read and write), and install it only on the repository that receives
the reports.

| Variable | Default | Effect |
| --- | --- | --- |
| `LEGUMISTA_GITHUB_APP_ID` | unset | The App's ID. |
| `LEGUMISTA_GITHUB_APP_KEY_FILE` | unset | Path to the App's private key (PEM). Mount it read-only. The key never leaves the server. |
| `LEGUMISTA_GITHUB_APP_INSTALLATION_ID` | looked up | The App's installation ID. |
| `LEGUMISTA_REPORT_REPOS` | the development fork | Where reports go, as `service=owner/repo#label` pairs. |
| `LEGUMISTA_METADATA_REPO` | `matthewwiese/datastore-metadata` | The repository whose READMEs are read again, at the catalog's commit, to check a report. |
| `LEGUMISTA_REPORT_DAILY_LIMIT` | `20` | The most issues one server may file in a day. |

## Development

```bash
pip install -e . pytest
scripts/fetch-dscensor.sh     # DSCensor, which the catalog-backed tests need
python -m pytest -q
```

The tests run offline and fail if one tries to use the network.
[`AGENTS.md`](../AGENTS.md) explains how the code is organised and the rules it follows.

A program that calls the server through FastMCP's `Client.call_tool` gets a `ToolError`
when a tool fails, unless it passes `raise_on_error=False`.

### Publishing a release

The [MCP Registry](https://registry.modelcontextprotocol.io) lists Legumista from
[`server.json`](../server.json), under the name `io.github.legumeinfo/legumista`. The
registry stores that file, not the code. It confirms that we own the name by finding the
`mcp-name:` comment at the top of `README.md`, which PyPI shows as the package
description.

```bash
uv build && uv publish          # 1. upload the package to PyPI
mcp-publisher login github      # 2. prove ownership of io.github.legumeinfo
mcp-publisher publish           # 3. send server.json to the registry
```

Keep the `version` in `server.json` the same as in `pyproject.toml`;
`tests/test_distribution.py` checks this. The `Dockerfile` carries the
`io.modelcontextprotocol.server.name` label, which the registry uses to verify a
container image.
