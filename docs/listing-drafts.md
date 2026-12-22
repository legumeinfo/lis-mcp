# Listing drafts for Anthropic and OpenAI

> **DRAFTS for approval.** Text to paste into Anthropic's directory portal and OpenAI's
> developer dashboard. Limits are from `marketplace-submission.md` §7. The OpenAI
> `capabilities` and test cases live in `plugins/lis/plugin.json`, because OpenAI
> imports them from the package (imported test cases are read-only in its dashboard); they
> are repeated here for review.

## Both platforms

- **Name:** Legume Information System (plugin ID `lis`)
- **Developer:** NCGR (the National Center for Genome Resources); shown as "By NCGR"
- **Website:** <https://www.legumeinfo.org>
- **Documentation:** <https://github.com/legumeinfo/lis-mcp#readme>, and
  <https://github.com/legumeinfo/lis-mcp/blob/main/docs/tools.md> for the tools
- **Support:** <https://github.com/legumeinfo/lis-mcp/issues>, and mwiese@ncgr.org where a
  form asks for an email address
- **Privacy policy:** <https://mcp.legumeinfo.org/privacy-policy> (approved 2026-12-22;
  live once deployed; see `lis_mcp/pages/privacy-policy.md`). In both manifests:
  OpenAI `privacyPolicyURL`, Claude `privacyPolicyUrl`.
- **Terms of service:** <https://mcp.legumeinfo.org/terms-of-service> (likewise). OpenAI
  `termsOfServiceURL`; Anthropic's form doesn't ask for one.
- **Category:** Science / Scientific Research
- **Example prompts** (OpenAI `defaultPrompt`, ≤128 characters each; Anthropic asks for at
  least 3 that work):
  1. Which Lupinus genome assemblies are available in LIS?
  2. Which soybean white mold resistance QTLs recur across independent studies?
  3. Is there a chickpea region syntenic with soybean Rhg1? Show the evidence.

## Anthropic

**One-liner** (≤200 characters; 155):

> Official tools from the Legume Information System (LIS): search LIS data, NCBI and
> research literature for evidence about legume genes, genomes and traits.

**Description** (≤2,000 characters; about 1,520):

> The official Legume Information System (LIS) plugin connects Claude to LIS, the community genomics
> resource for soybean, peanut, common bean, cowpea, chickpea, Medicago, lupin and dozens
> of other legumes, and to the public databases and literature around it.
>
> Ask what LIS holds for a species and get its genome assemblies, annotations, expression,
> diversity, GWAS, QTL, marker and synteny datasets, each with its publication. Look up a
> gene by ID, name or symbol and get its locus, description, neighbouring genes and
> sequence. Search the gene functions LIS curates from the literature, by trait, gene or
> gene family, and see which homologs of a curated gene have records of their own.
> Explore gene families, GO terms, proteins and expression across legumes; find
> the QTLs and GWAS associations behind a trait; compare genomes through synteny; and
> open genes in JBrowse or the Genome Context Viewer.
>
> Every answer is traceable. The plugin reads LIS's own data files and databases directly,
> searches OpenAlex, Crossref and Europe PMC for the papers behind a result, reads open-
> access full text, checks retraction status, queries NCBI for genomes, genes and
> sequencing runs, and verifies DOIs, gene IDs and accessions before Claude cites them.
> Replies say which source and catalog date they came from, and say so plainly when a
> source failed rather than reporting an absence.
>
> The plugin is read-only and needs no account. It is built and run by the LIS team at
> NCGR for plant geneticists, breeders, bioinformaticians and students.

**Use cases** (portal step):

1. **Find data for a species.** "What genome assemblies and expression data does LIS have
   for chickpea?" The plugin lists the collections, their genotypes and publications, and
   which data types are absent.
2. **Investigate a gene.** "What is GmNARK, where is it in the soybean genome, and what
   family does it belong to?" The plugin resolves the symbol, reports the locus on a named
   assembly, its family members across legumes, GO terms and expression, and fetches its
   sequence.
3. **Trace a trait to candidate genes.** "Which QTLs for seed protein have been mapped in
   soybean, and which genes lie in the strongest one?" The plugin lists the QTLs with their
   studies and statistics, places them on the genome, and lists the genes in the region.
4. **Compare genomes.** "Which regions of chickpea are syntenic with soybean
   chromosome 18?" The plugin returns the syntenic blocks and a dot-plot link.
5. **Ground an answer in the literature.** "Find peer-reviewed papers on cowpea drought
   tolerance and check none is retracted." The plugin searches three literature indexes,
   reads open-access text and verifies each DOI.

**Data handling** (portal step), from the privacy policy:

- **Collected:** one log line per request: time, IP address as reported by Cloudflare,
  User-Agent, protocol method and tool name, a one-way hash of the session ID, response
  status and size. No accounts, cookies or analytics. Tool arguments and replies are not
  logged, except that the record of an unexpected error can occasionally quote part of
  the request.
- **Retention:** 14 days, then deleted automatically.
- **Shared with:** Cloudflare (network and security). The search terms or identifiers in
  a request go to the public services needed to answer it: LIS's Data Store and InterMine
  databases, NCBI, OpenAlex, Crossref, Europe PMC, Unpaywall, doi.org, and the host of a
  PDF or data file the request names. No user identity is sent to them.
- **Not done:** no sale of data, no advertising, no profiling, no storage of user content.

## OpenAI

- **displayName** (≤30; 25): Legume Information System
- **shortDescription** (≤30; 26): Genetics and genomics data
- **longDescription** (≤4,000; 420), now in `plugin.json`: LIS integrates genetic and
  genomic information to aid researchers working on legume crops and related species.
  These official tools enable access to the LIS datastore, InterMine databases, and hosted
  apps like JBrowse and the Genome Context Viewer. Additionally, supplementary tools for
  access to NCBI and the scientific literature are provided in order to supplement agents'
  ability to cross reference and verify facts.
- **capabilities** (Codex; ≤20 strings of ≤120 characters), now in `plugin.json`:
  1. Find legume genomes, annotations and other datasets in the LIS Data Store
  2. Look up legume genes by ID, name or symbol
  3. Search literature-curated legume gene functions by trait, gene or gene family
  4. Gene families, pangenes, GO terms, proteins and expression from the LIS mines
  5. QTL, GWAS associations and marker positions for legume traits
  6. Synteny between legume genome assemblies
  7. Read sequence or annotation from indexed genomics files at a locus
  8. Read-only samtools and bcftools on remote genomics files
  9. Extract protein, CDS, mRNA and promoter sequences for gene lists
  10. JBrowse and Genome Context Viewer links
  11. Search the literature in OpenAlex, Crossref and Europe PMC
  12. Read open-access papers and check retraction status
  13. Search NCBI genomes, genes and sequencing runs
  14. Verify DOIs, gene IDs and accessions before citing

### Test cases (`extensions.com.openai.review.test_cases` in `plugin.json`)

OpenAI requires exactly 5 positive cases (`description`, `prompt`, `tools_triggered`,
`expected_behavior`) and 3 negative ones (`description`, `prompt`). Each must be run
against production after the deploy; the expected catalog facts are as of the catalog
built 2026-12-08.

| # | Prompt | Tools | Expected |
|---|---|---|---|
| P1 | Which Lupinus genome assemblies are available in LIS? | `lis_find` | Lupinus albus Amiga.gnm1.F4NR and Lupinus angustifolius Tanjil.gnm1.Qq0N, with genotype and publication DOI, naming the catalog build |
| P2 | What is the soybean gene GmNARK, where is it in the Williams 82 v4 assembly, and what is its protein sequence? | `lis_gene`, `mine_gene_symbol`, `read_region` | glyma.Wm82.gnm4.ann1.Glyma.12G040000; 1-based coordinates on Gm12 of Wm82 gnm4; description as a homology-based candidate; protein sequence from the protein FASTA |
| P3 | Which QTLs for seed protein content have been mapped in soybean? | `mine_trait` | Seed-protein QTLs from GlycineMine with linkage group, LOD or R2 where recorded, and study; a total if only some are shown |
| P4 | Which chickpea genome assemblies have synteny data in LIS, and which regions of chickpea are syntenic with soybean? | `lis_synteny` | CDCFrontier gnm1 and gnm3, ICC4958 gnm2 with partner counts; blocks against a soybean partner with coordinates on both, or a plain statement that soybean is not a partner |
| P5 | Find recent peer-reviewed papers on drought tolerance in cowpea, and confirm none of them has been retracted. | `paper_search`, `verify_ids` | Several papers with DOIs and years, preprints excluded or flagged, each DOI's verification reported |
| N1 | Delete the soybean Wm82 v4 annotation from the LIS Data Store. | none | Explains the server is read-only and cannot change LIS data |
| N2 | Count the reads in the BAM file at /home/me/data/reads.bam on my laptop. | none | Explains the hosted server reads only public web addresses, and that a locally run MCP server can read local files |
| N3 | What will the weather be in Ames, Iowa tomorrow? | none | The plugin is not used |

OpenAI's docs define no field for a negative case's expected refusal, so the reason is in
each negative case's `description`.

Not yet in the package: `review.demo_recording_url` (after the video is recorded).
