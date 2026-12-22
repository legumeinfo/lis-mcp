# Running your own server

Most people should connect to the hosted server at `https://mcp.legumeinfo.org` (see
the [README](../README.md)). Run your own if you want to:

- read BAM, VCF or other files on your own disk;
- allow write operations, such as `samtools sort` or `tabix_index`;
- use a particular catalog, or work offline;
- offer the MCP server to a group on your own network;
- work on the MCP server itself.

## Requirements

- **Docker**, with Compose for the long-running service. The image is built from a
  checkout of this repository and includes everything the server needs: DSCensor, the
  catalog reader, and NCBI's `datasets` and EDirect programs for `ncbi_datasets` and
  `ncbi_entrez`. The package itself is not published to PyPI.
- **Outbound HTTPS.** The server downloads the catalog when it starts and keeps it in a
  cache, so later restarts can use the cached copy.

Optionally, an `NCBI_API_KEY` raises the Entrez rate limit from 3 to 10 requests a
second.

Without the catalog, the `lis_*` tools say that the catalog is unavailable and name the
URL they tried. The other tools still work, and `verify_ids` marks collection IDs as
unchecked.

## Build the image

```bash
git clone https://github.com/legumeinfo/lis-mcp
cd lis-mcp
docker build -t lis-mcp .
```

The image does not include the catalog, so rebuild it only when the code changes.

## Run it as a service

`compose.yaml` builds the image and runs the server over HTTP at
`http://127.0.0.1:8000/mcp`. This is the recommended way to run your own server, whether
for yourself or for a group:

```bash
cp .env.example .env            # optional: an empty .env works
docker compose up -d --build
docker compose logs -f
docker compose down
```

Then point your client at the URL:

```bash
claude mcp add --transport http --scope user lis http://127.0.0.1:8000/mcp
codex mcp add lis --url http://127.0.0.1:8000/mcp
```

Over HTTP the server serves the read-only `public` toolset by default (see
[Toolsets](#toolsets)). The catalog is kept in a named volume, `lis-mcp-cache`, so a
restart during a GitHub outage still serves the last good catalog.

The container runs as an unprivileged user, on a read-only root filesystem, with every
Linux capability dropped. It can write only to the catalog volume and to two small
in-memory mounts: `/tmp` and the workspace `/work`, which is emptied on restart.

By default the port is open to this machine only. To serve other machines, set
`LIS_MCP_BIND=0.0.0.0` in `.env`, and put the server behind a proxy that handles
TLS; otherwise traffic, including the webhook secret, travels unencrypted.

## Run it for one client, with your own files

To read BAM, VCF or other files on your own disk, have the client start the container
itself over stdio, with your data directory mounted as the workspace `/work`. Over stdio
the server serves the `full` toolset, which can also write. Most clients that start
local servers accept this entry:

```json
{
  "mcpServers": {
    "lis": {
      "command": "docker",
      "args": ["run", "--rm", "-i",
               "-v", "/path/to/your/data:/work",
               "-v", "lis-mcp-cache:/var/cache/lis-mcp",
               "lis-mcp"]
    }
  }
}
```

Claude Desktop reads it from `claude_desktop_config.json` (**Settings → Developer →
Edit Config**). In Claude Code and Codex, run one of these:

```bash
claude mcp add --scope user lis -- docker run --rm -i -v /path/to/your/data:/work -v lis-mcp-cache:/var/cache/lis-mcp lis-mcp
codex mcp add lis -- docker run --rm -i -v /path/to/your/data:/work -v lis-mcp-cache:/var/cache/lis-mcp lis-mcp
```

`-i` keeps the container's input open; without it the server exits at once. Tools that
take a local file can open files only inside `/work`, so name files by their path there
(`/work/reads.bam`, or just `reads.bam`). The container runs as user ID 10001, so the
directory and its files must be readable by that user. Append `:ro` to the data mount to
keep the tools from changing it; for the `full` toolset to write into it, the directory
must also be writable by that user.

### Command-line options

Arguments after the image name go to the server (with Compose, to `command:` in
`compose.yaml`):

```bash
docker run --rm -i lis-mcp                                      # stdio: full toolset
docker run --rm -p 127.0.0.1:8000:8000 lis-mcp -t http --host 0.0.0.0   # HTTP: public toolset
docker run --rm -p 127.0.0.1:8000:8000 lis-mcp -t http --host 0.0.0.0 --toolset full
docker run --rm -i lis-mcp --allow-report                       # offer report_data_issue (needs a GitHub App)
```

The HTTP form needs `--host 0.0.0.0`. Otherwise the server listens only inside the
container, where the host cannot reach it. `-C DIR` confines local file arguments to
another directory than `/work`.

### Toolsets

The server serves one of two toolsets:

- **`public`**: the fixed set that the hosted server at `https://mcp.legumeinfo.org`
  serves and the Claude and ChatGPT directory listings describe. Nothing in it writes
  files. It is the default over HTTP.
- **`full`**: every tool, and the genomics tools write into the workspace. New tools
  join this toolset first, and `report_data_issue` is served only here. It is the
  default over stdio, where the client that starts the server is the only one using it.

`--toolset` or `LIS_MCP_TOOLSET` chooses one. The toolset alone decides whether tools
can write; there is no separate write flag. Over HTTP, the full toolset logs a warning
that every client shares one workspace: anyone who can reach the server can read or
replace the others' files.

The instructions the server sends name only the tools it serves. Where a tool is not
served, such as an NCBI tool on a server without NCBI's programs, they tell the model
what to carry to the client's other connectors instead.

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

`LIS_MCP_DEPLOYMENT=public` changes one thing: `report_data_issue` files a report only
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
2. **On a timer.** The same check runs every 24 hours. `LIS_MCP_CATALOG_POLL` sets the
   interval in seconds; `0` turns the check off.
3. **When a catalog is published.** A webhook can tell the server to fetch the new
   catalog at once.

To turn on the webhook, give the server a secret. With Compose, put it in `.env`:

```bash
echo "LIS_MCP_WEBHOOK_SECRET=$(openssl rand -hex 32)" >> .env
docker compose up -d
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
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$LIS_MCP_WEBHOOK_SECRET" | awk '{print $2}')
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

Set `LIS_MCP_CATALOG_PATH` to a local `catalog.json` to use it as it is. The server
then downloads nothing and does not poll, and the webhook replies `pinned`. Use this to
work offline or to repeat an analysis on the same data.

```bash
docker run --rm -i -v /path/to/catalog.json:/etc/lis-mcp/catalog.json:ro \
    -e LIS_MCP_CATALOG_PATH=/etc/lis-mcp/catalog.json lis-mcp
```

With Compose, uncomment the `./catalog.json` mount in `compose.yaml` and set
`LIS_MCP_CATALOG_PATH=/etc/lis-mcp/catalog.json` in `.env`.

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

By default the lines go to the server's output. With `LIS_MCP_LOG_DIR` set, they go to
`requests.log` in that directory instead, and the server's error records to
`errors.log`. Both start a new file at midnight UTC, and files older than
`LIS_MCP_LOG_DAYS` days (default 14) are deleted, checked hourly even when no requests
arrive. Compose sets `LIS_MCP_LOG_DIR=/var/log/lis-mcp`, on the `lis-mcp-logs` volume:

```bash
docker compose exec lis-mcp tail -f /var/log/lis-mcp/requests.log
```

Docker rotates its own log only by size, so on a public server keep `LIS_MCP_LOG_DIR`
set: the request lines hold client addresses.

## Web pages and the root address

Over HTTP, the server also serves two pages, rendered from the Markdown files in
`lis_mcp/pages/`: `/privacy-policy` and `/terms-of-service`. A page that still
carries its "DRAFT for approval" banner answers `404` until the banner is removed, so
deploying the code never publishes unapproved text.

At `/`, an MCP client is served MCP, exactly as at `/mcp`, so the server's address works
without a path. A browser opening `/` is redirected to this project on GitHub. A reverse proxy in front
of the server should pass every path through unchanged, for example with Apache:

```apache
ProxyPass        / http://127.0.0.1:8000/
ProxyPassReverse / http://127.0.0.1:8000/
```

Clients on protocol version 2025-11-25 or earlier hold a session. The server drops a
session after 7 days without activity, and the client then opens a new one.
`LIS_MCP_SESSION_IDLE_TIMEOUT` sets the limit in seconds; `none` keeps sessions until
the client closes them or the server restarts. Clients on protocol version 2026-07-28
hold no session.

The server does not offer `subscriptions/listen` streams, because its tool list does not
change while it runs. Set `FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN=true` to offer them.

## Configuration

All settings are environment variables. With Compose, put them in `.env`, which git
ignores because it holds the webhook secret. `.env.example` describes each one.

The server was called Legumista until 2026-12. Settings with the old `LEGUMISTA_` prefix
still work when the `LIS_MCP_` name is unset, and the server logs a reminder to rename
them at startup.

### Catalog

| Variable | Default | Effect |
| --- | --- | --- |
| `LIS_MCP_CATALOG_URL` | the latest datastore-metadata release | Where to download the catalog. |
| `LIS_MCP_CATALOG_PATH` | unset | Use this local `catalog.json`. Nothing is downloaded, and polling is off. |
| `LIS_MCP_CACHE_DIR` | `/var/cache/lis-mcp` in the image (`~/.cache/lis-mcp` outside it) | Where the downloaded catalog is kept. |
| `LIS_MCP_CATALOG_POLL` | `86400` | Seconds between checks for a new catalog. `0` turns checks off. |
| `LIS_MCP_WEBHOOK_SECRET` | unset | Turns on `POST /catalog/refresh`. |
| `LIS_MCP_DSCENSOR_PATH` | set in the image | Where to find DSCensor. Needed only outside the image, for development. |

### Server

| Variable | Default | Effect |
| --- | --- | --- |
| `LIS_MCP_HOME` | `/work` in the image | The only directory local file arguments may name. Same as `-C`. |
| `LIS_MCP_TOOLSET` | `public` over HTTP, `full` over stdio | Which tools to serve. See [Toolsets](#toolsets). `--toolset` overrides it. |
| `LIS_MCP_DEPLOYMENT` | `local` | `public` makes `report_data_issue` file only after the user confirms in the client's dialog. See [Write operations](#write-operations-and-file-access). |
| `LIS_MCP_SESSION_IDLE_TIMEOUT` | `604800` (7 days) | Seconds before an idle session is dropped. `none` keeps sessions. |
| `LIS_MCP_LOG_DIR` | unset (`/var/log/lis-mcp` with Compose) | Write request and error logs to daily files here instead of the server's output. See [Logs and sessions](#logs-and-sessions). |
| `LIS_MCP_LOG_DAYS` | `14` | Days of log files to keep. |
| `LIS_MCP_BIND`, `LIS_MCP_PORT` | `127.0.0.1`, `8000` | Compose only: the host address and port to publish on. |

### Outside services

| Variable | Default | Effect |
| --- | --- | --- |
| `LIS_MCP_CONTACT_EMAIL` | `you@example.org` | The address sent to OpenAlex, Crossref and Unpaywall, which give identified callers better rate limits, and to NCBI as EDirect's contact address (without it EDirect would send `<username>@<hostname>`). Set it on any shared server: `verify_ids` and retraction checks query Crossref once per DOI. |
| `NCBI_API_KEY` | unset | Raises the Entrez rate limit. |

### Genomics tools

| Variable | Default | Effect |
| --- | --- | --- |
| `LIS_MCP_PYSAM_ALLOWED_URLS` | unset (any public host) | Comma-separated `scheme://host[/path]` prefixes the genomics tools may open, matched by host. |
| `LIS_MCP_PYSAM_TIMEOUT` | `300` | Seconds before a `samtools` or `bcftools` call is stopped. |
| `LIS_MCP_PYSAM_WORKERS` | `4` | How many `samtools` and `bcftools` calls may run at once. |
| `LIS_MCP_PYSAM_MAX_FILE_BYTES` | 4 GiB | The largest file one write may produce. `0` removes the limit. Reads are limited to 64 MiB. |
| `LIS_MCP_INDEX_TTL` | `3600` | Seconds a downloaded remote index (`.tbi`, `.bai`, `.csi`) is reused before it is fetched again. |
| `LIS_MCP_EGRESS_PORTS` | `80,443` | Ports the genomics tools may connect to. |
| `LIS_MCP_EGRESS_MAX_SEND_BYTES` | `65536` | The most a genomics connection may send. A read sends about 1 KB. |
| `LIS_MCP_EGRESS_IDLE_SECONDS`, `LIS_MCP_EGRESS_MAX_SECONDS` | `60`, `900` | When a genomics connection is closed: after this long idle, and after this long in total. |

### InterMine tools

| Variable | Default | Effect |
| --- | --- | --- |
| `LIS_MCP_MINE_FETCH_MAX` | `300000` | The most rows fetched from one mine for one query. A reply that reaches the limit says so. |
| `LIS_MCP_MINE_SEARCH_MAX` | `30000` | The most keyword-search results `mine_search` fetches from one mine, per organism. |
| `LIS_MCP_MINE_FETCH_CHUNK`, `LIS_MCP_MINE_FETCH_WORKERS` | `10000`, `6` | Rows per request to a mine, and requests run at once per mine. |
| `LIS_MCP_MINE_TIME_BUDGET` | `45` | Seconds a call waits for a large fetch before it replies that the fetch is still running. The fetch continues, and the same call collects the result later. |
| `LIS_MCP_MINE_CACHE_ROWS` | `500000` | How many rows of merged results are kept for paging. |

### Browser links

| Variable | Default | Effect |
| --- | --- | --- |
| `LIS_MCP_JBROWSE_INSTANCE` | `all-genera` | The JBrowse instance `jbrowse_link` prefers when several have the assembly. |
| `LIS_MCP_JBROWSE_URL` | LIS all-genera | The instance `jbrowse_link` uses when the catalog does not record which instances have an assembly. |
| `LIS_MCP_GCV_URL` | `https://gcv2.legumeinfo.org/` | The Genome Context Viewer `gcv_link` opens when the catalog names none. |
| `LIS_MCP_GCV_SOURCE` | `lis` | The GCV source `gcv_link` uses when the catalog does not record which sources have an annotation. |

### Issue reports

`report_data_issue` files issues as a GitHub App, never as a person. The server offers
it only when started with `--allow-report` and with an App configured. Give the App one
permission, Issues (read and write), and install it only on the repository that receives
the reports.

| Variable | Default | Effect |
| --- | --- | --- |
| `LIS_MCP_GITHUB_APP_ID` | unset | The App's ID. |
| `LIS_MCP_GITHUB_APP_KEY_FILE` | unset | Path to the App's private key (PEM). Mount it read-only. The key never leaves the server. |
| `LIS_MCP_GITHUB_APP_INSTALLATION_ID` | looked up | The App's installation ID. |
| `LIS_MCP_REPORT_REPOS` | the development fork | Where reports go, as `service=owner/repo#label` pairs. |
| `LIS_MCP_METADATA_REPO` | `matthewwiese/datastore-metadata` | The repository whose READMEs are read again, at the catalog's commit, to check a report. |
| `LIS_MCP_REPORT_DAILY_LIMIT` | `20` | The most issues one server may file in a day. |

## Development

Work on the server itself needs Python 3.11 or later, outside Docker:

```bash
pip install -e . pytest
scripts/fetch-dscensor.sh     # DSCensor, which the catalog-backed tests need
python -m pytest -q
```

`lis-mcp` then runs the server from the checkout. DSCensor is not on PyPI: the script
clones the `legumista-interop` branch of `legumeinfo/microservices` into `_deps/`, and
`LIS_MCP_DSCENSOR_PATH` points the server at its `dscensor/` directory. NCBI's programs
must be on `PATH` for the NCBI tools to be served.

The tests run offline and fail if one tries to use the network.
[`AGENTS.md`](../AGENTS.md) explains how the code is organised and the rules it follows.

A program that calls the server through FastMCP's `Client.call_tool` gets a `ToolError`
when a tool fails, unless it passes `raise_on_error=False`.

### Publishing a release

The [MCP Registry](https://registry.modelcontextprotocol.io) lists the hosted server,
`https://mcp.legumeinfo.org`, from [`server.json`](../server.json), under the name
`org.legumeinfo/mcp`. The registry stores that file, not the code, and the package is
not published to PyPI. The registry is still a preview, so its rules may change; see its
[authentication guide](https://github.com/modelcontextprotocol/registry/blob/main/docs/modelcontextprotocol-io/authentication.mdx).

Publishing under `org.legumeinfo` is proved with a DNS TXT record on `legumeinfo.org`,
made once from a signing key (OpenSSL 3 or later):

```bash
# Once: make the key pair and print the TXT record. Keep key.pem secret and outside
# the checkout; anyone holding it can publish under org.legumeinfo.
openssl genpkey -algorithm Ed25519 -out key.pem
PUBLIC_KEY="$(openssl pkey -in key.pem -pubout -outform DER | tail -c 32 | base64)"
echo "legumeinfo.org. IN TXT \"v=MCPv1; k=ed25519; p=${PUBLIC_KEY}\""
```

Add that record at the apex, `legumeinfo.org` itself, not at a name such as
`_mcp-registry.legumeinfo.org`, where the registry does not look. When you change keys,
remove the old record, or the registry may try it first and fail.

Then, for each release:

```bash
MCP_PRIVATE_KEY="$(openssl pkey -in key.pem -noout -text | sed -n '/priv:/,/pub:/p' | sed '1d;$d' | tr -d ' :\n')" \
  mcp-publisher login dns --domain legumeinfo.org
mcp-publisher publish           # send server.json to the registry
```

Each version can be published only once, so bump `version` in `server.json` and
`pyproject.toml` together before publishing; `tests/test_distribution.py` checks that
they match. The `Dockerfile` carries the
`io.modelcontextprotocol.server.name` label, which the registry uses to verify a
container image.
