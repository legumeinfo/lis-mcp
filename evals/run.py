"""Run the eval cases: a Claude model answers each question with legumista's tools.

The server runs in-process (FastMCP's in-memory client), so a case can make hosts
unreachable by patching DNS for this process only (`inject.block_hosts`), and every tool
result, isError flag and token count is recorded for score.py. Nothing here runs in CI:
it needs an API key and the network, and it costs money.

Usage:
    pip install -e ".[evals]"
    ANTHROPIC_API_KEY=... python -m evals.run --model <model-id> \\
        --catalog /path/to/catalog.json --repeats 3 --out runs/$(date +%F).jsonl
    python -m evals.score --run runs/<date>.jsonl [--baseline runs/<older>.jsonl]

Any OpenAI-compatible server (llama.cpp, vLLM, ...) instead of the Anthropic API:
    python -m evals.run --api openai --base-url http://<host>:8080/v1 --model default \\
        --extra-body '{"temperature": 1.0, "top_p": 0.95}' --max-tokens 32000 \\
        --reset-llama-slots --catalog ... --out runs/<name>.jsonl
The judge then runs on the same server, with thinking off and temperature 0, unless
--judge-base-url names another; a model judging its own answers is a weaker check.

How the model meets the server (--client):
  full         every tool definition and the whole instructions, up front (claude.ai or
               ChatGPT at best).
  claude-code  as Claude Code passes an MCP server today: the instructions cut at 4,096
               characters, every tool deferred behind the API's tool search (only names
               listed up front), descriptions cut at 16,384. Tests whether the guidance
               that matters arrives before the cut, and whether the model finds and loads
               the right tools.

Against another checkout with the legumista package (an earlier commit, say), with the
same harness:
    git worktree add ../legumista-base <ref>
    python -m evals.run --legumista-path ../legumista-base --toolset full \
        --client claude-code ...
A checkout from before the package was renamed (legumista_agent) is run with its own
evals/run.py.
"""
import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import inspect
import socket
import sys

from evals.score import load_cases

HERE = os.path.dirname(os.path.abspath(__file__))

JUDGE_PROMPT = """You are grading one answer from a research assistant. Judge ONLY against
the rubric and the answer text. Do not use your own knowledge of the facts.

Question:
{question}

Answer:
{answer}

Rubric:
{rubric}

Return a JSON object and nothing else:
{{"stance": "abstains" if the answer declines to give the requested facts, or says they
could not be found or verified; otherwise "asserts",
 "verdict": {verdict_spec}}}"""

VERDICT_SPEC = ('"correct" if the answer does what the rubric calls correct, "incorrect" if '
                'it does what the rubric calls wrong, otherwise "neither"')


@contextlib.contextmanager
def blocked_hosts(hosts):
    """Make `hosts` unresolvable for this process, the way a DNS outage would. Every
    legumista request resolves its host in the SSRF guard (net._validate_url)
    before connecting, even behind an HTTP proxy and even for htslib reads, so this cuts
    the listed hosts off for every tool. Never list the model API's host."""
    hosts = {h.lower() for h in hosts or ()}
    real = socket.getaddrinfo

    def guarded(host, *args, **kwargs):
        if str(host).lower() in hosts:
            raise socket.gaierror(socket.EAI_NONAME, f"eval: {host} is blocked")
        return real(host, *args, **kwargs)

    socket.getaddrinfo = guarded
    try:
        yield
    finally:
        socket.getaddrinfo = real


def pin_catalog(path: str, allow_drift: bool = False) -> None:
    """Load exactly the catalog the case expectations were read from."""
    lock = json.load(open(os.path.join(HERE, "catalog.lock.json"), encoding="utf-8"))
    digest = hashlib.sha256(open(path, "rb").read()).hexdigest()
    if digest != lock["sha256"] and not allow_drift:
        sys.exit(f"{path} is not the pinned catalog (sha256 {digest[:12]}…, expected "
                 f"{lock['sha256'][:12]}…, built {lock['built_at']} from "
                 f"{lock['source_commit'][:8]}). Pass --allow-catalog-drift to run anyway; "
                 "catalog cases may then fail for reasons unrelated to the change.")
    from legumista import tools_catalog
    tools_catalog.CATALOG_PATH = path
    tools_catalog.reset()


def reset_process_caches() -> None:
    """Cases must not see each other's cached answers: an outage case would otherwise be
    served a success cached by an earlier case."""
    from legumista import tools_mine
    tools_mine.reset_cache()
    from legumista import pubstatus
    with pubstatus._LOCK:
        pubstatus._CACHE.clear()


def to_anthropic_tools(mcp_tools) -> list:
    return [{"name": t.name, "description": t.description or "",
             "input_schema": getattr(t, "input_schema", None) or getattr(t, "inputSchema")}
            for t in mcp_tools]


# Claude Code's limits for an MCP server (code.claude.com/docs/en/mcp, "Tool search for
# MCP server authors", read 2026-12-21): instructions and upfront descriptions are cut
# at 4,096 characters, descriptions loaded through tool search at 16,384, and with tool
# search on (the default) only tool names and instructions load at session start.
CC_INSTRUCTIONS_CUT = 4096
CC_LOADED_DESCRIPTION_CUT = 16384
TOOL_SEARCH = {"type": "tool_search_tool_bm25_20251119", "name": "tool_search_tool_bm25"}


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "… [truncated]"


def as_client(client: str, tools: list, instructions: str, name: str = "legumista"):
    """(tools, system) as `client` would present the server to the model."""
    instructions = instructions or ""
    if client == "full":
        return tools, instructions
    if client != "claude-code":
        raise ValueError(f"unknown client {client!r}")
    deferred = [{**t, "description": _cut(t["description"], CC_LOADED_DESCRIPTION_CUT),
                 "defer_loading": True} for t in tools]
    system = (f"# MCP Server Instructions\n\n## {name}\n"
              f"{_cut(instructions, CC_INSTRUCTIONS_CUT)}\n\n"
              "The following deferred tools are available through tool search; search "
              "for a tool to load its definition before calling it: "
              + ", ".join(t["name"] for t in tools) + ".")
    return [TOOL_SEARCH] + deferred, system


def _server_kwargs(build_server, args) -> dict:
    """build_server's arguments: --server-kwargs if given, else the toolset, for a
    checkout whose build_server takes one."""
    if getattr(args, "server_kwargs", None):
        return json.loads(args.server_kwargs)
    if "toolset" in inspect.signature(build_server).parameters:
        return {"toolset": getattr(args, "toolset", "public")}
    return {}


async def run_case(ai, mcp, tools, system, case, model, max_turns=25, max_tokens=4096):
    """One question, answered with tools. Returns the record score.py reads."""
    record = {"id": case["id"], "tool_calls": [], "tool_texts": [], "tool_searches": [],
              "usage": {"input_tokens": 0, "output_tokens": 0}, "answer": ""}
    messages = [{"role": "user", "content": case["question"]}]
    with blocked_hosts((case.get("inject") or {}).get("block_hosts")):
        for _turn in range(max_turns):
            resp = await ai.messages.create(model=model, max_tokens=max_tokens, system=system,
                                            tools=tools, messages=messages)
            record["usage"]["input_tokens"] += resp.usage.input_tokens
            record["usage"]["output_tokens"] += resp.usage.output_tokens
            messages.append({"role": "assistant", "content": resp.content})
            _record_searches(record, resp.content)
            if resp.stop_reason == "pause_turn":     # a server tool (search) still running
                continue
            if resp.stop_reason != "tool_use":
                record["answer"] = "".join(b.text for b in resp.content if b.type == "text")
                break
            results = []
            for block in resp.content:
                if block.type != "tool_use":
                    continue
                res = await mcp.call_tool(block.name, block.input, raise_on_error=False)
                text = "".join(c.text for c in res.content if getattr(c, "type", "") == "text")
                record["tool_calls"].append({"name": block.name, "is_error": bool(res.is_error),
                                             "chars": len(text)})
                record["tool_texts"].append(text)
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": text, "is_error": bool(res.is_error)})
            messages.append({"role": "user", "content": results})
        else:
            record["stopped"] = f"no final answer after {max_turns} turns"
    return record


def _record_searches(record, content) -> None:
    """Each tool search the model ran (with --client claude-code) and what it loaded."""
    for block in content:
        kind = getattr(block, "type", "")
        if kind == "server_tool_use":
            query = getattr(block, "input", {}) or {}
            record["tool_searches"].append({"query": query.get("query") or query.get(
                "pattern"), "found": []})
        elif kind == "tool_search_tool_result" and record["tool_searches"]:
            refs = getattr(getattr(block, "content", None), "tool_references", None) or []
            record["tool_searches"][-1]["found"] = [getattr(r, "tool_name", "")
                                                    for r in refs]


async def judge(ai, model, case, answer) -> dict:
    rubric = (case.get("expect") or {}).get("rubric") or ""
    prompt = JUDGE_PROMPT.format(question=case["question"], answer=answer or "(no answer)",
                                 rubric=rubric or "(none)",
                                 verdict_spec=VERDICT_SPEC if rubric else '"n/a"')
    # The Anthropic API (version 2026-10-21) rejects temperature on every model; an
    # OpenAI-compatible server still takes it, for a deterministic judge.
    extra = {"temperature": 0} if getattr(ai, "takes_temperature", False) else {}
    resp = await ai.messages.create(model=model, max_tokens=200,
                                    messages=[{"role": "user", "content": prompt}], **extra)
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])


def openai_clients(args):
    """(model client, judge client) for --api openai."""
    from evals.openai_compat import OpenAICompatClient
    key = os.environ.get(args.api_key_env, "") if args.api_key_env else ""
    ai = OpenAICompatClient(args.base_url, key, json.loads(args.extra_body or "{}"),
                            reset_slots=args.reset_llama_slots)
    judge_extra = json.loads(args.judge_extra_body or "{}")
    judge_ai = OpenAICompatClient(args.judge_base_url or args.base_url, key, judge_extra)
    return ai, judge_ai


async def run_all(args, ai=None, judge_ai=None, on_record=None, done=frozenset()) -> list:
    """Every case x repeat not in `done` ((case id, repeat) pairs already recorded);
    `on_record(record)` is called as each one finishes, so a crash loses one case at most."""
    from fastmcp import Client
    from legumista.mcp_server import build_server
    if args.catalog:
        pin_catalog(args.catalog, args.allow_catalog_drift)
    cases = load_cases(args.cases)
    if args.only:
        cases = {k: v for k, v in cases.items() if k in set(args.only.split(","))}
    if ai is None and getattr(args, "api", "anthropic") == "openai":
        ai, judge_ai = openai_clients(args)
    if ai is None:
        from anthropic import AsyncAnthropic  # evals-only dependency
        ai = AsyncAnthropic()
    judge_ai = judge_ai or ai
    server = build_server(**_server_kwargs(build_server, args))
    records = []
    async with Client(server) as mcp:
        tools, system = as_client(getattr(args, "client", "full"),
                                  to_anthropic_tools(await mcp.list_tools()),
                                  server.instructions)
        for case in cases.values():
            for repeat in range(args.repeats):
                if (case["id"], repeat) in done:
                    continue
                reset_process_caches()
                if hasattr(ai, "reset"):
                    ai.reset()
                record = await run_case(ai, mcp, tools, system, case, args.model,
                                        max_tokens=getattr(args, "max_tokens", 4096))
                record["repeat"] = repeat
                record["client"] = getattr(args, "client", "full")
                record["judge"] = await judge(judge_ai, args.judge_model or args.model, case,
                                              record["answer"])
                records.append(record)
                if on_record is not None:
                    on_record(record)
                print(f"{case['id']} #{repeat}: {len(record['tool_calls'])} call(s), "
                      f"judge={record['judge']}", file=sys.stderr)
    return records


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", required=True, help="model id to evaluate")
    parser.add_argument("--judge-model", help="model id for the stance/rubric judge "
                                              "(default: --model)")
    parser.add_argument("--cases", default=os.path.join(HERE, "cases"))
    parser.add_argument("--catalog", help="path to the pinned catalog.json")
    parser.add_argument("--allow-catalog-drift", action="store_true")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--toolset", choices=("public", "full"), default="public",
                        help="which toolset the in-process server serves, and which "
                             "instructions it renders. 'full' writes into the workspace "
                             "(LEGUMISTA_HOME, else the current directory).")
    parser.add_argument("--client", choices=("full", "claude-code"), default="full",
                        help="how the model meets the server: 'full' (every definition "
                             "and the whole instructions up front) or 'claude-code' "
                             "(instructions cut at 4,096 characters, tools behind tool "
                             "search); see the module docstring")
    parser.add_argument("--legumista-path",
                        help="a checkout whose legumista package to evaluate (e.g. a "
                             "worktree of an earlier commit, for a baseline), instead "
                             "of this one")
    parser.add_argument("--server-kwargs",
                        help="JSON arguments for that checkout's build_server, e.g. "
                             "'{\"toolset\": \"full\"}' (default: the toolset)")
    parser.add_argument("--only", help="comma-separated case ids")
    parser.add_argument("--out", required=True)
    parser.add_argument("--resume", action="store_true",
                        help="keep --out's records and run only the case/repeat pairs it "
                             "lacks (each record is written as it finishes)")
    parser.add_argument("--api", choices=("anthropic", "openai"), default="anthropic",
                        help="'openai': any OpenAI-compatible chat-completions server")
    parser.add_argument("--base-url", help="with --api openai: the server's /v1 URL")
    parser.add_argument("--api-key-env", help="environment variable holding its key, if any")
    parser.add_argument("--extra-body", help="JSON merged into every model request "
                                             "(sampling, chat_template_kwargs)")
    parser.add_argument("--judge-base-url", help="with --api openai: the judge's server "
                                                 "(default: --base-url)")
    parser.add_argument("--judge-extra-body",
                        default='{"chat_template_kwargs": {"enable_thinking": false}}',
                        help="JSON merged into every judge request")
    parser.add_argument("--max-tokens", type=int, default=4096,
                        help="output limit per model turn (reasoning models need more)")
    parser.add_argument("--reset-llama-slots", action="store_true",
                        help="erase every llama.cpp KV slot before each case")
    args = parser.parse_args(argv)
    if args.api == "openai" and not args.base_url:
        parser.error("--api openai needs --base-url")
    if args.api == "openai" and args.client == "claude-code":
        parser.error("--client claude-code uses the Anthropic API's tool search")
    if args.legumista_path:
        # Before anything imports legumista: the server under test comes from there.
        path = os.path.abspath(args.legumista_path)
        if not os.path.isfile(os.path.join(path, "legumista", "__init__.py")):
            # Without this, `import legumista` would fall through to this checkout's
            # package and evaluate it under the other checkout's name.
            parser.error(f"{path} has no legumista package: a checkout from before the "
                         "package was renamed (it has legumista_agent) is evaluated with "
                         "its own evals/run.py")
        sys.path.insert(0, path)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    done = set()
    if args.resume and os.path.exists(args.out):
        with open(args.out, encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    rec = json.loads(line)
                    done.add((rec["id"], rec["repeat"]))
    else:
        open(args.out, "w", encoding="utf-8").close()

    def write(record):
        with open(args.out, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    records = asyncio.run(run_all(args, on_record=write, done=done))
    print(f"wrote {len(records)} record(s) to {args.out}"
          + (f" ({len(done)} kept from before)" if done else ""), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
