# Sources and articles

> Audience: operators and developers configuring GregoryAI sources and working with the article model.

Some core concepts before we start. GregoryAI uses the term **Article** to refer to both science papers published in journals and news articles from other sources.

A **Source** is any website from which GregoryAI can extract articles.

A **Subject** is a group of Sources and their respective articles.

A **Category** is a group of articles whose title matches at least one keyword in a term list for that category. Categories can include articles across subjects.

---

## Sources

Add and edit sources in the Django admin at `/admin/gregory/sources/`. The form asks four
things in order: what kind of source it is, which team and subject its content goes to,
the settings that kind needs, and a name and notes. Only the chosen kind's settings are
shown, and the form refuses to save a source that couldn't work: a feed without a URL,
a search with no query, or a subject from another team.

The kind is one *Source type* choice. Each stores a `source_for`/`method` pair (see
`gregory/source_types.py`):

| Source type | `source_for` / `method` | How content arrives |
|:------------|:------------------------|:--------------------|
| RSS feed of science papers | `science paper` / `rss` | `feedreader_articles` reads the feed on every pipeline run |
| RSS feed of clinical trials | `trials` / `rss` | `feedreader_trials` reads the feed |
| ClinicalTrials.gov search | `trials` / `ctgov_api` | `feedreader_trials_ctgov` runs the search |
| EU CTIS search | `trials` / `ctis_api` | `feedreader_trials_ctis` runs the search |
| PubMed search | `science paper` / `pubmed_api` | `feedreader_articles_pubmed` runs the search on every pipeline run; see [pubmed-sources.md](pubmed-sources.md) |
| EPO patent search | `patents` / `epo_ops` | `feedreader_patents_ops` runs the search on every pipeline run; see [patents.md](patents.md) |
| Science papers, clinical trials or news articles sent by an external scraper | `…` / `scrape` | Never fetched. Content arrives through `POST /articles/post/` with this source's ID |
| Science papers, clinical trials or news articles added by hand or through the API | `…` / `manual` | Never fetched. Added in the admin or through `POST /articles/post/` |

Any other pair is never fetched by anything. Existing sources with such a pair keep it
when edited, and the source list shows them in red as "never fetched", until someone picks
a real type.

Every source needs a name, a team and a subject: sites only show content that has a
subject. The *Notes* field (`description`) is for people and is never read by an importer.

The *Keyword filter* is meant for broad RSS paper feeds that cover many topics, such as
bioRxiv, medRxiv or PNAS: only entries whose title or summary mentions one of the keywords
are kept. Separate keywords with commas and quote phrases: `"multiple sclerosis", alzheimer`.
A keyword matches anywhere in the text, even inside a longer word. End a keyword with `*` to
match only words that start with it: `oligodendro*` finds "oligodendrocyte" and
"oligodendroglia" but not "preoligodendrocyte". Only a trailing `*` is special; a `*` anywhere
else is matched literally, and a lone `*` matches nothing.

### Created and last-changed dates

The change form of a source, subject, category, lab, sponsor or team starts with a *Record dates*
box: **Created** and **Last changed**, both read-only. *Last changed* moves on every save, whether
made by a person or by the pipeline; bookkeeping the importers write with a queryset update, such
as a source's last successful fetch, does not move it. Records that existed before dates were
tracked have an estimated created date, marked "(estimated)" and taken from the record's earliest
recorded activity, such as the first article linked to a source. A date that could not be found
reads "Not recorded".

Sources, subjects, categories and labs also show a **Last change** line from their history: when,
who (a named user, an MCP editor, an API key, or "System (pipeline or import)") and through which
route, with a link to the History page for users who may open it. The sources list has a sortable
*Created* column and a *created* date filter in the sidebar.

### Sources added over MCP

A person whose editor grant has *Can add sources* (a superuser sets it, see
[Grants and scopes](07-mcp-server.md#grants-and-scopes)) can also add sources through the
editor API, without the admin: an RSS feed of papers or trials, a PubMed search or a
ClinicalTrials.gov search, for a subject of their site. CTIS, EPO, scrape and manual sources,
editing, pausing and `ignore_ssl` stay in the admin. The checks, the preview and the limits are
in [Source routes](03-api-and-rss-feeds.md#source-routes).

Such a source is active at once and recorded under the person's name in the source history. It
**starts from the day it is added**: a PubMed or ClinicalTrials.gov source is created with
`last_successful_fetch_at` set, so its first pipeline run looks back 2 days, not 30 days or the
whole registry; an RSS source reads the feed's current entries. A source added in the admin
has no anchor and keeps its first-run backfill. A source added either way feeds every site that
covers its subject.

### ClinicalTrials.gov sources (`method="ctgov_api"`)

Three fields build the search: *Condition or disease* (`ctgov_search_condition`, the
API's `query.cond`), *Intervention or treatment* (`ctgov_search_intervention`,
`query.intr`) and *Other search terms* (`ctgov_search_term`, `query.term`). ClinicalTrials.gov
returns trials that match every field you fill in. At least one is required: with none,
the search would return the whole registry, so the importer skips such a source. Run via
`python manage.py feedreader_trials_ctgov` (also part of the `pipeline` command).

### CTIS public API sources (`method="ctis_api"`)

Fetches the full CTIS (EU Clinical Trials Information System) result set via the
undocumented public search API — see [docs/ctis-public-api-schema.md](ctis-public-api-schema.md)
for the full request/response contract. Unlike the CTIS RSS feed (`method="rss"`,
still active and never retired — it's the EMA-advertised channel and the fallback if
the undocumented API access is ever withdrawn), the API returns every matching trial,
not just the 15 most recently updated.

Configuration: `source_for="trials"`, `link` left empty (search criteria drive the
fetch, not a URL), and `ctis_search_criteria` set to the verbatim `searchCriteria`
dict POSTed to the API, e.g. `{"medicalCondition": "Multiple Sclerosis"}`. Supported
keys: `medicalCondition`, `sponsor`, `number`, `containAll`, `status`. Run via
`python manage.py feedreader_trials_ctis` (also wired into the `pipeline` command).

---

## Articles

| Field | Notes |
|:------|:------|
| `article_id` | Primary key |
| `title` | Article title |
| `summary` | Abstract for science papers; full body for news articles |
| `link` | Source URL |
| `published_date` | From the source feed (or CrossRef) |
| `relevant` | Manual relevance flag set in the admin |
| `ml_prediction_gnb` | Gaussian Naive Bayes prediction |
| `ml_prediction_lr` | Logistic Regression prediction |
| `ml_prediction_lsvc` | Linear SVC prediction |
| `discovery_date` | When GregoryAI first saw the article |
| `noun_phrases` | Noun chunks extracted by spaCy |
| `sent_to_admin` | Whether included in the admin digest |
| `sent_to_subscribers` | Whether included in the weekly digest |
| `source` | Foreign key → Sources |
| `doi` | Digital Object Identifier, used for de-duplication and CrossRef enrichment |
| `kind` | One of: `science paper`, `news`, `trial` |

### Refreshing metadata from CrossRef in the admin

Articles with a `doi` show a **Refresh from CrossRef** button on their admin
change page (articles without a DOI show an inert message instead). It fetches
current CrossRef metadata — plus Unpaywall's `access`/`pdf_link` — and renders a
field-by-field diff against what the article currently holds, alongside any
authors CrossRef lists that aren't attached yet (and any attached authors
CrossRef no longer lists, as opt-in, never pre-ticked, removals). Nothing is
written until you tick the rows you want and submit; only those rows are
applied. A CrossRef value of `None` never blanks a populated field, and a
year-only or year+month `issued` date is flagged with a precision warning
rather than silently applied as a padded 1 January date. Scalar changes are
recorded in the article's History tab; author additions/removals are recorded
as a change-reason note (family names only, to fit the 100-character column)
plus a full detail entry in the admin's own log.

This uses the same `SciencePaper.refresh()` CrossRef/Unpaywall client as the
`update_articles_info` pipeline command — see
[gregory/services/crossref_refresh.py](../django/gregory/services/crossref_refresh.py).

### How importers match authors

Every importer that creates authors (the feed reader, DOI import, `get_authors` and the
PubMed record writer) uses the same rules:

1. **With an ORCID**, the author is found by ORCID only. A no-ORCID row is never given an
   ORCID, and a name that differs from the stored one never matches on its own.
2. **Without an ORCID**, an exact given-name plus family-name match wins. If there is none,
   the author is matched on `Authors.name_key`, a normalised `given|family` key that ignores
   accents, case, dots, hyphens and apostrophes ("Belgin Koçer", "Belgin Kocer" and
   "Belgin KOÇER", or "J Helen Cross" and "J. Helen Cross", are one author). Letters of any
   script are kept. Initials alone do not match ("J Cross" is not "Jane Cross"), and a
   name whose key is empty is never matched on it.
3. **One match** is used. **Several exact matches** are handled as before: the feed reader
   takes the one with an ORCID, else the first; DOI import and `get_authors` skip the author
   with a warning. **Several rows on the key** is not a match: a new row is created, as before
   the key existed, so the author is never dropped from the article (the duplicate shows up
   among the author merge candidates once OpenAlex links it). **No match** creates a new row.

The key is set by `Authors.save()` (and backfilled by migration `0138_authors_name_key`).
The normaliser is `gregory/utils/author_names.py`; the shared lookup is
`find_authors_by_name` in `gregory/utils/authors.py`.

### Author positions and institutions (OpenAlex)

`fetch_openalex_authorships` asks [OpenAlex](https://openalex.org) for each article that
has a DOI and linked authors, and stores where each author stands in the paper's author
list (`first`, `middle` or `last`), whether they are the corresponding author, and the
institutions and printed affiliation OpenAlex lists for them. The rows are
`ArticleAuthorship` records (see [02.1-database-tables-and-fields.md](02.1-database-tables-and-fields.md#articleauthorship)),
kept beside the existing article-author link, which doesn't change. Authors are never
created from OpenAlex: each OpenAlex author is matched to one of the article's own
authors, by ORCID first and then by family name plus initial. A link with no match is
normal.

- It runs in the `pipeline` command after `refresh_pubmed_records`, 2,000 articles at most
  per run (`--limit`), newest first. DOIs go 100 to a request.
- A DOI OpenAlex doesn't know yet is retried after 2 days, then 4, 8, 16 and every 30
  (`--all` ignores that wait). `--refresh` re-fetches articles already done, oldest first;
  `--article-id` fetches one; `--dry-run` only counts what is due.
- A budget or rate-limit answer from OpenAlex stops the run and marks nothing; run it
  again later.
- `OPENALEX_API_KEY` is optional. Without it OpenAlex shares one small daily budget with
  everyone on the same IP address; the volume here (a few requests a day once caught up)
  fits it. The command never sends an email address to OpenAlex.
- The authorships, institutions and OpenAlex IDs are used in the admin only: no API endpoint,
  feed or MCP tool exposes them. The one thing derived from them that is public is an
  author's country (below). The printed affiliation text can contain email addresses, so it
  is never shown outside the admin.

On an install that has none of this yet: `manage.py fetch_openalex_authorships --limit 60000`.
It stops by itself if the daily budget runs out; run it again the next day.

#### Author countries from OpenAlex

An author with no country gets one worked out from these authorships, and `country_source`
is set to `openalex` (see the `country` and `country_source` rows in
[02.1-database-tables-and-fields.md](02.1-database-tables-and-fields.md)). The rule:

1. Take the author's papers, newest `published_date` first (undated last, then the highest
   article ID).
2. For each paper, list the countries of the author's institutions in the order OpenAlex
   gives them, each once. Codes `django_countries` doesn't know (such as `XK`) are dropped.
3. Skip papers left with no country, and keep the three newest of the rest.
4. Count each country once per paper. The most frequent wins; a tie goes to the first tied
   country met reading the papers newest first.

One paper is enough, however old. When the rule finds nothing, an `openalex` country stays
as it is.

It never changes a country set by hand, taken from ORCID, or of unknown origin. It only
fills an empty country or refreshes one it set itself. Clearing a country in the admin
returns the author to this rule at once. It runs after every `fetch_openalex_authorships`
run for the authors that run touched, and after every author merge for the survivor. It
makes no OpenAlex requests and, because it writes in bulk, adds no author history rows.
A change to an institution's country at OpenAlex reaches only the authors on the articles that run fetched; the rest follow at the next `recompute_author_countries`.

`recompute_author_countries` applies the rule to every author with at least one authorship
(`--author-id N` for one, `--dry-run` to count without writing). It reports how many
countries it filled and updated, and a second run changes nothing:

```bash
docker exec gregory python manage.py recompute_author_countries --dry-run
docker exec gregory python manage.py recompute_author_countries
```

### Author labs

`rebuild_labs` groups authors into labs from those authorships. A person who is last
author of 3 or more papers (of 2 to 30 authors) heads a lab; someone who shares 2 or more
of those papers with a head is a member of it, and someone who shares exactly one is a
collaborator, listed apart. Author rows that share an OpenAlex author ID count as one
person, in the grouping and in a lab's member counts. Someone a superuser placed by hand
as a member or collaborator, or pinned to no lab, never heads a computed lab. Recent papers weigh more, so the lab someone publishes with now wins over an older
one. The result is stored in the `Lab` and `LabMembership` tables (see
[02.1-database-tables-and-fields.md](02.1-database-tables-and-fields.md#lab)); nothing in
the API, feeds or MCP server exposes it.

- It runs in the `pipeline` command right after `fetch_openalex_authorships`, and writes
  nothing when the data hasn't changed. It never touches a manual membership, and never
  renames, re-heads, re-homes or deletes a manual lab.
- `--dry-run` prints what it would change. It refuses to delete more than half of the
  existing labs, which usually means the authorship table is empty or half loaded; `--force`
  overrides that.
- Run it by hand with `manage.py rebuild_labs --dry-run`, then `manage.py rebuild_labs`.

`rebuild_lab_topics` then links each lab to the subjects and categories its head and members
publish in, at 3 or more papers, and stores the paper, relevant and recent counts in
`LabSubject` and `LabCategory`. It only reads articles and their relevance.

- It runs in the `pipeline` command right after `refresh_article_relevance`, because it depends
  on memberships, category assignments and relevance. It writes nothing when nothing changed.
- It never changes a link a superuser added or hid, apart from keeping its counts current.
- `--dry-run` prints what it would change. It refuses to delete more than half of either
  table's computed links; `--force` overrides that.

---

## Endpoints by subject and category

Use these formats to filter the article list. The `<subject>` and `<category>` slug is the lowercase name with spaces replaced by dashes.

### RSS feeds

```text
https://example.com/feed/articles/subject/<subject>/
https://example.com/feed/articles/category/<category>/
```

### API endpoints

```text
https://example.com/articles/?subject_id=<id>
https://example.com/articles/?category_slug=<category>
```

For the full list of filtering parameters, see [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md).
