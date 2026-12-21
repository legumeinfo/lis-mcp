"""legumista_agent — the tools legumista serves, and the MCP bridge that serves them.

  tool.py           the Tool interface every tool is built from (name, description,
                    JSON-schema parameters, read_only flag, async run, optional per-call
                    `writes(args)` classifier)
  mcp_server.py     the FastMCP bridge: assembles every family below and serves it

  tools_catalog.py  the resident LIS catalog: the CatalogController the lis_* tools
                    read through, and the survey views lis_find answers with
  tools_lis.py      LIS Data Store discovery and gene lookup
  tools_mine.py     InterMine PathQueries against the LIS mines
  tools_native.py   literature (OpenAlex/Crossref/Europe PMC), NCBI CLIs
  tools_pysam.py    samtools/bcftools/tabix over local and remote indexed files
  toolsets.py       the public and full toolsets; served-set-aware instructions and hints
  _pysam_worker.py  the child process each samtools/bcftools call runs in

The full toolset (the default over stdio) writes into the workspace; the public toolset
(the default over HTTP) never writes. There is no separate write flag. Only the genomics
dispatchers, tabix_index and extract_features act on it.
"""
