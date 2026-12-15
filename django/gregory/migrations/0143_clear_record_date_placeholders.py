"""Clear the dates 0142 stamped on every existing row.

0142 added created_at (auto_now_add) and updated_at (auto_now). For a field like
that, Django's AddField fills the existing rows with the time the migration ran,
so every row that existed before looked recorded, and backfill_record_dates
skipped them all. A value no later than 0142's applied time can only be that
placeholder: Postgres runs a migration in one transaction, so no other
connection could save a row into the new columns before 0142 was recorded.
Clearing them leaves those rows for backfill_record_dates to fill.
"""

from django.db import migrations
from django.db.migrations.recorder import MigrationRecorder

RECORD_DATES_MIGRATION = "0142_record_dates"
MODELS = ("Sources", "Subject", "TeamCategory", "Lab", "Sponsor", "Team")


def placeholder_time(connection):
	"""When 0142 was applied, or None where it has no record (nothing to clear)."""
	recorder = MigrationRecorder(connection)
	if not recorder.has_table():
		return None
	return (
		recorder.migration_qs.filter(app="gregory", name=RECORD_DATES_MIGRATION)
		.values_list("applied", flat=True)
		.first()
	)


def clear_placeholders(apps, schema_editor):
	applied = placeholder_time(schema_editor.connection)
	if applied is None:
		return
	for name in MODELS:
		# _base_manager: Team's default manager hides inactive teams.
		rows = apps.get_model("gregory", name)._base_manager
		rows.filter(created_at__lte=applied).update(created_at=None, created_at_estimated=False)
		rows.filter(updated_at__lte=applied).update(updated_at=None)


class Migration(migrations.Migration):
	dependencies = [
		("gregory", "0142_record_dates"),
	]

	operations = [
		migrations.RunPython(clear_placeholders, migrations.RunPython.noop),
	]
