# Adding a tenant

`add_tenant` creates the records a new site needs on an existing Gregory: an organisation, a team, a site and the site's settings. [Organisations, teams, and sites](06-organisations-teams-and-sites.md) explains what each one is.

**Everything starts closed.** The API is private, RSS and the research assistant are off, and there are no subjects, sources or email lists.

## Procedure

1. **Preview it.** Nothing is saved without `--commit`.

   ```bash
   docker exec gregory python manage.py add_tenant --domain example.org --name "Example" --admin-email someone@example.org
   ```

2. **Run it again with `--commit`.** It ends with what is left to do, and links to the admin pages.

3. **Set up the server:** DNS, certificates and nginx for `api.example.org`, and `gregory-ai.example.org` if the tenant will use the research assistant. Add the API address to `EXTRA_ALLOWED_HOSTS` in `.env`, then run `docker compose up -d gregory`. This makes every site on the server unavailable for about a minute.

4. **In the admin,** enter the Postmark token and any ORCID keys, then add people, subjects, sources and email lists. The command takes no secrets, so none end up in the shell history.

5. **Go live.** Put the subjects in the site's scope and switch on the public API in the site's settings.

The scheduled jobs cover every site, so they need no change.

## Options

| Option | Meaning |
|:--|:--|
| `--domain` | The tenant's own domain, without `https://` or `api.` |
| `--name` | Name of the organisation |
| `--admin-email` | Contact address saved in the site's settings |
| `--title` | Name of the site, also used in its emails. Two sites cannot share one. Default: the same as `--name` |
| `--team` | Team name. Default: the same as `--name` |
| `--api-domain` | Address of the API. Default: `api.<domain>` |
| `--existing-organization` | Add the site to the organisation called `--name`, which must already exist. Give the new site its own `--title` |
| `--commit` | Keep the result |

## Running it again

A record that already exists is left exactly as it is, and only missing ones are created. It is all one transaction, so if anything is refused, nothing is saved.

It stops when:

- the organisation name is already in use, unless you pass `--existing-organization`. Joining it by accident would show the tenant's data to that organisation's people
- the site already belongs to a different organisation
- another site already uses the same API address
- the team exists but is inactive
