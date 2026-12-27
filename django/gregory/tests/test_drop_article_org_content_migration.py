"""Migration 0146: old article text is checked and exported before the drop."""

import csv
import gzip
import importlib
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.sites.models import Site
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from organizations.models import Organization

from gregory.models import Articles, ArticleSiteContent, OrganizationSite
from gregory.tests.article_org_content_schema import create_old_tables

migration = importlib.import_module("gregory.migrations.0146_drop_article_org_content")


class DropArticleOrgContentTest(TestCase):
	def setUp(self):
		self.apps = create_old_tables()
		self.old = self.apps.get_model("gregory", "ArticleOrgContent")
		self.old_history = self.apps.get_model("gregory", "HistoricalArticleOrgContent")
		self.org = Organization.objects.create(name="Drop Org", slug="drop-org")
		self.site = Site.objects.create(domain="drop.example.com", name="Drop")
		OrganizationSite.objects.create(
			organization=self.org, site=self.site, is_default=True
		)
		self.article = Articles.objects.create(title="Old", link="https://drop.test/1")

	def add_old(self, org=None, **text):
		return self.old.objects.create(
			article_id=self.article.pk, organization_id=(org or self.org).pk, **text
		)

	def check(self):
		with connection.schema_editor() as schema_editor:
			migration.check_every_text_reached_a_site(self.apps, schema_editor)

	def export(self, directory):
		with patch.object(migration, "EXPORT_DIR", Path(directory)):
			with connection.schema_editor() as schema_editor:
				migration.export_tables(self.apps, schema_editor)

	def test_text_with_a_newer_site_version_passes(self):
		self.add_old(takeaways="Old text")
		ArticleSiteContent.objects.create(
			article=self.article, site=self.site, takeaways="Rewritten"
		)
		self.check()

	def test_a_site_added_later_does_not_need_a_copy(self):
		self.add_old(takeaways="Old text")
		ArticleSiteContent.objects.create(
			article=self.article, site=self.site, takeaways="Old text"
		)
		later = Site.objects.create(domain="later.example.com", name="Later")
		OrganizationSite.objects.create(organization=self.org, site=later)
		self.check()

	def test_organisation_without_a_site_stops_the_migration(self):
		bare = Organization.objects.create(name="Bare", slug="bare")
		self.add_old(org=bare, summary_plain_english="Only copy")
		with self.assertRaisesMessage(RuntimeError, f"organisation {bare.pk}: 1"):
			self.check()

	def test_a_copy_on_another_organisations_site_does_not_count(self):
		other = Organization.objects.create(name="Other", slug="other")
		other_site = Site.objects.create(domain="other.example.com", name="Other")
		OrganizationSite.objects.create(organization=other, site=other_site)
		self.add_old(takeaways="Only copy")
		ArticleSiteContent.objects.create(
			article=self.article, site=other_site, takeaways="Theirs"
		)
		with self.assertRaises(RuntimeError):
			self.check()

	def test_a_copy_deleted_on_purpose_passes(self):
		self.add_old(takeaways="Old text")
		ArticleSiteContent.objects.create(
			article=self.article, site=self.site, takeaways="Old text"
		).delete()
		self.check()

	def test_rows_without_text_are_ignored(self):
		self.add_old(takeaways="", summary_plain_english=None)
		self.check()

	def test_export_holds_every_row_and_its_history(self):
		text = 'Línea one\n"quoted", comma'
		row = self.add_old(takeaways=text)
		self.old_history.objects.create(
			id=row.pk,
			article_id=self.article.pk,
			organization_id=self.org.pk,
			takeaways="First version",
			created_at=row.created_at,
			updated_at=row.updated_at,
			history_date=timezone.now(),
			history_type="+",
		)
		with tempfile.TemporaryDirectory() as directory:
			self.export(directory)
			files = sorted(Path(directory).iterdir())
			self.assertEqual(
				[f.name.split("-")[0] for f in files],
				["gregory_articleorgcontent", "gregory_historicalarticleorgcontent"],
			)
			exported = []
			for path in files:
				self.assertEqual(path.stat().st_mode & 0o777, 0o600)
				with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
					exported.append(list(csv.DictReader(handle)))
		[[content], [history]] = exported
		self.assertEqual(content["takeaways"], text)
		self.assertEqual(content["article_id"], str(self.article.pk))
		self.assertEqual(history["takeaways"], "First version")
		self.assertEqual(history["history_type"], "+")

	def test_empty_tables_write_no_files(self):
		with tempfile.TemporaryDirectory() as directory:
			self.export(directory)
			self.assertEqual(list(Path(directory).iterdir()), [])

	def test_an_export_that_cannot_be_written_stops_the_migration(self):
		self.add_old(takeaways="Old text")
		with tempfile.NamedTemporaryFile() as not_a_directory:
			with self.assertRaises(OSError):
				self.export(not_a_directory.name)
