# Legumista for ChatGPT and Codex

The portable plugin in [plugins/legumista](../plugins/legumista) connects to the public LIS server over Streamable HTTP. The repository's root `.mcp.json` runs the local `legumista-dev` process separately. Server implementations and tool annotations live in the Python package. Keep the plugin version independent of the server version.

The same folder also holds the Claude plugin (`.claude-plugin/plugin.json` and `.mcp.json`), listed by the root `.claude-plugin/marketplace.json`. Keep `name`, `version` and `description` the same in both manifests: `tests/test_plugin_manifests.py` and the builder below check this. [marketplace-submission.md](marketplace-submission.md) covers submitting to both directories.

## Test a checkout with Codex

From the repository root, run the following in a separate shell. The temporary Codex home isolates this install from any existing server named `legumista`.

```sh
export CODEX_HOME="$(mktemp -d)"
codex plugin marketplace add "$PWD"
codex plugin add legumista@legumeinfo
codex plugin list --marketplace legumeinfo
codex mcp list
```

Check for an enabled HTTP server named `legumista` at `https://mcp.legumeinfo.org`. In a fresh session, ask “Which Lupinus genome assemblies are available in LIS?” Check the reported collection identifiers against the tool results. The temporary home may require a fresh Codex sign-in.

After the marketplace is on GitHub's default branch, users can install it with their normal Codex settings.

```sh
codex plugin marketplace add legumeinfo/legumista
codex plugin add legumista@legumeinfo
```

## Build a ZIP from a commit

Commit the intended changes first. From the repository root, export only the plugin directory. The resulting archive has plugin.json and mcp.json at its root. The builder adds the portal’s explicit no-authentication declaration to the ZIP only. Codex 0.175.0 skips the server if that extension is present in the local mcp.json. Run the builder again after committing release changes.

```sh
python3 scripts/build_openai_plugin.py
unzip -l dist/legumista.zip
```

## Public directory release

This source is a development package. The repository marketplace enables direct installs. Public discovery requires [OpenAI review and publication](https://developers.openai.com/plugins/deploy/submission).

Before submission, verify the publisher and product/support URLs, add published privacy and terms URLs, and review all three MCP annotation flags per tool on the deployed server. Prepare five positive and three negative cases, a walkthrough URL, release notes, availability and any applicable commerce details. Keep credentials out of the archive. Check the exact ZIP and run the review cases against the portal draft. Submit for review, then publish the approved version.
