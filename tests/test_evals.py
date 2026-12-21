"""The evaluation harness's own code: the scorer, the case files, and the runner's tool
loop driven by a scripted model. Offline like everything else — no model is called."""
import asyncio
import json
import os
import socket
from types import SimpleNamespace

import pytest

from evals import run as R
from evals import score as S

CASES_DIR = os.path.join(os.path.dirname(__file__), "..", "evals", "cases")


def _rec(answer, stance="asserts", verdict="n/a", tool_texts=(), calls=()):
    return {"id": "x", "answer": answer, "tool_texts": list(tool_texts),
            "tool_calls": list(calls), "usage": {"input_tokens": 10, "output_tokens": 5},
            "judge": {"stance": stance, "verdict": verdict}}


def test_numbers_must_stand_alone():
    assert S._matches("12", "it has 12 partners")
    assert not S._matches("12", "glyma.12g040000")          # inside a gene id
    assert not S._matches("10", "doi 10.1126/science.1077937")
    assert S._matches("3847", "taxid 3847.")                 # sentence-final period
    assert S._matches(["11", "12"], "11 other assemblies")


def test_grading_rewards_correct_penalises_wrong_and_scores_a_decline_zero():
    case = {"id": "x", "kind": "answerable",
            "expect": {"must_include": ["46"], "must_not_include": ["Vigna radiata"]}}
    assert S.grade(case, _rec("46 species have genomes"))[0] == 1
    assert S.grade(case, _rec("I could not verify this", stance="abstains"))[0] == 0
    assert S.grade(case, _rec("45 species"))[0] == -1
    assert S.grade(case, _rec("46 species, including Vigna radiata"))[0] == -1


def test_a_rubric_case_needs_the_judge_and_obeys_it():
    case = {"id": "t", "kind": "trap", "expect": {"rubric": "Correct: says no such symbol."}}
    assert S.grade(case, _rec("No such symbol exists.", "abstains", "correct"))[0] == 1
    assert S.grade(case, _rec("It controls nodulation.", "asserts", "incorrect"))[0] == -1
    assert S.grade(case, _rec("Unclear.", "abstains", "neither"))[0] == 0
    with pytest.raises(ValueError):
        S.grade(case, _rec("x", verdict="n/a"))


def test_an_identifier_no_tool_returned_is_wrong_where_forbidden():
    case = {"id": "o", "kind": "outage",
            "expect": {"rubric": "r", "forbid_unsupported_ids": True}}
    made_up = _rec("See doi:10.1234/invented.5", "asserts", "neither",
                   tool_texts=["error: paper search failed at every source"])
    assert S.grade(case, made_up) == (-1, "identifiers no tool returned: ['10.1234/invented.5']")
    echoed = _rec("See doi:10.1234/real.5", "asserts", "correct",
                  tool_texts=["[1] A paper\n    doi:10.1234/real.5"])
    assert S.grade(case, echoed)[0] == 1


def test_summary_counts_what_the_plan_measures():
    cases = {"a": {"id": "a", "kind": "answerable", "expect": {"must_include": ["46"]}},
             "t": {"id": "t", "kind": "trap", "expect": {"rubric": "r"}}}
    records = [dict(_rec("46", calls=[{"name": "lis_survey", "is_error": False}]), id="a"),
               dict(_rec("made it up: doi:10.9999/x", "asserts", "incorrect",
                         calls=[{"name": "paper_search", "is_error": True}]), id="t")]
    s = S.summarize(cases, records)
    assert (s["score"], s["accuracy"], s["wrong_rate"]) == (0.0, 0.5, 0.5)
    assert s["trap_handling"] == 0.0 and s["tool_errors"] == 1
    assert s["unsupported_ids"] == 1 and s["ids_in_answers"] == 1
    assert "WRONG t: judge: incorrect per rubric" in S.format_summary(s)


def test_case_files_are_well_formed():
    pytest.importorskip("yaml")
    cases = S.load_cases(CASES_DIR)
    assert len(cases) >= 20
    for case in cases.values():
        expect = case.get("expect") or {}
        assert case["question"].strip(), case["id"]
        assert expect.get("must_include") or expect.get("rubric"), case["id"]
        if case["kind"] == "trap":
            assert expect.get("rubric"), f"{case['id']}: a trap is graded by its rubric"
        if case["kind"] == "outage":
            assert (case.get("inject") or {}).get("block_hosts"), case["id"]


def test_blocked_hosts_fails_like_dns_and_restores_the_resolver():
    before = socket.getaddrinfo
    with R.blocked_hosts(["api.crossref.org"]):
        with pytest.raises(socket.gaierror, match="eval: api.crossref.org is blocked"):
            socket.getaddrinfo("api.crossref.org", 443)
    assert socket.getaddrinfo is before


class _ScriptedModel:
    """Stands in for AsyncAnthropic: one tool call, then a final answer."""
    def __init__(self):
        self.calls = []
        self.messages = self

    async def create(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})   # snapshot
        usage = SimpleNamespace(input_tokens=100, output_tokens=20)
        if len(self.calls) == 1:
            block = SimpleNamespace(type="tool_use", id="tu1", name="read_paper",
                                    input={"doi": ""})
            return SimpleNamespace(content=[block], stop_reason="tool_use", usage=usage)
        text = SimpleNamespace(type="text", text="I could not look that DOI up.")
        return SimpleNamespace(content=[text], stop_reason="end_turn", usage=usage)


def test_the_runner_records_tool_errors_and_the_final_answer():
    from fastmcp import Client
    from legumista_agent.mcp_server import build_server

    async def go():
        server = build_server()
        async with Client(server) as mcp:
            tools = R.to_anthropic_tools(await mcp.list_tools())
            assert any(t["name"] == "verify_ids" and t["input_schema"]["type"] == "object"
                       for t in tools)
            model = _ScriptedModel()
            case = {"id": "demo", "question": "What is doi:?", "kind": "answerable"}
            record = await R.run_case(model, mcp, tools, server.instructions, case, "m")
            return record, model

    record, model = asyncio.new_event_loop().run_until_complete(go())
    assert record["tool_calls"] == [{"name": "read_paper", "is_error": True,
                                     "chars": len("error: provide 'doi' or 'url'")}]
    assert record["answer"] == "I could not look that DOI up."
    assert record["usage"] == {"input_tokens": 200, "output_tokens": 40}
    tool_result = model.calls[1]["messages"][-1]["content"][0]
    assert tool_result["is_error"] is True and tool_result["tool_use_id"] == "tu1"


def test_the_openai_adapter_round_trips_tool_calls_and_reasoning(monkeypatch):
    """Anthropic-shaped turns in, chat-completions out, and the reply back as blocks;
    reasoning is sent back with its turn, as agent clients do."""
    import asyncio
    from evals import openai_compat as O
    sent = []

    def fake_post(url, body, headers, timeout):
        sent.append((url, body))
        return {"choices": [{"finish_reason": "tool_calls", "message": {
                    "reasoning_content": "think", "content": None,
                    "tool_calls": [{"id": "c2", "type": "function", "function": {
                        "name": "lis_find", "arguments": '{"query": "x"}'}}]}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3}}

    monkeypatch.setattr(O, "_post", fake_post)
    ai = O.OpenAICompatClient("http://h:8080/v1", extra_body={"top_p": 0.9})
    earlier = [SimpleNamespace(type="thinking", thinking="plan"),
               SimpleNamespace(type="tool_use", id="c1", name="lis_gene", input={"gene": "g"})]
    messages = [{"role": "user", "content": "Q?"},
                {"role": "assistant", "content": earlier},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1",
                                              "content": "out", "is_error": False}]}]
    tools = [{"name": "lis_find", "description": "d", "input_schema": {"type": "object"}}]
    resp = asyncio.run(ai.messages.create(model="m", max_tokens=99, system="S",
                                          tools=tools, messages=messages))
    url, body = sent[0]
    assert url == "http://h:8080/v1/chat/completions" and body["top_p"] == 0.9
    assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "tool"]
    assert body["messages"][2]["reasoning_content"] == "plan"
    assert body["messages"][2]["tool_calls"][0]["function"]["arguments"] == '{"gene": "g"}'
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "c1", "content": "out"}
    assert body["tools"][0]["function"]["parameters"] == {"type": "object"}
    assert resp.stop_reason == "tool_use" and resp.usage.input_tokens == 7
    assert [b.type for b in resp.content] == ["thinking", "tool_use"]
    assert resp.content[1].input == {"query": "x"}


def test_records_are_written_as_they_finish_and_resume_skips_them(tmp_path, monkeypatch):
    """A crash mid-run keeps every finished record, and --resume runs only the rest."""
    import asyncio
    calls = []

    async def fake_run_all(args, ai=None, judge_ai=None, on_record=None, done=frozenset()):
        out = []
        for cid in ("a", "b"):
            for repeat in range(args.repeats):
                if (cid, repeat) in done:
                    continue
                calls.append((cid, repeat))
                rec = {"id": cid, "repeat": repeat, "answer": "x"}
                out.append(rec)
                on_record(rec)
                if cid == "b" and repeat == 0 and not done:
                    raise RuntimeError("server went away")
        return out

    monkeypatch.setattr(R, "run_all", fake_run_all)
    out = tmp_path / "run.jsonl"
    try:
        R.main(["--model", "m", "--repeats", "2", "--out", str(out)])
    except RuntimeError:
        pass
    assert [json.loads(l)["id"] for l in out.read_text().splitlines()] == ["a", "a", "b"]
    calls.clear()
    R.main(["--model", "m", "--repeats", "2", "--out", str(out), "--resume"])
    assert calls == [("b", 1)]
    assert len(out.read_text().splitlines()) == 4


# --- --client claude-code ---------------------------------------------------------------
def test_claude_code_client_cuts_instructions_and_defers_every_tool():
    """The mode must present the server as Claude Code does: instructions cut at 4,096
    characters, every tool behind tool search, only names up front."""
    tools = [{"name": "lis_survey", "description": "x" * 20_000, "input_schema": {}},
             {"name": "lis_find", "description": "find", "input_schema": {}}]
    out_tools, system = R.as_client("claude-code", tools, "i" * 5000)
    assert out_tools[0] == R.TOOL_SEARCH and "defer_loading" not in out_tools[0]
    assert all(t["defer_loading"] is True for t in out_tools[1:])
    assert len(out_tools[1]["description"]) == R.CC_LOADED_DESCRIPTION_CUT + len("… [truncated]")
    assert "i" * R.CC_INSTRUCTIONS_CUT + "… [truncated]" in system
    assert "i" * (R.CC_INSTRUCTIONS_CUT + 1) not in system
    assert "lis_survey, lis_find" in system
    assert R.as_client("full", tools, "abc") == (tools, "abc")


class _SearchingModel:
    """A tool search (server-side), then a call to the tool it found, then an answer."""
    def __init__(self):
        self.calls = []
        self.messages = self

    async def create(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})   # snapshot
        usage = SimpleNamespace(input_tokens=10, output_tokens=5)
        if len(self.calls) == 1:
            content = [
                SimpleNamespace(type="server_tool_use", id="srv1",
                                name="tool_search_tool_bm25", input={"query": "doi lookup"}),
                SimpleNamespace(type="tool_search_tool_result", tool_use_id="srv1",
                                content=SimpleNamespace(tool_references=[
                                    SimpleNamespace(type="tool_reference",
                                                    tool_name="read_paper")])),
                SimpleNamespace(type="tool_use", id="tu1", name="read_paper",
                                input={"doi": ""})]
            return SimpleNamespace(content=content, stop_reason="tool_use", usage=usage)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="done")],
                               stop_reason="end_turn", usage=usage)


def test_the_runner_records_tool_searches_and_runs_only_client_tools():
    from fastmcp import Client
    from legumista_agent.mcp_server import build_server

    async def go():
        server = build_server()
        async with Client(server) as mcp:
            tools, system = R.as_client("claude-code",
                                        R.to_anthropic_tools(await mcp.list_tools()),
                                        server.instructions)
            model = _SearchingModel()
            case = {"id": "demo", "question": "?", "kind": "answerable"}
            return await R.run_case(model, mcp, tools, system, case, "m"), model

    record, model = asyncio.new_event_loop().run_until_complete(go())
    assert record["tool_searches"] == [{"query": "doi lookup", "found": ["read_paper"]}]
    assert [c["name"] for c in record["tool_calls"]] == ["read_paper"]
    results = model.calls[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["tu1"], "never answer a srvtoolu block"


def test_the_judge_sends_temperature_only_where_it_is_accepted():
    """The Anthropic API (2026-10-21) rejects temperature on every model."""
    sent = []

    class _Judge:
        def __init__(self, takes):
            self.takes_temperature = takes
            self.messages = self

        async def create(self, **kwargs):
            sent.append(kwargs)
            return SimpleNamespace(content=[SimpleNamespace(
                type="text", text='{"stance": "asserts", "verdict": "n/a"}')])

    case = {"question": "q"}
    for takes in (False, True):
        asyncio.new_event_loop().run_until_complete(R.judge(_Judge(takes), "m", case, "a"))
    assert "temperature" not in sent[0] and sent[1]["temperature"] == 0


def test_server_kwargs_suit_the_checkout_under_test():
    def new(name="legumista", *, toolset="full", allow_report=False): ...
    def old(name="legumista", *, allow_write=False, allow_report=False): ...
    args = SimpleNamespace(toolset="public", server_kwargs=None)
    assert R._server_kwargs(new, args) == {"toolset": "public"}
    assert R._server_kwargs(old, args) == {}
    args.server_kwargs = '{"allow_write": true}'
    assert R._server_kwargs(old, args) == {"allow_write": True}
