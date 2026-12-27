"""The organisation admin's counts match what deleting it would really do."""

from collections import defaultdict
from unittest.mock import patch
from urllib.parse import urlsplit

from django.contrib.auth.models import Permission, User
from django.contrib.sites.models import Site
from django.db import connection
from django.db.models import CASCADE, DO_NOTHING, PROTECT, RESTRICT, SET_NULL
from django.db.models.deletion import Collector, ProtectedError
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from organizations.models import Organization, OrganizationOwner, OrganizationUser

from api.models import APIAccessScheme, APIAccessSchemeLog
from gregory.models import (
	ArticleSubjectRelevance,
	Articles,
	MLPredictions,
	OrganizationCredentials,
	OrganizationSite,
	Patents,
	PredictionRunLog,
	Sources,
	Subject,
	Team,
	TeamCategory,
	TrialOrgContent,
	Trials,
)
from gregory.services.organization_footprint import (
	BLOCKS,
	DELETED,
	KEPT,
	UNLINKED,
	cascade_order,
	direct_counts,
	incoming_fields,
	organization_footprint,
)
from subscriptions.models import (
	Announcement,
	Lists,
	ListSubscription,
	Subscribers,
	SuppressionEvent,
	forget_source,
)

LIST_URL = reverse("admin:organizations_organization_changelist")


def collected(organization):
	"""What Django's own collector deletes and updates, as
	``({model: pks}, {(model, field name): pks})``."""
	collector = Collector(using="default")
	collector.collect([organization])
	deleted = defaultdict(set)
	for model, objects in collector.data.items():
		deleted[model] |= {obj.pk for obj in objects}
	for queryset in collector.fast_deletes:
		deleted[queryset.model] |= set(queryset.values_list("pk", flat=True))
	del deleted[Organization]
	updated = defaultdict(set)
	for (field, value), batches in collector.field_updates.items():
		if value is not None:
			continue  # forget_source's marker, set on the same rows
		for objects in batches:
			updated[field.model, field.name] |= {obj.pk for obj in objects}
	return (
		{model: pks for model, pks in deleted.items() if pks},
		{
			key: pks - deleted.get(key[0], set())
			for key, pks in updated.items()
			if pks - deleted.get(key[0], set())
		},
	)


class FootprintTestCase(TestCase):
	def setUp(self):
		self.old = Organization.objects.create(name="Old", slug="old")
		self.new = Organization.objects.create(name="New", slug="new")
		self.empty = Organization.objects.create(name="Empty", slug="empty")
		self.superuser = User.objects.create_superuser("root", "root@example.com", "x")

	def fill_own(self, org):
		"""One or more of each object that points at the organisation itself."""
		site = Site.objects.create(domain=f"{org.slug}.example.com", name=org.slug)
		OrganizationSite.objects.create(organization=org, site=site, is_default=True)
		OrganizationCredentials.objects.create(organization=org)
		for number in range(2):
			member = OrganizationUser.objects.create(
				organization=org,
				user=User.objects.create_user(f"{org.slug}-{number}"),
			)
		# Reached twice: from the organisation and from the member.
		OrganizationOwner.objects.create(organization=org, organization_user=member)
		scheme = APIAccessScheme.objects.create(organization=org, client_name="Client")
		APIAccessSchemeLog.objects.create(api_access_scheme=scheme, ip_addr="127.0.0.1", http_code=200)
		article = Articles.objects.create(title="Own", link=f"https://{org.slug}.test/own")
		trial = Trials.objects.create(title="Own", link=f"https://{org.slug}.test/own-trial")
		TrialOrgContent.objects.create(trial=trial, organization=org, takeaways="T")
		# History written through the API key points at it, and is unlinked.
		article.history.update(api_access_scheme=scheme)
		subscriber = Subscribers.objects.create(
			first_name="S", last_name="S", email=f"s@{org.slug}.example.com"
		)
		SuppressionEvent.objects.create(
			subscriber=subscriber, source_organization=org, changed_at=timezone.now()
		)
		return site

	def fill_team(self, org, name="Team", active=True):
		"""A team with content, some of it reached through several relations."""
		slug = f"{org.slug}-{name.lower()}"
		team = Team.objects.create(organization=org, name=name, slug=slug)
		team.members.add(self.superuser)
		subjects = [
			Subject.objects.create(team=team, subject_name=f"{slug} {n}", subject_slug=f"{slug}-{n}")
			for n in range(3)
		]
		source = Sources.objects.create(team=team, subject=subjects[0], name=slug)
		category = TeamCategory.objects.create(
			team=team, category_name=slug, category_slug=slug
		)
		category.subjects.add(*subjects)
		article = Articles.objects.create(title=slug, link=f"https://{slug}.test/")
		article.teams.add(team)
		article.subjects.add(*subjects)
		article.sources.add(source)
		trial = Trials.objects.create(title=slug, link=f"https://{slug}.test/trial")
		trial.teams.add(team)
		ArticleSubjectRelevance.objects.create(
			article=article, subject=subjects[0], is_relevant=True
		)
		MLPredictions.objects.create(
			article=article, subject=subjects[0], algorithm="pubmed_bert", model_version="1"
		)
		# Reached through the team and through the subject.
		PredictionRunLog.objects.create(
			team=team,
			subject=subjects[0],
			algorithm="pubmed_bert",
			model_version="1",
			run_type="train",
			triggered_by="test",
		)
		if not active:
			team.delete()
		return team

	def assertMatchesCollector(self, org):
		footprint = organization_footprint(org)
		deleted, updated = collected(org)
		rows = footprint.own + footprint.through_teams
		counted_deleted, counted_updated = defaultdict(int), defaultdict(int)
		for row in rows:
			if row.effect == DELETED:
				counted_deleted[row.model] += row.count
			elif row.effect == UNLINKED:
				counted_updated[row.model, row.field.name] += row.count
		self.assertEqual(counted_deleted, {m: len(pks) for m, pks in deleted.items()})
		self.assertEqual(counted_updated, {k: len(pks) for k, pks in updated.items()})
		return footprint

	def by_model(self, rows, effect=DELETED):
		return {row.model: row.count for row in rows if row.effect == effect}


class FootprintTests(FootprintTestCase):
	def test_empty_organisation(self):
		footprint = self.assertMatchesCollector(self.empty)
		self.assertTrue(footprint.is_empty)
		# Only the settings row every organisation is created with.
		self.assertEqual([row.count for row in footprint.own], [1])
		self.assertEqual(direct_counts([self.empty.pk])[self.empty.pk].by_model, {})

	def test_team_still_in_it(self):
		self.fill_own(self.old)
		team = self.fill_team(self.old)
		self.fill_team(self.new)
		footprint = self.assertMatchesCollector(self.old)
		through = self.by_model(footprint.through_teams)
		self.assertEqual(through[Team], 1)
		self.assertEqual(through[Subject], 3)
		self.assertEqual(through[PredictionRunLog], 1)
		self.assertEqual(through[Articles.subjects.through], 3)
		self.assertNotIn(Articles, through)
		self.assertEqual(self.by_model(footprint.own)[OrganizationOwner], 1)
		self.assertEqual(footprint.through_teams[0].lookup, {"organization__id__exact": self.old.pk})
		self.assertEqual(direct_counts([self.old.pk])[self.old.pk].of("gregory.Team"), 1)
		self.assertTrue(Team.objects.filter(pk=team.pk).exists())

	def test_leftovers_after_the_team_moved(self):
		self.fill_own(self.old)
		team = self.fill_team(self.old)
		team.organization = self.new
		team.save()

		footprint = self.assertMatchesCollector(self.old)
		self.assertEqual(footprint.through_teams, [])
		self.assertFalse(footprint.is_empty)
		own = self.by_model(footprint.own)
		self.assertEqual(own[OrganizationUser], 2)
		self.assertEqual(own[OrganizationCredentials], 1)
		self.assertEqual(own[APIAccessScheme], 1)
		self.assertEqual(own[APIAccessSchemeLog], 1)
		self.assertEqual(own[TrialOrgContent], 1)
		unlinked = self.by_model(footprint.own, UNLINKED)
		self.assertEqual(unlinked[SuppressionEvent], 1)
		self.assertEqual(unlinked[Articles.history.model], 1)
		self.assertEqual(
			self.by_model(footprint.own, KEPT), {TrialOrgContent.history.model: 1}
		)
		counts = direct_counts([self.old.pk])[self.old.pk]
		self.assertEqual(
			counts.by_model,
			{
				OrganizationUser: 2,
				OrganizationOwner: 1,
				OrganizationSite: 1,
				OrganizationCredentials: 1,
				APIAccessScheme: 1,
				TrialOrgContent: 1,
				SuppressionEvent: 1,
			},
		)
		# The team's content is now the new organisation's.
		self.assertEqual(
			self.by_model(self.assertMatchesCollector(self.new).through_teams)[Subject], 3
		)

		self.old.delete()
		self.assertTrue(Team.objects.filter(pk=team.pk).exists())
		self.assertEqual(team.subjects.count(), 3)

	def test_inactive_teams_are_counted(self):
		self.fill_team(self.old, active=False)
		self.assertEqual(self.old.teams.count(), 0)
		footprint = self.assertMatchesCollector(self.old)
		self.assertEqual(footprint.through_teams[0].model, Team)
		self.assertEqual(footprint.through_teams[0].inactive, 1)
		counts = direct_counts([self.old.pk])[self.old.pk]
		self.assertEqual((counts.of("gregory.Team"), counts.inactive_teams), (1, 1))

	def test_announcement_blocks_the_delete(self):
		self.fill_own(self.old)
		team = self.fill_team(self.old)
		mailing = Lists.objects.create(list_name="L", team=team)
		subscriber = Subscribers.objects.get()
		ListSubscription.objects.create(list=mailing, subscriber=subscriber)
		announcement = Announcement.objects.create(
			subject="A", body="B", organization=self.old
		)
		announcement.lists.add(mailing)

		footprint = organization_footprint(self.old)
		self.assertEqual(self.by_model(footprint.own, BLOCKS), {Announcement: 1})
		counts = direct_counts([self.old.pk])[self.old.pk]
		self.assertEqual(counts.of("subscriptions.Announcement"), 1)
		self.assertEqual(counts.lists, 1)
		with self.assertRaises(ProtectedError):
			self.old.delete()

		announcement.organization = self.new
		announcement.save()
		footprint = self.assertMatchesCollector(self.old)
		self.assertEqual(self.by_model(footprint.own, BLOCKS), {})
		self.assertEqual(self.by_model(footprint.through_teams)[ListSubscription], 1)

	def test_large_parents_fall_back_to_subqueries(self):
		self.fill_own(self.old)
		self.fill_team(self.old)
		with patch("gregory.services.organization_footprint.MAX_LITERAL_IDS", 0):
			self.assertMatchesCollector(self.old)


class RelationGuardTests(TestCase):
	"""Fail when a new model needs a decision, instead of miscounting it."""

	def test_every_on_delete_is_understood(self):
		order, _ = cascade_order(incoming_fields(Organization))
		known = {CASCADE, PROTECT, RESTRICT, DO_NOTHING, SET_NULL, forget_source}
		for model in (Organization, *order):
			for field in incoming_fields(model):
				with self.subTest(field=str(field)):
					self.assertIn(field.remote_field.on_delete, known)
			# Generic relations cascade too, and are not followed.
			self.assertFalse(
				[f for f in model._meta.private_fields if hasattr(f, "bulk_related_objects")]
			)
			self.assertFalse(model._meta.parents)

	def test_shared_content_is_never_deleted(self):
		# The page says so.
		order, _ = cascade_order(incoming_fields(Organization))
		self.assertFalse({Articles, Trials, Patents} & set(order))


class OrganizationAdminPageTests(FootprintTestCase):
	def setUp(self):
		super().setUp()
		self.client.force_login(self.superuser)

	def change_url(self, org):
		return reverse("admin:organizations_organization_change", args=[org.pk])

	def cells(self, page, org):
		"""{column: text} of one organisation's row on the list page."""
		admin = page.context["cl"].model_admin
		obj = next(o for o in page.context["cl"].result_list if o.pk == org.pk)
		return {
			name: strip_tags(str(getattr(admin, name)(obj)))
			for name in admin.list_display
			if hasattr(admin, name)
		}

	def test_list_page_has_a_column_per_type(self):
		self.fill_own(self.old)
		self.fill_team(self.old, name="Gone", active=False)
		team = self.fill_team(self.old)
		Lists.objects.create(list_name="L", team=team)
		Announcement.objects.create(subject="A", body="B", organization=self.old)
		self.fill_own(self.new)
		page = self.client.get(LIST_URL)
		self.assertEqual(
			self.cells(page, self.old),
			{
				"users_count": "2",
				"teams_count": "2 (1 inactive)",
				"lists_count": "1",
				"announcements_count": "1",
				"sites_count": "1",
				"api_keys_count": "1",
				"credentials_count": "1",
				"other_objects": self.cells(page, self.new)["other_objects"],
			},
		)
		# Models without a column are named, not dropped.
		for name in ("1 trial org content", "1 suppression event", "1 organization owner"):
			self.assertIn(name, self.cells(page, self.new)["other_objects"])
		self.assertEqual(set(self.cells(page, self.empty).values()), {"0"})

	def test_list_page_queries_do_not_grow_with_the_rows(self):
		self.client.get(LIST_URL)  # fills Django's content type and site caches
		with CaptureQueriesContext(connection) as few:
			self.client.get(LIST_URL)
		for number in range(10):
			org = Organization.objects.create(name=f"Org {number}", slug=f"org-{number}")
			self.fill_own(org)
			self.fill_team(org)
		with CaptureQueriesContext(connection) as many:
			self.client.get(LIST_URL)
		self.assertEqual(len(many), len(few))
		# One per model pointing at Organization, plus the page's own.
		self.assertLess(len(many), 25)

	def test_change_page_says_an_empty_organisation_is_safe(self):
		page = self.client.get(self.change_url(self.empty))
		self.assertContains(page, "Nothing is left.")
		self.assertContains(page, "created with every organisation")

	def test_change_page_lists_leftovers_and_blockers(self):
		self.fill_own(self.old)
		page = self.client.get(self.change_url(self.old))
		self.assertContains(page, "It has no teams, but the objects below")
		self.assertContains(page, "lose their link to it: 1 suppression event")
		# Collapsed, and after everything else on the page.
		html = page.content.decode()
		self.assertIn("<details>", html[html.index('id="org-footprint"') :])
		self.assertGreater(
			html.index('id="org-footprint"'), html.rindex('class="js-inline-admin-formset')
		)
		Announcement.objects.create(subject="A", body="B", organization=self.old)
		page = self.client.get(self.change_url(self.old))
		self.assertContains(page, "Cannot be deleted yet: blocked by 1 announcement.")

	def test_add_page_has_no_breakdown(self):
		page = self.client.get(reverse("admin:organizations_organization_add"))
		self.assertEqual(page.status_code, 200)
		self.assertNotContains(page, "What belongs to this organisation")

	def test_links_open_a_list_of_the_same_rows(self):
		self.fill_own(self.old)
		team = self.fill_team(self.old)
		self.fill_own(self.new)
		self.fill_team(self.new)
		mailing = Lists.objects.create(list_name="L", team=team)
		ListSubscription.objects.create(
			list=mailing, subscriber=Subscribers.objects.first()
		)
		page = self.client.get(self.change_url(self.old))
		rows = [
			row
			for context in page.context
			if context and "rows" in context
			for row in (context["rows"] or [])
			if isinstance(row, dict) and row.get("url")
		]
		linked = {row["label"]: row for row in rows}
		self.assertGreater(len(linked), 8)
		for label, row in linked.items():
			with self.subTest(label=label, url=row["url"]):
				listing = self.client.get(row["url"])
				self.assertEqual(listing.status_code, 200)
				self.assertTrue(urlsplit(row["url"]).query)
				self.assertEqual(
					f"{listing.context['cl'].result_count:,}", row["count"]
				)

	def test_staff_see_counts_of_their_own_organisations_only(self):
		self.fill_own(self.old)
		self.fill_own(self.new)
		staff = User.objects.create_user("staff", is_staff=True)
		staff.user_permissions.add(
			Permission.objects.get(
				codename="view_organization", content_type__app_label="organizations"
			)
		)
		OrganizationUser.objects.create(organization=self.old, user=staff)
		self.client.force_login(staff)

		page = self.client.get(LIST_URL)
		shown = {
			obj.pk
			for obj in page.context["cl"].result_list
			if hasattr(obj, "footprint_counts")
		}
		self.assertEqual(shown, {self.old.pk})

		own = self.client.get(self.change_url(self.old))
		self.assertContains(own, "What belongs to this organisation")
		# No link to a list this user may not open.
		self.assertNotContains(own, "/admin/api/apiaccessscheme/?")
		other = self.client.get(self.change_url(self.new))
		self.assertEqual(other.status_code, 200)
		self.assertNotContains(other, "What belongs to this organisation")
