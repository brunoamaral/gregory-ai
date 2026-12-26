# Merging two Gregory instances

`import_instance` brings a second Gregory's database into this one, so that both sites run on one server. This page is the procedure, and the rules the command follows.

The command reads the other instance's tables from a separate schema of this database, named `import_src` below. It never connects to another server.

## What happens to each record

| Record | Rule |
|:--|:--|
| Site, organisation, team, subjects, sources, categories, lists, users | Always new. If a site domain, username or user email is already here, the import stops. |
| Trials | Matched on NCT, EUCTR, EudraCT or CTIS number. Otherwise copied, keeping the trial's id unless it is taken here. |
| Articles | Matched on DOI, then PubMed id, then title. The same title with a different DOI or PubMed id is a different article. The report lists every match made on title alone, so you can check it. |
| Authors | Matched on ORCID, then OpenAlex id, but never when both have an ORCID and they differ. Authors with no article are left out. |
| Institutions, MeSH terms, publication types, sponsors | Matched on their own identifier or name. |
| Subscribers | Matched on email, ignoring case. |
| Record of what was already emailed | Copied, so nobody is sent the same trial or article twice. |

**A record that is already here is never changed.** When both instances hold the same trial, this one's row stays as it is and gains the other's subjects, teams and sources. The other instance's own values for that record are not carried over: a trial's text, for example, or a subscriber's name. An article that already has authors here keeps only those, and so does a trial with its countries.

**Superusers are imported without that right.** Being one on the other instance is no reason to see this one's subscribers. The report says how many there were.

**Opting out wins.** Someone who opted out of everything on the other instance, but is active here, is imported with their old subscriptions turned off. Someone who opted out of everything here stays opted out. Suppression events come along with the site and organisation they came from, and lifting one cannot turn back on someone who opted out here.

**Left behind:** edit history, the admin log, records of failed and delivered emails, labs and medicines. Labs are rebuilt by the pipeline, and medicines come from the same regulators on every instance. Keep the other instance's dump as the archive.

**Not readable here:** encrypted values, such as a Postmark token or an ORCID secret, use the other instance's key. They are left empty and listed in the report. Enter them again in the admin.

**Trials with no NCT, EUCTR, EudraCT or CTIS number** cannot be matched. If both instances have one, it ends up here twice. `merge_trials` joins them.

## When it stops

The import is one transaction. Any problem stops it, and nothing is saved. Among the reasons:

- a table holds rows and the command has no rule for it
- a row points at something that was not imported
- a trial or article matches two different records here
- a lab, or a person or topic in a lab, was edited by hand on the other instance
- both instances have the same site domain, username or user email
- the other database is behind on migrations, or its columns differ

Fix the cause in `import_src`, never in the other instance, and run it again. For a user both have, change the username and email of the one in `import_src.auth_user`. For a leftover `example.com` site, delete the row from `import_src.django_site`.

To add a rule for a table, edit `RULES` in `gregory/utils/instance_import.py`.

## Procedure

Rehearse on copies of both databases first. The copies hold subscribers' names and emails, so treat them as you would the live ones.

The other instance must run a recent version of Gregory. If it does not, update it on its own server first.

1. **Back up this instance**, and check that the backup restores.

2. **Stop the scheduled jobs on both instances, then the other instance's web container.** The jobs would send email or add records while you work. The web container would accept an unsubscribe that the dump no longer includes.

3. **Dump the other instance.** On its server:

   ```bash
   (umask 077 && docker exec db sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > other.dump)
   ```

   The file holds emails, password hashes and sessions, so only your user may read it.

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
   docker exec db bash -c 'set -o pipefail; pg_dump -U "$POSTGRES_USER" -Fc -n import_src --section=pre-data --section=data --no-owner --no-privileges other_copy | pg_restore -U "$POSTGRES_USER" --single-transaction --no-owner -d "$POSTGRES_DB"'
   ```

7. **Dry run.** It does the whole import and rolls it back, so it finds every clash. Read the report.

   ```bash
   docker exec gregory python manage.py import_instance --schema import_src
   ```

8. **Import.** Nothing else can write to these tables while it runs.

   ```bash
   docker exec gregory python manage.py import_instance --schema import_src --commit
   ```

9. **Enter the encrypted values again**, and restart the MCP server, which caches the list of sites. Until the imported site has its own Postmark token, its email goes out through this instance's Postmark account. That can also happen without a warning in the report: if the other instance kept its token only in `.env`, add it to the site's settings here.

10. **Keep old unsubscribe links working.** Emails already sent carry the old list and site ids. The report prints the nginx lines that translate them. Put them in the `server` block of the imported site's API address and nowhere else, because the same numbers mean other lists on this instance's address.

    Someone who subscribed to both keeps the token they have here, so their old links need one more line each. This writes them:

    ```sql
    SELECT format('rewrite ^/subscriptions/unsubscribe/%s/(.*)$ /subscriptions/unsubscribe/%s/$1;',
                  s.unsubscribe_token, t.unsubscribe_token)
    FROM import_log.id_map m
    JOIN import_src.subscribers s ON s.subscriber_id = m.old_id
    JOIN subscribers t ON t.subscriber_id = m.new_id
    WHERE m.table_name = 'subscribers' AND m.outcome = 'matched';
    ```

    Put these before the others: they have no `last`, so the list and site lines still apply. Test one old link of each kind.

11. **Point the other site's address here**: DNS, nginx, the certificate, `EXTRA_ALLOWED_HOSTS` and `CORS_ALLOWED_ORIGINS`. Point its Postmark webhook here too, with the username and password shown on the imported site or organisation page. The ids in the username change, and the password is new, because it is saved again with the token. Until then, bounces and opt-outs are lost.

12. **Read the first emails before they go out.** Run `send_weekly_summary --dry-run`, and check who would get what. Then turn this instance's jobs back on. **Never restart the other instance's jobs**, or its subscribers get everything twice.

13. **Delete the copies.** They hold personal data.

    ```bash
    docker exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "DROP SCHEMA import_src CASCADE" && dropdb -U "$POSTGRES_USER" other_copy'
    ```

    `other.dump` is on both servers. Keep one as the archive, encrypted and with a date to delete it, and delete the others. Backups made while `import_src` existed hold a copy too.

## Afterwards

`import_log.id_map` holds the old and new id of every imported row. It has no personal data. Use it to redirect old addresses:

```sql
SELECT old_id, new_id FROM import_log.id_map
WHERE table_name = 'trials' AND old_id <> new_id;
```

Django does not manage this table. A second import refuses to run while it has rows: rename it first.

List ids can change as well: update any subscribe form that posts one. So can subject and category ids, which MCP prompts and documents may quote.

Files are not in the database. Copy trained models (`models/<team>/<subject>/`) and uploaded media by hand if the other instance has any.

The site id changes too. Anything that calls the API with the old `?site_id=` must be updated, because that number can belong to another site here.
