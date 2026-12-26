# Adding a tenant

`add_tenant` creates the records a new site needs on an existing Gregory: an organisation, a team, a site and the site's settings. [Organisations, teams, and sites](06-organisations-teams-and-sites.md) explains what each one is.

**Everything starts closed.** The API is private, RSS and the research assistant are off, and there are no subjects, sources or email lists.

## Procedure

1. **Preview it.** Nothing is saved without `--commit`.

   ```bash
   docker exec gregory python manage.py add_tenant --domain example.org --name "Example" --admin-email someone@example.org
   ```

2. **Run it again with `--commit`.** It ends with what is left to do, and links to the admin pages.

3. **Set up the server:** DNS, certificates and nginx for `api.example.org`, and `gregory-ai.example.org` if the tenant will use the research assistant. In `.env`, add the API address to `EXTRA_ALLOWED_HOSTS`. If the tenant's website reads the API from the browser, also add it to `CORS_ALLOWED_ORIGINS`, with its scheme (`https://example.org`): a bare domain stops the whole app from starting. Then run `docker compose up -d gregory`. This makes every site on the server unavailable for about a minute.

4. **In the admin,** enter the Postmark token and any ORCID keys, then add people, subjects, sources and email lists. The command takes no secrets, so none end up in the shell history.

   The token goes on the site, or on the organisation if its sites share one Postmark server. Without it, the site uses the organisation's token; with neither, its emails are not sent.

5. **Point the tenant's Postmark webhook at this server.** Enter the **Webhook URL**, **Webhook username** and **Webhook password** shown on the site or organisation page in the Postmark server's webhook settings, as described in [Install](01-install.md). Without it, bounces and opt-outs are lost.

6. **For the research assistant,** give the site its starting prompts, using the site number `add_tenant` printed:

   ```bash
   docker exec gregory python manage.py seed_mcp_prompts --site <id>
   ```

7. **Go live.** First check that every site already public has its *API domain* filled in. With two or more public sites, a caller that doesn't say which one it wants is told apart by the address it used, and gets an error if that matches none. Then put the subjects in the new site's scope and switch on the public API in its settings.

The scheduled jobs cover every site, so they need no change.

## Options

| Option | Meaning |
|:--|:--|
| `--domain` | The tenant's own domain, without `https://`, `www.` or `api.` |
| `--name` | Name of the organisation |
| `--admin-email` | Contact address saved in the site's settings |
| `--title` | Name of the site, also used in its emails. Two sites cannot share one. Default: the same as `--name` |
| `--team` | Team name. Default: the same as `--name`. An organisation that already has a team gets no new one unless you pass this |
| `--api-domain` | Address of the API. Default: `api.<domain>` |
| `--existing-organization` | Add the site to the organisation called `--name`, which must already exist. Give the new site its own `--title` |
| `--commit` | Keep the result |

## Running it again

A record that already exists is left exactly as it is, and only missing ones are created. It is all one transaction, so if anything is refused, nothing is saved.

It stops when:

- the organisation name is already in use, unless you pass `--existing-organization`. Joining it by accident would show the tenant's data to that organisation's people
- the site already belongs to a different organisation
- the site exists with settings or other data but belongs to no organisation. Its subjects or lists could be someone else's, so link it to its organisation in the admin first
- the site is stored in a form Gregory can't look up, such as `Example.org`
- the domain is part of another organisation's site, such as `news.example.org` when `example.org` is a site
- another site already uses the domain or the API address
- the organisation or the team is inactive
