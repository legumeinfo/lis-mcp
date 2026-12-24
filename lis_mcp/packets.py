"""Structured results: the typed packet a tool call produces beside its readable reply.

A handler records typed facts where it still holds them as native values (a GFF3 row, a
mine's row, a DOI's notices), before it joins them into prose. The records are never
parsed back out of a reply. `contract.py` says what may be recorded, and this module
turns what was recorded into one checked packet:

    @projection                       in a tool module: a function that records facts
    def _project_files(rec, ...):     `rec` is supplied; call it without one
        src = rec.source(...)
        rec.query("collection", collection=...)
        rec.add("file", src, path=..., ...)

    with recording("lis_files") as rec: ...           the bridge, around one call
    finish(rec, output, binding, ...)                 the packet, always schema-valid

Rules that hold for every tool:

- **A projector cannot change the readable reply.** With no recording active (a server
  without structured output, a unit test calling a handler) it does not run at all; when
  it raises, the call reports a contract failure and the reply's text is kept.
- **Nothing is silently missing.** A nullable field left out becomes null with a
  `field_gaps` entry. A record lacking a required value is quarantined with a diagnostic,
  never filled in.
- **A failure is not a finding.** The outcome follows from the sources: a failed required
  source makes it `partial`, no answer at all makes it `error`.
- **Diagnostics are safe to store.** Every message passes `safe`, which drops URLs,
  absolute paths, addresses, credentials and exception text.
"""
import contextvars
import datetime
import functools
import hashlib
import json
import logging
import math
import os
import re
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass, field

from . import contract

_log = logging.getLogger(__name__)

# The serialized packet's size limit. It is sent twice (as structuredContent and as its
# JSON text mirror) beside the readable reply, so a result can be about twice this plus
# LIS_MCP_TOOL_MAX_CHARS. Records that do not fit are dropped whole, never cut.
MAX_BYTES = int(os.environ.get("LIS_MCP_STRUCTURED_MAX_BYTES", "200000"))

_ACTIVE: contextvars.ContextVar = contextvars.ContextVar("recording", default=None)


# --- values -------------------------------------------------------------------------------
_URL = re.compile(r"\b[a-zA-Z][\w+.-]*://[^\s'\")\]}>]+")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PATH = re.compile(r"(?<![\w./<-])/(?:[^\s/'\"():;,]+/)+[^\s/'\"():;,]*")
_EXCEPTION = re.compile(r"\b((?:\w+\.)*\w*(?:Error|Exception|Timeout|Expired)): [^;)\n]*")
_CREDENTIAL = re.compile(r"(?i)\b(bearer\s+\S+|(?:token|secret|password|api[_-]?key)\s*[=:]\s*\S+"
                         r"|confirm\s*=\s*\S+|\d{9,}\.[0-9a-f]{32}|gh[a-z]_\w{16,}"
                         r"|github_pat_\w+)")


def safe(text, limit: int = 300) -> str:
    """`text` fit for a diagnostic: its first line, without URLs, absolute paths, email
    addresses, credentials or an exception's own message."""
    text = next((line for line in str(text or "").splitlines() if line.strip()), "")
    text = _CREDENTIAL.sub("[redacted]", text.strip())
    text = _EXCEPTION.sub(r"\1", text)
    text = _URL.sub("[url]", text)
    text = _EMAIL.sub("[address]", text)
    text = " ".join(_PATH.sub("[path]", text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text(value):
    """A non-empty string, or None: what a nullable string field takes."""
    if value is None:
        return None
    return str(value).strip() or None


def number(value):
    """A finite number, or None. A string is parsed; a bool is not a number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value) if not isinstance(value, (int, float)) else value
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def whole(value):
    """A non-negative integer JSON can carry exactly, or None."""
    value = number(str(value).replace(",", "") if isinstance(value, str) else value)
    return int(value) if value is not None and value == int(value) \
        and 0 <= value <= 2 ** 53 - 1 else None


def quantity(raw, unit=None, relation="eq"):
    """A measurement as the source wrote it, with its number when one can carry it. A
    p-value too small for a float keeps its text and has a null value, never zero."""
    lexeme = text(raw)
    if lexeme is None:
        return None
    value = number(lexeme)
    if value == 0 and re.search(r"[1-9]", re.split(r"[eE]", lexeme)[0]):
        value = None
    return {"raw": lexeme, "value": value, "unit": unit, "relation": relation}


def native(name, value, path=None):
    """One field of a native record, by its own name and position, its text kept."""
    if value is None:
        kind = "null"
    elif isinstance(value, bool):
        kind, value = "boolean", str(value).lower()
    elif isinstance(value, int):
        kind = "integer"
    elif isinstance(value, float):
        kind = "decimal"
    else:
        kind = "string"
    return {"name": str(name), "path": str(path if path is not None else name),
            "datatype": kind, "lexical": None if value is None else str(value)}


def flatten(node, limit=400) -> tuple:
    """Every scalar of a parsed native record as `native` fields, each with its JSON
    Pointer, and how many past `limit` were left out."""
    out = []

    def walk(value, path, name):
        if isinstance(value, dict):
            for key, item in value.items():
                walk(item, f"{path}/{str(key).replace('~', '~0').replace('/', '~1')}", str(key))
        elif isinstance(value, list):
            for i, item in enumerate(value):
                walk(item, f"{path}/{i}", name)
        else:
            out.append(native(name or "value", value, path or "/"))
    walk(node, "", "")
    return out[:limit], max(0, len(out) - limit)


def file_ref(target) -> str:
    """A name for a file that is safe to repeat: a URL's host and path, without its query
    or credentials, or a workspace path relative to the workspace."""
    from .config import WORKSPACE
    name = str(target or "").split("##idx##")[0]
    parts = urllib.parse.urlsplit(name)
    if parts.scheme and parts.netloc:
        return (parts.hostname or "") + urllib.parse.unquote(parts.path)
    if os.path.isabs(name):
        inside = os.path.relpath(os.path.realpath(name), os.path.realpath(str(WORKSPACE)))
        return os.path.basename(name) if inside.startswith("..") else inside
    return name


def strand(value):
    return value if value in ("+", "-") else "unknown"


def cite(scheme, value, role):
    return [{"scheme": scheme, "value": str(value).strip(), "role": role}] \
        if text(value) else []


def interval(state="not_requested", **span):
    """An `interval`: a reported span, or why there is none. `span` takes assembly,
    contig, start, end (1-based, closed), strand and sources."""
    if state != "reported":
        return {"state": state, "value": None}
    return {"state": state, "value": {
        "assembly": span["assembly"], "contig": span["contig"], "start": span["start"],
        "end": span["end"], "strand": strand(span.get("strand")),
        "convention": "one_based_closed", "source_refs": list(span["sources"])}}


# --- recording ----------------------------------------------------------------------------
_ROWS = {tool: {row["properties"]["kind"]["const"]: row for row in rows}
         for tool, rows in contract.TOOLS.items()}
_COMMON = ("kind", "ref", "source_refs", "origins", "field_gaps")


def _nullable(schema) -> bool:
    return {"type": "null"} in schema.get("anyOf", ())


def _listy(schema) -> bool:
    return schema.get("type") == "array"


class Recording:
    """What one call has established so far."""

    def __init__(self, tool: str):
        self.tool = tool
        self.mode, self.selectors, self.route, self.sort = None, [], "", ""
        self.sources, self._by_key = [], {}
        self.records, self.resolutions, self.diagnostics = [], [], []
        self.paging = None
        self.facets, self.sections = [], []
        self.effect = {"state": "none", "artifacts": [], "external_id": None}
        self.pending = False          # the answer is still being fetched
        self.partial = False          # part of what was asked is known to be missing
        self.quarantined = 0
        self.broken = ""              # a projector raised: what it was
        self.problem = ""             # why finish refused the result, for the log and tests
        self.rejected = []            # records that broke their own schema
        self.refusal = None           # the call was not answered: (code, message, retryable)

    # -- the question ------------------------------------------------------------------
    def query(self, mode: str, route: str = "", sort: str = "", **selectors):
        """The effective question. A selector that is None, "" or [] was not given."""
        self.mode, self.route, self.sort = mode, route or mode, sort or "source_order"
        self.selectors = []
        for key, value in selectors.items():
            values = value if isinstance(value, (list, tuple)) else [value]
            values = [str(v).lower() if isinstance(v, bool) else str(v).strip()
                      for v in values if v is not None and str(v).strip()]
            if values:
                self.selectors.append({"key": key, "values": values})

    # -- where answers came from ---------------------------------------------------------
    def source(self, system: str, key=None, *, state="answered", required=True, reason=None,
               release=None, snapshot=None, retrieved_at=None) -> str:
        """The reference of a source, declared once per (system, key). A later call that
        names the same source adds only what it gives; one that was read at least once has
        answered."""
        ident = (system, key)
        if ident in self._by_key:
            held = self._by_key[ident]
            if state != held["state"]:
                # Read in several requests, some of which failed: what was read stands, and
                # the result is partial.
                self.partial = self.partial or "answered" in (state, held["state"])
                if state != "answered" and held["state"] == "answered":
                    self.note("source.partly_read", f"part of {system} could not be read"
                              + (f": {safe(reason)}" if reason else "") + ".",
                              source=held["ref"], retryable=True)
                elif state == "answered":
                    held.update(state=state, reason=None)
                else:
                    held.update(state=state, reason=safe(reason) or held["reason"])
            for name, value in (("release", release), ("snapshot", snapshot),
                                ("retrieved_at", retrieved_at)):
                held[name] = held[name] or text(value)
            return held["ref"]
        held = {"ref": f"s{len(self.sources) + 1}", "system": system,
                "release": text(release), "snapshot": text(snapshot or key),
                "retrieved_at": text(retrieved_at), "state": state, "required": required,
                "reason": safe(reason) or None}
        self._by_key[ident] = held
        self.sources.append(held)
        if state in ("failed", "pending") and required:
            self.note(f"source.{state}", f"{system} "
                      + ("did not answer" if state == "failed" else "is still answering")
                      + (f": {held['reason']}" if held["reason"] else "") + ".",
                      source=held["ref"], retryable=True)
        return held["ref"]

    def answered(self, ref) -> bool:
        return any(s["ref"] == ref and s["state"] == "answered" for s in self.sources)

    # -- the answer ----------------------------------------------------------------------
    def add(self, kind: str, sources, *, gaps=None, locator=None, origins=None, **fields):
        """One record. `sources` is a source reference or several. `gaps` maps a field to
        why it is empty; a nullable field left null without one is `not_available`, a list
        field never given is `not_requested`. `locator` names the native record when every
        field came from it; otherwise give `origins` as (source, locator, [fields]).
        Returns the record's reference, or None when it was quarantined."""
        row = _ROWS[self.tool][kind]
        props = row["properties"]
        unknown = set(fields) - set(props)
        if unknown:
            raise KeyError(f"{self.tool}.{kind} has no field {sorted(unknown)}")
        refs = [sources] if isinstance(sources, str) else list(dict.fromkeys(sources))
        gaps = dict(gaps or {})
        record, missing = {"kind": kind, "ref": f"r{len(self.records) + 1}",
                           "source_refs": refs}, []
        for name, schema in props.items():
            if name in _COMMON:
                continue
            value = fields.get(name)
            if isinstance(value, str) and not value.strip() and schema is not None \
                    and schema != {"type": "string"}:
                value = None
            if value is None and _listy(schema):
                value = []
                if name not in fields and not schema.get("minItems"):
                    gaps.setdefault(name, "not_requested")
            if value is None:
                if schema == {"$ref": "#/$defs/interval"}:
                    value = interval("not_requested")
                    gaps.setdefault(name, "not_requested")
                elif _nullable(schema):
                    gaps.setdefault(name, "not_available")
                else:
                    missing.append(name)
            record[name] = value
        if missing:
            self.quarantine(kind, missing, refs[0] if refs else None)
            return None
        filled = [f"/{n}" for n in record if n not in _COMMON and n not in gaps
                  and record[n] not in (None, [])]
        found = [(refs[0], locator, None)] if locator else (origins or [])
        record["origins"] = [
            {"source_ref": s, "locator": str(where),
             "fields": [f if f.startswith("/") else "/" + f for f in names or ()] or filled}
            for s, where, names in found if (names or filled)]
        record["field_gaps"] = [{"field": "/" + n, "reason": r} for n, r in gaps.items()]
        self.records.append(record)
        return record["ref"]

    def quarantine(self, kind, why, source=None):
        self.quarantined += 1
        self.partial = True
        self.note("record.quarantined", f"a {kind} record was left out: the source gives no "
                  f"usable {', '.join(why)}.", source=source)

    def resolve(self, ordinal: int, label, attempts, selected=(), state=None):
        """What became of one input. `attempts` are from `attempt`, in the order tried."""
        selected = list(dict.fromkeys(selected))
        if state is None:
            hit = any(a["state"] == "hit" for a in attempts)
            failed = any(a["state"] in ("failed", "not_checked") for a in attempts)
            state = ("resolved" if selected else "ambiguous" if hit else
                     "unavailable" if failed else "missing")
        self.resolutions.append({"ordinal": ordinal, "label": str(label), "state": state,
                                 "attempts": attempts, "selected_ids": selected})

    def note(self, code, message, level="warning", *, source=None, record=None,
             retryable=False):
        entry = {"code": code, "level": level, "message": safe(message) or code,
                 "source_ref": source, "record_ref": record, "retryable": retryable}
        if entry not in self.diagnostics:
            self.diagnostics.append(entry)

    def refuse(self, code, message, retryable=False):
        """The call has no answer, though its readable reply is not marked a failure (an
        unknown data type, a collection that does not exist). The first refusal stands."""
        self.refusal = self.refusal or (code, message, retryable)

    def page(self, unit, total=None, offset=0, *, end=None, pageable=False, snapshot=None):
        """How the records relate to everything there is. `pageable` when the tool takes
        an offset, so what is left can be asked for; otherwise what is left is `capped`.
        Without `end`, a known total decides, and an unknown one stays unknown."""
        self.paging = {"unit": unit, "total": total, "offset": offset, "end": end,
                       "pageable": pageable, "snapshot": snapshot}


def attempt(method, state, sources=(), candidates=(), detail=None) -> dict:
    """One route tried for one input."""
    return {"method": method, "state": state,
            "source_refs": [sources] if isinstance(sources, str) else list(sources),
            "candidates": list(dict.fromkeys(candidates)), "detail": safe(detail) or None}


@contextmanager
def recording(tool: str):
    """Record what the calls inside establish. Threads started with asyncio.to_thread
    share it; a ThreadPoolExecutor's do not, so record from the handler itself."""
    rec = Recording(tool)
    token = _ACTIVE.set(rec)
    try:
        yield rec
    finally:
        _ACTIVE.reset(token)


def active() -> bool:
    """Whether this call is being recorded: for work done only for the packet."""
    return _ACTIVE.get() is not None


def projection(fn):
    """Mark a function that records facts. It gets the active recording as its first
    argument, does nothing when there is none, and cannot fail the call it is part of."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        rec = _ACTIVE.get()
        if rec is None or rec.broken:
            return None
        try:
            return fn(rec, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - reported by finish as a contract failure
            _log.exception("projection %s failed for %s", fn.__name__, rec.tool)
            rec.broken = f"{fn.__name__}: {type(exc).__name__}"
            return None
    return run


# --- the compiled contracts ---------------------------------------------------------------
class ContractError(ValueError):
    """A contract is missing, altered or does not cover what is being served."""


@dataclass
class Binding:
    """One served tool's contract, compiled for one server."""
    tool: str
    schema: dict
    entry: dict
    toolset: str
    envelope: object                       # validates a packet with no records
    rows: dict = field(default_factory=dict)      # kind -> that record's validator


def load(names, toolset: str, directory=None) -> dict:
    """{tool: Binding} for the tools named. Raises ContractError when one has no released
    schema, a file does not match its digest, or the schemas are not this contract's."""
    from pathlib import Path

    from jsonschema import Draft202012Validator, FormatChecker

    if not names:                 # structured output is off: no contract can stop a server
        return {}
    base = Path(directory) if directory else contract.SCHEMAS
    try:
        manifest = json.loads((base / "manifest.json").read_bytes())
    except (OSError, ValueError) as exc:
        raise ContractError(f"the schema manifest is unreadable ({type(exc).__name__})") \
            from None
    if manifest.get("version") != contract.VERSION:
        raise ContractError(f"the packaged schemas are contract {manifest.get('version')}, "
                            f"this server writes {contract.VERSION}")
    entries = {e["tool"]: e for e in manifest["schemas"]}
    bound = {}
    for name in names:
        entry = entries.get(name)
        if entry is None:
            raise ContractError(f"{name} has no structured-output contract")
        if toolset not in entry["profiles"]:
            raise ContractError(f"{name}'s contract does not cover the {toolset} toolset")
        try:
            data = (base / entry["path"]).read_bytes()
        except OSError:
            raise ContractError(f"{name}'s schema is missing") from None
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ContractError(f"{name}'s schema does not match its digest")
        schema = json.loads(data)
        Draft202012Validator.check_schema(schema)
        checker = FormatChecker()
        items = schema["properties"]["records"]["items"]
        rows = {row["properties"]["kind"]["const"]:
                Draft202012Validator({"$defs": schema["$defs"], **row}, format_checker=checker)
                for row in items.get("oneOf", [items])}
        bound[name] = Binding(name, schema, entry, toolset,
                              Draft202012Validator(schema, format_checker=checker), rows)
    return bound


# --- the rules a schema cannot say ----------------------------------------------------------
def _need(ok, message):
    if not ok:
        raise ValueError(message)


def _points(record, pointer) -> bool:
    """Whether a JSON Pointer names something in `record`."""
    if not pointer.startswith("/"):
        return False
    at = record
    for part in pointer[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(at, dict) and part in at:
            at = at[part]
        elif isinstance(at, list) and part.isdigit() and int(part) < len(at):
            at = at[int(part)]
        else:
            return False
    return True


def _check_page(page, count):
    if page is None:
        return
    end = page["offset"] + count
    _need(page["returned"] == count, "page count differs from its records")
    if page["end"] == "more":
        _need(page["next_offset"] == end, "the next offset does not follow the page")
    if page["total"] is not None:
        _need(end <= page["total"] or not count, "the page runs past its total")
        _need(page["end"] != "exhausted" or end >= page["total"], "exhausted before the total")
        _need(page["end"] != "more" or end < page["total"], "more after the total")


_ONE_KIND = {
    ("mine_gene", "families"): "family", ("mine_gene", "ontology"): "ontology",
    ("mine_gene", "proteins"): "protein", ("mine_gene", "expression"): "expression",
    ("mine_gene", "pangenes"): "pangene",
    ("mine_gene_description", "genes"): "gene_match",
    ("mine_gene_description", "families"): "family_match",
    ("ncbi_entrez", "gene"): "gene_record", ("ncbi_entrez", "sra"): "run",
    ("ncbi_entrez", "esummary"): "entrez_record", ("ncbi_entrez", "efetch"): "entrez_record",
    ("ncbi_datasets", "assemblies"): "assembly_record",
    ("ncbi_datasets", "version"): "client_version",
    ("ncbi_datasets", "summary"): "dataset", ("ncbi_datasets", "taxonomy"): "dataset",
    ("read_region", "fasta"): "reference_slice", ("read_region", "indexed"): "indexed_row",
    ("read_region", "names"): "indexed_name",
    ("lis_synteny", "assemblies"): "assembly", ("lis_synteny", "partners"): "partner",
    ("lis_synteny", "blocks"): "block",
}


def check(packet, binding, *, rows=True):
    """Raise unless `packet` satisfies its schema and the rules between its parts."""
    json.dumps(packet, allow_nan=False)
    binding.envelope.validate({**packet, "records": []})
    records, outcome, tool = packet["records"], packet["outcome"], packet["tool"]
    if rows:
        for record in records:
            validator = binding.rows.get(record.get("kind"))
            _need(validator is not None, "unknown record kind")
            validator.validate(record)
    sources = {s["ref"]: s for s in packet["sources"]}
    answered = {r for r, s in sources.items() if s["state"] == "answered"}
    refs = {r["ref"] for r in records}
    _need(len(sources) == len(packet["sources"]) and len(refs) == len(records),
          "a local reference is repeated")
    useful = outcome in ("ok", "partial")
    _need(useful or not records, "records without an answer")
    _need(answered or not useful, "an answer without a source")
    if outcome == "ok":
        _need(all(r in answered for r, s in sources.items() if s["required"]),
              "a required source did not answer")
    for d in packet["diagnostics"]:
        _need(d["source_ref"] in sources or d["source_ref"] is None, "a diagnostic's source")
        _need(d["record_ref"] in refs or d["record_ref"] is None, "a diagnostic's record")

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            if "source_refs" in node:
                _need(set(node["source_refs"]) <= sources.keys(), "an undeclared source")
                if not ("candidates" in node and node.get("state") != "hit") \
                        and node.get("state") not in ("failed", "not_checked") \
                        and not (node.get("kind") == "check"
                                 and node["status"] == "unchecked"):
                    _need(answered & set(node["source_refs"]), "a fact without a source")
            if "convention" in node:
                _need(node["start"] <= node["end"], "a reversed interval")
                _need(node["convention"] != "one_based_closed" or node["start"] > 0,
                      "a closed interval starting at 0")
            for item in node.values():
                walk(item)
    walk({k: packet[k] for k in packet if k != "diagnostics"})
    for record in records:
        for origin in record["origins"]:
            _need(origin["source_ref"] in answered & set(record["source_refs"]),
                  "an origin outside its record's sources")
        for pointer in ([g["field"] for g in record["field_gaps"]]
                        + [p for o in record["origins"] for p in o["fields"]]):
            _need(_points(record, pointer), f"a dangling pointer {pointer}")
    seen = set()
    for item in packet["resolutions"]:
        _need(item["ordinal"] not in seen, "an input ordinal is repeated")
        seen.add(item["ordinal"])
        hits = {c for a in item["attempts"] if a["state"] == "hit" for c in a["candidates"]}
        _need(set(item["selected_ids"]) <= hits, "a selection no route found")
        _need((item["state"] == "resolved") == bool(item["selected_ids"]),
              "a resolution's state contradicts its selection")
    _check_page(packet["page"], len(records))
    _check_tool(packet, binding, sources, useful)


def _check_tool(packet, binding, sources, useful):
    tool, query, records = packet["tool"], packet["query"], packet["records"]
    mode = query["mode"] if query else None
    keys = [s["key"] for s in query["selectors"]] if query else []
    given = {s["key"]: s["values"] for s in query["selectors"]} if query else {}
    _need(len(keys) == len(given), "a selector is repeated")
    full_only = binding.entry["full_only_modes"]
    _need(binding.toolset == "full" or mode not in full_only, "a mode this toolset lacks")
    effect = packet.get("effect")
    if effect:
        ids = [a["id"] for a in effect["artifacts"]]
        _need(len(set(ids)) == len(ids), "an artifact is repeated")
        if effect["state"] == "none":
            _need(not ids and effect["external_id"] is None, "a receipt without an effect")
        else:
            _need(binding.toolset == "full", "an effect in a read-only toolset")
            _need(mode is None or mode in full_only, "an effect in a read mode")
            _need(not any(d["retryable"] for d in packet["diagnostics"]),
                  "a retryable effect")
            _need(effect["state"] == "committed" or packet["outcome"] in ("partial", "error"),
                  "an uncertain effect reported as success")
        _need(tool == "report_data_issue" or effect["external_id"] is None,
              "an external receipt from a local tool")
    if not useful:
        _need(not packet.get("facets") and not packet.get("sections"), "parts without a result")
        return
    kind = _ONE_KIND.get((tool, mode))
    _need(kind is None or all(r["kind"] == kind for r in records), f"a record not of {mode}")
    if tool == "lis_gene":
        forms = {"gene", "ids", "region", "family", "ncbi"}
        _need(forms & set(given) == {mode}, "selector and mode differ")
        if mode in ("gene", "ids", "ncbi"):
            _need(sorted((x["ordinal"], x["label"]) for x in packet["resolutions"])
                  == list(enumerate(given[mode])), "an input is unaccounted for")
    if tool == "mine_gene":
        _need(given.get("about") == [mode], "about and mode differ")
    if tool == "mine_trait":
        groups = ["qtl", "gwas"] if mode == "both" else [mode]
        sections = packet["sections"]
        _need([s["section"] for s in sections] == groups, "the sections of this mode")
        for part in sections:
            mine = [r for r in records if r["kind"] == part["section"]]
            _need(part["record_refs"] == [r["ref"] for r in mine], "a section's records")
            unread = part["state"] in ("failed", "not_checked")
            _need((part["page"] is None) == unread and not (unread and mine),
                  "a section's page")
            _need(part["state"] == "answered" or packet["outcome"] == "partial",
                  "a hidden section gap")
            _need(all(set(r["source_refs"]) <= set(part["source_refs"]) for r in mine),
                  "a section's sources")
            _check_page(part["page"], len(mine))
        page = packet["page"]
        _need(sections[0]["page"] == page if mode != "both" else
              (page["end"], page["total"], page["offset"]) == ("unknown", None, 0),
              "the page of this mode")
        _need(all(r["kind"] in groups for r in records), "a record outside its sections")
    if tool == "verify_ids":
        ordinals = [r["ordinal"] for r in records]
        _need(len(set(ordinals)) == len(ordinals), "an input is checked twice")
        if packet["page"]["end"] == "exhausted" and "input_count" in given:
            _need(sorted(ordinals) == list(range(int(given["input_count"][0]))),
                  "an input is unchecked")
    if tool in ("samtools", "bcftools"):
        commands = [r for r in records if r["kind"] == "command"]
        _need(len(commands) == 1, "one command summary")
        _need(given.get("subcommand") == [commands[0]["subcommand"]], "another command")
    if tool == "tabix_index":
        _need(len(records) == 1 and effect["state"] == "committed", "an index receipt")
        _need({records[0]["data_id"], records[0]["index_id"]} <= set(ids), "an index artifact")
    if tool == "report_data_issue":
        _need(len(records) == 1, "one disposition")
        filed = records[0]["disposition"] == "filed"
        _need(effect["state"] == ("committed" if filed else "none"), "the issue's receipt")
        _need(not filed or effect["external_id"] == records[0]["reference"], "the issue's URL")
    for r in records:
        kind = r["kind"]
        if kind == "gene":
            _need(all(not r[k]["value"] or r[k]["value"]["assembly"] == r["assembly"]
                      for k in ("gene_span", "coding_extent")), "a span on another assembly")
        elif kind == "expression":
            _need((r["measurement_state"] == "reported") == (r["value"] is not None),
                  "a measurement's state")
        elif kind == "feature_sequence":
            _need((r["sequence"] is not None) == (mode == "inline" and r["failure"] is None),
                  "a sequence outside an inline result")
            _need(mode != "files" or r["failure"] or r["artifact_id"] in set(ids),
                  "a sequence without its file")
        elif kind == "passage":
            _need(mode != "metadata", "a passage in a record")
        elif kind == "placement" and r["location"]["value"]:
            _need(r["assembly"] == r["location"]["value"]["assembly"], "a marker's assembly")
        elif kind == "browser":
            _need(r["view"] == mode, "another view")
        elif kind == "context_view":
            _need(r["figure"] == (mode == "figure"), "another view")
        elif kind == "gwas" and r["p_value"] and r["p_value"]["value"] is not None:
            _need(0 <= r["p_value"]["value"] <= 1, "a p-value outside 0..1")
        elif kind == "work":
            _need(all(x["source_ref"] in r["source_refs"] for x in r["ranks"]), "a rank's source")
        if kind in ("feature_sequence", "reference_slice", "sequence") \
                and r["sequence"] is not None:
            _need(len(r["sequence"]) == r["length"], "a sequence's length")


# --- from a recording to a packet -----------------------------------------------------------
_CODES = (
    ("server.unavailable", r"no LIS catalog|unavailable on this server|not installed|"
                           r"could not import|needs the '", False),
    ("access.refused", r"refus|not permitted|disabled on this server|blocked URL|outside the "
                       r"project workspace|only with the user|only after the user", False),
    ("source.unavailable", r"timed out|request failed|lookup failed|could not (?:read|reach|be "
                           r"reached|check)|every mine failed|failed at every source|download "
                           r"failed|HTTP \d|esummary|stayed busy|worker failed", True),
    ("input.invalid", r"missing|must be|pass |provide |unknown|bad |needs |takes |expected|"
                      r"not (?:a|an|one) |neither|give ", False),
)


def error_code(message: str):
    """(code, retryable) for a failure the handler described only in words."""
    for code, pattern, retryable in _CODES:
        if re.search(pattern, message or "", re.IGNORECASE):
            return code, retryable
    return "tool.failed", False


def _packet(rec, outcome, **parts):
    base = {"schema_version": contract.VERSION, "tool": rec.tool, "outcome": outcome,
            "query": None, "sources": [], "page": None, "records": [], "resolutions": [],
            "diagnostics": []}
    if rec.tool == "mine_search":
        base["facets"] = []
    if rec.tool == "mine_trait":
        base["sections"] = []
    if rec.tool in contract.EFFECTS:
        base["effect"] = rec.effect
    base.update(parts)
    return base


def error_packet(rec, code, message, retryable=False, *, query=None, sources=(), more=()):
    """A minimal error, built without anything a projector produced except the receipt of
    an effect: what was written must be reported whatever else went wrong."""
    effected = rec.tool in contract.EFFECTS and rec.effect["state"] != "none"
    # An error about a source keeps only diagnostics of sources it still lists.
    held = {s["ref"] for s in sources}
    notes = [{"code": code, "level": "error", "message": safe(message) or code,
              "source_ref": None, "record_ref": None, "retryable": retryable}]
    notes += [{**d, "record_ref": None} for d in more
              if d["source_ref"] is None or d["source_ref"] in held]
    if effected:
        notes = [{**d, "retryable": False} for d in notes]
    return _packet(rec, "error", query=query, sources=list(sources), diagnostics=notes)


def _query(rec):
    return {"mode": rec.mode, "selectors": rec.selectors, "route": rec.route,
            "sort": rec.sort} if rec.mode else None


def _page(paging, returned):
    paging = paging or {"unit": "record", "total": None, "offset": 0, "end": None,
                        "pageable": False, "snapshot": None}
    end, total, reached = paging["end"], paging["total"], paging["offset"] + returned
    if end is None:
        end = ("unknown" if total is None else "exhausted" if reached >= total else
               "more" if paging["pageable"] and returned else "capped")
    if end == "more" and not returned:
        end = "unknown"
    return {"unit": paging["unit"], "offset": paging["offset"], "returned": returned,
            "total": total, "end": end, "next_offset": reached if end == "more" else None,
            "snapshot": paging["snapshot"], "set_sha256": None}


def _assemble(rec, records, cut=0):
    """The packet for `records`, a leading run of what was recorded."""
    kept = {r["ref"] for r in records}
    notes = [{**d, "record_ref": d["record_ref"] if d["record_ref"] in kept else None}
             for d in rec.diagnostics]
    paging = dict(rec.paging) if rec.paging else None
    if cut:
        notes.append({"code": "page.byte_limit", "level": "warning", "message":
                      f"{cut} record(s) did not fit this server's size limit for one result; "
                      + ("continue from next_offset." if paging and paging["pageable"] else
                         "narrow the request to see them."),
                      "source_ref": None, "record_ref": None, "retryable": False})
        if paging:
            paging["end"] = "more" if paging["pageable"] else "capped"
    if rec.quarantined and paging and paging["end"] is None and not cut:
        paging["end"], paging["total"] = "unknown", None
    page = _page(paging, len(records))
    extra = {}
    if rec.tool == "mine_search":
        extra["facets"] = rec.facets
    if rec.tool == "mine_trait":
        extra["sections"] = []
        for part in rec.sections:
            mine = [r for r in records if r["kind"] == part["section"]]
            lost = sum(1 for r in rec.records if r["kind"] == part["section"]) - len(mine)
            own = dict(part["paging"]) if part.get("paging") else None
            if own and lost:
                own["end"] = "more"
            extra["sections"].append({
                "section": part["section"], "state": part["state"],
                "source_refs": part["source_refs"], "suggestions": part["suggestions"],
                "page": _page(own, len(mine)) if own else None,
                "record_refs": [r["ref"] for r in mine]})
        if len(extra["sections"]) == 1:
            page = extra["sections"][0]["page"] or page
        else:
            page = {**page, "offset": 0, "total": None, "end": "unknown", "next_offset": None}
    required = [s for s in rec.sources if s["required"]]
    partial = rec.partial or any(s["state"] != "answered" for s in required)
    if partial and not notes:
        notes.append({"code": "result.partial", "level": "warning", "message":
                      "part of what was asked could not be answered.", "source_ref": None,
                      "record_ref": None, "retryable": False})
    return _packet(rec, "partial" if partial else "ok", query=_query(rec),
                   sources=rec.sources, page=page, records=records,
                   resolutions=rec.resolutions, diagnostics=notes, **extra)


def _size(packet) -> int:
    return len(dumps(packet).encode())


def dumps(packet) -> str:
    return json.dumps(packet, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def finish(rec, output, binding, max_bytes=None) -> dict:
    """The packet for one call, always valid against the tool's schema. `output` is the
    handler's readable ToolOutput. Anything that keeps the recorded facts from being a
    valid result becomes a minimal error; an effect's receipt survives it."""
    limit = max_bytes or MAX_BYTES
    try:
        packet = _finish(rec, output, binding, limit)
        check(packet, binding)
        return packet
    except Exception as exc:  # noqa: BLE001 - becomes the minimal error below
        rec.problem = safe(getattr(exc, "message", None) or exc)
        _log.error("structured result of %s rejected: %s", rec.tool, rec.problem)
    packet = error_packet(rec, "contract.violation", "this server could not express the "
                          "result in its published structure. The fault is the server's, "
                          "not a finding about the data.")
    check(packet, binding)
    return packet


def _finish(rec, output, binding, limit):
    failed = [s for s in rec.sources if s["state"] in ("failed", "not_checked", "pending")]
    if rec.refusal and not rec.broken and not output.is_error:
        code, message, retryable = rec.refusal
        return error_packet(rec, code, message, retryable, query=_query(rec), sources=failed)
    if output.is_error:
        code, retryable = error_code(output.text)
        if output.code:
            code, retryable = output.code, output.code.startswith("source.")
        return error_packet(rec, code, output.text.removeprefix("error:").strip(), retryable,
                            query=_query(rec), sources=failed,
                            more=[d for d in rec.diagnostics if d["source_ref"]])
    # A reply that never said how its records relate to the whole is a path no projector
    # covers: an empty result there would read as an absence.
    if rec.broken or rec.mode is None or (rec.paging is None and not rec.pending
                                          and not rec.sections):
        _log.error("no structured result for %s: %s", rec.tool,
                   rec.broken or "this path records nothing")
        return error_packet(rec, "contract.violation", "this server could not express the "
                            "result in its published structure. The fault is the server's, "
                            "not a finding about the data.")
    if rec.pending:
        sources = [s for s in rec.sources if s["state"] != "answered"]
        notes = [{**d, "record_ref": None} for d in rec.diagnostics
                 if d["source_ref"] is None or d["source_ref"] in {s["ref"] for s in sources}]
        return _packet(rec, "pending", query=_query(rec), sources=sources, diagnostics=notes
                       or [{"code": "source.pending", "level": "info", "message":
                            "the result is still being fetched; make the same call again.",
                            "source_ref": None, "record_ref": None, "retryable": True}])
    if not any(s["state"] == "answered" for s in rec.sources):
        return error_packet(rec, "source.unavailable", "no source answered.", True,
                            query=_query(rec), sources=failed,
                            more=[d for d in rec.diagnostics if d["source_ref"]])
    good = []
    for record in rec.records:
        problem = next(binding.rows[record["kind"]].iter_errors(record), None)
        if problem is None:
            good.append(record)
        else:
            rec.rejected.append(f"{record['kind']}: {safe(problem.message)}")
            _log.error("%s: a record was quarantined: %s", rec.tool, rec.rejected[-1])
            rec.quarantine(record["kind"], ["/".join(map(str, problem.path)) or "value"])
    rec.records = good
    packet = _assemble(rec, good)
    if _size(packet) <= limit:
        return packet
    low, high = 0, len(good)            # the longest leading run that fits
    while low < high:
        mid = (low + high + 1) // 2
        if _size(_assemble(rec, good[:mid], len(good) - mid)) <= limit:
            low = mid
        else:
            high = mid - 1
    if not low:
        return error_packet(rec, "result.too_large", "the result's first record alone exceeds "
                            "this server's size limit for one result; narrow the request.",
                            query=_query(rec))
    return _assemble(rec, good[:low], len(good) - low)
