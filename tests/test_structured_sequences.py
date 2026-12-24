"""Structured results of the tools that read, cut, link, index and report: what the packets
say about sequence, regions, written files and an issue's fate. Every effect lands in a
temporary workspace or on a faked GitHub."""
import hashlib

import pytest
import test_gene_tools as T
import test_tools_report as TR
from structured_shadow import last
from test_gene_tools import GM12, A, Bg, Cg, gcv_placed, placed, rc, world  # noqa: F401
from test_tools_pysam import _bcf, _read, _sam, fixtures  # noqa: F401

from lis_mcp import tools_extract as X
from lis_mcp import tools_pysam as P
from lis_mcp import tools_report as R

issues = TR.world


def codes(packet):
    return {d["code"] for d in packet["diagnostics"]}


def rows(packet, kind):
    return [r for r in packet["records"] if r["kind"] == kind]


def values(record):
    return {f["name"]: f["lexical"] for f in record["fields"]}


# --- extract_features ---------------------------------------------------------------------
def extract(**kw):
    T.extract(**kw)
    return last("extract_features")


def test_a_sequence_says_where_every_base_came_from(world):
    p = extract(genes=T.SEL, feature="gene")
    assert p["outcome"] == "ok" and p["query"]["mode"] == "inline"
    assert [r["gene_id"] for r in p["records"]] == [A, Bg, Cg]
    minus = p["records"][1]
    [seg] = minus["segments"]
    assert seg["strand"] == "-" and seg["contig"] == GM12
    assert minus["sequence"] == rc(T.CONTIG12[seg["start"] - 1:seg["end"]])
    assert minus["length"] == seg["end"] - seg["start"] + 1 == len(minus["sequence"])
    assert p["effect"]["state"] == "none"


def test_a_missing_feature_is_its_own_record_with_the_reason(world):
    p = extract(genes=T.SEL, feature="utr5")
    missing = [r for r in p["records"] if r["failure"]]
    assert missing and all(r["sequence"] is None and r["length"] == 0 for r in missing)
    assert "sequence.missing" in codes(p)
    assert len(p["records"]) == len({(r["gene_id"], r["model"]) for r in p["records"]})


def test_an_unread_file_is_unknown_not_missing(world, monkeypatch):
    real = X._run_worker

    def down(req, lim=0):
        if any(i["kind"] == "fasta" for i in req["items"]):
            return {"items": [{"error": "open", "class": "os", "message": "timed out"}
                              for _ in req["items"]]}
        return real(req, lim)
    monkeypatch.setattr(X, "_run_worker", down)
    out = T.extract(genes=T.SEL, feature="gene")
    p = last("extract_features")
    assert out.is_error or (p["outcome"] == "partial" and all(
        g["reason"] == "failed" for r in p["records"] for g in r["field_gaps"]
        if g["field"] == "/sequence"))


def test_a_dry_run_sizes_without_sequence(world):
    p = extract(genes=T.SEL, feature="gene", dry_run=True)
    assert p["query"]["mode"] == "dry_run"
    assert all(r["sequence"] is None and r["length"] for r in p["records"])
    assert {g["reason"] for r in p["records"] for g in r["field_gaps"]
            if g["field"] == "/sequence"} == {"not_requested"}


def test_written_files_are_receipts_that_match_the_disk(world, monkeypatch):
    monkeypatch.setattr(X, "INLINE_CHARS", 1200)
    p = extract(genes=T.SEL, feature="gene", allow_write=True)
    assert p["query"]["mode"] == "files" and p["effect"]["state"] == "committed"
    on_disk = {f.name: f.read_bytes() for f in world["ws"].iterdir()}
    receipts = {a["id"]: a for a in p["effect"]["artifacts"]}
    assert set(receipts) == set(on_disk)
    for name, data in on_disk.items():
        assert receipts[name]["bytes"] == len(data)
        assert receipts[name]["sha256"] == hashlib.sha256(data).hexdigest()
    assert {r["artifact_id"] for r in p["records"]} <= set(receipts)


def test_sequences_left_out_are_counted_never_silently_dropped(world, monkeypatch):
    monkeypatch.setattr(X, "INLINE_CHARS", 1200)
    p = extract(genes=T.SEL, feature="gene")
    assert p["page"]["returned"] < p["page"]["total"] == 3
    assert p["page"]["end"] == "capped" and "sequence.left_out" in codes(p)


# --- read_region --------------------------------------------------------------------------
def test_a_reference_slice_and_its_bounds(fixtures):
    _read(path="genome.fa", region="chr1:11-20")
    p = last("read_region")
    [r] = p["records"]
    assert r["sequence"] == "ACGTACGTAC" and r["reference_length"] == 200
    assert (r["region"]["start"], r["region"]["end"]) == (11, 20)
    assert p["query"]["mode"] == "fasta" and p["sources"][0]["snapshot"] == "genome.fa"


def test_indexed_lines_keep_their_columns_and_attributes(fixtures):
    _read(path="ann.gff3.gz", region="chr1:1-100")
    p = last("read_region")
    assert [values(r)["ID"] for r in p["records"]] == ["gene1", "exon1"]
    assert p["records"][0]["region"] == {"contig": "chr1", "start": 10, "end": 50,
                                         "convention": "one_based_closed"}
    assert values(p["records"][0])["score"] is None      # '.' is the format's missing value


def test_a_capped_read_does_not_claim_a_total(fixtures):
    _read(path="ann.gff3.gz", region="chr1:1-100", max_records=1)
    page = last("read_region")["page"]
    assert page["returned"] == 1 and page["total"] is None and page["end"] == "capped"


def test_an_empty_region_is_an_answer_and_an_unreadable_file_is_not(fixtures):
    _read(path="ann.gff3.gz", region="chr1:150-160")
    p = last("read_region")
    assert p["outcome"] == "ok" and p["page"]["total"] == 0
    _read(path="ann.gff3", region="chr1:1-10")            # no index
    assert last("read_region")["outcome"] == "error"


def test_names_carry_lengths_where_the_index_has_them(fixtures):
    _read(path="genome.fa")
    assert [(r["name"], r["length"]) for r in last("read_region")["records"]] == [
        ("chr1", 200), ("chr2", 100)]


# --- samtools and bcftools ----------------------------------------------------------------
def test_alignments_and_their_header_are_separate_kinds(fixtures):
    _sam(["view", "-h", "reads.sorted.bam", "chr1:1-20"])
    p = last("samtools")
    [command] = rows(p, "command")
    assert command["subcommand"] == "view" and command["format"] == "sam"
    assert rows(p, "header") and rows(p, "alignment")
    first = rows(p, "alignment")[0]
    assert (first["read_id"], first["region"]["start"], first["region"]["end"]) == (
        "read0", 11, 20)
    assert first["mapq"] == 60 and first["cigar"] == "10M"


def test_a_count_and_flagstat_are_figures(fixtures):
    _sam(["view", "-c", "reads.sorted.bam"])
    [s] = rows(last("samtools"), "statistic")
    assert s["measurement"]["value"] == 5
    _sam(["flagstat", "reads.sorted.bam"])
    assert any(s["measurement"]["value"] == 5 for s in rows(last("samtools"), "statistic"))


def test_variants_keep_genotypes_under_their_samples(fixtures):
    _bcf(["view", "variants.vcf.gz"])
    p = last("bcftools")
    first, second = rows(p, "variant")
    assert (first["variant_id"], first["reference"], first["alternates"]) == ("rs1", "A", ["G"])
    assert second["variant_id"] is None and first["filters"] == ["PASS"]
    assert {f["path"]: f["lexical"] for f in first["fields"]}["/FORMAT/S2/GT"] == "1/1"


def test_no_output_is_said_not_implied(fixtures):
    _sam(["view", "reads.sorted.bam", "chr2:1-10"])
    [command] = rows(last("samtools"), "command")
    assert command["disposition"] == "empty" and command["stdout_bytes"] == 0


def test_an_output_past_the_limit_is_truncated_at_a_whole_line(fixtures, monkeypatch):
    monkeypatch.setattr(P, "MAX_CHARS", 30)               # 120 bytes come back
    _sam(["view", "reads.sorted.bam"])
    p = last("samtools")
    [command] = rows(p, "command")
    assert command["truncated"] and p["page"]["total"] is None
    assert "output.truncated" in codes(p)
    assert all(r["cigar"] == "10M" for r in rows(p, "alignment"))


def test_a_write_reports_the_files_it_changed(fixtures):
    _sam(["sort", "-o", "again.bam", "reads.bam"], allow_write=True)
    p = last("samtools")
    assert p["query"]["mode"] == "write" and p["effect"]["state"] == "committed"
    [made] = p["effect"]["artifacts"]
    assert made["id"] == "again.bam"
    assert made["sha256"] == hashlib.sha256((fixtures / "again.bam").read_bytes()).hexdigest()
    _sam(["index", "again.bam"], allow_write=True)
    assert [a["role"] for a in last("samtools")["effect"]["artifacts"]] == ["index"]


def test_a_failed_write_never_invites_a_retry(fixtures):
    _sam(["sort", "-o", "x.bam", "ann.gff3"], allow_write=True)
    p = last("samtools")
    assert p["outcome"] == "error"
    if p["effect"]["state"] != "none":
        assert not any(d["retryable"] for d in p["diagnostics"])


def test_no_packet_repeats_an_absolute_path(fixtures):
    import json
    _bcf(["view", "-H", "variants.vcf.gz"])
    assert str(fixtures) not in json.dumps(last("bcftools"))


def test_an_index_names_both_files_it_wrote(fixtures):
    (fixtures / "regions.bed").write_text("chr1\t10\t20\n")
    P._tabix_index({"path": "regions.bed", "preset": "bed"}, allow_write=True)
    p = last("tabix_index")
    [r] = p["records"]
    assert (r["data_id"], r["index_id"]) == ("regions.bed.gz", "regions.bed.gz.tbi")
    assert {a["id"] for a in p["effect"]["artifacts"]} == {r["data_id"], r["index_id"]}


# --- links --------------------------------------------------------------------------------
def test_a_placed_link_is_verified_and_a_predicted_one_is_not(world, request):
    T.link(genes=T.SEL)
    p = last("jbrowse_link")
    assert {r["availability"] for r in p["records"]} == {"predicted"}
    assert "browser.predicted" in codes(p)
    request.getfixturevalue("placed")
    T.link(genes=T.SEL)
    p = last("jbrowse_link")
    assert {r["availability"] for r in p["records"]} == {"verified"}
    assert p["records"][0]["features"] and p["records"][0]["region"]["contig"] == GM12


def test_a_gcv_view_names_who_else_holds_the_annotation(gcv_placed):
    T.gcv(genes=T.SEL)
    p = last("gcv_link")
    [r] = p["records"]
    assert r["genes"] == [A, Bg, Cg] and r["availability"] == "verified"
    assert r["source"] not in r["also_held_by"]


# --- report_data_issue --------------------------------------------------------------------
def test_a_preview_has_no_effect_and_no_token(issues):
    import json
    token = TR._token_of(TR.report(**TR.TAXID_ARGS).text)
    p = last("report_data_issue")
    assert p["records"][0]["disposition"] == "preview" and p["effect"]["state"] == "none"
    assert token not in json.dumps(p)


def test_filed_then_duplicate(issues):
    for disposition, state in (("filed", "committed"), ("duplicate", "none")):
        token = TR._token_of(TR.report(**TR.TAXID_ARGS).text)
        TR.report(**TR.TAXID_ARGS, confirm=token)
        p = last("report_data_issue")
        [r] = p["records"]
        assert r["disposition"] == disposition and p["effect"]["state"] == state
        assert r["reference"] == "https://github.com/o/r/issues/9"


@pytest.mark.parametrize("failure, state", [
    ("GitHub returned HTTP 422: no", "none"),
    ("could not reach GitHub (timed out)", "unknown"),
    ("GitHub returned HTTP 502", "unknown")])
def test_a_lost_answer_is_an_unknown_effect_and_a_refusal_is_none(issues, monkeypatch, failure,
                                                                  state):
    token = TR._token_of(TR.report(**TR.TAXID_ARGS).text)

    def github(method, path, body=None):
        if method == "GET":
            return []
        raise R.GitHubError(failure)
    monkeypatch.setattr(R, "_github", github)
    out = TR.report(**TR.TAXID_ARGS, confirm=token)
    p = last("report_data_issue")
    assert out.is_error and p["effect"]["state"] == state
    assert ("is unknown" in out.text) == (state == "unknown")
    if state == "unknown":
        assert not any(d["retryable"] for d in p["diagnostics"])
