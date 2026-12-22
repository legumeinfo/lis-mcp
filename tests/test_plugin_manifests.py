"""The Claude and OpenAI plugin manifests in plugins/lis describe one plugin. They
must agree on what users see and on the server they connect to, and both marketplaces
must point at the same folder."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "lis"
SERVER_URL = "https://mcp.legumeinfo.org"


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _builder():
    spec = importlib.util.spec_from_file_location(
        "build_openai_plugin", ROOT / "scripts" / "build_openai_plugin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_two_manifests_agree():
    assert _builder().check_manifests_agree(PLUGIN) == []


def test_the_builder_reports_a_disagreement(tmp_path):
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / "plugin.json").write_text(json.dumps(
        {"name": "lis", "version": "0.2.0", "description": "x"}))
    (tmp_path / ".claude-plugin" / "plugin.json").write_text(json.dumps(
        {"name": "lis", "version": "0.1.0", "description": "x"}))
    assert [m.split(":")[0] for m in _builder().check_manifests_agree(tmp_path)] == ["version"]


def test_both_server_configs_point_at_the_public_server():
    claude = _json(PLUGIN / ".mcp.json")["mcpServers"]
    openai = _json(PLUGIN / "mcp.json")["mcpServers"]
    assert claude == {"lis": {"type": "http", "url": SERVER_URL}}
    assert openai == {"lis": {"type": "streamable-http", "url": SERVER_URL}}


def test_both_marketplaces_list_the_same_plugin_folder():
    claude = _json(ROOT / ".claude-plugin" / "marketplace.json")
    openai = _json(ROOT / ".agents" / "plugins" / "marketplace.json")
    assert claude["name"] == openai["name"] == "ncgr"
    [c] = claude["plugins"]
    [o] = openai["plugins"]
    assert c["name"] == o["name"] == _json(PLUGIN / "plugin.json")["name"]
    assert c["source"] == o["source"]["path"] == "./plugins/lis"


def test_the_openai_listing_fits_the_portals_limits():
    """Limits from developers.openai.com/plugins/deploy/submission (read 2026-12-14)."""
    ui = _json(PLUGIN / "plugin.json")["extensions"]["com.openai"]["interface"]
    assert len(ui["displayName"]) <= 30
    assert not ui["displayName"].lower().endswith(("mcp", "server"))
    assert len(ui["shortDescription"]) <= 30
    assert len(ui["longDescription"]) <= 4000
    assert len(ui["developerName"]) <= 80
    prompts = ui["defaultPrompt"]
    assert len(prompts) <= 3 and len(set(prompts)) == len(prompts)
    assert all(len(p) <= 128 for p in prompts)


def test_the_dev_config_at_the_root_is_untouched():
    """The root .mcp.json runs the local server for development; the plugin's own
    configs live in plugins/lis."""
    assert _json(ROOT / ".mcp.json")["mcpServers"] == {
        "lis-mcp-dev": {"command": "lis-mcp"}}


def test_the_plugin_versions_follow_the_package():
    """The plugins release with the server, so both manifests carry pyproject's version."""
    import json
    import pathlib
    import tomllib
    root = pathlib.Path(__file__).resolve().parents[1]
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    for manifest in ("plugins/lis/plugin.json", "plugins/lis/.claude-plugin/plugin.json"):
        assert json.loads((root / manifest).read_text())["version"] == version, manifest
