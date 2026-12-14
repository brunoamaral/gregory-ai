"""
created_at / updated_at / created_at_estimated on Sources, Subject, TeamCategory, Team,
Lab and Sponsor: set on create, moved by save(), left alone by QuerySet.update(), kept
out of the history tables, and moved by the save(update_fields=...) call sites.
"""

from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from api.tests.test_editor_categories import CategoryFixture
from gregory.models import (
	Authors,
	Lab,
	Sources,
	Sponsor,
	Subject,
	Team,
	TeamCategory,
	Trials,
)
from gregory.services.team_reassignment import reassign_team
from gregory.utils import patent_applicants
from gregory.utils.sponsor_merge import merge_sponsors
from mcpauth.tests.helpers import make_org

LONG_AGO = timezone.now() - timedelta(days=400)
MODELS_WITH_HISTORY = [Sources, Subject, TeamCategory, Lab]
ALL_MODELS = [Sources, Subject, TeamCategory, Lab, Sponsor, Team]


def _factories():
	"""One factory per model; each returns a saved row."""
	org = make_org("Dates Org")
	team = Team.objects.create(organization=org, name="Dates team", slug="dates-team")
	subject = Subject.objects.create(team=team, subject_name="Dates", subject_slug="dates")
	head = Authors.objects.create(given_name="Ada", family_name="Lovelace")
	return {
		Sources: lambda: Sources.objects.create(
			team=team, subject=subject, name="Feed", link="https://dates.test/feed", source_for="articles"
		),
		Subject: lambda: Subject.objects.create(team=team, subject_name="Other", subject_slug="other"),
		TeamCategory: lambda: TeamCategory.objects.create(team=team, category_name="Cat"),
		Lab: lambda: Lab.objects.create(head=head),
		Sponsor: lambda: Sponsor.objects.create(name="Dates Sponsor", slug="dates-sponsor"),
		Team: lambda: Team.objects.create(organization=org, name="Second", slug="second"),
	}


class RecordDatesColumnsTest(TestCase):
	def setUp(self):
		self.factories = _factories()

	def test_new_row_gets_both_dates_and_is_not_estimated(self):
		for model in ALL_MODELS:
			with self.subTest(model=model.__name__):
				row = self.factories[model]()
				row.refresh_from_db()
				self.assertIsNotNone(row.created_at)
				self.assertIsNotNone(row.updated_at)
				self.assertFalse(row.created_at_estimated)

	def test_save_moves_updated_at_but_not_created_at(self):
		for model in ALL_MODELS:
			with self.subTest(model=model.__name__):
				row = self.factories[model]()
				created = row.created_at
				model.objects.filter(pk=row.pk).update(updated_at=LONG_AGO)
				row.refresh_from_db()
				row.save()
				row.refresh_from_db()
				self.assertGreater(row.updated_at, LONG_AGO + timedelta(days=300))
				self.assertEqual(row.created_at, created)

	def test_queryset_update_leaves_updated_at_alone(self):
		for model in ALL_MODELS:
			with self.subTest(model=model.__name__):
				row = self.factories[model]()
				model.objects.filter(pk=row.pk).update(updated_at=LONG_AGO)
				model.objects.filter(pk=row.pk).update(created_at_estimated=True)
				row.refresh_from_db()
				self.assertEqual(row.updated_at, LONG_AGO)

	def test_history_tables_have_no_date_columns(self):
		for model in MODELS_WITH_HISTORY:
			names = {f.name for f in model.history.model._meta.get_fields()}
			for column in ("created_at", "updated_at", "created_at_estimated"):
				with self.subTest(model=model.__name__, column=column):
					self.assertNotIn(column, names)

	def test_changing_only_the_dates_adds_no_history_row(self):
		for model in MODELS_WITH_HISTORY:
			with self.subTest(model=model.__name__):
				row = self.factories[model]()
				before = model.history.filter(**{model._meta.pk.name: row.pk}).count()
				model.objects.filter(pk=row.pk).update(created_at=LONG_AGO)
				self.assertEqual(
					model.history.filter(**{model._meta.pk.name: row.pk}).count(), before
				)


class UpdateFieldsCallSitesTest(TestCase):
	"""Each save(update_fields=[...]) on one of the six models must list updated_at."""

	def test_team_soft_delete(self):
		org = make_org("Soft Org")
		team = Team.objects.create(organization=org, name="Soft", slug="soft")
		Team.all_objects.filter(pk=team.pk).update(updated_at=LONG_AGO)
		team.refresh_from_db()
		team.delete()
		fresh = Team.all_objects.get(pk=team.pk)
		self.assertFalse(fresh.is_active)
		self.assertGreater(fresh.updated_at, LONG_AGO + timedelta(days=300))

	def test_reassign_team_moves_subject(self):
		org = make_org("Move Org")
		a = Team.objects.create(organization=org, name="A", slug="a")
		b = Team.objects.create(organization=org, name="B", slug="b")
		moved = Subject.objects.create(team=a, subject_name="Moved", subject_slug="moved")
		Subject.objects.filter(pk=moved.pk).update(updated_at=LONG_AGO)

		reassign_team(a, b)

		moved.refresh_from_db()
		self.assertEqual(moved.team_id, b.pk)
		self.assertGreater(moved.updated_at, LONG_AGO + timedelta(days=300))

	def test_reassign_team_renames_conflicting_subject(self):
		org = make_org("Rename Org")
		a = Team.objects.create(organization=org, name="A", slug="a")
		b = Team.objects.create(organization=org, name="B", slug="b")
		Subject.objects.create(team=b, subject_name="MS", subject_slug="ms")
		clash = Subject.objects.create(team=a, subject_name="MS", subject_slug="ms")
		Subject.objects.filter(pk=clash.pk).update(updated_at=LONG_AGO)

		reassign_team(a, b, conflict="rename")

		clash.refresh_from_db()
		self.assertNotEqual(clash.subject_slug, "ms")
		self.assertGreater(clash.updated_at, LONG_AGO + timedelta(days=300))

	def test_sponsor_type_from_trial(self):
		from gregory.models import _update_sponsor_type_from_trial

		sponsor = Sponsor.objects.create(name="Some Sponsor", slug="some-sponsor")
		Sponsor.objects.filter(pk=sponsor.pk).update(updated_at=LONG_AGO)
		sponsor.refresh_from_db()
		trial = Trials(title="t", link="https://x.test/t", lead_sponsor_class="INDUSTRY")

		_update_sponsor_type_from_trial(sponsor, trial)

		sponsor.refresh_from_db()
		self.assertEqual(sponsor.sponsor_type, "industry")
		self.assertGreater(sponsor.updated_at, LONG_AGO + timedelta(days=300))

	def test_sponsor_type_from_patent_applicant_rules(self):
		sponsor = Sponsor.objects.create(name="Acme University Hospital", slug="acme-uh")
		Sponsor.objects.filter(pk=sponsor.pk).update(updated_at=LONG_AGO)
		sponsor.refresh_from_db()

		patent_applicants._apply_rules_type(sponsor)

		sponsor.refresh_from_db()
		self.assertTrue(sponsor.sponsor_type)
		self.assertGreater(sponsor.updated_at, LONG_AGO + timedelta(days=300))

	def test_sync_sponsor_seeds_corrects_a_type(self):
		sponsor = Sponsor.objects.create(
			name="Novartis", slug="novartis", sponsor_type="academic_medical", sponsor_type_source="rules"
		)
		Sponsor.objects.filter(pk=sponsor.pk).update(updated_at=LONG_AGO)

		call_command("sync_sponsor_seeds", stdout=StringIO())

		sponsor.refresh_from_db()
		self.assertEqual(sponsor.sponsor_type, "industry")
		self.assertGreater(sponsor.updated_at, LONG_AGO + timedelta(days=300))

	def test_merge_sponsors_carries_a_type_over(self):
		target = Sponsor.objects.create(name="Target", slug="target")
		source = Sponsor.objects.create(
			name="Source", slug="source", sponsor_type="industry", sponsor_type_source="rules"
		)
		Sponsor.objects.filter(pk=target.pk).update(updated_at=LONG_AGO)
		target.refresh_from_db()

		merge_sponsors(target, [source])

		target.refresh_from_db()
		self.assertEqual(target.sponsor_type, "industry")
		self.assertGreater(target.updated_at, LONG_AGO + timedelta(days=300))


class EditorCategoryUpdateDatesTest(CategoryFixture):
	def test_editing_a_category_through_the_editor_api_moves_updated_at(self):
		TeamCategory.objects.filter(pk=self.cat_a.pk).update(updated_at=LONG_AGO)

		response = self.send("patch", f"/editor/categories/{self.cat_a.pk}/", {"category_exclude_terms": ["mouse"]})

		self.assertEqual(response.status_code, 200, response.content)
		self.cat_a.refresh_from_db()
		self.assertGreater(self.cat_a.updated_at, LONG_AGO + timedelta(days=300))
