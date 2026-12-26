"""``import_instance``: another Gregory's database, imported from a schema.

``build_source()`` makes a small, invented second instance with the ORM, moves
its rows into the ``import_src`` schema and empties ``public``; ``build_target()``
then fills ``public`` with the instance that receives it.
"""

import uuid
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.contrib.sites.models import Site
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings
from organizations.models import Organization, OrganizationOwner, OrganizationUser

from gregory.models import (
	ArticleAuthorship,
	Articles,
	ArticleTrialReference,
	Authors,
	Institution,
	Lab,
	LabMembership,
	OrganizationSite,
	Sponsor,
	Sources,
	Subject,
	Team,
	Trials,
)
from gregory.utils import instance_import
from gregory.utils.instance_import import LINK, RULES, SKIP, InstanceImport
from sitesettings.models import CustomSetting
from subscriptions.models import (
	Lists,
	ListSubscription,
	SentTrialNotification,
	Subscribers,
	SuppressionEvent,
)

SCHEMA = "import_src"


def sql(query, params=None):
	with connection.cursor() as cursor:
		cursor.execute(query, params)
		return cursor.fetchall() if cursor.description else None


def _tables():
	return [
		r[0]
		for r in sql(
			"SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
			" AND tablename NOT IN ('django_content_type', 'auth_permission', 'django_migrations')"
		)
	]


def _build_instance(name):
	"""One site, one team, one subject, and a user who owns them."""
	site = Site.objects.create(domain=f"{name}.example", name=name)
	org = Organization.objects.create(name=name, slug=name)
	user = User.objects.create(username=f"{name}-owner", email=f"owner@{name}.example")
	member = OrganizationUser.objects.create(organization=org, user=user, is_admin=True)
	OrganizationOwner.objects.create(organization=org, organization_user=member)
	OrganizationSite.objects.create(organization=org, site=site, is_default=True)
	team = Team.objects.create(organization=org, name=name, slug=name)
	subject = Subject.objects.create(subject_name=name, subject_slug=name, team=team)
	setting = CustomSetting.objects.create(
		site=site, title=name, api_public=True, api_domain=f"api.{name}.example"
	)
	setting.scope_subjects.add(subject)
	return {"site": site, "team": team, "subject": subject, "setting": setting, "user": user}


def _article(ctx, title, **kw):
	article = Articles.objects.create(title=title, link=f"https://{uuid.uuid4()}.example", **kw)
	article.subjects.add(ctx["subject"])
	article.teams.add(ctx["team"])
	return article


def _trial(ctx, title, pk=None, **identifiers):
	trial = Trials.objects.create(
		trial_id=pk, title=title, link=f"https://{uuid.uuid4()}.example", identifiers=identifiers
	)
	trial.subjects.add(ctx["subject"])
	trial.teams.add(ctx["team"])
	return trial


def build_source():
	ctx = _build_instance("newcomer")
	CustomSetting.objects.filter(pk=ctx["setting"].pk).update(postmark_api_token="their-token")
	User.objects.filter(pk=ctx["user"].pk).update(is_superuser=True, is_staff=True)
	ctx["user"].user_permissions.add(Permission.objects.get(codename="change_articles"))
	Sources.objects.create(
		name="Registry", method="ctgov_api", source_for="trials", subject=ctx["subject"], team=ctx["team"]
	)

	shared = Authors.objects.create(
		given_name="Ana", family_name="Shared", ORCID="https://orcid.org/0000-0001-0000-0001"
	)
	twin = Authors.objects.create(given_name="A.", family_name="Shared", openalex_id="A1")
	fresh = Authors.objects.create(given_name="Rui", family_name="New", openalex_id="A2")
	other_orcid = Authors.objects.create(
		given_name="Eva", family_name="Other", openalex_id="A3", ORCID="0000-0001-0000-0009"
	)
	Authors.objects.create(given_name="No", family_name="Papers")

	article = _article(ctx, "New paper", doi="10.1/new")
	article.authors.add(shared, twin, fresh, other_orcid)
	known = _article(ctx, "Known paper, other title", doi="10.1/KNOWN")
	known.authors.add(fresh)
	# On the paper both have, and on no other.
	known.authors.add(Authors.objects.create(given_name="John", family_name="Smith"))
	Sponsor.objects.create(name="Acme, Inc.", slug="acme-inc")
	institution = Institution.objects.create(openalex_id="I1", name="Shared institute")
	for index, author in enumerate((shared, twin)):
		authorship = ArticleAuthorship.objects.create(
			article=article, author=author, position="first", author_index=index
		)
		authorship.institutions.add(institution)

	trial = _trial(ctx, "Kept id", pk=5000, nct="NCT00000001")
	_trial(ctx, "Shared trial", pk=5001, nct="nct00000002")
	_trial(ctx, "Taken id", pk=7, nct="NCT00000003")
	ArticleTrialReference.objects.create(
		article=article, trial=trial, identifier_type="nct", identifier_value="NCT00000001"
	)

	digest = Lists.objects.create(
		list_id=40, list_name="Their digest", team=ctx["team"], site=ctx["site"]
	)
	Lists.objects.create(list_id=1, list_name="Their other", team=ctx["team"], site=ctx["site"])
	digest.subjects.add(ctx["subject"])
	people = {}
	for name, active in (("both", True), ("optedout", False), ("offhere", True), ("only", True)):
		person = Subscribers.objects.create(first_name=name, email=f"{name}@People.example", active=active)
		subscription = ListSubscription.objects.create(subscriber=person, list=digest, is_active=True)
		SentTrialNotification.objects.create(trial=trial, list=digest, subscriber=person)
		people[name] = (person, subscription)
	SuppressionEvent.objects.create(
		subscriber=people["only"][0],
		email="only@people.example",
		record_type="SubscriptionChange",
		suppress_sending=True,
		changed_at="2026-01-01T00:00:00Z",
		deactivated_list_subscription_ids=[people["only"][1].pk],
	)
	_move_to_source_schema()


def _move_to_source_schema():
	sql("SET CONSTRAINTS ALL IMMEDIATE")
	sql("SET CONSTRAINTS ALL DEFERRED")
	sql(f"CREATE SCHEMA {SCHEMA}")
	tables = _tables()
	for table in [*tables, "django_content_type", "auth_permission"]:
		columns = ", ".join(
			f'"{r[0]}"'
			for r in sql(
				"SELECT column_name FROM information_schema.columns WHERE table_schema = 'public'"
				" AND table_name = %s AND is_generated = 'NEVER' ORDER BY ordinal_position",
				[table],
			)
		)
		sql(f'CREATE TABLE {SCHEMA}."{table}" (LIKE public."{table}" INCLUDING GENERATED)')
		sql(f'INSERT INTO {SCHEMA}."{table}" ({columns}) SELECT {columns} FROM public."{table}"')
	sql(f"CREATE TABLE {SCHEMA}.django_migrations (app text, name text)")
	# Left by a model that no longer exists, as Django does.
	sql(f"INSERT INTO {SCHEMA}.django_content_type (id, app_label, model) VALUES (90001, 'gone', 'thing')")
	sql(
		f"INSERT INTO {SCHEMA}.auth_permission (id, name, content_type_id, codename)"
		" VALUES (90002, 'Can add thing', 90001, 'add_thing')"
	)
	# Permissions have other ids there, as they would on a separate instance.
	sql(f"UPDATE {SCHEMA}.auth_permission SET id = id + 100000")
	sql(f"UPDATE {SCHEMA}.auth_user_user_permissions SET permission_id = permission_id + 100000")
	sql("TRUNCATE " + ", ".join(f'public."{t}"' for t in tables) + " RESTART IDENTITY CASCADE")
	Site.objects.clear_cache()


def build_target():
	ctx = _build_instance("resident")
	Authors.objects.create(
		given_name="Ana", family_name="Shared", ORCID="0000-0001-0000-0001", openalex_id="A1"
	)
	Authors.objects.create(
		given_name="Not", family_name="Eva", openalex_id="A3", ORCID="0000-0001-0000-0008"
	)
	Institution.objects.create(openalex_id="I0", name="Elsewhere")
	Institution.objects.create(openalex_id="I1", name="Shared institute")
	known = _article(ctx, "Known paper", doi="10.1/known")
	known.authors.add(Authors.objects.create(given_name="John", family_name="Smith"))
	Sponsor.objects.create(name="Acme Inc", slug="acme-inc")
	# Another site here, so that the imported one cannot keep its id.
	Site.objects.create(domain="second.example", name="second")
	_trial(ctx, "Resident trial", pk=7, nct="NCT00000099")
	_trial(ctx, "Shared trial", pk=8, nct="NCT00000002")
	Lists.objects.create(list_id=1, list_name="Our digest", team=ctx["team"], site=ctx["site"])
	for name, active in (("both", True), ("optedout", True), ("offhere", False)):
		Subscribers.objects.create(first_name=name, email=f"{name}@people.example", active=active)
	return ctx


class ImportInstanceTest(TestCase):
	@classmethod
	def setUpTestData(cls):
		build_source()
		cls.resident = build_target()

	def setUp(self):
		patcher = mock.patch.object(instance_import, "required_migrations", return_value=set())
		patcher.start()
		self.addCleanup(patcher.stop)

	def _run(self, *args):
		out = StringIO()
		call_command("import_instance", "--schema", SCHEMA, *args, stdout=out)
		return out.getvalue()

	def _refused(self, message, *args):
		before = self._counts()
		with self.assertRaisesRegex(CommandError, message) as caught:
			self._run(*(args or ("--commit",)))
		self.assertEqual(self._counts(), before)
		return str(caught.exception)

	def _counts(self):
		return {t: sql(f'SELECT count(*) FROM public."{t}"')[0][0] for t in _tables()}

	# --- nothing by accident ---

	def test_a_dry_run_reports_and_saves_nothing(self):
		before = self._counts()
		out = self._run()
		self.assertEqual(self._counts(), before)
		self.assertIn("Dry run: nothing was saved", out)
		self.assertIn("newcomer.example", out)
		self.assertEqual(sql("SELECT to_regclass('import_log.id_map')"), [(None,)])

	def test_nothing_that_was_here_changes(self):
		def rows():
			return {
				t: {r[0] for r in sql(f'SELECT x::text FROM public."{t}" x')}
				for t in _tables()
			}

		before = rows()
		self._run("--commit")
		after = rows()
		for table, was in before.items():
			with self.subTest(table=table):
				self.assertLessEqual(was, after[table])

	def test_a_second_import_is_refused(self):
		self._run("--commit")
		self._refused("holds an earlier import")

	def test_the_output_names_no_person(self):
		self.assertNotIn("@", self._run())

	# --- records ---

	def test_the_site_keeps_its_own_records_and_no_others(self):
		self._run("--commit")
		site = Site.objects.get(domain="newcomer.example")
		self.assertNotEqual(site.pk, self.resident["site"].pk)
		scope = CustomSetting.objects.get(site=site).scope_subjects.all()
		self.assertEqual([s.subject_name for s in scope], ["newcomer"])
		self.assertEqual(
			set(Trials.objects.filter(subjects__in=scope).values_list("title", flat=True)),
			{"Kept id", "Shared trial", "Taken id"},
		)
		self.assertEqual(
			set(Articles.objects.filter(subjects__in=scope).values_list("title", flat=True)),
			{"New paper", "Known paper"},
		)
		self.assertEqual(Trials.objects.filter(subjects=self.resident["subject"]).count(), 2)

	def test_a_trial_keeps_its_id_unless_it_is_taken(self):
		self._run("--commit")
		self.assertEqual(Trials.objects.get(title="Kept id").pk, 5000)
		self.assertEqual(Trials.objects.get(pk=7).title, "Resident trial")
		self.assertGreater(Trials.objects.get(title="Taken id").pk, 5000)

	def test_a_trial_both_have_is_one_record_with_both_teams(self):
		self._run("--commit")
		shared = Trials.objects.get(title="Shared trial")
		self.assertEqual(shared.pk, 8)
		self.assertEqual(set(shared.teams.values_list("slug", flat=True)), {"resident", "newcomer"})
		self.assertEqual(
			sql("SELECT new_id, outcome FROM import_log.id_map WHERE table_name = 'trials' AND old_id = 5001"),
			[(8, "matched")],
		)

	def test_authors_are_matched_by_orcid_then_openalex(self):
		self._run("--commit")
		paper = Articles.objects.get(title="New paper")
		# Two of their records are one person here, whose links are not doubled.
		self.assertEqual(
			sorted(paper.authors.values_list("given_name", flat=True)), ["Ana", "Eva", "Rui"]
		)
		authorship = ArticleAuthorship.objects.get(article=paper)
		self.assertEqual(authorship.institutions.get().name, "Shared institute")

	def test_a_paper_both_have_keeps_its_own_authors(self):
		out = self._run("--commit")
		self.assertEqual(Articles.objects.get(title="Known paper").authors.count(), 1)
		self.assertEqual(Authors.objects.filter(family_name="Smith").count(), 1)
		self.assertIn("articles_authors: 2 row(s) left out", out)

	def test_a_sponsor_with_the_same_slug_is_the_same_sponsor(self):
		self._run("--commit")
		self.assertEqual(Sponsor.objects.get().name, "Acme Inc")

	def test_a_superuser_there_is_not_one_here(self):
		self.assertIn("1 superuser(s) there imported without that right", self._run("--commit"))
		user = User.objects.get(username="newcomer-owner")
		self.assertFalse(user.is_superuser)
		self.assertTrue(user.is_staff)

	def test_an_author_with_no_paper_is_left_out(self):
		self._run("--commit")
		self.assertFalse(Authors.objects.filter(family_name="Papers").exists())

	def test_same_title_with_another_doi_is_another_paper(self):
		sql(f"UPDATE {SCHEMA}.articles SET title = 'Known paper' WHERE doi = '10.1/new'")
		self._run("--commit")
		self.assertEqual(Articles.objects.filter(title="Known paper").count(), 2)

	def test_same_title_with_another_pubmed_id_is_another_paper(self):
		sql(f"UPDATE {SCHEMA}.articles SET title = 'Known paper', doi = NULL, pmid = 111 WHERE doi = '10.1/new'")
		Articles.objects.filter(title="Known paper").update(doi=None, pmid=222)
		sql(f"UPDATE {SCHEMA}.articles SET pmid = 222 WHERE doi = '10.1/KNOWN'")
		self._run("--commit")
		self.assertEqual(Articles.objects.filter(title="Known paper").count(), 2)

	def test_a_match_by_title_alone_is_listed(self):
		sql(f"UPDATE {SCHEMA}.articles SET title = 'Known paper', doi = NULL WHERE doi = '10.1/KNOWN'")
		self.assertRegex(self._run(), r"articles: \d+ there was matched to \d+ here by title alone")

	def test_new_records_get_ids_after_the_imported_ones(self):
		self._run("--commit")
		highest = Trials.objects.order_by("-pk").first().pk
		self.assertGreater(Trials.objects.create(title="Later", link="https://later.example").pk, highest)
		Subject.objects.create(subject_name="Later", subject_slug="later", team=self.resident["team"])

	def test_permissions_are_found_by_name(self):
		self._run("--commit")
		self.assertTrue(
			User.objects.get(username="newcomer-owner").has_perm("gregory.change_articles")
		)

	# --- email ---

	def test_the_sent_record_comes_along_so_nothing_is_sent_twice(self):
		self._run("--commit")
		self.assertEqual(SentTrialNotification.objects.filter(trial_id=5000, list_id=40).count(), 4)

	def test_a_subscriber_of_both_is_one_person(self):
		self._run("--commit")
		person = Subscribers.objects.get(email__iexact="both@people.example")
		self.assertTrue(person.list_subscriptions.get(list_id=40).is_active)

	def test_an_opt_out_there_holds_for_someone_active_here(self):
		self._run("--commit")
		person = Subscribers.objects.get(email__iexact="optedout@people.example")
		self.assertTrue(person.active)
		self.assertFalse(person.list_subscriptions.get(list_id=40).is_active)

	def test_an_opt_out_here_is_kept_and_reported(self):
		self.assertIn("They stay opted out", self._run("--commit"))
		self.assertFalse(Subscribers.objects.get(email__iexact="offhere@people.example").active)

	def test_old_unsubscribe_links_get_a_rewrite_to_the_new_ids(self):
		out = self._run("--commit")
		new_list = Lists.objects.get(list_name="Their other").pk
		new_site = Site.objects.get(domain="newcomer.example").pk
		old_site = sql(
			"SELECT old_id FROM import_log.id_map WHERE table_name = 'django_site' AND new_id = %s",
			[new_site],
		)[0][0]
		self.assertIn(f"/list/1/$ $1/list/{new_list}/ last;", out)
		self.assertNotIn("/list/40/", out)
		self.assertIn(f"/site/{old_site}/$ $1/site/{new_site}/ last;", out)

	def test_a_person_with_another_token_here_is_reported(self):
		self.assertIn("3 person(s) here already have another unsubscribe token", self._run())

	def test_an_event_both_received_is_kept_once(self):
		SuppressionEvent.objects.create(
			email="only@people.example",
			record_type="SubscriptionChange",
			suppress_sending=True,
			changed_at="2026-01-01T00:00:00Z",
		)
		self._run("--commit")
		self.assertEqual(SuppressionEvent.objects.count(), 1)

	def test_a_suppression_event_points_at_the_new_subscription(self):
		self._run("--commit")
		event = SuppressionEvent.objects.get()
		subscription = ListSubscription.objects.get(subscriber=event.subscriber)
		self.assertEqual(event.subscriber.first_name, "only")
		self.assertEqual(event.deactivated_list_subscription_ids, [subscription.pk])

	def test_a_suppression_events_source_gets_the_new_ids(self):
		sql(
			f"UPDATE {SCHEMA}.subscriptions_suppressionevent SET switched_off_subscriber = true,"
			f" source_site_id = (SELECT id FROM {SCHEMA}.django_site WHERE domain = 'newcomer.example')"
		)
		sql(
			f"INSERT INTO {SCHEMA}.subscriptions_suppressionevent"
			" SELECT (jsonb_populate_record(x, jsonb_build_object('id', x.id + 1,"
			f" 'source_site_id', NULL, 'source_organization_id', (SELECT id FROM {SCHEMA}.organizations_organization WHERE name = 'newcomer')))).*"
			f" FROM {SCHEMA}.subscriptions_suppressionevent x"
		)
		self._run("--commit")
		by_site = SuppressionEvent.objects.get(source_site__isnull=False)
		by_organization = SuppressionEvent.objects.get(source_organization__isnull=False)
		self.assertEqual(by_site.source_site.domain, "newcomer.example")
		self.assertEqual(by_organization.source_organization.name, "newcomer")
		self.assertTrue(by_site.switched_off_subscriber)

	def test_lifting_a_suppression_from_there_cannot_undo_an_opt_out_here(self):
		sql(
			f"UPDATE {SCHEMA}.subscriptions_suppressionevent SET switched_off_subscriber = true,"
			f" subscriber_id = (SELECT subscriber_id FROM {SCHEMA}.subscribers WHERE first_name = 'offhere')"
		)
		self._run("--commit")
		self.assertFalse(SuppressionEvent.objects.get().switched_off_subscriber)

	def test_encrypted_values_are_emptied_and_reported(self):
		out = self._run("--commit")
		self.assertIn("postmark_api_token: 1 encrypted value(s) left empty", out)
		self.assertFalse(CustomSetting.objects.get(title="newcomer").postmark_api_token)

	# --- reasons to stop ---

	def test_a_table_without_a_rule_stops_it(self):
		sql(f"CREATE TABLE {SCHEMA}.brand_new AS SELECT 1 AS id")
		self._refused("brand_new: 1 row")

	def test_a_site_both_have_is_named(self):
		sql(f"UPDATE {SCHEMA}.django_site SET domain = 'Resident.example'")
		self._refused("Both have a site called Resident.example")

	def test_a_lab_member_added_by_hand_stops_it(self):
		author = Authors.objects.create(given_name="By", family_name="Hand")
		membership = LabMembership.objects.create(author=author, source="manual")
		names = ", ".join(f'"{f.column}"' for f in LabMembership._meta.local_fields)
		sql(f"INSERT INTO {SCHEMA}.lab_memberships ({names}) SELECT {names} FROM public.lab_memberships")
		membership.delete()
		self._refused("lab_memberships: 1 row.* must not be left behind")

	def test_a_manual_lab_stops_it(self):
		columns = [f.column for f in Lab._meta.local_fields]
		lab = Lab.objects.create(name="By hand", is_manual=True)
		names = ", ".join(f'"{c}"' for c in columns)
		sql(f"INSERT INTO {SCHEMA}.labs ({names}) SELECT {names} FROM public.labs")
		lab.delete()
		self._refused("labs: 1 row.* must not be left behind")

	def test_a_link_to_a_missing_row_stops_it(self):
		sql(f"DELETE FROM {SCHEMA}.sources")
		sql(
			f"INSERT INTO {SCHEMA}.trials_sources (id, trials_id, sources_id) VALUES (1, 5000, 12345)"
		)
		self._refused("trials_sources.sources_id: 1 row.*Ids there: 1")

	def test_a_trial_matching_two_records_stops_it(self):
		sql(
			f"""UPDATE {SCHEMA}.trials SET identifiers = '{{"nct": "NCT00000002", "ctis": "2024-1"}}'
			WHERE trial_id = 5001"""
		)
		_trial(self.resident, "Second half", ctis="2024-1")
		self._refused("trials: 1 row.* match two different records.*Ids there: 5001")

	def test_a_user_who_exists_here_stops_it(self):
		sql(f"UPDATE {SCHEMA}.auth_user SET username = 'Resident-Owner'")
		self._refused(r"1 username\(s\) already exist")

	def test_a_source_behind_on_migrations_stops_it(self):
		with mock.patch.object(
			instance_import, "required_migrations", return_value={("gregory", "9999_new")}
		):
			self._refused("1 migration.* behind")

	def test_a_column_that_differs_stops_it(self):
		sql(f"ALTER TABLE {SCHEMA}.trials ADD COLUMN extra text")
		self._refused("trials: columns differ .extra.")

	def test_a_column_of_another_type_stops_it(self):
		sql(f"ALTER TABLE {SCHEMA}.trials ALTER COLUMN link TYPE text")
		self._refused("trials: columns differ .link.")

	def test_ids_of_another_integer_size_are_imported(self):
		sql(f"ALTER TABLE {SCHEMA}.gregory_team ALTER COLUMN id TYPE bigint")
		sql(f"ALTER TABLE {SCHEMA}.trials_teams ALTER COLUMN team_id TYPE smallint")
		self._run("--commit")
		self.assertEqual(Trials.objects.filter(teams__slug="newcomer").count(), 3)

	def test_a_database_refusal_does_not_print_the_row(self):
		sql(f"UPDATE {SCHEMA}.organizations_organization SET slug = 'resident'")
		message = self._refused("Nothing was imported. The database refused it")
		self.assertNotIn("(resident)", message)

	def test_a_missing_or_unsafe_schema_stops_it(self):
		for name, message in (("nowhere", "does not exist"), ("public", "not a usable"), ("a;b", "not a usable")):
			with self.subTest(schema=name), self.assertRaisesRegex(CommandError, message):
				call_command("import_instance", "--schema", name, stdout=StringIO())


class ImportRulesTest(TestCase):
	"""The rules against the real schema, so a later migration cannot quietly break them."""

	# The test runner switches migrations off; the command never runs that way.
	@override_settings(MIGRATION_MODULES={})
	def test_the_required_migrations_are_the_ones_on_disk(self):
		self.assertIn(("gregory", "0001_initial"), instance_import.required_migrations())

	def test_every_rule_names_a_table_it_can_import(self):
		run = InstanceImport(SCHEMA)
		sql(f"CREATE SCHEMA {SCHEMA}")
		sql(f"CREATE TABLE {SCHEMA}.django_migrations (app text, name text)")
		with connection.cursor() as run.cursor:
			run._load_catalogue()
		for table, rule in RULES.items():
			with self.subTest(table=table):
				if rule.action == SKIP:
					continue
				self.assertIn(table, run.target_columns)
				if rule.action == LINK and rule.link_on:
					self.assertLessEqual(set(rule.link_on), set(run.target_columns[table]))
				elif rule.action == LINK:
					self.assertEqual(len([u for u in run.unique.get(table, ()) if len(u) > 1]), 1)
				self.assertLessEqual(set(rule.columns), set(run.target_columns[table]))
				self.assertLessEqual(set(rule.drop_unmapped), set(run.fks.get(table, {})))
