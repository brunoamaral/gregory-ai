# The per-organisation article takeaways are dropped

**Context**: Article takeaways and plain-English summaries became [per site](article-editorial-per-site.md) in migration `gregory/0105`. The old table, `ArticleOrgContent`, was kept read-only. Migration `gregory/0146` drops it and its history table. `ArticleSiteContent` and `TrialOrgContent` are not touched, and no API response changes.

---

## Before deploying

Migrations run when the container starts, so a migration that stops keeps the site down. Run this read-only query on each server first:

```bash
docker exec -i db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT old.organization_id, count(*)
FROM gregory_articleorgcontent old
WHERE (COALESCE(old.takeaways, '') <> '' OR COALESCE(old.summary_plain_english, '') <> '')
  AND NOT EXISTS (
    SELECT 1 FROM gregory_articlesitecontent new
    JOIN gregory_organizationsite os ON os.site_id = new.site_id
    WHERE os.organization_id = old.organization_id AND new.article_id = old.article_id)
  AND NOT EXISTS (
    SELECT 1 FROM gregory_historicalarticlesitecontent gone
    JOIN gregory_organizationsite os ON os.site_id = gone.site_id
    WHERE os.organization_id = old.organization_id AND gone.article_id = old.article_id
      AND gone.history_type = '-')
GROUP BY old.organization_id;
SQL
```

No rows means it is safe to deploy. A row means that organisation has article text that is on no site, usually because it owned no site when `0105` ran. Either give it a site and copy the text there, or, if the text is not wanted, delete those rows from `gregory_articleorgcontent`. The migration makes the same check and drops nothing if it fails.

Also check that `/code/backups` is mounted from the host, as it is in `docker-compose.yaml`. Otherwise the export below is lost with the container:

```bash
docker inspect gregory --format '{{range .Mounts}}{{println .Source .Destination}}{{end}}'
```

## The export

The migration writes both tables to `/code/backups` before dropping them:

- `gregory_articleorgcontent-<time>.csv.gz`: the last per-organisation text.
- `gregory_historicalarticleorgcontent-<time>.csv.gz`: every recorded edit to it. `0105` did not copy the history, so after the drop this file is the only record of takeaway edits made before the text became per site.

A table with no rows gets no file. If a file cannot be written, the migration stops and nothing is dropped. The history file holds user ids, so keep it private.

Reversing the migration recreates both tables empty.
