#!/usr/bin/env python3
"""`jbrowse_link` and `gcv_link` — links into LIS's hosted JBrowse 2 and GCV.

Builds a URL and nothing else: it writes nothing, serves nothing, fetches no sequence.
LIS assembly names are genome prefixes (`glyma.Wm82.gnm4`) and contig names carry the
same prefix, exactly what the selector and `lis_gene` return.

Where the names come from:

- **The catalog's placements**, when it has them. `populate-catalog` reads each
  instance's deployed `config.json` and records, per collection, which instance serves
  it, under which assembly name and track IDs:

      "jbrowse_instances": {"all-genera": {"url": ..., "status": "ok" | "unavailable"}}
      collection["jbrowse"] = [{"instance", "assemblies": [...],
                                "tracks": [{"id", "type", "file", "index"}]}]

  Then a link names only what an instance actually serves, and "not served" is a
  finding: it says which instances were checked, and an instance that was unavailable
  at build time is reported as unchecked, never as absent.

- **Prediction**, for a catalog built before placements existed: the file name minus
  `.gz`, the rule `jbrowse add-track` applies by default. Every such reply says so.

What the deployed builds accept (read from their bundles, 2026-10-05): `assembly`,
`loc`, `tracks`, `highlight` and `sessionTracks` as plain query parameters, and a
`spec-` session for anything else, which here is only the dotplot.

One known defect is worked around: a gene-model GFF3 published with only a CSI index is
added as a session track with its CSI when the instance's config names a `.tbi` (or,
without placements, whenever the GFF3 is CSI-only).

`gcv_link` — links into LIS's Genome Context Viewer (GCV), the same way. Since
2026-12 GCV is federated: one viewer (gcv2.legumeinfo.org) over many databases, each a
**source** (`glycine`, `lis`, `lis-fam3`, `glycine-pan5`, …) with its own gene-family
base. GCV opens genes, not coordinates: `/gene;<source>=<id>,<id>?neighbors=N` makes
each gene a query track with N genes either side, and its names are LIS's full gene IDs,
exactly what a selector returns. GCV then searches every source that shares the query
source's family base. `fig=cl:<gene>` opens the Figure tab on that gene's cluster: a
publication figure the page's own WebMCP tools (make_figure, save_figure) adjust.

Which sources hold an annotation comes from the catalog when it records it
(LIS-autocontent writes it from its gcv.yml):

    "gcv_sources": {"glycine": {"name", "family_base", "status": "ok" | "unavailable",
                                "url", "services", "detail"?}}
    collection["gcv"] = [{"source": "glycine"}, ...]    # on each annotation held

`url` is the viewer serving the source, used in place of LIS_MCP_GCV_URL. An
unavailable source is one whose contents the catalog could not record (a source served
from an existing database is one), so it is linked when asked for, marked NOT CHECKED.

A catalog built before federation records per-instance viewers instead
(`"gcv_instances": {"lis_fam3": {"url", ...}}`, placements `{"instance", "source"}`);
each instance is read as the source of the same name with `_` as `-`, and its old URL is
ignored, since those paths no longer open a view. File names cannot predict membership,
so without placements the link is built anyway and every reply says NOT CHECKED.
"""
import json
import os
import re
import urllib.parse

from . import genes as G
from . import records as shared
from . import lis_ids, tools_lis
from .packets import projection
from .results import count_phrase, fail
from .tool import Tool
from .tools_catalog import catalog_stamp, controller

JBROWSE_URL = os.environ.get("LIS_MCP_JBROWSE_URL",
                             "https://all-genera.lis.ncgr.org/tools/jbrowse2/")
PREFERRED_INSTANCE = os.environ.get("LIS_MCP_JBROWSE_INSTANCE", "all-genera")
DATA_HOST = "https://data.legumeinfo.org/"
MAX_URL_CHARS = 8000
MAX_MARKS = 200
MAX_LINKS = 20
WINDOW_BP = 2_000_000
PAD_BP = 1000
_TRACK_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,200}$")
_GENE_MODELS = ".gene_models_main.gff3.gz"

GCV_URL = os.environ.get("LIS_MCP_GCV_URL", "https://gcv2.legumeinfo.org/")
GCV_SOURCE = os.environ.get("LIS_MCP_GCV_SOURCE", "lis")
MAX_GCV_GENES = 20
MAX_NEIGHBORS = 100


def _assembly_of(record):
    return tools_lis._genome_of(f"{record.get('scientific_name_abbrev', '')}.{record['id']}")


# --- the catalog's placements ---------------------------------------------------------
def _instances(ctl):
    """{instance_id: {"url", "status", ...}} from the catalog, or None when the catalog
    predates placements (then every name is predicted)."""
    found = (ctl.document.get("jbrowse_instances") if ctl is not None else None)
    return found if isinstance(found, dict) and found else None


def _placements(record, instance=None):
    places = [p for p in record.get("jbrowse") or [] if isinstance(p, dict)]
    return [p for p in places if instance is None or p.get("instance") == instance]


def _serving(ctl, assembly):
    """Instance IDs whose placements include this assembly (through its genome)."""
    out = set()
    for record in ctl.collections:
        if record.get("type") == "genomes" and _assembly_of(record) == assembly:
            for place in _placements(record):
                if assembly in (place.get("assemblies") or []):
                    out.add(place.get("instance"))
    return out


def _all_track_ids(ctl, instance, assembly):
    ids = set()
    for record in ctl.collections:
        for place in _placements(record, instance):
            if assembly in (place.get("assemblies") or []):
                ids |= {t.get("id") for t in place.get("tracks") or []}
    return ids


def _choose_instance(ctl, instances, assembly, wanted_tracks, explicit):
    """(instance_id, notes) or (None, reason). The reason distinguishes "no instance
    serves it" (a finding) from "an instance that might was unavailable" (unchecked)."""
    ok = {i for i, meta in instances.items() if (meta or {}).get("status") == "ok"}
    down = sorted(set(instances) - ok)
    serving = _serving(ctl, assembly) & ok
    if explicit:
        if explicit not in instances:
            return None, (f"no JBrowse instance {explicit!r}; the catalog knows "
                          f"{', '.join(sorted(instances))}.")
        if explicit in down:
            return None, (f"{explicit} was unavailable when the catalog was built, so "
                          "whether it serves this assembly was NOT CHECKED.")
        if explicit not in serving:
            return None, (f"{explicit} does not serve {assembly}"
                          + (f"; {', '.join(sorted(serving))} does" if serving else "") + ".")
        return explicit, []
    if not serving:
        checked = ", ".join(sorted(ok)) or "none"
        reason = f"no LIS JBrowse instance serves {assembly} (checked: {checked})"
        if down:
            reason += (f"; NOT CHECKED: {', '.join(down)} (unavailable when the catalog "
                       "was built), so it may be served there")
        return None, reason + "."
    order = sorted(serving, key=lambda i: (i != PREFERRED_INSTANCE, i))
    if wanted_tracks:
        for candidate in order:
            if set(wanted_tracks) <= _all_track_ids(ctl, candidate, assembly):
                return candidate, []
    return order[0], []


def _gene_track_placed(record, instance):
    """(track_id, session_track_or_None, note) for an annotation's gene models on an
    instance, from its placement. None track when the instance does not serve it."""
    entry = next((f for f in record.get("files", []) if f["n"].endswith(_GENE_MODELS)), None)
    for place in _placements(record, instance):
        for track in place.get("tracks") or []:
            if str(track.get("file", "")).endswith(_GENE_MODELS):
                published = set((entry or {}).get("i") or [])
                if (str(track.get("index", "")).upper() == "TBI"
                        and ".csi" in published and ".tbi" not in published):
                    session = _csi_session_track(record, entry)
                    if session:
                        return (session["trackId"], session,
                                f"{instance}'s config points {record['id']}'s gene models "
                                "at a .tbi index that is not published; added as a session "
                                "track with its .csi instead.")
                return track.get("id"), None, ""
    return None, None, ""


# --- prediction, for catalogs without placements --------------------------------------
def _gene_track_predicted(record):
    """(track_id, session_track_or_None, note) from file names."""
    entry = next((f for f in record.get("files", []) if f["n"].endswith(_GENE_MODELS)), None)
    if entry is None:
        return None, None, ""
    indexes = set(entry.get("i") or [])
    if ".csi" in indexes and ".tbi" not in indexes:
        session = _csi_session_track(record, entry)
        if session:
            return (session["trackId"], session,
                    f"{record['id']} publishes only a CSI index for its gene models, so "
                    "they are added as a session track with that index.")
    return entry["n"][:-3], None, ""


def _csi_session_track(record, entry):
    url = tools_lis._file_url(record, entry["n"])
    if not url.startswith(DATA_HOST):
        return None
    session_id = f"lis-mcp-{record['id']}-genes"
    return {"type": "FeatureTrack", "trackId": session_id,
            "name": f"{record['id']} gene models (CSI index)",
            "assemblyNames": [_assembly_of(record)],
            "adapter": {"type": "Gff3TabixAdapter",
                        "gffGzLocation": {"uri": url, "locationType": "UriLocation"},
                        "index": {"indexType": "CSI",
                                  "location": {"uri": url + ".csi",
                                               "locationType": "UriLocation"}}}}


# --- URLs -----------------------------------------------------------------------------
def _clusters(genes):
    """Group genes into views: one contig, at most WINDOW_BP wide, in genome order."""
    out = []
    for gene in G.genome_order(genes):
        last = out[-1] if out else None
        if (last and last[0].contig == gene.contig
                and gene.end - last[0].start <= WINDOW_BP):
            last.append(gene)
        else:
            out.append([gene])
    return out


def _url(base, params):
    return base + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def _linear_link(base, assembly, contig, lo, hi, tracks, session_tracks, marks, mark):
    """One linear-view URL; marks shrink until it fits. Returns (url, marks_used)."""
    shown = list(marks)[:MAX_MARKS]
    while True:
        params = {"config": "config.json", "assembly": assembly,
                  "loc": f"{contig}:{max(1, lo)}-{hi}"}
        st = list(session_tracks)
        track_ids = list(tracks)
        if mark == "features" and shown:
            st.append({"type": "FeatureTrack", "trackId": "lis-mcp-selection",
                       "name": "LIS MCP selection", "assemblyNames": [assembly],
                       "adapter": {"type": "FromConfigAdapter", "features": [
                           # JBrowse features are 0-based, half-open: a gene at
                           # 2,875,801-2,879,231 is start 2875800, end 2879231.
                           {"uniqueId": g.id, "refName": g.contig, "start": g.start - 1,
                            "end": g.end, "name": g.name,
                            "strand": -1 if g.strand == "-" else 1} for g in shown]}})
            track_ids.append("lis-mcp-selection")
        elif mark == "highlight" and shown:
            params["highlight"] = " ".join(f"{g.contig}:{g.start}-{g.end}" for g in shown)
        if track_ids:
            params["tracks"] = ",".join(track_ids)
        if st:
            params["sessionTracks"] = json.dumps(st, separators=(",", ":"))
        url = _url(base, params)
        if len(url) <= MAX_URL_CHARS or len(shown) <= 1:
            return url, len(shown)
        shown = shown[:max(1, len(shown) // 2)]


def _other_assembly(ctl, compare):
    for record in ctl.collections if ctl else []:
        if record["id"] == compare and record.get("type") == "genomes":
            return _assembly_of(record)
    return compare


def _dotplot_placed(ctl, instance, assembly, other):
    """(track_id, collection_id) of a synteny track on `instance` naming both."""
    for record in ctl.collections:
        for place in _placements(record, instance):
            if {assembly, other} <= set(place.get("assemblies") or []):
                for track in place.get("tracks") or []:
                    if track.get("type") == "SyntenyTrack":
                        return track.get("id"), record["id"]
    return None, None


def _dotplot_predicted(ctl, assembly, other):
    """(track_id, collection_id) from the catalog's PAF file names."""
    for record in ctl.collections if ctl else []:
        if record.get("type") != "genome_alignments":
            continue
        for entry in record.get("files", []):
            name = entry["n"]
            if not name.endswith(".paf.gz"):
                continue
            stem = name[:-len(".paf.gz")] + "."
            if ".x." in stem and f"{assembly}." in stem and f"{other}." in stem:
                return name[:-3], record["id"]
    return None, None


def _dotplot_url(base, assembly, other, track_id):
    spec = {"views": [{"type": "DotplotView",
                       "views": [{"assembly": assembly}, {"assembly": other}],
                       "tracks": [track_id]}]}
    return _url(base, {"config": "config.json",
                       "session": "spec-" + json.dumps(spec, separators=(",", ":"))})


@projection
def _project_browser(rec, args, view, mark, sel, genes, instance, assembly, tracks, links,
                     total, why="", compare=None, source=None):
    """jbrowse_link: one record per link. `links` are (url, contig, lo, hi, marked genes);
    `why` says what no link means."""
    rec.mode = view
    asked = dict(tracks=args.get("tracks"), mark=mark if view == "linear" else None,
                 compare=args.get("compare"), instance=args.get("instance"), view=view)
    if sel is not None:
        G.record_selection(rec, sel, args["genes"], **asked)
    else:
        rec.query(view, route="region", region=args["region"], **asked)
    src = shared.catalog(rec)
    for url, contig, lo, hi, marked in links:
        rec.add("browser", src, view=view, url=url, assembly=assembly, compare=compare,
                tracks=[t for t in tracks if t], features=[g.id for g in marked],
                region={"contig": contig, "start": lo, "end": hi,
                        "convention": "one_based_closed"} if contig else None,
                mark=mark if marked else None, instance=instance,
                availability="verified" if instance else "predicted")
    if links and not instance:
        rec.note("browser.predicted", "assembly and track names are predicted from file names, "
                 "not read from the instance: it may not serve them.")
    if source:
        rec.note("track.source", f"the alignment is from {source}.", "info")
    marked = sum(len(link[4]) for link in links)
    if genes and links and total == len(links) and marked < len(genes) and view == "linear":
        rec.note("marks.capped", f"{marked} of {len(genes)} genes are marked: a URL's length "
                 "limit cut the rest.")
    if why:
        rec.note("browser.not_served", why)
    if sel is not None:
        G.page_selection(rec, sel, "view", total)
    else:
        rec.page("view", total)


# --- the tool -------------------------------------------------------------------------
def _jbrowse_link(args):  # noqa: C901 - one branch per input form and view
    ctl = controller()
    mark = (args.get("mark") or "highlight").strip().lower()
    view = (args.get("view") or "linear").strip().lower()
    if mark not in ("highlight", "features"):
        return fail("'mark' must be 'highlight' or 'features'.")
    if view not in ("linear", "dotplot"):
        return fail("'view' must be 'linear' or 'dotplot'.")
    user_tracks = args.get("tracks") or []
    if not isinstance(user_tracks, list) or not all(
            isinstance(t, str) and _TRACK_ID_RE.match(t) for t in user_tracks):
        return fail("'tracks' must be a list of JBrowse track IDs (letters, digits, '.', "
                    "'_', '-'); a URL is never accepted, so a link cannot load outside "
                    "data.")
    if bool(args.get("genes")) == bool(args.get("region")):
        return fail("pass exactly one of 'genes' (a selector) or 'region'.")

    lines, genes, records, sel = [], [], [], None
    if args.get("genes"):
        sel = G.resolve(args["genes"])
        if sel.error:
            return fail(sel.error)
        if not sel.genes:
            _project_browser(args, view, mark, sel, [], None, "", [], [], 0)
            return sel.summary()
        genes, records = sel.genes, [sel.record]
        assembly = _assembly_of(sel.record)
        lines.append(sel.summary(int(args["genes"].get("offset") or 0)))
    else:
        contig, lo, hi, err = tools_lis._parse_region(str(args["region"]))
        if err:
            return fail(err)
        match = lis_ids.CONTIG_GENOME.match(contig or "")
        if not match or lo is None:
            return fail("'region' must be '<contig>:<start>-<end>' with an LIS contig "
                        "name, <abbrev>.<strain>.gnmN.<chromosome>.")
        assembly = match.group(1)
        records = G._annotations_for_genome(assembly)
        if ctl is not None and not records and not any(
                c.get("type") == "genomes" and _assembly_of(c) == assembly
                for c in ctl.collections):
            return fail(f"no genome {assembly!r} in the catalog. {catalog_stamp(ctl)}")

    instances = _instances(ctl)
    explicit = (args.get("instance") or "").strip()
    if instances is None:
        if explicit:
            return fail("this catalog records no JBrowse instances, so 'instance' cannot "
                        "be chosen; leave it out to use LIS_MCP_JBROWSE_URL.")
        instance, base = None, JBROWSE_URL
        provenance = ("Assembly and track names are PREDICTED from the catalog's file "
                      "names (this catalog has no JBrowse placements yet), not read from "
                      "the instance's config: a genome the instance does not serve opens "
                      "an empty view.")
    else:
        instance, reason = _choose_instance(ctl, instances, assembly, user_tracks, explicit)
        if instance is None:
            _project_browser(args, view, mark, sel, genes, None, assembly, [], [], 0, reason)
            return "\n".join(lines + [reason, catalog_stamp(ctl)])
        base = instances[instance].get("url") or JBROWSE_URL
        fetched = instances[instance].get("fetched_at", "")
        provenance = (f"Assembly and track names are from {instance}'s deployed config, as "
                      f"the catalog recorded it" + (f" ({fetched})" if fetched else "") + ".")

    if view == "dotplot":
        compare = (args.get("compare") or "").strip()
        if not compare:
            return fail("a dotplot needs 'compare': the other genome (an assembly name like "
                        "'phavu.G19833.gnm2' or a genome collection id).")
        other = _other_assembly(ctl, compare)
        track_id, source = (_dotplot_placed(ctl, instance, assembly, other) if instance
                            else _dotplot_predicted(ctl, assembly, other))
        if track_id is None:
            where = f"on {instance}" if instance else "in the catalog's genome alignments"
            return fail(f"no synteny track between {assembly} and {other} {where}. "
                        f"{catalog_stamp(ctl)}")
        url = _dotplot_url(base, assembly, other, track_id)
        _project_browser(args, view, mark, sel, genes, instance, assembly, [track_id],
                         [(url, None, 0, 0, [])], 1, compare=other, source=source)
        return "\n".join(lines + [f"dotplot of {assembly} against {other}, track {track_id} "
                                  f"(from {source}):", url,
                                  provenance, catalog_stamp(ctl)])

    track_ids, session_tracks = list(user_tracks), []
    if user_tracks and instance:
        unplaced = sorted(set(user_tracks) - _all_track_ids(ctl, instance, assembly))
        if unplaced:
            lines.append(f"not in the catalog's placements for {instance}: "
                         f"{', '.join(unplaced)} (a track served from outside the Data "
                         "Store is not recorded there; check the ID).")
    if not user_tracks:
        for record in records:
            track_id, session_track, note = (_gene_track_placed(record, instance) if instance
                                             else _gene_track_predicted(record))
            if track_id:
                # A session track is defined by sessionTracks but shown only when
                # `tracks` lists it too, so its ID goes in either way.
                track_ids.append(track_id)
            if session_track:
                session_tracks.append(session_track)
            if note:
                lines.append(note)
    links, views, total = [], [], 1
    if genes:
        clusters = _clusters(genes)
        total = len(clusters)
        for cluster in clusters[:MAX_LINKS]:
            lo = min(g.start for g in cluster) - PAD_BP
            hi = max(g.end for g in cluster) + PAD_BP
            url, used = _linear_link(base, assembly, cluster[0].contig, lo, hi, track_ids,
                                     session_tracks, cluster, mark)
            views.append((url, cluster[0].contig, max(1, lo), hi, cluster[:used]))
            note = (f" (marks {used} of {len(cluster)} genes; the URL limit cut the rest)"
                    if used < len(cluster) else "")
            links.append(f"{cluster[0].contig}:{max(1, lo)}-{hi} — "
                         f"{len(cluster)} gene(s){note}\n  {url}")
        if len(clusters) > MAX_LINKS:
            lines.append(count_phrase(MAX_LINKS, len(clusters), "views") +
                         " (one per locus cluster); page the selector with 'offset' or "
                         "narrow it for the rest.")
    else:
        contig, lo, hi, _err = tools_lis._parse_region(str(args["region"]))
        url, _used = _linear_link(base, assembly, contig, lo, hi, track_ids, session_tracks,
                                  [], mark)
        links.append(f"{contig}:{lo}-{hi}\n  {url}")
        views.append((url, contig, max(1, lo), hi, []))
    lines.append(f"JBrowse 2 ({instance or 'configured instance'}: {base}), assembly "
                 f"{assembly}, tracks: {', '.join(track_ids) or '(instance default)'}")
    lines += links
    _project_browser(args, view, mark, sel, genes, instance, assembly, track_ids, views, total)
    lines += [provenance, catalog_stamp(ctl)]
    return "\n".join(lines)


# --- GCV --------------------------------------------------------------------------------
LEGFED = "legfed_v1_0"


_legacy_source = tools_lis.legacy_gcv_source
_gcv_held = tools_lis.gcv_held
_VIEWER_RE = re.compile(r"https://[A-Za-z0-9.\-]+(?::[0-9]+)?/[A-Za-z0-9._~\-/]*")


def _gcv_sources(ctl):
    """({source_id: {"family_base", "status", ...}}, legacy) from the catalog, or
    (None, False) when it predates GCV placements. Reads the federated table, else the
    per-instance one (legacy=True: recorded before federation, so its absences are stale)."""
    doc = ctl.document if ctl is not None else {}
    found = doc.get("gcv_sources")
    if isinstance(found, dict) and found:
        return {k: dict(v or {}) for k, v in found.items()}, False
    legacy = doc.get("gcv_instances")
    if isinstance(legacy, dict) and legacy:
        return {_legacy_source(k): {"family_base": (v or {}).get("family_base")
                                    or (v or {}).get("family"),
                                    "status": (v or {}).get("status"),
                                    "fetched_at": (v or {}).get("fetched_at", "")}
                for k, v in legacy.items()}, True
    return None, False


def _gcv_viewer(meta, legacy):
    """(viewer URL, display name) for a source: the catalog's, as jbrowse_link takes
    each JBrowse instance's URL from it, else GCV_URL. A pre-federation record's URLs
    are per-instance paths that no longer open a view, so they are never used."""
    meta = meta or {}
    url = str(meta.get("url") or "")
    if legacy or not _VIEWER_RE.fullmatch(url):
        url = GCV_URL
    name = " ".join(str(meta.get("name") or "").split())[:60]
    return (url if url.endswith("/") else url + "/"), name


def _source_rank(sources, sid):
    """Default choice: a genus's own legfed source, then 'lis', then the rest."""
    return ((sources.get(sid) or {}).get("family_base") not in (None, LEGFED),
            sid == "lis", sid)


LEGACY_NOTE = ("the catalog's GCV record predates the federated viewer (2026-12), so it "
               "may be held now")


def _choose_gcv(sources, record, explicit, legacy=False):
    """(source_id, held_ok, "") or (None, set(), reason), keeping "does not hold it" (a
    finding) apart from "was unavailable" (unchecked), as _choose_instance does. An
    unavailable source is one whose contents the catalog could not record, not one that
    is down, so asked for by name it is linked, unchecked; so is any source a
    pre-federation record names, since its absences are stale."""
    ok = {i for i, meta in sources.items() if (meta or {}).get("status") == "ok"}
    down = sorted(set(sources) - ok)
    holding = _gcv_held(record) & ok
    annotation = record["id"]
    if explicit:
        if explicit not in sources and legacy:
            return explicit, holding, ""        # sources added since are not listed
        if explicit not in sources:
            return None, set(), (f"no GCV source {explicit!r} in the catalog; it knows "
                                 f"{', '.join(sorted(sources))}.")
        if explicit in down:
            return explicit, holding, ""
        if explicit not in holding and legacy:
            return explicit, holding, ""
        if explicit not in holding:
            return None, set(), (f"GCV source {explicit} does not hold {annotation}"
                                 + (f"; {', '.join(sorted(holding))} "
                                    + ("does" if len(holding) == 1 else "do")
                                    if holding else "") + ".")
        return explicit, holding, ""
    if not holding:
        checked = ", ".join(sorted(ok)) or "none"
        reason = f"no GCV source holds {annotation} (checked: {checked})"
        if down:
            reason += (f"; NOT CHECKED: {', '.join(down)} (unavailable when the catalog "
                       "was built), so it may be held there")
        if legacy:
            reason += f"; {LEGACY_NOTE}"
        if down or legacy:
            reason += "; 'source' links to one anyway, unchecked"
        return None, set(), reason + "."
    return min(holding, key=lambda sid: _source_rank(sources, sid)), holding, ""


def _gcv_url(base, source, gene_ids, neighbors, figure=False):
    quote = urllib.parse.quote
    url = (base.rstrip("/") + "/gene;" + quote(source, safe="") + "="
           + ",".join(quote(g, safe="") for g in gene_ids))
    query = []
    if neighbors:
        query.append(f"neighbors={neighbors}")
    if figure and gene_ids:
        query.append("fig=cl:" + quote(gene_ids[0], safe=""))
    return url + ("?" + "&".join(query) if query else "")


@projection
def _project_context(rec, args, sel, source, neighbors, figure, url="", family=None, held=(),
                     holds=False, why=""):
    """gcv_link: the view, if one was built. `why` says what no view means, or why the
    source's hold on the annotation was not checked."""
    rec.mode = "figure" if figure else "context"
    G.record_selection(rec, sel, args["genes"], source=args.get("source")
                       or args.get("instance"), neighbors=neighbors, figure=figure)
    if url:
        rec.add("context_view", shared.catalog(rec), url=url, source=source,
                genes=[g.id for g in sel.genes], neighbors=neighbors, figure=figure,
                family_base=family, also_held_by=list(held),
                availability="verified" if holds else "unknown")
    if why:
        rec.note("context.not_checked" if url else "context.not_held", why)
    G.page_selection(rec, sel, "view", int(bool(url)))


def _gcv_link(args):
    ctl = controller()
    if not args.get("genes"):
        return fail("pass 'genes', a selector. GCV opens genes, not coordinates; "
                    "{\"region\": ...} selects the genes in one.")
    neighbors = args.get("neighbors")
    if neighbors is not None:
        if isinstance(neighbors, bool) or not isinstance(neighbors, int) \
                or not 1 <= neighbors <= MAX_NEIGHBORS:
            return fail(f"'neighbors' must be a whole number from 1 to {MAX_NEIGHBORS}.")
    figure = args.get("figure") is True
    # 'instance' is the pre-federation name of 'source'; old clients still send it.
    explicit = (args.get("source") or "").strip() \
        or _legacy_source((args.get("instance") or "").strip())
    if explicit and not _TRACK_ID_RE.match(explicit):
        return fail(f"'source' must be a GCV source ID such as 'glycine' or 'lis-fam3', "
                    f"not {explicit!r}.")
    sel = G.resolve(args["genes"])
    if sel.error:
        return fail(sel.error)
    if not sel.genes:
        _project_context(args, sel, None, neighbors, figure)
        return sel.summary()
    record = sel.record
    capped = len(sel.genes) > MAX_GCV_GENES
    # summary() names the next offset from what is shown, so trimming here keeps it right.
    sel.genes = sel.genes[:MAX_GCV_GENES]
    lines = [sel.summary(int(args["genes"].get("offset") or 0))]
    if capped:
        lines.append(f"One GCV view takes at most {MAX_GCV_GENES} query genes; the "
                     "selection line names the offset for the rest.")

    sources, legacy = _gcv_sources(ctl)
    others, held, holds = [], [], False
    if sources is None:
        source = explicit or GCV_SOURCE
        family = None
        base, name = GCV_URL, ""
        provenance = (f"This catalog records no GCV placements, so whether GCV source "
                      f"{source} holds {record['id']} was NOT CHECKED.")
    else:
        source, holding, reason = _choose_gcv(sources, record, explicit, legacy)
        if source is None:
            _project_context(args, sel, None, neighbors, figure, why=reason)
            return "\n".join(lines + [reason, catalog_stamp(ctl)])
        holds = source in holding
        held = sorted(holding - {source}, key=lambda sid: _source_rank(sources, sid))
        family = (sources.get(source) or {}).get("family_base")
        fetched = (sources.get(source) or {}).get("fetched_at", "")
        base, name = _gcv_viewer(sources.get(source), legacy)
        if source in holding:
            provenance = (f"That {source} holds {record['id']} is from the catalog's "
                          f"record of it" + (f" ({fetched})" if fetched else "") + ".")
        elif not legacy:
            detail = str((sources.get(source) or {}).get("detail") or "").splitlines()
            provenance = (f"Whether {source} holds {record['id']} was NOT CHECKED: the "
                          f"source was unavailable when the catalog was built"
                          + (f" ({detail[0][:200]})" if detail else "") + ".")
        else:
            provenance = (f"Whether {source} holds {record['id']} was NOT CHECKED: the "
                          f"catalog records it only in {', '.join(sorted(holding)) or 'no source'}, "
                          f"and {LEGACY_NOTE}.")
        others = [f"{sid} ({(sources.get(sid) or {}).get('family_base') or 'family base not recorded'})"
                  for sid in held]
    if not _TRACK_ID_RE.match(str(source)):
        return fail(f"the catalog gives GCV source {source!r}, which is not a plain "
                    "identifier; this is a catalog defect.")

    gene_ids = [g.id for g in sel.genes]
    url = _gcv_url(base, source, gene_ids, neighbors, figure)
    _project_context(args, sel, source, neighbors, figure, url, family, held, holds,
                     "" if holds else provenance)
    lines.append(f"GCV ({base}), source {source}"
                 + (f" ({name})" if name and name != source else "")
                 + (f", family base {family}" if family else "")
                 + f", {len(sel.genes)} query gene(s), "
                 + (f"{neighbors} neighbors each side" if neighbors
                    else "GCV's default neighbors")
                 + "; it searches every source sharing that family base.")
    lines.append(url)
    if others:
        lines.append("Also held by: " + "; ".join(others) + ". 'source' picks one; GCV "
                     "compares genes only within one family base.")
    if figure:
        lines.append(f"Opens on the Figure tab: a publication figure (SVG or PNG) of "
                     f"{gene_ids[0]}'s cluster. In a browser with WebMCP, the page's "
                     "tools make_figure and save_figure set and save it (describe_gcv "
                     "lists them); the URL's fig records every choice.")
    else:
        lines.append("figure=true opens the view on its Figure tab, for a publication "
                     "figure.")
    lines += [provenance, catalog_stamp(ctl)]
    return "\n".join(lines)


def browser_tools() -> list:
    params = {
        "type": "object",
        "properties": {
            "genes": G.SELECTOR_SCHEMA,
            "region": {"type": "string",
                       "description": "Or a region instead of genes: "
                                      "'<contig>:<start>-<end>' (1-based), the contig "
                                      "<abbrev>.<strain>.gnmN.<chromosome>."},
            "tracks": {"type": "array", "items": {"type": "string"},
                       "description": "JBrowse track IDs to show; default: the "
                                      "annotation's gene models."},
            "mark": {"type": "string", "enum": ["highlight", "features"],
                     "description": "Mark genes as highlighted bands (default) or as an "
                                    "inline track."},
            "view": {"type": "string", "enum": ["linear", "dotplot"],
                     "description": "linear (default), or dotplot against 'compare'."},
            "compare": {"type": "string",
                        "description": "For a dotplot: the other genome (assembly name or "
                                       "genome collection id)."},
            "instance": {"type": "string",
                         "description": "A JBrowse instance from the catalog (e.g. "
                                        "'all-genera', 'cicer'); default: one that serves "
                                        "the assembly, all-genera first."},
        },
    }

    gcv_params = {
        "type": "object",
        "properties": {
            "genes": G.SELECTOR_SCHEMA,
            "neighbors": {"type": "integer",
                          "description": f"Genes shown either side of each query gene, "
                                         f"1–{MAX_NEIGHBORS}; default: GCV's own."},
            "source": {"type": "string",
                       "description": "A GCV source (e.g. 'glycine', 'lis', 'lis-fam3'); "
                                      "default: one that holds the annotation, the "
                                      "genus's own first."},
            "figure": {"type": "boolean",
                       "description": "Open on the Figure tab: a publication figure of "
                                      "the first gene's cluster."},
        },
        "required": ["genes"],
    }

    async def run(args):
        import asyncio
        return await asyncio.to_thread(_jbrowse_link, args)

    async def run_gcv(args):
        import asyncio
        return await asyncio.to_thread(_gcv_link, args)

    return [Tool(
        name="jbrowse_link",
        description=(
            "Genome browser link: opens genes or a region in an LIS JBrowse 2 instance: "
            "the gene models track with the genes highlighted, mark='features' for an inline "
            "track, or view='dotplot' with compare for two genomes. Track and assembly "
            "names come from the catalog's record of each instance (instance picks one; "
            "all-genera first), so 'no instance serves X (checked: …)' is a finding. "
            "Builds a URL only and reads no data: give the user the link."),
        parameters=params, read_only=True, run=run),
        Tool(
        name="gcv_link",
        description=(
            f"Genome context and microsynteny link: opens genes in LIS's Genome Context "
            f"Viewer, each gene (up to "
            f"{MAX_GCV_GENES}) as a query track with neighbors either side, aligned to "
            "similar contexts in other genomes by gene family, with macro-synteny. GCV "
            "takes genes, not coordinates: a region selector picks them. GCV is one "
            "viewer over many sources (glycine, lis, lis-fam3, …), each with its own "
            "gene-family base, and compares only within one base; the reply names the "
            "sources the catalog says hold the annotation (NOT CHECKED without a "
            "record), and source picks one. figure=true opens a publication figure of "
            "the view. Builds a URL only and reads no data."),
        parameters=gcv_params, read_only=True, run=run_gcv)]
