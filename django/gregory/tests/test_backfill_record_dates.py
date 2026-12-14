"""
backfill_record_dates: the estimate rules, dry run, report, re-runs and --overwrite-estimates.

History dates are set directly with QuerySet.update() on the historical rows. The model
tests pin "tracking start" with a baseline article whose first history row sits at T0.
"""

import csv
import os
import tempfile
from datetime import datetime, timedelta, timezone as dt_timezone
from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase

from gregory.management.commands.backfill_record_dates import SPONSOR_MIGRATION
from gregory.models import (
	ArticleCategoryAssignment,
	Articles,
	Authors,
	Lab,
	Sources,
	Sponsor,
	Subject,
	Team,
	TeamCategory,
	Trials,
)
from mcpauth.tests.helpers import make_org

T0 = datetime(2026, 1, 1, 12, tzinfo=dt_timezone.utc)
DAY = timedelta(days=1)

FIELDS = ("created_at", "created_at_estimated", "updated_at")


def run(*args, **kwargs):
	out = StringIO()
	call_command("backfill_record_dates", *args, stdout=out, **kwargs)
	return out.getvalue()


def state(model, pk):
	return model.objects.values_list(*FIELDS).get(pk=pk)


class BackfillBase(TestCase):
	def setUp(self):
		self.org = make_org("Backfill Org")
		self.team = Team.objects.create(organization=self.org, name="BF", slug="bf")
		self.subject = Subject.objects.create(team=self.team, subject_name="BF", subject_slug="bf")

	# -- builders -------------------------------------------------------------

	def source(self, name="S"):
		return Sources.objects.create(
			team=self.team, subject=self.subject, name=name,
			link=f"https://bf.test/{name}", source_for="articles",
		)

	def blank(self, model, pk, forget_history=True):
		"""Make a row look like one that predates the columns."""
		model.objects.filter(pk=pk).update(created_at=None, updated_at=None, created_at_estimated=False)
		if forget_history:
			model.history.filter(**{model._meta.pk.name: pk}).delete()

	def article(self, title, *, sources=(), subjects=(), history_at=None, discovered=None):
		art = Articles.objects.create(title=title, link=f"https://bf.test/a/{title}")
		if sources:
			art.sources.set(sources)
		if subjects:
			art.subjects.set(subjects)
		if history_at is not None:
			Articles.history.filter(article_id=art.pk).update(history_date=history_at)
		if discovered is not None:
			Articles.objects.filter(pk=art.pk).update(discovery_date=discovered)
		return art

	def baseline(self):
		"""Link tracking began at T0: one article, linked to a throwaway source."""
		other = Sources.objects.create(
			team=self.team, name="Base", link="https://bf.test/base", source_for="articles"
		)
		self.blank(Sources, other.pk)
		return self.article("baseline", sources=[other], history_at=T0)


class SourceRulesTest(BackfillBase):
	def test_recorded_creation_wins_and_is_not_estimated(self):
		src = self.source()
		Sources.history.filter(source_id=src.pk).update(history_date=T0 + 5 * DAY)
		Sources.objects.filter(pk=src.pk).update(created_at=None, updated_at=None)
		self.baseline()
		self.article("late", sources=[src], history_at=T0 + 9 * DAY)

		run("--apply", "--model", "Sources")

		created, estimated, updated = state(Sources, src.pk)
		self.assertEqual(created, T0 + 5 * DAY)
		self.assertFalse(estimated)
		self.assertEqual(updated, T0 + 5 * DAY)

	def test_link_more_than_24h_after_tracking_start_is_used(self):
		self.baseline()
		src = self.source()
		self.blank(Sources, src.pk)
		self.article("linked", sources=[src], history_at=T0 + 3 * DAY)

		run("--apply", "--model", "Sources")

		created, estimated, updated = state(Sources, src.pk)
		self.assertEqual(created, T0 + 3 * DAY)
		self.assertTrue(estimated)
		self.assertIsNone(updated)

	def test_link_inside_first_24_hours_falls_through_to_the_capped_fallback(self):
		self.baseline()
		src = self.source()
		self.blank(Sources, src.pk)
		self.article(
			"early", sources=[src], history_at=T0 + timedelta(hours=2), discovered=T0 + 10 * DAY
		)

		run("--apply", "--model", "Sources")

		created, estimated, _ = state(Sources, src.pk)
		# Discovery is after tracking began, so the fallback is capped at T0.
		self.assertEqual(created, T0)
		self.assertTrue(estimated)

	def test_fallback_uses_an_earlier_discovery_date_as_is(self):
		self.baseline()
		src = self.source()
		self.blank(Sources, src.pk)
		self.article(
			"old", sources=[src], history_at=T0 + timedelta(hours=1), discovered=T0 - 200 * DAY
		)

		run("--apply", "--model", "Sources")

		self.assertEqual(state(Sources, src.pk)[0], T0 - 200 * DAY)

	def test_estimate_is_pulled_back_to_the_rows_own_first_history(self):
		src = self.source()
		# Its own history only starts at T0 + 2 days, as an edit.
		Sources.history.filter(source_id=src.pk).update(history_date=T0 + 2 * DAY, history_type="~")
		Sources.objects.filter(pk=src.pk).update(created_at=None, updated_at=None)
		self.baseline()
		self.article("later", sources=[src], history_at=T0 + 10 * DAY)

		run("--apply", "--model", "Sources")

		created, estimated, updated = state(Sources, src.pk)
		self.assertEqual(created, T0 + 2 * DAY)
		self.assertTrue(estimated)
		self.assertEqual(updated, T0 + 2 * DAY)

	def test_no_evidence_stays_empty(self):
		src = self.source()
		self.blank(Sources, src.pk)

		output = run("--apply", "--model", "Sources")

		self.assertEqual(state(Sources, src.pk), (None, False, None))
		self.assertIn("empty=1", output)


class OtherModelRulesTest(BackfillBase):
	def test_subject_link_in_article_history(self):
		self.baseline()
		subject = Subject.objects.create(team=self.team, subject_name="New", subject_slug="new")
		self.blank(Subject, subject.pk)
		self.article("on-subject", subjects=[subject], history_at=T0 + 4 * DAY)

		run("--apply", "--model", "Subject")

		created, estimated, _ = state(Subject, subject.pk)
		self.assertEqual(created, T0 + 4 * DAY)
		self.assertTrue(estimated)

	def test_category_link_in_assignment_history_and_no_evidence(self):
		self.baseline()
		ArticleCategoryAssignment.history.update(history_date=T0)
		linked = TeamCategory.objects.create(team=self.team, category_name="Linked")
		bare = TeamCategory.objects.create(team=self.team, category_name="Bare")
		self.blank(TeamCategory, linked.pk)
		self.blank(TeamCategory, bare.pk)
		art = self.article("cat", history_at=T0)
		ArticleCategoryAssignment.objects.create(articles=art, teamcategory=linked)
		# The tracking start is the earliest assignment row in the table.
		early = TeamCategory.objects.create(team=self.team, category_name="Early")
		ArticleCategoryAssignment.objects.create(articles=art, teamcategory=early)
		ArticleCategoryAssignment.history.filter(teamcategory_id=early.pk).update(history_date=T0)
		ArticleCategoryAssignment.history.filter(teamcategory_id=linked.pk).update(
			history_date=T0 + 6 * DAY
		)

		run("--apply", "--model", "TeamCategory")

		self.assertEqual(state(TeamCategory, linked.pk)[:2], (T0 + 6 * DAY, True))
		self.assertEqual(state(TeamCategory, bare.pk), (None, False, None))

	def test_lab_uses_its_own_history_only(self):
		recorded = Lab.objects.create(head=Authors.objects.create(given_name="A", family_name="B"))
		bare = Lab.objects.create(head=Authors.objects.create(given_name="C", family_name="D"))
		Lab.history.filter(id=recorded.pk).update(history_date=T0)
		self.blank(Lab, recorded.pk, forget_history=False)
		self.blank(Lab, bare.pk)

		run("--apply", "--model", "Lab")

		self.assertEqual(state(Lab, recorded.pk)[:2], (T0, False))
		self.assertEqual(state(Lab, bare.pk), (None, False, None))

	def test_sponsor_link_in_trial_history(self):
		self._set_sponsor_migration_time(None)
		sponsor = Sponsor.objects.create(name="Spons", slug="spons")
		bare = Sponsor.objects.create(name="Spons2", slug="spons2")
		Sponsor.objects.all().update(created_at=None, updated_at=None)
		trial = Trials.objects.create(title="t", link="https://bf.test/t")
		# Tracking starts at T0 with no sponsor; a later row names the sponsor.
		Trials.history.filter(trial_id=trial.pk).update(history_date=T0)
		later = Trials.history.get(trial_id=trial.pk)
		later.pk = None
		later.history_id = None
		later.history_type = "~"
		later.history_date = T0 + 7 * DAY
		later.primary_sponsor_normalized_id = sponsor.pk
		later.save()

		run("--apply", "--model", "Sponsor")

		self.assertEqual(state(Sponsor, sponsor.pk)[:2], (T0 + 7 * DAY, True))
		# With no migration row to fall back on, a sponsor no trial names has no evidence.
		self.assertIsNone(state(Sponsor, bare.pk)[0])

	def _set_sponsor_migration_time(self, applied):
		recorder = MigrationRecorder(connection)
		recorder.ensure_schema()
		recorder.migration_qs.filter(app="gregory", name=SPONSOR_MIGRATION).delete()
		if applied is not None:
			recorder.migration_qs.create(app="gregory", name=SPONSOR_MIGRATION, applied=applied)

	def test_sponsor_fallback_is_the_migration_time(self):
		applied = datetime(2026, 3, 3, 3, tzinfo=dt_timezone.utc)
		self._set_sponsor_migration_time(applied)
		sponsor = Sponsor.objects.create(name="Plain", slug="plain")
		Sponsor.objects.filter(pk=sponsor.pk).update(created_at=None, updated_at=None)

		run("--apply", "--model", "Sponsor")

		self.assertEqual(state(Sponsor, sponsor.pk)[:2], (applied, True))

	def test_sponsor_without_migration_row_has_no_evidence(self):
		self._set_sponsor_migration_time(None)
		sponsor = Sponsor.objects.create(name="Plain", slug="plain")
		Sponsor.objects.filter(pk=sponsor.pk).update(created_at=None, updated_at=None)

		run("--apply", "--model", "Sponsor")

		self.assertEqual(state(Sponsor, sponsor.pk), (None, False, None))

	def test_team_takes_the_earliest_date_of_its_children(self):
		team = Team.objects.create(organization=self.org, name="Kids", slug="kids")
		Team.objects.filter(pk=team.pk).update(created_at=None, updated_at=None)
		src = Sources.objects.create(team=team, name="K", link="https://bf.test/k", source_for="articles")
		cat = TeamCategory.objects.create(team=team, category_name="Kc")
		Sources.history.filter(source_id=src.pk).update(history_date=T0 + 8 * DAY)
		TeamCategory.history.filter(id=cat.pk).update(history_date=T0 + 3 * DAY)
		Sources.objects.filter(pk=src.pk).update(created_at=None, updated_at=None)
		TeamCategory.objects.filter(pk=cat.pk).update(created_at=None, updated_at=None)

		run("--apply")

		self.assertEqual(state(Team, team.pk)[:2], (T0 + 3 * DAY, True))
		# A team with no children stays empty.
		lonely = Team.objects.create(organization=self.org, name="Lonely", slug="lonely")
		Team.objects.filter(pk=lonely.pk).update(created_at=None)
		run("--apply", "--model", "Team")
		self.assertIsNone(state(Team, lonely.pk)[0])


class CommandBehaviourTest(BackfillBase):
	def setUp(self):
		super().setUp()
		self.baseline()
		self.src = self.source("Cmd")
		self.blank(Sources, self.src.pk)
		self.article("cmd", sources=[self.src], history_at=T0 + 3 * DAY)
		self.recorded = self.source("Rec")
		Sources.history.filter(source_id=self.recorded.pk).update(history_date=T0 + DAY)
		Sources.objects.filter(pk=self.recorded.pk).update(created_at=None, updated_at=None)

	def test_dry_run_writes_nothing_and_creates_no_history(self):
		history_before = Sources.history.count()
		before = state(Sources, self.src.pk)

		output = run("--model", "Sources")

		self.assertEqual(state(Sources, self.src.pk), before)
		self.assertIsNone(before[0])
		self.assertEqual(Sources.history.count(), history_before)
		self.assertIn("Dry run", output)

	def test_apply_creates_no_history_rows(self):
		history_before = Sources.history.count()
		run("--apply", "--model", "Sources")
		self.assertEqual(Sources.history.count(), history_before)
		self.assertIsNotNone(state(Sources, self.src.pk)[0])

	def test_report_has_one_line_per_row_with_the_rule(self):
		with tempfile.TemporaryDirectory() as tmp:
			path = os.path.join(tmp, "report.csv")
			run("--report", path, "--model", "Sources")
			with open(path, newline="") as handle:
				rows = list(csv.DictReader(handle))
		self.assertEqual(len(rows), Sources.objects.count())
		by_id = {row["id"]: row for row in rows}
		linked = by_id[str(self.src.pk)]
		self.assertEqual(linked["rule"], "link_history")
		self.assertEqual(linked["estimated"], "True")
		self.assertEqual(linked["action"], "fill")
		self.assertEqual(by_id[str(self.recorded.pk)]["rule"], "recorded")
		self.assertEqual(by_id[str(self.recorded.pk)]["estimated"], "False")

	def test_running_again_is_a_no_op(self):
		run("--apply")
		first = {m: list(m.objects.order_by("pk").values_list("pk", *FIELDS)) for m in (Sources, Subject, Team)}
		output = run("--apply")
		second = {m: list(m.objects.order_by("pk").values_list("pk", *FIELDS)) for m in (Sources, Subject, Team)}
		self.assertEqual(first, second)
		self.assertIn("recorded=0", output)

	def test_rows_created_after_the_migration_are_never_touched(self):
		fresh = self.source("Fresh")
		before = state(Sources, fresh.pk)
		run("--apply", "--overwrite-estimates")
		self.assertEqual(state(Sources, fresh.pk), before)

	def test_overwrite_estimates_recomputes_estimates_but_not_recorded_dates(self):
		run("--apply", "--model", "Sources")
		Sources.objects.filter(pk=self.src.pk).update(created_at=T0 - 90 * DAY, created_at_estimated=True)
		Sources.objects.filter(pk=self.recorded.pk).update(created_at=T0 - 90 * DAY, created_at_estimated=False)

		run("--apply", "--model", "Sources")
		self.assertEqual(state(Sources, self.src.pk)[0], T0 - 90 * DAY)

		run("--apply", "--model", "Sources", "--overwrite-estimates")
		self.assertEqual(state(Sources, self.src.pk)[:2], (T0 + 3 * DAY, True))
		self.assertEqual(state(Sources, self.recorded.pk)[:2], (T0 - 90 * DAY, False))

	def test_updated_at_is_the_latest_own_history_row_and_only_set_when_empty(self):
		Sources.history.filter(source_id=self.recorded.pk).update(history_date=T0 + DAY)
		extra = Sources.history.filter(source_id=self.recorded.pk).first()
		extra.pk = None
		extra.history_id = None
		extra.history_type = "~"
		extra.history_date = T0 + 20 * DAY
		extra.save()

		run("--apply", "--model", "Sources")
		self.assertEqual(state(Sources, self.recorded.pk)[2], T0 + 20 * DAY)

		Sources.objects.filter(pk=self.recorded.pk).update(updated_at=T0 + 30 * DAY)
		run("--apply", "--model", "Sources")
		self.assertEqual(state(Sources, self.recorded.pk)[2], T0 + 30 * DAY)
