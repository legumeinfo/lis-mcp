"""The NCBI tools: `ncbi_datasets` (genome assemblies, the datasets CLI) and
`ncbi_entrez` (EDirect: esearch, then esummary or efetch).

Both shell out to NCBI's own programs, with an argv list and never a shell, and each is
served only where its programs are installed. `_cli_raw` is also how verify_ids checks
assembly accessions with the datasets program.
"""
import asyncio
import io
import json
import os
import re
import shutil
import signal
import subprocess

from . import config, packets, records
from .packets import projection
from .results import MAX_CHARS, _cap, count_phrase
from .tool import Tool


# --- running NCBI's programs (datasets and EDirect) ---------------------------
def _ncbi_env() -> dict:
    """The environment the NCBI programs run in: the server's, with EDirect's `EMAIL` set
    to LIS_MCP_CONTACT_EMAIL, else an `EMAIL` the operator already set, else the
    obviously fake default. Never left unset, which would send user@host."""
    email = (os.environ.get("LIS_MCP_CONTACT_EMAIL") or os.environ.get("EMAIL")
             or config.contact_email())
    return {**os.environ, "EMAIL": email}


def _exec(argv: list, stdin: bytes = None, timeout: int = 90) -> subprocess.CompletedProcess:
    """`subprocess.run` for the NCBI CLIs, with two differences that matter for EDirect.

    stdin is /dev/null unless bytes are piped: EDirect `cat`s a non-terminal stdin, and
    the inherited one is the MCP client's pipe under stdio. And the CLI runs in its own
    process group, killed whole on timeout: EDirect is bash running curl loops, and
    killing only the script leaves them fetching (and holding our output pipe).

    EDirect also sends NCBI a contact address with every request, and without `EMAIL`
    it builds one from the username and the host name. It gets the address the
    scholarly APIs get instead (`_ncbi_env`)."""
    p = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         start_new_session=True, env=_ncbi_env())
    try:
        out, err = p.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass        # the whole group exited between the timeout and the kill
        p.communicate()
        raise
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def _run_cli(argv: list, stdin: bytes = None, timeout: int = 90, facts=None) -> str:
    """Run a local CLI (no shell — argv list) and return capped stdout, or an error.
    `facts` learns the whole output."""
    try:
        p = _exec(argv, stdin, timeout)
    except FileNotFoundError:
        return f"error: '{argv[0]}' is not installed on this machine."
    except subprocess.TimeoutExpired:
        return f"error: '{argv[0]}' timed out after {timeout}s."
    out = p.stdout.decode("utf-8", "replace").strip()
    err = p.stderr.decode("utf-8", "replace").strip()
    if p.returncode != 0 and not out:
        return f"[exit {p.returncode}] {err or '(no output)'}"
    if facts is not None:
        facts["out"] = out
    return _cap(out + (f"\n[stderr] {err}" if err else "")) or "(empty output)"


def _cli_raw(argv: list, stdin: bytes = None, timeout: int = 120):
    """Run a local CLI; return (stdout_text, error_message_or_None) — raw stdout for
    callers that need to parse it (unlike _run_cli, which caps and formats)."""
    if shutil.which(argv[0]) is None:
        return None, f"__missing__{argv[0]}"
    try:
        p = _exec(argv, stdin, timeout)
    except subprocess.TimeoutExpired:
        return None, f"error: '{argv[0]}' timed out after {timeout}s."
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace").strip()
    if p.returncode != 0 and not out.strip():
        return None, f"[{argv[0]} exit {p.returncode}] {err or '(no output)'}"
    return out, None


# --- NCBI: `datasets` and EDirect -------------------------------------------------------
# Each tool is served only where its programs are installed (`ncbi_programs_installed`),
# so neither its description nor its replies need to say what to do when one is missing.
NCBI_PROGRAMS = {"ncbi_datasets": ("datasets",),
                 "ncbi_entrez": ("esearch", "efetch", "esummary")}


def ncbi_programs_installed(tool: str) -> bool:
    return all(shutil.which(p) for p in NCBI_PROGRAMS[tool])


def _missing(tool: str) -> str:
    """Only reached if a program vanished after the server started."""
    return f"error: {tool} is unavailable on this server: do not retry; use another route."


# `datasets` subcommands that only READ from NCBI. `download`/`rehydrate` write files
# to disk, so they are blocked to keep this tool genuinely read-only.
_DATASETS_READONLY = {"summary", "taxonomy", "version"}
# A notice `datasets` prints on stderr whenever NCBI has released a newer client: it says
# nothing about the result, and the model would read it as something to act on.
_DATASETS_NAG = re.compile(r"^New version of client .*$\n?", re.M)


def _datasets(argv: list):
    """Run `datasets`; (stdout, error_or_None) with the upgrade notice removed."""
    out, err = _cli_raw(["datasets", *argv])
    if err and err.startswith("__missing__"):
        return None, _missing("ncbi_datasets")
    if err:
        err = _DATASETS_NAG.sub("", err).strip()
    return out, err


def _ncbi_datasets(args) -> str:
    """NCBI's `datasets` program. With `taxon`, the public genome assemblies for it as a
    ranked table; with `args`, the program itself, read-only subcommands only. `args`
    that ask for a taxon's genomes get the same table: the raw JSON for that question
    overruns the character cap within one or two assemblies, without saying how many
    there were."""
    argv = args.get("args")
    taxon = (args.get("taxon") or "").strip()
    if argv in (None, []) and taxon:
        return _assembly_table(taxon, [])
    if not isinstance(argv, list) or not argv:
        return ('error: pass "taxon" (e.g. "Glycine max") for its genome assemblies, or '
                '"args" as a list, e.g. ["summary","gene","symbol","FT2a","--taxon",'
                '"Glycine max"]')
    argv = [str(a) for a in argv]
    sub = argv[0].strip().lower()
    if sub not in _DATASETS_READONLY:
        return (f"error: subcommand '{sub}' is not permitted (this tool is read-only). "
                f"Allowed: {', '.join(sorted(_DATASETS_READONLY))}. "
                "Writing/downloading (e.g. 'download', 'rehydrate') is disabled.")
    if [a.lower() for a in argv[:3]] == ["summary", "genome", "taxon"] and len(argv) > 3:
        table = _assembly_table(argv[3], [a for a in argv[4:] if a != "--as-json-lines"],
                                fall_back=True)
        if table is not None:
            return table
    out, err = _datasets(argv)
    if err and out is None:
        return err
    _project_datasets(argv, out)
    return _records(out, "record(s)")


@projection
def _project_datasets(rec, argv, out):
    """ncbi_datasets with args: one `dataset` per record the program printed, its values
    kept by JSON Pointer. The arguments are not repeated: only the subcommand is."""
    sub = argv[0].strip().lower()
    entity = next((a.lower() for a in argv[1:] if not a.startswith("-")), sub)
    mode = {"version": "version", "taxonomy": "taxonomy"}.get(
        sub, "taxonomy" if entity == "taxonomy" else "summary")
    rec.query(mode, subcommand=sub, entity=None if sub == "version" else entity,
              format="json")
    src = rec.source("NCBI Datasets", retrieved_at=packets.now())
    if mode == "version":
        found = re.search(r"\d+(?:\.\d+)+\S*", out or "")
        rec.add("client_version", src, version=found and found.group(0))
        rec.page("version", 1)
        return
    lines = [line for line in (out or "").splitlines() if line.strip()]
    parsed, total = [], None
    try:
        docs = [json.loads(out)] if lines else []
    except ValueError:
        docs = None
    if docs is None:
        try:
            docs = [json.loads(line) for line in lines]
        except ValueError:
            docs = None
    if docs is None:                       # a table or help text: its lines, unread
        rec.add("dataset", src, entity=entity, fields=[
            packets.native("line", line, f"/{i}") for i, line in enumerate(lines[:400])])
        rec.note("format.not_records", "the program printed text, not JSON records: its lines "
                 "are kept as they are.")
        rec.page("record", end="capped" if len(lines) > 400 else "exhausted")
        return
    for doc in docs:                       # one document holds its records in `reports`
        inner = doc.get("reports") if isinstance(doc, dict) else None
        if isinstance(inner, list):
            parsed += inner
            total = packets.whole(doc.get("total_count"))
        elif doc not in ({}, {"total_count": 0}):
            parsed.append(doc)
    clipped = 0
    for item in parsed:
        fields, lost = packets.flatten(item)
        clipped += bool(lost)
        ids = {f["path"].rsplit("/", 1)[-1]: f["lexical"] for f in reversed(fields)
               if f["path"].count("/") <= 2}
        rec.add("dataset", src, entity=entity, fields=fields, native_id=next(
            (ids[k] for k in ("accession", "gene_id", "tax_id", "taxId") if ids.get(k)), None))
    if clipped:
        rec.note("fields.capped", f"{clipped} record(s) have more values than are listed.")
    rec.page("record", max(total or 0, len(parsed)))


@projection
def _project_assemblies(rec, taxon, rows, note=""):
    """ncbi_datasets for a taxon: its public genome assemblies. `rows` are the records."""
    rec.query("assemblies", taxon=taxon, sort="level,release_date_desc")
    src = rec.source("NCBI Datasets", retrieved_at=packets.now())
    for r in rows[:_ASSEMBLY_ROWS]:
        info, stats = r.get("assembly_info") or {}, r.get("assembly_stats") or {}
        organism = r.get("organism") or {}
        names = organism.get("infraspecific_names") or {}
        rec.add("assembly_record", src, locator=r["accession"],
                taxon=records.taxon(organism.get("organism_name"), organism.get("tax_id")),
                accession={"namespace": "INSDC assembly" if r["accession"].startswith("GCA")
                           else "RefSeq assembly", "value": r["accession"],
                           "field": "accession"},
                paired=r.get("paired_accession")
                or (info.get("paired_assembly") or {}).get("accession"),
                level=info.get("assembly_level"), assembly_name=info.get("assembly_name"),
                cultivar=names.get("cultivar") or names.get("ecotype") or names.get("strain"),
                project=_first_bioproject(info) or None,
                release_date=info.get("release_date"),
                contig_n50=packets.whole(stats.get("contig_n50")))
    if note:
        rec.note("assembly.none", note, "info")
    rec.page("assembly", len(rows))


def _records(out: str, noun: str) -> str:
    """Raw program output, cut on whole lines (one JSON record each, for json-lines) so
    no record arrives half-read, with how many were shown of how many."""
    lines = [line for line in (out or "").splitlines() if line.strip()]
    if not lines:
        return "(empty output)"
    if not lines[0].lstrip().startswith("{") or len(lines) == 1:
        return _cap("\n".join(lines))
    kept, used = [], 0
    for line in lines:
        if used + len(line) + 1 > MAX_CHARS:
            break
        kept.append(line)
        used += len(line) + 1
    if not kept:
        return (f"showing part of 1 of {len(lines)} {noun} (one record exceeds "
                f"{MAX_CHARS:,} characters; narrow the query):\n" + _cap(lines[0]))
    more = ("" if len(kept) == len(lines)
            else " (the rest exceed the character cap; narrow the query)")
    return f"{count_phrase(len(kept), len(lines), noun)}{more}:\n" + "\n".join(kept)


def _first_bioproject(ai: dict) -> str:
    if ai.get("bioproject_accession"):
        return ai["bioproject_accession"]
    for lin in (ai.get("bioproject_lineage") or []):
        for bp in (lin.get("bioprojects") or []):
            if bp.get("accession"):
                return bp["accession"]
    return ""


_ASSEMBLY_ROWS = 50
_LEVEL_RANK = {"Complete Genome": 0, "Chromosome": 1, "Scaffold": 2, "Contig": 3}


def _assembly_table(taxon: str, flags: list, fall_back: bool = False):
    """'What genome assemblies does NCBI hold for this taxon?': `datasets summary genome
    taxon` as a table, most complete first, counted in full. `flags` (e.g. --reference)
    pass through. With `fall_back`, output that is not assembly records returns None,
    so the caller can show it raw instead."""
    taxon = taxon.strip()
    out, err = _datasets(["summary", "genome", "taxon", taxon, *flags, "--as-json-lines"])
    if err and out is None:
        low = err.lower()
        if "no genome data" in low or "no assemblies" in low or "no records" in low:
            _project_assemblies(taxon, [], "NCBI knows the taxon and holds no public genome "
                                           "assembly for it.")
            return (f"No genome assemblies are currently available in NCBI for "
                    f"taxon '{taxon}' (the name resolves, but no genome data exists).")
        return err
    rows = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(r, dict) or "accession" not in r:
            continue
        ai = r.get("assembly_info") or {}
        st = r.get("assembly_stats") or {}
        org = r.get("organism") or {}
        rows.append((r.get("accession") or "?",
                     ai.get("assembly_level") or "?",
                     str(st.get("contig_n50") or "?"),
                     ai.get("release_date") or "?",
                     _first_bioproject(ai) or "-",
                     org.get("organism_name") or "?", r))
    if not rows:
        if fall_back and out.strip():
            return None
        _project_assemblies(taxon, [], "the search ran and returned no assembly.")
        return f"No assemblies found in NCBI for taxon '{taxon}'."
    # Count everything the program returned, then show the most complete assemblies
    # first (level, then newest), so the displayed slice is the informative one and the
    # header never presents the display cap as the total.
    rows.sort(key=lambda r: (_LEVEL_RANK.get(r[1], 9), -int(re.sub(r"\D", "", r[3]) or 0)))
    _project_assemblies(taxon, [r[-1] for r in rows])
    total, rows = len(rows), rows[:_ASSEMBLY_ROWS]
    hdr = (f"{count_phrase(len(rows), total, 'assembly(ies)')} for '{taxon}', most complete "
           "first (accession | level | contig N50 | date | BioProject | organism):\n")
    body = "\n".join(f"  {acc}  [{lvl}]  contigN50={n50}  {date}  {bp}  {name}"
                     for acc, lvl, n50, date, bp, name, _raw in rows)
    return _cap(hdr + body)


def _edirect_slice(retmax: int) -> list:
    """efetch/esummary flags for the first `retmax` records. Both bounds, always: with
    `-stop` alone, EDirect's LimitUidList (through 26.4 at least) keeps every UID, and a
    broad SRA query then fetches tens of thousands of records, 5 per request."""
    return ["-start", "1", "-stop", str(retmax)]


def _esearch(db: str, query: str):
    """(envelope bytes, total hits or None), or an error string."""
    try:
        p = _exec(["esearch", "-db", db, "-query", query], timeout=60)
    except FileNotFoundError:
        return _missing("ncbi_entrez")
    except subprocess.TimeoutExpired:
        return "error: 'esearch' timed out after 60s."
    if p.returncode != 0 and not p.stdout.strip():
        return f"[esearch exit {p.returncode}] {p.stderr.decode('utf-8', 'replace').strip()}"
    # esearch prints an ENTREZ_DIRECT envelope whose <Count> is the total hit count.
    found = re.search(rb"<Count>(\d+)</Count>", p.stdout or b"")
    return p.stdout, (int(found.group(1)) if found else None)


def _ncbi_entrez(args) -> str:
    """Entrez through EDirect: esearch on one database, piped to esummary (default) or
    efetch. Two databases come back as tables, because their raw records overrun the
    character cap within a few records: 'sra' as runs (from efetch runinfo) and 'gene'
    as GeneID, symbol, location and aliases (from esummary). Giving `format` returns the
    raw record instead, as it does for every other database."""
    db = (args.get("db") or "").strip().lower()
    query = (args.get("query") or "").strip()
    if not db or not query:
        return 'error: provide "db" (e.g. "gene","sra","nuccore","pubmed") and "query"'
    action = (args.get("action") or "esummary").strip()
    if action not in ("esummary", "efetch"):
        return 'error: "action" must be "esummary" or "efetch"'
    fmt = str(args.get("format") or "").strip()
    retmax = max(1, min(int(args.get("retmax") or 20), 200))
    searched = _esearch(db, query)
    if isinstance(searched, str):
        return searched
    search, total = searched
    if db == "sra" and not fmt:
        return _sra_table(query, retmax, search, total)
    if db == "gene" and action == "esummary" and not fmt:
        return _gene_table(query, retmax, search, total)
    fetch_argv = [action, *_edirect_slice(retmax)]
    if action == "efetch" and fmt:
        fetch_argv += ["-format", fmt]
    facts = {}
    out = _run_cli(fetch_argv, stdin=search, facts=facts)
    if not out.startswith(("error", "[")):
        _project_entrez(args, db, query, action, fmt, facts.get("out", ""), total, retmax)
    if total is not None and not out.startswith(("error", "[")):
        out = (f"(the search matched {total:,} record(s); fetched at most {retmax})\n"
               + out)
    return out


def _entrez_query(rec, mode, db, query, action, fmt, total, shown):
    """The question and its source. An Entrez search counts its hits, which are not always
    the records returned (one SRA hit can be several runs)."""
    rec.query(mode, db=db, query=query, action=action, format=fmt, sort="entrez_order")
    src = rec.source("NCBI Entrez", db, retrieved_at=packets.now())
    if total is not None:
        rec.note("search.matched", f"the search matched {total:,} record(s) of {db}; at most "
                 f"{shown} were fetched.", "info", source=src)
    return src


def _entrez_id(node):
    return node.get("uid") or node.findtext("Id")


@projection
def _project_entrez(rec, args, db, query, action, fmt, out, total, retmax):
    """ncbi_entrez for a database without its own table: each document summary as typed
    fields, or the fetched records as the format writes them."""
    import xml.etree.ElementTree as ET
    src = _entrez_query(rec, action, db, query, action, fmt, total, retmax)
    if action == "efetch":
        body = out.strip()
        limit = packets.MAX_BYTES // 3
        if body:
            rec.add("entrez_record", src, database=db, format=fmt or "native", body=body[:limit])
        if len(body) > limit:
            rec.partial = True
            rec.note("body.truncated", "the fetched records are longer than one result: the "
                     "text is cut. Lower retmax.")
        rec.page("response", end="exhausted" if total is not None and total <= retmax
                 and len(body) <= limit else "unknown" if total is None else "capped")
        return
    blocks, unread = re.findall(r"<DocumentSummary\b.*?</DocumentSummary>", out, re.S), 0
    for block in blocks:
        try:
            node = ET.fromstring(block)
        except ET.ParseError:
            unread += 1
            continue
        fields, lost = _xml_fields(node)
        rec.add("entrez_record", src, database=db, native_id=_entrez_id(node), format="docsum",
                fields=fields)
        if lost:
            rec.note("fields.capped", "a record has more values than are listed.")
    if unread or (out.strip() and not blocks and total):
        rec.partial = True
        rec.note("record.unparsed", "some of the response could not be read as records.",
                 source=src)
    rec.page("record", total if total is not None and not unread
             and total >= len(rec.records) else None)


def _xml_fields(node, limit=400):
    """The text and attributes of an XML record as `native` fields, by element path, and
    how many past `limit` were left out."""
    out = []

    def walk(element, path):
        for name, value in element.attrib.items():
            out.append(packets.native(name, value, f"{path}/@{name}"))
        children = list(element)
        if not children and (element.text or "").strip():
            out.append(packets.native(element.tag, element.text.strip(), path))
        seen = {}
        for child in children:
            seen[child.tag] = seen.get(child.tag, 0) + 1
            walk(child, f"{path}/{child.tag}[{seen[child.tag]}]")
    walk(node, "")
    return out[:limit], max(0, len(out) - limit)


@projection
def _project_runs(rec, query, rows, total, retmax):
    """ncbi_entrez on sra: one record per run. `rows` are runinfo rows."""
    src = _entrez_query(rec, "sra", "sra", query, "efetch", "runinfo", total, retmax)
    for row in rows:
        rec.add("run", src, locator=row["Run"], run_id=row["Run"], project=row.get("BioProject"),
                sample=row.get("BioSample"), organism=row.get("ScientificName"),
                strategy=row.get("LibraryStrategy"), bases=packets.whole(row.get("bases")),
                fields=[packets.native(k, v) for k, v in row.items() if k and v
                        and k not in ("Run", "BioProject", "BioSample", "ScientificName",
                                      "LibraryStrategy", "bases")])
    rec.page("run", end="unknown" if total is None else
             "capped" if total > retmax or len(rows) >= retmax and total > len(rows)
             else "exhausted")


@projection
def _project_ncbi_genes(rec, query, nodes, unread, total, retmax):
    """ncbi_entrez on gene: one record per NCBI Gene, its location 1-based and closed."""
    src = _entrez_query(rec, "gene", "gene", query, "esummary", "", total, retmax)
    for d in nodes:
        current = d.findtext("CurrentID") or "0"
        status = {"0": "live", "": "live", "1": "secondary", "2": "discontinued"}.get(
            (d.findtext("Status") or "").strip(), "unknown")
        status = "replaced" if status == "secondary" and current != "0" else status
        info = d.find("GenomicInfo/GenomicInfoType")
        region, side = None, "unknown"
        if info is not None and (info.findtext("ChrStart") or "").isdigit() \
                and (info.findtext("ChrStop") or "").isdigit() and info.findtext("ChrAccVer"):
            start, stop = int(info.findtext("ChrStart")), int(info.findtext("ChrStop"))
            region = {"contig": info.findtext("ChrAccVer"), "start": min(start, stop) + 1,
                      "end": max(start, stop) + 1, "convention": "one_based_closed"}
            side = "-" if start > stop else "+"
        gid = _entrez_id(d)
        rec.add("gene_record", src, locator=f"GeneID:{gid}", gene_id=gid, status=status,
                symbol=d.findtext("Name"), description=d.findtext("Description"),
                aliases=[a.strip() for a in (d.findtext("OtherAliases") or "").split(",")
                         if a.strip()],
                replacement=current if status == "replaced" else None,
                taxon=records.taxon(d.findtext("Organism/ScientificName"),
                                    d.findtext("Organism/TaxID")), region=region, strand=side,
                fields=[packets.native(c.tag, c.text.strip()) for c in d
                        if not len(c) and (c.text or "").strip() and c.tag not in (
                            "Id", "Name", "Description", "Status", "CurrentID",
                            "OtherAliases")])
    if unread:
        rec.partial = True
        rec.note("record.unparsed", f"{unread} record(s) of the response could not be read.",
                 source=src)
    if not nodes and _DOTTED_LOCUS.search(query):
        rec.note("query.locus_name", "NCBI Gene does not index another annotation's dotted "
                 "locus names, so this empty search is not an absence.")
    rec.page("gene", total if total is not None and total >= len(nodes) and not unread
             else None)


def _sra_table(query: str, retmax: int, search: bytes, total) -> str:
    """'Is there public sequencing data for X?': efetch runinfo (CSV) as rows."""
    out, err = _cli_raw(["efetch", "-format", "runinfo", *_edirect_slice(retmax)],
                        stdin=search)
    if err:
        return _missing("ncbi_entrez") if err.startswith("__missing__") else err
    import csv
    rows, found = [], []
    for row in csv.DictReader(io.StringIO(out)):
        run = row.get("Run")
        if not run:
            continue
        found.append(row)
        rows.append((run, row.get("Platform") or "?", row.get("Model") or "?",
                     row.get("spots") or "?", row.get("bases") or "?",
                     row.get("LibraryLayout") or "?", row.get("ScientificName") or "?"))
        if len(rows) >= retmax:
            break
    _project_runs(query, found, total, retmax)
    if not rows:
        return f"No SRA runs found for '{query}'."
    # The Count is of SRA records (experiments/runs as indexed), so it can differ from the
    # number of run rows; label it as the search total, not as a run count.
    hdr = (f"{len(rows)} SRA run(s) for '{query}'"
           + (f" (the search matched {total:,} SRA record(s); raise retmax, max 200, to see more)"
              if total is not None and total > len(rows) else "")
           + " (run | platform | model | spots | bases | layout | organism):\n")
    body = "\n".join(f"  {r[0]}  {r[1]}/{r[2]}  spots={r[3]}  bases={r[4]}  {r[5]}  {r[6]}"
                     for r in rows)
    return _cap(hdr + body)


_GENE_STATUS = {"1": "secondary", "2": "discontinued"}
# NCBI Gene does not index Phytozome/LIS-style locus names (Phvul.003G044400) but lists
# the submitter's locus tag among a gene's aliases (PHAVU_003G044400): measured
# 2026-12-21, the first finds nothing and the second finds GeneID 137806392.
_DOTTED_LOCUS = re.compile(r"\b[A-Z][a-z]{3,5}\.\w*\d\w*")
_LOCUS_TAG_HINT = (" NCBI Gene lists another annotation's locus as a locus tag among its "
                   "aliases, usually the species' LIS abbreviation in capitals and an "
                   "underscore: search PHAVU_003G044400 for Phvul.003G044400. An empty "
                   "search under the dotted name is not an absence.")


def _gene_table(query: str, retmax: int, search: bytes, total) -> str:
    """NCBI Gene records as rows: GeneID, symbol, description, location and aliases.
    The aliases are why this table exists: NCBI often lists another annotation's locus
    name there (PHAVU_003G044400 for LOC137806392), the bridge to LIS's own genes."""
    import xml.etree.ElementTree as ET
    out, err = _cli_raw(["esummary", *_edirect_slice(retmax)], stdin=search)
    if err:
        return _missing("ncbi_entrez") if err.startswith("__missing__") else err
    rows, nodes, unread = [], [], 0
    # One DocumentSummarySet per EDirect batch, so parse the records one by one rather
    # than the output as one document.
    for block in re.findall(r"<DocumentSummary\b.*?</DocumentSummary>", out, re.S):
        try:
            d = ET.fromstring(block)
        except ET.ParseError:
            unread += 1
            continue
        nodes.append(d)
        gid = d.findtext("Id") or d.get("uid") or "?"
        status = _GENE_STATUS.get(d.findtext("Status") or "0", "")
        if status == "secondary" and (d.findtext("CurrentID") or "0") != "0":
            status = f"replaced by GeneID:{d.findtext('CurrentID')}"
        loc = ""
        info = d.find("GenomicInfo/GenomicInfoType")
        if info is not None and (info.findtext("ChrStart") or "").isdigit():
            start, stop = int(info.findtext("ChrStart")), int(info.findtext("ChrStop") or 0)
            lo, hi = min(start, stop) + 1, max(start, stop) + 1     # NCBI counts from 0
            loc = (f"{info.findtext('ChrAccVer') or '?'}:{lo:,}-{hi:,} "
                   f"({'-' if start > stop else '+'})")
        rows.append((f"GeneID:{gid}", d.findtext("Name") or "?",
                     d.findtext("Description") or "", loc or "no location",
                     d.findtext("OtherAliases") or "",
                     d.findtext("Organism/ScientificName") or "?", status))
    _project_ncbi_genes(query, nodes, unread, total, retmax)
    if not rows:
        return f"No NCBI Gene records found for '{query}'." + (
            _LOCUS_TAG_HINT if _DOTTED_LOCUS.search(query) else "")
    hdr = (f"{count_phrase(len(rows), total if total else len(rows), 'gene(s)')} for "
           f"'{query}' (GeneID | symbol | description | location, 1-based | aliases | "
           "organism):\n")
    body = "\n".join(
        f"  {gid}  {name}  {desc}  {loc}"
        + (f"  aliases: {aliases}" if aliases else "") + f"  {org}"
        + (f"  [{status}]" if status else "")
        for gid, name, desc, loc, aliases, org, status in rows)
    tail = ("\nPlace these on LIS genes with lis_gene genes={'ncbi': [...], 'collection': "
            "<annotation>}.") if any(r[3] != "no location" for r in rows) else ""
    return _cap(hdr + body + tail)


def _mk(name, description, params, sync_fn, read_only=True):
    async def run(a, _f=sync_fn):
        return await asyncio.to_thread(_f, a)
    return Tool(name=name, description=description, parameters=params,
                read_only=read_only, run=run)



def ncbi_tools() -> list:
    """The NCBI tools (read-only), each left out where its programs are not installed."""
    tools = [
        _mk("ncbi_datasets",
            "Public NCBI genome assemblies for a taxon (with taxon): accession, assembly "
            "level, contig N50, date, BioProject, organism, most complete first, at "
            "most 50 rows with the total. An empty result is a finding: no public "
            "genome as of today. Where NCBI annotates an LIS assembly, its RefSeq "
            "chromosome titles name that assembly. With args instead, NCBI's datasets "
            "program itself, read-only subcommands only (summary, taxonomy, version): "
            "genes, taxonomy, one accession's detail, e.g. ['summary','gene','symbol',"
            "'FT2a','--taxon','Glycine max'] or ['summary','genome','accession',"
            "'GCF_000004515.6']; whole records, counted.",
            {"type": "object",
             "properties": {"taxon": {"type": "string",
                                      "description": "Scientific name (e.g. 'Glycine "
                                                     "max') or NCBI taxid: its genome "
                                                     "assemblies as a table."},
                            "args": {"type": "array", "items": {"type": "string"},
                                     "description": "Instead of taxon: the datasets "
                                                    "subcommand and flags, e.g. "
                                                    "['summary', 'taxonomy', 'taxon', "
                                                    "'Vigna']."}}},
            _ncbi_datasets),
        _mk("ncbi_entrez",
            "NCBI Entrez search (EDirect) on one database: esearch, then esummary "
            "(default) or efetch, with the total matched. SRA sequencing runs (db "
            "'sra') come back as a table: run, platform, spots, bases, layout, organism; "
            "a taxon term also finds runs of associated organisms (symbionts, "
            "pathogens): check the organism column. NCBI Gene records (db 'gene') come "
            "back as a table: GeneID, symbol, description, location, and aliases, which "
            "often hold another annotation's locus name; a gene selector's ncbi form "
            "places these IDs on LIS genes, and RefSeq names can separate paralogs that "
            "LIS descriptions do not. Any other database (nuccore, protein, assembly, "
            "biosample, bioproject, taxonomy, pubmed), or a format, returns the raw "
            "record.",
            {"type": "object",
             "properties": {"db": {"type": "string",
                                   "description": "Entrez database, e.g. 'gene', 'sra', "
                                                  "'nuccore', 'bioproject', 'taxonomy'."},
                            "query": {"type": "string",
                                      "description": "Entrez query, e.g. 'Phaseolus "
                                                     "vulgaris[Organism] AND receptor "
                                                     "kinase[Title]'."},
                            "action": {"type": "string", "enum": ["esummary", "efetch"],
                                       "description": "'esummary' (default) or 'efetch'."},
                            "format": {"type": "string",
                                       "description": "efetch output format, e.g. "
                                                      "'fasta', 'gb', 'runinfo': the raw "
                                                      "record instead of a table."},
                            "retmax": {"type": "integer", "description": "1–200 (default 20)"}},
             "required": ["db", "query"]}, _ncbi_entrez),
    ]
    return [t for t in tools if ncbi_programs_installed(t.name)]
