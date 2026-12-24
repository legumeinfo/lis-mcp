#!/usr/bin/env python3
"""LIS InterMine tools — narrow, per-question queries against a LIS mine.

Complements `tools_lis.py` (the Data Store). The Data Store serves *files*; a mine serves
*curated relationships* — gene families, ontology annotations, protein records, expression
values. Notably `geneFamilyAssignments` is queryable here by gene across every genome,
while the Data Store ships it per annotation as a `.gfa.tsv.gz` that only the gene
selector's family form reads (whole, one annotation at a time).

**One tool per biologist question, not one tool per data class.** The mine's model has ~91
classes; exposing a general query builder would push InterMine's failure modes onto the
model. Each tool (or each `about`/`kind` of one) owns tested PathQueries, so the traps
are handled once:

1. **Silent empty results.** InterMine answers HTTP *200* with `results: []` and puts the
   real reason in `wasSuccessful`/`error` — e.g. an under-specified template returns
   "There isn't a specified constraint value ... this constraint is required." A client
   that reads `results` alone concludes "no data" when the truth is "bad query". Every
   result here goes through `_run`, which separates *failed* from *valid but empty*.
2. **Which identifier field?** A LIS gene is `Glyma.12G040000` (name / secondaryIdentifier)
   and `glyma.Wm82.gnm4.ann1.Glyma.12G040000` (primaryIdentifier). Rather than choose, all
   gene constraints use InterMine's `LOOKUP` operator, which searches identifier fields.
3. **One gene name, several assemblies.** A bare name matches gnm2, gnm4 AND gnm6 — three
   different loci. Results always carry the assembly/annotation, and `assembly`/
   `annotation` narrow it.
4. **Large result sets.** One gene has 639 expression values, and a description search can
   return 200,000 genes. Every result is fetched whole, in parallel chunks under a sort
   with no ties, up to a safety limit that is always reported (`_fetch_all`), and paged
   from the merged list. A fetch that outlasts TIME_BUDGET keeps running, and the same
   call collects it.
5. **A mine that does not exist.** Only ~10 genera have a mine; the store holds ~48 species
   that have none. Routing them by name produced a 404 the model reads as an outage, so
   the catalog's published mines are checked BEFORE any request (see `_known_mines`).

Merged results are cached for paging, bounded by row count (`_merged_result`), and small
lookups by number (`_cached`). Both expire after CACHE_SECONDS and with the catalog they
were routed by, and keep the time their mine was read. Errors are never cached, so a retry
retries.

Mine selection (`_plan`): every query goes to `MINE` (env `LIS_MCP_LIS_MINE`, default
`legumemine`, the pan-legume mine) whenever its data model has the class queried, and to
the subject genus's own mine too, when one exists and has it. Neither mine holds
everything the other does, and agents told so still queried legumemine alone, so the
tools ask both and merge them (`_merge`), marking each row with the mine(s) holding it.
'taxon' names the subject and filters by it; there is no way to ask one mine alone.
"""
import asyncio
import os
import re
import threading
import time
import urllib.parse
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from itertools import zip_longest
from xml.sax.saxutils import escape, quoteattr

from . import lis_ids, packets, records, tools_catalog
from .net import _get, _validate_url
from .packets import attempt, cite, projection
from .results import MAX_CHARS, _cap, count_phrase
from .tool import Tool

MINES_BASE = os.environ.get("LIS_MCP_LIS_MINES_BASE",
                            "https://mines.legumeinfo.org").rstrip("/")
MINE = os.environ.get("LIS_MCP_LIS_MINE", "legumemine")
# Characters of rows per reply. The rest of MAX_CHARS is left for what callers append (a
# footer, the family caveat), so rows are dropped whole here and never cut mid-row by
# _cap -- a list cut mid-row has no honest "continue from" point.
ROW_BUDGET = MAX_CHARS - 2500


def _service(mine: str) -> str:
    return f"{MINES_BASE}/{mine}/service"


def _pathquery(view, constraints, sort=None) -> str:
    """Build PathQuery XML. Values are attribute-escaped — a gene name is model-supplied
    input and must never be able to close the tag and inject a constraint."""
    parts = [f'<query model="genomic" view={quoteattr(" ".join(view))}']
    if sort:
        parts.append(f" sortOrder={quoteattr(sort)}")
    parts.append(">")
    for path, op, value in constraints:
        if isinstance(value, (list, tuple)):      # ONE OF / NONE OF: one <value> each
            parts.append(f'<constraint path={quoteattr(path)} op={quoteattr(op)}>'
                         + "".join(f"<value>{escape(str(v))}</value>" for v in value)
                         + "</constraint>")
            continue
        parts.append(f'<constraint path={quoteattr(path)} op={quoteattr(op)} '
                     f'value={quoteattr(str(value))}/>')
    parts.append("</query>")
    return "".join(parts)


def _url(mine: str, xml: str, fmt: str, size: int = None, start: int = 0) -> str:
    params = {"query": xml, "format": fmt}
    if size is not None:
        params["size"] = str(size)
    if start:
        params["start"] = str(start)
    return f"{_service(mine)}/query/results?" + urllib.parse.urlencode(params)


# --- response cache --------------------------------------------------------------------
# A mine answer is deterministic for the life of a request: the same PathQuery at the same
# size returns the same rows. An agent working one gene re-issues them anyway (the
# existence check `_gene_presence` runs on every empty per-gene reply and in verify_ids),
# so identical queries are collapsed to one round trip. Merged multi-mine results have
# their own cache (`_merged_result`).
#
# ONLY successes are cached. Caching an error would turn a transient outage into a
# permanent one for this process, and the "retry later" advice we hand back would be a lie.
#
# LIS reloads a mine in place, under the same URL, so an answer kept for the life of the
# process could outlive the release it came from. Each is kept CACHE_SECONDS at most.
CACHE_SECONDS = float(os.environ.get("LIS_MCP_MINE_CACHE_SECONDS", str(6 * 3600)))
CACHE_ENTRIES = 2000
_CACHE: "OrderedDict" = OrderedDict()       # key -> (stored at, value)
_CACHE_LOCK = threading.Lock()


def _epoch():
    """The catalog that routes queries to mines; answers cached under another are not
    used."""
    return id(tools_catalog._STATE.get("controller"))


def _fresh(stored_at) -> bool:
    return time.monotonic() - stored_at < CACHE_SECONDS


def _cached(key, compute):
    """Memoize `compute()` under `key`, unless it reports failure.

    `compute` returns (value, cacheable); the miss is recomputed every time when
    `cacheable` is false, and after CACHE_SECONDS. Same shape as tools_catalog's lazy load: a plain dict behind a
    lock, since the values are immutable results and the cost of a double-compute race is
    one extra request, not corruption."""
    key = (_epoch(), key)
    with _CACHE_LOCK:
        if key in _CACHE and _fresh(_CACHE[key][0]):
            return _CACHE[key][1]
    value, cacheable = compute()
    if cacheable:
        with _CACHE_LOCK:
            _CACHE[key] = (time.monotonic(), value)
            _CACHE.move_to_end(key)
            while len(_CACHE) > CACHE_ENTRIES:
                _CACHE.popitem(last=False)
    return value


def reset_cache():
    """Forget every cached mine response. For tests, and for a future reload command."""
    with _CACHE_LOCK:
        _CACHE.clear()
    with _MERGED_LOCK:
        _MERGED.clear()
        _PENDING.clear()
    with _MINES_LOCK:
        _KNOWN.clear()
        _PROBED.clear()


def _count(mine: str, xml: str):
    """Total matching rows, or None if the count itself failed (never fatal — a missing
    count only costs the caller the 'showing N of M' line)."""
    def compute():
        try:
            url = _url(mine, xml, "count")
            _validate_url(url)
            text = _get(url, accept="text/plain").strip()
        except Exception:  # noqa: BLE001
            return None, False
        return (int(text), True) if text.isdigit() else (None, False)

    return _cached(("count", mine, xml), compute)


def _run(mine: str, xml: str, size: int, start: int = 0):
    """Execute a PathQuery. Returns (rows, columns, error_text).

    The whole point: InterMine reports failure inside a 200 body, so `wasSuccessful` is
    checked before `results` is trusted. `start` skips that many rows, for paging."""
    return _cached(("run", mine, xml, size, start),
                   lambda: _run_uncached(mine, xml, size, start))


def _run_uncached(mine: str, xml: str, size: int, start: int = 0):
    """One PathQuery round trip. Returns ((rows, columns, error), cacheable) — an error is
    never cacheable, so a retry after an outage really retries."""
    result = _fetch(mine, xml, size, start)
    return result, result[2] is None


def _fetch(mine: str, xml: str, size: int, start: int = 0):
    try:
        url = _url(mine, xml, "json", size, start)
        _validate_url(url)
        doc = _get(url, accept="application/json")
    except Exception as e:  # noqa: BLE001
        return None, None, f"error: {mine} request failed: {type(e).__name__}: {e}"
    if not isinstance(doc, dict):
        return None, None, f"error: {mine} returned an unexpected (non-JSON) response."
    if not doc.get("wasSuccessful", False):
        detail = str(doc.get("error") or "no reason given").strip()
        hint = ("  The mine's query service is failing, not your query: retry later."
                if "Service failed" in detail else "")
        return None, None, f"error: {mine} rejected the query: {detail}{hint}"
    return doc.get("results", []), doc.get("columnHeaders", []), None


def _columns(headers):
    """Shorten InterMine's "Gene > Chromosome > Identifier" headers to their last segment,
    but keep enough path to stay unambiguous: a QTL view selecting both `QTL.name` and
    `QTL.linkageGroup.name` would otherwise print two columns called "Name"."""
    short = [h.split(" > ")[-1] for h in headers]
    out = []
    for header, name in zip(headers, short):
        if short.count(name) > 1:
            parts = header.split(" > ")
            name = " ".join(parts[-2:]) if len(parts) > 1 else name
        out.append(name)
    return out


def _gene_constraints(args, root="Gene"):
    """LOOKUP on the gene, plus optional assembly/annotation narrowing."""
    gene = (args.get("gene") or "").strip()
    cons = [(root, "LOOKUP", gene)]
    if (args.get("assembly") or "").strip():
        cons.append(("Gene.assemblyVersion", "=", args["assembly"].strip()))
    if (args.get("annotation") or "").strip():
        cons.append(("Gene.annotationVersion", "=", args["annotation"].strip()))
    return cons


def _render(title, mine, gene, rows, cols, total, size, note="", capped=False, offset=0,
            pageable=False, size_max=500, facts=None, more=None):
    """Rows as a table. Rows past ROW_BUDGET are dropped whole and counted, and a
    `pageable` tool's reply names the offset that continues the list. `facts` learns how
    many were shown, so a structured result is the same page. `more` says whether rows
    follow these where `total` cannot: the first of a longer, uncounted list."""
    if not rows:
        return (f"{title}: no matches for {gene!r} in {mine}. The query was valid and "
                "returned zero rows — check the identifier, or widen 'assembly'/"
                "'annotation'.")
    head = f"{title} — {gene} [mine: {mine}]"
    header = "  " + " | ".join(cols)
    body, used = [], len(head) + len(header) + len(note) + 300
    for r in rows:
        line = "  " + " | ".join("" if v is None else str(v) for v in r)
        if body and used + len(line) + 1 > ROW_BUDGET:
            break
        body.append(line)
        used += len(line) + 1
    cut = len(body) < len(rows)
    if facts is not None:
        facts.shown = len(body)
    shown = count_phrase(len(body), total, "row(s)", start=offset,
                         capped=(capped or cut) and more is None)
    if more is not None and total is None and not offset:
        shown = f"showing the first {shown}"
    end = offset + len(body)
    if (cut or more) if more is not None else (
            end < total if total is not None else capped or cut):
        if pageable:
            shown += f" — continue with offset={end}"
            if not cut and size < size_max:
                shown += f" (or raise 'max_results', up to {size_max})"
        elif cut:
            shown += (f" — the reply's size limit stopped the list at {len(body)} of the "
                      f"{len(rows)} rows fetched; narrow the query to see the rest")
        else:
            shown += (f" — capped at {size}; raise 'max_results' (up to {size_max}) to see "
                      "more")
    lines = [head, shown + (f"  {note}" if note else ""), header] + body
    return _cap("\n".join(lines))


def _assembly_note(rows, idx):
    """Warn when one bare gene name resolved to several assemblies — those are different
    loci, and silently mixing them is a correctness bug in the caller's analysis."""
    seen = {r[idx] for r in rows if len(r) > idx and r[idx]}
    if len(seen) > 1:
        return (f"NOTE: matched {len(seen)} assemblies ({', '.join(sorted(map(str, seen)))})"
                " — pass 'assembly' to pick one.")
    return ""


# --- which mines exist -----------------------------------------------------------------
# Every LIS mine is named "<genus>mine" in lower case, so a taxon routes to its mine
# without a lookup table. The guess is right for every genus that HAS a mine — but the
# store holds ~48 species that have none, and for those the guess used to produce a doomed
# request whose 404 reads like an outage ("viciamine request failed: HTTP Error 404"). The
# model cannot tell "this species has no mine" from "the mine is down", so it retries or
# concludes the data does not exist. The catalog knows which mines are published, so an
# unpublished one is refused before any request is made.
_MINE_URL = re.compile(r"^https?://[^/]+/([A-Za-z0-9_-]+mine)(?:/|$)", re.IGNORECASE)

# The catalog's per-taxon `resources` are curated for the web site and list 8 of the 10
# live genus mines -- cajanusmine and lensmine answer /service/version but appear nowhere
# in it. Trusting the catalog alone would therefore refuse two real mines (pigeonpea and
# lentil: genes, proteins and gene families, though no QTLs), so a name the catalog does
# not know is PROBED once
# before being refused rather than being carried in a hardcoded list. A list would drift
# silently in the refusing direction every time LIS adds a mine; a probe self-corrects,
# and only ever runs on the miss path.
_KNOWN: dict = {}
_PROBED: dict = {}
_MINES_LOCK = threading.Lock()


def _known_mines():
    """The set of mine names known to exist, or None when no catalog is loaded.

    None is not an empty set: it means we cannot know, and callers must fall back to the
    genus guess rather than refuse everything."""
    ctl = tools_catalog.controller()
    with _MINES_LOCK:
        if ("mines", _epoch()) in _KNOWN:
            return _KNOWN["mines", _epoch()]
    mines = None
    if ctl is not None:
        # Some `resources` entries are split across several dicts (Aeschynomene's name,
        # URL and description each sit in their own), so scan for URLs, not for names.
        found = set()
        for meta in (ctl.document.get("taxa") or {}).values():
            resources = meta.get("resources") if isinstance(meta, dict) else None
            for resource in resources or []:
                url = resource.get("URL") if isinstance(resource, dict) else None
                match = _MINE_URL.match(str(url or ""))
                if match:
                    found.add(match.group(1).lower())
        # MINE is the configured default (the pan-legume mine); it is a mine of no genus,
        # so no taxon lists it and it must be added by hand.
        mines = found | {MINE.lower()}
    with _MINES_LOCK:
        _KNOWN["mines", _epoch()] = mines
    return mines


def _mine_for_taxon(taxon: str) -> str:
    """'<genus>mine' for a taxon.

    The genus comes from the catalog's resolver, so a common name ('soybean') or
    abbreviation ('glyma') routes to glycinemine rather than to a nonexistent
    'soybeanmine'. An ambiguous name whose candidates share a genus ('wild peanut': two
    Arachis species) routes to that genus. Otherwise the first word is used: the catalog
    is incomplete, and _resolve_mine probes a guessed mine before refusing it."""
    match = tools_catalog.resolve_taxon(taxon)
    genus = match.genus
    if not genus and match.candidates:
        genera = {c.split()[0] for c in match.candidates}
        genus = genera.pop() if len(genera) == 1 else ""
    genus = genus or ((taxon or "").replace("_", " ").split() or [""])[0]
    return genus.lower() + "mine"


def _mine_exists(mine: str) -> bool:
    """Does this mine answer? Asked only when the catalog has not heard of it.

    One cheap /service/version call. A mine that answers, or that the server says does not
    exist, is remembered for the process; a probe that merely failed is asked again, or an
    outage would leave a real mine refused until restart. This is what keeps the
    catalog's incompleteness from hardening into a wrong refusal: the catalog is the
    fast path, the probe is the correction.
    """
    with _MINES_LOCK:
        if mine in _PROBED:
            return _PROBED[mine]
    try:
        url = f"{_service(mine)}/version"
        _validate_url(url)
        _get(url, accept="text/plain")
        alive = True
    except Exception as e:  # noqa: BLE001 - a 404 (or anything else) means "not usable"
        alive = False
        if getattr(e, "code", None) != 404 and "404" not in str(e):
            return False
    with _MINES_LOCK:
        _PROBED[mine] = alive
    return alive


def _no_mine(taxon: str, mine: str) -> str:
    """The honest answer for a species with no mine — no request, no ambiguous 404."""
    return (f"{taxon} has no InterMine ({mine} is not a published LIS mine, so this is "
            "not an outage and retrying will not help). QTL/GWAS/marker/gene data for it, "
            f"if any, is in the LIS Data Store — try lis_find(taxon={taxon!r}, type='qtl') "
            "(also 'gwas', 'markers', 'maps', 'annotations'), then lis_files for the "
            "files themselves.")


_CLASS_NOUN = {"QTL": "QTL", "GWASResult": "GWAS", "GeneticMarker": "marker"}


def _mine_lacks(taxon: str, mine: str, root: str) -> str:
    """The honest answer for a genus whose mine exists but holds no `root` records:
    neither 'no mine' (there is one) nor an outage."""
    noun = _CLASS_NOUN.get(root, root)
    kind = {"QTL": "qtl", "GWASResult": "gwas", "GeneticMarker": "markers"}.get(root, "")
    return (f"{mine} holds no {noun} data (its data model has no {root} class), so this "
            "is not an outage and retrying will not help. Data for "
            f"{taxon}, if any, is in the LIS Data Store — try lis_find(taxon={taxon!r}"
            + (f", type={kind!r}" if kind else "") + "), then lis_files for the files "
            "themselves.")


def _resolve_mine(args):
    """Pick one mine for `taxon`/`genus`: the genus's own mine, or MINE with no taxon.
    Used by verify_ids (tools_verify._genus_mine); the mine tools route through `_plan`,
    which asks legumemine and the genus mine together."""
    taxon = (args.get("taxon") or args.get("genus") or "").strip()
    if taxon:
        match = tools_catalog.resolve_taxon(taxon)
        if len({c.split()[0] for c in match.candidates}) > 1:
            return None, match.problem()          # ambiguous across genera: ask, don't guess
        mine = _mine_for_taxon(taxon)
        known = _known_mines()
        if known is not None and mine not in known and not _mine_exists(mine):
            if not (match.genus or match.candidates):
                # The name did not resolve, and no mine answers to its first word: the
                # problem is the NAME, so say that rather than "X has no InterMine".
                return None, match.problem()
            return None, _no_mine(taxon, mine)
        return mine, None
    return MINE, None


def _gene_presence(mine, args):
    """Does the gene exist in this mine at all, ignoring what the tool joins it to?

    An InterMine view is an inner join, so "gene has no GO terms" and "no such gene"
    both come back as zero rows. This separate LOOKUP tells them apart.
    Returns (primary_identifiers, error_text)."""
    xml = _pathquery(["Gene.primaryIdentifier"], _gene_constraints(args))
    rows, _cols, err = _run(mine, xml, 20)
    if err:
        return None, err
    return sorted({str(r[0]) for r in rows or [] if r and r[0]}), None


def _render_empty(title, mine, args, subject, what, facts=None):
    """Zero rows for a gene-rooted query, explained."""
    narrowing = ", ".join(f"{k}={args[k]!r}" for k in ("assembly", "annotation")
                          if (args.get(k) or "").strip())
    scope = f" (with {narrowing})" if narrowing else ""
    ids, err = _gene_presence(mine, args)
    if facts is not None:
        facts.absent[mine] = (ids, err)
    if err:
        return (f"{title}: zero rows for {subject!r} in {mine}{scope}, and checking whether "
                f"the gene exists failed ({err}). Treat the answer as unknown, not as absence.")
    if not ids:
        return (f"{title}: no gene matching {subject!r} in {mine}{scope} (InterMine LOOKUP "
                "over identifier fields). The ID may be misspelled, from an assembly this "
                "mine does not load, or from a species it does not cover.")
    shown = ", ".join(ids[:5]) + (f" (+{len(ids) - 5} more)" if len(ids) > 5 else "")
    return (f"{title}: {subject!r} exists in {mine}{scope} ({shown}) but has no {what} "
            "there. This is an empty result for this gene, not a failed lookup.")


def _explain_empty(args, what, facts=None):
    """on_empty hook for gene-rooted tools: tell 'no such gene' from 'no rows of this kind'."""
    return lambda mine, subject: _render_empty(_TITLES.get(what, what), mine, args, subject,
                                               what, facts)


_TITLES = {"protein records": "Proteins", "gene family assignments": "Gene families",
           "ontology annotations": "Ontology annotations",
           "expression values": "Expression values"}


# --- every mine that covers the subject ---------------------------------------------------
# A genus with its own mine is covered twice, by legumemine and by that mine, and neither
# holds everything the other does. Agents asked about one species queried legumemine alone,
# however plainly the genus mines were described, so the tools query both themselves: the
# full result from each, merged, every row marked with the mine(s) that hold it.
FETCH_CHUNK = int(os.environ.get("LIS_MCP_MINE_FETCH_CHUNK", "10000"))
# A safety limit, not a page size: the whole result is fetched up to here, and a reply
# that reaches it says so. 300,000 rows covers the largest gene query seen (266,913).
FETCH_MAX = int(os.environ.get("LIS_MCP_MINE_FETCH_MAX", "300000"))
FETCH_WORKERS = int(os.environ.get("LIS_MCP_MINE_FETCH_WORKERS", "6"))
PAGE_MAX = 500
# Rows kept across cached merged results, so paging a large result does not refetch it.
MERGED_CACHE_ROWS = int(os.environ.get("LIS_MCP_MINE_CACHE_ROWS", "500000"))
# Seconds a call waits for a fetch before replying that it is still running. A mine
# computing a large result it has not seen before can take a minute or more, longer than
# some clients wait for a tool; the fetch carries on, and the same call collects it.
TIME_BUDGET = float(os.environ.get("LIS_MCP_MINE_TIME_BUDGET", "45"))

_QUALIFIED = lis_ids.QUALIFIED_GENE
# Where each query root reaches an organism, for filtering by taxon. A root not listed
# (QTL, GWASResult, GeneticMarker) lives in genus mines only and is not filtered.
_ORGANISM_PATH = {"Gene": "Gene.organism", "GeneFunction": "GeneFunction.gene.organism",
                  "GeneFamily": "GeneFamily.genes.organism",
                  "ExpressionValue": "ExpressionValue.feature.organism"}


def _genus_of(name: str, exact: bool = False) -> str:
    """The genus a taxon name, abbreviation or gene-name prefix resolves to, or "".
    `exact` refuses an ambiguous match; suggestions are never used."""
    if tools_catalog.controller() is None or not name:
        return ""
    match = tools_catalog.resolve_taxon(name)
    if match.ok or (match.genus and not exact and not match.candidates):
        return match.genus
    if not exact and match.candidates:
        genera = {c.split()[0] for c in match.candidates}
        return genera.pop() if len(genera) == 1 else ""
    return ""


def _gene_genus(gene: str) -> str:
    """The genus a gene ID names: the abbreviation of a qualified ID, else a bare name's
    prefix when it is the species abbreviation (Glyma., Arahy.). "" otherwise."""
    gene = (gene or "").strip()
    match = _QUALIFIED.match(gene)
    prefix = match.group("abbrev") if match else gene.split(".", 1)[0] if "." in gene else ""
    return _genus_of(prefix, exact=True) if prefix else ""


def _has_class(mine: str, cls: str):
    """Does this mine's data model have class `cls`? True, False, or None when the model
    could not be read. Mines differ: legumemine has no QTL, GWASResult or GeneticMarker
    class, and only legumemine and glycinemine have GeneFunction."""
    def compute():
        try:
            url = f"{_service(mine)}/model?format=json"
            _validate_url(url)
            doc = _get(url, accept="application/json")
            classes = set(((doc or {}).get("model") or {}).get("classes") or {})
        except Exception:  # noqa: BLE001 - an unreadable model means "do not add this mine"
            return None, False
        return (classes or None), bool(classes)
    classes = _cached(("model", mine), compute)
    return None if classes is None else cls in classes


def _other_spellings(gene: str) -> list:
    """The same gene ID as another LIS mine may spell it: with the name's first token
    dropped (ArachisMine's ...ann1.GHMM2H for ...ann1.Arahy.GHMM2H), or added back from the
    species abbreviation. Only for fully qualified IDs, where the abbreviation is known."""
    match = _QUALIFIED.match(gene)
    if not match:
        return []
    head = f"{match.group('abbrev')}.{match.group('stem')}."
    name, token = match.group("name"), match.group("abbrev").capitalize()
    if name.startswith(token + "."):
        return [head + name[len(token) + 1:]]
    return [head + f"{token}.{name}"]


def _latin(taxon: str):
    """(genus, species) for a Latin genus or binomial ('Cajanus cajan'), else None."""
    bits = taxon.replace("_", " ").split()
    if not bits or not bits[0][:1].isupper() or not bits[0][1:].islower() or len(bits) > 2:
        return None
    return bits[0], (bits[1].lower() if len(bits) > 1 else "")


def _taxon_scope(taxon: str):
    """(genus, species, label, error, unresolved) for a taxon argument.

    A name the catalog resolves is used as resolved. A Latin genus or binomial it does
    not know is used as written, with `unresolved` holding the catalog's explanation: the
    catalog is incomplete, and a genus mine it does not list can still hold the taxon
    (the caller probes for it, and reports `unresolved` if nothing answers). Anything
    else, a common name above all, is never guessed at."""
    taxon = (taxon or "").strip()
    if not taxon:
        return "", "", "", None, ""
    unresolved = ""
    if tools_catalog.controller() is not None:
        match = tools_catalog.resolve_taxon(taxon)
        if match.ok:
            species = "" if match.species == "GENUS" else match.species
            return match.genus, species, f"{match.genus} {species}".strip(), None, ""
        if match.candidates:
            return "", "", "", f"error: taxon: {match.problem()}", ""
        unresolved = match.problem()
    latin = _latin(taxon)
    if latin is None:
        return "", "", "", ("error: taxon: " + (unresolved or
                            "no LIS catalog is loaded, so only a Latin genus or binomial "
                            "is accepted (e.g. 'Cicer arietinum').")), ""
    genus, species = latin
    return genus, species, f"{genus} {species}".strip(), None, unresolved


def _genus_mine(genus: str, root: str, trust_guess: bool = False) -> str:
    """The genus's own mine when it exists and its data model holds `root`, else "".

    Existence comes from the catalog, or a probe for a mine it does not list. With no
    catalog loaded nothing can be checked: `trust_guess` then takes '<genus>mine' on
    faith, which a tool whose data lives only in genus mines must, and a tool that has
    legumemine to answer need not."""
    if not genus or not genus[:1].isupper() or genus.isupper():
        return ""
    mine = genus.lower() + "mine"
    known = _known_mines()
    if known is None:
        return mine if trust_guess else ""
    if mine not in known and not _mine_exists(mine):
        return ""
    return mine if root == "Gene" or _has_class(mine, root) is not False else ""


def _plan(args, root, require_taxon=False, genus_hint=""):
    """Which mines answer, and the taxon filter. Returns (mines, filter_constraints,
    scope_label, error).

    legumemine answers whenever its data model has the root class, and so does the subject
    genus's own mine: the genus of 'taxon', else of the gene ID (or `genus_hint`). There is
    no way to ask one mine alone: narrowing to legumemine dropped the genus mine that holds
    the synonyms and symbols, and an agent read the miss as complete. 'taxon' also filters rows to that
    species or genus, in every mine."""
    genus, species, label, err, unresolved = _taxon_scope(
        args.get("taxon") or args.get("genus") or "")
    if err:
        return [], [], "", err
    path = _ORGANISM_PATH.get(root)
    cons = []
    if genus and path:
        cons.append((f"{path}.genus", "=", genus))
        if species:
            cons.append((f"{path}.species", "=", species))
    if require_taxon and not genus:
        return [], [], "", ("error: missing 'taxon' — QTL/GWAS/marker data lives only in the "
                            "per-species mines (legumemine has none of it), so name the "
                            "species, e.g. taxon='Glycine max' or taxon='Phaseolus vulgaris'.")
    subject = genus or genus_hint or _gene_genus(args.get("gene") or "")
    mines = []
    if root == "Gene" or _has_class(MINE, root) is not False:
        mines.append(MINE)
    other = _genus_mine(subject, root, trust_guess=require_taxon)
    if other and other not in mines:
        mines.append(other)
    if unresolved and not other:
        # A name the catalog does not know, and no mine answers to its genus: the
        # problem is the name, so say that rather than "X has no InterMine".
        return [], [], "", f"error: taxon: {unresolved}"
    if not mines:
        taxon = (args.get("taxon") or "").strip()
        if taxon and require_taxon:
            own = genus.lower() + "mine"
            known = _known_mines()
            if known is not None and (own in known or _mine_exists(own)):
                return [], [], "", _mine_lacks(taxon, own, root)
            return [], [], "", _no_mine(taxon, own)
        return [], [], "", (f"error: no LIS mine holds {root} data"
                            + (f" for {label}" if label else "") + ".")
    return mines, cons, label, None


def _full_sort(view, sort):
    """The tool's sort, then every view column: a complete order, so the chunks of a
    large result neither repeat nor skip a row."""
    named = set((sort or "").split()[0::2])
    return " ".join(([sort] if sort else []) + [f"{p} asc" for p in view if p not in named])


class _Fetched:
    """One mine's whole answer to one query."""
    def __init__(self, mine):
        self.mine, self.rows, self.cols = mine, [], []
        self.total = None          # rows the mine has for the query; None if not counted
        self.error = ""            # the mine could not answer at all
        self.incomplete = ""       # some rows could not be fetched (kept rows are valid)
        self.limited = False       # ... because of the fetch limit: a retry gives the same
        self.respelled = ""        # the gene ID this mine answered under, if not as asked
        self.at = packets.now()    # when it was asked: kept when the answer is cached


class _Facts:
    """What one query over the mines established, for a structured result: filled by
    `_execute` and its hooks, read by the tool's projection."""
    def __init__(self):
        self.mines, self.fetched, self.items, self.view = [], [], [], []
        self.offset = self.shown = 0
        self.pending = False
        self.error = ""            # the query was not answered; `covered` False: no mine
        self.covered = True        # has this data, which retrying will not change
        self.skipped = []          # (mine, reason) for a mine left out on purpose
        self.absent = {}           # mine -> (gene IDs it has, error), when it had no rows
        self.suggested = {}        # mine -> (trait names, error)
        self.positions = ({}, "")  # {marker: contigs}, and why some could not be read
        self.ranked = None         # a broad keyword search: the _Ranked page's place

    def page(self):
        """[({view path: value}, mines that hold the row)] of the rows shown. A column a
        mine left off is None."""
        return [(dict(zip_longest(self.view, row[:len(self.view)])), held)
                for row, held in self.items[self.offset:self.offset + self.shown]]

    def paging(self) -> dict:
        """The page's place in the merged result. Rows a mine could not give, or past the
        fetch limit, are missing from it, so its length is then no total."""
        if self.ranked:
            return self.ranked.paging(self)
        short = [f for f in self.fetched if f.error or f.incomplete]
        place = {"total": None if short else len(self.items), "offset": self.offset,
                 "end": None, "pageable": True}
        if short:
            place["end"] = ("more" if self.offset + self.shown < len(self.items) else
                            "capped" if any(f.limited for f in short)
                            else "unknown")
        return place

    def sources(self, rec) -> dict:
        """Declare each mine asked. {mine: reference}, in the order asked."""
        refs = {}
        for f in self.fetched:
            refs[f.mine] = records.mine(rec, f.mine, f.error, retrieved_at=f.at)
            if f.incomplete and not f.error:
                rec.partial = True
                rec.note("source.incomplete", f"{f.mine}: {f.incomplete}.",
                         source=refs[f.mine], retryable=not f.limited)
        if self.pending:
            for mine in self.mines:
                refs[mine] = rec.source(records.MINES, mine, state="pending")
        for mine, reason in self.skipped:
            refs[mine] = rec.source(records.MINES, mine, state="not_checked", required=False,
                                    reason=reason)
        return refs

    def refs(self, held, by_mine) -> list:
        """The references of the mines holding a row, the one whose copy was kept first."""
        return [by_mine[f.mine] for f in self.fetched if f.mine in held]

    def unanswered(self, rec, refs) -> bool:
        """Record why there is no result, if there is none."""
        if self.pending:
            rec.pending = True
        elif self.error and not self.covered:
            rec.refuse("coverage.no_mine", self.error)
        return bool(self.pending or self.error or not any(not f.error for f in self.fetched))


def _settled(f) -> bool:
    """Would asking this mine again give the same rows? A result cut at the fetch limit is
    as final as a whole one, and is the costliest to fetch again for its next page."""
    return not f.error and (not f.incomplete or (f.limited and f.total is not None))


def _fetch_all(mine, view, constraints, sort, gene=""):
    """Every row this mine has for the query, in FETCH_CHUNK requests run in parallel
    up to FETCH_MAX. A fully qualified gene ID the mine does not know as written is
    retried in its other spelling."""
    got = _Fetched(mine)
    order = _full_sort(view, sort)
    xml = _pathquery(view, constraints, order)
    rows, cols, err = _fetch(mine, xml, FETCH_CHUNK)
    if err:
        got.error = err
        return got
    if not rows and gene:
        for alt in _other_spellings(gene):
            alt_xml = _pathquery(view, [(p, op, alt if op == "LOOKUP" else v)
                                        for p, op, v in constraints], order)
            alt_rows, alt_cols, alt_err = _fetch(mine, alt_xml, FETCH_CHUNK)
            if alt_err:
                got.error = alt_err
                return got
            if alt_rows:
                rows, cols, xml, got.respelled = alt_rows, alt_cols, alt_xml, alt
                break
    got.rows, got.cols = list(rows), cols
    if len(rows) < FETCH_CHUNK:
        got.total = len(rows)
        return got
    total = _count(mine, xml)
    got.total = total
    if total is None:
        start = FETCH_CHUNK
        while start < FETCH_MAX:
            more, _c, err = _fetch(mine, xml, FETCH_CHUNK, start)
            if err:
                got.incomplete = f"rows from {start:,} on could not be fetched ({err})"
                return got
            got.rows += more
            if len(more) < FETCH_CHUNK:
                return got
            start += FETCH_CHUNK
        got.limited = True
        got.incomplete = (f"stopped at the {FETCH_MAX:,}-row fetch limit "
                          "(LIS_MCP_MINE_FETCH_MAX), and the total could not be counted")
        return got
    limit = min(total, FETCH_MAX)
    starts = list(range(FETCH_CHUNK, limit, FETCH_CHUNK))
    with ThreadPoolExecutor(max_workers=max(1, FETCH_WORKERS)) as pool:
        chunks = list(pool.map(
            lambda s: _fetch(mine, xml, min(FETCH_CHUNK, limit - s), s), starts))
    for start, (more, _c, err) in zip(starts, chunks):
        if err:
            got.incomplete = f"rows from {start:,} on could not be fetched ({err})"
            return got
        got.rows += more
    if total > FETCH_MAX:
        got.limited = True
        got.incomplete = (f"fetched the first {FETCH_MAX:,} of {total:,} rows, the fetch "
                          "limit (LIS_MCP_MINE_FETCH_MAX)")
    return got


def _spelling_tokens(genera) -> set:
    """The capitalized species abbreviations ('Arahy') that start gene names in these
    genera, the token a genus mine may drop."""
    ctl = tools_catalog.controller()
    if ctl is None:
        return set()
    tokens = set()
    for key, meta in (ctl.document.get("taxa") or {}).items():
        if isinstance(meta, dict) and key.split("/")[0] in genera and meta.get("abbrev"):
            tokens.add(str(meta["abbrev"]).capitalize())
    return tokens


def _row_key(tokens, key_cols=None):
    """What identifies a row in every mine: its `key_cols` cells (default: all), without
    the name token a genus mine may drop."""
    strip = (re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, sorted(tokens))) + r")\.")
             if tokens else None)

    def key(row):
        cells = row if key_cols is None else [row[i] for i in key_cols if i < len(row)]
        return tuple(strip.sub("", c) if strip is not None and isinstance(c, str) else c
                     for c in cells)
    return key


def _merge(fetched, tokens, view, sort, key_cols=None):
    """One list from every mine's rows: rows equal once the dropped name token is
    restored count once, marked with every mine that holds them. Returns [(row, mines)]
    in the tool's sort order.

    `key_cols` picks the columns that identify a row (default: all of them). For a
    PathQuery every column is part of the answer, so rows that differ anywhere are two
    findings. A keyword-search hit is one object whatever the mine shows beside it: one
    mine names a gene where the other leaves the name blank."""
    key = _row_key(tokens, key_cols)
    # A row's key carries its occurrence number within its mine, so rows a mine returns
    # twice (two records alike in every column shown) stay two, and match the other
    # mine's first and second copies, rather than collapsing into one.
    merged, order, shared = {}, [], {}
    for got in fetched:
        seen = {}
        for row in got.rows:
            base = key(row)
            seen[base] = seen.get(base, 0) + 1
            k = base + (seen[base],)
            if k in merged:
                held = merged[k][1] | {got.mine}
                merged[k] = (merged[k][0], shared.setdefault(held, held))
            else:
                held = frozenset((got.mine,))
                merged[k] = (row, shared.setdefault(held, held))
                order.append(k)

    def norm(v):
        return (v is None, (0, v) if isinstance(v, (int, float)) else (1, str(v)))
    items = [merged[k] for k in sorted(order, key=lambda k: tuple(norm(v) for v in k))]
    pairs = (sort or "").split()
    for path, direction in reversed(list(zip(pairs[0::2], pairs[1::2]))):
        if path in view:
            i = view.index(path)
            items.sort(key=lambda it, i=i: norm(it[0][i] if i < len(it[0]) else None),
                       reverse=direction.lower() == "desc")
    return items


def _breakdown(items, mines, agree=False) -> list:
    """Rows per annotation, per mine, for a result keyed by fully qualified IDs: the
    complete picture a page of rows cannot give. When the mines `agree` on every row, one
    count per annotation says the same thing."""
    if not items:
        return []
    width = len(items[0][0])
    col = next((i for i in range(width)
                if sum(1 for row, _m in items if isinstance(row[i], str)
                       and _QUALIFIED.match(row[i])) * 2 > len(items)), None)
    if col is None:
        return []
    counts = {}
    for row, held in items:
        match = _QUALIFIED.match(str(row[col])) if isinstance(row[col], str) else None
        stem = f"{match.group('abbrev')}.{match.group('stem')}" if match else "(other)"
        for mine in held:
            counts.setdefault(stem, {}).setdefault(mine, 0)
            counts[stem][mine] += 1
    if len(counts) < 2 and (len(mines) < 2 or agree):
        return []
    stems = sorted(counts, key=lambda s: (-sum(counts[s].values()), s))
    lines = [f"by annotation ({count_phrase(min(len(stems), 30), len(stems), 'annotation(s)')}):"]
    for stem in stems[:30]:
        if agree:
            lines.append(f"  {stem}: {max(counts[stem].values()):,}")
        else:
            lines.append(f"  {stem}: " + ", ".join(f"{m} {counts[stem].get(m, 0):,}"
                                                   for m in mines))
    return lines


_MERGED: "OrderedDict" = OrderedDict()
_MERGED_LOCK = threading.Lock()
_PENDING: dict = {}
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="lis-mcp-mine")


def _store(key, compute):
    """Run a fetch-and-merge and cache what it found, bounded by MERGED_CACHE_ROWS
    rows. A result with any failed or incomplete mine is not cached, so a retry retries;
    it stays with its pending entry for the call that collects it."""
    value, cacheable = compute()
    if cacheable:
        with _MERGED_LOCK:
            _MERGED[key] = (time.monotonic(), value)
            while (len(_MERGED) > 1
                   and sum(len(v[1]) for _at, v in _MERGED.values()) > MERGED_CACHE_ROWS):
                _MERGED.popitem(last=False)
            _PENDING.pop(key, None)
    return value


def _merged_result(key, compute):
    """The merged result for `key`, or None while its fetch is still running.

    A fetch runs in the background and the call waits up to TIME_BUDGET for it. One
    still running is left to finish: the next identical call joins it, or finds it done,
    rather than starting another."""
    key = (_epoch(), key)
    with _MERGED_LOCK:
        if key in _MERGED and _fresh(_MERGED[key][0]):
            _MERGED.move_to_end(key)
            return _MERGED[key][1]
        future = _PENDING.get(key)
        if future is None:
            # A finished fetch whose caller never came back is dropped once there are
            # enough of them, so an abandoned large result does not stay in memory.
            done = [k for k, f in _PENDING.items() if f.done()]
            for stale in done[:max(0, len(done) - 8)]:
                _PENDING.pop(stale, None)
            future = _PENDING[key] = _POOL.submit(_store, key, compute)
    try:
        value = future.result(timeout=TIME_BUDGET)
    except FutureTimeout:
        return None
    except Exception:
        with _MERGED_LOCK:
            _PENDING.pop(key, None)
        raise
    with _MERGED_LOCK:
        if _PENDING.get(key) is future:
            _PENDING.pop(key, None)
    return value


def _execute(args, title, view, constraints, sort=None, assembly_col=1,
             subject_key="gene", subject_hint="a gene ID, bare or <abbrev>.<strain>.gnmN.annN.<name>",
             require_taxon=False, footer=None, on_empty=None, genus_hint="", holds=None,
             sink=None, facts=None, visible=None, **_ignored):
    """Run one PathQuery against every mine that covers its subject (_plan), fetch each
    mine's whole result (_fetch_all), merge them (_merge), and render one page of the
    merged list with each mine's total, the overlap and a per-annotation breakdown.
    'offset' pages through the merged list, which is cached. `facts` collects what a
    structured result needs; view columns past `visible` are for it, not the reply."""
    facts = facts if facts is not None else _Facts()
    subject = (args.get(subject_key) or "").strip()
    if not subject:
        facts.error = f"missing {subject_key!r}"
        return f"error: missing {subject_key!r} — {subject_hint}."
    root = view[0].split(".", 1)[0]
    mines, taxon_cons, scope, err = _plan(args, root, require_taxon, genus_hint)
    if err:
        facts.error, facts.covered = err, err.startswith("error")
        return err
    # `holds(mine)` names why a mine cannot answer this exact query (a family id it does
    # not have), so it is left out and the reply says why, rather than reporting its
    # certain zero as a finding.
    skipped = []
    if holds is not None and len(mines) > 1:
        for mine in list(mines):
            reason = holds(mine)
            if reason and len(mines) > 1:
                mines.remove(mine)
                facts.skipped.append((mine, reason))
                skipped.append(f"{mine} was not queried: {reason}.")
    constraints = list(constraints) + taxon_cons
    if scope and scope not in title:
        title = f"{title} in {scope}"
    gene = subject if subject_key == "gene" else ""

    def compute():
        if len(mines) == 1:
            fetched = [_fetch_all(mines[0], view, constraints, sort, gene)]
        else:
            with ThreadPoolExecutor(max_workers=len(mines)) as pool:
                fetched = list(pool.map(
                    lambda m: _fetch_all(m, view, constraints, sort, gene), mines))
        ok = [f for f in fetched if not f.error]
        genera = {g for g in (_gene_genus(gene), (scope.split() or [""])[0]) if g}
        for f in ok:
            for row in f.rows[:50]:
                for cell in row:
                    if isinstance(cell, str) and _QUALIFIED.match(cell):
                        g = _gene_genus(cell)
                        if g:
                            genera.add(g)
        items = _merge(ok, _spelling_tokens(genera), view, sort)
        return (fetched, items), all(map(_settled, fetched))

    key = ("merged", tuple(mines), _pathquery(view, constraints, sort), gene)
    facts.mines, facts.view = mines, view
    result = _merged_result(key, compute)
    if result is None:
        facts.pending = True
        return (f"{title} — {subject} [mines: {', '.join(mines)}]: STILL FETCHING. This "
                f"result is large and the mines took longer than {TIME_BUDGET:g} s to "
                "return it. The fetch carries on here: make the same call again to get the "
                "result. This is not an empty result and not an error.")
    fetched, items = result
    if sink is not None:          # the merged rows, for a caller that summarizes them
        sink.extend(list(row) for row, _held in items)
    return _reply(args, title, subject, fetched, items, assembly_col=assembly_col,
                  footer=footer, on_empty=on_empty, head_extra=skipped, facts=facts,
                  visible=visible)


def _all_failed(failed):
    return failed[0].error if len(failed) == 1 else (
        "error: every mine failed — " + "; ".join(f"{f.mine}: {f.error}" for f in failed))


def _shortfalls(fetched, subject) -> list:
    """The lines that say which mines failed, answered under another ID or are cut short."""
    ok = [f for f in fetched if not f.error]
    failed = [f for f in fetched if f.error]
    head = []
    if failed:
        head.append("PARTIAL RESULTS — " + "; ".join(f"{f.mine} FAILED ({f.error})"
                                                      for f in failed)
                    + f". The rows below come only from {', '.join(f.mine for f in ok)}; "
                    "anything the failed mine holds is unverified, not absent.")
    for f in ok:
        if f.respelled:
            head.append(f"{f.mine} spells {subject} as {f.respelled}; its rows are for that "
                        "ID.")
        if f.incomplete:
            head.append(f"INCOMPLETE — {f.mine}: {f.incomplete}.")
    return head


def _reply(args, title, subject, fetched, items, assembly_col=None, footer=None,
           on_empty=None, head_extra=(), tail_extra=(), facts=None, visible=None):
    """One page of a merged result: which mines answered, each one's total and the
    overlap, the rows with the mine(s) that hold each, and the breakdown and footers
    computed over the whole result. 'offset' and 'max_results' choose the page."""
    facts = facts if facts is not None else _Facts()
    facts.fetched, facts.items = fetched, items
    if visible:
        items = [(row[:visible], held) for row, held in items]
    ok = [f for f in fetched if not f.error]
    failed = [f for f in fetched if f.error]
    if not ok:
        return _all_failed(failed)
    labels = [f.mine for f in ok]
    multi = len(fetched) > 1

    head = _shortfalls(fetched, subject)
    # Mines that agree on every row are said to agree, in one line, with no per-row 'in'
    # column; the detail is kept for results where they differ, which is the signal.
    agree = (len(ok) > 1 and bool(items)
             and all(len(held) == len(ok) for _r, held in items)
             and all(f.total in (None, len(f.rows)) for f in ok))
    if agree:
        head.append(f"sources — {_join_mines(labels)} agree on all {len(items):,} row(s).")
    elif multi or failed:
        per = [f"{f.mine} {count_phrase(len(f.rows), f.total, 'row(s)')}" for f in ok]
        line = "sources — " + "; ".join(per)
        if len(ok) > 1:
            both = sum(1 for _r, held in items if len(held) == len(ok))
            only = [(f.mine, sum(1 for _r, held in items if held == {f.mine})) for f in ok]
            line += (f". Merged: {len(items):,} distinct row(s): {both:,} in both"
                     + "".join(f", {n:,} {m} only" for m, n in only))
            line += ". The mines differ: name the mine with any count."
        head.append(line)
    head += list(head_extra)

    if not items:
        if on_empty is not None:
            out = "\n".join(on_empty(f.mine, subject) for f in ok)
        else:
            out = (f"{title} — {subject} [{'mines' if multi else 'mine'}: "
                   f"{', '.join(labels)}]: no matches. The query was valid and returned zero "
                   "rows.")
        return _cap("\n".join(head + [out] + list(tail_extra)))

    offset = facts.offset = max(0, int(args.get("offset") or 0))
    size = max(1, min(int(args.get("max_results") or PAGE_MAX), PAGE_MAX))
    if offset >= len(items):
        return (f"{title} — {subject} [mines: {', '.join(labels)}]: no rows at "
                f"offset={offset}; the merged result has {len(items):,} row(s).")
    # Named among the columns shown: one read only for a structured result must not make
    # another's heading ambiguous.
    cols = _columns(next((f.cols for f in ok if f.cols), [])[:visible])
    rows = [list(row) for row, _held in items]
    if len(ok) > 1 and not agree:
        cols.append("in")
        page = [list(row) + ["both" if len(held) == len(ok) else ", ".join(sorted(held))]
                for row, held in items[offset:offset + size]]
    else:
        page = [list(row) for row, _held in items[offset:offset + size]]
    note = _assembly_note(rows, assembly_col) if assembly_col is not None else ""
    mine_label = ", ".join(labels)
    out = _render(title, mine_label, subject, page, cols, len(items), size, note,
                  capped=False, offset=offset, pageable=True, size_max=PAGE_MAX, facts=facts)
    if multi:
        out = out.replace(f"[mine: {mine_label}]", f"[mines: {mine_label}]", 1)
    first, _sep, rest = out.partition("\n")
    out = "\n".join([first] + head + [rest])
    extras = (_breakdown(items, labels, agree=agree)
              if (multi or len(items) > len(page)) else [])
    if footer:
        text = footer(rows)
        if text:
            extras.append(text)
    extras += list(tail_extra)
    if extras:
        out = _cap(out + "\n\n" + "\n".join(extras))
    return out


# --- mine_gene: one view per `about` -------------------------------------------------
# Each view ends with the gene's full ID, which only the structured record shows: the reply's
# columns are the ones before it (`visible`).
def _gene_proteins(args, facts=None) -> str:
    return _execute(
        args, "Proteins",
        ["Gene.name", "Gene.assemblyVersion", "Gene.annotationVersion",
         "Gene.proteins.primaryIdentifier", "Gene.proteins.length",
         "Gene.proteins.molecularWeight", "Gene.primaryIdentifier"],
        _gene_constraints(args), on_empty=_explain_empty(args, "protein records", facts),
        facts=facts, visible=6)


def _gene_families(args, facts=None) -> str:
    return _execute(
        args, "Gene families",
        ["Gene.name", "Gene.assemblyVersion",
         "Gene.geneFamilyAssignments.geneFamily.primaryIdentifier",
         "Gene.geneFamilyAssignments.geneFamily.size",
         "Gene.geneFamilyAssignments.geneFamily.description", "Gene.primaryIdentifier"],
        _gene_constraints(args),
        on_empty=_explain_empty(args, "gene family assignments", facts),
        facts=facts, visible=5)


def _gene_ontology(args, facts=None) -> str:
    return _execute(
        args, "Ontology annotations",
        ["Gene.name", "Gene.assemblyVersion",
         "Gene.ontologyAnnotations.ontologyTerm.identifier",
         "Gene.ontologyAnnotations.ontologyTerm.name",
         "Gene.ontologyAnnotations.ontologyTerm.ontology.name", "Gene.primaryIdentifier"],
        _gene_constraints(args), on_empty=_explain_empty(args, "ontology annotations", facts),
        facts=facts, visible=5)


# Column positions in the expression view below; fixed by that view.
_EXPR_SOURCE, _EXPR_UNIT = 3, 4


def _expression_footer(rows) -> str:
    """Name the studies (and their units) the rows came from. Values are only comparable
    within one study: studies differ in unit (TPM, FPKM, ...) and normalisation."""
    studies = {}
    for r in rows:
        if len(r) > _EXPR_UNIT:
            key = (str(r[_EXPR_SOURCE]), str(r[_EXPR_UNIT] or "unit not stated"))
            studies[key] = studies.get(key, 0) + 1
    if len(studies) <= 1:
        return ""
    units = sorted({u for _s, u in studies})
    lines = [f"NOTE: these rows mix {len(studies)} studies"
             + (f" in different units ({', '.join(units)})" if len(units) > 1 else "")
             + ". Rank and compare values within one study only; pass 'source' to see "
               "one study's samples."]
    lines += [f"  {s} [{u}]: {n} row(s)" for (s, u), n in sorted(studies.items())]
    return "\n".join(lines)


def _gene_expression(args, facts=None) -> str:
    """Rooted at ExpressionValue: Gene has no expression collection, so the gene is
    reached through ExpressionValue.feature. Sorted high-to-low because one gene can carry
    hundreds of values and the top-expressing samples are the informative ones. The
    feature's primaryIdentifier (which names the assembly and annotation) and the study's
    unit are both in the view, because a bare gene name can match several assemblies and
    studies report in different units."""
    constraints = [("ExpressionValue.feature", "LOOKUP", (args.get("gene") or "").strip())]
    # The feature's primaryIdentifier names its assembly and annotation
    # (<abbrev>.<strain>.gnmN.annN.<name>), so one copy of a bare name is picked by those
    # tokens, as the other aspects pick it by Gene.assemblyVersion.
    for key in ("assembly", "annotation"):
        token = (args.get(key) or "").strip().strip(".")
        if token:
            constraints.append(("ExpressionValue.feature.primaryIdentifier", "CONTAINS",
                                f".{token}."))
    if (args.get("source") or "").strip():
        constraints.append(("ExpressionValue.sample.source.primaryIdentifier", "=",
                            args["source"].strip()))
    return _execute(
        args, "Expression values",
        ["ExpressionValue.feature.primaryIdentifier",
         "ExpressionValue.sample.primaryIdentifier",
         "ExpressionValue.sample.description",
         "ExpressionValue.sample.source.primaryIdentifier",
         "ExpressionValue.sample.source.unit", "ExpressionValue.value"],
        constraints, sort="ExpressionValue.value desc", assembly_col=None,
        footer=_expression_footer,
        on_empty=_explain_empty(args, "expression values", facts), facts=facts)


def _pangene_footer(rows) -> str:
    sets = sorted({str(r[2]) for r in rows if len(r) > 2 and r[2]})
    return (f"{count_phrase(len(sets), None, 'pangene set(s)')}: "
            + ", ".join(sets[:5]) + ("…" if len(sets) > 5 else "")
            + ". A pangene set holds one locus's genes across the annotations a genus's "
            "pangenes were built from: the same gene in other accessions and annotation "
            "versions, for moving an ID between them (a selector's translate_to does this "
            "for one target annotation). It is not a gene family: paralogs at other loci "
            "sit in other sets, and homologs across legumes are about='families'.")


def _gene_pangenes(args, facts=None) -> str:
    return _execute(
        args, "Pangene sets",
        ["Gene.name", "Gene.assemblyVersion", "Gene.panGeneSets.primaryIdentifier",
         "Gene.panGeneSets.genes.primaryIdentifier", "Gene.primaryIdentifier"],
        _gene_constraints(args), footer=_pangene_footer,
        on_empty=_explain_empty(args, "pangene sets", facts), facts=facts, visible=4)


_GENE_ASPECTS = {"families": _gene_families, "ontology": _gene_ontology,
                 "proteins": _gene_proteins, "expression": _gene_expression,
                 "pangenes": _gene_pangenes}


def _mine_gene(args) -> str:
    """One gene's records of one kind (`about`), from every mine that covers it: five
    views over the same lookup, so one tool, with the shared notes said once."""
    about = (args.get("about") or "").strip().lower()
    handler = _GENE_ASPECTS.get(about)
    if handler is None:
        return ("error: 'about' must be one of " + ", ".join(_GENE_ASPECTS)
                + f" (got {args.get('about')!r}).")
    if about != "expression" and (args.get("source") or "").strip():
        return "error: 'source' (one expression study) applies only to about='expression'."
    facts = _Facts()
    out = handler(args, facts)
    _project_gene_records(args, about, facts)
    return out


def _family_set(family):
    """('Legume.fam3', 'fam3') for 'Legume.fam3.00001': the set a family ID is of, and
    that set's version."""
    namespace = family.rsplit(".", 1)[0] if "." in family else family
    version = re.search(r"(fam\d+|v\d+(?:[._]\d+)*)$", namespace, re.IGNORECASE)
    return namespace, version.group(1) if version else None


def _resolve_gene(rec, facts, refs, gene, genes_of, ordinal=0):
    """What each mine's LOOKUP made of the gene name: one attempt per mine. `genes_of`
    gives a row's gene ID. A bare name selects its copy on every assembly that has one."""
    tried, found, unread = [], [], False
    for f in facts.fetched:
        if f.error:
            tried.append(attempt("id", "failed", refs[f.mine]))
            unread = True
            continue
        ids, err = (list(dict.fromkeys(filter(None, (genes_of(dict(zip(facts.view, row)))
                                                     for row, held in facts.items
                                                     if f.mine in held)))), "")
        if not ids and f.mine in facts.absent:
            ids, err = facts.absent[f.mine]
        tried.append(attempt("alias" if f.respelled else "id",
                             "failed" if err else "hit" if ids else "miss", refs[f.mine],
                             ids or (), f"this mine spells it {f.respelled}" if f.respelled
                             else ""))
        unread, found = unread or bool(err), found + list(ids or ())
    rec.resolve(ordinal, gene, tried, found,
                None if found else "unavailable" if unread else "missing")
    if any(err for _ids, err in facts.absent.values()):
        rec.partial = True
        rec.note("gene.presence_unchecked", "no rows, and whether the gene exists in the mine "
                 "could not be checked: unknown, not absent.", retryable=True)
    assemblies = {records.gene_named(g)["assembly"] for g in found} - {None}
    if len(assemblies) > 1 and not _QUALIFIED.match(gene):
        rec.note("gene.several_assemblies", f"the name matches genes on {len(assemblies)} "
                 "assemblies, which are different loci records; 'assembly' picks one.", "info")


@projection
def _project_gene_records(rec, args, about, facts):
    """mine_gene: one record per row, by the kind of `about`."""
    rec.query(about, gene=args.get("gene"), about=about, taxon=args.get("taxon"),
              assembly=args.get("assembly"), annotation=args.get("annotation"),
              source=args.get("source"),
              sort="value_desc" if about == "expression" else "mine_columns")
    refs = facts.sources(rec)
    if facts.unanswered(rec, refs):
        return
    root = "ExpressionValue.feature." if about == "expression" else "Gene."

    def gene_id(cells):
        return cells.get(root + "primaryIdentifier") or cells.get("Gene.name")

    _resolve_gene(rec, facts, refs, args["gene"].strip(), gene_id)
    for cells, held in facts.page():
        who = records.gene_named(packets.text(gene_id(cells)))
        src = facts.refs(held, refs)

        def cell(path, cells=cells):
            return cells.get("Gene." + path)

        if about == "families":
            family = packets.text(cell("geneFamilyAssignments.geneFamily.primaryIdentifier"))
            namespace, version = _family_set(family or "")
            rec.add("family", src, locator=f"{who['gene_id']} {family}", **who, family=family,
                    namespace=namespace, version=version,
                    size=packets.whole(cell("geneFamilyAssignments.geneFamily.size")),
                    description=cell("geneFamilyAssignments.geneFamily.description"))
        elif about == "ontology":
            term = "ontologyAnnotations.ontologyTerm."
            rec.add("ontology", src, locator=f"{who['gene_id']} {cell(term + 'identifier')}",
                    **who, term_id=cell(term + "identifier"), label=cell(term + "name"),
                    ontology=cell(term + "ontology.name"))
        elif about == "proteins":
            mass = packets.number(cell("proteins.molecularWeight"))
            rec.add("protein", src, locator=str(cell("proteins.primaryIdentifier")), **who,
                    protein_id=cell("proteins.primaryIdentifier"),
                    length_aa=packets.whole(cell("proteins.length")), mass=mass,
                    mass_unit="Da" if mass is not None else None)
        elif about == "pangenes":
            pangene, member = cell("panGeneSets.primaryIdentifier"), \
                cell("panGeneSets.genes.primaryIdentifier")
            other = records.gene_named(member)
            rec.add("pangene", src, locator=f"{pangene} {member}", **who, set_id=pangene,
                    member=member and {"id": member, "kind": "gene",
                                       "annotation": other["annotation"]},
                    member_assembly=other["assembly"])
        else:
            sample = "ExpressionValue.sample."
            raw = cells.get("ExpressionValue.value")
            value = packets.number(raw)
            rec.add("expression", src, **who,
                    locator=f"{who['gene_id']} {cells.get(sample + 'primaryIdentifier')}",
                    study=cells.get(sample + "source.primaryIdentifier"),
                    sample=cells.get(sample + "primaryIdentifier"),
                    unit=cells.get(sample + "source.unit"), value=value, raw=packets.text(raw),
                    measurement_state="missing" if raw in (None, "") else
                    "reported" if value is not None else "unparseable")
    rec.page({"families": "assignment", "ontology": "annotation", "proteins": "protein",
              "expression": "measurement", "pangenes": "member"}[about], **facts.paging())


# --- families and pangene sets, for lis_gene_function and translate_to -----------------
# LegumeMine alone holds every genus's Legume.fam3 assignments and pangene sets (a genus
# mine holds its own genus's at most), so these ask it alone, in batches of fully
# qualified IDs small enough for a GET URL (200 drew HTTP 414).
_GROUP_BATCH = 50
LEGUME_FAMILY_PREFIX = "Legume.fam3."


def _batched_rows(view, path, ids, extra=()):
    """Rows of `view` for `ids` (ONE OF on `path`), batch by batch -> (rows, error)."""
    rows = []
    for i in range(0, len(ids), _GROUP_BATCH):
        batch = ids[i:i + _GROUP_BATCH]
        got, _cols, err = _run(MINE, _pathquery(view, [(path, "ONE OF", batch), *extra]),
                               size=len(batch) * 400)
        if err:
            return rows, err
        rows += got or []
    return rows, ""


def gene_groups(gene_ids, families=True, pangenes=True):
    """Each gene's Legume.fam3 families and pangene sets, from LegumeMine.

    -> ({gene ID lowercased: {"families": {id: description}, "pangenes": {id}}}, error).
    A gene with neither is absent from the map; on error the map is partial."""
    ids = sorted({str(g).strip() for g in gene_ids if str(g).strip()})
    out = {}
    if families:
        rows, err = _batched_rows(
            ["Gene.primaryIdentifier",
             "Gene.geneFamilyAssignments.geneFamily.primaryIdentifier",
             "Gene.geneFamilyAssignments.geneFamily.description"],
            "Gene.primaryIdentifier", ids,
            [("Gene.geneFamilyAssignments.geneFamily.primaryIdentifier", "LIKE",
              LEGUME_FAMILY_PREFIX + "*")])
        for gene, family, description in rows:
            entry = out.setdefault(str(gene).lower(), {"families": {}, "pangenes": set()})
            entry["families"][str(family)] = str(description or "")
        if err:
            return out, err
    if pangenes:
        rows, err = _batched_rows(["Gene.primaryIdentifier", "Gene.panGeneSets.primaryIdentifier"],
                                  "Gene.primaryIdentifier", ids)
        for gene, pangene in rows:
            entry = out.setdefault(str(gene).lower(), {"families": {}, "pangenes": set()})
            entry["pangenes"].add(str(pangene))
        if err:
            return out, err
    return out, ""


def lookup_genes(name):
    """LegumeMine's gene IDs for a bare or qualified name -> (ids, error)."""
    rows, _cols, err = _run(MINE, _pathquery(["Gene.primaryIdentifier"],
                                             [("Gene", "LOOKUP", name)]), size=50)
    return sorted({str(r[0]) for r in rows or [] if r and r[0]}), err or ""


def pangene_members(set_ids, prefix=""):
    """{pangene set: [member gene IDs]}, members limited to IDs starting `prefix` (an
    annotation, '<abbrev>.<strain>.gnmN.annN.') when given -> (map, error)."""
    extra = [("PanGeneSet.genes.primaryIdentifier", "LIKE", prefix + "*")] if prefix else []
    rows, err = _batched_rows(["PanGeneSet.primaryIdentifier", "PanGeneSet.genes.primaryIdentifier"],
                              "PanGeneSet.primaryIdentifier", sorted(set(set_ids)), extra)
    out = {}
    for pangene, gene in rows:
        out.setdefault(str(pangene), []).append(str(gene))
    return {k: sorted(v) for k, v in out.items()}, err


def _abbrev_for_taxon(ctl, taxon: str) -> str:
    """Datastore abbreviation ('glyma') for a taxon, or "" — used only to scope a symbol
    lookup, so a miss is harmless (the search just stays cross-species). Common names
    and abbreviations resolve through the catalog like everywhere else."""
    match = tools_catalog.resolve_taxon(taxon, ctl)
    if not (match.ok and match.species):
        return ""
    meta = (ctl.document.get("taxa") or {}).get(f"{match.genus}/{match.species}") or {}
    return str(meta.get("abbrev") or "")


def _catalog_hits(args, symbol):
    """The catalog's curated records for a symbol, scoped by taxon; [] on a miss."""
    ctl = tools_catalog.controller()
    if ctl is None or not symbol:
        return []
    taxon = (args.get("taxon") or args.get("genus") or "").strip()
    try:
        return ctl.resolve_symbol(symbol, _abbrev_for_taxon(ctl, taxon)) or []
    except Exception:  # noqa: BLE001 - a catalog miss must never sink the mine query
        return []


def _catalog_symbol(args, hits=None) -> str:
    """Curated symbol -> gene from the resident catalog, or "" on a miss.

    Instant, offline, and free of the ID-namespace problem: it stores the
    fully-qualified gene id, whereas a mine answer still has to be placed on an
    assembly. The mines answer too, since their curation is broader (344 symbols here)
    and they carry every publication, not one DOI."""
    ctl = tools_catalog.controller()
    symbol = (args.get("symbol") or "").strip()
    if hits is None:
        hits = _catalog_hits(args, symbol)
    if ctl is None or not hits:
        return ""
    lines = [f"Gene symbol — {symbol} [source: curated LIS catalog, NOT a mine query]",
             f"{len(hits)} curated record(s)  {tools_catalog.catalog_stamp(ctl)}",
             "  species | gene | doi | synopsis"]
    for hit in hits:
        lines.append("  " + " | ".join(str(hit.get(k) or "")
                                       for k in ("abbrev", "gene", "doi", "synopsis")))
    lines.append("This is the catalog's primary DOI for the symbol; the mine rows below "
                 "list every publication behind it.")
    return _cap("\n".join(lines))


def _empty_hook(seen, title):
    """on_empty hook that records the miss and words it briefly."""
    def hook(mine, subject):
        seen["empty"] = True
        return f"{title} — {subject} [mine: {mine}]: no matches."
    return hook


def _unsettled(text):
    """A route's reply that did not settle the question: an error, a failed or
    incomplete mine, or a fetch still running."""
    return (text.startswith("error") or "FAILED" in text or "INCOMPLETE" in text
            or "STILL FETCHING" in text)


def _row_gene(row, preferred):
    """The gene a result row is about: its `preferred` column when that holds an ID,
    else the first cell that reads as a gene ID; "" if none does."""
    if len(row) > preferred and row[preferred] and _QUALIFIED.match(str(row[preferred])):
        return str(row[preferred])
    for cell in row:
        if isinstance(cell, str) and (_QUALIFIED.match(cell) or re.search(r"\d[gG]\d{3,}", cell)):
            return cell
    return str(row[preferred]) if len(row) > preferred and row[preferred] else ""


class _SymbolTrail:
    """What each route of `_gene_symbol` found, for its projection."""
    def __init__(self):
        self.symbols = []          # (name asked, catalog records, _Facts) per symbol route
        self.lookup = _Facts()     # the identifier lookup
        self.longer = {}           # _compound_symbols' entries
        self.others = {}           # bare gene name -> its symbols under other names
        self.placed = {}           # bare gene name -> _other_annotations' answer
        self.described = {}        # gene ID, lowercased -> description
        self.extra = []            # _Facts of the queries behind the four above


def _symbol_records(args, name, via="", trail=None):
    """The catalog's curated symbols and every mine's symbol records for one name:
    (text, matches, failures), each match (gene id, evidence)."""
    facts = _Facts()
    args = {**args, "symbol": name}
    hits = _catalog_hits(args, name)
    if trail is not None:
        trail.symbols.append((name, hits, facts))
    curated = _catalog_symbol(args, hits)
    hint = ""
    if hits:
        genera = {_gene_genus(str(h.get("gene") or "")) for h in hits}
        hint = genera.pop() if len(genera) == 1 else ""
    rows = []
    mined = _execute(
        args, "Gene symbol",
        ["GeneFunction.symbol", "GeneFunction.symbolLong",
         "GeneFunction.gene.name", "GeneFunction.gene.primaryIdentifier",
         "GeneFunction.synopsis", "GeneFunction.publications.doi"],
        [("GeneFunction.symbol", "=", name)],
        assembly_col=None, subject_key="symbol",
        subject_hint="a gene symbol or other gene name", genus_hint=hint,
        on_empty=_empty_hook({}, "Gene symbol"), sink=rows, facts=facts)
    failures = [f"symbol records for {name!r}: {mined}"] if _unsettled(mined) else []
    matches = [(str(h["gene"]), f"curated symbol {name!r}"
                + (" with DOI" if h.get("doi") else "") + via) for h in hits if h.get("gene")]
    matches += [(_row_gene(r, 3) or "(gene not stated)",
                 f"mine symbol record {str((r[0] if r else '') or name)!r}{via}")
                for r in rows]
    text = _cap(curated + "\n\n" + mined) if curated else mined
    return text, matches, failures


def _identifier_lookup(args, name, genus_hint="", facts=None):
    """The mines' LOOKUP for one name, which matches gene IDs, names and synonyms the
    way a mine's list upload does: (text, matches, failures). Locus names often live
    only here, as a synonym of one assembly's gene."""
    rows = []
    looked = _execute(
        {**args, "gene": name}, "Genes by identifier lookup",
        ["Gene.name", "Gene.assemblyVersion", "Gene.annotationVersion",
         "Gene.primaryIdentifier", "Gene.description"],
        [("Gene", "LOOKUP", name)], assembly_col=1, genus_hint=genus_hint,
        on_empty=_empty_hook({}, "Identifier lookup"), sink=rows, facts=facts)
    failures = [f"identifier lookup for {name!r}: {looked}"] if _unsettled(looked) else []
    matches = [(_row_gene(r, 3) or "(gene not stated)", f"identifier lookup {name!r}")
               for r in rows]
    return looked, matches, failures


def _symbol_prefix(taxon):
    """("Ca", "Cicer arietinum"): the species prefix LIS gene symbols carry, from a
    species taxon; ("", "") without one."""
    genus, species, label, err, _unresolved = _taxon_scope(taxon)
    if err or not genus or not species:
        return "", ""
    return genus[0].upper() + species[0].lower(), label


def _gene_key(gene_id):
    """(bare name, 'Wm82.gnm4.ann1') for a fully qualified gene ID."""
    m = _QUALIFIED.match(gene_id)
    if not m:
        return gene_id, ""
    return m.group("name"), m.group("stem")


OTHER_ANNOTATIONS_GENES = 10    # candidate genes placed on their strain's other annotations
COMPOUND_SYMBOLS_MAX = 10       # genes listed under "longer symbols that contain the name"
_SYMBOL_PARTS = re.compile(r"[-/_]")


def _same_strain_annotations(gene_id):
    """(source annotation, [other annotations of the same strain]) for a fully qualified
    gene ID: 'glyma.Wm82.gnm2.ann1.X' -> Wm82.gnm2.ann1.RVB6 and the other Wm82.gnmN.annN
    collections. ([], ...) when the catalog cannot place it."""
    ctl = tools_catalog.controller()
    m = _QUALIFIED.match(gene_id or "")
    if ctl is None or not m:
        return None, []
    abbrev, stem = m.group("abbrev"), m.group("stem")
    src = tools_catalog.match_collections(ctl, f"{abbrev}.{stem}")[0]
    if len(src) != 1 or src[0].get("type") != "annotations":
        return None, []
    strain = stem.split(".gnm")[0]
    pattern = re.compile(re.escape(strain) + rf"\.gnm[A-Za-z0-9_]+\.{lis_ids.ANN}\.[A-Za-z0-9]+$")
    others = [c for c in ctl.collections
              if c.get("type") == "annotations" and c["id"] != src[0]["id"]
              and pattern.match(c["id"]) and tools_catalog.collection_abbrev(ctl, c) == abbrev]
    return src[0], sorted(others, key=lambda c: c["id"])


def _other_annotations(gene_id, skip_stems=()):
    """The same gene on its strain's other annotations, by lis_gene's own translation (the
    same name, or the synonym files): ([(annotation id, gene id, route)], [notes])."""
    from . import genes as G        # lazy: genes reaches the Data Store
    source, targets = _same_strain_annotations(gene_id)
    found, notes = [], []
    for target in targets:
        if any(target["id"].startswith(stem + ".") for stem in skip_stems):
            continue
        try:
            sel = G.resolve({"ids": [gene_id], "collection": source["id"],
                             "translate_to": target["id"]})
        except Exception as e:  # noqa: BLE001 - reported, never taken as absence
            notes.append(f"{target['id']}: not checked ({type(e).__name__})")
            continue
        if sel.error:
            notes.append(f"{target['id']}: not checked ({sel.error[:80]})")
            continue
        for _src, hit, route in sel.mapping:
            if hit:
                found.append((target["id"], hit, route))
        if sel.incomplete:
            notes.append(f"{target['id']}: not every route could be checked")
    return found, notes


_CATALOG_SYMBOLS = {"ctl": None, "index": {}}


def _symbol_spelling(key, record):
    """The catalog stores a symbol lowercased ('gmshmt08'). Its own synopsis usually writes
    the symbol out, so take the record's spelling from there; else the stored key."""
    m = re.search(r"(?<![\w])" + re.escape(key) + r"(?![\w])",
                  str((record or {}).get("synopsis") or ""), re.IGNORECASE)
    return m.group(0) if m else key


def _catalog_symbols_by_gene():
    """{fully qualified gene ID, lowercased: [(symbol, record)]}: the curated catalog's
    symbol map read from gene to symbol, built once per loaded catalog. None when no
    catalog is loaded, so a caller never reads 'not checked' as 'none'."""
    ctl = tools_catalog.controller()
    if ctl is None:
        return None
    if _CATALOG_SYMBOLS["ctl"] is not ctl:
        index = {}
        for symbols in (ctl.document.get("gene_symbols") or {}).values():
            for key, record in (symbols or {}).items():
                gene = str((record or {}).get("gene") or "")
                if gene:
                    index.setdefault(gene.lower(), []).append(
                        (_symbol_spelling(key, record), record))
        _CATALOG_SYMBOLS.update(ctl=ctl, index=index)
    return _CATALOG_SYMBOLS["index"]


def _symbols_on_genes(args, gene_ids, genus_hint="", facts=None):
    """Every mine symbol record on any of `gene_ids` (fully qualified), in one query per
    mine. Each ID is also sent as another mine may spell it (_other_spellings).
    -> ({gene ID as given, lowercased: {symbol}}, failure text or "")."""
    spelled = {}                    # each form sent, as written -> the gene it spells
    for gene in gene_ids:
        for form in [gene] + _other_spellings(gene):
            spelled.setdefault(form, gene.lower())
    back = {form.lower(): gene for form, gene in spelled.items()}
    rows = []
    scoped = {k: v for k, v in args.items() if k in ("taxon", "genus")}
    text = _execute(
        {**scoped, "symbol": f"{len(gene_ids)} gene ID(s)"}, "Symbol records on the genes found",
        ["GeneFunction.symbol", "GeneFunction.gene.primaryIdentifier"],
        [("GeneFunction.gene.primaryIdentifier", "ONE OF", sorted(spelled))],
        assembly_col=None, subject_key="symbol", genus_hint=genus_hint,
        on_empty=_empty_hook({}, "Symbol records"), sink=rows, facts=facts)
    found = {}
    for row in rows:
        if len(row) >= 2 and row[0] and row[1]:
            gene = back.get(str(row[1]).lower(), str(row[1]).lower())
            found.setdefault(gene, set()).add(str(row[0]))
    return found, (text if _unsettled(text) else "")


def _descriptions_on_genes(args, gene_ids, genus_hint="", facts=None):
    """The mines' description of each of `gene_ids` (fully qualified), in one query per
    mine, each ID also sent as another mine may spell it.
    -> {gene ID as given, lowercased: first clause of its description}."""
    spelled = {}
    for gene in gene_ids:
        for form in [gene] + _other_spellings(gene):
            spelled.setdefault(form, gene.lower())
    back = {form.lower(): gene for form, gene in spelled.items()}
    rows = []
    scoped = {k: v for k, v in args.items() if k in ("taxon", "genus")}
    _execute({**scoped, "symbol": f"{len(gene_ids)} gene ID(s)"}, "Descriptions of the genes found",
             ["Gene.primaryIdentifier", "Gene.description"],
             [("Gene.primaryIdentifier", "ONE OF", sorted(spelled))],
             assembly_col=None, subject_key="symbol", genus_hint=genus_hint,
             on_empty=_empty_hook({}, "Descriptions"), sink=rows, facts=facts)
    found = {}
    for row in rows:
        if len(row) >= 2 and row[0] and row[1]:
            gene = back.get(str(row[0]).lower(), str(row[0]).lower())
            found.setdefault(gene, str(row[1]).split(";")[0].strip())
    return found


def _symbol_parts(symbol):
    """A symbol's hyphen-, slash- and underscore-separated parts, lowercased."""
    return [p for p in _SYMBOL_PARTS.split((symbol or "").lower()) if p]


def _contains_name(candidate, names):
    """True when `candidate` is a longer symbol with one of `names` (lowercased) as a
    whole part: GmPHT1-4 for 'gmpht1', GmFAD3-1a for 'gmfad3'; never the name itself, and
    never a name only inside a part (GmAAT for 'aat')."""
    parts = _symbol_parts(candidate)
    return len(parts) > 1 and candidate.lower() not in names and any(n in parts for n in names)


def _compound_symbols(args, names, trail=None):
    """Curated symbols and mine symbol records that hold one of `names` as a whole part
    of a longer symbol: compound names such as GmPHT1-4 or GmFAD3-1a, which a lookup of
    the name itself does not reach. -> (block text, failure text); "" when none."""
    wanted = {n.lower() for n in names if n}
    if not wanted:
        return "", ""
    trail = trail or _SymbolTrail()
    facts = _Facts()
    found = trail.longer = OrderedDict()   # symbol, lowercased -> {"spelling", "genes": {gene: {how}}, "doi", "synopsis"}

    def note(gene, symbol, how, doi="", synopsis=""):
        entry = found.setdefault(symbol.lower(), {"spelling": symbol, "genes": OrderedDict(),
                                                  "doi": "", "synopsis": ""})
        if entry["spelling"].islower() and not symbol.islower():
            entry["spelling"] = symbol      # the catalog lowercases; a mine row keeps case
        entry["genes"].setdefault(gene, set()).add(how)
        entry["doi"] = entry["doi"] or doi
        entry["synopsis"] = entry["synopsis"] or synopsis

    ctl = tools_catalog.controller()
    if ctl is not None:
        abbrev = _abbrev_for_taxon(ctl, (args.get("taxon") or args.get("genus") or "").strip())
        for ab, symbols in (ctl.document.get("gene_symbols") or {}).items():
            if abbrev and ab != abbrev:
                continue
            for key, record in (symbols or {}).items():
                gene = str((record or {}).get("gene") or "")
                if gene and _contains_name(key, wanted):
                    note(gene, _symbol_spelling(key, record), "curated",
                         str(record.get("doi") or ""), str(record.get("synopsis") or ""))
    rows, failure = [], ""
    base = min(wanted, key=len)
    scoped = {k: v for k, v in args.items() if k in ("taxon", "genus")}
    # A one-letter name ('J') would scan every symbol record in the mines for a part
    # that short; the catalog check above still runs.
    text = "" if len(base) < 2 else _execute({**scoped, "symbol": base}, "Longer symbols",
                    ["GeneFunction.symbol", "GeneFunction.gene.primaryIdentifier",
                     "GeneFunction.synopsis", "GeneFunction.publications.doi"],
                    [("GeneFunction.symbol", "LIKE", f"*{base}*")],
                    assembly_col=None, subject_key="symbol",
                    on_empty=_empty_hook({}, "Longer symbols"), sink=rows, facts=facts)
    if text:
        trail.extra.append(facts)
    if _unsettled(text):
        failure = f"longer symbols containing {base!r} in the mines: {text}"
    for row in rows:
        if len(row) >= 2 and row[0] and row[1] and _contains_name(str(row[0]), wanted):
            note(str(row[1]), str(row[0]), "mine symbol record",
                 str(row[3] or "") if len(row) > 3 else "",
                 str(row[2] or "") if len(row) > 2 else "")
    if not found:
        return "", failure
    asked = " or ".join(repr(n) for n in names if n)
    lines = [f"Longer symbols that contain {asked} as a part (compound names, not the name "
             "itself; each is a different record, so weigh it on its own):"]

    def curated(entry):
        return any("curated" in how for how in entry["genes"].values())
    ranked = sorted(found.values(), key=lambda e: (not curated(e), e["spelling"].lower()))
    for entry in ranked[:COMPOUND_SYMBOLS_MAX]:
        genes = sorted(entry["genes"].items(), key=lambda kv: ("curated" not in kv[1], kv[0]))
        where = "; ".join(
            f"{gene} ({' and '.join(h for h in ('curated', 'mine symbol record') if h in how)})"
            for gene, how in genes)
        doi = f", DOI {entry['doi']}" if entry["doi"] else ""
        line = f"  {entry['spelling']} — {where}{doi}"
        if entry["synopsis"]:
            line += f'\n    "{entry["synopsis"][:200]}"'
        lines.append(line)
    if len(ranked) > COMPOUND_SYMBOLS_MAX:
        lines.append(f"  … and {len(ranked) - COMPOUND_SYMBOLS_MAX} more symbol(s): ask for "
                     "one by its full name.")
    return "\n".join(lines), failure


def _has_symbol(evidence):
    return any(e.startswith(("curated", "mine symbol")) for e in evidence)


def _other_symbols(args, symbol, names, ids, placed, trail=None):
    """For genes no symbol record for `symbol` reaches: the symbols each carries under
    other names, from the curated catalog and the mines' symbol records, looked up on the
    gene's own IDs and its IDs on the strain's other annotations. A locus name kept only as
    a synonym is often the same gene a curated record names by its molecular name; this
    shows that record beside the synonym. -> {name: the sentence for its line}."""
    asked = {symbol.lower()}
    checked = {}
    for name in names:
        found = placed.get(name, ([], []))[0]
        checked[name] = list(ids.get(name) or []) + [
            hit for _ann, hit, _route in found
            if _QUALIFIED.match(hit or "") and hit not in (ids.get(name) or [])]
    every = sorted({g for gene_ids in checked.values() for g in gene_ids})
    catalog = _catalog_symbols_by_gene()
    genera = {_gene_genus(g) for g in every} - {""}
    trail = trail or _SymbolTrail()
    facts = _Facts()
    mined, failure = _symbols_on_genes(args, every, genera.pop() if len(genera) == 1 else "",
                                       facts) if every else ({}, "")
    if every:
        trail.extra.append(facts)
    out = {}
    for name in names:
        gene_ids = checked[name]
        if not gene_ids:
            out[name] = (f"No symbol record for {symbol!r} names this gene; with no full gene "
                         "ID, its symbols under other names were not checked")
            continue
        symbols = OrderedDict()      # symbol lowercased -> [spelling, curated DOIs, IDs]
        for gene in gene_ids:
            for spelling, record in (catalog or {}).get(gene.lower(), []):
                entry = symbols.setdefault(spelling.lower(), [spelling, [], []])
                entry[0] = spelling
                if record.get("doi") and record["doi"] not in entry[1]:
                    entry[1].append(record["doi"])
                if gene not in entry[2]:
                    entry[2].append(gene)
            for spelling in sorted(mined.get(gene.lower(), ())):
                entry = symbols.setdefault(spelling.lower(), [spelling, [], []])
                if entry[0] == entry[0].lower():      # the catalog's lowercased key
                    entry[0] = spelling
                if gene not in entry[2]:
                    entry[2].append(gene)
        for key in list(symbols):
            if key in asked:
                del symbols[key]
        trail.others[name] = [spelling for spelling, _dois, _ids in symbols.values()]
        gaps = []
        if catalog is None:
            gaps.append("the curated catalog is not loaded")
        if failure:
            gaps.append("not every mine answered for its symbol records")
        if name not in placed:
            gaps.append("its other annotations were not checked")
        elif placed[name][1]:
            gaps.append("not every other annotation could be checked")
        gap = f" (not every check completed: {'; '.join(gaps)})" if gaps else ""
        if symbols:
            shown = []
            for spelling, dois, genes in symbols.values():
                how = (f"curated, DOI {', '.join(dois)}" if dois else "symbol record")
                shown.append(f"{spelling} ({how}) on {', '.join(sorted(genes))}")
            out[name] = (f"No symbol record for {symbol!r} names this gene, but it has symbols "
                         f"under other names: {'; '.join(shown)}{gap}")
        elif gaps:
            out[name] = (f"No symbol record for {symbol!r} names this gene; whether it has "
                         f"symbols under other names is unsettled{gap}")
        else:
            own = len(ids.get(name) or [])
            more = len(gene_ids) - own
            where = (f"its {own} ID(s) here and {more} on its strain's other annotations"
                     if more else f"its {own} ID(s) here; lis_gene places it on none of its "
                     "strain's other annotations")
            out[name] = (f"No symbol record names this gene, under {symbol!r} or any other "
                         f"name (checked on {where})")
    return out


def _evidence_summary(symbol, label, routes, args=None, trail=None):
    """The first lines of a reply: each gene any route found, its fully qualified IDs,
    what found it, on which assembly, and how many routes it came from. Routes that
    disagree show as separate genes. A gene no symbol record for the name reaches is
    marked as such, with the symbols it carries under other names."""
    args = args or {}
    trail = trail or _SymbolTrail()
    genes = OrderedDict()           # bare name -> {evidence: {annotation stems}}
    ids = OrderedDict()             # bare name -> [fully qualified IDs, as first seen]
    for _title, _text, matches in routes:
        for gene_id, evidence in matches:
            name, stem = _gene_key(gene_id)
            genes.setdefault(name, OrderedDict()).setdefault(evidence, set()).add(stem)
            if stem and gene_id not in ids.setdefault(name, []):
                ids[name].append(gene_id)
    found = [title for title, _t, matches in routes if matches]
    scope = f" in {label}" if label else ""
    lines = [f"{symbol!r}{scope}: {len(genes)} gene(s), found by {len(found)} of "
             f"{len(routes)} route(s)."]

    def rank(item):
        evidence = item[1]
        return (-_has_symbol(evidence), -len(evidence))

    ranked = sorted(genes.items(), key=rank)
    # A match on one annotation says nothing about the others: place the leading genes on
    # their strain's other annotations by lis_gene's own translation, so 'only on gnm2' is
    # never read as 'not on gnm4'.
    placed = trail.placed
    for name, evidence in ranked:
        if len(placed) >= OTHER_ANNOTATIONS_GENES:
            break
        if ids.get(name):
            stems = {x for stems in evidence.values() for x in stems if x}
            placed[name] = _other_annotations(ids[name][0], skip_stems=stems)
    unnamed = [name for name, evidence in ranked if not _has_symbol(evidence)]
    others = _other_symbols(args, symbol, unnamed, ids, placed, trail) if unnamed else {}
    first = [ids[name][0] for name, _e in ranked[:OTHER_ANNOTATIONS_GENES] if ids.get(name)]
    genera = {_gene_genus(g) for g in first} - {""}
    facts = _Facts()
    described = (_descriptions_on_genes(args, first, genera.pop() if len(genera) == 1 else "",
                                        facts) if first else {})
    trail.described = described
    if first:
        trail.extra.append(facts)

    kinds = ("curated", "mine symbol", "identifier lookup")
    for name, evidence in ranked:
        ordered = sorted(evidence.items(),
                         key=lambda kv: next((i for i, k in enumerate(kinds)
                                              if kv[0].startswith(k)), len(kinds)))
        parts = [f"{e} ({', '.join(sorted(x for x in stems if x)) or 'assembly not stated'})"
                 for e, stems in ordered]
        head = f"  {name}" + (f" — {', '.join(sorted(ids[name]))}" if ids.get(name) else "")
        line = head + ": " + "; ".join(parts)
        if name in others:
            line += ". " + others[name]
        lines.append(line)
        desc = described.get(ids[name][0].lower()) if ids.get(name) else ""
        if desc:
            lines.append(f"    description: {desc} (automated, from a homolog)")
        if name in placed:
            hits, notes = placed[name]
            if hits:
                lines.append("    the same gene on its strain's other annotations: " + "; ".join(
                    f"{hit if _QUALIFIED.match(hit or '') else f'{ann}: {hit}'} ({route})"
                    for ann, hit, route in hits))
            if notes:
                lines.append("    " + "; ".join(notes))
    lines.append("Routes: " + "; ".join(
        f"{title}: {len({_gene_key(g)[0] for g, _e in matches})} gene(s)"
        for title, _t, matches in routes) + ".")
    return "\n".join(lines)


_ROUTE_NOTES = {"identifier lookup": " (gene IDs, names and synonyms, as a mine's list "
                                     "upload matches them; a synonym is not a curated "
                                     "assignment)"}


def _join_mines(mines):
    mines = list(mines)
    if not mines:
        return "no mine"
    return mines[0] if len(mines) == 1 else ", ".join(mines[:-1]) + " and " + mines[-1]


def _gene_symbol(args) -> str:
    """Resolve a gene name to its gene ID(s).

    Every route runs every time, and the reply opens with the evidence: each gene found,
    which routes found it and on which assembly. The routes:
    - symbol records: the catalog's curated symbols (offline, fully qualified, with a
      DOI) and every mine's GeneFunction.symbol (`=` is case-insensitive in InterMine;
      one row per publication, since the DOIs hand the literature tools a citation);
    - the mines' identifier LOOKUP: gene IDs, names and synonyms, as a mine's list
      upload resolves a name; locus names often live only here, as a synonym of one
      assembly's gene, and a synonym is not a curated assignment;
    - for a species, the symbol records for the name with that species' symbol prefix
      (LIS symbols carry one: 'Dt1' is curated as 'GmDt1').
    Showing them side by side lets a reader weigh a lone synonym against a curated
    symbol, and see when routes disagree. A miss says every route it checked."""
    symbol = (args.get("symbol") or "").strip()
    if not symbol:
        return "error: missing 'symbol' — a gene symbol or other gene name."
    routes, failures, trail = [], [], _SymbolTrail()
    text, matches, fail = _symbol_records(args, symbol, trail=trail)
    routes.append((f"symbol records for {symbol!r}", text, matches))
    failures += fail
    genera = {_gene_genus(g) for g, _e in matches} - {""}
    text, matches, fail = _identifier_lookup(
        args, symbol, genus_hint=genera.pop() if len(genera) == 1 else "",
        facts=trail.lookup)
    routes.append((f"identifier lookup for {symbol!r}", text, matches))
    failures += fail
    prefix, label = _symbol_prefix(args.get("taxon") or "")
    tried = ""
    if prefix and not symbol.lower().startswith(prefix.lower()):
        alt = prefix + symbol
        text, matches, fail = _symbol_records(args, alt, via=", via the species prefix", trail=trail)
        routes.append((f"symbol records for {alt!r}", text, matches))
        failures += fail
        tried = f"; and the symbol records for {alt!r}, with {label}'s symbol prefix"
    elif not prefix:
        tried = ("; the species symbol prefix ('Ca' for Cicer arietinum) was not tried: "
                 "it needs a species taxon")
    compound, fail = _compound_symbols(
        args, [symbol] + ([prefix + symbol] if prefix and not symbol.lower().startswith(prefix.lower()) else []),
        trail)
    if fail:
        failures.append(fail)
    tail = ("\n\nNot every check completed:\n" + "\n".join(failures)) if failures else ""
    # Name the mines asked, as routing chose them, so no reply implies a mine it skipped.
    asked = _join_mines(dict.fromkeys(m for root in ("GeneFunction", "Gene")
                                      for m in _plan(args, root)[0]))
    narrow = ""
    if not (args.get("taxon") or args.get("genus") or "").strip():
        narrow = (f" Without a taxon only {asked} answered: name the species as 'taxon' to "
                  "add its genus's own mine, which holds most locus names and synonyms.")
    if any(matches for _t, _x, matches in routes):
        summary = _evidence_summary(symbol, label, routes, args, trail)
        _project_symbol(args, symbol, trail)
        summary += f"\nMines asked: {asked}.{narrow}"
        if failures:
            summary += " Some checks did not complete (see the end)."
        if compound:
            summary += "\n\n" + compound
        details = [f"--- {title}{_ROUTE_NOTES.get(title.split(' for ')[0], '')}:\n{text}"
                   for title, text, _m in routes]
        return _cap("\n\n".join([summary] + details) + tail)
    _project_symbol(args, symbol, trail)
    scope = f" in {label}" if label else ""
    sym = _join_mines(_plan(args, "GeneFunction")[0])
    look = _join_mines(_plan(args, "Gene")[0])
    out = (f"No gene named {symbol!r}{scope}. Checked: curated LIS symbols; symbol records "
           f"(GeneFunction.symbol) in {sym}; the identifier lookup (gene IDs, names, "
           f"synonyms) in {look}{tried}.{narrow}")
    if failures:
        out += " Not every check completed, so this is not a confirmed absence."
    if compound:
        out += " Longer symbols contain it, though (below)." + "\n\n" + compound
    return _cap(out + tail)


@projection
def _project_symbol(rec, args, symbol, trail):
    """mine_gene_symbol: one record per gene and symbol, or per gene an identifier lookup
    matched, with every source that has it; and one resolution holding every route tried."""
    rec.query("symbol", symbol=symbol, taxon=args.get("taxon"), sort="evidence")
    catalog = records.catalog(rec)
    found, tried = OrderedDict(), []

    def note(gene, spelling, how, src, doi="", text="", basis="", long=""):
        entry = found.setdefault((how, spelling.lower(), gene), {
            "symbol": spelling, "src": [], "dois": [], "text": "", "basis": "", "long": ""})
        if entry["symbol"].islower():
            entry["symbol"] = spelling              # the catalog lowercases; a mine does not
        entry["src"] += [s for s in src if s not in entry["src"]]
        if doi and doi not in entry["dois"]:
            entry["dois"].append(doi)
        entry["long"] = entry["long"] or long
        if text and not entry["text"]:
            entry["text"], entry["basis"] = text, basis

    def route(facts, method, gene_of, detail=""):
        """Declare a query's mines and record one attempt per mine. {mine: reference}."""
        refs = facts.sources(rec)
        if facts.error:
            rec.partial = True
            rec.note("route.not_run", facts.error)
        for f in facts.fetched:
            ids = [gene_of(row) for row, held in facts.items if f.mine in held]
            tried.append(attempt(method, "failed" if f.error else "hit" if any(ids) else "miss",
                                 refs[f.mine], filter(None, ids), detail))
        for mine in facts.mines if facts.pending else ():
            tried.append(attempt(method, "not_checked", refs[mine], (), "still being fetched"))
        return refs

    for name, hits, facts in trail.symbols:
        how = "symbol" if name == symbol else "prefixed_symbol"
        detail = "" if name == symbol else f"with the species' symbol prefix: {name}"
        genes = [str(h["gene"]) for h in hits if h.get("gene")]
        tried.append(attempt("symbol", "hit" if genes else "miss", catalog, genes, detail)
                     if rec.answered(catalog) else
                     attempt("symbol", "failed", catalog, (), detail))
        for h in hits:
            note(str(h.get("gene") or ""), _symbol_spelling(name, h), how, [catalog],
                 str(h.get("doi") or ""), str(h.get("synopsis") or ""), "curated synopsis")
        refs = route(facts, "symbol", lambda row: _row_gene(row, 3), detail)
        for row, held in facts.items:
            cells = list(row) + [None] * 6
            note(_row_gene(row, 3), str(cells[0] or name), how, facts.refs(held, refs),
                 str(cells[5] or ""), str(cells[4] or ""), "curated synopsis",
                 str(cells[1] or ""))
    refs = route(trail.lookup, "id", lambda row: _row_gene(row, 3),
                 "gene IDs, names and synonyms; a synonym is not a curated assignment")
    for row, held in trail.lookup.items:
        note(_row_gene(row, 3), symbol, "identifier", trail.lookup.refs(held, refs),
             text=str((list(row) + [None] * 5)[4] or ""), basis="automated, from a homolog")
    for facts in trail.extra:
        if facts.error:
            rec.partial = True
            rec.note("route.not_run", facts.error)
        refs.update(facts.sources(rec))
    for entry in trail.longer.values():
        for gene, ways in entry["genes"].items():
            note(gene, entry["spelling"], "longer_symbol",
                 ([catalog] if "curated" in ways else [])
                 + ([r for r in refs.values() if rec.answered(r)]
                    if "mine symbol record" in ways else []),
                 entry["doi"], entry["synopsis"], "curated synopsis")
    moved, unchecked = None, False
    if any(hits or notes for hits, notes in trail.placed.values()):
        unchecked = any(notes for _hits, notes in trail.placed.values())
        moved = rec.source(records.DATASTORE, "gene models and synonyms of the strain's "
                           "other annotations")
        if unchecked:
            rec.partial = True
            rec.note("annotations.not_checked", "not every other annotation of a gene's strain "
                     "could be checked for the same gene.", source=moved, retryable=True)
    for (how, _low, gene), entry in found.items():
        bare = _gene_key(gene)[0]
        elsewhere = [] if how == "longer_symbol" else [
            {"annotation": ann, "gene_id": hit, "basis": basis}
            for ann, hit, basis in trail.placed.get(bare, ([], []))[0]]
        aliases = trail.others.get(bare) if how != "longer_symbol" else None
        src = entry["src"] + ([moved] if elsewhere else [])
        described = trail.described.get(gene.lower())
        rec.add("symbol", src, symbol=entry["symbol"], symbol_long=entry["long"],
                matched_as=how, **records.gene_named(gene or None), aliases=aliases,
                other_annotations=elsewhere,
                citations=[c for doi in entry["dois"] for c in cite("doi", doi, "publication")],
                description=entry["text"] or described,
                description_basis=entry["basis"] or (
                    "automated, from a homolog" if described else None),
                gaps={} if elsewhere or bare in trail.placed else
                {"other_annotations": "not_requested"})
    genes = {_gene_key(gene)[0] for how, _s, gene in found if gene and how != "longer_symbol"}
    if len(genes) > 1:
        rec.note("identity.several_genes", f"the name leads to {len(genes)} differently named "
                 "genes. They may be other loci, or one locus as other assemblies name it: "
                 "weigh each record's evidence.")
    rec.resolve(0, symbol, tried, sorted({g for how, _s, g in found
                                          if g and how != "longer_symbol"})
                if len(genes) == 1 else ())
    rec.page("match", len(found))


_FAMILY_CAVEAT = (
    "Family co-membership shows homology (shared ancestry), not orthology: a family holds "
    "paralogs too, so several members per species are expected — especially in "
    "polyploid lineages such as Glycine. To support an orthology claim, use the family's "
    "phylogeny or synteny (lis_synteny), and say which evidence you used.")


def _gene_family_members(args) -> str:
    """Members of a gene's family, from every mine that covers the subject.

    Accepts a gene (whose family is resolved first) or a family identifier directly.
    legumemine answers always, since its families span genera; with 'taxon' (or a gene
    naming one genus) that genus's own mine answers too, and 'taxon' keeps only that
    species' or genus's members.

    'assembly'/'annotation' pick the gene's copy, as in every other gene tool;
    'member_assembly'/'member_annotation' narrow the members listed. They are separate
    because they mean different genomes: a soybean gene's bean homologs need 'gnm4' for
    the gene and nothing at all for the bean. 'assembly' with 'family' has no gene to
    narrow, so it is refused rather than dropped without a word, as it once was."""
    family = (args.get("family") or "").strip()
    gene = (args.get("gene") or "").strip()
    _g, _s, taxon_label, terr, _u = _taxon_scope(args.get("taxon") or "")
    if terr:
        return terr
    gene_narrowing = [k for k in ("assembly", "annotation") if (args.get(k) or "").strip()]
    if family and gene_narrowing:
        return (f"error: {' and '.join(map(repr, gene_narrowing))} "
                f"{'pick' if len(gene_narrowing) > 1 else 'picks'} which copy of "
                "'gene' to look up, and with 'family' given no gene is looked up. To list "
                "only one genome's members, use 'member_assembly'/'member_annotation' "
                "(with 'taxon').")
    version_cons = [(f"Gene.{field}Version", "=", args[f"member_{field}"].strip())
                    for field in ("assembly", "annotation")
                    if (args.get(f"member_{field}") or "").strip()]
    versions = ", ".join(f"{field} {args[f'member_{field}'].strip()}"
                         for field in ("assembly", "annotation")
                         if (args.get(f"member_{field}") or "").strip())
    scope = ", ".join(x for x in (taxon_label, versions) if x)
    facts, found, looked = _Facts(), {}, []
    title = ("Gene family members (homologs; not an orthology call)"
             + (f" in {scope}" if scope else ""))
    if not family:
        if not gene:
            return ("error: provide 'gene' (a gene ID, bare or fully qualified) or 'family' "
                    "(a legume.fam3 or legfed_v1_0 id, as mine_gene with about='families' prints it).")
        candidates = [MINE] + [
            m for m in [_genus_mine(_gene_genus(gene), "Gene")] if m and m != MINE]
        by_family = found
        for mine in candidates:
            for name in [gene] + _other_spellings(gene):
                xml = _pathquery(["Gene.primaryIdentifier",
                                  "Gene.geneFamilyAssignments.geneFamily.primaryIdentifier"],
                                 _gene_constraints({**args, "gene": name}))
                rows, _cols, err = _run(mine, xml, 20)
                if err:
                    return err
                for gene_id, fam in (r for r in rows or [] if len(r) > 1 and r[1]):
                    by_family.setdefault(fam, []).append(gene_id)
                looked.append(mine)
                if by_family:
                    break
            if by_family:
                break
        if not by_family:
            out = _render_empty(title, candidates[0], args, gene, "gene family assignment",
                                facts)
            _project_members(args, gene, "", found, looked, facts)
            return out + "\n\n" + _FAMILY_CAVEAT
        family = sorted(by_family, key=lambda f: (-len(by_family[f]), f))[0]
        others = [f for f in sorted(by_family) if f != family]
        prefix = (f"{gene} ({', '.join(sorted(by_family[family]))}) is in gene family "
                  f"{family}"
                  + (f"; other matches of this name are in: "
                     + ", ".join(f"{f} ({', '.join(by_family[f])})" for f in others)
                     if others else "") + "\n")
    else:
        prefix = ""
    constraints = ([("Gene.geneFamilyAssignments.geneFamily.primaryIdentifier", "=", family)]
                   + version_cons)

    def explain(mine_name, fam):
        overall = _count(mine_name, _pathquery(
            ["Gene.primaryIdentifier"],
            [("Gene.geneFamilyAssignments.geneFamily.primaryIdentifier", "=", fam)]))
        facts.absent[mine_name] = overall
        if overall == 0 or (overall is None and not scope):
            return (f"{title}: family {fam!r} has no members in {mine_name} — check the "
                    "family identifier.")
        if overall is None:
            return (f"{title}: no members of {fam} from {scope} in {mine_name}; "
                    "the family's overall size could not be checked, so confirm the "
                    "family identifier before treating this as a real zero.")
        hint = (" member_assembly/member_annotation are matched exactly ('gnm2', 'ann1'); "
                "drop them to see which versions the family has."
                if version_cons else "")
        return (f"{title}: family {fam} exists in {mine_name} with {overall:,} members, "
                f"none of them from {scope}. That is a real zero for this family "
                f"in this mine, not a failed lookup.{hint}")
    def holds(mine):
        n = _count(mine, _pathquery(["GeneFamily.primaryIdentifier"],
                                    [("GeneFamily.primaryIdentifier", "=", family)]))
        return f"it has no gene family {family}" if n == 0 else ""
    out = _execute(
        {**args, "family": family}, title,
        ["Gene.geneFamilyAssignments.geneFamily.primaryIdentifier", "Gene.primaryIdentifier",
         "Gene.organism.genus", "Gene.organism.species", "Gene.assemblyVersion"],
        constraints, sort="Gene.organism.genus asc Gene.primaryIdentifier asc",
        assembly_col=None, subject_key="family",
        subject_hint="a gene family identifier (legume.fam3 or legfed_v1_0)",
        on_empty=explain, genus_hint=_gene_genus(gene), holds=holds, facts=facts)
    _project_members(args, gene if not args.get("family") else "", family, found, looked, facts)
    return prefix + out + "\n\n" + _FAMILY_CAVEAT


@projection
def _project_members(rec, args, gene, family, found, looked, facts):
    """mine_gene_family_members: one record per member gene. A gene given instead of a
    family is an input, resolved by the mines whose families were `looked` up."""
    rec.query("gene" if gene else "family", gene=gene, family=args.get("family"),
              **{k: args.get(k) for k in ("taxon", "assembly", "annotation",
                                          "member_assembly", "member_annotation")},
              sort="genus,gene_id")
    refs = facts.sources(rec)
    asked = {m: refs.get(m) or records.mine(rec, m) for m in dict.fromkeys(looked)}
    if gene:
        ids = [g for genes in found.values() for g in genes]
        tried = [attempt("id", "hit" if ids and m == looked[-1] else "miss", ref,
                         ids if m == looked[-1] else (), "genes with a family assignment")
                 for m, ref in asked.items()]
        known, err = (next(iter(facts.absent.values()), (None, None)) if not family
                      else (None, None))
        rec.resolve(0, gene, tried, found.get(family, ()))
        if len(found) > 1:
            rec.note("family.several", "the genes this name matches are in "
                     f"{len(found)} families, which can be of different family sets; the "
                     f"members are of {family}.")
        if not family:
            if err:
                rec.partial = True
            rec.note("family.unassigned" if known else
                     "gene.presence_unchecked" if err else "gene.not_found",
                     "the gene exists but has no family assignment here." if known else
                     "whether the gene exists could not be checked: unknown, not absent." if err
                     else "no gene of this name in the mine asked.", retryable=bool(err))
            rec.page("member", 0)
            return
    if facts.unanswered(rec, refs):
        return
    for mine, size in facts.absent.items():
        if size is None:
            rec.partial = True
            rec.note("family.size_unchecked", "no members here, and whether the family exists "
                     "could not be checked: unknown, not absent.", source=refs.get(mine),
                     retryable=True)
        else:
            rec.note("family.none_in_scope" if size else "family.not_found",
                     f"{mine} has the family, with {size:,} members, none in the scope asked."
                     if size else f"{mine} has no members of this family.", "info",
                     source=refs.get(mine))
    rec.note("family.homology", "members share ancestry: homologs, paralogs included, not "
             "orthologs.", "info")
    base = "Gene.geneFamilyAssignments.geneFamily.primaryIdentifier"
    for cells, held in facts.page():
        gene_id = packets.text(cells["Gene.primaryIdentifier"])
        name = str(cells[base] or family)
        namespace, version = _family_set(name)
        match = _QUALIFIED.match(gene_id or "")
        rec.add("membership", facts.refs(held, refs), locator=f"{name} {gene_id}",
                **records.gene_named(gene_id, assembly=cells["Gene.assemblyVersion"],
                                     organism=f"{cells['Gene.organism.genus'] or ''} "
                                              f"{cells['Gene.organism.species'] or ''}"),
                family=name, namespace=namespace, version=version,
                cultivar=match and match.group("stem").split(".gnm")[0])
    rec.page("member", **facts.paging())


# --- search by description -------------------------------------------------------------
_SEARCH_CAVEAT = (
    "A description is automated text transferred from a homolog: a bracketed species "
    "('[Glycine max]') names that homolog's species, not the gene's (the genus/species "
    "columns). A match means the gene resembles one, not that its function is shown. Close "
    "paralogs share descriptions, so a description never settles which paralog a gene "
    "is. Only descriptions are "
    "searched: letters inside a gene ID say nothing about function. Literature-curated "
    "gene-trait records are lis_gene_function's.")
_SEARCH_MIN = 3


def _partial_rows(rows, query, col):
    """Rows whose description holds `query` only as part of a longer word."""
    word = re.compile(r"(?<![A-Za-z0-9])" + re.escape(query) + r"(?![A-Za-z0-9])", re.I)
    return [r for r in rows if len(r) > col and r[col] and not word.search(str(r[col]))]


PART_WORDS_SHOWN = 8


def _containing_words(text, query):
    """The longer words `query` occurs inside, as the text writes them ('CDT1' for 'Dt1')."""
    return [m.group(0) for m in re.finditer(
        r"[A-Za-z0-9]*" + re.escape(query) + r"[A-Za-z0-9]*", text, re.I)
        if len(m.group(0)) > len(query)]


def _whole_word_note(rows, query, col):
    """Rows where `query` occurs only as part of a longer word: CONTAINS matches
    substrings, so 'CHS' finds 'Roseibium sp. TrichSKD4'. The note names the longer words
    themselves, with how many rows each is in, and passes no verdict: only the word can
    show whether it is the thing sought ('Dt1' is inside both 'GmDt1', the same gene,
    and 'CDT1', another; 'SNAP' starts 'SNAP18'; 'transferase' ends 'methyltransferase')."""
    partial = _partial_rows(rows, query, col)
    if not partial:
        return ""
    words = Counter()
    for row in partial:
        for word in dict.fromkeys(_containing_words(str(row[col]), query)):
            words[word] += 1
    shown = words.most_common(PART_WORDS_SHOWN)
    listed = ", ".join(f"{w} ({n:,})" for w, n in shown)
    more = f", and {len(words) - len(shown):,} other word(s)" if len(words) > len(shown) else ""
    return (f"{query!r} occurs only as part of longer words in {len(partial):,} of the "
            f"{len(rows):,} rows: {listed}{more}.")


def _gene_search(args) -> str:
    """Genes or gene families whose description contains a phrase: the way in for "find
    the chalcone synthases", which no identifier lookup can answer. Without it an agent
    grepped gene IDs for 'CHS' and reported a dynamin."""
    query = (args.get("query") or "").strip()
    if len(query) < _SEARCH_MIN:
        return (f"error: 'query' needs at least {_SEARCH_MIN} characters of description "
                "text: a product name as gene descriptions write it.")
    kind = (args.get("search") or "genes").strip().lower()
    if kind not in ("genes", "families"):
        return "error: 'search' must be 'genes' or 'families'."
    if kind == "families":
        view = ["GeneFamily.primaryIdentifier", "GeneFamily.size",
                "GeneFamily.description"]
        constraints = [("GeneFamily.description", "CONTAINS", query)]
        # Largest first: the broad family is usually the one wanted. The identifier
        # breaks ties so paging is stable.
        sort, col = "GeneFamily.size desc GeneFamily.primaryIdentifier asc", 2
        nxt = ("A family's members in one annotation, with loci: lis_gene(genes="
               "{'family': <id>, 'collection': <annotation>}); across species: "
               "mine_gene_family_members.")
    else:
        view = ["Gene.primaryIdentifier", "Gene.organism.genus", "Gene.organism.species",
                "Gene.description"]
        constraints = [("Gene.description", "CONTAINS", query)]
        sort, col = "Gene.primaryIdentifier asc", 3
        nxt = ""
    title = f"Gene {'families' if kind == 'families' else 'search'} by description"
    facts = _Facts()

    seen = {"empty": False}

    def empty(mine_name, subject):
        seen["empty"] = True
        return (f"{title}: no {kind} in {mine_name} with a description containing "
                f"{subject!r}. Descriptions spell out product names, not abbreviations: "
                "try the full name or a shorter phrase"
                + (", or search='families'" if kind == "genes" else "") + ".")

    def footer(rows):
        seen["no_whole_word"] = bool(rows) and len(_partial_rows(rows, query, col)) == len(rows)
        return "\n".join(x for x in (_whole_word_note(rows, query, col), _SEARCH_CAVEAT,
                                      nxt) if x)

    out = _execute(args, title, view, constraints, sort=sort,
                   assembly_col=None, subject_key="query",
                   subject_hint="description text: a product name",
                   footer=footer, on_empty=empty, facts=facts)
    _project_descriptions(args, kind, query, facts, col)
    # Agents search descriptions for gene names ('TFL1'), which descriptions rarely
    # carry. A name-like query that no description holds as a whole word gets one line
    # naming the tool that resolves names. It says nothing about the rows (part-word
    # matches may or may not be wanted) and is true either way: a pointer, not an
    # answer, so this tool's results stay descriptions only.
    if (kind == "genes" and tools_catalog.looks_like_gene_name(query)
            and (seen["empty"] or seen.get("no_whole_word"))):
        out = _cap(out + "\n" + name_pointer(query))
    return out


@projection
def _project_descriptions(rec, args, kind, query, facts, col):
    """mine_gene_description: the genes, or families, whose description holds the text."""
    rec.query(kind, query=query, search=kind, taxon=args.get("taxon"),
              sort="size_desc,family" if kind == "families" else "gene_id")
    refs = facts.sources(rec)
    if facts.unanswered(rec, refs):
        return
    for cells, held in facts.page():
        src = facts.refs(held, refs)
        if kind == "families":
            family = packets.text(cells["GeneFamily.primaryIdentifier"])
            namespace, version = _family_set(family or "")
            rec.add("family_match", src, locator=family, family=family, namespace=namespace,
                    version=version, size=packets.whole(cells["GeneFamily.size"]),
                    description=cells["GeneFamily.description"], match_fields=["description"])
        else:
            gene_id = packets.text(cells["Gene.primaryIdentifier"])
            rec.add("gene_match", src, locator=gene_id, match_fields=["description"],
                    description=cells["Gene.description"],
                    **records.gene_named(gene_id, organism=f"{cells['Gene.organism.genus'] or ''}"
                                         f" {cells['Gene.organism.species'] or ''}"))
    partial = len(_partial_rows([row for row, _held in facts.items], query, col))
    if partial:
        rec.note("match.part_of_word", f"in {partial:,} of the {len(facts.items):,} matches the "
                 "text occurs only inside a longer word.", "info")
    rec.note("description.automated", "descriptions are transferred from a homolog, whose "
             "species a bracketed name is: candidates, not shown functions.", "info")
    rec.page("family" if kind == "families" else "gene", **facts.paging())


def name_pointer(query):
    """One line for a tool that does not resolve gene names, on a name-like miss."""
    return (f"{query!r} reads as a gene name. This tool does not resolve names; "
            "mine_gene_symbol does (symbols, locus names, synonyms).")


# --- a mine's own keyword search -----------------------------------------------------
SEARCH_PAGE_MAX = 100        # the service returns at most 100 results per request
_BRACKET_RE = re.compile(r"\[[A-Z][a-z]+ [a-z]+\]")
_BRACKET_NOTE = ("A bracketed species in a description ('[Glycine max]') names the "
                 "species of the homolog the description was transferred from, not this "
                 "gene's species: that is the organism column.")


# A search with at most this many results in each mine is read whole, so the mines can be
# compared. A broader one (words are ORed, so 'seed protein' matches every soybean gene and
# protein, 7 million) is read best matches first, SEARCH_STEP from each mine at a time and
# never deeper than KEYWORD_FETCH_MAX: at 100 a request, all of it would take hours.
KEYWORD_WHOLE_MAX = int(os.environ.get("LIS_MCP_MINE_SEARCH_WHOLE_MAX", "10000"))
KEYWORD_FETCH_MAX = int(os.environ.get("LIS_MCP_MINE_SEARCH_MAX", "30000"))
SEARCH_STEP = 500
HOLDERS_BATCH = 25           # records one request looks up in a mine, in two spellings each


def _search_request(mine, params):
    """One page of a mine's keyword search. Returns (doc, error)."""
    url = f"{_service(mine)}/search?" + urllib.parse.urlencode(params)
    try:
        _validate_url(url)
        doc = _get(url, accept="application/json")
    except Exception as e:  # noqa: BLE001
        return None, f"error: {mine} search failed: {type(e).__name__}: {e}"
    if not isinstance(doc, dict) or not doc.get("wasSuccessful", False):
        detail = (doc.get("error") if isinstance(doc, dict) else "") or "no reason given"
        return None, f"error: {mine} rejected the search: {detail}"
    return doc, ""


def _search_row(hit):
    f = hit.get("fields") or {}
    ident = f.get("primaryIdentifier") or f.get("identifier") or f.get("name") or ""
    name = f.get("symbol") or f.get("name") or ""
    organism_name = f.get("organism.name") or f.get("organism.shortName") or ""
    if f.get("strain.identifier"):
        organism_name += f" ({f['strain.identifier']})"
    version = ".".join(v for v in (f.get("assemblyVersion"), f.get("annotationVersion")) if v)
    desc = str(f.get("description") or "")
    # The reply shows the first six; a structured record also takes the rest.
    return [hit.get("type", ""), ident, "" if name == ident else name, organism_name,
            version, desc[:160] + ("…" if len(desc) > 160 else ""),
            desc if len(desc) > 160 else None,
            f.get("organism.name") or f.get("organism.shortName"), f.get("strain.identifier"),
            hit.get("relevance")]


def _search_page(mine, params, keep):
    """One page of a search as ((rows, total hits, facets), error), cached if `keep`."""
    def compute():
        doc, err = _search_request(mine, params)
        if err:
            return (None, err), False
        return (([_search_row(h) for h in doc.get("results") or []],
                 int(doc.get("totalHits") or 0), doc.get("facets") or {}), ""), True
    if not keep:
        return compute()[0]
    return _cached(("search", mine, tuple(sorted(params.items()))), compute)


class _Stream:
    """One mine's results under one organism filter, best match first."""
    def __init__(self, base, organism):
        self.params = dict(base, size=str(SEARCH_PAGE_MAX))
        if organism:
            self.params["facet_organism.shortName"] = organism
        self.rows, self.total, self.failed = [], 0, ""


def _search_mines(plans, base, depth):
    """([_Fetched], broad?) for the search in each (mine, organism filters) of `plans`:
    every result, or when a mine has more than KEYWORD_WHOLE_MAX (`broad`), the first
    `depth` of each stream. The counts by facet are summed over the filters, and are over
    the whole result either way."""
    fetched = []
    for mine, organisms in plans:
        got = _Fetched(mine)
        got.facets, got.total = {}, 0
        got.streams = [_Stream(base, organism) for organism in organisms]
        got.cols = ["type", "identifier", "name", "organism", "version", "description"]
        fetched.append(got)

    def pages(wanted, keep):
        """The [(mine, stream, start)] pages, each mine's FETCH_WORKERS at a time."""
        def of(got):
            mine = [(st, start) for f, st, start in wanted if f is got]
            with ThreadPoolExecutor(max_workers=max(1, FETCH_WORKERS)) as pool:
                return list(zip(mine, pool.map(lambda w: _search_page(
                    got.mine, dict(w[0].params, start=str(w[1])), keep), mine)))
        with ThreadPoolExecutor(max_workers=len(fetched)) as pool:
            return list(zip(fetched, pool.map(of, fetched)))

    for got, answers in pages([(f, st, 0) for f in fetched for st in f.streams], True):
        for (stream, _start), (page, err) in answers:
            if err:
                got.error = got.error or err
                continue
            stream.rows, stream.total, facets = list(page[0]), page[1], page[2]
            got.total += stream.total
            for facet, values in facets.items():
                bucket = got.facets.setdefault(facet, {})
                for value, n in (values or {}).items():
                    bucket[value] = bucket.get(value, 0) + int(n)
    ok = [f for f in fetched if not f.error]
    broad = any(f.total > min(KEYWORD_WHOLE_MAX, KEYWORD_FETCH_MAX) for f in ok)
    for got, answers in pages([(f, st, start) for f in ok for st in f.streams
                               for start in range(SEARCH_PAGE_MAX,
                                                  min(st.total, depth) if broad else st.total,
                                                  SEARCH_PAGE_MAX)], broad):
        for (stream, start), (page, err) in answers:
            if err and not stream.failed:
                stream.failed = f"results from {start:,} on could not be fetched ({err})"
            if not stream.failed:       # what follows a gap would be out of its place
                stream.rows += page[0]
        got.incomplete = next((st.failed for st in got.streams if st.failed), "")
    for got in fetched:
        got.rows = [row for st in got.streams for row in st.rows]
    return fetched, broad


def _rank_hits(fetched, tokens, broad):
    """The mines' hits as one list, best match first: [(row, mines)].

    A mine scores each search against its own index and divides by its best score, so the
    same record scores a little differently in two mines. A result read whole is sorted by
    a record's best score, then type and identifier. A broad one is sorted by a record's
    best place in any mine's list, which reading deeper cannot change, so each page
    continues the last."""
    items = _merge([f for f in fetched if not f.error], tokens, ["type", "identifier"], None,
                   key_cols=(0, 1))
    key, score, place = _row_key(tokens, (0, 1)), {}, {}
    streams = [st for f in fetched if not f.error for st in f.streams]
    for n, stream in enumerate(streams):
        for i, row in enumerate(stream.rows):
            k = key(row)
            score[k] = max(score.get(k, 0), row[9] or 0)
            place[k] = min(place.get(k, (i, n)), (i, n))
    # _merge sorted by type and identifier; a stable sort keeps that order among ties.
    items.sort(key=(lambda it: place[key(it[0])]) if broad else
               (lambda it: -score[key(it[0])]))
    return [([*row[:9], score[key(row)]], held) for row, held in items]


class _Ranked:
    """Where a page of a broad search stands in a result that was not read whole."""
    def __init__(self, items, fetched, depth):
        ok = [f for f in fetched if not f.error]
        streams = [st for f in ok for st in f.streams]
        self.whole = all(len(st.rows) >= st.total for st in streams)
        self.deeper = depth < KEYWORD_FETCH_MAX and not self.whole
        # One mine's own total counts each record once. Two mines' records overlap by a
        # number nobody has counted.
        self.total = None if len(ok) < len(fetched) else (
            len(items) if self.whole else ok[0].total if len(ok) == 1 else None)

    def more(self, facts, end):
        return end < len(facts.items) or self.deeper

    def paging(self, facts):
        end = facts.offset + facts.shown
        return {"total": self.total, "offset": facts.offset, "pageable": True,
                "end": "more" if self.more(facts, end) else
                       "exhausted" if self.whole and self.total is not None else "capped"}


def _find_holders(page, ok, query, category, tokens):
    """([(row, mines)], {mine: records it could not be asked about}): each row of a page
    with every mine it matches the search in. A mine's list was read only so far, so a
    row it does not show is looked up there: the same search, limited to those records."""
    key = _row_key(tokens, (0, 1))
    # Inside parentheses an unclosed quote or bracket would change what is searched.
    askable = query.count('"') % 2 == 0 and query.count("(") == query.count(")")
    jobs, found, unasked = [], {}, Counter()
    for f in ok:
        read = {key(row) for st in f.streams for row in st.rows}
        complete = all(len(st.rows) >= st.total for st in f.streams)
        found[f.mine] = read
        lacking = [] if complete else [row for row, held in page if f.mine not in held]
        names = [row for row in lacking if askable and row[1]]
        unasked[f.mine] += len(lacking) - len(names)
        jobs += [(f.mine, names[i:i + HOLDERS_BATCH])
                 for i in range(0, len(names), HOLDERS_BATCH)]

    def ask(job):
        mine, rows = job
        ids = [i for row in rows for i in [row[1], *(_other_spellings(row[1]) if tokens
                                                     else ())]]
        quoted = " OR ".join('"' + re.sub(r'(["\\])', r"\\\1", i) + '"' for i in ids)
        params = {"q": f"({query}) AND ({quoted})", "size": str(SEARCH_PAGE_MAX), "start": "0"}
        if category:
            params["facet_Category"] = category
        return _search_page(mine, params, True)
    if jobs:
        with ThreadPoolExecutor(max_workers=max(1, FETCH_WORKERS)) as pool:
            for (mine, rows), (got, err) in zip(jobs, pool.map(ask, jobs)):
                hits = {key(row) for row in got[0]} if got else set()
                found[mine] = found[mine] | hits
                if err or got[1] > len(got[0]):
                    unasked[mine] += sum(1 for row in rows if key(row) not in hits)
    return ([(row, held | {m for m, keys in found.items() if key(row) in keys})
             for row, held in page], {m: n for m, n in unasked.items() if n})


def _genus_short_names(genus: str):
    """The organism names a keyword search counts by ('A. hypogaea') for a genus's
    species, from the catalog, or None without one. Matching on the initial alone would
    take other genera's species: legumemine counts 'A. evenia' (Aeschynomene) beside the
    Arachis species."""
    ctl = tools_catalog.controller()
    if ctl is None:
        return None
    return sorted({f"{genus[0]}. {key.split('/')[1]}"
                   for key in (ctl.document.get("taxa") or {})
                   if key.split("/")[0] == genus and "/" in key})


def _keyword_search(args) -> str:
    """What a mine's search box does: InterMine's keyword search over every indexed class
    and field, with the counts by category and organism its results page shows; run in
    legumemine and, for one species or genus, that genus's own mine, each in full, then
    merged.

    Not mine_gene_description's substring match on descriptions. Keyword search matches
    whole words, so a count can differ from the substring count for the same phrase;
    the reply says which one ran. The search can filter only by organism, so a genus
    in legumemine is searched once per species of it."""
    query = (args.get("query") or "").strip()
    if not query:
        return "error: missing 'query' — keywords, a quoted phrase, OR, AND NOT, or dros*."
    genus, species, label, err, unresolved = _taxon_scope(args.get("taxon") or "")
    if err:
        return err
    mines = [MINE]
    other = _genus_mine(genus, "Gene") if genus else ""
    if other:
        mines.append(other)
    elif unresolved:
        return f"error: taxon: {unresolved}"
    category = (args.get("category") or "").strip()
    base = {"q": query}
    if category:
        base["facet_Category"] = category
    notes = []

    def organisms_for(mine):
        if not genus:
            return [None]
        if species:
            return [f"{genus[0]}. {species}"]
        if mine == genus.lower() + "mine":
            return [None]
        names = _genus_short_names(genus)
        if names is None:
            notes.append(f"{mine}'s results are not narrowed to {genus}: without a catalog "
                         "its species cannot be told from other genera's.")
            return [None]
        return names
    scope = ", ".join(x for x in (f"category {category}" if category else "", label) if x)
    title = f"Keyword search{' (' + scope + ')' if scope else ''}"

    plans = [(m, organisms_for(m)) for m in mines]
    tokens = _spelling_tokens({genus} if genus else set())

    def read(depth):
        def compute():
            fetched, broad = _search_mines(plans, base, depth)
            for f in fetched:
                f.broad = broad
            return (fetched, _rank_hits(fetched, tokens, broad)), all(map(_settled, fetched))
        return _merged_result(("search", tuple(mines), query, category, genus, species,
                               depth), compute)

    offset = max(0, int(args.get("offset") or 0))
    size = max(1, min(int(args.get("max_results") or PAGE_MAX), PAGE_MAX))
    depth = SEARCH_STEP
    facts = _Facts()
    facts.mines, facts.view = mines, ["type", "identifier", "name", "organism", "version",
                                      "short", "description", "taxon", "strain", "relevance"]
    result = read(depth)
    if result and result[0][0].broad and offset + size > depth:
        depth = min(-(-(offset + size) // SEARCH_STEP) * SEARCH_STEP,
                    max(SEARCH_STEP, KEYWORD_FETCH_MAX))
        result = read(depth)
    if result is None:
        facts.pending = True
        _project_hits(args, query, category, label, facts, notes)
        return (f"{title} — {query} [mines: {', '.join(mines)}]: STILL FETCHING. This "
                f"result is large and the mines took longer than {TIME_BUDGET:g} s to "
                "return it. The fetch carries on here: make the same call again to get the "
                "result. This is not an empty result and not an error.")
    fetched, items = result
    ok = [f for f in fetched if not f.error]
    counts = []
    for facet, name in (("Category", "by category"), ("organism.shortName", "by organism")):
        per = []
        for f in ok:
            values = (getattr(f, "facets", {}) or {}).get(facet) or {}
            if values:
                per.append((f"{f.mine}: " if len(ok) > 1 else "") + ", ".join(
                    f"{k} {v:,}" for k, v in sorted(values.items(), key=lambda kv: -kv[1])))
        if per:
            counts.append(f"{name} — " + "; ".join(per))
    tail = counts + ["Whole words in any indexed field: 'kinase-like' is another word, so "
                     "this can count fewer than mine_gene_description's substring match."]
    if any(_BRACKET_RE.search(str(row[5])) for row, _held in items):
        tail.append(_BRACKET_NOTE)
    if not items and any(not f.error for f in fetched) and \
            tools_catalog.looks_like_gene_name(query.strip('"')):
        tail.append(name_pointer(query.strip('"')))
    unasked = {}
    if fetched[0].broad and ok:
        out, unasked = _broad_reply(title, query, category, tokens, fetched, items, depth,
                                    offset, size, notes, tail, facts)
    else:
        out = _reply(args, title, query, fetched, items, head_extra=notes, tail_extra=tail,
                     facts=facts, visible=6)
    _project_hits(args, query, category, label, facts, notes, unasked)
    return out


def _broad_reply(title, query, category, tokens, fetched, items, depth, offset, size, notes,
                 tail, facts):
    """(reply, {mine: rows it could not be asked about}): one page of a search too broad
    to read whole, best matches first, each row marked with every mine it matches in."""
    facts.fetched, facts.items, facts.offset = fetched, items, offset
    ranked = facts.ranked = _Ranked(items, fetched, depth)
    ok = [f for f in fetched if not f.error]
    labels = ", ".join(f.mine for f in ok)
    head = _shortfalls(fetched, query)
    if len(ok) > 1:
        head.append("sources — " + "; ".join(f"{f.mine} {f.total:,} result(s)" for f in ok)
                    + ". Too many to compare whole, so how many the mines share is not "
                    "known; 'in' says which of them each row below matches in.")
    head.append(f"Best text matches first; the first {KEYWORD_FETCH_MAX:,} of a mine's list "
                "can be paged. Words are ORed: a quoted phrase or AND matches fewer.")
    head += notes
    if offset >= len(items):
        return (f"{title} — {query} [mine{'s' * (len(ok) > 1)}: {labels}]: no rows at "
                f"offset={offset}; {len(items):,} row(s) can be paged.\n" + "\n".join(head),
                {})
    page, unasked, fits = items[offset:offset + size], {}, 0
    if len(ok) > 1:
        # Look up only rows that will be shown.
        used = 0
        for fits, (row, _held) in enumerate(page, 1):
            used += len(" | ".join("" if v is None else str(v) for v in row[:6])) + 3
            if used > ROW_BUDGET:
                break
        page, unasked = _find_holders(page[:fits], ok, query, category, tokens)
        for mine, n in unasked.items():
            head.append(f"NOT CHECKED — whether {n} row(s) below also match in {mine}: a row "
                        f"not marked {mine} is unverified there, not absent.")
        facts.items = items[:offset] + page + items[offset + len(page):]
    cols = list(ok[0].cols) + ["in"] * (len(ok) > 1)
    rows = [list(row[:6]) + (["both" if len(held) == len(ok) else ", ".join(sorted(held))]
                             if len(ok) > 1 else []) for row, held in page]
    out = _render(title, labels, query, rows, cols, ranked.total, size, offset=offset,
                  pageable=True, size_max=PAGE_MAX, facts=facts,
                  more=ranked.more(facts, offset + len(page)))
    if len(ok) > 1:
        out = out.replace(f"[mine: {labels}]", f"[mines: {labels}]", 1)
    first, _sep, rest = out.partition("\n")
    return _cap("\n".join([first, *head, rest]) + "\n\n" + "\n".join(tail)), unasked


@projection
def _project_hits(rec, args, query, category, label, facts, notes, unasked=None):
    """mine_search: one record per hit, and each mine's counts over its whole result."""
    rec.query("keyword", query=query, category=category, taxon=label or args.get("taxon"),
              sort="relevance_desc" if facts.ranked else "relevance_desc,category,identifier")
    refs = facts.sources(rec)
    if facts.unanswered(rec, refs):
        return
    for text in notes:
        rec.note("scope.not_narrowed", text)
    if facts.ranked and facts.ranked.total is None and len(facts.fetched) > 1:
        rec.note("overlap.not_counted", "the mines' results are too many to compare whole, so "
                 "how many they share, and the total of distinct records, are not known.",
                 "info")
    for mine, n in (unasked or {}).items():
        rec.partial = True
        rec.note("membership.not_checked", f"{n} record(s) could not be looked up in {mine}: "
                 "without its source_ref, unverified there, not absent.", source=refs[mine],
                 retryable=True)
    for f in facts.fetched:
        for facet, dimension in (("Category", "category"), ("organism.shortName", "organism")):
            values = (getattr(f, "facets", {}) or {}).get(facet) or {}
            rec.facets += [{"dimension": dimension, "label": str(value), "count": int(n),
                            "scope": f.mine, "unit": "hit", "source_refs": [refs[f.mine]]}
                           for value, n in sorted(values.items(), key=lambda kv: -kv[1])
                           if str(value).strip() and not f.error]
    for cells, held in facts.page():
        attributes = [packets.native(name, value) for name, value in (
            ("description", cells["description"] or cells["short"]),
            ("version", cells["version"]), ("strain.identifier", cells["strain"])) if value]
        rec.add("keyword_hit", facts.refs(held, refs), locator=cells["identifier"] or None,
                category=cells["type"], native_id=cells["identifier"], label=cells["name"],
                taxon=records.taxon(cells["taxon"]), attributes=attributes, matched_fields=[],
                score=packets.number(cells["relevance"]), gaps={"matched_fields": "not_available"})
    rec.page("hit", **facts.paging())


# A trait search is a substring match on the mine's own trait names, and those are often
# abbreviations or breeding codes ('SCN', 'R8') where an agent types a phrase. A miss lists
# the mine's actual names that share a word with the query, and the most common ones, so
# the next call can use one: the vocabulary, not a guess at what was meant. The names
# come from the whole trait column (a few thousand rows in the largest mine), counted
# here, so each count is the QTLs or associations the name has.
TRAIT_NAMES_SHOWN = 30
_WORDS = re.compile(r"[a-z0-9]+")


def _trait_names(mine, root):
    """([(trait name, rows)], error): every trait name `root` rows carry in this mine,
    with how many rows carry it, most first."""
    def compute():
        got = _fetch_all(mine, [f"{root}.trait.name", f"{root}.id"], [], None)
        if got.error or got.incomplete:
            return (None, got.error or got.incomplete), False
        counts = Counter(str(r[0]) for r in got.rows if r and r[0])
        return (sorted(counts.items(), key=lambda x: (-x[1], x[0].lower())), None), True

    return _cached(("trait-names", mine, root), compute)


def _shared_start(a, b):
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _trait_candidates(query, items):
    """Trait names sharing a word with the query, most shared words first: two words
    share when both have 4+ letters and start alike for 5 letters, or the whole of the
    shorter one ('flowering' and 'flower', not 'cyst' and 'Cys')."""
    words = [w for w in _WORDS.findall(query.lower()) if len(w) >= 4]

    def shared(name):
        toks = [t for t in _WORDS.findall(name.lower()) if len(t) >= 4]
        return sum(any(_shared_start(w, t) >= min(5, len(w), len(t)) for t in toks)
                   for w in words)

    scored = [(shared(n), n, c) for n, c in items]
    return [(n, c) for k, n, c in sorted(scored, key=lambda x: (-x[0], -x[2], x[1].lower()))
            if k]


def _trait_miss(root, title, unit, facts):
    """on_empty hook for mine_trait's QTL and GWAS queries: the miss, then the mine's trait vocabulary --
    the names that share a word with the query, and the most common names, since the
    mine's name for a trait is often a short form that shares no word with it."""
    def hook(mine, subject):
        head = f"{title} — {subject} [mine: {mine}]: no trait name contains {subject!r}."
        items, err = _trait_names(mine, root)
        facts.suggested[mine] = ([], err)
        if err:
            return head + f" Listing {mine}'s trait names failed ({err})."
        if not items:
            return head + f" {mine} holds no {unit} for any trait."
        hits = _trait_candidates(subject, items)[:TRAIT_NAMES_SHOWN]
        lines = [head]
        if hits:
            lines.append(f"{mine}'s trait names sharing a word with it, most shared words "
                         f"first ({unit} each):")
            lines += [f"  {name} ({n:,})" for name, n in hits]
        else:
            lines.append(f"None of {mine}'s {len(items):,} trait names shares a word with it.")
        common = [(n, c) for n, c in items if (n, c) not in hits][:TRAIT_NAMES_SHOWN]
        facts.suggested[mine] = ([(n, c, "shares a word with the query") for n, c in hits]
                                 + [(n, c, "among the mine's most common trait names")
                                    for n, c in common], None)
        lines.append(f"Most common of its {len(items):,} trait names ({unit} each): "
                     + ", ".join(f"{name} ({n:,})" for name, n in common))
        return "\n".join(lines)
    return hook


MARKER_BATCH = 200      # marker names per position query, at most
MARKER_BATCH_CHARS = 5000   # and their encoded length: GlycineMine answers 414 (URI Too
                            # Long) past about 8 kB of query URL; 250 names reach 9 kB


def _name_batches(names, size=None, chars=None):
    """Split names into ONE OF batches of at most `size` names whose <value> elements,
    URL-encoded, stay under `chars`. A name longer than `chars` gets a batch of its own."""
    size = size or MARKER_BATCH
    chars = chars or MARKER_BATCH_CHARS
    batch, used = [], 0
    for name in names:
        cost = len(urllib.parse.quote(f"<value>{escape(name)}</value>", safe=""))
        if batch and (len(batch) >= size or used + cost > chars):
            yield batch
            batch, used = [], 0
        batch.append(name)
        used += cost
    if batch:
        yield batch


def _chromosome_number(contig):
    """(number, label) for a chromosome ID ('glyma.Wm82.gnm4.Gm16' -> (16, 'Gm16')), or
    None for a scaffold or anything else without a trailing number."""
    label = str(contig or "").rsplit(".", 1)[-1]
    if re.search(r"scaf|contig|unplaced|^sc|^un", label, re.IGNORECASE):
        return None
    m = re.search(r"(?:^|chr|gm|lg|ch)0*(\d+)$", label, re.IGNORECASE)
    return (int(m.group(1)), label) if m else None


def _marker_chromosomes(args, markers, contigs=None):
    """{marker: {chromosome number: label}} from the mine's marker positions, over every
    assembly that places the marker. -> (positions, failure text or ""). `contigs` collects
    {marker: {full contig IDs}}."""
    found, failure = {}, ""
    scoped = {k: v for k, v in args.items() if k in ("taxon", "genus")}
    names = sorted(markers)
    for batch in _name_batches(names):
        rows = []
        text = _execute({**scoped, "marker": f"{len(names)} marker(s)"}, "Marker positions",
                        ["GeneticMarker.name", "GeneticMarker.chromosome.primaryIdentifier"],
                        [("GeneticMarker.name", "ONE OF", batch)],
                        assembly_col=None, subject_key="marker", require_taxon=True,
                        on_empty=_empty_hook({}, "Marker positions"), sink=rows)
        if _unsettled(text):
            failure = text
        for row in rows:
            chrom = _chromosome_number(row[1]) if len(row) > 1 else None
            if contigs is not None and len(row) > 1 and row[0] and row[1]:
                contigs.setdefault(str(row[0]), set()).add(str(row[1]))
            if row and row[0] and chrom:
                found.setdefault(str(row[0]), {}).setdefault(chrom[0], chrom[1])
    return found, failure


def _linkage_group_placement(args, facts):
    """Footer for mine_trait's QTLs: each linkage group placed on chromosomes by its QTLs'
    markers. Column 6 is QTL.linkageGroup.primaryIdentifier (map:group) and column 7
    QTL.markerNames ('a|b'), fixed by the view below."""
    def footer(rows):
        groups = OrderedDict()                  # map:group -> {marker names}
        for row in rows:
            group = str((row[6] if len(row) > 6 else "") or (row[2] if len(row) > 2 else ""))
            markers = [m for m in str((row[7] if len(row) > 7 else "") or "").split("|") if m]
            if group:
                groups.setdefault(group, set()).update(markers)
        markers = {m for ms in groups.values() for m in ms}
        if not markers:
            return ""
        contigs = {}
        placed, failure = _marker_chromosomes(args, markers, contigs)
        facts.positions = (contigs, failure)
        if failure and not placed:
            return ("Linkage groups NOT placed on chromosomes: the marker positions could "
                    f"not be read ({failure[:200]}).")
        lines = ["Linkage groups placed on chromosomes by their QTLs' markers (the "
                 "markers' positions in this mine; the mine records no group-to-chromosome "
                 "link itself, so this is derived, and counts are shown):"]
        for group, names in groups.items():
            counts, labels = Counter(), {}
            for name in names:
                for number, label in placed.get(name, {}).items():
                    counts[number] += 1
                    labels.setdefault(number, label)
            have = sum(1 for n in names if placed.get(n))
            if not counts:
                lines.append(f"  {group} → not placed (none of its {len(names)} marker(s) "
                             "has a position)")
                continue
            ranked = sorted(counts.items(), key=lambda kv: (-kv[1], labels[kv[0]]))
            share = f"{have} of {len(names)} marker(s) placed"
            if len(ranked) == 1:
                lines.append(f"  {group} → {labels[ranked[0][0]]} ({share})")
            else:
                split = ", ".join(f"{labels[n]} ({c})" for n, c in ranked)
                lines.append(f"  {group} → split: {split} ({share})")
        if failure:
            lines.append(f"  Some marker positions could not be read: {failure[:200]}")
        lines.append("A marker's position: mine_marker_position(marker=...).")
        return "\n".join(lines)
    return footer


def _trait_qtls(args, facts) -> str:
    """Trait -> QTLs, with each linkage group placed on chromosomes by its QTLs' markers.
    Per-species mine only (see _plan's require_taxon)."""
    return _execute(
        args, "QTLs",
        ["QTL.trait.name", "QTL.name", "QTL.linkageGroup.name", "QTL.lod",
         "QTL.markerR2", "QTL.qtlStudy.primaryIdentifier",
         "QTL.linkageGroup.primaryIdentifier", "QTL.markerNames"],
        [("QTL.trait.name", "CONTAINS", (args.get("trait") or "").strip())],
        assembly_col=None, subject_key="trait", require_taxon=True,
        subject_hint="a trait name or part of one", footer=_linkage_group_placement(args, facts),
        on_empty=_trait_miss("QTL", "QTLs", "QTLs", facts), facts=facts)


def _catalog_gwas_ids():
    """Ids of every gwas collection in the catalog, or None when none is loaded."""
    with _MINES_LOCK:
        if ("gwas", _epoch()) in _KNOWN:
            return _KNOWN["gwas", _epoch()]
    ctl = tools_catalog.controller()
    ids = None
    if ctl is not None:
        ids = {c["id"] for c in ctl.collections if c.get("type") == "gwas" and c.get("id")}
    with _MINES_LOCK:
        _KNOWN["gwas", _epoch()] = ids
    return ids


def _gwas_bridge(rows) -> str:
    """Tell the caller the study identifiers they are holding are lis_files handles.

    The mine's `gwas.primaryIdentifier` and the Data Store's gwas/ collection names are
    the same strings, so the association result and the underlying data are one call
    apart — but only if someone says so. Where the catalog is loaded each identifier is
    CHECKED against it, so a present one is stated as fact and an absent one is not
    claimed at all."""
    # Column 3 is GWASResult.gwas.primaryIdentifier — fixed by the view above.
    studies = sorted({str(r[3]) for r in rows if len(r) > 3 and r[3]})
    if not studies:
        return ""
    known = _catalog_gwas_ids()
    if known is None:
        return ("The study identifier(s) above (" + ", ".join(studies[:5])
                + (f", +{len(studies) - 5} more" if len(studies) > 5 else "") + ") are "
                "formatted like LIS Data Store gwas/ collection names, so "
                f"lis_files(collection={studies[0]!r}) may reach the underlying data. "
                "Not verified — no catalog is loaded.")
    present = [x for x in studies if x in known]
    missing = [x for x in studies if x not in known]
    lines = []
    if present:
        lines.append("These studies ARE LIS Data Store gwas/ collections — pass the "
                     "identifier to lis_files for the underlying data:")
        lines += [f"  lis_files(collection={x!r})" for x in present[:10]]
        if len(present) > 10:
            lines.append(f"  ... and {len(present) - 10} more")
    if missing:
        lines.append("No gwas/ collection in the catalog is named "
                     + ", ".join(repr(x) for x in missing[:5])
                     + (f" (+{len(missing) - 5} more)" if len(missing) > 5 else "")
                     + " — the mine holds the result, the Data Store does not hold the "
                       "study files.")
    return "\n".join(lines)


def _trait_gwas(args, facts) -> str:
    """Trait -> GWAS associations, most significant first. Per-species mine only.

    The gwas identifiers match the Data Store's gwas/ collection names exactly (e.g.
    mixed.gwas.Bandillo_Jarquin_2015), so lis_files can serve the underlying data —
    `_gwas_bridge` puts that in the output, where the caller is holding the values."""
    return _execute(
        args, "GWAS associations",
        ["GWASResult.trait.name", "GWASResult.markerName", "GWASResult.pValue",
         "GWASResult.gwas.primaryIdentifier"],
        [("GWASResult.trait.name", "CONTAINS", (args.get("trait") or "").strip())],
        sort="GWASResult.pValue asc", assembly_col=None, subject_key="trait",
        require_taxon=True, footer=_gwas_bridge,
        subject_hint="a trait name or part of one",
        on_empty=_trait_miss("GWASResult", "GWAS associations", "associations", facts),
        facts=facts)


_TRAIT_KINDS = {"qtl": ("QTLs", _trait_qtls), "gwas": ("GWAS", _trait_gwas)}


def _mine_trait(args) -> str:
    """A trait's QTLs and GWAS associations, both by default: a question about a trait's
    genetics usually wants both, and the two queries share their arguments, their
    genus-mine routing and their trait-name fallback. Each section pages on its own, so
    with both shown a continuation names its kind."""
    kind = (args.get("kind") or "").strip().lower()
    if kind and kind not in _TRAIT_KINDS:
        return f"error: 'kind' must be 'qtl' or 'gwas', or omitted for both (got {kind!r})."
    facts = {k: _Facts() for k in ([kind] if kind else _TRAIT_KINDS)}
    if kind:
        out = _TRAIT_KINDS[kind][1](args, facts[kind])
        _project_trait(args, kind, facts)
        return out
    with ThreadPoolExecutor(max_workers=2) as pool:
        outs = list(pool.map(lambda k: _TRAIT_KINDS[k][1](args, facts[k]), _TRAIT_KINDS))
    _project_trait(args, "both", facts)
    errors = [o for o in outs if o.startswith("error")]
    if len(errors) == len(outs):
        # The same argument problem (no taxon, no genus mine) fails both alike.
        return errors[0] if len(set(errors)) == 1 else "\n\n".join(errors)
    sections = []
    for (k, (label, _fn)), out in zip(_TRAIT_KINDS.items(), outs):
        out = out.replace("continue with offset=", f"continue with kind='{k}', offset=")
        if out.startswith("error"):
            out = f"{label} could not be read (the other section stands): " + out[len("error: "):]
        sections.append(out)
    # A failed section goes last, so the reply does not open as an error.
    sections.sort(key=lambda text: " could not be read " in text[:60])
    return "\n\n".join(sections)


def _contig_assembly(contig):
    """'<abbrev>.<strain>.gnmN' of a full contig ID, else None."""
    match = lis_ids.CONTIG_GENOME.match(str(contig or ""))
    return match.group(1) if match else None


def _named_trait(label):
    """A mine's trait: a name, with no ontology term beside it."""
    return {"label": label, "accession": None, "relation": None, "relation_id": None,
            "quality": None, "quality_id": None}


def _add_qtl(rec, src, cells, facts):
    study = packets.text(cells["QTL.qtlStudy.primaryIdentifier"])
    markers = [m for m in str(cells["QTL.markerNames"] or "").split("|") if m]
    on = OrderedDict()                              # contig -> the QTL's markers placed on it
    contigs, failure = facts.positions
    for marker in markers:
        for contig in sorted(contigs.get(marker, ())):
            on.setdefault(contig, []).append(marker)
    rec.add("qtl", src, locator=f"{study or ''} {cells['QTL.name']}".strip(), study=study,
            trait=_named_trait(cells["QTL.trait.name"]), name=cells["QTL.name"],
            linkage_group=packets.text(cells["QTL.linkageGroup.name"]),
            group_id=packets.text(cells["QTL.linkageGroup.primaryIdentifier"]),
            markers=markers, lod=packets.quantity(cells["QTL.lod"]),
            marker_r2=packets.quantity(cells["QTL.markerR2"]),
            placements=[{"assembly": _contig_assembly(contig), "contig": contig,
                         "markers": names, "basis": "positions of the QTL's own markers"}
                        for contig, names in on.items()], citations=[],
            gaps={"citations": "not_available", "population": "not_available",
                  "taxon": "not_available",
                  **({"markers": "not_available"} if not markers else {}),
                  **({"placements": "failed" if failure else "not_available"}
                     if not on else {})})


def _add_association(rec, src, cells, known):
    study = packets.text(cells["GWASResult.gwas.primaryIdentifier"])
    p_value = packets.quantity(cells["GWASResult.pValue"])
    odd = p_value and p_value["value"] is not None and not 0 <= p_value["value"] <= 1
    if odd:
        p_value["value"] = None                     # not a p-value: kept as written only
    ref = rec.add("gwas", src, locator=f"{study or ''} {cells['GWASResult.markerName']}".strip(),
                  study=study, marker=cells["GWASResult.markerName"], p_value=p_value,
                  trait=_named_trait(cells["GWASResult.trait.name"]),
                  collection=study if study in (known or ()) else None, citations=[],
                  gaps={"citations": "not_available"})
    if odd:
        rec.note("value.out_of_range", "the mine's p-value is outside 0 to 1: read its raw "
                 "text with care.", record=ref)


@projection
def _project_trait(rec, args, mode, facts_by_kind):
    """mine_trait: a section per kind asked, each with its own page, sources and state."""
    rec.query(mode, kind=None if mode == "both" else mode, trait=args.get("trait"),
              taxon=args.get("taxon"), sort={"qtl": "trait,name", "gwas": "p_value"}.get(
                  mode, "qtl: trait,name; gwas: p_value"))
    if all(f.pending for f in facts_by_kind.values()):
        rec.pending = True
    refused = [f.error for f in facts_by_kind.values() if f.error]
    if len(refused) == len(facts_by_kind):
        rec.refuse("coverage.no_mine", refused[0])
        return
    declared = {}
    for facts in facts_by_kind.values():
        declared.update(facts.sources(rec))
    known = _catalog_gwas_ids()
    genus, species, _label, _err, _unresolved = _taxon_scope(args.get("taxon") or "")
    for kind, facts in facts_by_kind.items():
        refs = [declared[f.mine] for f in facts.fetched] or \
            [declared[m] for m in facts.mines if m in declared]
        read = [f for f in facts.fetched if not f.error]
        gap = any(f.incomplete for f in read) or bool(facts.positions[1])
        suggestions = []
        for mine, (names, err) in facts.suggested.items():
            if err:
                rec.partial = gap = True
                rec.note("vocabulary.not_read", f"{mine}'s trait names could not be listed.",
                         source=declared[mine], retryable=True)
            suggestions += [{"label": name, "count": n, "basis": basis,
                             "source_refs": [declared[mine]]} for name, n, basis in names]
        if facts.error:
            rec.partial = True
            rec.note("coverage.no_data" if not facts.covered else "section.failed",
                     f"{kind}: {facts.error.removeprefix('error: ')}")
            mine = genus.lower() + "mine"
            refs = [declared.get(mine) or rec.source(
                records.MINES, mine, state="not_checked", required=False,
                reason=f"{kind} data was not read")]
            declared[mine] = refs[0]
        section = {"section": kind, "source_refs": refs, "suggestions": suggestions,
                   "state": "not_checked" if facts.error or facts.pending else
                   "failed" if not read else
                   "partial" if gap or len(read) < len(facts.fetched) else "answered",
                   "paging": None}
        rec.sections.append(section)
        if not read:
            continue
        section["paging"] = {"unit": "qtl" if kind == "qtl" else "association",
                             "snapshot": None, **facts.paging()}
        if facts.positions[1]:
            rec.partial = True
            rec.note("placements.not_read", "some marker positions could not be read, so a QTL "
                     "without a placement is unplaced only as far as was checked.",
                     retryable=True)
        for cells, held in facts.page():
            src = facts.refs(held, declared)
            if kind == "qtl":
                _add_qtl(rec, src, cells, facts)
            else:
                _add_association(rec, src, cells, known)
    if species:
        rec.note("taxon.genus_wide", f"this data is held for the genus {genus} and is not "
                 "filtered by species: the study names what was mapped.", "info")


def _marker_position(args) -> str:
    """Marker -> physical position on every assembly that carries it.

    Multi-assembly output is the point: a breeder needs the coordinate on THEIR reference,
    and one marker sits at a different position in each (gnm1/gnm2/gnm4 all differ)."""
    facts = _Facts()
    out = _execute(
        args, "Marker positions",
        ["GeneticMarker.name", "GeneticMarker.type",
         "GeneticMarker.chromosome.primaryIdentifier",
         "GeneticMarker.chromosomeLocation.start", "GeneticMarker.chromosomeLocation.end"],
        [("GeneticMarker", "LOOKUP", (args.get("marker") or "").strip())],
        assembly_col=None, subject_key="marker", require_taxon=True,
        subject_hint="a marker name as the mine lists it", facts=facts)
    _project_positions(args, facts)
    return out


@projection
def _project_positions(rec, args, facts):
    """mine_marker_position: one placement per assembly that carries the marker."""
    marker = (args.get("marker") or "").strip()
    rec.query("marker", marker=marker, taxon=args.get("taxon"), sort="mine_columns")
    refs = facts.sources(rec)
    if facts.unanswered(rec, refs):
        return
    names = {f.mine: [str(row[0]) for row, held in facts.items if f.mine in held and row[0]]
             for f in facts.fetched}
    rec.resolve(0, marker, [attempt("id", "failed" if f.error else "hit" if names[f.mine] else
                                    "miss", refs[f.mine], names[f.mine]) for f in facts.fetched],
                [n for found in names.values() for n in found])
    for cells, held in facts.page():
        src = facts.refs(held, refs)
        contig = packets.text(cells["GeneticMarker.chromosome.primaryIdentifier"])
        start, end = (cells[f"GeneticMarker.chromosomeLocation.{k}"] for k in ("start", "end"))
        assembly = _contig_assembly(contig)
        low, high = packets.whole(start), packets.whole(end)
        located = bool(assembly and contig and low and high and low <= high)
        name = packets.text(cells["GeneticMarker.name"])
        rec.add("placement", src, locator=f"{name} {contig or ''}".strip(), marker=name,
                marker_type=packets.text(cells["GeneticMarker.type"]),
                taxon=assembly and records.abbreviation_taxon(assembly.split(".")[0]),
                assembly=assembly, chromosome_id=contig,
                location=packets.interval("reported", assembly=assembly, contig=contig,
                                          start=low, end=high, sources=src) if located else
                packets.interval("missing"), gaps={} if located else
                {"location": "not_available"}, raw_start=packets.text(start),
                raw_end=packets.text(end))
    rec.page("placement", **facts.paging())


# --- registry -------------------------------------------------------------------------
# Every mine tool answers from every mine that covers its subject: legumemine, and the
# subject genus's own mine where one exists and holds the data (see _plan). 'taxon' names
# the species or genus asked about: it filters the rows and brings in its genus mine.
# There is no 'mine' argument: routing follows the subject. Results are fetched whole,
# merged with each row's source, and paged with 'offset'.
_MINE_ARGS = {
    "taxon": {"type": "string",
              "description": "The species or genus asked about: Latin name, common name or "
                             "abbreviation ('Arachis hypogaea', 'peanut', 'arahy'). Keeps "
                             "only its rows, and adds its genus's own mine to legumemine."},
}
_PAGE_ARGS = {
    "max_results": {"type": "integer",
                    "description": "Rows per page, 1-500 (default as many as fit)."},
    "offset": {"type": "integer",
               "description": "Rows of the merged result to skip; the reply names the "
                              "offset that continues it."},
}
_GENE_ARG = {
    "gene": {"type": "string",
             "description": "Gene ID: a bare name, or fully qualified as "
                                     "<abbrev>.<strain>.gnmN.annN.<name>."},
    **_MINE_ARGS,
    **_PAGE_ARGS,
}
_ASSEMBLY_ARGS = {
    "assembly": {"type": "string",
                 "description": "Only the gene's copy on this assembly, e.g. 'gnm4': a bare "
                                "name matches every assembly that has it."},
    "annotation": {"type": "string",
                   "description": "Only the gene's copy in this annotation, e.g. 'ann1'."},
}


_TAXON_ARG = {
    "taxon": {"type": "string",
              "description": "The species or genus asked about: Latin name, common name or "
                             "abbreviation ('Glycine max', 'soybean', 'glyma'). Its genus "
                             "mine answers; this data is in no other."},
    **_PAGE_ARGS,
}


# What every merged mine tool needs the model to do, placed right after the tool's first
# sentence so it is read before the detail: pass taxon (the most common miss: without it
# only legumemine answers), and report each mine. The reply explains its own markers
# (sources —, PARTIAL RESULTS, INCOMPLETE, STILL FETCHING), so they are not glossed here.
_TAXON_NOTE = (
    "Give taxon for one species or genus: it adds that genus's mine, where most locus "
    "names live (else only legumemine answers). Report what each mine holds; PARTIAL "
    "RESULTS means a mine failed: unverified, not absent.")
# Which mine holds what, only on the tools it concerns. The ID spelling note goes only on
# the tools whose rows list genus-mine IDs: a per-gene reply already says "<mine> spells
# <gene> as <ID>" when a mine spells the gene it was given differently.
_ID_SPELLING_NOTE = (
    "A genus mine may spell gene IDs differently (ArachisMine writes …annN.<rest> for the "
    "Data Store's …annN.<Prefix>.<rest>).")
_EXPRESSION_NOTE = (
    "Expression is in legumemine and most genus mines, but not lupinusmine, "
    "aeschynomenemine or lensmine.")
_SYMBOL_NOTE = ("Curated symbols are in legumemine and, of the genus mines, only "
                "glycinemine.")
_BREEDING_NOTE = ("legumemine spans every legume but holds no QTL, GWAS or markers; those "
                  "are in genus mines.")
# Per-gene tools also say which empty result they mean.
_PER_GENE_NOTE = (
    "A bare gene name matches every assembly that has it: read the assembly column and "
    "pass assembly to pick one. 'no gene matching X' means a wrong ID, assembly or "
    "species; 'X exists … but has no <kind> there' is a real absence for that gene.")
# The breeding tools: genus mines only.
_GENUS_ONLY_NOTE = (
    "Needs taxon: QTL, GWAS and marker data exist only in genus mines (arachismine, "
    "glycinemine, phaseolusmine, vignamine). Other genera, with a mine or without, are "
    "reported as such; their data, if any, is in the Data Store (lis_find). PARTIAL "
    "RESULTS means a mine failed: unverified, not absent.")
# (after the first sentence, at the end) for each tool; the default is a per-gene tool.
_GENE_NOTES = ((_TAXON_NOTE,), (_PER_GENE_NOTE,))
_DESCRIPTION_NOTES = {
    "mine_trait": ((), (_GENUS_ONLY_NOTE,)),
    "mine_marker_position": ((), (_GENUS_ONLY_NOTE,)),
    "mine_search": ((_TAXON_NOTE,), (_BREEDING_NOTE, _ID_SPELLING_NOTE)),
    "mine_gene_description": ((_TAXON_NOTE,), (_ID_SPELLING_NOTE,)),
    "mine_gene_symbol": ((_TAXON_NOTE,), (_SYMBOL_NOTE, _ID_SPELLING_NOTE)),
    "mine_gene": ((_TAXON_NOTE,), (_PER_GENE_NOTE, _EXPRESSION_NOTE)),
}


def _with_notes(description, early, late):
    """The tool's first sentence, then the early notes, its own detail, the late notes."""
    cut = description.find(". ")
    first, rest = ((description[:cut + 1], description[cut + 2:]) if cut >= 0
                   else (description, ""))
    return " ".join(x for x in (first, *early, rest, *late) if x)


def _mk(name, description, props, sync_fn, required=("gene",)):
    early, late = _DESCRIPTION_NOTES.get(name, _GENE_NOTES)
    description = _with_notes(description, early, late)

    async def run(a, _f=sync_fn):
        return await asyncio.to_thread(_f, a)
    # Every mine tool queries only the LIS mines (and, to resolve ids, the Data Store),
    # so all are closed-world: MCP openWorldHint false.
    return Tool(name=name, description=description, read_only=True, run=run,
                open_world=False,
                parameters={"type": "object", "properties": props,
                            "required": list(required), "additionalProperties": False})


def mine_tools() -> list:
    """Read-only, per-question tools over a LIS InterMine instance."""
    return [
        _mk("mine_gene",
            "One gene's mine records, by about: 'families' (legume.fam3 and legfed_v1_0 "
            "assignments, with family size and description), 'ontology' (GO and other "
            "terms: ID, name, ontology), 'proteins' (identifier, length in aa, molecular "
            "weight), 'expression' (values across samples, highest first, with sample, "
            "study and the study's unit) or 'pangenes' (the same gene in the genus's other "
            "accessions). Families hold paralogs: membership is homology, not orthology. Each expression study "
            "carries one unit, set by how LIS processed it, which can differ from the paper: compare values only within one "
            "study ('source' restricts to one). For a protein's sequence, use lis_gene's "
            "read_region call.",
            {**_GENE_ARG,
             "about": {"type": "string",
                       "enum": ["families", "ontology", "proteins", "expression",
                                "pangenes"],
                       "description": "Which records: families, ontology, proteins, "
                                      "expression or pangenes."},
             **_ASSEMBLY_ARGS,
             "source": {"type": "string",
                        "description": "With about='expression': one expression study "
                                       "(the source identifier a previous result shows)."}},
            _mine_gene, required=("gene", "about")),
        _mk("mine_gene_symbol",
            "A legume gene name (symbol, locus name, synonym) to its gene IDs; the other "
            "gene "
            "tools match identifiers, not names. Every route runs: symbol records "
            "(the catalog's curated symbols, species-prefixed, and every mine's, with "
            "full name, synopsis and DOIs); the mines' identifier lookup (IDs, names, "
            "synonyms, as a mine's list upload matches them); and, with a species "
            "taxon, the name with that species' symbol prefix. The reply opens with "
            "each gene found and the routes behind it, and places each on its strain's "
            "other annotations (same name or synonym file), since a synonym may sit "
            "on one assembly only. A synonym is not a curated assignment: a gene "
            "reached by a synonym alone is shown with any symbol it carries under "
            "another name, so the two can be weighed. Longer symbols holding the name "
            "as a part (GmPHT1-4 for GmPHT1) are listed apart. A curated symbol's whole "
            "record (traits, confidence, references) is lis_gene_function's.",
            {"symbol": {"type": "string",
                        "description": "Gene symbol or other gene name, as written. "
                                       "Case-insensitive, exact."},
             **_MINE_ARGS,
             **_PAGE_ARGS},
            _gene_symbol, required=("symbol",)),
        _mk("mine_gene_family_members",
            "A gene family's members across legumes, given a gene or a family. taxon "
            "keeps one species' or genus's members, member_assembly/member_annotation "
            "one genome's; assembly/annotation pick the gene's own copy. Members are "
            "homologs, paralogs included: not an orthology call. For one annotation's "
            "members with loci, a family selector in lis_gene is faster.",
            {"gene": {"type": "string", "description": "Gene ID, bare or fully qualified."},
             "family": {"type": "string",
                        "description": "Gene family identifier (legume.fam3 or legfed_v1_0), as "
                                       "mine_gene about='families' prints it. "
                                       "Skips the gene->family step."},
             **_MINE_ARGS,
             **_PAGE_ARGS,
             "member_assembly": {"type": "string",
                                 "description": "Only list members on this assembly "
                                                "version, e.g. 'gnm2'. Versions repeat "
                                                "across species, so pair it with "
                                                "'taxon'."},
             "member_annotation": {"type": "string",
                                   "description": "Only list members from this "
                                                  "annotation version, e.g. 'ann1'."},
             **_ASSEMBLY_ARGS},
            _gene_family_members, required=()),
        _mk("mine_gene_description",
            "From description text to genes: genes, or with search='families' gene families, "
            "whose description contains a phrase as a substring, so it also matches "
            "inside longer words (a '-like' form included). Use full product names, "
            "not abbreviations; the reply names the longer words a phrase occurs only "
            "inside ('CDT1' for 'Dt1'), with row counts, without judging them. With "
            "taxon, families are those with members in it; families come largest "
            "first. Descriptions only, never IDs: a gene name that no description "
            "holds as a whole word gets a pointer to mine_gene_symbol. Descriptions "
            "are transferred from homologs, so a hit is a candidate, and close "
            "paralogs share them; literature-curated functions are lis_gene_function's.",
            {"query": {"type": "string",
                       "description": "Description text, matched case-insensitively as a "
                                      "substring. Use full "
                                      "product names, not abbreviations."},
             "search": {"type": "string", "enum": ["genes", "families"],
                        "description": "'genes' (default) or 'families'."},
             **_MINE_ARGS,
             **_PAGE_ARGS},
            _gene_search, required=("query",)),
        _mk("mine_search",
            "A mine's own keyword search, as its search box runs it: whole words in "
            "every indexed class and field (genes, proteins, families, QTL, ontology "
            "terms…), with quoted phrases, OR, AND NOT and a trailing *. A phrase does "
            "not match inside a longer word, so its counts differ from "
            "mine_gene_description's substring match. Unquoted words are ORed: 'seed "
            "protein' matches every record with either word, millions; quote or AND them. "
            "Rows come best text match first (rarer words, shorter fields), which is no "
            "evidence of function. Gives each mine's total and counts by "
            "category and organism, as a mine's results page does; category narrows "
            "to one of them.",
            {"query": {"type": "string",
                       "description": "Keywords: a quoted phrase, OR, AND NOT, or a "
                                      "trailing *."},
             **_MINE_ARGS,
             "category": {"type": "string",
                          "description": "One category from the counts, e.g. 'Gene', "
                                         "'Protein', 'GeneFamily', 'QTL'."},
             **_PAGE_ARGS},
            _keyword_search, required=("query",)),
        _mk("mine_trait",
            "A legume trait's genetics (yield, seed protein, flowering…): its QTLs (QTL, "
            "linkage group, LOD, marker R2, study, with each linkage group placed on "
            "chromosomes by its markers) and its GWAS associations (marker, p-value, "
            "study; most significant first), both unless kind picks one. GWAS study ids "
            "match Data Store gwas collections, which lis_files reads. A trait that "
            "matches nothing lists the mine's trait names that share a word with it, "
            "and the most common ones.",
            {"trait": {"type": "string",
                       "description": "Trait name or part of one, matched as a "
                                      "substring of the mine's trait names; a miss "
                                      "lists them."},
             "kind": {"type": "string", "enum": ["qtl", "gwas"],
                      "description": "Only QTLs or only GWAS associations; default both."},
             **_TAXON_ARG}, _mine_trait, required=("trait",)),
        _mk("mine_marker_position",
            "A marker's physical position on each assembly that carries it; positions "
            "differ between assemblies.",
            {"marker": {"type": "string",
                        "description": "Marker name as the mine lists it."},
             **_TAXON_ARG}, _marker_position, required=("marker",)),
    ]
