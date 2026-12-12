"""``country_source`` on the full author record: ``/authors/``, ``/authors/{id}/`` and
``/authors/search/`` (JSON and CSV), and nowhere else.

Run with:
    pytest api/tests/test_author_country_source.py
"""

import csv
import io

from django_countries.fields import Country

from api.serializers import (
	ArticleAuthorSerializer,
	AuthorSerializer,
	CategoryTopAuthorSerializer,
	CoauthorSerializer,
)
from api.tests.test_author_include_lab import AuthorLabBase
from api.tests.test_labs_api import make_author
from gregory.models import Authors


class CountrySourceBase(AuthorLabBase):
	def setUp(self):
		super().setUp()
		self.manual = self.author("manual", "PT", Authors.CountrySource.MANUAL)
		self.orcid = self.author("orcid", "US", Authors.CountrySource.ORCID)
		self.openalex = self.author("openalex", "DE", Authors.CountrySource.OPENALEX)
		self.unknown = self.author("unknown", "FR", "")
		self.nothing = self.author("nothing", None, "")
		self.publish(self.manual, self.orcid, self.openalex, self.unknown, self.nothing)
		self.expected = {
			self.manual.author_id: ("PT", "manual"),
			self.orcid.author_id: ("US", "orcid"),
			self.openalex.author_id: ("DE", "openalex"),
			self.unknown.author_id: ("FR", None),
			self.nothing.author_id: (None, None),
		}
		self.search = {"team_id": self.team.id, "subject_id": self.s1.id}

	def author(self, name, country, source):
		author = make_author(given=name.title())
		author.country = Country(country) if country else None
		author.country_source = source
		author.save()
		return author

	def assert_rows(self, rows):
		for author_id, (country, source) in self.expected.items():
			self.assertEqual(rows[author_id]["country"], country, author_id)
			self.assertEqual(rows[author_id]["country_source"], source, author_id)

	def csv_rows(self, resp):
		self.assertEqual(resp.status_code, 200)
		content = b"".join(resp.streaming_content) if resp.streaming else resp.content
		return {
			int(row["author_id"]): row
			for row in csv.DictReader(io.StringIO(content.decode()))
		}

	def assert_csv(self, rows):
		for author_id, (country, source) in self.expected.items():
			self.assertEqual(rows[author_id]["country"], country or "", author_id)
			self.assertEqual(rows[author_id]["country_source"], source or "", author_id)


class JsonTests(CountrySourceBase):
	def test_list(self):
		self.assert_rows(self.by_id(self.get("/authors/")))

	def test_detail(self):
		for author_id, (country, source) in self.expected.items():
			data = self.get(f"/authors/{author_id}/").json()
			self.assertEqual((data["country"], data["country_source"]), (country, source))

	def test_search(self):
		self.assert_rows(self.by_id(self.get("/authors/search/", **self.search)))

	def test_post_search(self):
		from django.core.cache import cache

		cache.clear()
		resp = self.client.post("/authors/search/", self.search, format="json")
		self.assert_rows(self.by_id(resp))

	def test_country_filter_matches_every_source(self):
		for code, author in (("PT", self.manual), ("US", self.orcid), ("DE", self.openalex)):
			rows = self.by_id(self.get("/authors/", country=code))
			self.assertEqual(list(rows), [author.author_id])
			self.assertEqual(
				rows[author.author_id]["country_source"],
				author.country_source,
			)

	def test_key_follows_country(self):
		keys = list(self.get(f"/authors/{self.manual.author_id}/").json())
		self.assertEqual(keys.index("country_source"), keys.index("country") + 1)


class CsvTests(CountrySourceBase):
	def test_list_has_the_column(self):
		self.assert_csv(self.csv_rows(self.get("/authors/", format="csv")))

	def test_search_has_the_column(self):
		self.assert_csv(
			self.csv_rows(self.get("/authors/search/", format="csv", **self.search))
		)

	def test_search_all_results_has_the_column(self):
		self.assert_csv(
			self.csv_rows(
				self.get("/authors/search/", format="csv", all_results="true", **self.search)
			)
		)


class ShortFormsTests(CountrySourceBase):
	def test_short_forms_do_not_carry_it(self):
		for serializer in (
			ArticleAuthorSerializer,
			CategoryTopAuthorSerializer,
			CoauthorSerializer,
		):
			self.assertNotIn("country_source", serializer.Meta.fields, serializer.__name__)

	def test_authors_inside_an_article_do_not_carry_it(self):
		for article in self.get("/articles/").json()["results"]:
			for author in article["authors"]:
				self.assertNotIn("country_source", author)

	def test_full_record_serializer_does(self):
		self.assertIn("country_source", AuthorSerializer.Meta.fields)
