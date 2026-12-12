"""
``Authors.country_source``: which source a country came from, and the writers that respect it.

Covers the migration's classification of existing rows, the shared precedence rules, the ORCID
sync, the ``update_orcid`` command, the author merge and ``import_articles_from_api``.

pytest runs with --nomigrations, so the migration's function is called directly with the real
models.
"""

import importlib
from io import StringIO
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from organizations.models import Organization

from gregory.models import Articles, Authors, Team
from gregory.services.author_country import country_rank, take_stronger_country
from gregory.services.author_merge import merge_authors
from gregory.services.orcid_sync import apply_orcid_record_to_author

migration = importlib.import_module("gregory.migrations.0141_authors_country_source")

User = get_user_model()
Source = Authors.CountrySource


def _record(code):
	return {"person": {"addresses": {"address": [{"country": {"value": code}}]}}}


def _author(name="Ada", country=None, source="", **extra):
	"""An author with its country set without writing history or running save()."""
	author = Authors.objects.create(given_name=name, family_name="Lovelace", **extra)
	if country:
		Authors.objects.filter(pk=author.pk).update(country=country, country_source=source)
		author.refresh_from_db()
	return author


class CountryRankTest(TestCase):
	def test_ranks_follow_the_precedence(self):
		self.assertEqual(country_rank(_author("A", "PT", Source.MANUAL)), 4)
		self.assertEqual(country_rank(_author("B", "PT", Source.ORCID)), 3)
		self.assertEqual(country_rank(_author("C", "PT", "")), 2)
		self.assertEqual(country_rank(_author("D", "PT", Source.OPENALEX)), 1)
		self.assertEqual(country_rank(_author("E")), 0)

	def test_no_country_ranks_zero_whatever_the_source_says(self):
		author = _author("F")
		author.country_source = Source.MANUAL
		self.assertEqual(country_rank(author), 0)

	def test_take_stronger_country_copies_country_and_source(self):
		keep = _author("G", "PT", Source.OPENALEX)
		other = _author("H", "ES", Source.ORCID)

		self.assertTrue(take_stronger_country(keep, other))

		self.assertEqual((keep.country, keep.country_source), ("ES", Source.ORCID))

	def test_take_stronger_country_keeps_own_on_equal_rank(self):
		keep = _author("I", "PT", Source.ORCID)
		other = _author("J", "ES", Source.ORCID)

		self.assertFalse(take_stronger_country(keep, other))

		self.assertEqual((keep.country, keep.country_source), ("PT", Source.ORCID))


class ClassifyExistingCountriesTest(TestCase):
	"""The data migration: manual, orcid, and the history check for the grey area."""

	def setUp(self):
		self.user = User.objects.create_user(username="editor", password="pw")
		self.History = Authors.history.model

	def classify(self):
		return migration.classify_country_sources(Authors, self.History)

	def source_of(self, author):
		return Authors.objects.get(pk=author.pk).country_source

	def save_as_user(self, author, reason=None, **fields):
		for name, value in fields.items():
			setattr(author, name, value)
		author._history_user = self.user
		if reason:
			author._change_reason = reason
		author.save()

	def test_country_without_orcid_check_is_manual(self):
		author = _author("A", "PT")

		self.assertEqual(self.classify(), (1, 0))

		self.assertEqual(self.source_of(author), "manual")

	def test_country_with_orcid_check_is_orcid(self):
		author = _author("B", "PT", orcid_check=timezone.now())

		self.assertEqual(self.classify(), (0, 1))

		self.assertEqual(self.source_of(author), "orcid")

	def test_authors_without_a_country_keep_an_empty_source(self):
		blank = _author("C", orcid_check=timezone.now())
		empty_string = _author("D", orcid_check=timezone.now())
		Authors.objects.filter(pk=empty_string.pk).update(country="")

		self.classify()

		self.assertEqual(self.source_of(blank), "")
		self.assertEqual(self.source_of(empty_string), "")

	def test_user_who_changed_the_country_after_the_orcid_check_makes_it_manual(self):
		author = Authors.objects.create(
			given_name="E", family_name="L", country="PT", orcid_check=timezone.now()
		)
		self.save_as_user(author, country="FR")

		self.classify()

		self.assertEqual(self.source_of(author), "manual")

	def test_user_who_created_the_author_with_a_country_makes_it_manual(self):
		author = Authors(given_name="F", family_name="L", country="PT", orcid_check=timezone.now())
		author._history_user = self.user
		author.save()

		self.classify()

		self.assertEqual(self.source_of(author), "manual")

	def test_recheck_button_stays_orcid(self):
		author = Authors.objects.create(
			given_name="G", family_name="L", country="PT", orcid_check=timezone.now()
		)
		self.save_as_user(
			author,
			reason="Updated country from ORCID API. (manual recheck)",
			country="FR",
		)

		self.classify()

		self.assertEqual(self.source_of(author), "orcid")

	def test_truncated_orcid_reason_stays_orcid(self):
		author = Authors.objects.create(
			given_name="H", family_name="L", country="PT", orcid_check=timezone.now()
		)
		truncated = (
			"Updated country and biography and credit name and emails and keywords and external "
			"IDs and researcher URLs and current affiliation and claimed status..."
		)[:100]
		self.save_as_user(author, reason=truncated, country="FR")

		self.classify()

		self.assertEqual(self.source_of(author), "orcid")

	def test_later_edit_of_another_field_does_not_make_it_manual(self):
		author = Authors.objects.create(
			given_name="I", family_name="L", country="PT", orcid_check=timezone.now()
		)
		self.save_as_user(author, biography="Edited by a person.")

		self.classify()

		self.assertEqual(self.source_of(author), "orcid")

	def test_history_that_starts_after_the_record_does_not_count_as_a_change(self):
		author = Authors.objects.create(
			given_name="J", family_name="L", country="PT", orcid_check=timezone.now()
		)
		# The record predates the history: its first row is an edit, not the creation.
		self.History.objects.filter(author_id=author.pk).delete()
		self.save_as_user(author, biography="Edited by a person.")
		self.assertEqual(self.History.objects.filter(author_id=author.pk).get().history_type, "~")

		self.classify()

		self.assertEqual(self.source_of(author), "orcid")

	def test_country_set_by_a_user_on_an_author_created_without_one_is_manual(self):
		author = Authors.objects.create(
			given_name="N", family_name="L", orcid_check=timezone.now()
		)
		self.save_as_user(author, country="PT")
		self.assertEqual(self.History.objects.filter(author_id=author.pk).count(), 2)

		self.classify()

		self.assertEqual(self.source_of(author), "manual")

	def test_country_set_by_the_orcid_sync_on_an_author_created_without_one_is_orcid(self):
		author = Authors.objects.create(
			given_name="O", family_name="L", orcid_check=timezone.now()
		)
		self.save_as_user(
			author,
			reason="Updated country from ORCID API. (manual recheck)",
			country="PT",
		)

		self.classify()

		self.assertEqual(self.source_of(author), "orcid")

	def test_country_set_by_a_user_after_a_first_row_that_is_an_edit_is_manual(self):
		author = Authors.objects.create(
			given_name="P", family_name="L", orcid_check=timezone.now()
		)
		# The record predates the history: its first row is an edit with no country.
		self.History.objects.filter(author_id=author.pk).delete()
		self.save_as_user(author, biography="Edited by a person.")
		self.save_as_user(author, country="PT")
		rows = self.History.objects.filter(author_id=author.pk).order_by("history_id")
		self.assertEqual([r.history_type for r in rows], ["~", "~"])

		self.classify()

		self.assertEqual(self.source_of(author), "manual")

	def test_country_differing_from_the_last_recorded_change_is_not_manual(self):
		author = Authors.objects.create(
			given_name="K", family_name="L", country="PT", orcid_check=timezone.now()
		)
		self.save_as_user(author, country="FR")
		Authors.objects.filter(pk=author.pk).update(country="ES")

		self.classify()

		self.assertEqual(self.source_of(author), "orcid")

	def test_classification_writes_no_history_rows(self):
		_author("L", "PT")
		_author("M", "PT", orcid_check=timezone.now())
		before = self.History.objects.count()

		self.classify()

		self.assertEqual(self.History.objects.count(), before)


class OrcidSyncCountrySourceTest(TestCase):
	def setUp(self):
		self.author = Authors.objects.create(
			given_name="Ada", family_name="Lovelace", ORCID="0000-0001-2345-6789"
		)

	def refreshed(self):
		self.author.refresh_from_db()
		return self.author

	def test_marks_the_country_as_orcid(self):
		result = apply_orcid_record_to_author(self.author, _record("GB"))

		author = self.refreshed()
		self.assertEqual((author.country, author.country_source), ("GB", Source.ORCID))
		self.assertFalse(result.country_kept)

	def test_replaces_an_openalex_country(self):
		Authors.objects.filter(pk=self.author.pk).update(country="US", country_source=Source.OPENALEX)
		self.author.refresh_from_db()

		apply_orcid_record_to_author(self.author, _record("GB"))

		author = self.refreshed()
		self.assertEqual((author.country, author.country_source), ("GB", Source.ORCID))

	def test_replaces_a_country_of_unknown_origin(self):
		Authors.objects.filter(pk=self.author.pk).update(country="US", country_source="")
		self.author.refresh_from_db()

		apply_orcid_record_to_author(self.author, _record("GB"))

		author = self.refreshed()
		self.assertEqual((author.country, author.country_source), ("GB", Source.ORCID))

	def test_same_country_still_takes_over_the_source(self):
		Authors.objects.filter(pk=self.author.pk).update(country="GB", country_source=Source.OPENALEX)
		self.author.refresh_from_db()

		result = apply_orcid_record_to_author(self.author, _record("GB"))

		self.assertEqual(self.refreshed().country_source, Source.ORCID)
		self.assertNotIn("country", result.changed_fields)

	def test_keeps_a_manual_country_and_reports_it(self):
		Authors.objects.filter(pk=self.author.pk).update(country="PT", country_source=Source.MANUAL)
		self.author.refresh_from_db()

		result = apply_orcid_record_to_author(self.author, _record("GB"))

		author = self.refreshed()
		self.assertEqual((author.country, author.country_source), ("PT", Source.MANUAL))
		self.assertTrue(result.country_kept)
		self.assertNotIn("country", result.changed_fields)
		self.assertIsNotNone(author.orcid_check)

	def test_manual_country_equal_to_orcid_is_not_reported_as_kept(self):
		Authors.objects.filter(pk=self.author.pk).update(country="GB", country_source=Source.MANUAL)
		self.author.refresh_from_db()

		result = apply_orcid_record_to_author(self.author, _record("GB"))

		self.assertFalse(result.country_kept)
		self.assertEqual(self.refreshed().country_source, Source.MANUAL)

	def test_address_without_a_country_value_erases_nothing(self):
		Authors.objects.filter(pk=self.author.pk).update(country="PT", country_source=Source.ORCID)
		self.author.refresh_from_db()

		for record in (
			{"person": {"addresses": {"address": [{}]}}},
			{"person": {"addresses": {"address": [{"country": None}]}}},
			{"person": {"addresses": {"address": [{"country": {"value": None}}]}}},
			{"person": {"addresses": {"address": [{"country": {"value": ""}}]}}},
		):
			result = apply_orcid_record_to_author(self.author, record)

			author = self.refreshed()
			self.assertEqual((author.country, author.country_source), ("PT", Source.ORCID))
			self.assertTrue(result.has_address)

	def test_country_edited_after_the_author_was_loaded_survives(self):
		stale = Authors.objects.get(pk=self.author.pk)
		Authors.objects.filter(pk=self.author.pk).update(country="PT", country_source=Source.MANUAL)

		result = apply_orcid_record_to_author(stale, {"person": {"biography": {"content": "Bio."}}})

		author = self.refreshed()
		self.assertEqual((author.country, author.country_source), ("PT", Source.MANUAL))
		self.assertEqual(author.biography, "Bio.")
		self.assertEqual(result.changed_fields, ["biography"])

	def test_manual_edit_after_load_blocks_the_orcid_country(self):
		stale = Authors.objects.get(pk=self.author.pk)
		Authors.objects.filter(pk=self.author.pk).update(country="PT", country_source=Source.MANUAL)

		result = apply_orcid_record_to_author(stale, _record("GB"))

		self.assertEqual(self.refreshed().country, "PT")
		self.assertTrue(result.country_kept)

	def test_a_name_changed_after_the_author_was_loaded_survives_with_its_history(self):
		stale = Authors.objects.get(pk=self.author.pk)
		renamed = Authors.objects.get(pk=self.author.pk)
		renamed.given_name = "Augusta"
		renamed.save()

		apply_orcid_record_to_author(stale, {"person": {"biography": {"content": "Bio."}}})

		self.assertEqual(self.refreshed().given_name, "Augusta")
		newest = self.author.history.first()
		self.assertEqual(newest.given_name, "Augusta")
		self.assertEqual(newest.biography, "Bio.")
		self.assertEqual(newest.history_change_reason, "Updated biography from ORCID API.")

	def test_other_columns_edited_after_loading_are_not_written_back(self):
		stale = Authors.objects.get(pk=self.author.pk)
		renamed = Authors.objects.get(pk=self.author.pk)
		renamed.given_name = "Augusta"
		renamed.emails = ["a@example.com"]
		renamed.save()
		Authors.objects.filter(pk=self.author.pk).update(openalex_id="A123")

		apply_orcid_record_to_author(stale, _record("GB"))

		author = self.refreshed()
		self.assertEqual(author.given_name, "Augusta")
		self.assertEqual(author.openalex_id, "A123")
		self.assertEqual(author.emails, ["a@example.com"])

	def test_a_row_written_without_save_still_gets_its_change_reason(self):
		# Rows written with queryset.update() can hold a stale or empty full_name.
		Authors.objects.filter(pk=self.author.pk).update(given_name="Augusta", full_name=None)
		stale = Authors.objects.get(pk=self.author.pk)

		result = apply_orcid_record_to_author(stale, _record("GB"))

		self.assertEqual(result.changed_fields, ["country"])
		self.assertEqual(
			self.author.history.first().history_change_reason, "Updated country from ORCID API."
		)

	def test_an_author_deleted_after_loading_raises_and_is_not_recreated(self):
		stale = Authors.objects.get(pk=self.author.pk)
		Authors.objects.filter(pk=self.author.pk).delete()

		with self.assertRaises(Authors.DoesNotExist):
			apply_orcid_record_to_author(stale, _record("GB"))

		self.assertFalse(Authors.objects.filter(pk=self.author.pk).exists())

	def test_an_author_deleted_between_the_refresh_and_the_save_is_not_recreated(self):
		real_refresh = Authors.refresh_from_db

		def refresh_then_delete(instance, *args, **kwargs):
			real_refresh(instance, *args, **kwargs)
			Authors.objects.filter(pk=instance.pk).delete()

		with patch.object(Authors, "refresh_from_db", refresh_then_delete):
			with self.assertRaises(Authors.DoesNotExist):
				apply_orcid_record_to_author(self.author, _record("GB"))

		self.assertFalse(Authors.objects.filter(pk=self.author.pk).exists())
		self.assertFalse(Authors.history.filter(author_id=self.author.pk, history_type="~").exists())


class UpdateOrcidConflictTest(TestCase):
	def setUp(self):
		self.org = Organization.objects.create(name="Org", slug="orcid-org")
		team = Team.objects.create(organization=self.org, name="Team", slug="orcid-team")
		self.author = Authors.objects.create(
			given_name="Ada", family_name="Lovelace", ORCID="0000-0001-2345-6789"
		)
		article = Articles.objects.create(title="A", link="https://example.com/a")
		article.teams.add(team)
		article.authors.add(self.author)

	@patch(
		"gregory.management.commands.update_orcid.get_orcid_credentials",
		return_value=("id", "secret"),
	)
	@patch("gregory.management.commands.update_orcid.orcid.PublicAPI")
	def test_409_does_not_write_back_a_stale_country(self, mock_api, _creds):
		def locked(*args, **kwargs):
			# Someone sets the country while the command holds the author in memory.
			Authors.objects.filter(pk=self.author.pk).update(
				country="PT", country_source=Source.MANUAL
			)
			response = MagicMock(status_code=409)
			response.json.return_value = {"error-code": 9018}
			raise requests.exceptions.HTTPError(response=response)

		api = MagicMock()
		api.get_search_token_from_orcid.return_value = "tok"
		api.read_record_public.side_effect = locked
		mock_api.return_value = api

		call_command("update_orcid", organization=self.org.slug, stdout=StringIO(), stderr=StringIO())

		self.author.refresh_from_db()
		self.assertEqual((self.author.country, self.author.country_source), ("PT", Source.MANUAL))
		self.assertIsNotNone(self.author.orcid_check)

	@patch(
		"gregory.management.commands.update_orcid.get_orcid_credentials",
		return_value=("id", "secret"),
	)
	@patch("gregory.management.commands.update_orcid.orcid.PublicAPI")
	def test_409_adds_no_history_row_and_keeps_the_current_values(self, mock_api, _creds):
		def locked(*args, **kwargs):
			Authors.objects.filter(pk=self.author.pk).update(
				country="PT", country_source=Source.MANUAL, given_name="Augusta"
			)
			response = MagicMock(status_code=409)
			response.json.return_value = {"error-code": 9018}
			raise requests.exceptions.HTTPError(response=response)

		api = MagicMock()
		api.get_search_token_from_orcid.return_value = "tok"
		api.read_record_public.side_effect = locked
		mock_api.return_value = api
		before = Authors.history.filter(author_id=self.author.pk).count()

		call_command(
			"update_orcid", organization=self.org.slug, stdout=StringIO(), stderr=StringIO()
		)

		self.author.refresh_from_db()
		self.assertEqual(Authors.history.filter(author_id=self.author.pk).count(), before)
		self.assertEqual(self.author.given_name, "Augusta")
		self.assertIsNotNone(self.author.orcid_check)

	@patch(
		"gregory.management.commands.update_orcid.get_orcid_credentials",
		return_value=("id", "secret"),
	)
	@patch("gregory.management.commands.update_orcid.orcid.PublicAPI")
	def test_an_author_deleted_during_the_run_is_skipped_and_the_next_is_processed(
		self, mock_api, _creds
	):
		other = Authors.objects.create(
			given_name="Grace", family_name="Hopper", ORCID="0000-0002-1825-0097"
		)
		article = Articles.objects.create(title="B", link="https://example.com/b")
		article.teams.add(Team.objects.get(slug="orcid-team"))
		article.authors.add(other)

		def read(orcid_number, *args, **kwargs):
			if orcid_number == "0000-0001-2345-6789":
				# Merged away while the run was going.
				Authors.objects.filter(pk=self.author.pk).delete()
			return _record("GB")

		api = MagicMock()
		api.get_search_token_from_orcid.return_value = "tok"
		api.read_record_public.side_effect = read
		mock_api.return_value = api
		out, err = StringIO(), StringIO()

		call_command("update_orcid", organization=self.org.slug, stdout=out, stderr=err)

		other.refresh_from_db()
		self.assertEqual((other.country, other.country_source), ("GB", Source.ORCID))
		self.assertFalse(Authors.objects.filter(pk=self.author.pk).exists())
		self.assertIn("no longer exists", err.getvalue())
		self.assertIn("Authors deleted during the run: 1", out.getvalue())
		self.assertNotIn("Failed updates: 1", out.getvalue())


class MergeCountrySourceTest(TestCase):
	"""Every pair of sources, in both directions."""

	SOURCES = ["manual", "orcid", "", "openalex"]

	def merge(self, keep, remove):
		merged, _ = merge_authors(keep, [remove])
		return Authors.objects.get(pk=merged.pk)

	def test_the_stronger_country_wins_in_both_directions(self):
		for i, keep_source in enumerate(self.SOURCES):
			for j, other_source in enumerate(self.SOURCES):
				with self.subTest(keep=keep_source, other=other_source):
					keep = _author(f"K{i}{j}", "PT", keep_source)
					other = _author(f"O{i}{j}", "ES", other_source)
					# Lower index = stronger source.
					expected = ("ES", other_source) if j < i else ("PT", keep_source)

					merged = self.merge(keep, other)

					self.assertEqual((merged.country, merged.country_source), expected)

	def test_country_fills_a_blank_survivor_with_its_source(self):
		keep = _author("Blank")
		other = _author("Donor", "BR", Source.OPENALEX)

		merged = self.merge(keep, other)

		self.assertEqual((merged.country, merged.country_source), ("BR", Source.OPENALEX))

	def test_survivor_with_a_country_keeps_it_when_the_other_has_none(self):
		keep = _author("Keeper", "PT", Source.MANUAL)
		other = _author("Empty")

		merged = self.merge(keep, other)

		self.assertEqual((merged.country, merged.country_source), ("PT", Source.MANUAL))

	def test_orcid_country_from_the_removed_author_beats_a_derived_one(self):
		keep = _author("Derived", "US", Source.OPENALEX)
		other = _author("Orcid", "GB", Source.ORCID)

		merged = self.merge(keep, other)

		self.assertEqual((merged.country, merged.country_source), ("GB", Source.ORCID))


class ImporterCountryTest(TestCase):
	URL = "https://api.example.com/articles/"

	def setUp(self):
		from django.contrib.sites.models import Site
		from gregory.models import OrganizationSite

		self.org = Organization.objects.create(name="Import Org", slug="import-org")
		site = Site.objects.create(domain="country.import.example.com", name="Import")
		OrganizationSite.objects.create(organization=self.org, site=site, is_default=True)

	def run_import(self, author_payload):
		article = {
			"title": "Imported",
			"link": "https://example.com/imported",
			"doi": "10.1234/imported",
			"summary": "Abstract.",
			"published_date": "2024-01-15T00:00:00Z",
			"authors": [author_payload],
			"sources": [],
			"teams": [],
			"subjects": [],
			"article_subject_relevances": [],
		}
		response = MagicMock()
		response.raise_for_status.return_value = None
		response.json.return_value = {"results": [article], "next": None}
		with patch(
			"gregory.management.commands.import_articles_from_api.requests.get",
			return_value=response,
		):
			call_command("import_articles_from_api", self.URL, "--target-org", "import-org")

	def payload(self, author, **extra):
		return {
			"author_id": author.pk,
			"given_name": author.given_name,
			"family_name": author.family_name,
			"ORCID": None,
			**extra,
		}

	def test_never_overwrites_an_existing_country(self):
		author = _author("Keep", "PT", Source.MANUAL)

		self.run_import(self.payload(author, country="US"))

		author.refresh_from_db()
		self.assertEqual((author.country, author.country_source), ("PT", Source.MANUAL))

	def test_never_erases_an_existing_country(self):
		author = _author("Keep", "PT", Source.ORCID)

		for extra in ({"country": None}, {"country": ""}, {}):
			self.run_import(self.payload(author, **extra))

			author.refresh_from_db()
			self.assertEqual((author.country, author.country_source), ("PT", Source.ORCID))

	def test_fills_an_empty_country_and_leaves_the_source_empty(self):
		author = _author("Fill")

		self.run_import(self.payload(author, country="US"))

		author.refresh_from_db()
		self.assertEqual((author.country, author.country_source), ("US", ""))
