# Organisations, teams, and sites

> Audience: operators configuring a multi-tenant GregoryAI instance.

GregoryAI supports a multi-tenant structure where content belongs to an **Organisation** or **Team**, and email sending and credentials are set per **Site** or **Organisation**. This document explains how to configure each layer and how the system resolves which settings to use when sending emails.

---

## Concepts

| Entity | Description |
|---|---|
| **Organisation** | Top-level grouping (provided by `django-organizations`). Owns teams, credentials, and sites. |
| **Team** | Belongs to one Organisation. Owns subjects and sources. |
| **Site** | A Django `sites` framework entry (`domain` + `name`). Used as the base URL for email sender addresses. |
| **CustomSetting** | Per-site settings: site title, email footer, admin email, sender email prefix, whether the site publishes author profile pages, `scope_subjects` (what the site owns for anonymous API/RSS visibility) and `api_public` (whether that scope is visible to anonymous API callers), `rss_enabled` (whether the site serves [RSS feeds](03-api-and-rss-feeds.md#rss-feeds) at `/feed/sites/{site_id}/...`, scoped to `scope_subjects` regardless of `api_public`), the [sitemap](03-api-and-rss-feeds.md#sitemaps) switches (master switch, curated subjects, articles-relevant-only, include trials, trial recruitment statuses), the export/about metadata (description, contact email, data licence, citation) shown on the "About this file" sheet of `export_trials_xlsx` and `export_patents_xlsx` workbooks (each with its own default citation), and `mcp_enabled`/`mcp_description` (whether this site offers a research assistant and how it's described to the model — see [docs/02.1-database-tables-and-fields.md](02.1-database-tables-and-fields.md#customsetting-sitesettings-app)). The Site admin page also carries `SiteMcpPrompt` and `SiteMcpDocument` inlines for that site's authored prompts and reference documents. |
| **OrganizationCredentials** | An organisation's credentials for Postmark, ORCID, EPO Open Patent Services and NCBI. Its Postmark values are used when the site has none of its own. |
| **OrganisationSite** | Links an Organisation to one or more Sites. A Site belongs to exactly one Organisation (database constraint `unique_site_organization`). One of an Organisation's Sites can be marked as `is_default`. |

---

## API visibility for organisation-keyed surfaces

**Article/trial/RSS content visibility does not use this section at all** — it is subject-scoped via `CustomSetting.scope_subjects` + `api_public` on the site(s) an organisation owns; see [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md#visibility-rules-summary). `OrganizationApiSettings.make_api_public` was replaced for that purpose, deliberately, by the site-scoped API visibility project.

The flag survives for one organisation-keyed surface that the site project kept organisation-scoped on purpose, because it answers an organisation-shaped question rather than a content-shaped one:

- Every `?team_id=`/`?organization=` scope validation in the API (`gregory.visibility.visible_org_ids()`). (The `/organizations/` listing used to be governed by the flag too; that endpoint has since been removed.)

Editorial content (`takeaways`, `summary_plain_english`) no longer reads this flag. It is opt-in with `?include=editorial` and follows the caller's site instead; see [Editorial content](#editorial-content-includeeditorial) below.

- When `make_api_public = True`, anonymous callers can validate `?team_id=`/`?organization=` against the organisation.
- When `make_api_public = False` (the default), only callers granted access — an API key or a member account — get through those checks for that organisation.

### Granting access to a private organisation, for these org-keyed surfaces

**Via API key** — create an `APIAccessScheme` in the admin under **API > API Access Schemes**:

| Field | Value |
|:------|:------|
| Client name | Descriptive label for the consumer |
| Organisation | The private organisation |
| Site | The site this key reads content from (governs article/trial/RSS scope — independent of `make_api_public`) |
| Begin / end date | Validity window |
| IP addresses | Optional comma-separated allowlist, matched exactly against the address nginx saw (`X-Real-IP`, else the socket address; `X-Forwarded-For` is ignored). Requires Django to be proxied through nginx or another proxy that sets `X-Real-IP` — see [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md#option-1--api-key-bound-to-a-site) |

The consumer sends the generated key in every request:

```http
Authorization: <raw_api_key>
```

**Via user account** — add the user to the organisation as an `OrganizationUser`. After logging in, the org-keyed checks above pass for that organisation, and content visibility separately follows every site that organisation owns.

In both cases the caller can append `?include_public=true` to a request to also receive the scopes of every `api_public` site.

See [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md#accessing-private-organisation-data) for the full visibility rules table.

---

## Admin visibility

The Django admin (`/admin/`) uses a different visibility rule than the public API and RSS feeds. The API and feeds are [subject-scoped](03-api-and-rss-feeds.md#visibility-rules-summary): a caller sees a row when one of its subjects sits in a site's `scope_subjects`. The admin is deliberately **not** — it scopes content through **source → team → organisation** instead.

This is a design choice, not an inconsistency to fix:

- A `Sources` row is attached at ingestion, before anyone has looked at the content. `subjects` and `teams` are assigned by a curator afterwards. Scoping the admin on subjects would hide exactly the not-yet-curated rows a curator needs to see in order to curate them.
- Publication (which sites, and anonymous callers, can read) and editorial access (which staff member can edit a row) are independent policies. Changing one must never silently change the other.

| Caller | Sees |
|:-------|:-----|
| Staff user | Content whose source's team belongs to one of their organisations, optionally narrowed to a site that organisation owns |
| Staff user, "Not in any site's scope" filter | Their own organisation's content that is in no site's `scope_subjects` yet — the curation queue |
| Superuser | Everything, including content with no source at all |

Content with no `Sources` row at all cannot be attributed to any organisation, so it is visible only to superusers. A source is attached at ingestion, so a row without one never came through the normal pipeline — it was created by hand in the admin, or by an importer that failed before linking a source.

Two different counts get quoted about this population, so to be exact about which is which:

| Measured | Articles | Trials |
|:---|---:|---:|
| No `Sources` row at all (development database, pre-prune) | 375 | 0 |
| …of those, also carrying a team, so they *lose* admin visibility under this rule | 370 | 0 |
| **Remaining in production**, after the September 2026 prunes removed 364 of them | **6** | **0** |

Production is the number that matters operationally: six articles move from "visible to their team's organisation" to "superuser only". There is no cross-organisation case — **zero** articles or trials have sources pointing at a different organisation than their curated teams, so nothing is being taken from one organisation and given to another.

### Editing: your team only

A staff user **sees** their organisations' content, as above, but **edits** only what belongs to one of their teams (the teams they are a member of, under **Team memberships** on their user page). `gregory/team_scope.py` defines what belongs to a team:

| Rows | Belong to a team when |
|:-----|:----------------------|
| Articles, trials, patents | One of their sources is the team's, or they are tagged with the team (**Teams** field) |
| Sources, subjects, categories, prediction run logs | Their **team** is the team |
| Site takeaways and summaries, trial links (article–trial), trial organisation content | Their article or trial belongs to the team. They are edited from the article or trial page (an article's trial links: **Add a trial link** and the delete box on the *Referenced Trials* list); their standalone pages are superuser-only for writes |
| Patent–trial links | Their patent **or** their trial belongs to the team. They are added and removed from the trial page (**Add a patent link**, the *Linked patents* list) or the patent page (**Add a trial link**, the *Linked trials* list); the standalone list only suppresses and restores |
| Teams | Never: a team's settings and members are superuser-only, because membership is what grants editing |

In practice:

- Another team's row opens read-only, inlines included, and saving it is refused. Deleting follows the same rule.
- Bulk actions run only on the selected rows the user may edit. Any others are left alone, with a warning. Exports and other view-only actions still cover the whole selection.
- In a list with editable columns (categories' modality), other teams' rows are shown but locked.
- Pickers offer only the user's own teams' rows: **teams**, **subjects** and **sources** on content, categories, the team of a category, source or subject, and the target of **Reassign to another team**.
- **Add a trial link** on an article offers every trial the user's organisations can see (broader than the MCP tool, which stays inside the site's subjects). The picker searches the trial's title, acronym, database id and identifiers (paste an NCT or EudraCT number), not the long text fields the trials list searches.
- **Add a patent link** on a trial and **Add a trial link** on a patent offer every patent or trial the user's organisations can see. The patent picker searches the title, summary, representative publication, family id and every publication number; the trial picker is the one described above. A forged id outside the user's organisation is refused when the form is saved.
- A staff user on no active team can see their organisation but edit or add nothing. `setup_roles --check` lists such accounts.
- **Add by DOI** on a DOI that's already in the database attaches the user's source, team and subject to that article, which makes it their team's too. It needs the *add articles* permission, which the Editor role doesn't have.
- Newsletters (lists, subscribers, announcements) are outside this rule: they stay organisation-scoped and outside the Editor role.

Superusers edit everything.

### Shared fields are superuser-only

An article or trial can belong to several teams and organisations at once, so its own record (title, abstract, DOI, authors, dates, links, registry fields) is shared: a change by one team changes it for all. On a saved article or trial, staff can change only **teams**, **subjects** and **sources**, plus the inlines that hold their own layer (categories, subject relevance, site takeaways and summaries, trial organisation content). Everything else on the page is read-only for them, and the **Refresh from CrossRef** button, which rewrites the record, is superuser-only. So is deleting an article, trial or patent: it removes the record for every team that has it. Patents already worked this way: their importer-managed fields are read-only for everyone. Adding a new article or trial by hand is unaffected.

### List filters

The Articles and Trials admin changelists each carry two filters built on this rule:

- **Site** — narrows the (already organisation-scoped) list to one site the caller's organisation owns, via `OrganizationSite`. It can only narrow: `get_queryset()` applies the organisation scoping first, and the filter's own choices never include another organisation's sites.
- **Not in any site's scope (curation queue)** — the same "not yet curated" set that's invisible to the API, but scoped to the caller's own organisation rather than shown globally, which would otherwise leak every organisation's uncurated content to every staff member. Superusers see the true global queue.

`/organizations/`- and `/teams/`-style admin pages are already organisation-keyed directly and carry neither filter.

### Sources, teams and subjects

On an article, trial or patent page, a staff user can only pick their own teams' **sources**, **teams** and **subjects**. The fields check this when the form is saved, so a hand-edited form can't link another team's rows either. This matters because publishing is subject-scoped: adding another organisation's subject would put the content on that organisation's site.

Links the content already has to other teams' rows are hidden from staff and kept when they save. On articles and trials, where **teams** and **subjects** are required, those links count towards them, so staff don't have to add one of their own just to save. Superusers see and can change every link.

On articles and trials, **sources** is a list of checkboxes grouped by team and subject. A line at the top names the linked sources, and the groups that hold one start open. Staff see only their own teams' groups, so other teams' links are neither listed nor counted there. Patents keep the two-pane chooser.

### Permissions for actions and custom pages

Organisation scoping decides *which rows* a staff user sees. Django model permissions decide *what they may do* with them. Every bulk action in the admin declares the permission it needs: `change` for actions that edit, `delete` for actions that delete or merge, `add` for duplicating, and `view` for exports. A user with view-only access to a model is not offered the action, and a hand-made POST naming it does nothing. A test fails if someone adds an action without a permission.

The custom admin pages follow the same rule:

| Page | Needs |
|:-----|:------|
| Articles → Review status (batch marking) and its per-row buttons | `add` and `change` on *article subject relevance*. The page lists the organisation's subjects, but marking needs a subject of one of the user's teams (the buttons are hidden otherwise), and only articles carrying that subject are marked. Relevance belongs to the subject, so here the article itself need not be the team's, unlike on the article page |
| Sources → Overview (activate, deactivate, reassign) | `change` on *sources*; acts only on the user's teams' sources, and reassigns only to one of their teams |
| Teams → Reassign | Superuser only (team settings are); another organisation's team is a 404 |
| Prediction run logs → ML coverage | `view` on *prediction run log*; lists only the user's organisations' teams and subjects. The counts and recent runs on the run log list are the user's organisations' only |
| Announcements → Send, Send test | `change` on *announcement*. Without it the send buttons are hidden. Preview needs `view` |
| Sponsor merge candidates → Merge | `change` and `delete` on *sponsor*: a merge deletes a sponsor and repoints its trials in every organisation. Dismiss needs `change` on the candidate |
| Sponsors → Propose the 2 selected sponsors as a merge pair | `add` on *sponsor merge candidate*. Nothing is merged until someone with the Merge permissions merges the pair (see [sponsor-merging.md](sponsor-merging.md)) |

The OAuth pages (applications, access, refresh and ID tokens, grants) are superuser-only, whatever model permissions a staff account holds, like the MCP editor grants.

### Category assignments

The **Category assignments** inline on an article, trial or patent page is scoped by the category's team, not by the content. A staff user sees and can assign only their own teams' categories. The category field enforces this when the form is saved, not just in the autocomplete list, so a hand-edited form can't attach another team's category.

The same article, trial or patent can belong to more than one team, so it can also carry other teams' categories. Those rows are hidden from staff, and saving the page leaves them as they are. Superusers see and can assign every category.

### Subject relevance

The **Subject relevance** inline on an article page works the same way, keyed by subject. A staff user sees and marks only their own teams' subjects that have `auto_predict` on, on articles their team may edit. Opening the page of an article they may edit creates the missing rows for those subjects only; opening one read-only creates nothing. A new row can only name one of their subjects. An existing row's subject is fixed: the form shows it but ignores any change to it. Other teams' rows on a shared article are hidden and left as they are. Superusers see and can mark every subject.

### History pages

The history list and the old-version pages of articles, trials, patents, sources, trial organisation content and site takeaways and summaries follow the same scoping: a staff user gets a 403 for a row outside their organisations, even when the history table still holds it. **Revert** (saving an old version from its history page) is superuser-only. A revert rewrites every field of a row that other organisations may share, and simple-history would otherwise save it with view permission alone.

### Categories and authors

On a category's page, the **team** and **subjects** pickers offer only the user's own teams and their subjects, and a hand-edited form naming another team's is rejected. An author is shared, but their articles aren't: the **Author's articles** list on an author's page shows staff only the articles their organisations can see.

---

## The Editor role

The admin code above decides *which rows* a staff user sees and which of those they may edit (their team's). Django model permissions decide *what they may do* with them. The **Editor** group holds the permissions for an organisation's editor. It is defined in code, in `gregory/roles.py`, and synced by a command, so the code is the record of what an editor can do. Don't change the group in the Groups admin: the next sync removes anything that isn't in the code.

| Editors can | Models |
|:------------|:-------|
| View and change, but not add or delete | Articles, trials, patents (shared between organisations). Medicine–subject links (the medicines approved for a subject's condition; they only suppress or restore one, from the *Medicine subject links* page) |
| View, add and change | Per-site takeaways and summaries (articles, patents), trial organisation content, subject relevance |
| View, add, change and delete | Category assignments (articles, trials, patents), article–trial links (added by hand, or removed from the article page; an automatic link is hidden instead of deleted), patent–trial links (the same, from the trial or the patent page), medicine–category links, categories |
| View only | Sources, subjects, teams, prediction run logs. Authors, sponsors, entities, publication types, MeSH terms, EMA medicines and their events (shared reference data). The read-only rows inside the article, trial and patent pages (MeSH headings, trial countries and sites, patent publications and applicants) |

Editors get nothing from user accounts and groups, organisations, sites, API keys, OAuth and MCP grants, or newsletters. Anyone who can edit user accounts can make themselves a superuser. Several newsletter pages are not organisation-scoped yet and show subscribers' personal data.

`gregory/tests/test_roles.py` keeps the role honest: no forbidden apps, no add or delete on shared content, and every model the role can write to must be listed with the scoping that keeps an editor inside their organisation.

### Setting up an editor

1. Sync the group. The House deploy (`.github/workflows/build-push.yaml`) does this after every deploy, once the new container is healthy, so a change to `gregory/roles.py` takes effect on its own. On any other instance, or to sync by hand:

   ```bash
   docker exec gregory python manage.py setup_roles
   ```

2. In **Users**, tick *Staff status*, add the person to the **Editor** group, and add them to their team under **Team memberships**. Joining a team also adds them to the team's organisation. The team is what they can edit: an editor on no team can only look.
3. Don't give editors permissions directly on their account. Those bypass the role and never change when the role does.

Every sync sets the group to exactly the role, so anything added to the "Editor" group by hand is removed, on House at the next deploy. Change `gregory/roles.py` instead. Before the first sync on an instance, run `setup_roles --check` to see what would change.

`setup_roles --check` writes nothing. It exits non-zero if the group has drifted from the code. It also lists active non-superuser staff accounts that are on no team, that hold permissions directly on the account, or that aren't in the Editor group.

---

## Setting Up Sites

Sites are managed at **Sites > Sites** in the Django admin (`/admin/sites/site/`).

Each Site has:
- **Domain name** — used in email sender addresses (e.g. `gregory@example.com`)
- **Display name** — human-readable label
- **Custom Settings** — editable inline when creating or editing a Site:
  - **Title** — name of the site used in emails
  - **Email footer** — footer text for newsletters
  - **Admin email** — recipient for admin digest emails
  - **Sender email prefix** — local part of the `From` address (default: `gregory`)
    - Example: prefix `ms-research` on domain `example.com` → `ms-research@example.com`

### The default site (`SITE_ID`)

`SITE_ID` in `.env` names the default site, used when nothing else says which
site is meant. A subscription request that names no valid list redirects to the
site it came from, judged by its `Origin`, `Referer` or host, and falls back to
the default site. A request whose lists belong to several sites is checked against
the default site.

Set it to the site's id, shown in the address of its page under **Sites**
(`/admin/sites/site/3/change/` is site 3). It defaults to 1. It must be an
existing site, or every request fails, so change `.env` before deleting the
default site. Restart the app after changing it. It is separate from
`GREGORY_MCP_SITE_ID`, which pins the MCP server to one tenant.

---

## Linking Sites to Organisations

An Organisation can have one or more Sites. To configure this:

1. Go to **Organisations > Organisations** in the admin.
2. Open an Organisation.
3. In the **Sites** inline section, add one or more Sites.
4. Tick **Is default** on the Site that should be used as the fallback for lists without an explicit site.

Only one Site per Organisation can be marked as default (enforced by a database constraint). A Site can belong to only one Organisation: adding a Site that another Organisation already owns is rejected with a validation error.

---

## Author profile page links

Some sites publish an author profile page for each author at `/authors/<orcid>/`. Tick **Has author pages** in the Site's Custom Setting (under **Website URLs**) to have GregoryAI link author names there instead of `orcid.org`:

- **Weekly digest and admin summary emails** — each author's name links to `https://{site.domain}/authors/{ORCID}/`.
- **Author RSS feed** (`/feed/sites/<site_id>/author/<orcid>/`) — the feed's `<link>` element points at the same URL.

When the flag is off (the default), all of the above link to `https://orcid.org/{ORCID}` instead. The base URL is derived from the Site's `domain`, so no separate URL field is needed.

---

## Clinical trial page links

Some sites publish a page for each clinical trial at `/trials/<trial_id>/`. Tick **Sitemap include trials** in the Site's Custom Setting (under **Sitemap**) to have GregoryAI link trials there instead of the trial registry:

- **Trial alert and weekly digest emails** — each trial links to `https://{site.domain}/trials/{trial_id}/`, with UTM parameters.
- **RSS feeds** — trial items link to the same page.

When the flag is off (the default), all of the above link to the trial registry's page. The admin summary email always links to the registry. The flag applies even when **Generate sitemap** is off.

---

## Site Resolution Order

Emails are sent per **List** (`subscriptions.Lists`), not per Team. Every list has a site, and it must be one that belongs to the organisation of the list's team. The admin requires it.

Code that creates a list without naming a site gets the organisation's default site (`is_default=True`), or its first site. If the organisation has no site, the list is refused: an organisation needs a site before it can have lists. There is no fallback to `SITE_ID`.

A site cannot be removed from an organisation, or moved to another one, while that organisation has lists using it. Move the lists to another of its sites first. Deleting a whole organisation still works and takes its lists with it.

For the same reason, a team cannot move to an organisation that does not own the sites its lists use. This applies to inactive teams too.

`Lists.site` determines footer branding, links, and unsubscribe URLs for that list's emails, independently of which team the list belongs to. Teams do not carry a site of their own — `Team.site` was removed as part of the site-scoped API visibility project, since production data showed it unmaintained (every team on one organisation pointed at a decommissioned site or nothing).

---

## Deleting an organisation

Moving a team to another organisation takes along everything that hangs off the team: subjects, sources, categories, email lists and their subscriptions, predictions. What points at the organisation itself stays behind, and goes when the organisation is deleted.

The admin shows both, so you can check before deleting.

**The list** (`/admin/organizations/organization/`) has a column per type of object:

| Column | Shows |
|:-------|:------|
| Teams | All its teams. Inactive ones are included: deleting a team in the admin only deactivates it, but deleting its organisation removes it for good, with everything in it |
| Lists | Email lists of all its teams |
| Users, Announcements, Sites, API keys, Credentials | Objects that belong to the organisation itself |
| Other | Any other type that points at the organisation, with its name and count |

An organisation with 0 in every column is empty and can be deleted.

**The organisation's page** has a collapsed *What belongs to this organisation* section at the end. It says whether anything stands in the way of a delete, and lists every type of object with its count and a link to the filtered list where there is one. It separates what the organisation owns itself from what it owns through its teams. A delete would have one of these effects:

- **Announcements** make Django refuse the delete until they are moved or removed.
- **Suppression events**, and history rows written with one of the organisation's API keys, stay but lose their link to it. The section names them under the table.
- **Everything else listed** is deleted with the organisation. History rows are always kept.

The API settings row that every organisation is created with is listed but not counted as a leftover. Staff see these counts only for the organisations they belong to; superusers see them all.

A team that has email lists cannot be moved at present: the team waits for the new organisation to own the site its lists use, and the site cannot leave while those lists use it (see [Site Resolution Order](#site-resolution-order)).

After moving the last team out, these can remain:

- **Announcements.** They block the delete. An unsent one can be given to another organisation from its page. On a sent one the organisation is read-only, so the only way out in the admin is to delete the announcement, which also deletes its send record.
- **API keys.** A key keeps its organisation even if its site has moved to another one, so deleting the old organisation stops the key working. Create a new key for the client first.
- **Credentials** (Postmark, ORCID, EPO, NCBI). Copy what the new organisation needs: the values are gone after the delete.
- **Site links.** Only the link is deleted, not the site.
- **Members and invitations.** Saving the team in the admin adds the team's members to its new organisation. People who were in the old organisation but not in the team must be added by hand.
- **Old article takeaways.** Takeaways and plain-English summaries as they were kept before they became per site (`ArticleOrgContent`). They were copied to the sites, and nothing writes to them any more.

The relations are read from the models (`gregory/services/organization_footprint.py`), so a new model that points at an organisation or a team is counted without changing the page.

---

## Setting Up Postmark Credentials

Postmark credentials (API token and API URL) can be set on a site or on an organisation. Teams have no credentials of their own: `TeamCredentials` was removed in v24.

### Site credentials

1. Go to **Sites > Sites** in the admin.
2. Open a Site.
3. Under **Postmark Integration**, enter the **Postmark API token**. Leave the **Postmark API URL** blank for Postmark's standard address.

### Organisation credentials

1. Go to **Organisations > Organisations** in the admin.
2. Open an Organisation. The **Credentials** inline only appears once the Organisation has been saved.
3. In the **Credentials** inline, enter the **Postmark API token**.

One Postmark server belongs to one record. A token that another site or organisation already has is refused: a site that shares its organisation's server leaves its own token blank.

### Webhook login

Saving a token creates a webhook password, and the page then shows the **Webhook URL**, **Webhook username** and **Webhook password** to enter in that Postmark server's webhook settings. The username is `site-<site id>` or `org-<organisation id>`. The host in the URL is the site's `api_domain`, or that of the organisation's default site; if neither is set, the page says so. **Generate a new password** replaces the password, after which Postmark needs the new one. Anyone who can see the token on that page can see this login.

---

## Credentials Resolution Order

When sending an email, GregoryAI takes the list's site (see [Site Resolution Order](#site-resolution-order)) and looks for Postmark credentials:

1. **Site credentials** — `postmark_api_token` and `postmark_api_url` on the site's `CustomSetting`.
2. **Organisation credentials** — the same fields on the `OrganizationCredentials` of the organisation that owns the site.

**There is no other fallback.** With no token at either level, nothing is sent, so that one tenant never sends through another's account:

| Email | What happens |
|---|---|
| Weekly digest, admin summary, trial alert | The list is skipped and an error is logged |
| Author outreach | The command stops with an error |
| Announcements and their test sends | Refused with a message |

The Lists page in the admin has an **Email setup** column, and warns on a list that has an email type switched on but no credentials.

ORCID credentials have no fallback. They are read only from `OrganizationCredentials`, and need both the client ID and the client secret.

---

## Example Configuration

**Scenario:** Two teams under the same organisation, whose lists send from different domains.

| | Team A (ms-research) | Team B (cancer-research) |
|---|---|---|
| Site | `ms.example.com` | `cancer.example.com` |
| Sender prefix | `news` | `updates` |
| Sender address | `news@ms.example.com` | `updates@cancer.example.com` |
| Credentials | Uses the organisation's token | The site has its own token |

Steps:
1. Create two Sites: `ms.example.com` and `cancer.example.com`.
2. Add a CustomSetting inline to each site with the appropriate prefix and footer.
3. Link both Sites to the Organisation.
4. Set the site on each list: `ms.example.com` for Team A's lists and `cancer.example.com` for Team B's.
5. Enter Postmark credentials for `cancer.example.com` on its Site page.
6. Enter Postmark credentials on the Organisation page (used by `ms.example.com`, which has none of its own).

---

## MCP editor access

Named editors, from our own team and from client organisations, can read more than an anonymous visitor and edit article content through the MCP server's editor address. See [07-mcp-server.md](07-mcp-server.md) for the connector side; this section covers who may do what, and where it is managed.

### One address per site

Each site with `mcp_enabled` has its own editor address, `https://gregory-ai.<site domain>/mcp/editor` (the prefix is `MCP_EDITOR_HOST_PREFIX`). It is shown on the Site admin page, so it can be sent to a new editor. An editor adds one connector per site; each connector signs in on its own and gets permissions for that site only. There is no site switcher and no address that covers several sites. A token for one site is refused on another site's address.

### Granting access

On the Site admin page, the **MCP editors** inline lists the site's grants. Only superusers see or change it.

| Field | Meaning |
|:------|:--------|
| User | The person. Editors sign in with their Django username and password; a client editor without an account needs one created first |
| Can edit | Ticked: the edit tools. Unticked: the editor read scope without the edit tools. Saving it unticked ends the person's existing sessions on this site |
| Can add sources | Superuser-only power on top of *Can edit* (it needs it): gives the person's tokens the `sources:add` scope, for adding RSS feeds and PubMed or ClinicalTrials.gov searches. Saving it unticked ends the person's existing sessions on this site. Ticking it does not change existing sessions: the person signs in again to get the scope. Nothing uses the scope yet |
| Granted by, Created | Filled in on save |
| Revoke | Tick and save to end the grant. The person's tokens for this site are deleted in the same transaction, so access ends at once, not when the token expires |

A client editor can only be granted a site owned by an organisation they belong to. A superuser (our own team) can be granted any site. Superuser status alone never gives edit access: every editor appears in the list. Grants are revoked, not deleted, so the list stays the record of who had access.

### Tiers

Which tier a sign-in gets is decided when the token is issued:

| Signed-in person | Site has `api_public` data | Site has no public data |
|:-----------------|:---------------------------|:------------------------|
| Active grant | Editor tier | Editor tier |
| No grant | Public tier: the same read access as the anonymous `/mcp` address, no edit tools | Refused on the consent screen; no token is issued |

The consent screen for a person without a grant says they have read access to public data only and names the site's `admin_email` as the contact for editor access. Revoking a grant turns that person's next sign-in on the site into the public tier. A refresh keeps the tier the token was issued with, so a newly granted editor signs in again to get the edit tools.

### What an editor can do

Once connected to a site's editor address, an editor reads that site's published scope (`scope_subjects`, on a private site too) and can change, for that site only, the editorial text of an article, the relevance of an article for a subject in the site's scope, and the links between an article and a trial. Each edit is attributed to the person in the history that Django keeps. The routes behind it are in [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md#editor-routes-editor). Relevance is shared: it describes the article and the subject, not the site, so an edit on one site is visible on every other site that lists the subject.

### Maintenance

Clients register themselves, so two commands keep the tables small. Run them from cron, daily or weekly:

```cron
# Delete expired and revoked OAuth tokens
15 3 * * * docker exec gregory python manage.py cleartokens
# Delete self-registered OAuth clients unused for 90 days
25 3 * * 0 docker exec gregory python manage.py prune_oauth_clients
```

`prune_oauth_clients` never touches clients created by hand in the admin; `--dry-run` reports what it would delete and `--days` changes the 90.

### Settings

| Variable | Default | Meaning |
|:---------|:--------|:--------|
| `GREGORY_MCP_SERVICE_KEY` | empty | Shared secret between this API and the MCP server. Unset means introspection refuses every request. Generate with `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `OAUTH_ISSUER` | `https://api.<DOMAIN_NAME>` | The authorization server's issuer URL, with scheme and no path. It is pinned rather than derived from the request: the MCP server reaches Django over plain HTTP inside the compose network, where a derived issuer would differ from the one browsers see |
| `MCP_EDITOR_HOST_PREFIX` | `gregory-ai` | The host prefix of editor addresses |
| `OAUTH_LOGIN_MAX_FAILURES` | `10` | Failed sign-ins per 15 minutes, per client address and per username, before the login page refuses |
| `OAUTH_DCR_MAX_PER_HOUR` | `30` | Dynamic registrations per client address per hour |
| `MCP_EDITOR_WRITES_PER_HOUR`, `MCP_EDITOR_WRITES_PER_DAY` | `60`, `500` | Edits allowed per editor and site per window. Tune from production logs |
| `MCP_SOURCE_CREATES_PER_DAY`, `MCP_SOURCE_PREVIEWS_PER_HOUR` | `30`, `30` | Sources a source manager may add per day, and previews per hour, per editor and site. Separate from the edit limits above |

## Editorial content (`?include=editorial`)

Editorial content is the `takeaways` and `summary_plain_english` of a record. Article content is stored per site in `ArticleSiteContent`, so two sites of one organisation can carry different text for the same article. (It used to be per organisation in `ArticleOrgContent`, which is now read-only and is dropped in a later release; a data migration copied every row to each site its organisation owns.) Trial content is still per organisation in `TrialOrgContent`. Article and trial responses include it only when the caller sends `?include=editorial`, nested under `editorial`. Whose content comes back is decided by who the caller is, never by `?team_id=` or any other parameter:

| Caller | Articles: site(s) whose content is returned | Trials: organisation(s) |
|:-------|:--------------------------------------------|:------------------------|
| Valid API key | The key's site (none if it has no site, or one owned by another organisation) | The key's organisation |
| Logged-in user | Every site owned by an organisation the user belongs to | Every organisation the user belongs to |
| Anonymous | The `api_public` site resolved from `?site_id=`, `Origin`, `Referer`, the single public site, or the API address called | The organisation that owns that site |
| Anonymous, no `api_public` site | None (`editorial: []`) | None |

The same rule decides where `POST /articles/edit/` writes (the key's site) and which text a newsletter carries (the site its List is sent for, or the organisation's default site when that site isn't one the organisation owns). `get_takeaways` and `import_articles_from_api` write a copy to every site of the organisation.

Because the anonymous case goes through `OrganizationSite`, a site must belong to exactly one organisation (database constraint `unique_site_organization`). See [03-api-and-rss-feeds.md](03-api-and-rss-feeds.md#editorial-content) for the response shape and the `has_takeaways` filter.
