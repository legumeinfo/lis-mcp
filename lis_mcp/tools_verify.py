#!/usr/bin/env python3
"""`verify_ids` — check the identifiers in a draft answer against their sources.

The model calls this before it answers. It pulls DOIs, fully qualified LIS gene IDs,
LIS collection IDs and NCBI assembly accessions out of the text (or takes them as lists),
resolves each one against the authority for that kind of ID, and reports a verdict per
ID. It is deterministic: no LLM judges anything here.

Verdicts: FOUND, NOT FOUND, MISMATCH (a DOI that resolves to a different title than the
one claimed), and UNCHECKED (the lookup failed or no verifier exists for that kind —
never read UNCHECKED as FOUND). A DOI with a retraction, concern or correction notice
keeps its verdict and carries a flag after it (pubstatus.describe: RETRACTED, EXPRESSION
OF CONCERN, CORRECTED, UPDATED).
"""
import asyncio
import re

from . import lis_ids, packets, pubstatus, records, tools_catalog, tools_mine
from .packets import projection
from .results import _cap, fail
from .tool import Tool
from .tools_ncbi import _cli_raw

# DOIs in prose: Crossref's recommended pattern ("DOIs and matching regular expressions",
# 2015-08-11), which matched 74.4M of the 74.9M Crossref DOIs then. The DOI Handbook lets a
# suffix hold almost any printable character, so no pattern can tell where a DOI written in
# prose ends; this one stops at the quotes, backticks, asterisks and brackets that writing
# (Markdown included) puts round it. A DOI outside it can still be checked through `dois`.
_DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)
_GENE_RE = re.compile(rf"\b{lis_ids.ABBREV}\.{lis_ids.GENOME}\.{lis_ids.ANN}\.[A-Za-z0-9_.-]+")
# Genome and annotation IDs end in a 4-character key. `annN`, `expr` and `metN` are parts
# of longer IDs (annotation, expression, methylation), so they are never taken as a key.
# Nor is a chromosome (`<strain>.gnmN.Gm12`, `….chr1`) or anything with coordinates after
# it: a real chromosome was reported NOT FOUND as a collection. No published key has those
# shapes; one that did would still be found by lookup in the catalog.
_COLLECTION_RE = re.compile(
    rf"\b{lis_ids.GENOME}(?:\.{lis_ids.ANN})?\.(?!(?:expr|met\d|{lis_ids.ANN}"
    r"|[A-Z][a-z]\d\d|[Cc]hr[0-9A-Z])\b)[A-Za-z0-9]{4}\b(?!:\d)")
_ASSEMBLY_RE = re.compile(r"\bGC[AF]_\d{9}\.\d+\b")
_DOTTED_RE = re.compile(r"[\w-]+(?:\.[\w-]+)+")     # \w: IDs carry names like Nicolás
# A gene-shaped token that ends like a file (`glyma.Wm82.gnm4.ann1.T8TQ.gene_models_main.
# bed.gz`) is a file name, not a gene; the collection ID inside it is still extracted.
_FILE_SUFFIX_RE = re.compile(
    r"\.(?:gz|bgz|gzi|fai|tbi|csi|fa|fna|faa|fasta|gff3?|gtf|bed|tsv|txt|vcf|bcf|bam|cram|gfa)$",
    re.IGNORECASE)
_TRAILING = ".,;:)]}"
MAX_IDS = 40


def _trim_doi(doi):
    """A DOI as matched in prose, without the sentence punctuation after it, or a ')' that
    closes a parenthesis opened before it ("(see 10.1000/xyz)."). Balanced parentheses
    inside a DOI (10.1016/S0014-5793(01)03313-0) stay."""
    while doi:
        if doi[-1] in ".,;:":
            doi = doi[:-1]
        elif doi[-1] == ")" and doi.count(")") > doi.count("("):
            doi = doi[:-1]
        else:
            break
    return doi


def extract_ids(text: str, known_collections=None) -> dict:
    """{'dois': [...], 'genes': [...], 'collections': [...], 'assemblies': [...]}, in
    first-seen order, de-duplicated. Gene IDs are removed before collection matching,
    since a qualified gene ID contains a collection-like prefix.

    Collection IDs come in many shapes (`Wm82.gnm4.ann1.T8TQ`, `mixed.gwas.
    Bandillo_Jarquin_2015`, `Tifrunner.gnm2.ann2.expr.Tifrunner.Clevenger_2016`), and a
    loose pattern would cut a real ID short and report the fragment NOT FOUND. So only the
    genome/annotation shape is matched by pattern; any other ID is extracted when it is in
    `known_collections` (the loaded catalog), including when it is embedded in a file name.
    To check an unknown ID of another shape, pass it explicitly."""
    text = text or ""
    dois = _ordered(_trim_doi(d).lower() for d in _DOI_RE.findall(text))

    def is_file(token):
        return bool(_FILE_SUFFIX_RE.search(token.rstrip(_TRAILING)))

    genes = _ordered(g.rstrip(_TRAILING) for g in _GENE_RE.findall(text) if not is_file(g))
    rest = _GENE_RE.sub(lambda m: m.group(0) if is_file(m.group(0)) else " ", text)

    found, spans = [], []                      # (position, id); spans of catalog IDs
    if known_collections:
        for m in _DOTTED_RE.finditer(rest):
            parts = m.group(0).split(".")
            offsets = [0]
            for part in parts[:-1]:
                offsets.append(offsets[-1] + len(part) + 1)
            i = 0
            while i < len(parts):
                for j in range(len(parts), i, -1):
                    candidate = ".".join(parts[i:j])
                    if candidate in known_collections:
                        start = m.start() + offsets[i]
                        spans.append((start, start + len(candidate)))
                        found.append((start, candidate))
                        i = j - 1
                        break
                i += 1
    for m in _COLLECTION_RE.finditer(rest):
        # Drop a pattern match that is only part of a longer catalog ID
        # (`Tifrunner.gnm2.ann2.expr` inside an expression collection's ID).
        if not any(a <= m.start() and m.end() <= b and (b - a) > (m.end() - m.start())
                   for a, b in spans):
            found.append((m.start(), m.group(0)))
    return {"dois": dois, "genes": genes,
            "collections": _ordered(cid for _pos, cid in sorted(found)),
            "assemblies": _ordered(_ASSEMBLY_RE.findall(text))}


def _ordered(items):
    seen, out = set(), []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _tokens(title: str) -> set:
    return set(re.sub(r"[^a-z0-9 ]+", " ", (title or "").lower()).split())


def title_similarity(a: str, b: str) -> float:
    """Token-set Jaccard similarity of two titles, 0..1."""
    ta, tb = _tokens(a), _tokens(b)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


# Thresholds for a claimed title against the registered one. Tune on a labelled sample
# (CiteCheck-style) before tightening; these err toward "check it" rather than "match".
MATCH_AT, PARTIAL_AT = 0.8, 0.5


# Each verifier returns (verdict, line). Verdicts: FOUND, NOT FOUND, MISMATCH, UNCHECKED.
# `facts` learns what the line was written from: the DOI's status report and how its title
# compares, or `asked`, the [(source, key, error)] consulted.
def verify_doi(doi: str, claimed_title: str = "", facts=None):
    status = pubstatus.check_doi(doi)
    st = status.get("status")
    facts = facts if facts is not None else {}
    facts.update(doi=status, title_match="unknown" if claimed_title else "not_checked")
    if st == "unknown":
        return "UNCHECKED", f"DOI {doi} — UNCHECKED ({status.get('error', 'lookup failed')})"
    if st == "not_found":
        return "NOT FOUND", (f"DOI {doi} — NOT FOUND: not registered at doi.org (wrong, "
                             "mistyped or fabricated)")
    if st == "non_crossref":
        return "FOUND", (f"DOI {doi} — FOUND at doi.org, but not a Crossref DOI (e.g. "
                         "DataCite); its title and retraction status were not checked")
    title = status.get("title") or ""
    verdict, detail = "FOUND", "FOUND"
    if claimed_title:
        sim = title_similarity(claimed_title, title)
        if title:
            facts.update(title_match="mismatch" if sim < PARTIAL_AT else
                         "match" if sim >= MATCH_AT else "unknown",
                         detail=f"title similarity {sim:.2f}")
        if sim < PARTIAL_AT:
            verdict = "MISMATCH"
            detail = f"MISMATCH (claimed title does not match; similarity {sim:.2f})"
        elif sim < MATCH_AT:
            detail = f"FOUND, title only partly matches (similarity {sim:.2f}) — check it"
    flag = pubstatus.describe(status)
    return verdict, (f"DOI {doi} — {detail}" + (f", {flag}" if flag else "")
                     + (f' — registered title: "{title}"' if title else ""))


def _genus_mine(gene_id: str) -> str:
    """The species' own genus mine for a fully qualified gene ID, or "" when there is
    none, it cannot be told, or it is the pan-legume mine itself."""
    from .tools_lis import _QUALIFIED_GENE_RE
    match = _QUALIFIED_GENE_RE.match(gene_id)
    if not match:
        return ""
    mine, err = tools_mine._resolve_mine({"taxon": match.group("abbrev")})
    return "" if err or not mine or mine == tools_mine.MINE else mine


def verify_gene(gene_id: str, facts=None):
    """FOUND in the pan-legume mine, else in the species' genus mine.

    The two can spell one gene differently: ArachisMine's
    arahy.Tifrunner.gnm1.ann1.6J3HHE is legumemine's (and the Data Store's)
    arahy.Tifrunner.gnm1.ann1.Arahy.6J3HHE. Checking legumemine alone reported real genes
    NOT FOUND, beside guidance not to cite them."""
    pan = tools_mine.MINE
    facts = facts if facts is not None else {}
    asked = facts.setdefault("asked", [])
    ids, err = tools_mine._gene_presence(pan, {"gene": gene_id})
    asked.append((records.MINES, pan, err))
    if err:
        return "UNCHECKED", f"gene {gene_id} — UNCHECKED ({err})"
    if gene_id in (ids or []):
        return "FOUND", f"gene {gene_id} — FOUND in {pan}"
    checked, near = [pan], [(pan, ids)] if ids else []
    genus = _genus_mine(gene_id)
    if genus:
        gids, gerr = tools_mine._gene_presence(genus, {"gene": gene_id})
        asked.append((records.MINES, genus, gerr))
        if gerr:
            return "UNCHECKED", (f"gene {gene_id} — UNCHECKED: not in {pan} as written, and "
                                 f"{genus} could not be checked ({gerr})")
        if gene_id in (gids or []):
            return "FOUND", (f"gene {gene_id} — FOUND in {genus}; {pan} does not know this "
                             "form of the ID")
        checked.append(genus)
        if gids:
            near.append((genus, gids))
    if near:
        facts["detail"] = "not found as written; " + "; ".join(
            f"{m} has {', '.join(found[:3])}" for m, found in near)
        return "NOT FOUND", (f"gene {gene_id} — NOT FOUND as written; "
                             + "; ".join(f"{m} has {', '.join(found[:3])}"
                                         for m, found in near))
    return "NOT FOUND", f"gene {gene_id} — NOT FOUND in {' or '.join(checked)}"


def verify_collection(cid: str, facts=None):
    ctl = tools_catalog.controller()
    if ctl is None:
        return "UNCHECKED", f"collection {cid} — UNCHECKED (no LIS catalog is loaded)"
    hits = [c["path"] for c in ctl.collections if c["id"] == cid]
    if hits:
        return "FOUND", f"collection {cid} — FOUND in the LIS catalog ({', '.join(hits)})"
    return "NOT FOUND", (f"collection {cid} — NOT FOUND in the LIS catalog "
                         f"{tools_catalog.catalog_stamp(ctl)}")


def verify_assembly(acc: str, facts=None):
    out, err = _cli_raw(["datasets", "summary", "genome", "accession", acc,
                         "--as-json-lines"])
    absent = re.search(r"no genome data|no assemblies|not found", err or "", re.IGNORECASE)
    if facts is not None:
        facts["asked"] = [("NCBI Datasets", None, "" if not err or absent else
                           "not installed on this server" if err.startswith("__missing__")
                           else err)]
    if err and err.startswith("__missing__"):
        return "UNCHECKED", f"assembly {acc} — UNCHECKED (the NCBI datasets CLI is not installed)"
    if err:
        if absent:
            return "NOT FOUND", f"assembly {acc} — NOT FOUND in NCBI"
        return "UNCHECKED", f"assembly {acc} — UNCHECKED ({err[:120]})"
    if (out or "").strip():
        return "FOUND", f"assembly {acc} — FOUND in NCBI"
    return "NOT FOUND", f"assembly {acc} — NOT FOUND in NCBI"


# A DOI given as a link: https://doi.org/…, http://dx.doi.org/…, doi.org/… or doi:…
_DOI_PREFIX = re.compile(r"^(?:(?:https?://)?(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)


def _bare_doi(doi: str) -> str:
    """A DOI without its link prefix."""
    return _DOI_PREFIX.sub("", doi.strip())


_KINDS = (("dois", "doi"), ("genes", "gene"), ("collections", "collection"),
          ("assemblies", "assembly"))


@projection
def _project_checks(rec, args, extracted, findings):
    """verify_ids: one `check` per input, in the order given: the identifiers found in the
    text, then each item of each list, then each citation. An identifier given twice, or
    cited under two titles, is two inputs, checked once each way. `findings` maps (kind,
    identifier, claimed title) to (verdict, facts)."""
    inputs = [(kind, value, "", "text") for key, kind in _KINDS for value in extracted[key]]
    for key, kind in _KINDS:
        given = [str(x).strip() for x in args.get(key) or []]
        inputs += [(kind, v, "", "explicit") for v in given if v]
    inputs += [("citation", str(c.get("doi") or "").strip(), str(c.get("title") or ""),
                "explicit") for c in args.get("citations") or [] if isinstance(c, dict)
               and str(c.get("doi") or "").strip()]
    origins = {origin for *_rest, origin in inputs}
    rec.query("mixed" if len(origins) > 1 else origins.pop(),
              input_kinds=list(dict.fromkeys(kind for kind, *_rest in inputs)),
              input_count=len(inputs), sort="input_order")
    for ordinal, (kind, value, title, origin) in enumerate(inputs):
        wanted = "doi" if kind == "citation" else kind
        ident = _bare_doi(value) if wanted == "doi" else value
        if kind == "citation":
            ident = ident.lower()
        verdict, facts = findings[wanted, ident, title]
        published = None
        if wanted == "doi":
            status = facts["doi"]
            src = records.doi_sources(rec, status)
            if status["status"] not in ("unknown", "not_found"):
                published = records.publication(doi=ident, title=status.get("title"),
                                                **records.notice_of(status))
        elif wanted == "collection":
            src = [records.catalog(rec)]
        else:
            src = [rec.source(system, key, state="failed" if err else "answered", reason=err,
                              retrieved_at=packets.now()) for system, key, err in facts["asked"]]
        rec.add("check", src, input_kind=kind, ordinal=ordinal, origin=origin,
                identifier=value, normalized=ident if ident != value else None,
                status={"FOUND": "found", "NOT FOUND": "not_found", "MISMATCH": "mismatch",
                        "UNCHECKED": "unchecked"}[verdict],
                title_match=facts.get("title_match", "not_checked"), publication=published,
                detail=facts.get("detail"),
                gaps={} if ident != value else {"normalized": "not_requested"})
    rec.page("identifier", len(inputs))


def _verify(args):
    ctl = tools_catalog.controller()
    known = {c["id"] for c in ctl.collections} if ctl is not None else None
    ids = extract_ids(args.get("text") or "", known)
    extracted = {key: list(values) for key, values in ids.items()}
    for key in ("dois", "genes", "collections", "assemblies"):
        given = [str(x).strip() for x in (args.get(key) or [])]
        ids[key] = _ordered(ids[key] + ([_bare_doi(d) for d in given] if key == "dois"
                                        else given))
    uncited, claimed = set(ids["dois"]), {}         # DOI -> every title it is cited under
    for c in args.get("citations") or []:
        if isinstance(c, dict):
            titles = claimed.setdefault(_bare_doi(str(c.get("doi") or "")).lower(), [])
            if str(c.get("title") or "") not in titles:
                titles.append(str(c.get("title") or ""))
    ids["dois"] = _ordered(ids["dois"] + [d for d in claimed if d])
    total = sum(len(v) for v in ids.values())
    if not total:
        return fail("no identifiers found — pass 'text' containing DOIs, LIS gene or "
                    "collection IDs, or GCA_/GCF_ accessions, or pass them as lists.")
    if total > MAX_IDS:
        return fail(f"{total} identifiers is more than one call checks ({MAX_IDS}); split "
                    "the draft.")
    findings, results = {}, []

    def run(kind, ident, verifier, title="", show=True):
        facts = {}
        verdict, line = verifier(ident, title, facts) if kind == "doi" else \
            verifier(ident, facts)
        findings[kind, ident, title] = (verdict, facts)
        if show:
            results.append((verdict, line))

    for d in ids["dois"]:
        titles = claimed.get(d) or [""]
        for title in titles:
            run("doi", d, verify_doi, title)
        if "" not in titles and d in uncited:       # also given without a title
            run("doi", d, verify_doi, show=False)
    for kind, key, verifier in (("gene", "genes", verify_gene),
                                ("collection", "collections", verify_collection),
                                ("assembly", "assemblies", verify_assembly)):
        for ident in ids[key]:
            run(kind, ident, verifier)
    _project_checks(args, extracted, findings)
    lines = [line for _verdict, line in results]
    tally = {}
    for verdict, _line in results:
        tally[verdict] = tally.get(verdict, 0) + 1
    flagged = sum(1 for line in lines if "RETRACTED" in line or "CONCERN" in line)
    order = ("FOUND", "MISMATCH", "NOT FOUND", "UNCHECKED")
    summary = ", ".join(f"{tally[v]} {v}" for v in order if v in tally)
    head = (f"verify_ids — {total} identifier(s): {summary}"
            + (f"; {flagged} flagged by a retraction/concern notice" if flagged else ""))
    guidance = ("NOT FOUND means absent from the sources its line names. Do not cite "
                "anything NOT FOUND, MISMATCH or RETRACTED as support. Treat UNCHECKED as "
                "unverified and say so.")
    return _cap("\n".join([head] + [f"  {line}" for line in lines] + [guidance]))


def verify_tools() -> list:
    async def run(a):
        return await asyncio.to_thread(_verify, a)
    return [Tool(
        name="verify_ids",
        description=(
            "Check a draft's identifiers before answering, including those another "
            "connector found: DOIs (exists, retracted, title matches), fully qualified "
            "LIS gene IDs, LIS collection IDs, GCA_/GCF_ accessions. Pass the draft as "
            "text, or lists; citations as [{doi, title}] also catches a real DOI "
            "attached to the wrong paper. One verdict each: FOUND, NOT FOUND, "
            "MISMATCH or UNCHECKED; a DOI with a notice also carries a flag after its "
            "verdict (RETRACTED, EXPRESSION OF CONCERN, CORRECTED). FOUND means the "
            "identifier exists, not that it supports the claim. A gene ID is checked in legumemine, then in "
            "its species' genus mine, which can spell the same gene differently; NOT "
            "FOUND names the mines checked."),
        read_only=True, run=run,
        parameters={"type": "object", "additionalProperties": False, "properties": {
            "text": {"type": "string", "description": "Draft text to extract IDs from."},
            "dois": {"type": "array", "items": {"type": "string"},
                     "description": "DOIs, bare or as https://doi.org/ links."},
            "genes": {"type": "array", "items": {"type": "string"},
                      "description": "Fully qualified LIS gene IDs."},
            "collections": {"type": "array", "items": {"type": "string"},
                            "description": "LIS collection IDs as lis_find prints "
                                           "them (<strain>.gnmN.annN.<key>)."},
            "assemblies": {"type": "array", "items": {"type": "string"},
                           "description": "NCBI assembly accessions, "
                                          "GCA_<digits>.<version> or GCF_<digits>.<version>."},
            "citations": {"type": "array",
                          "description": "Claimed citations as {doi, title}; a title "
                                         "that does not match the DOI's registered "
                                         "title is reported as MISMATCH.",
                          "items": {"type": "object", "properties": {
                              "doi": {"type": "string"}, "title": {"type": "string"}}}},
        }})]
