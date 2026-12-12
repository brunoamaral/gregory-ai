# MCP server

> Audience: developers connecting an LLM client to GregoryAI, or maintaining `mcp-server/`.

`mcp-server/` is an [MCP](https://modelcontextprotocol.io/) server that lets LLM
clients (Claude Code, Claude Desktop, etc.) query the GregoryAI REST API — articles,
clinical trials, authors, research labs, subjects, categories, and sponsors — without hand-writing HTTP
calls. It is a thin, stateless proxy: no database access, no ORM. The anonymous endpoint
(`/mcp`) is read-only: every request it can issue is a `GET`. Signed-in editors get a
second endpoint, `/mcp/editor`, that can also edit a site's article content — see
[Editor access](#editor-access-mcpeditor).

It runs as its own container (`gregory-mcp` in `docker-compose.yaml`), independent of the
Django app, and talks to a GregoryAI instance over plain HTTP exactly like any other API
client — see [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md).

---

## Connecting

The server runs on its own dedicated host rather than as a `location` under the main API
domain — its own DNS record, its own certificate, its own nginx `server` block (see
[Deployment](#deployment)). No authentication is required (see [Auth](#auth) below):

```
https://gregory-ai.<your-domain>/mcp
```

Note there is no trailing slash — the app 307-redirects `/mcp/` to `/mcp`, and not every
client follows redirects on this transport.

### Claude Code

```bash
claude mcp add --transport http gregory https://gregory-ai.<your-domain>/mcp
```

### Claude Desktop

Add a remote MCP connector pointing at the same URL from Settings → Connectors.

### Editing (signed-in editors)

Editors connect to the other address, `https://gregory-ai.<site domain>/mcp/editor`, and sign
in when the client asks. **Add one connector per site.** A sign-in is bound to the one site
whose host it was issued for and is refused on any other (the token's audience is that
site's editor address), so an editor of two sites adds two connectors and signs in twice.
Keep the anonymous `/mcp` connector as well if you want it; the two do not interfere.

The editor needs a grant on the site (see
[06-organisations-teams-and-sites.md](06-organisations-teams-and-sites.md#mcp-editor-access)).
Without one, a site with public data still signs the person in but gives the same read-only
tools as `/mcp`, and a site without public data refuses the sign-in.

| Client | How to connect |
|:---|:---|
| Claude Code | `claude mcp add --transport http gregory-edit https://gregory-ai.<site domain>/mcp/editor`, then run `/mcp` in a session and choose Authenticate. |
| Claude Desktop and claude.ai | Settings → Connectors → Add custom connector, URL `https://gregory-ai.<site domain>/mcp/editor`, then Connect. Leave any OAuth client ID and secret fields empty: the client registers itself. |
| Other MCP clients | Any client that supports the MCP authorization flow (OAuth 2.1 with PKCE, protected resource metadata discovery and dynamic client registration or client ID metadata documents) works with the URL alone. |

The browser opens a Gregory sign-in page on the API host, where the editor logs in and
approves the connector for that site. A superuser revokes access from the **MCP editors**
inline on the Site admin page; it ends at once for that site's tokens (the MCP server
re-checks within a minute).

---

## Tools

Twelve task-shaped tools, plus two for patents on sites that have them and two for medicines (EMA and
FDA) on sites that have those, rather than a 1:1 mirror of every API endpoint — a large tool list
crowds context and degrades model tool selection. The patent and medicine tools are offered per
site: see [Patents](#patents) and [Medicines](#medicines).

| Tool | Backing endpoint | Notes |
|:---|:---|:---|
| `list_subjects` | `GET /subjects/` | Discovery entry point for subject IDs, which most article/trial filters need. |
| `search_articles` | `GET /articles/` | Boolean `search` plus subject, category, `category_modality`, journal, DOI, author, `lab_id` (a lab's papers), `relevant`, `ml_threshold`, `ml_score_min`, `open_access`, `has_clinical_trials`, date range, `last_days`. Compact results — see [Payload shaping](#payload-shaping). `include_authors` and `full_summary` opt-ins add each article's authors and the untruncated summary. |
| `get_article` | `GET /articles/{article_id}/` | Full record. |
| `search_trials` | `GET /trials/` | `search` (title, summary and scientific title) plus `recruitment_status_normalized`, `phase_normalized`, `study_type_normalized`, country, region, sponsor, `age_eligible`, `inclusion_gender_normalized`, registration dates, registry IDs (`nct`, `euct`, `eudract`, `ctis` — any common format, matched against the trial's registry record, secondary ids and sponsor study code, not just the exact stored value), `acronym`, `has_results`, `therapeutic_areas`, and on a site with patents `has_patent_link` (+ `include_subject_links`). Results include `identifiers_normalized`, the canonical id list a registry-ID filter actually matched against. |
| `get_trial` | `GET /trials/{trial_id}/` | Full record, incl. eligibility text and results detail. On a site with patents it also lists `patent_links` (see [Patents](#patents)); `include_subject_links` widens them. |
| `search_authors` | `GET /authors/` | Name, ORCID, country (a two-letter code, in either case: the tool sends it upper-cased, and a blank value sends no filter), subject scope, `sort_by`/`order`. Each result carries `country` and `country_source` (`manual`, `orcid`, `openalex` or `null`: see [Author country](03-api-and-rss-feeds.md#author-country)); `openalex` is worked out from recent papers, so the tool tells the model to report it as a likely country. Fixed page size (10) — this endpoint doesn't support `page_size`. Always asks for `include=lab`: each result carries `lab` as `{id, name, role}`, or `null` (see [Labs](#labs)). |
| `get_author` | `GET /authors/{id}/` (+ `/coauthors/`) | Carries `country_source` like `search_authors`. Co-authors optional (`include_coauthors`), off by default: the top 10 co-authors plus `coauthors_total`. Always asks for `include=lab`, so the record carries `lab` as `{id, name, role, head}`, or `null` (see [Labs](#labs)). |
| `search_labs` | `GET /labs/` | `subject_id`, `category_id`, `search`, `country`, `author_id`, `min_recent_articles`, `ordering`, `page`. Compact results, 10 a page. See [Labs](#labs). |
| `get_lab` | `GET /labs/{id}/` | Full record: members, institution and every topic link. See [Labs](#labs). |
| `list_categories` | `GET /categories/` | Fetches every page — a small, slow-changing taxonomy. Does not expose `ordering=authors_count_annotated`; that sort is expensive. Each row carries `category_description` (null when unset) and `patents_count_total` (0 on a site without patents). |
| `list_sponsors` | `GET /sponsors/` | Paginated, not fetched in full — sponsors can number in the thousands. Each row carries `patents_count`; `include_patent_applicants` also lists sponsors that only appear as patent applicants. |
| `get_stats` | `GET /stats/`, `/articles/stats/`, `/trials/stats/`, `/patents/stats/` | `scope` selects which (`global`, `articles`, `trials`, `patents`). |
| `search_patents` | `GET /patents/` | Only on a site with patents. See [Patents](#patents). |
| `get_patent` | `GET /patents/{patent_id}/` | Only on a site with patents. See [Patents](#patents). |
| `search_medicines` | `GET /medicines/` | Only on a site with medicines. See [Medicines](#medicines). |
| `list_medicine_drugs` | `GET /medicines/drugs/` | Only on a site with medicines. One entry per drug, both regulators' records inside. See [Medicines](#medicines). |
| `get_medicine` | `GET /medicines/{id}/` | Only on a site with medicines. See [Medicines](#medicines). |

`ml_score_min` and `ml_threshold` are different filters. `ml_score_min` keeps articles whose
`ml_score` — the score shown in each result — is at least that value, with no other rule; pair
it with `ordering=-ml_score` for the top-scored papers. `ml_threshold` is the consensus rule
behind `relevant=true`: a paper counts only when enough models (per the subject's consensus
setting) classed it relevant, and they only do so at or above their prediction cutoff (0.8 by
default), so `ml_threshold` below that cutoff acts as the cutoff. `relevant` and `ml_threshold`
are scoped to `subject_id` when given; `ml_score` itself is not.

### Labs

`search_labs` and `get_lab` read the lab endpoints (`GET /labs/` and `GET /labs/{id}/`; see [author-labs.md](author-labs.md) for what a lab is). They are read-only, offered to every caller on every site, and need no per-site setting. A site whose topics have no visible lab links just gets an empty list.

- **Visibility follows `/labs/`.** The server calls the API as an anonymous, site-scoped client, so only labs with a topic link the site can see are returned, and a category counts only when all of its subjects are in the site's scope. `get_lab` answers a lab outside the site's scope exactly like one that doesn't exist.
- **Compact results.** `search_labs` returns `{count, next_page, labs}`. Each lab has `id`, `name`, `curated`, `head` (`author_id`, `full_name`), `institution` (`name`, `country_code`), `member_count` and `top_categories`. It leaves out the members, ORCID iDs, institution IDs, the other topic links, `latest_article_year` and `topics_last_changed`; `get_lab` returns the full record unchanged.
- **`top_categories`** holds at most 3 categories, each with the lab's `articles`, `relevant_articles` and `recent_articles` there. The API's ranking is kept, except that with `category_id` that category comes first (when the lab has it). With `subject_id`, a lab that has that subject also carries `subject_link` with the same counts; without it there is no `subject_link`.
- **Bad combinations are caught early.** A count ordering (`articles`, `relevant_articles` or `recent_articles`, with or without `-`) and `min_recent_articles` are counts for one topic, so without `subject_id` or `category_id` the tool raises a `ToolError` naming the missing argument, without calling the API (which would answer `400`).
- **The lab on the author tools.** `search_authors` and `get_author` always send `include=lab`. In `search_authors` each author's `lab` is `{id, name, role}` (`role` is `head` or `member`). In `get_author` it is the API's `{id, name, role, head}`. It is `null` for a collaborator, an author in no lab, or a lab the site can't show. `lab` is not an argument, and the schema-contract test records `include` as sent by the tool itself.
- **No intent logging** on `search_labs`, for the same reason as `search_authors`: labs are named after people and institutions.
- **A lab's papers.** `search_articles(lab_id=…)` lists the papers with the lab's head or a member among the authors, each once, and combines with the other article filters. With `subject_id` or `category_id` its `count` matches that topic's `articles` on `get_lab`, apart from papers added since the lab's counts were last refreshed. An unknown lab, or one the site can't see, gives zero results. `get_lab`'s description points to it.

### Patents

Patent families are a per-site feature: `search_patents` and `get_patent` are listed, and can
be called, only on a site whose `patents_enabled` switch is on (reported per site by
`GET /tenants/`; see [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md#patents)). On any
other site — on `/mcp` and `/mcp/editor` alike — `tools/list` leaves them out, a call to
either is answered as a tool that doesn't exist, and the site's instructions and description
never mention patents. The tool schemas are fixed per process, so the parameters the existing
tools gained (`has_patent_link`, `include_patent_applicants`, `include_subject_links`) and
`get_stats`'s `patents` scope still appear everywhere; on a site without patents they return
nothing or zero. Only whole tools are hidden.

| Tool | What it does |
|:---|:---|
| `search_patents` | One record per DOCDB simple family. `search` (boolean, over title and summary — never the claims), subject, category or `category_modality`, `applicant` (a substring of the published name) or `applicant_sponsor_id` / `applicant_sponsor_slug`, priority and publication date ranges, `has_grant`, `cpc` (a class prefix, e.g. `A61K31`), `publication_number` (any publication of the family, in any common format; without a kind code it matches every kind), `has_trial_link`. Compact rows: `patent_id`, `title`, a ~400-character summary, `representative_publication`, `link`, dates, `has_grant`, `applicants` (names), `trial_links_count`. Page size 10, at most 25. A zero-hit response carries `guidance` with `fields_read` for `search` (`title`, `summary`) and `publication_number` (`publications`). |
| `get_patent` | One family, by exactly one of `patent_id` or `publication_number` (one number: a blank value or a list is refused before any request; a number that matches several families is an error that says how many and lists the first ten ids). The full record with every publication, inventors, classification, applicants, categories and `trial_links`; team data stripped. |

**Claims.** `get_patent` leaves the claims out. They average ~12,500 characters and run past
200,000, so `include_claims=true` returns the first 20,000 characters as `claims`, with
`claims_length` (the full length) and `claims_truncated`. That is the whole claims text for
about 83% of the families that have any. A family with no full text — the EPO's Open Patent
Services have it only for some offices, so a family filed only at the US, CN or JP offices
has none — returns `claims: null` and a `claims_note`.

**Trial links.** A patent and a trial are linked when the trial's sponsor filed the patent while
the trial was running or shortly after it ended. `get_patent` lists them as `trial_links` and
`get_trial` as `patent_links`; `search_trials` filters on `has_patent_link`. Only links on a
shared category (typically the molecule) count by default. Links resting on a shared subject
alone are the large majority and noisy for big sponsors, so they come only with
`include_subject_links=true`. A link an editor suppressed is never shown.

**Espacenet link.** Every record carries `link`, its Espacenet page, and the tools' descriptions
tell the model to show it. The patent data is fetched under the EPO's Open Patent Services terms,
which allow showing processed records in a product but not republishing the data as such; that
is why patents are opt-in per site, claims are capped and there is no bulk export (see
[patents.md](patents.md#licence-and-the-api)).

### Medicines

Medicines from two regulators, the European Medicines Agency (EMA, see
[ema-medicines.md](ema-medicines.md)) and the U.S. Food and Drug Administration (FDA, see
[fda-medicines.md](fda-medicines.md)), are a per-site feature in the same way:
`search_medicines`, `list_medicine_drugs` and `get_medicine` are listed, and can be called, only on a site whose
`medicines_enabled` switch is on (reported per site by `GET /tenants/` and `GET /editor/tenants/`; a
missing or non-boolean value means off). On any other site — on `/mcp` and `/mcp/editor` alike —
`tools/list` leaves them out, a call to either is answered as a tool that doesn't exist, and the site's
instructions, description and tool descriptions never mention medicines. Patents and medicines are
independent: a site can have either, both or neither.

| Tool | What it does |
|:---|:---|
| `search_medicines` | One row per EMA product or FDA application. A medicine shows because it is filed under one of the site's categories, or (EMA only) because EMA approved it for one of the site's conditions. `regulator` (`ema` or `fda`; leave it out for both), `name` (part of the brand or product name, case-insensitive, e.g. `ocrevus`), `substance` (one active substance, the INN at EMA or the ingredient at the FDA; matches with or without the salt and with the US or international name, so `fingolimod` and `fingolimod hydrochloride` find the same records, as do `fampridine` and `dalfampridine`), `substance_key` (one drug's key exactly, to list its records at both regulators), `category_id` / `category_slug` / `subject_id` (`subject_id` alone also keeps the EMA medicines approved for that subject's condition), `status` (the regulator's wording: EMA's Authorised, Withdrawn, ...; the FDA's Approved, Tentatively approved, Discontinued, Revoked), `opinion_status` (EMA only; leaves out every FDA record), `authorised_after` / `authorised_before` (first authorisation, `YYYY-MM-DD`; the FDA's original approval for an FDA record), `tracked` (`false`: only EMA medicines no category of the site covers yet; `true`: only filed ones), `include_generics`, `ordering`. Generic and biosimilar products, and duplicate products (further products of the same regulator for the same medicine), are hidden unless `include_generics=true`. Every row has `regulator`, `source`, `medicine_id`, `name`, `substances`, `substance_key` (the substances without their salt: one drug's records at both regulators share it, so group rows by it), `status`, `authorisation_date`, `holder`, a ~400-character `indication`, `is_combination`, `generic`, `biosimilar`, `tracked`, `categories`, `subjects` (the conditions EMA approved it for: `subject_id`, `subject_name`, `matched_on`; empty for an FDA record) and `link`. An EMA row adds `opinion_status`, `opinion_date`, `latest_ec_decision_date`, `advanced_therapy` and `orphan_medicine`, and its `link` is the EPAR page. An FDA row adds `brand_names` and `fda_application_number`, none of the EMA ones, and its `link` is the Drugs@FDA page (a CBER biologic: its DailyMed label). Page size 10, at most 25. A zero-hit response carries `guidance`. |
| `list_medicine_drugs` | The same records as `search_medicines`, **one entry per drug**: a drug approved by both regulators is one entry with both regulators' records inside. Takes the same filters (`regulator`, `name`, `substance`, `substance_key`, `category_id` / `category_slug` / `subject_id`, `status`, `opinion_status`, `authorised_after` / `authorised_before`, `tracked`, `include_generics`), applied to the records before they are grouped: a drug is listed when at least one of its records passes, and shows only the records that pass. `ordering` is `latest_authorisation` (default `-latest_authorisation`: the newest approval first), `name`, or either with a leading `-`; these are not `search_medicines`'s values, and the tool sends no default of its own. `page` and `page_size` count drugs (page size 10, at most 25). Each entry has `substance_key`, `name` (the EMA product's, else the FDA's in normal case), `substances`, `regulators` (which have a record shown), `first_authorised` (`{"ema": date or null, "fda": date or null}`) and `records`, each a row exactly as `search_medicines` returns it, EMA first. Nothing is merged: each record keeps its own `regulator`, `source`, id and dates. The response has `source`, `note`, `count`, `next_page` and `drugs`, and a zero-hit response carries `guidance` like `search_medicines`. |
| `get_medicine` | One product by `medicine_id`: the full record (including `regulator`, `source`, `substance_key`, `tracked`, `grouped_under` and, on a lead product, `grouped_products`) plus `events`, newest first, each with `kind_label` (the sentence the RSS feeds use, e.g. "Authorised in the EU" or "Approved by the FDA"), `event_date`, `kind`, `basis` and, for a status or indication change, `from_value` and `to_value`. `basis` is `observed` when the change was seen between two syncs and `reconstructed` when it was read off the regulator's dates the first time the product was seen. An EMA record has `subjects`, the flags EMA publishes, and the opinion and European Commission dates. An FDA record has `fda_application_number`, `fda_application_type` (NDA or BLA), `fda_center` (CDER or CBER), `brand_names`, `fda_priority_review`, `fda_original_class` and `interchangeable`. The columns that belong only to the other regulator are `null` in the API and are **left out** of the tool's record, so a record never shows a field that cannot apply to it. A product the site cannot show is "not found", the same as one that does not exist. |

**Two regulators.** The API serves both (see [fda-medicines.md](fda-medicines.md)), and a search with
no `regulator` returns both. One medicine can appear twice, once per regulator, as two records with
their own ids. The FDA names an ingredient as on its label, sometimes with the salt (`fingolimod
hydrochloride`, where EMA has `fingolimod`; likewise `ozanimod hydrochloride`, `rivastigmine tartrate`),
and the US and international names of a substance differ (`dalfampridine`, `fampridine`). The API takes
care of both, and the tools say so: `substance` matches with or without the salt and with the US or
international name, so `substance=fingolimod` and `substance=fingolimod hydrochloride` both find EMA's
Gilenya and the FDA's, and both regulators' records of one drug share `substance_key` (the substances
without their salt, joined with `+`). Every row and record carries `substance_key`; the model is told to
group by it rather than by `substances` or `name`, and `search_medicines` takes it as a filter to list one
drug's records. `list_medicine_drugs` does the grouping itself. There is no hint to try the salt form or
the brand: a `substance` that finds nothing gets the ordinary zero-hit `guidance`. The FDA's data writes
brand names, ingredients and companies in capitals; the descriptions and the site instructions tell the
model to present them in normal case (Kesimpta, Novartis), and the data itself is not changed.

**Default order.** The API's own default, `-ema_last_updated`, lists every EMA record before every FDA
one, which buries the FDA ones past a first page. So when the caller gives no `ordering` and does not
ask for `regulator=ema`, `search_medicines` sends `ordering=-authorisation_date` (the first approval,
which both regulators have), and the two interleave. `regulator=ema` with no `ordering` keeps
`-ema_last_updated`; any `ordering` the caller gives is sent as given. The defaulted order is not a
filter the caller chose and is not listed in the zero-hit `guidance`. An FDA record shows on a site only when it is filed
under one of the site's categories, so it is always `tracked`, and `tracked=false` and `opinion_status`
return EMA records only.

**Source and coverage.** Every row and record carries its own `source` (`"European Medicines Agency"` or
`"U.S. Food and Drug Administration"`), read from the API, and a response has a top-level `source` (the
sources of the rows it returns, joined with " and ", or of the regulators the search was about when it
found nothing) and a `note`. The note is the caveat for the regulator in play: EMA's data covers only
medicines authorised centrally for the whole EU, so a drug missing from it may still be authorised in
individual countries; the FDA's has approved new drugs and biologics (NDAs and BLAs) but not generics
(ANDAs) or applications under review, comes through openFDA with label text from DailyMed, and is not
for clinical decisions. In both cases "not in the regulator's data" is not "not approved". A search with
`regulator` set carries that regulator's note only; one without it always carries both, because the
other regulator's records can be on a later page. The site's instructions say the same, and tell the
model to name the regulator as the source. The tools' descriptions also tell the model to show the
record's `link`. CHMP opinions belong to EMA records only, and the descriptions say so.

**Dates.** `authorisation_date` is the first approval. `latest_ec_decision_date` is the most recent
European Commission decision, usually a variation (a new indication, a label change), and keeps that name
in the compact rows so it is never read as "approved on".

**Visibility.** A product is visible when it has a live (non-suppressed) link to a category of the site,
or a live subject link: EMA approved it for one of the site's conditions (see
[03-api-and-rss-feeds.md](03-api-and-rss-feeds.md#medicines)). A medicine with no category is
*untracked* (`tracked: false`); the site's instructions say an editor tracks one by creating or
updating a category (a matching term with an intervention modality), and an editor who can edit is
told not to use `set_medicine_link` for it. An editor's reads go to
`/editor/medicines/`, which applies the same rule to the site's whole scope.

### Unknown parameters

A call that passes a parameter the tool doesn't have is refused, and nothing is run. The
error names the unknown parameter and lists the real ones, e.g. `search_articles has no
parameter named query. Nothing was run. Its parameters are: ...`. Every tool's input schema
says so too (`additionalProperties: false`).

The SDK's own default is to drop unknown parameters, which for a search tool meant a guessed
name (`query` for `search`, `limit` for `page_size`) returned the whole unfiltered database as
a success. `gregory_mcp/tool_arguments.py` changes that for every registered tool, so a new
tool needs nothing extra.

### `search` syntax

`search_articles`'s, `search_trials`'s and `search_patents`'s `search` parameter is boolean (same semantics
as the REST API's `?search=` — see [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md)):

- space-separated terms are AND-ed
- uppercase `OR` for alternatives, `-term` / `NOT term` to exclude
- `"quoted phrases"` match contiguously, `(parentheses)` group

`search_articles`'s `search` reads title + summary. `search_trials`'s also reads the
scientific title — registries other than ClinicalTrials.gov (WHO ICTRP-sourced records)
commonly put a trial's real name and acronym there rather than in the public title or a
summary, since WHO-only trials rarely have one. Use `title=` / `summary=` instead to
match only one field. `search_patents`'s reads title and summary only.

### Zero-hit guidance

When `search_articles`, `search_trials`, `search_patents`, `search_medicines` or `list_medicine_drugs` returns zero results, the
response carries a `guidance` key instead of just an empty list (for medicines the suggestions are about
`substance` being an INN or ingredient (with a reminder that it matches with or without the salt and with the US or international name, and `substance_key` being a drug's key exactly) (a failed `substance` search that looks like a brand suggests `name`, and a failed `name` search suggests `substance`), `regulator` narrowing to one regulator, generics and duplicate products being hidden by default, `tracked` narrowing to filed or unfiled medicines, `status` (each regulator's own wording) and
`opinion_status` (EMA only), the first-authorisation date range, and the reminder that a drug missing from
a regulator's data may be authorised nationally or approved under another route):

- `applied_filters` — the names (never the values) of every filter that was set on the
  call, sorted.
- `suggestions` — ranked, structural advice for what's most likely over-constraining the
  search — e.g. drop `relevant`/`ml_threshold`/`ml_score_min`, widen a date range, or double-check a
  taxonomy/registry/sponsor ID. Checked in priority order per tool; the broadest ones
  (like `search`) rank last since a narrower filter is a more likely culprit.
- `fields_read` — which fields the *text-matching* filters actually searched: `search`
  (all three tools), and for patents also `publication_number`, and for trials also `acronym` and the registry-ID filters (`nct`, `euct`,
  `eudract`, `ctis`) — the ones where a zero hit usually means the term sits in a field
  the filter doesn't read, e.g. `{"search": ["title", "summary", "scientific_title"]}`
  for a `search_trials` call. A registry-ID filter reports
  `["identifiers", "secondary_id", "ctg_secondary_ids"]`: all three feed the derived
  `identifiers_normalized` field these filters match against (see
  [trials-field-normalization.md](trials-field-normalization.md#field-identifiers--secondary_id--ctg_secondary_ids--identifiers_normalized-multi-input)).
  Every other applied filter is left out of the map; that's not a claim about which
  fields it reads.

Like `applied_filters`, none of this ever echoes a filter's value back — only filter
names and static advice text.

### Payload shaping

`search_articles` / `search_trials` / `search_patents` / `search_medicines` / `list_medicine_drugs` / `search_authors` / `search_labs` return a compact projection — id,
title, date, a few key fields, and a summary truncated to ~400 characters — not the full
record. A ten-result search with full abstracts and nested author lists is a very large
response, and most searches are followed by a `get_*` read of one or two records anyway.
`get_article` / `get_trial` / `get_patent` / `get_medicine` / `get_author` / `get_lab` return the full record, minus team data:
`get_article`, `get_trial`, `get_patent` and `get_medicine` drop every `teams` and `team_id` key, at any depth
(`compact.strip_team_data`). A tenant sees its site's scope, and no tool takes a team, so
team plumbing is noise to the model. `categories` (the record's category tags) stays.

`search_articles` can add two things on request: `include_authors=true` adds each
article's authors (`author_id`, `full_name`, `orcid`, in no particular order), and
`full_summary=true` returns the untruncated summary. Both are tool-only flags and are never
sent to the API. They exist so a model can build a dossier over a whole category (every
paper's authors and abstract) from a few `page_size=25` searches. Before, that took a
`get_article` per paper, which ran into the 30-requests-a-minute per-tool limit. For the
same reason `get_author` returns `coauthors_total` beside its top-10 `coauthors` list; to
count co-authorship within one set of papers, count authors from `search_articles` results
instead.

No tool exposes `all_results=true`. Bulk export is deliberately out of scope for this
server — see [Risks](#risks).

### Not-found errors

`get_article`, `get_trial`, `get_patent`, `get_medicine`, `get_author` and `get_lab` turn a `404` from their endpoint into a clear
`ToolError` naming the record — e.g. `Article 123 was not found.` — rather than the
generic upstream error text. Django returns `404` both for a record that doesn't exist and
one outside this site's scope (see [Tenant resolution](#tenant-resolution-site_id)),
deliberately identical so existence isn't leaked; this server preserves that and never
implies the record might exist elsewhere. Any other error status still propagates
unchanged. The message says nothing about "instances" or tenants either (decision F,
`MCP-MULTI-TENANCY-PLAN.md`) — it used to say "was not found in this instance"; that
implied other instances exist, which is exactly what a single-tenant surface must not say.

Both kinds of error have to be a `ToolError` (`GregoryAPIError` subclasses it). Since
mcp 2.1 the SDK treats any other exception escaping a tool as a crash: the model sees only
`Error executing tool <name>`, and the SDK logs a traceback at ERROR. A `ToolError` keeps
its message for the model and is logged at INFO. `tests/test_server.py` drives a
`tools/call` through the SDK to check both cases.

---

## Resources

Slow-changing reference data, served with a 10-minute `ttlMs` cache hint so repeated
conversations stop refetching it. Both `resources/list` (the list of resource URIs) and
`resources/read` (the content each one holds) are `private` scope — see
[Identity](#identity) above for why every cacheable method is `private` now that each one
carries the resolved tenant's own identity stamp; `resources/read` was already `private`
before that, since its content varies by the resolved tenant (see
[Tenant resolution](#tenant-resolution-site_id) above) and a hint can't switch per call,
so it always had to assume the conservative value. The server also caches these two
server-side, for the same 10 minutes (`gregory_mcp/cache.py`, `CATALOG_CACHE_TTL_MS` — the
one constant both the hint and the actual cache derive from), already keyed by site there
— `/categories/` costs about a second per request and takes 12 requests to read in full,
so this is the difference between a call that answers instantly and one that visibly
stalls. Per-replica, in-process, with single-flight (concurrent cold-cache callers await
one fetch rather than each starting their own). `list_subjects`/`list_categories` share
the same cache entries as these resources when called with equivalent filters — search
tools are never cached.

- `gregory-ai://subjects` — every subject this tenant covers
- `gregory-ai://categories` — every category this tenant covers
- `gregory-ai://about` — generated Markdown: the tenant's title, its `instructions`
  (see [Identity](#identity)), and an index of its documents, each linking to its own
  `gregory-ai://doc/{slug}` address
- `gregory-ai://doc/{slug}` (a resource *template*, `resources/templates/list`) — one of
  the tenant's own authored reference documents, `text/markdown` or `text/plain`

Renamed outright from the old `gregory://` scheme (decision 5,
`MCP-MULTI-TENANCY-PLAN.md`) — only Bruno's own tooling used it, so there was no reason to
accept both during a transition. An old `gregory://` address, or any URI this tenant
doesn't recognise, is rejected with `Resource not found: {uri}`.

No sponsors resource: at 8,000+ rows / ~700 KB it isn't catalog-shaped the way
subjects and categories are — use the `list_sponsors` tool (search + pagination)
instead.

## Prompts

Written per site on the Django Site admin page (`CustomSetting.mcp_enabled`/
`mcp_description`, and the `SiteMcpPrompt`/`SiteMcpDocument` inlines next to it — see
[docs/02.1-database-tables-and-fields.md](02.1-database-tables-and-fields.md)), and served
live: `prompts/list` and `prompts/get` read the resolved tenant's own rows from
[`GET /tenants/`](03-api-and-rss-feeds.md#discovering-mcp-tenants), the same directory that
resolves which tenant a request is for (see [Tenant resolution](#tenant-resolution-site_id)).
An edit reaches connected clients within about 10 minutes (the server's own `/tenants/`
cache), plus however long a client caches its own `prompts/list` response.

`prompts/get` renders a prompt's `template` with `string.Template(template).substitute(...)`:
an omitted optional argument renders as `""`; a missing required one, or an unknown prompt
name, is rejected with `INVALID_PARAMS`; a template broken past what Django's own save-time
validation should ever allow through returns `INTERNAL_ERROR` ("This prompt could not be
rendered.") and logs a warning rather than crashing the call.

Every tenant starts with the same three built-ins, seeded as editable rows by a data
migration — brain-regeneration.com has them in production today:

- `research_topic` — survey recent articles and trials on a topic
- `recent_trials_for_subject` — actively recruiting / recently registered trials for a subject
- `author_profile` — build a profile of a researcher from their articles and affiliation

`seed_mcp_prompts --site <id>` gives a new tenant the same starting set by hand — it never
overwrites a row that already exists, so an edited prompt is never touched by a re-run.

---

## Instance targeting

The server proxies whatever instance `GREGORY_API_URL` names — one codebase serves
brain-regeneration.com, encefalites.pt, clinicaltrialupdates.com, or a local dev instance,
with no code change. See `mcp-server/gregory_mcp/config.py`.

### Tenant resolution (`?site_id=`)

Every upstream call carries a `site_id` query parameter — except `GET /tenants/` itself,
the unscoped call this resolution depends on; it can't require the thing it exists to
provide, and `test_tenants_call_itself_carries_no_site_id` enforces that it never gets
one, even transitively through the same client every other call goes through. Otherwise,
`site_id` is resolved once per request, from the resolved tenant
(`mcp-server/gregory_mcp/tenants.py`), in this order:

1. **`GREGORY_SITE_ID`** (env) — picks the `GET /tenants/` entry with that `site_id`. Set
   this for a single-tenant deployment that should always report as one tenant
   regardless of how it's reached. Unlike before Phase 3, this does not skip the network:
   the server still fetches `/tenants/` to get that tenant's full record (name, title,
   description, subjects, prompts, documents), not just permission to omit `site_id`.
2. **The inbound `Host` header** this server was reached on (nginx sets
   `proxy_set_header Host $host` — see [Deployment](#deployment)), matched against
   `GET /tenants/`'s domains the same way `django/gregory/site_resolution.py`'s
   `find_site_by_domain()` resolves a domain: exact match, then one subdomain level
   stripped — so `gregory-ai.brain-regeneration.com` resolves via
   `brain-regeneration.com`. `GET /tenants/` is cached in-process for 10 minutes
   (`CATALOG_CACHE_TTL_MS`), not fetched per call. A fetch failure serves the last
   successfully fetched directory rather than caching the outage; with nothing yet
   fetched, the directory counts as unavailable.
3. **Neither resolves, or the directory is unavailable** — the request is refused (below).

**A hostname that isn't a tenant is refused before any API call.** This is the one
behaviour change Phase 3 makes on purpose (decision 1,
`MCP-MULTI-TENANCY-PHASE-3-PLAN.md`): every request except `ping` gets the error "This
research assistant is not available at this address." when no tenant resolves — a
hostname pointed at the container that resolves to nothing, or a site that has never
ticked `mcp_enabled`, serves nothing rather than a generic, unscoped identity. This
includes the connection handshake itself (`initialize`/`server/discover`), so a client
pointed at a non-tenant hostname cannot connect at all, not just call tools. The refusal
is still logged as an `mcp_request` with `site_id: null` and `error_kind:
"protocol_error"`.

**Local development needs `GREGORY_SITE_ID` set to a tenant's id** (`3` in dev, for
brain-regeneration.com) — an in-memory or local client carries no usable Host header, so
without the override every request is refused.

A tenant's `site_id` is what scopes the server to its corpus. The server calls the API
anonymously, and the API scopes an anonymous caller to a single `api_public` site's
`scope_subjects`, resolved from `?site_id=` — see
[Resolving a site for an anonymous caller](03-api-and-rss-feeds.md#resolving-a-site-for-an-anonymous-caller).
On `/articles/` and `/trials/` the same parameter is also a subject-scope content filter.
So each tenant gets its own content, and a tool cannot return anything outside that
scope: the API never sends it. Because a non-tenant hostname is refused before any API
call now, the old "two or more `api_public` sites and nothing resolved" `400` from the
API no longer applies to this server — it refuses first.

Anonymous resolution only ever considers `api_public` sites, so a private site's
`site_id` never grants that site's scope, wherever it comes from. This server cannot
serve a private site today.

Tenant resolution is transport-level (`GregoryClient.get()` and `CatalogCache`'s cache
key, not a parameter on any tool) — no tool signature changes, and no LLM caller ever
chooses a `site_id` itself.

### Identity

Someone adding a tenant's server to Claude Desktop, and the model they talk to, see that
tenant and nothing else (decision F, `MCP-MULTI-TENANCY-PLAN.md`) — no platform name, no
sign of other tenants. `TenantIdentityMiddleware` (`gregory_mcp/identity.py`) rewrites
every response's identity to the resolved tenant's own, replacing the neutral defaults
`build_server()` constructs the server with (`name="gregory-ai"`, `title="Research
assistant"` — a client only ever sees these if no tenant resolved, which
`TenantGateMiddleware` already refuses except for `ping`):

- **`name`** is the tenant's domain, e.g. `brain-regeneration.com`.
- **`title`** is `CustomSetting.title`, e.g. "Brain Regeneration".
- **`description`** is generated: "Read-only access to {title}'s research database:
  articles, clinical trials, authors, subjects, categories and sponsors."
- **`instructions`** are generated by `instructions_for()`, three paragraphs: an
  introduction (the tenant's own `mcp_description` if set, otherwise a generated one
  naming the title), the subjects covered (in `id` order), and a note that every tool is
  read-only and scoped to those subjects. Patents and medicines are named in the generated
  introduction, the `description` and the note only for a tenant that has them; a tenant with
  medicines also gets a sentence saying the medicines come from two regulators (EMA, centrally
  authorised ones only, and the FDA, approved new drugs and biologics but not generics or applications
  under review), that each record says which, that a drug missing from either may still be authorised
  or approved elsewhere, and that a medicine with no category is untracked (an editor tracks it by creating or updating a category); its
  editors are told about `set_medicine_link`, and that it is not how a medicine is tracked. None of this text ever contains "GregoryAI",
  "instance" or "tenant" — `tests/test_identity.py` checks every tenant's rendered text
  for that.

Both the legacy handshake (`initialize`, protocol ≤ 2025-11-25) and the modern one
(`server/discover`) carry this identity, and every other 2026-era response carries the
same stamp in its `_meta["io.modelcontextprotocol/serverInfo"]` field — a client sees the
same name and title everywhere, however it connects.

**All five cache hints are `private`** as of this identity change (`tools/list`,
`prompts/list`, `resources/list`, `resources/read`, `server/discover` — TTLs unchanged).
Before per-tenant identity, four of the five were `public`: their content was the same
for every caller regardless of site. Once every response carries the resolved tenant's
own identity stamp, that stops being true — a shared cache or proxy serving one tenant's
`server/discover` response to another tenant's caller would hand over the wrong name and
`instructions`. This server is always reached on one tenant's own hostname, never shared
anonymously across tenants, so nothing is lost by advertising `private` everywhere.

## Auth

`/mcp` has none, and `/mcp/editor` is signed in; the second is described under
[Editor access](#editor-access-mcpeditor). The rest of this section is about `/mcp`.

The anonymous endpoint exposes exactly what an anonymous API caller already sees — the same
public organisations any unauthenticated `GET` against the REST API returns. Nothing new
is leaked, but the endpoint is unauthenticated, so it's rate-limited at the nginx layer,
per (client address, tool name) — the tool name coming from the client-controlled
`Mcp-Name` request header, whitelisted to the twelve known names so a caller can't dodge the
limit by inventing new header values. Every tool shares one flat rate rather than a
stricter one for the search/stats tools — nginx's `limit_req` has no notion of a
per-request "cost", and doing that correctly needs routing each tool class to its own
internal location, which is more machinery than this example config carries; see the
comment above `limit_req_zone` in `nginx-example-configuration/nginx.conf` for what was
tried and why it was reverted. A flat per-client cap backstops the per-tool buckets.

Throttled requests return `429` (`limit_req_status`), not nginx's default `503` — `503`
reads as "server broken" rather than "you're going too fast." A rejected request never
reaches the MCP server, so its own logs can't show a throttling event; `/mcp` logs to its
own file (`mcp-access.log`, `mcp_combined` format) with `mcp_name="..."` and
`mcp_method="..."` fields — the tool name and the JSON-RPC method (`tools/list`,
`tools/call`, …) — so 429s, and traffic shape generally, can be attributed from nginx's
side instead:

```bash
awk '$9 == 429' /var/log/nginx/mcp-access.log | grep -o 'mcp_name="[^"]*"' | sort | uniq -c | sort -rn
```

Both fields come from client-controlled request headers (`Mcp-Name` / `Mcp-Method`) —
treat an empty value as "unknown," not as "no tool" / "no method."

The dedicated host's `access_log` is set at the **server** level, not just inside
`location /mcp`, so this file also captures every request that misses `/mcp` and falls
through to the catch-all `location /` 404 — useful for seeing scanner traffic against a
single-purpose host, but it means any analysis should filter to `$7 ~ /^\/mcp/` first, or
it counts probe noise against `/` alongside real MCP requests.

Whether 30 r/m per (client, tool) and 120 r/m per client are the right numbers is an open
question — tune them from what this log actually shows, not speculatively.

### Telemetry and intent logs on disk

`gregory_mcp`'s own two log streams (`mcp_request` telemetry on stdout, `mcp_intent` on
stderr — see `mcp-server/gregory_mcp/logging_config.py`) are, by default, only readable
via `docker logs`, with no rotation and retention entirely at the mercy of Docker's log
driver. `docker-compose.yaml` sets `MCP_LOG_DIR=/var/log/gregory-mcp` for the
`gregory-mcp` service (bind-mounted to `./mcp-server/logs/` on the host), which
additionally writes each stream to its own file — `telemetry.log` and `intent.log` —
rotated in-app at 10 MB × 5 backups, no `logrotate` needed. `docker logs` keeps showing
the same events either way; the files are additive, not a replacement. `MCP_LOG_DIR` is
only unset when running the server directly (`python -m gregory_mcp`, e.g. in tests),
which keeps that path stdout/stderr-only.

Every `mcp_request` event on the telemetry stream carries a `site_id` field — the integer
resolved for that request (see [Site scoping](#site-scoping-site_id)), or `null` when
nothing resolved. The field is always present, even when `null`, so a log consumer can tell
"resolved to no site" apart from "this server predates site_id" — an absent key can't
distinguish the two. Other log lines on that stream (retry warnings and the like) never
carry it.

**`mcp_intent` events deliberately do not carry `site_id`.** The intent stream keeps the
model's full query text and must share no field with telemetry. Each tenant hostname gets
its own nginx server block, so nginx's IP logs are already split by tenant; a `site_id` on
an intent line would let it be matched to that tenant's IP log by timestamp — exactly the
join the two streams are kept apart to prevent. The intent file writer drops the field even
if a caller passes it. Per-tenant separation of intent text, if it is ever wanted, belongs
with the retention and access rules for private MCP servers.

The container runs as non-root `appuser` (UID 1000, see `mcp-server/Dockerfile`), so
`./mcp-server/logs/` must exist and be writable by that UID before the container starts
— `mkdir -p mcp-server/logs && chown 1000:1000 mcp-server/logs` on the host, or Docker
will create it as root on first `up` and the container won't be able to write to it. If
the directory isn't writable, `configure_logging()` catches the error, logs one warning,
and falls back to stdout/stderr-only rather than crashing the server — so a permissions
mistake here silently loses the on-disk mirror rather than taking the server down.

Audit directly from the files instead of `docker logs` once deployed — use `tail -F`
(capital F), not `-f`: rotation renames the current file out from under a plain `-f`,
which then stops following:

```bash
tail -F mcp-server/logs/telemetry.log | jq
tail -F mcp-server/logs/intent.log | jq
```

**Request URLs and tool error texts are never logged.** `httpx2` logs every upstream request at
INFO with its full URL, and the MCP SDK (`mcp.server.mcpserver.server`) logs a failed tool's
whole error text, which can quote the call. Either would put search text, author names, ORCIDs
or DOIs in `telemetry.log`. `configure_logging()` holds both at WARNING, whatever `LOG_LEVEL`
is, `DEBUG` included, along with `httpcore2`, `sse_starlette.sse` (response bodies at DEBUG) and
`mcp.server.streamable_http` (one `Terminating session` line per request, healthchecks
included). For a failed call, read `outcome`, `error_kind` and `status_code` on `mcp_request`. A new library that puts request data in its log messages
belongs on that list (`_QUIET_LOGGERS`): the formatter's allowlist covers fields, not the
message text.

**Query analysis never waits for the API.** On free-text searches, `mcp_request` records the
query's shape (`term_count`, `length_bucket`, ...) and which categories its words match
(`matched_category_slugs`, `unmatched_term_count`). The match uses whatever copy of
`/categories/` the server already holds, an expired one included, and refreshes it in the
background. When there is no copy yet, just after a restart, the two match fields are left
out: absent means "not checked", `[]` means "matched nothing". The `specificity_co_occurrence`
flag on `mcp_intent` uses the same match, so it can't fire until then either.

#### Intent lines are deleted after 90 days

Rotation is by size, so on its own it would keep intent text for years. The server
therefore deletes every line in `intent.log` and its rotated backups once its `ts` is 90
days old (`mcp-server/gregory_mcp/intent_retention.py`). It sweeps when it starts and then
every hour, so no cron job is needed and it works while nobody is searching. A line whose
`ts` can't be read is deleted too, because its age can never be known. The period is fixed
in code; there is no setting for it.

- A sweep that deletes something writes `mcp_intent_pruned lines=<n>` to the telemetry
  stream. If a file can't be processed, it is left whole, the others are still pruned, the
  warning `mcp_intent_prune_failed` is written, and the sweep is tried again an hour later.
- Deletion is permanent. Anything that should outlast 90 days has to be summarised first.
- It covers these files only. The copy in `docker logs` goes when the container is
  recreated, as deploying a new image does, or when Docker's log driver rotates it out. Backups
  or copies of `mcp-server/logs/` made outside the server are not touched.
- `telemetry.log` has no time limit, only the size rotation.

## Deployment

The image is `amaralbruno/gregory-mcp`, built and pushed by
[`.github/workflows/build-push.yaml`](../.github/workflows/build-push.yaml) alongside
`amaralbruno/gregory-ai`. Both build from the same matrix and deploy in the same step, so
the MCP server is never left proxying an API build it wasn't tested against — which matters
because django-filter silently ignores unknown query params, so a stale MCP server returns
wrong results rather than an error.

The gate is the `Tests` workflow: `pytest` (Django), `mcp-tests` (MCP), and `lint` all have
to pass before either image is built.

### One-time setup on the server

The deploy step **does not `git pull`** — it only pulls images and restarts containers. So
the `gregory-mcp` service definition has to reach `/home/gregory/gregory-ai` once, by hand,
before the first automated deploy will do anything:

```bash
cd /home/gregory/gregory-ai
git pull                                  # brings in the service's `image:` key
docker compose pull gregory-mcp
docker compose up -d gregory-mcp
docker compose ps gregory-mcp             # expect "healthy" within ~40s
```

The MCP server lives on its own dedicated host (`gregory-ai.<your-domain>` below), not as a
`location` under the API domain, so it needs a DNS record and a certificate of its own
before nginx can serve it — the old topology needed neither because it inherited the API
host's cert.

```bash
# point an A/AAAA record at the server first, then:
certbot certonly --webroot -d gregory-ai.<your-domain> \
  -w /var/www/_letsencrypt -n --agree-tos --force-renewal
```

Wait for DNS to propagate before running `certbot` — the HTTP-01 challenge fails against a
record that hasn't resolved yet.

Then bring the live nginx config in line with
[`nginx-example-configuration/nginx.conf`](../nginx-example-configuration/nginx.conf),
split across two files the way that example is commented:

- **`/etc/nginx/conf.d/mcp.conf`** — the `map $http_mcp_name $mcp_tool_bucket` block, both
  `limit_req_zone` directives, and the `mcp_combined` log format. These are `http`-context
  directives and can't live inside a `server` block; on Debian/Ubuntu `conf.d/` is included
  in the `http` context, so anything dropped there applies to every site.
- **`/etc/nginx/sites-enabled/gregory-ai.<your-domain>.conf`** — a dedicated `server` block
  on 443 with its own cert, its own `error_log`, `access_log … mcp_combined` at the
  **server** level (see [Auth](#auth) for what that means for reading the log), a
  `location /mcp` proxying to `127.0.0.1:8001`, a catch-all `location /` returning 404, and
  a companion port-80 server redirecting to HTTPS.

Two things that are easy to get wrong:

- **`location /mcp`, no trailing slash, and `proxy_pass http://127.0.0.1:8001;` with no
  path.** The app is mounted at `/mcp` and 307-redirects `/mcp/` → `/mcp`. A `location
  /mcp/` block leaves that redirect target unmatched, so it falls through to `location /`,
  reaches Django, and 404s. The prefix match catches both spellings and the pathless
  `proxy_pass` preserves the URI.
- **`http2` syntax depends on the nginx version.** Below 1.25.1 it is part of the listen
  line (`listen 443 ssl http2;`, which is what the example config and House both use); from
  1.25.1 it is a separate `http2 on;` directive and the old form warns. Using the wrong one
  fails the config test with `unknown directive "http2"`.

```bash
nginx -t && systemctl reload nginx
```

### Enabling editor access

Nothing above changes until you opt in, and deploying this code alone does not open
`/mcp/editor`. To turn it on:

1. Generate a service key and put the same value in `.env` for both containers (compose
   passes it to `gregory` and `gregory-mcp`; see `example.env`):

   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(48))"
   # GREGORY_MCP_SERVICE_KEY=<that value>
   ```

   Set `OAUTH_ISSUER` only if the API is not at `https://api.<DOMAIN_NAME>`;
   `MCP_EDITOR_HOST_PREFIX` only if the sites' MCP hosts are not `gregory-ai.<site domain>`.
   Keep `GREGORY_MCP_API_URL` on the internal URL (the default, `http://gregory:8000`):
   the container needs `/editor/` and `/o/introspect/`, which nginx hides from the public
   host.
2. In the nginx example config, add the three pieces that are new:
   - in `conf.d/mcp.conf`: the `mcp_editor_per_client` `limit_req_zone`;
   - in the API host's server block: `location ^~ /editor/` and
     `location = /o/introspect/` returning 404, and the two cleared
     `X-Gregory-Editor-*` request headers in `location /`;
   - in **every** site's `gregory-ai.<site domain>` server block: `location /mcp/editor`
     (own rate-limit zone, SSE settings like `/mcp`) and
     `location = /.well-known/oauth-protected-resource/mcp/editor`. Without the second, a
     client that gets a 401 cannot find where to sign in.

   No new DNS records or certificates are needed: the editor address is on the host each
   site already uses for `/mcp`.
3. `docker compose up -d gregory gregory-mcp`, then `nginx -t && systemctl reload nginx`.
4. Give people access on the Site admin page (the **MCP editors** inline) and have them
   connect as described under [Editing](#editing-signed-in-editors).

To turn it off again, unset `GREGORY_MCP_SERVICE_KEY` and recreate both containers: the
process then serves `/mcp` only, and Django refuses introspection and `/editor/`.

### Verifying

```bash
curl -s -o /dev/null --max-time 5 -H 'Accept: application/json' -w '%{http_code}\n' https://<host>/mcp
```

Expect **`406`**. A `404` means the location block isn't active; a `502` means nginx is up
but the container isn't reachable on `127.0.0.1:8001`; `000` usually means TLS isn't
serving that hostname yet.

> **Never probe `/mcp` with curl's default `Accept: */*`.** That returns `200` and then an
> open SSE stream — the command hangs until you kill it. It looks like a failure and is
> actually the server working. Same reason not to add `-L` to a `/mcp/` request: following
> the 307 lands on the streaming path. See `mcp-server/healthcheck.py` for the full matrix
> of what each method and `Accept` combination returns.

A status code only proves something is listening. This exercises the real protocol —
note the `_meta` envelope is **mandatory** under the stateless `2026-07-28` core, since
every request has to be self-describing; omit `protocolVersion` or `clientCapabilities` and
the server returns `-32602`:

```bash
curl -s --max-time 10 -X POST https://<host>/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2026-07-28' \
  -H 'Mcp-Method: tools/list' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":{
       "io.modelcontextprotocol/protocolVersion":"2026-07-28",
       "io.modelcontextprotocol/clientInfo":{"name":"curl","version":"1.0"},
       "io.modelcontextprotocol/clientCapabilities":{}}}}'
```

Expect a JSON-RPC result listing all the tools (twelve, plus two on a site with patents and two more on a site with medicines). This is the check that matters: it is a
POST, which is what real clients use, and it is what proves the routing above is right.

To confirm rate limiting is applied and returns `429` rather than nginx's default `503`,
send the same request ~16 times in a row with `-H 'Mcp-Name: list_subjects'` — the first
dozen should return `200` and the rest `429`.

Client config URL, **without the trailing slash**: `https://<host>/mcp`

With editor access enabled, check the editor address the same way. An unauthenticated
request must be refused with a pointer to the sign-in, never answered with data:

```bash
curl -s -i --max-time 5 -X POST https://<host>/mcp/editor \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{}'
# expect: HTTP 401 and
#   WWW-Authenticate: Bearer resource_metadata="https://<host>/.well-known/oauth-protected-resource/mcp/editor"

curl -s https://<host>/.well-known/oauth-protected-resource/mcp/editor
# expect JSON with "resource": "https://<host>/mcp/editor" and "authorization_servers"

curl -s -o /dev/null -w '%{http_code}\n' https://api.<your-domain>/editor/tenants/            # expect 404
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://api.<your-domain>/o/introspect/      # expect 404
curl -s https://api.<your-domain>/.well-known/oauth-authorization-server                       # expect JSON
```

A `404` on the first means the `location /mcp/editor` block (or the process's editor
configuration) is missing on that host. A `502` on one of the first two means the
`gregory-mcp` container is not reachable on `127.0.0.1:8001`; a `502` on one of the three
`api.<your-domain>` checks means the `gregory` container is not reachable on
`127.0.0.1:8000`. A `503` on a signed-in call means Django could not be asked to check the
token (the service key differs between the two containers, or `gregory` is down).

### After that

Every push to `main` that passes `Tests` rebuilds and redeploys both containers with no
manual step. The one exception is another change to a *service definition* in
`docker-compose.yaml` — those still need the checkout on the server updating first.

## Editor access (`/mcp/editor`)

Each site has a second address next to the anonymous one:

```
https://gregory-ai.<your-domain>/mcp/editor
```

It is served by the same process and port as `/mcp`. It is off until both
`GREGORY_MCP_SERVICE_KEY` and `GREGORY_OAUTH_ISSUER` are set; without them the process serves
`/mcp` only and nothing about the anonymous endpoint changes. Sign-in is OAuth 2.1 with the
authorization server in Django (see [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md)). The
token is bound to one site by its audience (the `resource` of that site's editor address), so a
token for site A is a `401` on site B's host.

### Authentication

The MCP server does not hold users or issue tokens. `auth.py` is a small ASGI layer in front of
the editor endpoint, picking the site from the request's `Host` (the SDK's own auth middleware
assumes one fixed resource URL, so it cannot serve one process for many hosts; it reuses the
SDK's `TokenVerifier`, `AccessToken` and protected-resource-metadata types).

- No token, or a token that is inactive, expired, for another site, or for another address:
  `401` with `WWW-Authenticate: Bearer resource_metadata="https://<host>/.well-known/oauth-protected-resource/mcp/editor"`.
  Never anonymous data on the editor address.
- `GET /.well-known/oauth-protected-resource/mcp/editor` (RFC 9728) is public, per host, and
  names the site's editor address as `resource`, Django's issuer as the authorization server,
  and the scopes `articles:read`, `articles:edit` and `sources:add`. A sign-in is only given the
  scopes its grant allows (see [Grants and scopes](#grants-and-scopes)).
- Tokens are checked by introspection (RFC 7662) against Django, using the service key. Results
  are cached for 60 seconds, never past the token's own expiry, keyed by a hash of the token.
  If Django cannot be reached the answer is `503` with `Retry-After`, not a sign-in loop.
- The user's token is never forwarded to Django on any other request. Reads and writes carry
  `Authorization: Bearer <service key>` plus `X-Gregory-Editor-User` and `X-Gregory-Editor-Site`
  taken from the verified token, and Django re-checks the grant on every request.
- Private sites (`api_public` off) get an editor address too; only the anonymous `/mcp` is
  refused for them.

### Grants and scopes

A grant (`SiteEditor`, managed from the **MCP editors** inline on the Site admin page) decides
what a sign-in may do on one site. Django clamps every token to the grant when it issues one, on
every refresh and on every introspection, so a stale token never keeps a scope the grant no
longer has.

| Scope | Given when |
|:---|:---|
| `articles:read` | Always |
| `articles:edit` | The grant has *Can edit* |
| `sources:add` | The grant has *Can edit* and *Can add sources*, and the sign-in asked for the scope |

*Can add sources* (`SiteEditor.can_manage_sources`) is a separate power from editing, and only a
superuser can tick it: the inline is superuser-only. Regular editors never get `sources:add`, and
the grant refuses the flag without *Can edit* (in the form, and with a database constraint).
Unticking it deletes the person's tokens for the site, as removing *Can edit* does. Ticking it
does not change existing sessions: a refresh never widens a token, so the person disconnects and
reconnects the connector to get the scope. The consent screen lists the scope and adds that sources
are live immediately and feed every site that covers the subject. Django reads the flag from the
live grant on every `/editor/` request (`EditorAuth.can_manage_sources`).

Django has the routes for it, `GET /editor/sources/`, `POST /editor/sources/preview/` and
`POST /editor/sources/` (see [Source routes](03-api-and-rss-feeds.md#source-routes)); each needs the
flag, reads included. The three source tools below call them. What they check before a source is saved:

- the admin's checks (a feed needs a link, a ClinicalTrials.gov source needs a search field, a
  PubMed search has no date clause and balanced brackets, and PubMed or ClinicalTrials.gov accepts
  the search);
- for RSS, the address: `http` or `https`, a host that resolves only to public addresses, at most
  3 redirects each checked the same way, a 10-second timeout and a 5 MB limit, and a body that
  parses as a feed with entries;
- duplicates: an active source of the same team, type and address or search is refused (409) and
  named; other teams' sources are never revealed.

A source added this way is live at once, recorded under the editor's name, and starts from the day
it is added (no backfill). Creating is limited to 30 a day and previewing to 30 an hour per editor
and site (`MCP_SOURCE_CREATES_PER_DAY`, `MCP_SOURCE_PREVIEWS_PER_HOUR`), apart from the edit limits.

### What each sign-in can do

| Sign-in | Tools |
|:---|:---|
| Public tier (no editor grant) | the twelve read tools, exactly as on `/mcp` |
| Editor, read-only grant | the twelve read tools plus `get_history` |
| Editor with the edit scope | all of those plus six write tools |
| Editor with the edit scope and `sources:add` | all of those plus three source tools |

On a site with patents every tier also gets `search_patents` and `get_patent`; that is decided
by the site, not the sign-in (see [Patents](#patents)). An editor's `search_patents` and
`get_patent` read Django's `/editor/patents/` routes, like the other reads, and `get_patent`
adds the site's editorial text to the record.

On a site with medicines every tier also gets `search_medicines`, `list_medicine_drugs` and `get_medicine`, and an editor
with the edit scope gets `set_medicine_link` as a seventh write tool (see [Medicines](#medicines)).
It is not one of the six: those are listed on every site, and this one only on a site with
medicines. An editor's `search_medicines`, `list_medicine_drugs` and `get_medicine` read Django's
`/editor/medicines/`, `/editor/medicines/drugs/` and `/editor/medicines/{id}/` routes, like the other reads.

`tools/list` is filtered to that set and a call to a tool outside it is answered as a tool that
does not exist. `GregoryClient` refuses a write without an edit session as a second lock (and a request to `/editor/sources/`, reads included, without the sources scope: `403 this sign-in cannot add sources`), and
writes are never retried (a timeout may or may not have been applied, and the tool says so).
Reads on this address go to Django's `/editor/` routes as the signed-in person, so editors see
their site's whole published scope, and the response cache is keyed by tier so an editor's
answer is never served to `/mcp`.

| Tool | Backing route | Notes |
|:---|:---|:---|
| `update_editorial` | `PATCH /editor/articles/{id}/editorial/`, or `/editor/patents/{id}/editorial/` | `takeaways` and/or `summary_plain_english` for this site. Empty string clears. An article or a patent. |
| `set_article_relevance` | `PUT /editor/articles/{id}/relevance/{subject_id}/` | `true`, `false` or `null` (not reviewed). Applies on every site covering the subject. |
| `set_trial_link` | Article: `POST` (`linked=true`) or `DELETE` (`linked=false`) `/editor/articles/{id}/trials/[{trial_id}/]`. Patent: `PUT` (`linked=true`) or `DELETE` (`linked=false`) `/editor/patents/{id}/trials/{trial_id}/` | Article: `linked=true` adds a link an editor vouches for (`confirmed: true` in the answer), idempotent: linking a pair that detection already found **confirms** it and returns it; `linked=false` deletes an editor link and hides an automatic one (which also clears `confirmed`). Patent: `linked=true` **creates a link an editor vouches for** (`source` `manual`, which detection never changes or removes; its sponsor, timing and basis are worked out when it is made and may be empty, and a patent filed before the trial is `timing` `before`), returns an existing link unchanged, or restores a hidden detected one as an editor's; `linked=false` deletes an editor's link and hides a detected one. Before this change a pair with no link was refused; it now creates the link. |
| `create_category` | `POST /editor/categories/` | Name, subjects (one team), terms and optional `category_exclude_terms`. Starts empty; the next pipeline run fills it. A taken slug names the existing category. |
| `update_category` | `PATCH /editor/categories/{category_id}/` | Only the fields sent. `category_terms` replaces; `add_terms`/`remove_terms` edit; `category_exclude_terms`/`add_exclude_terms`/`remove_exclude_terms` do the same for the veto list. Refused for a category shared with another site. |
| `set_category_assignment` | `PUT` (`assigned=true`) or `DELETE` (`assigned=false`) `/editor/articles/{id}/categories/{category_id}/`, or `/editor/patents/{id}/categories/{category_id}/` | `assigned=true` is a hand assignment, never removed by the pipeline, idempotent. `assigned=false` removes hand assignments only; a pipeline match is refused with the reason. |
| `set_medicine_link` | `PUT` (`linked=true`) or `DELETE` (`linked=false`) `/editor/categories/{category_id}/medicines/{medicine_id}/` | Only on a site with medicines (see [Medicines](#medicines)). Puts a medicine (EMA or FDA) in a category or takes it out; the change applies to the **whole category**, so it shows on every site that lists it. `linked=false` suppresses a link the matcher made (so it never comes back) and deletes a manual one; `linked=true` restores a suppressed link or adds a manual one. Repeating either changes nothing. The description asks the model to show the medicine and the category and get the user's confirmation first. |
| `list_sources` | `GET /editor/sources/` | Source managers only. The sources of the site's subjects, of every type, with their settings (for the four types that can be added), whether they are active and when they were last fetched. Filters `subject_id`, `source_type`, `active` (default: active only). |
| `preview_source` | `POST /editor/sources/preview/` | Source managers only. Takes the same arguments as `create_source` (without `name` and `description`), runs the same checks and saves nothing. Returns the counts and up to 5 sample titles, what the first run brings in, PubMed's reading of the search, and `refused` / `duplicate_of`. A source that would be refused is still a normal answer. |
| `create_source` | `POST /editor/sources/` | Source managers only. Adds an RSS feed of papers or trials (`rss_papers`, `rss_trials`), a PubMed search (`pubmed`) or a ClinicalTrials.gov search (`ctgov`) for one subject. Live at once, feeds every site that covers the subject, brings in content from today on. A duplicate is reported as "already exists" (`created: false`) rather than as an error. |
| `get_history` | `GET /editor/articles/{id}/history/`, or `/editor/patents/{id}/history/` | Newest first, `limit` 1 to 200. Includes hand category assignments. A patent has no relevance entries. |

The editor tools are grouped by what they do, not by the record they act on: the tools that can both
add and remove take a boolean for the direction (`linked`, `assigned`, required, with no default) instead
of being two tools, which keeps the editor list at 19 tools with the read tools (on a site that has patents, two more; see [Patents](#patents)). They were
`get_article_history`, `update_article_editorial`, `link_trial_to_article` / `unlink_trial_from_article` and
`assign_article_category` / `unassign_article_category`; the old names are gone, with no aliases (see
[the changelog entry](changelog/mcp-editor-tool-merge.md)).

`update_editorial`, `get_history`, `set_trial_link` and `set_category_assignment` identify their record by **exactly one** of `article_id`, `doi`, `patent_id` or
`publication_number` (none, or more than one, is `INVALID_PARAMS`). The record type follows from the identifier, so there is no `record_type` argument to get wrong. A `doi` or
`publication_number` is looked up among the site's own records (`/editor/articles/resolve/`, `/editor/patents/resolve/`), and a number that matches several is a readable error listing the ids. A
publication number is a single number in any common format (`EP4123456A1`, `EP 4123456 A1`); a list is refused. `set_article_relevance` takes only an article (`article_id` or `doi`), since patents
have no relevance. The category tools take a `category_id` from `list_categories`, and `set_medicine_link` a `medicine_id` from `search_medicines` or `get_medicine`. On a site whose patents switch is off, every patent route answers "not found", the same as for a missing record. The
parameters appear on every site (the tool schemas are fixed per process); only the editor instructions name patents, and only for a site that has them. No tool takes a site. Every write tool carries
`destructive_hint` except `create_category`, which only adds: the tools that take a direction can remove as
well as add, and a hint cannot say "only when the flag is false", so a client that confirms destructive
calls also asks before an assignment or a link. They carry `idempotent_hint` too (except
`create_category`: a second identical call is refused because the slug is taken), and ask the model to
show the proposed text and get confirmation first; the rate limit (60 per hour, 500 per day per
editor and site) and Django's history are the safeguards that do not depend on the client.
Failures raise `ToolError` with a message the model can act on; since mcp 2.1 any other
exception reaches it only as "Error executing tool <name>".

`tools/list` and `server/discover` on this address are cached for 5 minutes (private) instead
of 30, so a newly granted editor sees the edit tools soon after reconnecting.

#### The source tools

`list_sources`, `preview_source` and `create_source` are listed and callable only for a sign-in with
the `sources:add` scope (a grant with *Can add sources*); for everyone else they behave as tools that
do not exist, and the editor instructions do not mention them. Adding a source is live at once and
feeds every site that covers the subject, so `create_source`'s description and the instructions of a
source manager's session tell the model to run `preview_source` first, show the person the counts
and sample titles, and get their confirmation before calling it. `preview_source` is annotated
read-only and open-world (it reaches the feed, PubMed or ClinicalTrials.gov); `create_source` only
adds, like `create_category`. The tools take `ctgov_condition`, `ctgov_intervention` and `ctgov_term`,
which are sent as Django's `ctgov_search_*` fields. No tool takes a site, a team or `ignore_ssl`.

The two source POSTs reach out to a feed, PubMed or ClinicalTrials.gov from Django, so the client
gives them their own timeout, `GREGORY_SOURCE_REQUEST_TIMEOUT` (default 75 seconds), instead of
`GREGORY_REQUEST_TIMEOUT` (15). A create that timed out in the client but was saved by Django is
reported as "may have been added; check `list_sources`", and a second try for it is answered as
"this source already exists" (the 409), not as an error. A limit (429) says how long to wait and that
nothing was added; an unreachable PubMed or ClinicalTrials.gov (503) says to try again later.

### Logs

`mcp_request` lines gain `tier` and, for signed-in callers, `user_id`. Each write adds an
`mcp_edit` line with the tool, `record_type` (`article` or `patent` for the tools that edit one, `category` for `create_category` and `update_category`, `medicine` for `set_medicine_link`, `source` for `preview_source` and `create_source`), `article_id`, `patent_id`, `medicine_id` or `source_id`, category id, field names and
outcome, never values (those live in Django's history). The two-way tools also log an `action`
(`link`, `unlink`, `assign` or `unassign`; `set_medicine_link` uses `link` and `unlink`), since one tool name now covers both directions. Tokens, authorization headers and the service key are never logged.

---

## Risks

**Unauthenticated endpoint.** No data-leak risk, but anyone who learns the URL can drive
query load against Django. Per-tool `limit_req` in nginx is the mitigation, not optional.

**The service key.** `GREGORY_MCP_SERVICE_KEY` lets the holder call `/editor/` as any editor
by naming one in a header, so treat it like a database password: only in `.env`, never in the
repo or a log, and rotate it by changing both containers together. Django also checks the
named person's grant on every request, so the key alone cannot reach a site the named person
has no grant on, and nginx hides `/editor/` and `/o/introspect/` from the public internet.

**Bulk export stays out.** `all_results=true` on `/articles/` is a known failure mode
(~98s, very large responses — see [csv-export.md](csv-export.md)). No tool here exposes it.

---

## Development

```bash
cd mcp-server
pip install -e ".[dev]"
# GREGORY_SITE_ID is required locally: a local client's Host (127.0.0.1) resolves to no
# tenant, and an unresolved host is refused — see Tenant resolution above.
GREGORY_API_URL=http://localhost:8000 GREGORY_SITE_ID=3 python -m gregory_mcp   # run locally
pytest                                                         # unit + schema-contract tests
```

`tests/test_schema_contract.py` checks the contract in both directions against
`django/schema.yml` (see [Stage 1](03-api-and-rss-feeds.md#openapi-schema)) — regenerate
that file (`python manage.py spectacular --file schema.yml --fail-on-warn`) before running
the suite after changing a filter this server depends on:
- every filter a tool passes must be a real, declared parameter (catches a renamed or
  removed filter);
- every parameter a tool *doesn't* expose must be explicitly reviewed in
  `KNOWN_UNEXPOSED_PARAMS` (catches a new filter landing on the Django side that nobody
  added to the matching tool — this is how `search_authors`'s team/subject scope went
  missing the first time).
