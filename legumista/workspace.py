"""The workspace sandbox: local file arguments may only name files under config.WORKSPACE.

Every tool that reads or writes a local path (samtools, bcftools, read_region,
tabix_index, extract_features) resolves it with `_sandbox_path`, which refuses paths outside the workspace, dotfiles and
secret-like names, and the server's own catalog and cache.
"""
import os
import re

from . import config


_SECRET_RE = re.compile(
    r"(?i)(^\.env$|^\.env\.|secret|credential|password|\.pem$|\.key$|"
    r"id_rsa|id_dsa|id_ecdsa|id_ed25519|\.pgpass$|\.htpasswd$|\.netrc$)")


def _is_sensitive(realpath: str) -> bool:
    """True if any path component is a dotfile/dotdir or the basename looks secret."""
    root = os.path.realpath(config.WORKSPACE)
    rel = os.path.relpath(realpath, root)
    # `relpath` yields a bare "." only when realpath IS the workspace root; that
    # current-dir marker is not a hidden component, so don't treat it as one (it once
    # made a tool given the workspace root itself refuse it).
    for comp in rel.split(os.sep):
        if comp and comp not in ("..", ".") and comp.startswith("."):
            return True
    return bool(_SECRET_RE.search(os.path.basename(realpath)))


def _is_server_state(realpath: str) -> bool:
    """True for the server's own state: the pinned catalog and the cache directory (the
    downloaded catalog, its metadata, htslib's scratch space). Either may sit inside the
    workspace if an operator points them there, and a tool that could overwrite them
    could change what every later call is told, so no tool may address them at all."""
    from . import catalog_source, tools_catalog   # lazy: both import this module

    if tools_catalog.CATALOG_PATH and realpath == os.path.realpath(tools_catalog.CATALOG_PATH):
        return True
    cache = os.path.realpath(catalog_source.cache_dir())
    return realpath == cache or realpath.startswith(cache + os.sep)


def _sandbox_path(path: str):
    """Resolve `path` (absolute, or relative to WORKSPACE) inside the project
    workspace. Returns (realpath, None) if allowed, else (None, error_string)."""
    if not path:
        return None, "error: missing 'path'"
    root = os.path.realpath(config.WORKSPACE)
    base = path if os.path.isabs(path) else os.path.join(root, path)
    rp = os.path.realpath(base)
    if rp != root and not rp.startswith(root + os.sep):
        return None, (f"error: refused — '{path}' is outside the project workspace "
                      f"({root}); only files under the workspace may be read")
    if _is_sensitive(rp):
        return None, f"error: refused — '{path}' is a dotfile or secret-like file"
    if _is_server_state(rp):
        return None, f"error: refused — '{path}' is the server's own catalog or cache"
    return rp, None
