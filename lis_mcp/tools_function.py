"""lis_gene_function: curated gene functions, from the LIS Gene Function Registry.

In LIS, a gene function is a literature-curated gene-trait record: the gene, its symbols,
the trait as ontology terms (TO, GO) with their relation, a phenotype synopsis, a
confidence from 1 to 5, and the references. Curators write one record per paper in the
gene-function-registry repository; the Data Store's gene_functions/<abbrev>.traits.yml
holds a snapshot, and the catalog carries every record (`gene_functions`), so search is
resident and instant.

Families and pangenes come from LegumeMine: a gene's Legume.fam3 family (homologs across
legumes) and pangene set (the same locus in its genus's other accessions and annotation
versions). They answer the registry's own question, whether a gene with a curated
function has counterparts elsewhere, and they are context: a record is evidence for its
own gene only.
"""
import asyncio
import re

from . import packets, tools_mine, toolsets
from . import records as shared
from .packets import attempt, cite, projection
from .results import _cap, count_phrase, fail
from .tool import Tool
from .tools_catalog import (_taxon_index, catalog_stamp, catalog_unavailable, controller,
                            resolve_taxon)

# Records below this confidence are counted, not shown: the registry's schema calls 1 and
# 2 low confidence.
MIN_CONFIDENCE = 3
PAGE = 10
# Context lists (same pangene, same family) are one line a record, so more fit.
CONTEXT_MAX = 25

_WORD = re.compile(r"[a-z0-9]+")
_ACCESSION = re.compile(r"^[A-Za-z]+:\d+$")
_FAMILY_ID = re.compile(r"^legume\.fam3\.\S+$", re.IGNORECASE)

_INDEX = {"ctl": None, "records": None}

# Where a query word is found, and how much that says about the record. A word must be
# found somewhere; the best field counts.
_WEIGHTS = (("symbols", 8), ("names", 5), ("traits", 4), ("synopsis", 3), ("notes", 1))


def _records(ctl):
    """[(abbrev, record)] from the catalog, or None when its catalog predates them."""
    if _INDEX["ctl"] is not ctl:
        raw = ctl.document.get("gene_functions")
        records = None
        if isinstance(raw, dict):
            records = [(abbrev, r) for abbrev, rs in sorted(raw.items())
                       for r in rs or [] if isinstance(r, dict) and r.get("gene")]
        _INDEX.update(ctl=ctl, records=records)
    return _INDEX["records"]


def _species(ctl, abbrev):
    genus, species = _taxon_index(ctl)["abbrevs"].get(abbrev, ("", ""))
    return f"{genus} {species}" if genus else abbrev


def _fields(record):
    """The record's searchable text, by field group, lowercased."""
    traits = record.get("traits") or []
    return {
        "symbols": " ".join(record.get("symbols") or []),
        "names": " ".join(str(record.get(k) or "") for k in
                          ("symbol_long", "classical_locus", "pub_name", "gene")),
        "traits": " ".join(" ".join(str(t.get(k) or "") for k in
                                    ("name", "id", "relation", "quality"))
                           for t in traits),
        "synopsis": str(record.get("synopsis") or ""),
        "notes": " ".join([*(record.get("comments") or []),
                           *(str(r.get("citation") or "") for r in
                             record.get("references") or [])]),
    }


def _has(text, word, anywhere=False):
    """A word starting at a word boundary: 'nodul' finds nodulation, 'le' not 'flower'.
    `anywhere` (for symbols, which carry a species prefix: GA3ox in GmGA3ox_1a) also
    finds it inside a word, if it has three characters or more."""
    if anywhere and len(word) >= 3:
        return word in text.lower()
    return re.search(r"(?<![a-z0-9])" + re.escape(word), text.lower()) is not None


def _score(record, words):
    """(words found, weight) for ranking; every word must be found for a full match."""
    fields = _fields(record)
    found, weight = 0, 0
    for word in words:
        best = max((w for key, w in _WEIGHTS
                    if _has(fields[key], word, anywhere=key == "symbols")), default=0)
        found += best > 0
        weight += best
    return found, weight


def _trait_match(record, trait):
    """An accession matches a trait's (or its relation's or quality's) accession; words
    must all be in one trait's name."""
    traits = record.get("traits") or []
    if _ACCESSION.match(trait):
        want = trait.upper()
        return any(want in (str(t.get(k) or "").upper() for k in
                            ("id", "relation_id", "quality_id")) for t in traits)
    words = _WORD.findall(trait.lower())
    return any(words and all(_has(str(t.get("name") or ""), w) for w in words)
               for t in traits)


def _confidence_ok(record, floor):
    value = record.get("confidence")
    return isinstance(value, int) and value >= floor


def _trait_text(trait):
    text = f"{trait.get('name') or '(unnamed)'} ({trait.get('id')})"
    if trait.get("relation"):
        text = f"{trait['relation']} {text}"
    if trait.get("quality"):
        text += f", {trait['quality']} ({trait.get('quality_id')})"
    return text


def _full(ctl, abbrev, record):
    symbols = ", ".join(record.get("symbols") or []) or "(no symbol)"
    head = symbols + (f" ({record['symbol_long']})" if record.get("symbol_long") else "")
    conf = record.get("confidence")
    head += (f" — {_species(ctl, abbrev)}, confidence "
             + (f"{conf}/5" if conf else "not recorded"))
    gene = record["gene"]
    pub = record.get("pub_name") or ""
    lines = [head, f"  gene: {gene}"
             + (f" (the paper's ID: {pub})" if pub and not gene.endswith("." + pub)
                and pub != gene else "")]
    if record.get("classical_locus"):
        lines.append(f"  classical locus: {record['classical_locus']}")
    if record.get("traits"):
        lines.append("  traits: " + "; ".join(_trait_text(t) for t in record["traits"]))
    if record.get("synopsis"):
        lines.append(f"  synopsis: {record['synopsis']}")
    for ref in record.get("references") or []:
        bits = [str(ref.get("citation") or "(no citation)")]
        if ref.get("doi"):
            bits.append(f"doi:{ref['doi']}")
        if ref.get("pmid"):
            bits.append(f"PMID:{ref['pmid']}")
        lines.append("  reference: " + "  ".join(bits))
    if record.get("comments"):
        lines.append("  curator's comments: " + " | ".join(record["comments"]))
    return "\n".join(lines)


def _brief(ctl, abbrev, record):
    synopsis = str(record.get("synopsis") or "")
    if len(synopsis) > 140:
        synopsis = synopsis[:139] + "…"
    return (f"  {', '.join(record.get('symbols') or []) or '(no symbol)'} — "
            f"{_species(ctl, abbrev)}, {record['gene']}, confidence "
            f"{record.get('confidence') or '?'}: {synopsis}")


_EVIDENCE = (
    "A record is curated evidence for its own gene in its own species. Carrying it to "
    "another gene, even an ortholog, is a hypothesis: check orthology with synteny "
    "(lis_synteny, gcv_link) or the family's phylogeny first, and say which. Verify a "
    "reference (verify_ids, {doi}) before citing it.")


def _absence(ctl, records):
    genes = len({r["gene"] for _a, r in records})
    species = len({a for a, _r in records})
    return (f"No curated record is not evidence of no function: the registry covers "
            f"{genes:,} genes in {species} species. Next: {toolsets.ref('lit.search', 'paper_search')} "
            "for the literature; mine_gene_description for the genes' automated "
            "descriptions (not curated).")


def _question(rec, mode, args, floor):
    rec.query(mode, **{k: args.get(k) for k in ("gene", "taxon", "query", "trait", "family")},
              min_confidence=floor, sort="species" if mode == "overview" else
              "relevance" if args.get("query") else "registry_order")
    return shared.catalog(rec)


def _add_function(rec, src, abbrev, record, context, match="not_applicable"):
    """One curated record. It is direct evidence for its own gene; `context` says how that
    gene relates to the one asked about."""
    traits = [{"label": t.get("name") or t.get("id"), "accession": packets.text(t.get("id")),
               "relation": packets.text(t.get("relation")),
               "relation_id": packets.text(t.get("relation_id")),
               "quality": packets.text(t.get("quality")),
               "quality_id": packets.text(t.get("quality_id"))}
              for t in record.get("traits") or [] if t.get("name") or t.get("id")]
    references = [{"citation": packets.text(r.get("citation")),
                   "ids": cite("doi", r.get("doi"), "publication")
                   + cite("pmid", r.get("pmid"), "publication")}
                  for r in record.get("references") or []]
    who = shared.gene_named(record["gene"])
    who["taxon"] = who["taxon"] or shared.abbreviation_taxon(abbrev)
    grade = record.get("confidence")
    rec.add("function", src, locator=f"gene_functions/{abbrev} {record['gene']}", **who,
            symbols=[s for s in record.get("symbols") or [] if s],
            symbol_long=record.get("symbol_long"), paper_id=record.get("pub_name"),
            classical_locus=record.get("classical_locus"), traits=traits,
            evidence_basis="related" if context in ("pangene", "family") else "direct",
            context=context, confidence=grade if isinstance(grade, int) else None,
            statement=record.get("synopsis"), references=references,
            comments=[str(c) for c in record.get("comments") or [] if c], match=match)


def _note_hidden(rec, hidden, floor):
    if hidden:
        rec.note("records.below_confidence", f"{hidden} record(s) below confidence {floor} are "
                 "left out; min_confidence=1 includes them.", "info")


@projection
def _project_overview(rec, args, ctl, by_species, floor):
    """lis_gene_function without a question: the registry's coverage by species."""
    src = _question(rec, "overview", args, floor)
    for abbrev, (total, kept) in by_species.items():
        rec.add("function_overview", src, scope=_species(ctl, abbrev), counts=[
            {"category": "curated", "count": total, "unit": "record"},
            {"category": f"confidence >= {floor}", "count": kept, "unit": "record"}])
    rec.page("species", len(by_species))


@projection
def _project_context(rec, args, gene, floor, own, hidden, ids, lookup_error, more=None):
    """lis_gene_function for one gene: records on it, on its pangene set, and on its
    family, each marked with which. `more` is (pangene records, family records, families,
    pangene sets, error), when legumemine was asked."""
    src = _question(rec, "gene", args, floor)
    known = sorted({r["gene"] for _a, r in own})
    tried = [attempt("symbol", "hit" if known else "miss", src, known,
                     "gene ID, published ID, symbol or classical locus of a curated record")]
    mine = None
    if not known:
        mine = shared.mine(rec, tools_mine.MINE, lookup_error)
        tried.append(attempt("id", "failed" if lookup_error else "hit" if ids else "miss", mine,
                             ids))
    rec.resolve(0, gene, tried, ids)
    for abbrev, record in own:
        if _confidence_ok(record, floor):
            _add_function(rec, src, abbrev, record, "gene")
    _note_hidden(rec, hidden, floor)
    total = len(own) - hidden
    if more:
        same_pan, same_fam, families, pangenes, err = more
        mine = shared.mine(rec, tools_mine.MINE, err)
        if not err:
            for abbrev, record in same_pan:
                _add_function(rec, [src, mine], abbrev, record, "pangene")
            for abbrev, record in same_fam:
                _add_function(rec, [src, mine], abbrev, record, "family")
            total += len(same_pan) + len(same_fam)
            rec.note("gene.groups", "pangene set: " + (", ".join(sorted(pangenes)) or "none")
                     + "; Legume.fam3 family: " + (", ".join(sorted(families)) or "none") + ".",
                     "info", source=mine)
    if not total:
        rec.note("function.not_curated", "no curated record: that is not evidence of no "
                 "function.", "info")
    rec.page("record", total if more is None or not more[4] else None,
             end="unknown" if more and more[4] else None)


@projection
def _project_unread(rec, args, floor, error):
    """A family search whose membership could not be read: no count may stand."""
    _question(rec, "family", args, floor)
    shared.mine(rec, tools_mine.MINE, error)
    rec.refuse("source.unavailable", "gene family membership could not be read, so which "
               "records are in the family is unknown.", retryable=True)


@projection
def _project_found(rec, args, floor, page, total, offset, hidden, partial, families):
    """lis_gene_function's search and family modes."""
    mode = "family" if families else "search"
    src = [_question(rec, mode, args, floor)]
    if families:
        src.append(shared.mine(rec, tools_mine.MINE))
        rec.resolve(0, args["family"].strip(), [attempt("family", "hit", src[1], families)],
                    families)
    for abbrev, record in page:
        _add_function(rec, src, abbrev, record, mode,
                      "not_applicable" if not args.get("query") else
                      "some_words" if partial else "all_words")
    if partial and total:
        rec.note("match.some_words", "no record holds every word asked; these hold at least "
                 "half of them.")
    _note_hidden(rec, hidden, floor)
    if not total:
        rec.note("function.not_curated", "no curated record: that is not evidence of no "
                 "function.", "info")
    rec.page("record", total, offset, pageable=True)


@projection
def _project_no_taxon(rec, args, match, floor):
    _question(rec, "search" if args.get("query") or args.get("trait") else "overview", args,
              floor)
    shared.unknown_taxon(rec, match, "record")


def _overview(ctl, records, floor, args=None):
    by_species = {}
    for abbrev, record in records:
        total, kept = by_species.get(abbrev, (0, 0))
        by_species[abbrev] = (total + 1, kept + _confidence_ok(record, floor))
    _project_overview(args or {}, ctl, by_species, floor)
    lines = [f"Curated gene functions — the LIS Gene Function Registry: {len(records):,} "
             f"records, {sum(k for _t, k in by_species.values()):,} at confidence "
             f">= {floor}  {catalog_stamp(ctl)}"]
    for abbrev, (total, kept) in sorted(by_species.items(), key=lambda kv: -kv[1][0]):
        lines.append(f"  {_species(ctl, abbrev)} ({abbrev}): {total} record(s), {kept} at "
                     f"confidence >= {floor}")
    lines.append("Search with query (words in symbols, traits, synopses, citations), trait "
                 "(an ontology accession or name), gene (an ID or symbol) or family "
                 "(a Legume.fam3 family).")
    return "\n".join(lines)


def _groups_of(ids):
    groups, err = tools_mine.gene_groups(ids)
    return groups, (f"NOT CHECKED — legumemine failed ({err.removeprefix('error: ')}): "
                    "family and pangene context is unavailable, not absent." if err else "")


def _own(records, text):
    """Records naming `text` as their gene (qualified, bare or as published), a symbol or
    their classical locus, case-insensitively."""
    low = text.lower()

    def names(record):
        full = record["gene"].lower()
        yield full
        yield str(record.get("pub_name") or "").lower()
        yield str(record.get("classical_locus") or "").lower()
        yield from (s.lower() for s in record.get("symbols") or [])
        if full.endswith("." + low):
            yield low

    return [(a, r) for a, r in records if low in set(names(r))]


def _gene_context(ctl, records, gene, floor, args):
    """Records on the gene, on its pangene set, and in its Legume.fam3 family."""
    text = gene.strip()
    own = _own(records, text)
    ids = sorted({r["gene"] for _a, r in own})
    notes, err = [], ""
    if not ids:
        ids, err = tools_mine.lookup_genes(text)
        if err:
            notes.append(f"NOT CHECKED — legumemine could not look {text!r} up "
                         f"({err.removeprefix('error: ')}).")
    lines = [f"Curated gene functions — gene {text} [LIS Gene Function Registry; "
             f"families and pangenes from legumemine]  {catalog_stamp(ctl)}"]
    shown = [(a, r) for a, r in own if _confidence_ok(r, floor)]
    hidden = len(own) - len(shown)
    if shown:
        lines += [f"\n{count_phrase(len(shown), None, 'record(s)')} on the gene:"]
        lines += [_full(ctl, a, r) for a, r in shown]
    else:
        lines.append(f"\nNo curated record on {text}"
                     + (f" at confidence >= {floor}" if hidden else "") + ".")
    if hidden:
        lines.append(f"({hidden} record(s) below confidence {floor} not shown; pass "
                     "min_confidence=1 to include them.)")
    if not ids:
        _project_context(args, text, floor, own, hidden, ids, err)
        lines += notes or [f"{text!r} is neither a curated gene or symbol nor a gene "
                           "legumemine knows, so it has no family or pangene here."]
        lines.append(_absence(ctl, records))
        return "\n".join(lines)

    looked = err
    curated_ids = sorted({r["gene"] for _a, r in records})
    groups, err = _groups_of(sorted(set(curated_ids) | set(ids)))
    query = [groups.get(g.lower(), {"families": {}, "pangenes": set()}) for g in ids]
    pangenes = set().union(*(q["pangenes"] for q in query))
    families = {}
    for q in query:
        families.update(q["families"])
    own_genes = {g.lower() for g in ids}

    def related(kind):
        out = []
        for abbrev, record in records:
            g = record["gene"].lower()
            if g in own_genes or not _confidence_ok(record, floor):
                continue
            have = groups.get(g, {}).get(kind) or ()
            if any(x in have for x in (pangenes if kind == "pangenes" else families)):
                out.append((abbrev, record))
        return out

    same_pan = related("pangenes")
    pan_genes = {r["gene"].lower() for _a, r in same_pan}
    same_fam = [(a, r) for a, r in related("families") if r["gene"].lower() not in pan_genes]
    _project_context(args, text, floor, own, hidden, ids, looked,
                     (same_pan, same_fam, families, pangenes, err))
    if err:
        lines += ["\n" + err, _EVIDENCE.format(doi=toolsets.ref("lit.doi", "read_paper"))]
        return "\n".join(lines)
    lines.append("\nPangene set: " + (", ".join(sorted(pangenes)) if pangenes else
                 "none in legumemine (an annotation the genus's pangenes were not built "
                 "from, or a genus without pangenes there)"))
    if same_pan:
        lines.append(f"{count_phrase(len(same_pan), None, 'record(s)')} on the same "
                     "pangene: the gene in another accession or annotation version, so "
                     "the evidence is about this locus:")
        lines += [_full(ctl, a, r) for a, r in same_pan]
    lines.append("Legume.fam3 family: " + ("; ".join(f"{f} ({d})" if d else f for f, d in
                                                    sorted(families.items()))
                                          if families else "none in legumemine"))
    if families:
        lines.append(f"{count_phrase(len(same_fam), None, 'record(s)')} on other genes of "
                     "the family (homologs across legumes, paralogs included: candidates "
                     "for an analogous function, not evidence of it)"
                     + (":" if same_fam else "."))
        lines += [_brief(ctl, a, r) for a, r in same_fam[:CONTEXT_MAX]]
        if len(same_fam) > CONTEXT_MAX:
            lines.append(f"  … and {len(same_fam) - CONTEXT_MAX} more: pass "
                         f"family='{sorted(families)[0]}' to page through them.")
    lines.append(_EVIDENCE.format(doi=toolsets.ref("lit.doi", "read_paper")))
    return "\n".join(lines)


def _family_ids(ctl, records, family):
    """The Legume.fam3 families meant by `family` (an ID, or a gene's) -> (ids, error)."""
    if _FAMILY_ID.match(family):
        return [tools_mine.LEGUME_FAMILY_PREFIX + family.split(".", 2)[2]], ""
    ids = sorted({r["gene"] for _a, r in _own(records, family)})
    if not ids:
        ids, err = tools_mine.lookup_genes(family)
        if err:
            return [], err
    if not ids:
        return [], (f"{family!r} is neither a Legume.fam3 family ID nor a gene legumemine "
                    "knows.")
    groups, err = tools_mine.gene_groups(ids, pangenes=False)
    fams = sorted({f for g in ids for f in groups.get(g.lower(), {}).get("families", {})})
    if err:
        return fams, err
    if not fams:
        return [], f"{family!r} ({', '.join(ids)}) has no Legume.fam3 family in legumemine."
    return fams, ""


def _search(args) -> str:
    ctl = controller()
    if ctl is None:
        return catalog_unavailable()
    records = _records(ctl)
    if records is None:
        return fail(f"error: this catalog carries no gene-function records: it was built "
                    f"before LIS-autocontent added them. {catalog_stamp(ctl)} Curated symbols "
                    "still resolve with mine_gene_symbol.", "server.unavailable")
    try:
        floor = int(args.get("min_confidence") or MIN_CONFIDENCE)
    except (TypeError, ValueError):
        return "error: 'min_confidence' must be a whole number from 1 to 5."
    floor = max(1, min(floor, 5))
    query = str(args.get("query") or "").strip()
    trait = str(args.get("trait") or "").strip()
    gene = str(args.get("gene") or "").strip()
    family = str(args.get("family") or "").strip()
    taxon = str(args.get("taxon") or "").strip()
    note = ""
    if taxon:
        match = resolve_taxon(taxon, ctl)
        if not match.ok:
            _project_no_taxon(args, match, floor)
            return f"{match.problem()}\n{catalog_stamp(ctl)}"
        note = match.note()
        wanted = {a for a, (g, s) in _taxon_index(ctl)["abbrevs"].items()
                  if g == match.genus and (not match.species or s == match.species)}
        records = [(a, r) for a, r in records if a in wanted]
    if gene and (query or trait or family):
        return "error: pass 'gene' alone (with taxon or min_confidence at most)."
    if gene:
        out = _gene_context(ctl, records, gene, floor, args)
        return _cap(f"{note}\n{out}" if note else out)
    if not (query or trait or family):
        out = _overview(ctl, records, floor, args)
        return _cap(f"{note}\n{out}" if note else out)

    title = "; ".join(f"{k} {v!r}" for k, v in
                      (("query", query), ("trait", trait), ("family", family),
                       ("taxon", taxon)) if v)
    head = [f"Curated gene functions — {title} [LIS Gene Function Registry]  "
            f"{catalog_stamp(ctl)}"]
    hits, fams = records, []
    if family:
        fams, err = _family_ids(ctl, records, family)
        if err and not fams:
            return f"error: {err.removeprefix('error: ')}\n{catalog_stamp(ctl)}"
        groups, gerr = _groups_of(sorted({r["gene"] for _a, r in records}))
        if err or gerr:
            # Membership unread is membership unknown: no count may stand as a finding.
            _project_unread(args, floor, gerr or err)
            return _cap("\n".join(head + [gerr or f"NOT CHECKED — legumemine failed "
                                           f"({err.removeprefix('error: ')})."]))
        head.append("Legume.fam3 family: " + ", ".join(fams) + " — homologs across "
                    "legumes, paralogs included: candidates for an analogous function, "
                    "not evidence of it.")
        hits = [(a, r) for a, r in hits
                if set(groups.get(r["gene"].lower(), {}).get("families") or ()) & set(fams)]
    if trait:
        hits = [(a, r) for a, r in hits if _trait_match(r, trait)]
    partial = False
    if query:
        words = _WORD.findall(query.lower())
        scored = [((found, weight), a, r) for a, r in hits
                  for found, weight in [_score(r, words)] if found]
        full = [x for x in scored if x[0][0] == len(words)]
        if not full and len(words) > 1:
            partial = True
            full = [x for x in scored if x[0][0] * 2 >= len(words)]
        full.sort(key=lambda x: (-x[0][0], -x[0][1], x[2]["gene"]))
        hits = [(a, r) for _s, a, r in full]
    shown_all = [(a, r) for a, r in hits if _confidence_ok(r, floor)]
    hidden = len(hits) - len(shown_all)
    offset = max(0, int(args.get("offset") or 0))
    size = max(1, min(int(args.get("max_results") or PAGE), 50))
    page = shown_all[offset:offset + size]
    _project_found(args, floor, page, len(shown_all), offset, hidden, partial, fams)
    if partial and shown_all:
        head.append(f"No record holds every word of {query!r}; these hold at least half "
                    "of them, most first. Read each for fit.")
    head.append(f"{count_phrase(len(page), len(shown_all), 'record(s)')} at confidence >= "
                f"{floor}" + (f", from offset {offset}" if offset else "")
                + (f"; {hidden} below it not shown (min_confidence=1 includes them)"
                   if hidden else "") + ".")
    if note:
        head.insert(0, note)
    if not page:
        return _cap("\n".join(head + [_absence(ctl, records)]))
    body = [_full(ctl, a, r) for a, r in page]
    tail = []
    if offset + size < len(shown_all):
        tail.append(f"More: offset={offset + size}.")
    tail.append(_EVIDENCE.format(doi=toolsets.ref("lit.doi", "read_paper")))
    if not family:
        tail.append("gene=<a record's gene> adds its pangene (other accessions) and the "
                    "curated genes of its family.")
    return _cap("\n".join(head) + "\n\n" + "\n\n".join(body) + "\n\n" + "\n".join(tail))


def curated_line(gene_id) -> str:
    """One line for another tool's reply when `gene_id` has curated records, else ""."""
    ctl = controller()
    records = _records(ctl) if ctl is not None else None
    if not records:
        return ""
    low = str(gene_id or "").lower()
    own = [r for _a, r in records if r["gene"].lower() == low]
    if not own:
        return ""
    symbols = sorted({s for r in own for s in r.get("symbols") or []})
    return (f"curated gene function: {count_phrase(len(own), None, 'record(s)')}"
            + (f" ({', '.join(symbols)})" if symbols else "")
            + f" -> lis_gene_function(gene='{gene_id}')")


def function_tools() -> list:
    async def run(a):
        return await asyncio.to_thread(_search, a)
    return [Tool(
        name="lis_gene_function",
        description=(
            "Curated gene functions: the LIS Gene Function Registry's literature-curated "
            "gene-trait records, about 410 genes in 12 legume species, each with symbols, "
            "the trait as ontology terms (TO, GO) and their relation, a phenotype "
            "synopsis, a confidence from 1 to 5 and every reference. query: words in "
            "symbols, traits, synopses and citations (authors). trait: an ontology "
            "accession or a trait name. gene: an ID or symbol: its records, records on its "
            "pangene set (the same locus in other accessions and annotation versions), and "
            "the curated genes of its Legume.fam3 family, for asking whether homologs "
            "share a function. family: a Legume.fam3 family ID or a gene, for the "
            "family's curated genes. No arguments: coverage by species. Records below "
            "min_confidence (default 3) are counted, not shown. A record is evidence for "
            "its own gene; for a family member or ortholog it is a hypothesis to test "
            "with synteny or a phylogeny. No record means not curated, not no function. "
            "These are curated, unlike mine_gene_description's automated descriptions."),
        parameters={"type": "object", "properties": {
            "query": {"type": "string",
                      "description": "Words, all required, matched at word starts "
                                     "('nodul' finds nodulation; in symbols anywhere: "
                                     "GA3ox finds GmGA3ox1): symbols, gene names, traits, "
                                     "synopses, comments and citations."},
            "trait": {"type": "string",
                      "description": "An ontology accession (TO:0002616, GO:0009877) or "
                                     "a trait name ('flowering time')."},
            "gene": {"type": "string",
                     "description": "A gene ID (bare or <abbrev>.<strain>.gnmN.annN."
                                    "<name>) or a curated symbol."},
            "family": {"type": "string",
                       "description": "A Legume.fam3 family ID (Legume.fam3.02527), or a "
                                      "gene or symbol whose family to use."},
            "taxon": {"type": "string",
                      "description": "Keep one species or genus: Latin name, common name "
                                     "or abbreviation."},
            "min_confidence": {"type": "integer", "minimum": 1, "maximum": 5,
                               "description": "Lowest confidence shown, 1-5 (default 3; "
                                              "1 and 2 are low confidence)."},
            "max_results": {"type": "integer",
                            "description": "Records per page, 1-50 (default 10)."},
            "offset": {"type": "integer",
                       "description": "Records to skip; the reply names the next offset."},
        }},
        read_only=True, run=run, open_world=False)]
