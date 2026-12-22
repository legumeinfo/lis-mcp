#!/usr/bin/env python3
"""The Tool interface every legumista tool is built from; mcp_server bridges it to FastMCP.

A tool is a name + description + JSON schema for its arguments, a read-only flag
(advertised as the MCP `readOnlyHint`; see mcp_server.annotations_for), and an async
`run(args)` returning text: a `str`, or a `results.ToolOutput` when the handler wants to
mark a failure explicitly (bare strings starting "error:" are treated as failures too;
see results.coerce). `to_openai()` renders the OpenAI function-tool spec (OpenAI spec
https://github.com/openai/openai-openapi: ChatCompletionTool / FunctionObject). Only the
tests call it, to check every schema is a valid function tool; mcp_server's
`_normalize_params` applies the same normalization to the schema the server advertises.

Naming convention: tool names are **snake_case** throughout. This is what the
OpenAI-compatible ecosystem uses (every example in the OpenAI function-calling guide and
Anthropic tool-use docs is snake_case), it satisfies the tool-name grammar
`^[a-zA-Z0-9_-]{1,128}$`, it tokenizes on clean word boundaries, and it matches the models'
training distribution — all of which improve name→intent recognition and reliable
selection.
"""
from dataclasses import dataclass
from typing import TYPE_CHECKING, Awaitable, Callable, Optional

if TYPE_CHECKING:
    from .results import ToolOutput  # noqa: F401

# args (dict) -> result (awaited): text, or a results.ToolOutput carrying is_error
ToolRun = Callable[[dict], Awaitable["str | ToolOutput"]]
# args (dict) -> True if THIS specific call writes (mutates disk/state). Optional: for
# tools whose read/write nature depends on the arguments — e.g. a `samtools` dispatcher
# where `view` reads but `sort` writes. Nothing in the server consults it: each handler
# enforces writes itself (tools_pysam._dispatch and _tabix_index, tools_extract). It
# records the classification, which the tests check.
WritesFn = Callable[[dict], bool]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict          # JSON Schema, type "object"
    read_only: bool
    run: ToolRun
    # Per-call write classifier (see WritesFn). When None, `read_only` describes the
    # whole tool.
    writes: Optional[WritesFn] = None
    # MCP `openWorldHint`: True when the tool may reach services outside LIS and the
    # server itself (NCBI, the scholarly APIs, arbitrary http(s) URLs, GitHub). False
    # only for tools whose every request stays within the LIS Data Store, the LIS mines
    # or the local workspace. True is the safe default, as in the MCP spec.
    open_world: bool = True
    # MCP `destructiveHint`, meaningful only when the tool can write: True when a write
    # may overwrite or remove existing data rather than only add to it. A read-only tool
    # is always advertised as non-destructive.
    destructive: bool = False

    def to_openai(self) -> dict:
        """Render the OpenAI function-tool spec.

        We normalise the parameter schema for reliable function calling:
        - guarantee a well-formed `{"type": "object", "properties": {...}}` envelope, and
        - set `additionalProperties: false` so the model is discouraged from inventing
          argument keys the tool does not accept.

        We deliberately do *not* emit `strict: true`. Strict mode requires every property
        to be listed in `required` (optionals modelled as nullable) and is not uniformly
        supported across OpenAI-compatible endpoints. `additionalProperties: false` plus
        clear, imperative descriptions gives most of the reliability benefit while staying
        portable.
        """
        params = dict(self.parameters or {"type": "object", "properties": {}})
        params.setdefault("type", "object")
        params.setdefault("properties", {})
        params.setdefault("additionalProperties", False)
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description or "",
                "parameters": params,
            },
        }
