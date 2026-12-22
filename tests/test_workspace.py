"""The workspace confinement guard (`_sandbox_path` / `_is_sensitive`), which every
local path handed to samtools, bcftools, tabix or extract_features passes through."""
import os

from legumista import config
from legumista.workspace import _is_sensitive, _sandbox_path


def test_workspace_root_is_not_sensitive():
    """The workspace root itself must be allowed. `os.path.relpath(root, root)` is a
    bare '.', which used to be mistaken for a hidden component and refused — a
    regression that made the workspace root refuse itself."""
    assert _is_sensitive(config.WORKSPACE) is False
    rp, err = _sandbox_path(".")
    assert err is None and rp == os.path.realpath(config.WORKSPACE)


def test_sandbox_still_refuses_hidden_and_secret_files():
    """The fix must not weaken the guard: dotfiles, dotdirs, and secret-like names stay
    refused, and paths escaping the workspace are still rejected."""
    for p in (".env", ".git/config", "knowledge/../.hidden",
              "secrets.key", "sub/.ssh/id_rsa"):
        _, err = _sandbox_path(p)
        assert err, f"expected {p!r} to be refused"
    _, err = _sandbox_path("/etc/passwd")
    assert err, "paths outside the workspace must be refused"


def test_sandbox_refuses_the_servers_own_catalog_and_cache(tmp_path, monkeypatch):
    """An operator may point the cache or the pinned catalog inside the workspace. No
    tool may then address them: overwriting either would change what every later lis_*
    call is told, and the cache also holds htslib's scratch directory."""
    from legumista import tools_catalog

    monkeypatch.setattr(config, "WORKSPACE", str(tmp_path))
    monkeypatch.setenv("LEGUMISTA_CACHE_DIR", str(tmp_path / "state"))
    pin = tmp_path / "pinned.json"
    monkeypatch.setattr(tools_catalog, "CATALOG_PATH", str(pin))
    for p in ("state", "state/catalog.json", "state/htslib/x.bam.bai", "pinned.json"):
        _, err = _sandbox_path(p)
        assert err and "server's own catalog or cache" in err, p
    rp, err = _sandbox_path("statement.bed")     # a sibling, not a prefix match
    assert err is None and rp.endswith("statement.bed")
