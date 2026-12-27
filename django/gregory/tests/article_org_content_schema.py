"""The dropped ArticleOrgContent tables, for testing the migrations that use them.

pytest runs with --nomigrations, so the test database only has the current
models. The old ones come from the migration history.
"""

from functools import lru_cache

from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import override_settings


@lru_cache(maxsize=1)
def old_apps():
	"""The app registry as it was just before 0146 dropped the models."""
	# --nomigrations works by hiding every migration module; show them again.
	with override_settings(MIGRATION_MODULES={}):
		loader = MigrationLoader(None)
	return loader.project_state(
		("gregory", "0145_organizationcredentials_postmark_webhook_password_and_more")
	).apps


def create_old_tables():
	"""Create both tables. The test's transaction rolls them back."""
	apps = old_apps()
	with connection.schema_editor() as schema_editor:
		for name in ("ArticleOrgContent", "HistoricalArticleOrgContent"):
			schema_editor.create_model(apps.get_model("gregory", name))
	return apps
