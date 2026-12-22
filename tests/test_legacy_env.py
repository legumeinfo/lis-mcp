"""The server was called Legumista: its old LEGUMISTA_* settings must keep working."""
from lis_mcp import _adopt_legacy_env


def test_an_old_name_is_read_when_the_new_one_is_unset():
    env = {"LEGUMISTA_TOOLSET": "full", "PATH": "/bin"}
    assert _adopt_legacy_env(env) == ["LEGUMISTA_TOOLSET"]
    assert env["LIS_MCP_TOOLSET"] == "full"


def test_the_new_name_wins_when_both_are_set():
    env = {"LEGUMISTA_TOOLSET": "full", "LIS_MCP_TOOLSET": "public"}
    assert _adopt_legacy_env(env) == []
    assert env["LIS_MCP_TOOLSET"] == "public"
