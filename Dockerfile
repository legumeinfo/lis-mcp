# Container distribution of the Legume Information System (LIS) MCP server (stdio by default).
#
# This image is how the server is distributed for local use (see docs/self-hosting.md);
# the package is not on PyPI. compose.yaml runs it as a long-lived HTTP service. The OCI
# label lets the official MCP Registry verify an `oci` package entry, should an image
# ever be pushed to a public registry.
#
#   docker build -t lis-mcp .
#   docker run --rm -i lis-mcp                         # stdio; -i keeps stdin open
#   docker run --rm -d --name lis-mcp -p 8000:8000 \
#       lis-mcp -t http --host 0.0.0.0              # HTTP at http://127.0.0.1:8000/mcp
#
# The transport flag is `-t http` / `--transport http` (there is no `--http`), and
# `--host 0.0.0.0` is required: bound to the default 127.0.0.1 the server is reachable
# only from inside the container. Without `-t http` the entrypoint starts a stdio server,
# which sees EOF immediately unless `-i` is passed and exits — that exit is the symptom
# of a missing transport flag, not a crash.
#
# Unlike a bare `pip install`, this image also carries the EXTERNAL CLIs that four of the
# served tools shell out to, so the whole advertised toolset works out of the box:
#
#   ncbi_datasets  ->  NCBI `datasets`
#   ncbi_entrez    ->  NCBI EDirect (esearch/efetch/esummary/xtract)
#
# samtools/bcftools need no system package: pysam's manylinux wheels bundle htslib and
# both command suites, so the genomics tools install without a C toolchain.
#
# The lis_* tools read a CATALOG rather than crawling data.legumeinfo.org. The catalog is
# DATA, not code: it is NOT baked into this image. The server downloads it on startup from
# LIS_MCP_CATALOG_URL and caches it under LIS_MCP_CACHE_DIR, so a rebuilt catalog
# reaches a running container without a new image. The build stays hermetic -- nothing is
# fetched here.
#
# Persist the cache across restarts (optional, but it means a restart during a GitHub
# outage still comes up serving the last good catalog):
#
#   docker run -v lis-mcp-cache:/var/cache/lis-mcp ... lis-mcp
#
# Pin a specific catalog instead, bypassing the download entirely. The pin is named by an
# environment variable and mounted outside /work, the workspace the genomics tools may
# write into — nothing a tool writes can change which catalog the server serves:
#
#   docker run --rm -i -v /path/to/catalog.json:/etc/lis-mcp/catalog.json:ro \
#       -e LIS_MCP_CATALOG_PATH=/etc/lis-mcp/catalog.json lis-mcp
#
# Refresh a running container the moment a new catalog is published -- set a secret and
# point a GitHub webhook (or any signed POST) at /catalog/refresh:
#
#   docker run -e LIS_MCP_WEBHOOK_SECRET=... -p 8000:8000 lis-mcp -t http --host 0.0.0.0
#
# The `dscensor` package supplies the CatalogController and IS cloned below, since it is
# not on PyPI yet.
FROM python:3.12-slim

LABEL io.modelcontextprotocol.server.name="org.legumeinfo/mcp"

ENV PYTHONUNBUFFERED=1

# Optional: an NCBI API key raises the Entrez rate limit from 3 to 10 requests/second.
# EDirect picks it up from the environment. Pass at run time:
#   docker run -e NCBI_API_KEY=... lis-mcp
#   https://ncbiinsights.ncbi.nlm.nih.gov/2017/11/02/new-api-keys-for-the-e-utilities/

# ca-certificates: htslib's vendored libcurl needs a CA bundle to read https:// genomics
#   files (the base image ships one, but an explicit install keeps that a stated
#   requirement rather than an inherited accident — see tools_pysam._ensure_ca_bundle).
# curl: fetches the NCBI CLIs below. bash/perl are already in the base image and are
#   what the EDirect scripts run on.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# --- NCBI Datasets CLI (static single-file binaries) ---------------------------------
# TARGETARCH is supplied by BuildKit; default to amd64 for a plain `docker build`.
ARG TARGETARCH=amd64
RUN set -eux; \
    case "$TARGETARCH" in \
      amd64) ncbi_arch=linux-amd64 ;; \
      arm64) ncbi_arch=linux-arm64 ;; \
      *) echo "unsupported TARGETARCH: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    base=https://ftp.ncbi.nlm.nih.gov/pub/datasets/command-line/v2/"$ncbi_arch"; \
    for tool in datasets dataformat; do \
      curl -fsSL -o /usr/local/bin/"$tool" "$base/$tool"; \
      chmod +x /usr/local/bin/"$tool"; \
    done; \
    datasets --version

# --- NCBI EDirect --------------------------------------------------------------------
# The tarball holds the driver scripts (esearch/efetch/esummary/nquire, all bash) but NOT
# the compiled helpers: `xtract` is a dispatcher that execs `xtract.<platform>`, which is
# published separately per architecture. Fetch those too, or every esearch pipeline fails
# at the first xtract with "Unable to locate xtract executable".
ENV PATH=/opt/edirect:$PATH
RUN set -eux; \
    case "$TARGETARCH" in \
      amd64) edirect_platform=Linux ;; \
      arm64) edirect_platform=ARM64 ;; \
      *) echo "unsupported TARGETARCH: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    mkdir -p /opt; \
    curl -fsSL https://ftp.ncbi.nlm.nih.gov/entrez/entrezdirect/edirect.tar.gz \
      | tar -xz -C /opt; \
    for tool in xtract transmute rchive; do \
      curl -fsSL -o /tmp/"$tool".gz \
        "https://ftp.ncbi.nlm.nih.gov/entrez/entrezdirect/$tool.$edirect_platform.gz"; \
      gunzip -c /tmp/"$tool".gz > /opt/edirect/"$tool"."$edirect_platform"; \
      chmod +x /opt/edirect/"$tool"."$edirect_platform"; \
      rm -f /tmp/"$tool".gz; \
    done; \
    esearch -help >/dev/null; \
    echo '<a><b>ok</b></a>' | xtract -pattern a -element b

# --- DSCensor (catalog data structures, not its HTTP server) -------------------------
# The lis_* tools read the catalog through DSCensor's CatalogController, so it is a hard
# requirement of this image. It is not on PyPI yet, and `legumista-interop` is where the
# catalog reader lives until it merges; both become a plain `pip install dscensor` then.
#
# We put the source on the path rather than pip-installing it: the `dscensor`
# distribution declares aiohttp/aiohttp-cors/uvloop for the HTTP server half we do not
# use, and dscensor.catalog is pure stdlib at import time, so none of those are needed.
#
# NOTE: LIS-autocontent is deliberately NOT installed here. It *builds* catalogs, which
# happens in CI or by hand; this server only ever reads the catalog.json it produces.
ARG DSCENSOR_REPO=https://github.com/legumeinfo/microservices.git
ARG DSCENSOR_REF=legumista-interop
ENV LIS_MCP_DSCENSOR_PATH=/opt/dscensor
RUN set -eux; \
    apt-get update && apt-get install -y --no-install-recommends git; \
    rm -rf /var/lib/apt/lists/*; \
    git clone --depth 1 --branch "$DSCENSOR_REF" "$DSCENSOR_REPO" /tmp/microservices; \
    mv /tmp/microservices/dscensor "$LIS_MCP_DSCENSOR_PATH"; \
    rm -rf /tmp/microservices; \
    test -f "$LIS_MCP_DSCENSOR_PATH/dscensor/catalog.py" \
      || { echo "ERROR: $DSCENSOR_REF carries no dscensor/catalog.py" >&2; exit 1; }

WORKDIR /src
COPY . /src
RUN pip install --no-cache-dir .

# Run unprivileged. If any guard is ever bypassed, a write lands as this user — able to
# touch only the workspace and the cache below — rather than as root. The two
# directories are created and chowned BEFORE the VOLUME line, so a new named volume
# inherits the ownership. (A cache volume created by an older, root-run image stays
# root-owned: `docker volume rm lis-mcp-cache` once, or chown it, and the next start
# re-downloads the catalog.)
RUN groupadd --system --gid 10001 lis-mcp \
    && useradd --system --uid 10001 --gid 10001 --no-create-home \
        --home-dir /nonexistent --shell /usr/sbin/nologin lis-mcp \
    && mkdir -p /var/cache/lis-mcp /var/log/lis-mcp /work \
    && chown lis-mcp:lis-mcp /var/cache/lis-mcp /var/log/lis-mcp /work

# The downloaded catalog lands here, and htslib's scratch directory (the genomics
# workers' cwd, where remote indexes are cached) beside it. A named volume on this path
# survives `docker run --rm` and restarts, so a container that starts while the release
# host is unreachable still has its last good catalog to fall back on.
ENV LIS_MCP_CACHE_DIR=/var/cache/lis-mcp
VOLUME /var/cache/lis-mcp

# The workspace: local file arguments to the genomics tools are confined here, and
# the full toolset's output lands here.
WORKDIR /work
USER lis-mcp

# Fail the build if the served toolset is not actually complete: every tool the MCP
# server advertises must be present, and the four CLI-backed ones must really be callable.
RUN set -eux; \
    python -c "\
from lis_mcp.mcp_server import build_server, _HANDLERS; \
build_server(); \
missing = {'lis_find','lis_files','lis_gene','samtools','bcftools','read_region',\
'ncbi_datasets','ncbi_entrez','read_paper',\
'mine_gene','mine_gene_symbol',\
'mine_gene_family_members','mine_trait',\
'mine_marker_position','verify_ids','lis_synteny','lis_gene_function'} \
- set(_HANDLERS); \
assert not missing, missing; \
print(len(_HANDLERS), 'tools served')"; \
    python -c "\
import shutil; \
missing = [b for b in ('datasets','esearch','efetch','esummary','xtract') if not shutil.which(b)]; \
assert not missing, missing; \
print('external CLIs OK')"; \
    python -c "\
import pysam, importlib; \
importlib.import_module('pysam.bcftools'); \
print('htslib', pysam.__samtools_version__)"; \
    python -c "\
import sys, os; sys.path.insert(0, os.environ['LIS_MCP_DSCENSOR_PATH']); \
from dscensor.catalog import CatalogController; \
print('dscensor CatalogController importable')"; \
    python -c "\
from lis_mcp import catalog_source as s, webhook as w; \
assert s.catalog_url().startswith('https://'), s.catalog_url(); \
assert s.cache_dir().is_dir(), s.cache_dir(); \
assert w.register.__doc__; \
print('catalog source', s.catalog_url()); \
print('cache dir', s.cache_dir())"

# Everything is one command: start the MCP server with `lis-mcp` (stdio by default).
# Extra args (e.g. -t http, --toolset full) pass straight through.
# Documents the HTTP port; publish it with -p. Deliberately no HEALTHCHECK: the
# default transport is stdio, which serves no HTTP endpoint, so a baked-in probe
# would mark every stdio container unhealthy. For a long-running HTTP server pass
# one at run time instead:
#   --health-cmd 'curl -fsS -o /dev/null http://127.0.0.1:8000/health'
# (the HTTP server answers GET /health with 200, and leaves it out of its request log.)
EXPOSE 8000

ENTRYPOINT ["lis-mcp"]
