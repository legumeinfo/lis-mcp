"""What samtools, bcftools and tabix files print, as typed rows for a structured result.

Pure functions over text: `command` reads a subcommand's stdout, `line` one line of an
indexed file. Each row is (record kind, fields) as `contract.py` defines them. Columns keep
the names their format gives them and every value keeps its own text, so nothing is lost by
reading it here. Text in no format known here is kept as a `document_part`, never forced
into columns.
"""
import re

from .packets import native, quantity, text as clean, whole

_NUCLEOTIDES = re.compile(r"^[ACGTUNRYSWKMBDHV*.\-]*$", re.IGNORECASE)
_REFERENCE_OPS = re.compile(r"(\d+)[MDN=X]")
_FLAGSTAT = re.compile(r"^(\d+) \+ (\d+) (.+)$")
_SAM_HEADER = re.compile(r"^@[A-Z][A-Z]\t|^@CO")
_LABEL = re.compile(r"^#?\s*(?:\[\d+\])?")
_FASTQ_COMMANDS = {"fastq", "bam2fq", "fqidx", "import"}
_VCF_COMMANDS = {"view", "call", "norm", "filter", "annotate", "concat", "merge", "isec",
                 "sort", "reheader", "convert", "csq", "mpileup", "head", "plugin"}

GFF = ("seqid", "source", "type", "start", "end", "score", "strand", "phase", "attributes")
BED = ("chrom", "chromStart", "chromEnd", "name", "score", "strand", "thickStart", "thickEnd",
       "itemRgb", "blockCount", "blockSizes", "blockStarts")
SAM = ("QNAME", "FLAG", "RNAME", "POS", "MAPQ", "CIGAR", "RNEXT", "PNEXT", "TLEN", "SEQ", "QUAL")
VCF = ("CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO", "FORMAT")
# Columns of the tables that print none, by subcommand.
COLUMNS = {"idxstats": ("reference", "length", "mapped", "unmapped"),
           "depth": ("reference", "position", "depth"),
           "bedcov": BED[:3],
           "mpileup": ("reference", "position", "reference_base", "depth", "bases",
                       "base_qualities")}


def field(name, value, path=None):
    """A value read from text, typed by how it is written; '.' is the formats' missing."""
    if value in (".", ""):
        return native(name, None, path)
    entry = native(name, value, path)
    if re.fullmatch(r"[+-]?\d+", value):
        entry["datatype"] = "integer"
    elif re.fullmatch(r"[+-]?(\d+\.\d*|\.?\d+)([eE][+-]?\d+)?", value):
        entry["datatype"] = "decimal"
    return entry


def segment(contig, start, end, convention="one_based_closed"):
    """A region, or None when the values are not one."""
    start, end = whole(start), whole(end)
    if not clean(contig) or contig in ("*", ".") or start is None or end is None or end < start \
            or (convention == "one_based_closed" and start < 1):
        return None
    return {"contig": contig, "start": start, "end": end, "convention": convention}


def named(cells, names):
    """Cells as fields under `names`, then `column_N` for those past them."""
    return [field(names[i] if i < len(names) else f"column_{i + 1}", cell, f"/{i}")
            for i, cell in enumerate(cells)]


def _pairs(joined, prefix):
    """'A=1;B' as fields under `prefix`; a key with no value is a flag that is set."""
    out = []
    for part in joined.split(";"):
        key, eq, value = part.partition("=")
        if key.strip():
            out.append(field(key.strip(), value.strip(), f"/{prefix}/{key.strip()}") if eq else
                       native(key.strip(), True, f"/{prefix}/{key.strip()}"))
    return out


def format_of(name) -> str:
    """The format an indexed file's name declares."""
    match = re.search(r"\.(gff3?|gtf|bed|vcf|sam|paf|tsv|txt)(?:\.b?gz)?$", name or "",
                      re.IGNORECASE)
    kind = match.group(1).lower() if match else "tsv"
    return {"gff3": "gff", "gtf": "gff", "txt": "tsv"}.get(kind, kind)


def line(kind, raw):
    """(region, fields) of one line of a `kind` file."""
    cells = raw.split("\t")
    if kind == "gff" and len(cells) >= 8:
        fields = named(cells[:8], GFF)
        if len(cells) > 8:
            fields += _pairs(cells[8], "attributes") if "=" in cells[8] else \
                [field("attributes", cells[8], "/8")]
        return segment(cells[0], cells[3], cells[4]), fields
    if kind == "bed" and len(cells) >= 3:
        return segment(*cells[:3], "zero_based_half_open"), named(cells, BED)
    if kind == "vcf" and len(cells) >= 8:
        row = _variant(cells, ())
        return row["region"], [field("ID", cells[2], "/2"), field("REF", cells[3], "/3"),
                               field("ALT", cells[4], "/4"),
                               field("FILTER", cells[6], "/6")] + row["fields"]
    return None, named(cells, ())


# --- the formats a command prints ---------------------------------------------------------
def _variant(cells, samples):
    end = re.search(r"(?:^|;)END=(\d+)", cells[7])
    start = whole(cells[1])
    last = max(int(end.group(1)) if end else 0, (start or 0) + max(1, len(cells[3])) - 1)
    fields = [field("QUAL", cells[5], "/5")]
    fields += _pairs(cells[7], "INFO") if cells[7] != "." else []
    if len(cells) > 9:
        keys = cells[8].split(":")
        for i, cell in enumerate(cells[9:]):
            sample = samples[i] if i < len(samples) else f"sample_{i + 1}"
            fields += [field(key, value, f"/FORMAT/{sample}/{key}")
                       for key, value in zip(keys, cell.split(":"))]
    return {"variant_id": None if cells[2] == "." else cells[2],
            "region": segment(cells[0], start, last) or
            {"contig": cells[0] or "unknown", "start": start or 0, "end": max(last, start or 0),
             "convention": "unknown"},
            "reference": cells[3],
            "alternates": [a for a in cells[4].split(",") if a not in (".", "")],
            "filters": [f for f in cells[6].split(";") if f not in (".", "")],
            "fields": fields}


def _alignment(cells):
    start = whole(cells[3])
    length = sum(int(n) for n in _REFERENCE_OPS.findall(cells[5])) or 1
    fields = [field(name, "." if value == "*" else value, f"/{i}")
              for i, (name, value) in enumerate(zip(SAM, cells)) if i > 5]
    for tag in cells[11:]:
        name, _, rest = tag.partition(":")
        fields.append(field(name, rest.partition(":")[2], f"/tags/{name}"))
    mapq = whole(cells[4])
    return {"read_id": cells[0], "flag": whole(cells[1]),
            "region": segment(cells[2], start, (start or 0) + length - 1),
            "mapq": None if mapq == 255 else mapq,
            "cigar": None if cells[5] == "*" else cells[5], "fields": fields}


def _sequence(name, seq, quality=None):
    return ("sequence", {"identifier": name or "(unnamed)", "sequence": seq or None,
                         "alphabet": "DNA" if _NUCLEOTIDES.match(seq) else "protein",
                         "length": len(seq), "quality": quality})


def _fasta(lines):
    rows, name, parts = [], None, []
    for raw in lines + [">"]:
        if raw.startswith(">"):
            if name is not None:
                rows.append(_sequence(name, "".join(parts)))
            name, parts = raw[1:].strip(), []
        else:
            parts.append(raw.strip())
    return rows


def _fastq(lines):
    return [_sequence(lines[i][1:].strip(), lines[i + 1].strip(), lines[i + 3] or None)
            for i in range(0, len(lines) - 3, 4)]


def _statistic(section, metric, value, scope=None):
    return ("statistic", {"section": section, "metric": metric, "scope": scope,
                          "measurement": quantity(value)})


def _table(sub, lines, names=(), fmt="tsv"):
    rows, ordinal = [], 0
    for raw in lines:
        cells = raw.split("\t")
        if raw.startswith("#") and not ordinal:
            names = [_LABEL.sub("", c).strip() or f"column_{i + 1}"
                     for i, c in enumerate(cells)]
            continue
        region = None
        if sub in ("depth", "mpileup") and len(cells) > 1:
            region = segment(cells[0], cells[1], cells[1])
        elif sub == "bedcov" and len(cells) > 2:
            region = segment(*cells[:3], "zero_based_half_open")
        elif sub == "coverage" and len(cells) > 2:
            region = segment(*cells[:3])
        rows.append(("tabular", {"format": fmt, "ordinal": ordinal, "region": region,
                                 "fields": named(cells, names)}))
        ordinal += 1
    return rows


def _stats(module, lines):
    """`stats` of either program: SN lines are figures, the others tables whose columns a
    comment above them names (bcftools), kept with the comments."""
    rows, columns, counts = [], {}, {}
    for raw in lines:
        cells = raw.split("\t")
        if raw.startswith("#"):
            label = raw.lstrip("# ").split("\t")[0]
            if module == "bcftools" and len(cells) > 1:
                columns[label] = [_LABEL.sub("", c).strip() for c in cells[1:]]
            rows.append(("header", {"format": "stats", "ordinal": len(rows), "line": raw}))
        elif cells[0] == "SN" and len(cells) >= 3:
            metric, value = (cells[2], cells[3]) if module == "bcftools" and len(cells) > 3 \
                else (cells[1], cells[2])
            rows.append(_statistic("SN", metric.rstrip(":"), value,
                                   f"id {cells[1]}" if module == "bcftools" else None))
        else:
            n = counts[cells[0]] = counts.get(cells[0], 0) + 1
            rows.append(("tabular", {"format": f"stats:{cells[0]}", "ordinal": n - 1,
                                     "region": None,
                                     "fields": named(cells[1:], columns.get(cells[0], ()))}))
    return rows


def _query_columns(argv):
    """The column names a plain `bcftools query -f` format spells out."""
    for i, tok in enumerate(argv):
        value = argv[i + 1] if tok in ("-f", "--format") and i + 1 < len(argv) else \
            tok[2:] if tok.startswith("-f") else tok.partition("=")[2] \
            if tok.startswith("--format=") else ""
        if value and "[" not in value:
            return [c.strip().lstrip("%") or f"column_{n + 1}" for n, c in
                    enumerate(re.sub(r"\\n$|\n$", "", value).replace("\\t", "\t").split("\t"))]
    return ()


def command(module, sub, argv, out, truncated=False):
    """(format, disposition, rows) of one subcommand's stdout. `truncated` when the output
    was cut, so its last line may be half a line and is left out."""
    lines = [x for x in out.splitlines() if x.strip()]
    if truncated and not out.endswith("\n") and len(lines) > 1:
        lines = lines[:-1]
    if not lines:
        return "none", "empty", []
    first = lines[0]
    if len(lines) == 1 and re.fullmatch(r"\s*\d+\s*", first):
        return "count", "rows", [_statistic(sub, "count", first)]
    if sub == "stats":
        return "stats", "rows", _stats(module, lines)
    if sub == "flagstat" and _FLAGSTAT.match(first):
        rows = []
        for raw in lines:
            match = _FLAGSTAT.match(raw)
            if match:
                rows += [_statistic("flagstat", match.group(3), match.group(n), scope)
                         for n, scope in ((1, "QC-passed reads"), (2, "QC-failed reads"))]
        return "flagstat", "rows", rows
    if first.startswith(">"):
        return "fasta", "rows", _fasta(lines)
    if first.startswith("@") and module == "samtools" and sub in _FASTQ_COMMANDS:
        return "fastq", "rows", _fastq(out.splitlines())
    if module == "samtools" and (_SAM_HEADER.match(first)
                                 or sub in ("view", "head") and first.count("\t") >= 10):
        rows = []
        for raw in lines:
            cells = raw.split("\t")
            rows.append(("header", {"format": "sam", "ordinal": len(rows), "line": raw})
                        if _SAM_HEADER.match(raw) or len(cells) < 11 else
                        ("alignment", _alignment(cells)))
        return "sam", "rows", rows
    if first.startswith(("##fileformat=VCF", "#CHROM\t")) or (
            module == "bcftools" and sub in _VCF_COMMANDS and first.count("\t") >= 7):
        rows, samples = [], ()
        for raw in lines:
            cells = raw.split("\t")
            if raw.startswith("#CHROM"):
                samples = cells[9:]
            rows.append(("header", {"format": "vcf", "ordinal": len(rows), "line": raw})
                        if raw.startswith("#") or len(cells) < 8 else
                        ("variant", _variant(cells, samples)))
        return "vcf", "rows", rows
    if any("\t" in raw for raw in lines[:20]):
        names = _query_columns(argv) if sub == "query" else COLUMNS.get(sub, ())
        return "tsv", "rows", _table(sub, lines, names)
    return "text", "non_tabular", [("document_part", {
        "media_type": "text/plain", "ordinal": 0, "part_type": sub, "truncated": truncated,
        "text": out})]
