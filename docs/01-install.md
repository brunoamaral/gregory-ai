# Local development setup

> Audience: developers setting up GregoryAI on a local machine.

For server and production installation, see the project [README](../README.md).

---

## Requirements

- Python 3.12 (the project uses `pyproject.toml` with `uv`)
- Docker Desktop (or Docker Engine with the Compose plugin)
- 2 GB of available RAM minimum — 16 GB recommended if you plan to train BERT locally (see [05-training-models.md](05-training-models.md))
- Optional: Postmark account if you want to test outgoing emails locally

---

## Setup

### 1. Clone and configure the environment

```bash
git clone https://github.com/brunoamaral/gregory-ai.git
cd gregory-ai
cp example.env .env
```

Edit `.env` with your local settings. Minimum required variables:

```bash
SECRET_KEY='your-django-secret-key'
FERNET_SECRET_KEY='your-fernet-key'
POSTGRES_DB=gregory
POSTGRES_USER=gregory
POSTGRES_PASSWORD=gregory
DOMAIN_NAME=localhost
```

To send email, enter a Postmark server token in the Django admin once the app is
running: on the site (**Sites**, then **Postmark Integration**) or on its
organisation (**Organizations**, then **Credentials**). Tokens are not set in
`.env`, and with no token nothing is sent. See
[Setting Up Postmark Credentials](06-organisations-teams-and-sites.md#setting-up-postmark-credentials).

If you're setting up a production-like deployment, also configure the
Postmark suppression webhook — without it, suppression is only ever detected
reactively (after a bounced send), never in real time. See
[subscriptions.md](subscriptions.md#suppression-and-reactivation-webhook) for
the full contract.

Once a token is saved, the site or organisation admin page shows a **Webhook
URL**, **Webhook username** and **Webhook password**. The URL uses the site's
`api_domain` (or that of the organisation's default site). In the Postmark
server's settings, add a webhook on the **broadcast** message stream with that
URL. Open **Custom headers and basic auth** and enter the username and password
under **Basic auth credentials**. Enable **Delivery, Bounce, Open, and
Subscription Change**. **Generate a new password** replaces the password; enter
the new one in Postmark afterwards.

Add it to every Postmark server you use. The login also tells Gregory which
tenant an event is about.

An unauthenticated or wrongly-authenticated request gets a 403 (by design —
Postmark stops retrying on 403), so check that the username and password
were entered whole.

`SITE_ID` is optional and defaults to 1. It names the default site, which the app
uses when nothing else says which site is meant: for example, to choose where a
subscription form with no valid list redirects when the request comes from no
known domain. Its value is the site's id, the number in the address of its page
under **Sites** in the admin (`/admin/sites/site/3/change/` is site 3). It must
be an existing site, or every request fails. Restart the app after changing it
(`docker compose up -d gregory`). It is separate from `GREGORY_MCP_SITE_ID`,
which pins the MCP server to one tenant.

### 2. Start the containers

```bash
docker compose up -d
```

This starts the Django application, PostgreSQL, and any supporting services defined in `docker-compose.yaml`. The container is named `gregory`.

### 3. Run migrations and create a superuser

```bash
docker exec gregory python manage.py migrate
docker exec gregory python manage.py createcachetable gregory_cache
docker exec gregory python manage.py createsuperuser
```

### 4. Set up a Python virtual environment (for running management commands locally)

```bash
cd django
uv venv
source .venv/bin/activate
uv pip install -r requirements.txt
```

### 5. Verify the installation

Open the Django admin at `http://localhost/admin/` and log in with the superuser credentials you created.

`docker ps` should show the `gregory` container as `(healthy)` within a couple of minutes of starting. The healthcheck asks gunicorn for `/healthz/`; to see why it fails, run `docker inspect --format '{{json .State.Health}}' gregory`.

### 6. Add ORCID credentials (optional)

ORCID credentials let the pipeline update author details. They are set per organization in the admin, not in `.env`:

1. Create an API client under **Developer Tools** in your ORCID account.
2. In the Gregory admin, open your organization under **Organizations**. If it is new, save it once first: the **Credentials** section only appears on a saved organization.
3. Under **Credentials**, fill in `orcid_client_id` and `orcid_client_secret`, then save.

Both fields are needed. The pipeline skips ORCID updates for an organization that lacks either one.

---

## Seeding test data

To add a source and run the ingestion pipeline for the first time:

1. Log into the admin at `/admin/`.
2. Go to **Gregory > Sources** and add a PubMed RSS feed.
3. Run the pipeline to fetch articles:

```bash
docker exec gregory python manage.py pipeline
```

---

## Running tests

```bash
docker exec gregory python manage.py test
```

To run a specific test file:

```bash
docker exec gregory python manage.py test gregory.tests.test_filename
```

CI also runs two database-aware Django system checks that the test suite
does not cover. CI runs tests with `pytest`, not `manage.py test`, and
`pytest.ini` sets `--nomigrations`, so `migrate` (and these checks) never
run as part of testing. Reproduce them locally before pushing:

```bash
docker exec gregory python manage.py check --database default
docker exec gregory python manage.py makemigrations --check --dry-run
```

The first catches model state that's only invalid once a database backend is
configured — e.g. an index name over the backend's length limit. The second
catches a model change that's missing its migration.

---

## Scheduled tasks

GregoryAI relies on cron jobs to keep the data fresh. For local development you can run commands manually. For production setup see the [README](../README.md#8-add-cron-jobs-to-run-the-pipeline-and-send-emails).

```bash
# Admin digest email (every 2 days in production)
docker exec gregory python manage.py send_admin_summary

# Weekly subscriber digest (every Tuesday in production)
docker exec gregory python manage.py send_weekly_summary

# Full ingestion and ML pipeline (every 12 hours in production)
docker exec gregory python manage.py pipeline
```
