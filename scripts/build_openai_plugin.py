"""Package the tracked Legumista plugin at HEAD for the OpenAI developer portal."""

import io
import json
from pathlib import Path
import subprocess
import zipfile

# Fields the agent-plugins manifest (OpenAI) and the Claude manifest must share.
SHARED_FIELDS = ("name", "version", "description")


def check_manifests_agree(plugin_dir: Path) -> list:
    """The differences between plugin.json and .claude-plugin/plugin.json on the shared
    fields, as messages; empty when they agree."""
    openai = json.loads((plugin_dir / "plugin.json").read_text())
    claude = json.loads((plugin_dir / ".claude-plugin" / "plugin.json").read_text())
    return [f"{key}: plugin.json has {openai.get(key)!r}, .claude-plugin/plugin.json has "
            f"{claude.get(key)!r}"
            for key in SHARED_FIELDS if openai.get(key) != claude.get(key)]


def main():
    root = Path(__file__).resolve().parents[1]
    plugin = "plugins/legumista"
    if subprocess.check_output(["git", "status", "--porcelain", "--", plugin], cwd=root):
        raise SystemExit("Commit your plugin changes before packaging HEAD.")
    mismatches = check_manifests_agree(root / plugin)
    if mismatches:
        raise SystemExit("The Claude and OpenAI manifests disagree:\n  "
                         + "\n  ".join(mismatches))
    archive = subprocess.check_output(
        ["git", "archive", "--format=zip", f"HEAD:{plugin}"], cwd=root
    )
    target = root / "dist" / "legumista.zip"
    target.parent.mkdir(exist_ok=True)
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive)) as src, zipfile.ZipFile(result, "w") as dst:
        manifest = json.loads(src.read("plugin.json"))
        settings = manifest["extensions"]["com.openai"]
        if ".app.json" in src.namelist() or settings.get("apps") is not None:
            raise SystemExit("Public plugins cannot reference a private app.")
        config = json.loads(src.read("mcp.json"))
        server = config["mcpServers"]["legumista"]
        if server != {"type": "streamable-http", "url": "https://mcp.legumeinfo.org"}:
            raise SystemExit("Server configuration changed. Review authentication before packaging.")
        # The portal requires explicit auth. Codex 0.175.0 skips servers with this extension.
        server["extensions"] = {"com.openai": {"auth": {"type": "none"}}}
        names = set(src.namelist())
        for item in src.infolist():
            data = src.read(item)
            if item.filename == "mcp.json":
                data = (json.dumps(config, indent=2) + "\n").encode()
            dst.writestr(item, data)
    target.write_bytes(result.getvalue())
    print(f"Built {target} from HEAD. Review the listing and test cases before submission.")
    interface = settings["interface"]
    for key in ("privacyPolicyURL", "termsOfServiceURL"):
        if not interface.get(key):
            print(f"Missing listing field: {key}")
    for key in ("logo", "composerIcon"):
        path = (interface.get(key) or "").removeprefix("./")
        if path and path not in names:
            print(f"Missing file for {key}: {path}")
    if not interface.get("capabilities"):
        print("Empty listing field: capabilities (required for Codex)")


if __name__ == "__main__":
    main()
