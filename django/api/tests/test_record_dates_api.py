"""
created_at / updated_at on /sources/, /subjects/ and /categories/, their
created_* / updated_* filters and ordering, and last_updated on /articles/.

Dates are set with QuerySet.update(), which neither moves auto_now columns nor
records history, so the fixture dates are exactly what the test says.
"""

import csv
import io
from datetime import datetime, timezone as dt_timezone

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from api.tests.visibility_helpers import private_site_publishing, publish_subjects
from gregory.models import (
	Articles,
	OrganizationApiSettings,
	Sources,
	Subject,
	Team,
	TeamCategory,
)
from mcpauth.tests.helpers import make_org

UTC = dt_timezone.utc


def at(*args):
	return datetime(*args, tzinfo=UTC)


# name -> (created_at, updated_at); "none" has neither, as an unbackfilled row.
DATES = {
	"old": (at(2026, 1, 10, 9, 0), at(2026, 2, 1, 9, 0)),
	"mid": (at(2026, 6, 15, 23, 30), at(2026, 6, 16, 8, 0)),
	"new": (at(2026, 12, 1, 0, 0), at(2026, 12, 14, 12, 0)),
	"none": (None, None),
}


def names(response):
	assert response.status_code == 200, response.content
	data = response.data
	rows = data["results"] if isinstance(data, dict) and "results" in data else data
	return [r.get("name") or r.get("subject_name") or r.get("category_name") for r in rows]


class RecordDatesApiTests(TestCase):
	@classmethod
	def setUpTestData(cls):
		org = make_org("Record Dates Org")
		# The team-addressed categories route also checks the team's organisation.
		OrganizationApiSettings.objects.filter(organization=org).update(make_api_public=True)
		cls.team = Team.objects.create(organization=org, name="Record team", slug="record-team")
		cls.subjects = {}
		cls.sources = {}
		cls.categories = {}
		for key, (created, updated) in DATES.items():
			subject = Subject.objects.create(
				team=cls.team, subject_name=key, subject_slug=f"subj-{key}"
			)
			Subject.objects.filter(pk=subject.pk).update(created_at=created, updated_at=updated)
			cls.subjects[key] = subject
			source = Sources.objects.create(name=key, subject=subject, team=cls.team)
			Sources.objects.filter(pk=source.pk).update(created_at=created, updated_at=updated)
			cls.sources[key] = source
			category = TeamCategory.objects.create(
				team=cls.team, category_name=key, category_slug=f"cat-{key}"
			)
			category.subjects.add(subject)
			TeamCategory.objects.filter(pk=category.pk).update(
				created_at=created, updated_at=updated
			)
			cls.categories[key] = category
		cls.org = org
		cls.site = publish_subjects(*cls.subjects.values(), organization=org)

	def setUp(self):
		cache.clear()
		self.client = APIClient()

	# The three endpoints share one filter and ordering contract, so each test
	# runs against all of them.
	ENDPOINTS = ("/sources/", "/subjects/", "/categories/")

	def get(self, path, **params):
		return self.client.get(path, {"site_id": self.site.pk, **params})

	def each(self):
		for path in self.ENDPOINTS:
			with self.subTest(path=path):
				yield path

	# --- fields ---

	def test_fields_in_list_and_detail(self):
		for path, objs in (
			("/sources/", self.sources),
			("/subjects/", self.subjects),
			("/categories/", self.categories),
		):
			with self.subTest(path=path):
				rows = self.get(path).data["results"]
				self.assertTrue(rows)
				for row in rows:
					self.assertIn("created_at", row)
					self.assertIn("updated_at", row)
					self.assertNotIn("created_at_estimated", row)
				pk = {"/sources/": "source_id"}.get(path, "id")
				obj = objs["old"]
				detail = self.get(f"{path}{obj.pk}/")
				self.assertEqual(detail.status_code, 200)
				self.assertTrue(detail.data["created_at"].startswith("2026-01-10T09:00:00"))
				self.assertTrue(detail.data["updated_at"].startswith("2026-02-01T09:00:00"))
				self.assertEqual(detail.data[pk], obj.pk)

	def test_empty_dates_are_null(self):
		for path, objs in (
			("/sources/", self.sources),
			("/subjects/", self.subjects),
			("/categories/", self.categories),
		):
			with self.subTest(path=path):
				detail = self.get(f"{path}{objs['none'].pk}/")
				self.assertEqual(detail.status_code, 200)
				self.assertIsNone(detail.data["created_at"])
				self.assertIsNone(detail.data["updated_at"])

	def test_team_subject_categories_route_carries_the_dates(self):
		response = self.client.get(
			f"/teams/{self.team.pk}/subjects/{self.subjects['old'].pk}/categories/",
			{"site_id": self.site.pk},
		)
		self.assertEqual(response.status_code, 200)
		rows = response.data["results"] if isinstance(response.data, dict) else response.data
		self.assertEqual(len(rows), 1)
		self.assertTrue(rows[0]["created_at"].startswith("2026-01-10T09:00:00"))
		self.assertTrue(rows[0]["updated_at"].startswith("2026-02-01T09:00:00"))

	def test_team_subject_categories_route_null_when_empty(self):
		response = self.client.get(
			f"/teams/{self.team.pk}/subjects/{self.subjects['none'].pk}/categories/",
			{"site_id": self.site.pk},
		)
		rows = response.data["results"] if isinstance(response.data, dict) else response.data
		self.assertIsNone(rows[0]["created_at"])
		self.assertIsNone(rows[0]["updated_at"])

	def test_nested_subjects_on_articles_carry_the_dates(self):
		article = Articles.objects.create(title="nested", link="https://a.test/nested")
		article.subjects.add(self.subjects["old"])
		article.teams.add(self.team)
		response = self.get(f"/articles/{article.pk}/")
		self.assertEqual(response.status_code, 200, response.content)
		subject = response.data["subjects"][0]
		self.assertTrue(subject["created_at"].startswith("2026-01-10T09:00:00"))

	# --- filters ---

	def test_created_after_date_starts_at_midnight(self):
		for path in self.each():
			self.assertEqual(
				sorted(names(self.get(path, created_after="2026-06-15"))), ["mid", "new"]
			)

	def test_created_before_date_includes_the_whole_day(self):
		# "mid" was created at 23:30 on the 15th: a date bound keeps it.
		for path in self.each():
			self.assertEqual(
				sorted(names(self.get(path, created_before="2026-06-15"))), ["mid", "old"]
			)
			self.assertEqual(names(self.get(path, created_before="2026-06-14")), ["old"])

	def test_datetime_bounds_are_exact_and_inclusive(self):
		for path in self.each():
			self.assertEqual(
				sorted(names(self.get(path, created_before="2026-06-15T23:30:00Z"))),
				["mid", "old"],
			)
			self.assertEqual(
				names(self.get(path, created_before="2026-06-15T23:29:59Z")), ["old"]
			)
			self.assertEqual(
				sorted(names(self.get(path, created_after="2026-06-15T23:30:00Z"))),
				["mid", "new"],
			)
			self.assertEqual(
				names(self.get(path, created_after="2026-06-15T23:30:01Z")), ["new"]
			)

	def test_updated_filters(self):
		for path in self.each():
			self.assertEqual(
				sorted(names(self.get(path, updated_after="2026-06-16"))), ["mid", "new"]
			)
			self.assertEqual(
				sorted(names(self.get(path, updated_before="2026-06-16"))), ["mid", "old"]
			)
			self.assertEqual(
				names(self.get(path, updated_after="2026-06-16T08:00:01Z")), ["new"]
			)
			self.assertEqual(
				names(self.get(path, updated_before="2026-02-01T08:59:59Z")), []
			)

	def test_window_combines_bounds(self):
		for path in self.each():
			self.assertEqual(
				names(
					self.get(
						path, created_after="2026-03-01", created_before="2026-11-30"
					)
				),
				["mid"],
			)

	def test_rows_with_no_date_match_no_bound(self):
		for path in self.each():
			for param, value in (
				("created_after", "1900-01-01"),
				("created_before", "2999-12-31"),
				("updated_after", "1900-01-01"),
				("updated_before", "2999-12-31"),
			):
				with self.subTest(path=path, param=param):
					self.assertNotIn("none", names(self.get(path, **{param: value})))

	def test_invalid_values_return_400(self):
		for path in self.each():
			for param in ("created_after", "created_before", "updated_after", "updated_before"):
				with self.subTest(path=path, param=param):
					self.assertEqual(self.get(path, **{param: "not-a-date"}).status_code, 400)

	# --- ordering ---

	def test_ordering_puts_empty_dates_last_in_both_directions(self):
		for path in self.each():
			for field, asc in (
				("created_at", ["old", "mid", "new", "none"]),
				("updated_at", ["old", "mid", "new", "none"]),
			):
				with self.subTest(path=path, field=field):
					self.assertEqual(names(self.get(path, ordering=field)), asc)
					self.assertEqual(
						names(self.get(path, ordering=f"-{field}")),
						["new", "mid", "old", "none"],
					)

	def test_default_ordering_is_unchanged(self):
		self.assertEqual(names(self.get("/sources/")), ["mid", "new", "none", "old"])
		self.assertEqual(
			[r["id"] for r in self.get("/subjects/").data["results"]],
			sorted(s.pk for s in self.subjects.values()),
		)
		self.assertEqual(names(self.get("/categories/")), ["mid", "new", "none", "old"])

	def test_ties_have_a_stable_order(self):
		Sources.objects.all().update(created_at=at(2026, 3, 3, 3, 3))
		ids = [r["source_id"] for r in self.get("/sources/", ordering="created_at").data["results"]]
		self.assertEqual(ids, sorted(ids))

	def test_existing_orderings_still_work(self):
		self.assertEqual(names(self.get("/sources/", ordering="-name")), ["old", "none", "new", "mid"])
		self.assertEqual(
			names(self.get("/categories/", ordering="-category_name")),
			["old", "none", "new", "mid"],
		)

	# --- articles ---

	def test_article_json_and_csv_have_last_updated(self):
		article = Articles.objects.create(title="dated", link="https://a.test/dated")
		article.subjects.add(self.subjects["old"])
		article.teams.add(self.team)
		moment = at(2026, 12, 10, 10, 0)
		Articles.objects.filter(pk=article.pk).update(last_updated=moment)

		detail = self.get(f"/articles/{article.pk}/")
		self.assertEqual(detail.status_code, 200)
		self.assertTrue(detail.data["last_updated"].startswith("2026-12-10T10:00:00"))
		listed = self.get("/articles/").data["results"]
		self.assertTrue(all("last_updated" in row for row in listed))

		response = self.client.get("/articles/", {"site_id": self.site.pk, "format": "csv"})
		self.assertEqual(response.status_code, 200)
		body = b"".join(response.streaming_content).decode("utf-8")
		header = next(csv.reader(io.StringIO(body)))
		self.assertEqual(header.index("last_updated"), header.index("discovery_date") + 1)

	# --- visibility ---

	def test_filters_and_ordering_do_not_reveal_hidden_rows(self):
		hidden_org = make_org("Hidden Org")
		hidden_team = Team.objects.create(organization=hidden_org, name="Hidden", slug="hidden")
		hidden_subject = Subject.objects.create(
			team=hidden_team, subject_name="hidden", subject_slug="hidden"
		)
		hidden_source = Sources.objects.create(
			name="hidden", subject=hidden_subject, team=hidden_team
		)
		hidden_category = TeamCategory.objects.create(
			team=hidden_team, category_name="hidden", category_slug="hidden-cat"
		)
		hidden_category.subjects.add(hidden_subject)
		moment = at(2026, 12, 15, 0, 0)
		Subject.objects.filter(pk=hidden_subject.pk).update(created_at=moment, updated_at=moment)
		Sources.objects.filter(pk=hidden_source.pk).update(created_at=moment, updated_at=moment)
		TeamCategory.objects.filter(pk=hidden_category.pk).update(
			created_at=moment, updated_at=moment
		)
		private_site_publishing(hidden_subject, organization=hidden_org)
		for path in self.each():
			for params in (
				{"created_after": "2026-12-15"},
				{"updated_after": "2026-12-15"},
				{"ordering": "-created_at"},
				{"ordering": "-updated_at"},
			):
				with self.subTest(path=path, params=params):
					self.assertNotIn("hidden", names(self.get(path, **params)))
					self.assertNotIn("hidden", names(self.client.get(path, params)))
		self.assertEqual(self.get(f"/subjects/{hidden_subject.pk}/").status_code, 404)
