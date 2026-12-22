"""Distribution-coherence tests — invariants that silently drift on a release and break
publishing: the official MCP Registry manifest (server.json) must stay in lockstep with
the package and point at the hosted server. Pure file checks: no network."""
import json
import pathlib
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _pyproject():
    with open(ROOT / "pyproject.toml", "rb") as f:
        return tomllib.load(f)


def test_server_json_lists_the_hosted_server():
    """The registry lists the hosted server by its URL; the package is not on PyPI, so
    server.json must not claim a package entry the registry would fail to verify. Its
    version tracks pyproject's, which is what drifts when a release forgets one."""
    proj = _pyproject()["project"]
    doc = json.loads((ROOT / "server.json").read_text())
    assert doc["version"] == proj["version"]
    assert doc["remotes"] == [{"type": "streamable-http", "url": "https://mcp.legumeinfo.org"}]
    assert "packages" not in doc
    # Proved by a DNS TXT record on legumeinfo.org, the domain the URL is on.
    assert doc["name"].startswith("org.legumeinfo/")
    label = f'LABEL io.modelcontextprotocol.server.name="{doc['name']}"'
    assert label in (ROOT / "Dockerfile").read_text()
    # The plugins connect to the same server.
    plugin = json.loads((ROOT / "plugins" / "lis" / ".mcp.json").read_text())
    assert plugin["mcpServers"]["lis"]["url"] == doc["remotes"][0]["url"]


def test_dockerfile_smoke_check_names_only_tools_that_exist():
    """The image's build-time smoke check asserts a hardcoded set of tool names. Renaming
    a tool without updating it fails the Docker build long after the test suite is green —
    which is exactly how `legumemine_gene_orthologs` -> `legumemine_gene_family_members`
    broke it. Catch the drift here instead.

    Only one direction is checked: every name the Dockerfile asserts must be served. The
    reverse is deliberately not required, because the list is a hand-picked smoke sample,
    not an inventory."""
    import re
    from lis_mcp.tools_lis import lis_tools
    from lis_mcp.tools_mine import mine_tools
    from lis_mcp.tools_literature import literature_tools
    from lis_mcp.tools_ncbi import ncbi_tools
    from lis_mcp.tools_pysam import bio_tools
    from lis_mcp.tools_verify import verify_tools
    from lis_mcp.tools_function import function_tools

    served = {t.name for t in (literature_tools() + ncbi_tools() + lis_tools() + function_tools()
                               + mine_tools() + bio_tools()
                               + verify_tools())}
    text = (ROOT / "Dockerfile").read_text()
    block = text.split("missing = {", 1)[1].split("} \\", 1)[0]
    asserted = set(re.findall(r"'([a-z0-9_]+)'", block))
    assert asserted, "could not parse the Dockerfile's tool assertion"
    assert asserted <= served, f"Dockerfile asserts tools that are not served: {sorted(asserted - served)}"
