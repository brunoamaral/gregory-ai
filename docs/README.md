# GregoryAI documentation

Index of the docs in this folder. The numbered `00–06` files are the guided
walkthrough (read in order); everything else is reference or design material.

> **Keeping docs current:** when you change a filter, serializer, view, model, or
> route, update [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md) (and the relevant
> view docstring / [02.1-database-tables-and-fields.md](02.1-database-tables-and-fields.md))
> **in the same PR** — that is what keeps this folder from drifting out of sync with the code.

## Guided walkthrough

| Doc | What it covers |
|:----|:---------------|
| [00-intro.md](00-intro.md) | What GregoryAI is and how the pieces fit together. |
| [01-install.md](01-install.md) | Local development setup. |
| [02-sources-and-articles.md](02-sources-and-articles.md) | Sources, feeds, and how articles are ingested. |
| [02.1-database-tables-and-fields.md](02.1-database-tables-and-fields.md) | Schema reference — the main tables and their fields. |
| [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md) | **Canonical API reference** — endpoints, query parameters, auth, search, stats, RSS. |
| [04-machine-learning.md](04-machine-learning.md) | Overview of the ML relevance pipeline. |
| [05-training-models.md](05-training-models.md) | Training and evaluating the ML models. |
| [06-organisations-teams-and-sites.md](06-organisations-teams-and-sites.md) | Organisations, teams, sites, and visibility scoping. |
| [07-mcp-server.md](07-mcp-server.md) | Read-only MCP server — connecting an LLM client, available tools/resources/prompts. |

## API & data reference

| Doc | What it covers |
|:----|:---------------|
| [authors-api.md](authors-api.md) | Authors API — filtering, sorting, and category/timeframe options. |
| [csv-export.md](csv-export.md) | CSV export options across the list and search endpoints. |
| [pubmed-sources.md](pubmed-sources.md) | PubMed search sources: writing the search, excluded publication types, the volume warning, and how they differ from PubMed RSS sources. |
| [patents.md](patents.md) | Patent families: what a record is, setting up an EPO OPS source, the importer and its options. |
| [ema-medicines.md](ema-medicines.md) | EMA medicine approvals: what the data is, the `sync_ema_medicines` command, events, and attribution. |
| [fda-medicines.md](fda-medicines.md) | FDA medicine approvals: Drugs@FDA and the Purple Book, the `sync_fda_medicines` command, events, and attribution. |
| [glossary.md](glossary.md) | Definitions of core terms. |
| [ctis-public-api-schema.md](ctis-public-api-schema.md) | Observed schema of the EU CTIS public API. |
| [clinicaltrialsgov-api/](clinicaltrialsgov-api/) | Reference snapshots of the ClinicalTrials.gov API. |

> Search endpoints (`/articles/search/`, `/trials/search/`, `/authors/search/`) are
> documented in [03-api-and-rss-feeds.md § Search endpoints](03-api-and-rss-feeds.md#search-endpoints).

## Design notes

| Doc | What it covers |
|:----|:---------------|
| [ml-consensus.md](ml-consensus.md) | ML consensus modes and probability thresholds. |
| [trials-field-normalization.md](trials-field-normalization.md) | How raw registry fields are normalized (status, phase, sponsor, countries, …). |
| [trials-multi-source-merge.md](trials-multi-source-merge.md) | Merging trial data across registries. |
| [article-doi-dedup.md](article-doi-dedup.md) | Article de-duplication by DOI. |
| [streaming-csv-response.md](streaming-csv-response.md) | Implementation of streamed CSV responses. |
| [spec-ml-training.md](spec-ml-training.md) | Specification for the ML training workflow. |
| [spec-stats-subject-filter.md](spec-stats-subject-filter.md) | Specification for `?subject=` filtering and the `by_subject` breakdown on `GET /stats/`. |

## Operations & commands

| Doc | What it covers |
|:----|:---------------|
| [cookbook.md](cookbook.md) | Recipes for common tasks (pipeline, exports, feeds). |
| [adding-a-tenant.md](adding-a-tenant.md) | Adding a new site to this instance: the `add_tenant` command and what is left to do by hand. |
| [merging-two-instances.md](merging-two-instances.md) | Moving a second Gregory instance into this one: the `import_instance` command, its rules and the procedure. |
| [subscriptions.md](subscriptions.md) | Subscription/newsletter system. |
| [author-outreach.md](author-outreach.md) | One-time author outreach email — campaign modes, eligibility rules, the legitimate-interest balancing test, circuit breakers, and the first-run runbook. |
| [author-outreach-spec.md](author-outreach-spec.md) | Design spec behind the author outreach feature — the measured data it was sized from, the decisions taken and why, and the alternatives rejected. |
| [subscriptions-audit-2026-07.md](subscriptions-audit-2026-07.md) | Audit of newsletter sending and the email content organizer — open bugs, prioritised. |
| [merge-authors-command.md](merge-authors-command.md) | The author-merge command, the superuser author merge candidates screen, and the automatic merge of clear-cut duplicates. |
| [sponsor-merging.md](sponsor-merging.md) | How duplicate trial sponsors are found, proposed by hand and merged through the sponsor merge candidates queue. |
| [author-labs.md](author-labs.md) | Author labs for superusers — what a lab is, how labs are computed, and how to create, fix, pin, merge and reset them in the admin. |
| [lint-triage.md](lint-triage.md) | Ruff lint-gate worklist. |

## History

| Location | What it covers |
|:---------|:---------------|
| [changelog/](changelog/) | Per-feature implementation notes, newest work first. |
| [incidents/](incidents/) | Data protection and operational incident records, kept for audit. |
| [releases/](releases/) | Release notes, deployment runbooks, and migration-safety checks. |
