[TOC]

[![Build & Push Docker Image](https://github.com/brunoamaral/gregory-ai/actions/workflows/build-push.yaml/badge.svg)](https://github.com/brunoamaral/gregory-ai/actions/workflows/build-push.yaml)

# GregoryAI

Gregory is an AI system that uses Machine Learning and Natural Language Processing to track
clinical research and identify papers which improves the wellbeing of patients.

Sources for research can be added by RSS feed or manually.

The output can be seen in a static site, using `build.py` or via the api provided by the Django Rest Framework.

The docker compose file also includes a Metabase container which is used to build dashboards and manage notifications.

Sources can also be added to monitor Clinical Trials, in which case Gregory can notify a list of email subscribers.


## Features

1. Machine Learning to identify relevant research
2. Configure RSS feeds to gather search results from PubMed and other websites
3. Configure searches on any public website
4. Integration with Postmark for transactional emails
5. Automatic emails to the admin team with results in the last 48hours
6. Subscriber management
7. Configure email lists for different stakeholders
8. Public and Private API to integrate with other software solutions and websites
9. Configure categories to organize search results based on keywords in title
10. Configure different “subjects” to have keep different research areas segmented
11. Identify authors and their ORCID
12. Generate RSS feeds for articles by author

### Current Use Case for Multiple Sclerosis, Alzheimer's, and Parkinson's

<https://brain-regeneration.com>

#### Rest API: <https://api.brain-regeneration.com>

## Codex Automation

Issues labeled `codex` are automatically assigned to the **openai-codex** user.
The workflow then invokes the Codex GitHub App, which proposes a pull request
with changes that address the issue.

## Running in Production

### Server Requirements

- [ ] [Docker](https://www.docker.com/) and the [Docker Compose plugin](https://docs.docker.com/compose/) with 2GB of swap memory to be able to build the Machine Learning models. ([Adding swap for Ubuntu](https://www.digitalocean.com/community/tutorials/how-to-add-swap-space-on-ubuntu-20-04))
- [ ] [Postmark](https://postmarkapp.com/) account (optional, for transactional emails)

### Installing Gregory

#### 1. Clone and Install

1. Clone the repository and configure your environment:
	```bash
	git clone <repository_url>
	cd <repository_directory>
	cp example.env .env   # fill in your values before continuing
	```

2. Pull the image and start:
	```bash
	docker compose pull
	docker compose up -d
	```

	The container entrypoint automatically runs `migrate` and `collectstatic` on startup, waiting for Postgres to be ready before proceeding.

3. Create the cache table (one-time, required for the `/stats/` endpoint):
	```bash
	docker exec gregory python manage.py createcachetable gregory_cache
	```

4. Create a superuser:
	```bash
	docker exec gregory python manage.py createsuperuser
	```
#### 2. Deploying updates

Once the server is set up, deploying a new version requires no `git pull` or manual commands:

```bash
docker compose pull && docker compose up -d
```

`migrate` and `collectstatic` run automatically on startup.

#### 3. Setup DNS for `api.domain.etc`

1. Log in to your DNS provider.
2. Add a new A record for `api.domain.etc` pointing to your server's IP address.

#### 4. Configure Postmark (optional)

GregoryAI uses [Postmark](https://postmarkapp.com/) for transactional emails
(newsletters, admin digests, clinical trial notifications).

Set `postmark_api_token` and `postmark_api_url` in one of these places. Gregory
uses the first one that has both values:

1. The site, in the Django admin: **Sites**, then **Postmark Integration**.
2. The organization's **Credentials** section in the Django admin.
3. `EMAIL_POSTMARK_API_KEY` and `EMAIL_POSTMARK_API_URL` in `.env`, as a
   fallback for the whole instance. See step 5.1.

To get a token:

1. Create a Postmark account and server at <https://postmarkapp.com/>.
2. Copy your Server API Token.
3. Enter it in one of the places above, with the URL `https://api.postmarkapp.com/email`.

#### 5. Get ORCID API Keys (optional)

Gregory uses ORCID to update author details. Credentials are set **per organization** in the Django admin, not in `.env`.

1. Log in to your ORCID account.
2. Navigate to `Developer Tools` and create an API client.
3. Copy the client ID and client secret.
4. Once Gregory is running and your organization exists, open it in the Django admin under **Organizations**. In the **Credentials** section, fill in `orcid_client_id` and `orcid_client_secret`, then save.

Both fields are needed. The pipeline skips ORCID updates for an organization that lacks either one.

##### 5.1 Make sure your .env file is complete
```bash
DOMAIN_NAME=DOMAIN.COM
# Optional: comma-separated extra hostnames/IPs added to ALLOWED_HOSTS.
# Include your server's IP and any additional domains pointing at this instance.
EXTRA_ALLOWED_HOSTS=203.0.113.1,otherdomain.com

# --- PostgreSQL ---
POSTGRES_DB=
POSTGRES_PASSWORD=
POSTGRES_USER=

# --- Django ---
# Generate with: python -c "import secrets; print(secrets.token_urlsafe(50))"
SECRET_KEY=''
# Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
FERNET_SECRET_KEY=

# --- Email / SMTP ---
# These variables are only needed if you plan to send notification emails.
EMAIL_DOMAIN=
EMAIL_HOST=
EMAIL_HOST_PASSWORD=
EMAIL_HOST_USER=
EMAIL_PORT=587
EMAIL_USE_TLS=True

# Postmark (fallback; set it per site or organization in the Django admin instead)
EMAIL_POSTMARK_API_KEY=
EMAIL_POSTMARK_API_URL=
```

#### 6. Configure Server

##### 6.1. Nginx
1. Install Nginx:
	```bash
	sudo apt-get update
	sudo apt-get install nginx
	```
2. Configure Nginx for your application:
	```bash
	sudo nano /etc/nginx/sites-available/default
	```
	- Add your server block configuration.
3. Test and restart Nginx:
	```bash
	sudo nginx -t
	sudo systemctl restart nginx
	```

##### 6.2. Certbot
1. Install Certbot:
	```bash
	sudo apt-get install certbot python3-certbot-nginx
	```
2. Obtain and install SSL certificate:
	```bash
	sudo certbot --nginx -d domain.etc -d www.domain.etc
	```

##### 6.3. Firewall
1. Allow necessary ports:
	```bash
	sudo ufw allow 'Nginx Full'
	sudo ufw enable
	```

#### 7. Configure Gregory

##### 7.1. Create a Site
1. Log in to the Gregory dashboard.
2. Navigate to `Sites` and click `Create Site`.

##### 7.2. Create a Team
1. Navigate to `Teams` and click `Create Team`.

##### 7.3. Add a User to the Team
1. Navigate to `Teams`, select the team, and click `Add User`.
2. Enter the user's email and assign a role.

##### 7.4. Add a Source, such as PubMed

1. Navigate to `Sources` and click `Add Source`.
2. Select `RSS` method and provide the necessary configuration.

#### 8. Add cron jobs to run the pipeline and send emails

```cron
# Every 2 days at 8:00
0 8 */2 * * /usr/bin/docker exec gregory python manage.py send_admin_summary

# Every Tuesday at 8:05
5 8 * * 2 docker exec gregory python manage.py send_weekly_summary

# Every 12 hours, at minute 25
25 */12 * * * /usr/bin/flock -n /tmp/pipeline /usr/bin/docker exec gregory python manage.py pipeline
```

`--skip` leaves steps out, by command name: repeat it or separate names with commas. `get_takeaways` and `predict_articles` load machine learning models that need several GB of memory, so on a small server (1 GB of RAM) the kernel kills the pipeline when it reaches them, and no later step runs. Leave them out there:

```cron
25 */12 * * * /usr/bin/flock -n /tmp/pipeline /usr/bin/docker exec gregory python manage.py pipeline --skip get_takeaways,predict_articles
```

Articles then get no takeaways and no AI relevance scores. An unknown name stops the pipeline before any step runs, and the error lists the step names.

To keep API access logs under control, schedule the API log pruning command with one retention policy.

```cron
# Keep only the last 30 days (run daily)
40 2 * * * /usr/bin/docker exec gregory python manage.py prune_api_access_scheme_logs --window 30d

# Keep only the last 90 days (run weekly)
45 2 * * 0 /usr/bin/docker exec gregory python manage.py prune_api_access_scheme_logs --window 90d

# Keep only the last 1 year (run monthly)
50 2 1 * * /usr/bin/docker exec gregory python manage.py prune_api_access_scheme_logs --window 1y
```

Use only one of the three prune schedules above based on your retention policy.



1. **Execute** `python3 scripts/bootstrap.py`.

The script checks if you have all the requirements and run to help you setup the containers.

Once finished, login at <https://api.DOMAIN.TLD/admin> or wherever your reverse proxy is listening on.

4. Go to the admin dashboard and change the example.com site to match your domain
5. Go to custom settings and set the Site and Title fields.
6. **Configure** your RSS Sources in the Django admin page.
7. **Setup** database maintenance tasks.
Gregory needs to run a series of tasks to fetch missing information before applying the machine learning algorithm. For that, we are using [Django-Con](https://github.com/Tivix/django-cron). Add the following to your crontab:

```cron
*/3 * * * * /usr/bin/docker exec -t gregory python manage.py runcrons
```

## How everything fits together

### Django

Most of the logic is inside Django, the **gregory** container provides the [Django Rest Framework](https://www.django-rest-framework.org/), manages subscriptions, and sends emails.

The following subscriptions are available:

**Admin digest**

This is sent every 48 hours with the latest articles and their machine learning prediction. Allows the admin access to an Edit link where the article can be edited and tagged as relevant.

**Weekly digest**

This is sent every Tuesday, it lists the relevant articles discovered in the last week.

**Clinical Trials**

This is sent every 12 hours if a new clinical trial was posted.

The title of the email footer for these emails needs to be set in the Custom Settings section of the admin backoffice.

Django also allows you to add new sources from where to fetch articles. Take a look at `/admin/gregory/sources/ `

![image-20220619195841565](images/image-20220619195841565.png)

### Postmark

Emails are sent from the `gregory` container using [Postmark](https://postmarkapp.com/).

Set the Postmark credentials in the Django admin, either on the site (**Sites**,
then **Postmark Integration**) or in the organization's **Credentials** section.
The site's values are used first, so each site can have its own Postmark server.

Global fallback environment variables can be set in `.env`:

```bash
EMAIL_USE_TLS=true
EMAIL_POSTMARK_API_KEY='YOUR SERVER API TOKEN'
EMAIL_POSTMARK_API_URL='https://api.postmarkapp.com/email'
EMAIL_DOMAIN='YOURDOMAIN'
```

As an alternative, you can configure Django to use any other SMTP email server
via the `EMAIL_HOST*` variables.

### RSS feeds and API

Gregory has the concept of 'subject'. In this case, Multiple Sclerosis is the only subject configured. A Subject is a group of Sources and their respective articles. There are also categories that can be created. A category is a group of articles whose title matches at least one keyword in list for that category. Categories can include articles across subjects.

There are options to filter lists of articles by their category or subject in the format `articles/category/<category>` and `articles/subject/<subject>` where <category> and <subject> is the lowercase name with spaces replaced by dashes.

#### Available RSS feeds

1. Latest articles, `/feed/latest/articles/`
2. Latest articles by subject, `/feed/articles/subject/<subject>/`
3. Latest articles by category, `/feed/articles/category/<category>/`
4. Latest clinical trials, `/feed/latest/trials/`
5. Latest relevant articles by Machine Learning, `/feed/machine-learning/`
6. Twitter feed, `/feed/twitter/`. This includes all relevant articles by manual selection and machine learning prediction. It's read by [Zapier](https://zapier.com/) so that we can post on twitter automatically.

## How to update the Machine Learning Algorithms

It's useful to re-train the machine learning models once you have a good number of articles flagged as relevant.

### Training Models with the Django Management Command

Gregory AI now includes a powerful Django management command for training ML models, with support for different algorithms, verbosity levels, and more.

#### Basic Usage

```bash
# Train all algorithms for a specific team and subject
python manage.py train_models --team research --subject oncology

# Train all models for the 'clinical' team with maximum verbosity
python manage.py train_models --team clinical --verbose 3

# Train only LGBM model for a specific team and subject
python manage.py train_models --team research --subject cardiology --algo lgbm_tfidf
```

#### Command Options

| Option | Description |
|--------|-------------|
| `--team TEAM_SLUG` | Team slug to train models for |
| `--all-teams` | Train models for all teams |
| `--subject SUBJECT_SLUG` | Subject slug within the chosen team (if not specified, train for all subjects) |
| `--all-articles` | Use all labeled articles (ignores 90-day window) |
| `--lookback-days DAYS` | Override the default 90-day window for article discovery |
| `--algo ALGORITHMS` | Comma-separated list of algorithms to train (pubmed_bert,lgbm_tfidf,lstm) |
| `--prob-threshold THRESHOLD` | Probability threshold for classification (default: 0.8) |
| `--version VERSION` | Manual version tag (default: auto-generated YYYYMMDD with optional _n suffix) |
| `--pseudo-label` | Run BERT self-training loop before final training |
| `--verbose LEVEL` | Verbosity level (0: quiet, 1: progress, 2: +warnings, 3: +summary) |

#### Production Use

In production, it's recommended to run the command on a scheduled basis (e.g., monthly) with the appropriate verbosity level:

```bash
# Example for production cron job
docker exec -it gregory-django python manage.py train_models --all-teams --verbose 1
```

#### Development Use

For development and testing, you may want to see detailed training information:

```bash
# Example for development
python manage.py train_models --team research --subject test --verbose 3
```

## Testing

### Running Tests

Gregory AI includes a comprehensive test suite. To run tests:

```bash
# Run all tests
cd django
python manage.py test

# Run specific test files or modules
python manage.py test gregory.tests.test_filename

# Run standalone test files (for tests that avoid Django dependencies)
cd django
python gregory/tests/test_train_models_standalone.py
```

### Training Models with the Django Management Command

Gregory AI includes a powerful Django management command for training ML models, with support for different algorithms, verbosity levels, and more.

#### Basic Usage

```bash
# Train all algorithms for a specific team and subject
python manage.py train_models --team research --subject oncology

# Train only BERT for all subjects in the clinical team
python manage.py train_models --team clinical --algo pubmed_bert

# Train all models for all teams with verbose output
python manage.py train_models --all-teams --verbose 3

# Run with pseudo-labeling and custom threshold
python manage.py train_models --team research --subject cardiology --pseudo-label --prob-threshold 0.75
```

#### Command Options

| Option | Description |
|--------|-------------|
| `--team TEAM_SLUG` | Team slug to train models for |
| `--all-teams` | Train models for all teams |
| `--subject SUBJECT_SLUG` | Subject slug within the chosen team (if not specified, train for all subjects) |
| `--all-articles` | Use all labeled articles (ignores 90-day window) |
| `--lookback-days DAYS` | Override the default 90-day window for article discovery |
| `--algo ALGORITHMS` | Comma-separated list of algorithms to train (`pubmed_bert`, `lgbm_tfidf`, `lstm`) |
| `--prob-threshold VALUE` | Probability threshold for classification (default: 0.8) |
| `--version TAG` | Manual version tag (default: auto-generated YYYYMMDD) |
| `--pseudo-label` | Run BERT self-training loop before final training |
| `--verbose LEVEL` | Verbosity level (0-3, where 0=quiet, 3=summary) |

#### Development Use

When developing or testing, consider:

```bash
# Use minimal data for quick testing
python manage.py train_models --team test-team --subject test-subject --lookback-days 30 --algo pubmed_bert --verbose 3

# Skip pseudo-labeling in development to speed up training
python manage.py train_models --team research --subject oncology --algo pubmed_bert --verbose 2
```

#### Production Use

In production environments:

```bash
# Train all algorithms with default settings
python manage.py train_models --team production --subject main

# Use custom version tag for tracking specific runs
python manage.py train_models --team clinical --subject cardiology --version v1.2.3_special

# Use pseudo-labeling for improved performance with unlabeled data
python manage.py train_models --team research --all-articles --pseudo-label
```

## Running for local development

```bash
cp example.env .env              # fill in your values
cp docker-compose.override.yaml.example docker-compose.override.yaml
```

The override file mounts `./django:/code` so code changes are reflected immediately without rebuilding the image. Set `DJANGO_DEBUG=True` in `.env` and the entrypoint will start `runserver` instead of gunicorn.

```bash
docker compose up -d
```

## Thank you to

- @[Antoniolopes](https://github.com/antoniolopes) for helping with the Machine Learning script.
- @[Chbm](https://github.com/chbm) for help in keeping the code secure.
- @[Jneves](https://github.com/jneves) for help with the build script
- @[Malduarte](https://github.com/malduarte) for help with the migration from sqlite to postgres.
- @[Melo](https://github.com/melo) for showing me [Hugo](https://github.com/gohugoio/hugo)
- @[Nurv](https://github.com/nurv) for the suggestion in using Spacy.io
- @[Rcarmo](https://github.com/rcarmo) for showing me [Node-RED](https://github.com/node-red/node-red)

And the **Lobsters** at [One Over Zero](https://github.com/oneoverzero)
