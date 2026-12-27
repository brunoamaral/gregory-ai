"""Drop ArticleOrgContent and its history table.

Editorial content has been per site since 0104/0105, and nothing has read or
written the per-organisation rows since. Before the tables go:

1. The migration stops if a row still holds text that never reached a site.
   0105 left out organisations that own no site, so those rows are the only
   copy. docs/changelog/drop-article-org-content.md has the query to run
   before deploying, and what to do about the rows it finds.
2. Both tables are written to gzipped CSV files in /code/backups. 0105 copied
   the current text, not its history, so the history table is the only record
   of edits made before editorial content became per site.
"""

import csv
import gzip
import os
from pathlib import Path

from django.conf import settings
from django.db import migrations
from django.utils import timezone

# Mounted from the host (docker-compose.yaml), so the files outlive the container.
EXPORT_DIR = Path(settings.BASE_DIR) / "backups"
BATCH_SIZE = 2000


def text_without_site_copy(apps, connection):
	"""``[(organization_id, rows)]`` for old text that no site ever received.

	One copy on any site of the organisation is enough: a site added after 0105
	never got the old text. A row whose copy was deleted since is not reported
	either, because the deletion was somebody's decision and the text is in the
	site content's own history.
	"""
	qn = connection.ops.quote_name

	def table(name):
		return qn(apps.get_model("gregory", name)._meta.db_table)

	with connection.cursor() as cursor:
		cursor.execute(
			f"""
			SELECT old.organization_id, count(*)
			FROM {table("ArticleOrgContent")} old
			WHERE (COALESCE(old.takeaways, '') <> '' OR COALESCE(old.summary_plain_english, '') <> '')
				AND NOT EXISTS (
					SELECT 1 FROM {table("ArticleSiteContent")} new
					JOIN {table("OrganizationSite")} os ON os.site_id = new.site_id
					WHERE os.organization_id = old.organization_id
						AND new.article_id = old.article_id
				)
				AND NOT EXISTS (
					SELECT 1 FROM {table("HistoricalArticleSiteContent")} gone
					JOIN {table("OrganizationSite")} os ON os.site_id = gone.site_id
					WHERE os.organization_id = old.organization_id
						AND gone.article_id = old.article_id
						AND gone.history_type = '-'
				)
			GROUP BY old.organization_id
			ORDER BY old.organization_id
			"""
		)
		return cursor.fetchall()


def check_every_text_reached_a_site(apps, schema_editor):
	missing = text_without_site_copy(apps, schema_editor.connection)
	if missing:
		found = ", ".join(f"organisation {org}: {rows}" for org, rows in missing)
		raise RuntimeError(
			"ArticleOrgContent still holds article text that is on no site "
			f"({found}). Nothing was dropped. See "
			"docs/changelog/drop-article-org-content.md for how to resolve it."
		)


def export_model(model, connection, directory, stamp):
	"""Write every row of ``model`` to a gzipped CSV; return its path, or None if empty.

	Written under a temporary name and renamed when complete, so a file with the
	final name is always whole. An error here stops the migration before the drop.
	"""
	columns = [field.column for field in model._meta.concrete_fields]
	rows = model._base_manager.using(connection.alias).order_by("pk")
	expected = rows.count()
	if not expected:
		return None
	directory.mkdir(parents=True, exist_ok=True)
	path = directory / f"{model._meta.db_table}-{stamp}.csv.gz"
	partial = path.with_name(path.name + ".partial")
	written = 0
	# Owner only: the history names the people who made the edits.
	descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
	with os.fdopen(descriptor, "wb") as raw:
		with gzip.open(raw, "wt", encoding="utf-8", newline="") as handle:
			writer = csv.writer(handle)
			writer.writerow(columns)
			attnames = [field.attname for field in model._meta.concrete_fields]
			for row in rows.values_list(*attnames).iterator(chunk_size=BATCH_SIZE):
				writer.writerow(row)
				written += 1
		raw.flush()
		os.fsync(raw.fileno())
	if written != expected:
		raise RuntimeError(f"Exported {written} of {expected} rows to {partial}.")
	partial.rename(path)
	return path


def export_tables(apps, schema_editor):
	stamp = timezone.now().strftime("%Y%m%dT%H%M%SZ")
	for name in ("ArticleOrgContent", "HistoricalArticleOrgContent"):
		path = export_model(
			apps.get_model("gregory", name), schema_editor.connection, EXPORT_DIR, stamp
		)
		if path:
			print(f"\n    exported {name} to {path}", end="", flush=True)  # noqa: T201


class Migration(migrations.Migration):
	dependencies = [
		("gregory", "0145_organizationcredentials_postmark_webhook_password_and_more"),
	]

	operations = [
		# Reversing recreates the two tables empty; the rows are in the export.
		migrations.RunPython(check_every_text_reached_a_site, migrations.RunPython.noop),
		migrations.RunPython(export_tables, migrations.RunPython.noop),
		migrations.DeleteModel(name="HistoricalArticleOrgContent"),
		migrations.DeleteModel(name="ArticleOrgContent"),
	]
