# Merging two Gregory instances

`import_instance` brings a second Gregory's database into this one, so that both sites run on one server. This page is the procedure, and the rules the command follows.

The command reads the other instance's tables from a separate schema of this database, named `import_src` below. It never connects to another server.

## What happens to each record

| Record | Rule |
|:--|:--|
| Site, organisation, team, subjects, sources, categories, lists, users | Always new. If a site domain, username or user email is already here, the import stops. |
| Trials | Matched on NCT, EUCTR, EudraCT or CTIS number. Otherwise copied, keeping the trial's id unless it is taken here. |
| Articles | Matched on DOI, then PubMed id, then title. The same title with a different DOI is a different article. |
| Authors | Matched on ORCID, then OpenAlex id, but never when both have an ORCID and they differ. Authors with no article are left out. |
| Institutions, MeSH terms, publication types, sponsors | Matched on their own identifier or name. |
| Subscribers | Matched on email, ignoring case. |
| Record of what was already emailed | Copied, so nobody is sent the same trial or article twice. |

**A record that is already here is never changed.** When both instances hold the same trial, this one's row stays as it is and gains the other's subjects, teams and sources.

**Opting out wins.** Someone who opted out of everything on the other instance, but is active here, is imported with their old subscriptions turned off. Someone who opted out of everything here stays opted out.

**Left behind:** edit history, the admin log, records of failed and delivered emails, labs and medicines. Labs are rebuilt by the pipeline, and medicines come from the same regulators on every instance. Keep the other instance's dump as the archive.

**Not readable here:** encrypted values, such as a Postmark token or an ORCID secret, use the other instance's key. They are left empty and listed in the report. Enter them again in the admin.

## When it stops

The import is one transaction. Any problem stops it, and nothing is saved. Among the reasons:

- a table holds rows and the command has no rule for it
- a row points at something that was not imported
- a trial or article matches two different records here
- a lab was created by hand on the other instance
- the other database is behind on migrations, or its columns differ

To add a rule for a table, edit `RULES` in `gregory/utils/instance_import.py`.

## Procedure

Rehearse on copies of both databases first. The copies hold subscribers' names and emails, so treat them as you would the live ones.

1. **Back up this instance**, and check that the backup restores.

2. **Stop the scheduled jobs on both instances**, so that no email goes out and nothing is added while you work.

3. **Dump the other instance.** On its server:

   ```bash
   docker exec db sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > other.dump
   ```

4. **Restore it into a scratch database on this server.** The original is not touched again.

   ```bash
   docker exec db sh -c 'createdb -U "$POSTGRES_USER" other_copy'
   ```

   ```bash
   docker exec -i db sh -c 'pg_restore -U "$POSTGRES_USER" --no-owner --no-privileges -d other_copy' < other.dump
   ```

5. **Bring the copy up to this version.**

   ```bash
   docker exec -e POSTGRES_DB=other_copy gregory python manage.py migrate
   ```

6. **Move its tables into this database as `import_src`.** Only the tables and their rows are needed, not the indexes or constraints.

   ```bash
   docker exec db sh -c 'psql -U "$POSTGRES_USER" -d other_copy -c "ALTER SCHEMA public RENAME TO import_src"'
   ```

   ```bash
   docker exec db bash -c 'set -o pipefail; pg_dump -U "$POSTGRES_USER" -Fc -n import_src --section=pre-data --section=data --no-owner --no-privileges other_copy | pg_restore -U "$POSTGRES_USER" --exit-on-error --no-owner -d "$POSTGRES_DB"'
   ```

7. **Dry run.** It does the whole import and rolls it back, so it finds every clash. Read the report.

   ```bash
   docker exec gregory python manage.py import_instance --schema import_src
   ```

8. **Import.** Nothing else can write to these tables while it runs.

   ```bash
   docker exec gregory python manage.py import_instance --schema import_src --commit
   ```

9. **Check the result**, then enter the encrypted values again and restart the MCP server, which caches the list of sites.

10. **Delete the copies.** They hold personal data.

    ```bash
    docker exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "DROP SCHEMA import_src CASCADE" && dropdb -U "$POSTGRES_USER" other_copy'
    ```

## Afterwards

`import_log.id_map` holds the old and new id of every imported row. It has no personal data. Use it to redirect old addresses:

```sql
SELECT old_id, new_id FROM import_log.id_map
WHERE table_name = 'trials' AND old_id <> new_id;
```

Django does not manage this table. A second import refuses to run while it has rows: rename it first.

The site id changes too. Anything that calls the API with the old `?site_id=` must be updated, because that number can belong to another site here.
