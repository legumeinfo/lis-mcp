"""Runtime configuration for the legumista MCP server: what the served tools need.

    WORKSPACE        the directory local file arguments are confined to
    contact_email()  the polite-pool mailto sent to OpenAlex/Crossref/Unpaywall
    user_agent()     the User-Agent every outbound request sends, with the package version
    deployment()     'local' or 'public': whether report_data_issue may file on the agent's word
    tools_spec()     instructions.md, served as the MCP server's `instructions`

Everything is environment-driven; there is no config file to find, parse, or get wrong.
"""

import functools
import os
from importlib import metadata

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
# The repository root in a source checkout (where pyproject.toml is); in an installed
# package, site-packages, which has no pyproject.toml.
PKG_ROOT = os.path.dirname(PKG_DIR)

# Local file arguments (every path passed to samtools, bcftools, read_region,
# tabix_index and extract_features) are confined to this directory. It is the launch
# directory unless overridden, which is what lets one installed server be pointed at
# different working trees.
WORKSPACE = os.path.abspath(os.environ.get("LEGUMISTA_HOME") or os.getcwd())


def contact_email() -> str:
    """Mailto for the scholarly APIs' polite pools.

    OpenAlex and Crossref give identified callers better rate limits and will contact you
    before blocking; anonymous traffic gets neither. The default is deliberately obviously
    fake so an unset value is visible in a request log rather than silently impersonating
    a real address.
    """
    # `or` rather than a get() default: an env var set to the empty string (easy to do
    # from a compose `environment:` block or an `EMAIL=` line) would otherwise be sent to
    # OpenAlex as the mailto, which is worse than the obviously-fake default.
    return os.environ.get("LEGUMISTA_CONTACT_EMAIL") or "you@example.org"


@functools.lru_cache(maxsize=None)
def version() -> str:
    """The package version pyproject.toml sets, so a release bump reaches every request
    without another edit.

    In a source checkout pyproject.toml sits beside the package and is read directly: an
    editable install's metadata keeps the version from its last `pip install`, so after
    a bump it would be stale. Installed from a wheel or in the image, the file is absent
    and the package metadata answers. "unknown" if neither does. A pyproject.toml found
    there is read only if it is legumista's: an install's PKG_ROOT is site-packages."""
    pyproject = os.path.join(PKG_ROOT, "pyproject.toml")
    if os.path.isfile(pyproject):
        import tomllib
        with open(pyproject, "rb") as handle:
            project = tomllib.load(handle).get("project") or {}
        if project.get("name") == "legumista" and project.get("version"):
            return str(project["version"])
    try:
        return metadata.version("legumista")
    except metadata.PackageNotFoundError:
        return "unknown"


def user_agent(product: str = "legumista", mailto: bool = False) -> str:
    """The User-Agent for an outbound request. `mailto` adds the polite-pool contact,
    which the scholarly APIs read from the User-Agent."""
    contact = f"; mailto:{contact_email()}" if mailto else ""
    return f"{product}/{version()} (+https://github.com/legumeinfo/legumista{contact})"


def deployment() -> str:
    """'public' or 'local' (the default), from LEGUMISTA_DEPLOYMENT.

    It decides one thing: whether `report_data_issue` may file a report on the agent's
    word after a preview. Locally it may, with a short-lived confirmation token. A public
    host files only after the user answers the client's own confirmation dialog, and
    refuses when the client cannot show one. Anything other than 'public' is 'local'.

    It no longer changes tool annotations. Every tool's `readOnlyHint`, `destructiveHint`
    and `openWorldHint` are honest on every deployment, as the Anthropic and OpenAI
    directories require. The public toolset serves only tools that cannot write, so its
    users are still not prompted."""
    value = (os.environ.get("LEGUMISTA_DEPLOYMENT") or "").strip().lower()
    return "public" if value == "public" else "local"


def tools_spec() -> str:
    """instructions.md: the guidance served as the MCP server's `instructions`.

    Ships as package data; `LEGUMISTA_PROMPTS_DIR`, a directory holding an
    instructions.md, overrides it for local editing without reinstalling. Empty string
    if absent — the server then falls back to a one-liner rather than failing to start.
    """
    for base in (os.environ.get("LEGUMISTA_PROMPTS_DIR"), PKG_DIR):
        if not base:
            continue
        path = os.path.join(base, "instructions.md")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                return handle.read()
    return ""
