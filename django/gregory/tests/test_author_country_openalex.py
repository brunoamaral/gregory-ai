"""
Deriving ``Authors.country`` from OpenAlex affiliations: the rule, the batch writer, the
command, and the merge and fetch hooks.
"""

import json
from datetime import datetime, timezone as dt_timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from gregory.models import ArticleAuthorship, Articles, Authors, Institution
from gregory.services.author_country import derive_country, recompute_author_countries
from gregory.services.author_merge import merge_authors

Source = Authors.CountrySource

SAMPLE = json.loads(
	(Path(__file__).parent / "fixtures" / "openalex" / "works-sample.json").read_text()
)
WORKS = {w["doi"].replace("https://doi.org/", ""): w for w in SAMPLE["results"]}
DOI_A = "10.1186/s12974-023-02861-3"


def _date(year):
	return datetime(year, 1, 1, tzinfo=dt_timezone.utc) if year else None


class DeriveCountryTest(TestCase):
	def test_one_country(self):
		self.assertEqual(derive_country([["PT"]]), "PT")

	def test_no_papers(self):
		self.assertEqual(derive_country([]), "")

	def test_two_institutions_in_one_country_count_once(self):
		# PT twice on the newest paper must not outvote ES on two papers.
		self.assertEqual(derive_country([["PT", "PT"], ["ES"], ["ES"]]), "ES")

	def test_a_dual_affiliation_counts_both_countries(self):
		self.assertEqual(derive_country([["PT", "ES"], ["ES"]]), "ES")

	def test_a_tie_goes_to_the_newest_paper(self):
		self.assertEqual(derive_country([["PT"], ["ES"]]), "PT")

	def test_a_tie_where_the_newest_first_country_is_not_in_the_tie(self):
		self.assertEqual(derive_country([["US"], ["PT", "ES"], ["ES", "PT"]]), "PT")

	def test_only_three_papers_count(self):
		self.assertEqual(derive_country([["PT"], ["ES"], ["ES"], ["PT"], ["PT"]]), "ES")

	def test_papers_with_no_recognised_country_do_not_use_up_a_place(self):
		papers = [[], ["XK"], ["PT"], ["ES"], ["ES"], ["PT"]]
		self.assertEqual(derive_country(papers), "ES")

	def test_an_unknown_code_alone_gives_nothing(self):
		self.assertEqual(derive_country([["XK"]]), "")

	def test_an_unknown_code_is_dropped_beside_a_known_one(self):
		self.assertEqual(derive_country([["XK", "PT"]]), "PT")


class PapersMixin:
	"""Authors with papers whose institutions have given countries."""

	counter = 0
	institutions = None

	def institution(self, code):
		if self.institutions is None:
			self.institutions = {}
		if code not in self.institutions:
			self.institutions[code] = Institution.objects.create(
				openalex_id=f"I{len(self.institutions) + 1}", name=f"Uni {code}", country_code=code
			)
		return self.institutions[code]

	def author(self, name="Ada", country=None, source=""):
		author = Authors.objects.create(given_name=name, family_name="Lovelace")
		if country:
			Authors.objects.filter(pk=author.pk).update(country=country, country_source=source)
			author.refresh_from_db()
		return author

	def paper(self, author, codes, year=2020):
		"""An authorship on a new article, naming institutions in the order given."""
		self.counter = self.counter + 1
		article = Articles.objects.create(
			title=f"Paper {self.counter}", link=f"https://ex.org/{self.counter}", published_date=_date(year)
		)
		row = ArticleAuthorship.objects.create(
			article=article, author=author, position="middle", author_index=0
		)
		for code in codes:
			row.institutions.add(self.institution(code))
		return article

	def state(self, author):
		author.refresh_from_db()
		return (author.country.code or None, author.country_source)


class RecomputeAuthorCountriesTest(PapersMixin, TestCase):
	def test_fills_a_null_country(self):
		author = self.author()
		Authors.objects.filter(pk=author.pk).update(country=None)
		self.paper(author, ["PT"])

		result = recompute_author_countries([author.pk])

		self.assertEqual((result["filled"], result["updated"]), (1, 0))
		self.assertEqual(self.state(author), ("PT", Source.OPENALEX))

	def test_fills_an_empty_string_country(self):
		author = self.author()
		Authors.objects.filter(pk=author.pk).update(country="")
		self.paper(author, ["ES"])

		recompute_author_countries([author.pk])

		self.assertEqual(self.state(author), ("ES", Source.OPENALEX))

	def test_updates_its_own_value_when_the_author_moves(self):
		author = self.author(country="PT", source=Source.OPENALEX)
		self.paper(author, ["DE"], year=2024)

		result = recompute_author_countries([author.pk])

		self.assertEqual((result["filled"], result["updated"]), (0, 1))
		self.assertEqual(self.state(author), ("DE", Source.OPENALEX))

	def test_never_touches_manual_orcid_or_unknown_origin(self):
		authors = {
			source: self.author(f"A{i}", country="US", source=source)
			for i, source in enumerate([Source.MANUAL, Source.ORCID, ""])
		}
		for author in authors.values():
			self.paper(author, ["PT"])

		result = recompute_author_countries([a.pk for a in authors.values()])

		self.assertEqual((result["filled"], result["updated"]), (0, 0))
		for source, author in authors.items():
			self.assertEqual(self.state(author), ("US", source))

	def test_keeps_an_openalex_country_when_nothing_can_be_derived(self):
		author = self.author(country="PT", source=Source.OPENALEX)
		self.paper(author, [])
		self.paper(author, ["XK"])

		result = recompute_author_countries([author.pk])

		self.assertEqual((result["filled"], result["updated"]), (0, 0))
		self.assertEqual(self.state(author), ("PT", Source.OPENALEX))

	def test_an_author_with_no_authorships_stays_empty(self):
		author = self.author()

		recompute_author_countries([author.pk])

		self.assertEqual(self.state(author), (None, ""))

	def test_undated_papers_come_last(self):
		author = self.author()
		self.paper(author, ["PT"], year=None)
		self.paper(author, ["ES"], year=2001)

		recompute_author_countries([author.pk])

		self.assertEqual(self.state(author), ("ES", Source.OPENALEX))

	def test_equal_dates_go_to_the_highest_article_id(self):
		author = self.author()
		self.paper(author, ["PT"], year=2020)
		self.paper(author, ["ES"], year=2020)

		recompute_author_countries([author.pk])

		self.assertEqual(self.state(author), ("ES", Source.OPENALEX))

	def test_the_listed_order_of_institutions_settles_a_tie_within_a_paper(self):
		# PT's institution is created first, so only the listed order puts ES ahead.
		self.institution("PT")
		author = self.author()
		self.paper(author, ["ES", "PT"])

		recompute_author_countries([author.pk])

		self.assertEqual(self.state(author), ("ES", Source.OPENALEX))

	def test_blank_institution_countries_are_ignored(self):
		author = self.author()
		self.paper(author, ["", "PT"])

		recompute_author_countries([author.pk])

		self.assertEqual(self.state(author), ("PT", Source.OPENALEX))

	def test_a_second_run_changes_nothing(self):
		fresh = self.author("Fresh")
		moved = self.author("Moved", country="PT", source=Source.OPENALEX)
		self.paper(fresh, ["FR"])
		self.paper(moved, ["DE"])

		first = recompute_author_countries([fresh.pk, moved.pk])
		second = recompute_author_countries([fresh.pk, moved.pk])

		self.assertEqual((first["filled"], first["updated"]), (1, 1))
		self.assertEqual((second["filled"], second["updated"]), (0, 0))

	def test_a_dry_run_counts_but_writes_nothing(self):
		author = self.author()
		self.paper(author, ["PT"])

		result = recompute_author_countries([author.pk], dry_run=True)

		self.assertEqual(result["filled"], 1)
		self.assertEqual(self.state(author), (None, ""))

	def test_adds_no_history_row(self):
		author = self.author()
		self.paper(author, ["PT"])
		before = author.history.count()

		recompute_author_countries([author.pk])

		self.assertEqual(author.history.count(), before)

	def test_queries_per_batch_do_not_grow_with_the_authors(self):
		def run(count):
			authors = [self.author(f"N{count}-{i}") for i in range(count)]
			for author in authors:
				self.paper(author, ["PT"])
			with CaptureQueriesContext(connection) as queries:
				recompute_author_countries([a.pk for a in authors])
			return len(queries)

		self.assertEqual(run(2), run(8))

	def test_batches_are_written_separately(self):
		authors = [self.author(f"B{i}") for i in range(3)]
		for author in authors:
			self.paper(author, ["PT"])

		with patch("gregory.services.author_country.BATCH_SIZE", 2):
			with CaptureQueriesContext(connection) as queries:
				result = recompute_author_countries([a.pk for a in authors])

		self.assertEqual(result["filled"], 3)
		updates = [q for q in queries if q["sql"].startswith('UPDATE "authors"')]
		self.assertEqual(len(updates), 2)


class RecomputeCommandTest(PapersMixin, TestCase):
	def run_command(self, *args):
		out = StringIO()
		call_command("recompute_author_countries", *args, stdout=out)
		return out.getvalue()

	def test_dry_run_reports_and_writes_nothing(self):
		author = self.author()
		self.paper(author, ["PT"])

		out = self.run_command("--dry-run")

		self.assertIn("1 countries filled, 0 updated", out)
		self.assertEqual(self.state(author), (None, ""))

	def test_fills_every_author_with_authorships(self):
		with_paper = self.author("With")
		without = self.author("Without")
		self.paper(with_paper, ["PT"])

		out = self.run_command()

		self.assertIn("1 authors checked: 1 countries filled, 0 updated", out)
		self.assertEqual(self.state(with_paper), ("PT", Source.OPENALEX))
		self.assertEqual(self.state(without), (None, ""))

	def test_one_author_only(self):
		first = self.author("First")
		second = self.author("Second")
		self.paper(first, ["PT"])
		self.paper(second, ["ES"])

		self.run_command("--author-id", str(first.pk))

		self.assertEqual(self.state(first), ("PT", Source.OPENALEX))
		self.assertEqual(self.state(second), (None, ""))

	def test_an_unknown_author_is_an_error(self):
		with self.assertRaises(CommandError):
			self.run_command("--author-id", "999999")

	def test_a_kept_country_is_reported(self):
		author = self.author(country="US", source=Source.MANUAL)
		self.paper(author, ["PT"])

		out = self.run_command("--author-id", str(author.pk))

		self.assertIn("keeps country US (manual)", out)
		self.assertEqual(self.state(author), ("US", Source.MANUAL))

	def test_orcid_and_unknown_origin_countries_are_reported_as_kept(self):
		orcid = self.author("Orcid", country="US", source=Source.ORCID)
		unknown = self.author("Unknown", country="US", source="")
		for author in (orcid, unknown):
			self.paper(author, ["PT"])

		self.assertIn("keeps country US (orcid)", self.run_command("--author-id", str(orcid.pk)))
		self.assertIn(
			"keeps country US (unknown origin)", self.run_command("--author-id", str(unknown.pk))
		)

	def test_a_second_run_changes_nothing(self):
		author = self.author()
		self.paper(author, ["PT"])
		self.run_command()

		out = self.run_command()

		self.assertIn("0 countries filled, 0 updated", out)


class MergeRecomputeTest(PapersMixin, TestCase):
	def test_the_survivors_derived_country_follows_the_combined_papers(self):
		keep = self.author("Keep", country="PT", source=Source.OPENALEX)
		gone = self.author("Gone")
		self.paper(keep, ["PT"], year=2018)
		self.paper(gone, ["ES"], year=2024)

		merge_authors(keep, [gone])

		# The object merge_authors was given already carries the recomputed values.
		self.assertEqual((keep.country.code, keep.country_source), ("ES", Source.OPENALEX))
		self.assertEqual(self.state(keep), ("ES", Source.OPENALEX))

	def test_an_orcid_country_from_the_removed_author_beats_a_derived_one(self):
		keep = self.author("Keep", country="PT", source=Source.OPENALEX)
		gone = self.author("Gone", country="US", source=Source.ORCID)
		self.paper(keep, ["PT"])
		self.paper(gone, ["ES"])

		merge_authors(keep, [gone])

		self.assertEqual(self.state(keep), ("US", Source.ORCID))

	def test_a_survivor_without_a_country_gets_one_from_the_combined_papers(self):
		keep = self.author("Keep")
		gone = self.author("Gone")
		self.paper(gone, ["FR"])

		merge_authors(keep, [gone])

		self.assertEqual(self.state(keep), ("FR", Source.OPENALEX))


class FetchRecomputeTest(TestCase):
	def setUp(self):
		patcher = patch("gregory.utils.openalex._sleep")
		patcher.start()
		self.addCleanup(patcher.stop)

	def fetch(self):
		out = StringIO()
		with patch(
			"gregory.management.commands.fetch_openalex_authorships.OpenAlexClient.works_by_doi"
		) as works:
			works.side_effect = lambda dois: {d: w for d, w in WORKS.items() if d in dois}
			call_command("fetch_openalex_authorships", stdout=out)
		return out.getvalue()

	def make(self):
		article = Articles.objects.create(title="A", link="https://ex.org/a", doi=DOI_A)
		author = Authors.objects.create(given_name="Ruth", family_name="Harvey")
		article.authors.add(author)
		return author

	def test_a_run_fills_the_matched_authors_country(self):
		author = self.make()

		out = self.fetch()

		author.refresh_from_db()
		self.assertEqual((author.country.code, author.country_source), ("GB", Source.OPENALEX))
		self.assertIn("Author countries from OpenAlex: 1 filled, 0 updated.", out)

	def test_a_manual_country_is_left_alone(self):
		author = self.make()
		Authors.objects.filter(pk=author.pk).update(country="PT", country_source=Source.MANUAL)

		self.fetch()

		author.refresh_from_db()
		self.assertEqual((author.country.code, author.country_source), ("PT", Source.MANUAL))
