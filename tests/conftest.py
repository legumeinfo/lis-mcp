"""Suite-wide isolation.

The catalog settings would otherwise leak between the tests and the developer's machine,
the cache directory above all (a real one exists at ~/.cache/lis-mcp once the server has
run once). A test that expects "no catalog" would quietly pass or fail depending on
whether the machine happened to have a cached one, which is exactly the kind of failure
that only shows up in CI.

DSCensor, which reads the catalog, is not on PyPI yet, so the catalog-backed tests (about
270 of them) would skip without it. Rather than skip them silently, the suite finds it
(see `_find_dscensor`) or stops with how to get it.
"""
import os
import sys
from pathlib import Path

import pytest

# --- DSCensor ----------------------------------------------------------------------------
# Resolved here, before any test module imports lis_mcp.tools_catalog (which reads
# LIS_MCP_DSCENSOR_PATH once, at import).
_REPO = Path(__file__).resolve().parent.parent
_DEFAULT_DSCENSOR = _REPO / "_deps" / "microservices" / "dscensor"   # where
                                                                      # scripts/fetch-dscensor.sh clones it
_OPT_OUT = "LIS_MCP_TEST_WITHOUT_DSCENSOR"


def _find_dscensor():
    """Where DSCensor comes from: an installed package, else LIS_MCP_DSCENSOR_PATH, else
    the checkout under _deps/. Returns (description, problem); problem is None if found."""
    configured = os.environ.get("LIS_MCP_DSCENSOR_PATH", "")
    candidate = Path(configured) if configured else _DEFAULT_DSCENSOR
    if (candidate / "dscensor" / "catalog.py").is_file():
        os.environ["LIS_MCP_DSCENSOR_PATH"] = str(candidate)
        if str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
        return f"{candidate} ({'LIS_MCP_DSCENSOR_PATH' if configured else '_deps/'})", None
    try:
        import dscensor.catalog  # noqa: F401
        return f"installed package ({Path(dscensor.catalog.__file__).parent})", None
    except ImportError:
        pass
    where = (f"LIS_MCP_DSCENSOR_PATH={configured} has no dscensor/catalog.py"
             if configured else f"no checkout at {_DEFAULT_DSCENSOR}")
    return None, where


_DSCENSOR, _DSCENSOR_PROBLEM = _find_dscensor()


def pytest_report_header(config):
    return f"dscensor: {_DSCENSOR or 'NOT FOUND, catalog-backed tests skip'}"


def pytest_configure(config):
    if _DSCENSOR_PROBLEM and not os.environ.get(_OPT_OUT):
        raise pytest.UsageError(
            f"DSCensor not found ({_DSCENSOR_PROBLEM}), so about 270 catalog-backed tests "
            "would skip. Run scripts/fetch-dscensor.sh (clones the legumista-interop branch "
            "into _deps/), or point LIS_MCP_DSCENSOR_PATH at a checkout's dscensor/ "
            f"directory. To run without them anyway, set {_OPT_OUT}=1.")


@pytest.fixture(autouse=True)
def _isolate_catalog_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LIS_MCP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("LIS_MCP_CATALOG_URL", raising=False)
    monkeypatch.delenv("LIS_MCP_TOOLSET", raising=False)
    monkeypatch.delenv("LIS_MCP_STRUCTURED_TOOLS", raising=False)
    monkeypatch.setenv("LIS_MCP_CATALOG_POLL", "0")   # never start a poller in tests


@pytest.fixture(autouse=True)
def _forget_served_tools():
    """`build_server` records the tools it served, and tool replies word their follow-up
    hints by it. Without this, a reply's wording would depend on which server the
    previous test happened to build."""
    from lis_mcp import toolsets
    toolsets.set_served(None)
    yield
    toolsets.set_served(None)


@pytest.fixture(autouse=True)
def _structured_shadow(request, monkeypatch, _isolate_catalog_env):
    """Check every tool call as a structured result too; see structured_shadow. A test
    marked `stubbed_results` replaces the code that establishes the facts, so there is
    nothing to check."""
    if request.node.get_closest_marker("stubbed_results"):
        return
    import structured_shadow
    structured_shadow.install(monkeypatch)


def pytest_sessionfinish(session, exitstatus):
    """A run of the whole suite fails when a contract declares a mode no test produces."""
    config = session.config
    whole = config.args_source.name == "TESTPATHS" and not (
        config.option.keyword or config.option.markexpr or config.option.collectonly)
    if not whole or exitstatus != 0:
        return
    import structured_shadow
    missing = structured_shadow.unseen()
    if missing:
        print("\n\nmodes of the structured contracts no test covers: " + ", ".join(missing))
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


# --- no network, ever --------------------------------------------------------------------
# AGENTS.md promises an offline suite; this makes the promise enforced rather than hoped
# for. Any test that opens a TCP connection or resolves a hostname fails with the address
# it tried. IP literals and "localhost" resolve without DNS and stay allowed (the SSRF
# tests resolve 127.0.0.1 and 169.254.169.254 on purpose). Unix sockets are untouched, so
# asyncio's self-pipe and FastMCP's in-memory transport keep working.
import ipaddress  # noqa: E402
import socket  # noqa: E402

_REAL_GETADDRINFO = socket.getaddrinfo
_REAL_CONNECT = socket.socket.connect


class NetworkBlocked(RuntimeError):
    """A test reached for the network."""


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise NetworkBlocked(f"test tried to connect to {address!r}")
        return _REAL_CONNECT(sock, address)

    def guarded_getaddrinfo(host, *args, **kwargs):
        try:
            ipaddress.ip_address(str(host))
        except ValueError:
            if host != "localhost":
                raise NetworkBlocked(f"test tried to resolve {host!r}") from None
        return _REAL_GETADDRINFO(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
