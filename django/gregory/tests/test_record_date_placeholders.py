"""Migration 0143 clears the dates 0142's AddField stamped on rows that already existed."""

import importlib
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace

from django.apps import apps
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase

from gregory.models import Sponsor, Subject, Team
from mcpauth.tests.helpers import make_org

migration = importlib.import_module("gregory.migrations.0143_clear_record_date_placeholders")

APPLIED = datetime(2026, 12, 14, 23, 58, tzinfo=dt_timezone.utc)
STAMP = APPLIED - timedelta(seconds=2)
LATER = APPLIED + timedelta(hours=3)


def dates(model, pk):
	return model._base_manager.filter(pk=pk).values_list(
		"created_at", "created_at_estimated", "updated_at"
	).get()


class ClearPlaceholdersTest(TestCase):
	def setUp(self):
		recorder = MigrationRecorder(connection)
		recorder.ensure_schema()
		recorder.migration_qs.filter(app="gregory", name=migration.RECORD_DATES_MIGRATION).delete()
		recorder.migration_qs.create(app="gregory", name=migration.RECORD_DATES_MIGRATION, applied=APPLIED)
		org = make_org("Placeholder org")
		self.team = Team.objects.create(organization=org, name="Placeholder team", slug="placeholder-team")

	def run_migration(self):
		migration.clear_placeholders(apps, SimpleNamespace(connection=connection))

	def stamp(self, model, pk, created=STAMP, updated=STAMP):
		model._base_manager.filter(pk=pk).update(created_at=created, updated_at=updated)

	def test_rows_stamped_by_0142_are_cleared(self):
		sponsor = Sponsor.objects.create(name="Old sponsor", slug="old-sponsor")
		subject = Subject.objects.create(team=self.team, subject_name="Old", subject_slug="old")
		self.stamp(Sponsor, sponsor.pk)
		self.stamp(Subject, subject.pk)

		self.run_migration()

		self.assertEqual(dates(Sponsor, sponsor.pk), (None, False, None))
		self.assertEqual(dates(Subject, subject.pk), (None, False, None))

	def test_inactive_teams_are_cleared_too(self):
		Team._base_manager.filter(pk=self.team.pk).update(is_active=False)
		self.stamp(Team, self.team.pk)

		self.run_migration()

		self.assertEqual(dates(Team, self.team.pk), (None, False, None))

	def test_rows_created_after_the_migration_keep_their_dates(self):
		sponsor = Sponsor.objects.create(name="New sponsor", slug="new-sponsor")
		self.stamp(Sponsor, sponsor.pk, created=LATER, updated=LATER)

		self.run_migration()

		self.assertEqual(dates(Sponsor, sponsor.pk), (LATER, False, LATER))

	def test_an_old_row_saved_since_keeps_its_last_change(self):
		sponsor = Sponsor.objects.create(name="Edited sponsor", slug="edited-sponsor")
		self.stamp(Sponsor, sponsor.pk, created=STAMP, updated=LATER)

		self.run_migration()

		self.assertEqual(dates(Sponsor, sponsor.pk), (None, False, LATER))

	def test_nothing_is_cleared_without_a_0142_record(self):
		MigrationRecorder(connection).migration_qs.filter(
			app="gregory", name=migration.RECORD_DATES_MIGRATION
		).delete()
		sponsor = Sponsor.objects.create(name="Unrecorded", slug="unrecorded")
		self.stamp(Sponsor, sponsor.pk)

		self.run_migration()

		self.assertEqual(dates(Sponsor, sponsor.pk), (STAMP, False, STAMP))
