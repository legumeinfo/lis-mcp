"""ncbi_datasets and ncbi_entrez, and the CLI runner under them. No network: the NCBI
programs are stubbed, except where a test runs a local process to check the runner."""
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lis_mcp import tools_ncbi as N


def _assemblies(n_contigs=299):
    import json
    contigs = [{"accession": f"GCA_{i:09d}.1",
                "assembly_info": {"assembly_level": "Contig", "release_date": "2020-01-01"},
                "assembly_stats": {"contig_n50": 1000},
                "organism": {"organism_name": "Glycine max"}} for i in range(n_contigs)]
    best = {"accession": "GCF_000004515.6",
            "assembly_info": {"assembly_level": "Chromosome", "release_date": "2021-06-01"},
            "assembly_stats": {"contig_n50": 20000000},
            "organism": {"organism_name": "Glycine max"}}
    return "\n".join(json.dumps(r) for r in contigs + [best])


def _stub_datasets(monkeypatch, text, err=None):
    calls = []
    monkeypatch.setattr(N, "_cli_raw", lambda argv, stdin=None, timeout=120:
                        (calls.append(argv), (text, err))[1])
    return calls


def test_assembly_table_counts_every_row_and_shows_the_most_complete_first(monkeypatch):
    """300 assemblies must not be reported as '50 assemblies', and the 50 shown should be
    the informative ones, not the first 50 the CLI happened to print."""
    _stub_datasets(monkeypatch, _assemblies())
    out = N._ncbi_datasets({"taxon": "Glycine max"})
    assert out.startswith("showing 50 of 300 assembly(ies) for 'Glycine max', most complete")
    first = out.splitlines()[1]
    assert "GCF_000004515.6" in first and "[Chromosome]" in first


def test_raw_args_for_a_taxons_genomes_get_the_table_with_their_flags(monkeypatch):
    """The raw JSON for this question overruns the cap within two assemblies: asking for
    it through args must give the table, and keep filters such as --reference."""
    calls = _stub_datasets(monkeypatch, _assemblies(3))
    out = N._ncbi_datasets({"args": ["summary", "genome", "taxon", "Glycine max",
                                     "--reference", "--as-json-lines"]})
    assert out.startswith("4 assembly(ies) for 'Glycine max'")
    assert calls[0] == ["datasets", "summary", "genome", "taxon", "Glycine max",
                        "--reference", "--as-json-lines"]


def test_raw_datasets_output_is_cut_on_whole_records_and_counted(monkeypatch):
    import json
    record = json.dumps({"gene_id": "1", "description": "x" * 900})
    _stub_datasets(monkeypatch, "\n".join([record] * 60))
    out = N._ncbi_datasets({"args": ["summary", "gene", "symbol", "FT2a"]})
    head, *rows = out.splitlines()
    assert head.startswith(f"showing {len(rows)} of 60 record(s)")
    assert all(json.loads(r)["gene_id"] == "1" for r in rows)     # none cut mid-record


def test_the_datasets_upgrade_notice_never_reaches_the_model(monkeypatch):
    _stub_datasets(monkeypatch, None, "New version of client (18.44.1) available at "
                   "https://example.org/datasets.\nError: no genome data for taxon")
    out = N._ncbi_datasets({"taxon": "Nonexistus plantae"})
    assert "New version" not in out and "No genome assemblies" in out


def test_ncbi_datasets_stays_read_only():
    assert "not permitted" in N._ncbi_datasets({"args": ["download", "genome", "taxon", "x"]})
    assert N._ncbi_datasets({}).startswith('error: pass "taxon"')


_ENVELOPE = (b"<ENTREZ_DIRECT>\n  <Db>x</Db>\n  <WebEnv>X</WebEnv>\n  <QueryKey>1</QueryKey>"
             b"\n  <Count>1234</Count>\n  <Step>1</Step>\n</ENTREZ_DIRECT>\n")


def _stub_entrez(monkeypatch, fetched):
    """esearch answers with a 1,234-hit envelope; efetch/esummary with `fetched`."""
    calls = []
    monkeypatch.setattr(N, "_exec", lambda argv, stdin=None, timeout=90: (
        calls.append(argv), subprocess.CompletedProcess(argv, 0, _ENVELOPE, b""))[1])
    monkeypatch.setattr(N, "_cli_raw", lambda argv, stdin=None, timeout=120:
                        (calls.append(argv), (fetched, None))[1])
    monkeypatch.setattr(N, "_run_cli", lambda argv, stdin=None, timeout=90, facts=None:
                        (calls.append(argv), fetched)[1])
    return calls


def test_sra_runs_come_back_as_a_table_with_the_search_total(monkeypatch):
    csv_text = ("Run,Platform,Model,spots,bases,LibraryLayout,ScientificName\n"
                + "".join(f"SRR{i},ILLUMINA,NovaSeq 6000,10,1000,PAIRED,Glycine max\n"
                          for i in range(20)))
    calls = _stub_entrez(monkeypatch, csv_text)
    out = N._ncbi_entrez({"db": "sra", "query": "Glycine max"})
    assert out.startswith("20 SRA run(s) for 'Glycine max' (the search matched 1,234 SRA "
                          "record(s)")
    assert calls[1][:3] == ["efetch", "-format", "runinfo"]


_GENE_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<DocumentSummarySet status="OK">
  <DocumentSummary><Id>137806392</Id><Name>LOC137806392</Name>
    <Description>protein CLAVATA3 INSENSITIVE RECEPTOR KINASE 6</Description>
    <Status>0</Status><CurrentID>0</CurrentID>
    <OtherAliases>PHAVU_003G044400</OtherAliases>
    <Organism><ScientificName>Phaseolus vulgaris</ScientificName></Organism>
    <GenomicInfo><GenomicInfoType><ChrAccVer>NC_143500.1</ChrAccVer>
      <ChrStart>7247383</ChrStart><ChrStop>7252882</ChrStop></GenomicInfoType></GenomicInfo>
  </DocumentSummary>
</DocumentSummarySet>
<?xml version="1.0" encoding="UTF-8" ?>
<DocumentSummarySet status="OK">
  <DocumentSummary><Id>5</Id><Name>OLD5</Name><Description>old</Description>
    <Status>1</Status><CurrentID>7</CurrentID>
    <Organism><ScientificName>Phaseolus vulgaris</ScientificName></Organism>
    <GenomicInfo><GenomicInfoType><ChrAccVer>NC_1.1</ChrAccVer>
      <ChrStart>200</ChrStart><ChrStop>99</ChrStop></GenomicInfoType></GenomicInfo>
  </DocumentSummary>
</DocumentSummarySet>
"""


def test_gene_records_come_back_as_a_table_with_aliases_and_1_based_places(monkeypatch):
    """NCBI counts from 0 and writes minus-strand genes stop-first; the aliases are the
    bridge to LIS's locus names. EDirect prints one set per batch, so the output is not
    one XML document."""
    _stub_entrez(monkeypatch, _GENE_XML)
    out = N._ncbi_entrez({"db": "gene", "query": "receptor kinase"})
    lines = out.splitlines()
    assert lines[0].startswith("showing 2 of 1,234 gene(s) for 'receptor kinase'")
    assert ("GeneID:137806392  LOC137806392  protein CLAVATA3 INSENSITIVE RECEPTOR KINASE 6"
            "  NC_143500.1:7,247,384-7,252,883 (+)  aliases: PHAVU_003G044400") in lines[1]
    assert "NC_1.1:100-201 (-)" in lines[2] and "[replaced by GeneID:7]" in lines[2]
    assert "lis_gene genes={'ncbi'" in out


def test_a_format_or_another_database_returns_the_raw_record_with_the_total(monkeypatch):
    calls = _stub_entrez(monkeypatch, ">NC_1.1\nACGT")
    out = N._ncbi_entrez({"db": "gene", "query": "x", "action": "efetch", "format": "fasta"})
    assert out.startswith("(the search matched 1,234 record(s); fetched at most 20)")
    assert calls[1][0] == "efetch" and calls[1][-2:] == ["-format", "fasta"]
    N._ncbi_entrez({"db": "nuccore", "query": "x"})
    assert calls[-1][0] == "esummary"


def test_every_entrez_fetch_passes_both_bounds(monkeypatch):
    """`-stop N` alone makes EDirect keep every UID: a Glycine max query then fetched
    74,064 records' runinfo, 5 per request, and every client timed out."""
    calls = _stub_entrez(monkeypatch, "")
    for args in ({"db": "sra"}, {"db": "gene"}, {"db": "sra", "action": "efetch",
                                                  "format": "runinfo"},
                 {"db": "nuccore", "action": "esummary"}):
        N._ncbi_entrez({"query": "Glycine max", "retmax": 30, **args})
    fetches = [argv for argv in calls if argv[0] != "esearch"]
    assert len(fetches) == 4
    for argv in fetches:
        assert argv[argv.index("-start") + 1] == "1" and argv[argv.index("-stop") + 1] == "30"


def test_ncbi_tools_are_served_only_where_their_programs_are_installed(monkeypatch):
    names = lambda: {t.name for t in N.ncbi_tools()}            # noqa: E731
    monkeypatch.setattr(N.shutil, "which", lambda name: "/usr/bin/" + name)
    assert {"ncbi_datasets", "ncbi_entrez"} <= names()
    monkeypatch.setattr(N.shutil, "which",
                        lambda name: None if name == "esummary" else "/usr/bin/" + name)
    assert "ncbi_datasets" in names() and "ncbi_entrez" not in names()
    monkeypatch.setattr(N.shutil, "which", lambda name: None)
    assert not {"ncbi_datasets", "ncbi_entrez"} & names()


def test_ncbi_descriptions_need_no_missing_program_advice():
    for tool in N.ncbi_tools():
        if tool.name in N.NCBI_PROGRAMS:
            assert "not installed" not in tool.description


def test_cli_children_get_no_stdin():
    """EDirect `cat`s a non-terminal stdin; under stdio the inherited one is the MCP pipe."""
    p = N._exec([sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"],
                timeout=10)
    assert p.stdout.strip() == b"''"


def test_a_cli_timeout_kills_the_whole_process_group(tmp_path):
    """Killing only the script would leave its children running and holding the pipe,
    so the call would wait them out regardless of the timeout."""
    pidfile = tmp_path / "pid"
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        N._exec(["sh", "-c", f"sleep 30 & echo $! > {pidfile}; wait"], timeout=1)
    assert time.monotonic() - start < 10
    child = pidfile.read_text().strip()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{child}/stat").read_text().split(")")[-1].split()[0]
        except (FileNotFoundError, ProcessLookupError):   # gone, or going as we read
            break
        if state == "Z":
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"the backgrounded child {child} outlived the timeout")


def test_an_empty_gene_search_by_a_dotted_locus_name_points_to_the_locus_tag(monkeypatch):
    """NCBI finds nothing for Phvul.003G044400 and GeneID 137806392 for PHAVU_003G044400:
    the empty search must not read as 'NCBI has no such gene'."""
    _stub_entrez(monkeypatch, "")
    out = N._ncbi_entrez({"db": "gene", "query": "Phvul.003G044400"})
    assert "search PHAVU_003G044400 for Phvul.003G044400" in out
    assert "not an absence" in out
    plain = N._ncbi_entrez({"db": "gene", "query": "nodulin[Title] AND Vigna[Organism]"})
    assert plain == "No NCBI Gene records found for 'nodulin[Title] AND Vigna[Organism]'."


def test_edirect_never_builds_a_contact_address_from_the_user_and_host(monkeypatch):
    """Without EMAIL, EDirect sends NCBI <username>@<hostname> with every request."""
    seen = {}

    class FakePopen:
        def __init__(self, argv, **kw):
            seen.update(kw.get("env") or {})
            self.returncode = 0

        def communicate(self, stdin=None, timeout=None):
            return b"", b""
    monkeypatch.setattr(N.subprocess, "Popen", FakePopen)
    monkeypatch.delenv("EMAIL", raising=False)
    monkeypatch.setenv("LIS_MCP_CONTACT_EMAIL", "operator@example.org")
    N._exec(["esearch"])
    assert seen["EMAIL"] == "operator@example.org"
    monkeypatch.delenv("LIS_MCP_CONTACT_EMAIL")
    N._exec(["esearch"])
    assert seen["EMAIL"] == "you@example.org"
    monkeypatch.setenv("EMAIL", "set-for-edirect@example.org")
    N._exec(["esearch"])
    assert seen["EMAIL"] == "set-for-edirect@example.org"
