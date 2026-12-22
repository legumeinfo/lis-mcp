# Legume Information System MCP Server privacy policy

> **DRAFT for approval. Not published.** Matt Wiese approves the final text. The server
> serves this page at `/privacy-policy` only once this banner is removed.

Effective 2027-01-01. Operated by the National Center for Genome Resources (NCGR), a New
Mexico nonprofit corporation, for the Legume Information System (LIS).

The Legume Information System MCP Server is a Model Context Protocol (MCP) server at
`https://mcp.legumeinfo.org`. AI
assistants such as Claude and ChatGPT connect to it to look up legume genomics data and
scientific literature for their users. This policy covers that server. It does not cover
the AI assistant you use, which has its own privacy policy, or the LIS and NCGR websites,
which have their own.

## Summary

- There are no accounts, no sign-in, no cookies and no analytics.
- The server logs one line per request, for operating and securing the service. That line
  holds your network address, but not what you asked.
- To answer a request, the server passes the request's search terms or identifiers to
  public scientific databases. It never passes your address or any identity of yours.
- We do not sell data, share it for advertising, or use it to profile anyone.

## What the server receives

Your AI assistant decides when to call one of the server's tools, and sends the server only that
call: the tool's name and its arguments, such as a gene ID, a species name or a search
phrase. The server does not receive your conversation, your name, your email address or
your account with the assistant.

## What we record

The server writes one log line for each request it receives:

- the date and time, and how long the reply took;
- the network (IP) address the request came from, as reported by Cloudflare (see below);
  this is often the AI provider's address rather than yours;
- the client's User-Agent string (the name of the software connecting);
- the protocol method and, for a tool call, the tool's name;
- a short one-way hash of the protocol session identifier, so requests in one session can
  be grouped without recording the identifier itself;
- the response's status, size and whether it completed.

The log does **not** record tool arguments or replies. When a tool fails unexpectedly,
the server also logs the error and where in the code it happened; an error message can
occasionally quote part of the request that caused it.

While answering a request, the server may keep temporary copies of public index files it
downloads from data hosts. These hold no information about you and are deleted
automatically.

## How we use it

Only to run the service: to find and fix faults, to measure load and reliability, and to
detect and stop abuse.

## How long we keep it

Request logs, and the error records described above, are kept for 14 days, then
deleted automatically.

## Who else receives data

- **Cloudflare** sits in front of the server, as a network and security service, and
  processes every request on the way to it under
  [Cloudflare's privacy policy](https://www.cloudflare.com/privacypolicy/).
- **Public scientific services** receive the parts of a request needed to answer it, sent
  from the server, not from you:
  - LIS's own data services (the LIS Data Store and the LIS InterMine databases);
  - the US National Center for Biotechnology Information (NCBI), for genome, gene,
    sequencing-run and other Entrez records;
  - OpenAlex, Crossref, Europe PMC, Unpaywall and doi.org, for literature searches, paper
    records, open-access full text and identifier checks;
  - for a paper's full text, the publisher or repository holding it (reached through its
    DOI or the web address given); for a data file given by web address, the host at
    that address.

  The polite-use contact address some of these services ask for is the operator's, not
  yours. Each service handles the requests it receives under its own policy.
- We disclose data otherwise only if the law requires it.

We do not sell or rent data, and we do not share it with advertisers or data brokers.

## Links the server builds

Some tools return links to LIS genome viewers (JBrowse and the Genome Context Viewer).
Building a link sends nothing anywhere; if you open one, your browser contacts that viewer
directly.

## Children

The service is meant for research and education and is not directed at children under 13.
We do not knowingly collect information from them, and the server collects no personal
information beyond the request log above.

## Where data is processed

The server runs in New Mexico, in the United States. Requests from other countries are
processed there, and pass through Cloudflare's global network on the way.

## Your choices

You can use your AI assistant without connecting the server, or disconnect it at any time.
To ask about, or ask us to delete, log entries tied to a network address you used, contact
us below.

## Changes

We will post any change to this policy on this page with a new effective date.

## Governing law

This policy is governed by the laws of the State of New Mexico, United States of America,
the same as the service's [terms of service](terms-of-service.md).

## Contact

mwiese@ncgr.org, or open an issue at
<https://github.com/legumeinfo/lis-mcp/issues>.
