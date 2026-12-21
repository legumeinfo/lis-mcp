"""`legumista mcp`: which toolset and write setting each invocation serves."""
import pytest
from typer.testing import CliRunner

import legumista_cli


@pytest.fixture
def served(monkeypatch):
    """Capture what `serve` would be started with instead of starting it."""
    calls = []
    from legumista_agent import mcp_server
    monkeypatch.setattr(mcp_server, "serve", lambda **kw: calls.append(kw))
    return calls


def _run(*args):
    return CliRunner().invoke(legumista_cli.app, ["mcp", *args])


@pytest.mark.parametrize("args, toolset", [
    ([], "full"),                                    # stdio: the user's own server
    (["-t", "http"], "public"),                      # http: other people reach it
    (["-t", "http", "--toolset", "full"], "full"),
    (["--toolset", "public"], "public"),
])
def test_the_toolset_follows_the_transport_unless_chosen(served, args, toolset):
    result = _run(*args)
    assert result.exit_code == 0, result.output
    assert served[-1]["toolset"] == toolset
    assert "allow_write" not in served[-1], "the toolset alone decides writes"


@pytest.mark.parametrize("flag", ["--allow-write", "--read-only"])
def test_there_is_no_write_flag(served, flag):
    assert _run(flag).exit_code != 0
    assert not served


def test_report_data_issue_on_the_public_toolset_is_refused(served):
    result = _run("-t", "http", "--allow-report")
    assert result.exit_code == 1
    assert not served


def test_an_unknown_toolset_is_refused(served):
    result = _run("--toolset", "everything")
    assert result.exit_code == 1
    assert not served


def test_the_environment_sets_the_toolset(served, monkeypatch):
    monkeypatch.setenv("LEGUMISTA_TOOLSET", "full")
    assert _run("-t", "http").exit_code == 0
    assert served[-1]["toolset"] == "full"
