"""An OpenAI-compatible chat-completions server (llama.cpp, vLLM, SGLang, ...) behind the
slice of the Anthropic client that run.py uses: `messages.create(...)` returning content
blocks with a `stop_reason` and `usage`. Lets the evals drive a local model.

Reasoning a server returns (`reasoning_content`) is kept on the assistant turn and sent
back with it, as agent clients do, since chat templates such as Nemotron's and Qwen's read
it. `reset()` empties a llama.cpp server's KV slots (it needs `--slot-save-path`), so no
case starts from another case's cached prompt.
"""
import asyncio
import json
import urllib.request
from types import SimpleNamespace


def _post(url, body, headers, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"null")


def _get(url, headers, timeout):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"null")


def _block(kind, **fields):
    return SimpleNamespace(type=kind, **fields)


def _to_openai(system, messages):
    """Anthropic-shaped messages (as run.py builds them) to chat-completions messages."""
    out = [{"role": "system", "content": system}] if system else []
    for msg in messages:
        content = msg["content"]
        if msg["role"] == "user":
            if isinstance(content, str):
                out.append({"role": "user", "content": content})
                continue
            for part in content:      # run.py sends tool results as a user turn
                if part.get("type") == "tool_result":
                    out.append({"role": "tool", "tool_call_id": part["tool_use_id"],
                                "content": part.get("content") or "(no tool output)"})
                elif part.get("type") == "text":
                    out.append({"role": "user", "content": part["text"]})
            continue
        turn = {"role": "assistant", "content": None}
        texts = [b.text for b in content if getattr(b, "type", "") == "text" and b.text]
        if texts:
            turn["content"] = "".join(texts)
        thinking = [b.thinking for b in content if getattr(b, "type", "") == "thinking"]
        if thinking:
            turn["reasoning_content"] = "".join(thinking)
        calls = [b for b in content if getattr(b, "type", "") == "tool_use"]
        if calls:
            turn["tool_calls"] = [{"id": b.id, "type": "function",
                                   "function": {"name": b.name,
                                                "arguments": json.dumps(b.input)}}
                                  for b in calls]
        out.append(turn)
    return out


class OpenAICompatClient:
    """`messages.create` over POST {base_url}/chat/completions."""
    takes_temperature = True   # the judge asks for temperature 0 here

    def __init__(self, base_url, api_key="", extra_body=None, timeout=1800,
                 reset_slots=False):
        self.base_url = base_url.rstrip("/")
        self.root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.extra_body = dict(extra_body or {})
        self.timeout = timeout
        self.reset_slots = reset_slots
        self.messages = self

    def reset(self):
        """Erase every llama.cpp KV slot. Fails loudly: a case that might start from
        another's cache is not the measurement asked for."""
        if not self.reset_slots:
            return
        for slot in _get(f"{self.root}/slots", self.headers, 30):
            reply = _post(f"{self.root}/slots/{slot['id']}?action=erase", {}, self.headers, 120)
            if not isinstance(reply, dict) or "n_erased" not in reply:
                raise RuntimeError(f"slot {slot['id']} erase failed: {reply!r:.200}")

    async def create(self, model, max_tokens, messages, system=None, tools=None,
                     temperature=None, **_ignored):
        body = {**self.extra_body, "model": model, "max_tokens": max_tokens,
                "messages": _to_openai(system, messages)}
        if temperature is not None:
            body["temperature"] = temperature
        if tools:
            body["tools"] = [{"type": "function",
                              "function": {"name": t["name"], "description": t["description"],
                                           "parameters": t["input_schema"]}} for t in tools]
        data = await asyncio.to_thread(_post, f"{self.base_url}/chat/completions", body,
                                       self.headers, self.timeout)
        choice = data["choices"][0]
        msg = choice.get("message") or {}
        content = []
        if msg.get("reasoning_content"):
            content.append(_block("thinking", thinking=msg["reasoning_content"]))
        if msg.get("content"):
            content.append(_block("text", text=msg["content"]))
        for call in msg.get("tool_calls") or []:
            fn = call.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {"_unparseable_arguments": fn.get("arguments")}
            content.append(_block("tool_use", id=call.get("id"), name=fn.get("name"),
                                  input=args if isinstance(args, dict) else {}))
        finish = choice.get("finish_reason")
        stop = ("tool_use" if any(b.type == "tool_use" for b in content)
                else "max_tokens" if finish == "length" else "end_turn")
        usage = data.get("usage") or {}
        return SimpleNamespace(content=content, stop_reason=stop,
                               usage=SimpleNamespace(input_tokens=usage.get("prompt_tokens", 0),
                                                     output_tokens=usage.get("completion_tokens", 0)))
