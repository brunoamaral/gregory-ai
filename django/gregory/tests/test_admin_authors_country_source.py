"""
The Authors admin and ``country_source``: a country typed in the form is marked manual,
clearing it hands the author back to the automatic sources, and the source is read-only.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from gregory.models import ArticleAuthorship, Articles, Authors, Institution

User = get_user_model()
Source = Authors.CountrySource


class AuthorsAdminCountrySourceTest(TestCase):
	def setUp(self):
		self.author = Authors.objects.create(given_name="Ada", family_name="Lovelace")
		self.superuser = User.objects.create_superuser(
			username="admin", email="admin@example.com", password="pw"
		)
		self.client.force_login(self.superuser)
		self.url = reverse("admin:gregory_authors_change", args=[self.author.pk])

	def set_country(self, country, source):
		Authors.objects.filter(pk=self.author.pk).update(country=country, country_source=source)

	def open_form(self, url=None):
		"""The data a browser would post back from the form as it is now."""
		response = self.client.get(url or self.url)
		form = response.context["adminform"].form
		data = {
			k: v
			for k, v in form.initial.items()
			if v is not None and not isinstance(v, list)
		}
		# The hidden copy of the country the form was opened with.
		data["initial-country"] = str(form.initial.get("country") or "")
		data["country"] = data["initial-country"]
		for formset in response.context["inline_admin_formsets"]:
			mgmt = formset.formset.management_form
			for name, field in mgmt.fields.items():
				data[f"{mgmt.prefix}-{name}"] = mgmt.initial.get(name, field.initial) or 0
		return data

	def post(self, url=None, **changes):
		return self.submit(self.open_form(url), url=url, **changes)

	def submit(self, data, url=None, **changes):
		url = url or self.url
		data = {**data, **changes}
		response = self.client.post(url, data)
		self.assertEqual(response.status_code, 302, getattr(response.context, "get", lambda *_: None)("errors"))
		self.author.refresh_from_db()
		return response

	def test_source_is_shown_but_not_editable(self):
		response = self.client.get(self.url)

		self.assertNotIn("country_source", response.context["adminform"].form.fields)
		self.assertIn("country_source", response.context["adminform"].model_admin.readonly_fields)

	def test_posting_the_form_cannot_set_the_source(self):
		self.post(country_source="orcid")

		self.assertEqual(self.author.country_source, "")

	def test_changing_the_country_marks_it_manual(self):
		self.set_country("US", Source.OPENALEX)

		self.post(country="PT")

		self.assertEqual((self.author.country, self.author.country_source), ("PT", Source.MANUAL))

	def test_setting_a_first_country_marks_it_manual(self):
		self.post(country="PT")

		self.assertEqual((self.author.country, self.author.country_source), ("PT", Source.MANUAL))

	def test_saving_another_field_leaves_the_source_alone(self):
		self.set_country("US", Source.OPENALEX)
		self.author.refresh_from_db()

		self.post(given_name="Augusta")

		self.assertEqual(self.author.given_name, "Augusta")
		self.assertEqual((self.author.country, self.author.country_source), ("US", Source.OPENALEX))

	def test_clearing_the_country_empties_both(self):
		self.set_country("PT", Source.MANUAL)

		self.post(country="")

		self.assertFalse(self.author.country)
		self.assertEqual(self.author.country_source, "")

	def test_adding_an_author_with_a_country_marks_it_manual(self):
		add_url = reverse("admin:gregory_authors_add")

		self.post(
			url=add_url,
			given_name="New",
			family_name="Author",
			country="DE",
		)

		author = Authors.objects.get(given_name="New", family_name="Author")
		self.assertEqual((author.country, author.country_source), ("DE", Source.MANUAL))

	def test_adding_an_author_without_a_country_leaves_the_source_empty(self):
		add_url = reverse("admin:gregory_authors_add")

		self.post(url=add_url, given_name="Plain", family_name="Author")

		author = Authors.objects.get(given_name="Plain", family_name="Author")
		self.assertEqual((author.country, author.country_source), ("", ""))

	def test_a_country_set_while_the_form_was_open_is_not_pinned_as_manual(self):
		self.set_country("US", Source.ORCID)
		data = self.open_form()
		# The ORCID sync changes the country while the page is open.
		self.set_country("GB", Source.ORCID)

		self.submit(data, given_name="Augusta")

		self.assertEqual(self.author.given_name, "Augusta")
		self.assertEqual((self.author.country, self.author.country_source), ("GB", Source.ORCID))

	def test_a_real_edit_wins_over_a_country_set_while_the_form_was_open(self):
		self.set_country("US", Source.ORCID)
		data = self.open_form()
		self.set_country("GB", Source.ORCID)

		self.submit(data, country="PT")

		self.assertEqual((self.author.country, self.author.country_source), ("PT", Source.MANUAL))

	def test_clearing_wins_over_a_country_set_while_the_form_was_open(self):
		self.set_country("US", Source.ORCID)
		data = self.open_form()
		self.set_country("GB", Source.ORCID)

		self.submit(data, country="")

		self.assertFalse(self.author.country)
		self.assertEqual(self.author.country_source, "")

	def test_clearing_the_country_derives_it_again_from_openalex(self):
		self.set_country("US", Source.MANUAL)
		article = Articles.objects.create(title="P", link="https://ex.org/p")
		row = ArticleAuthorship.objects.create(
			article=article, author=self.author, position="first", author_index=0
		)
		row.institutions.add(Institution.objects.create(openalex_id="I1", name="Uni", country_code="PT"))

		response = self.post(country="")

		self.assertEqual((self.author.country, self.author.country_source), ("PT", Source.OPENALEX))
		follow = self.client.get(response.url)
		self.assertContains(follow, "Country cleared. It is now Portugal")

	def test_clearing_the_country_with_nothing_to_derive_leaves_it_empty(self):
		self.set_country("US", Source.MANUAL)

		response = self.post(country="")

		self.assertFalse(self.author.country)
		self.assertEqual(self.author.country_source, "")
		self.assertContains(self.client.get(response.url), "No country could be worked out")

	def test_saving_another_field_does_not_derive_a_country(self):
		article = Articles.objects.create(title="P", link="https://ex.org/p")
		row = ArticleAuthorship.objects.create(
			article=article, author=self.author, position="first", author_index=0
		)
		row.institutions.add(Institution.objects.create(openalex_id="I1", name="Uni", country_code="PT"))

		self.post(given_name="Augusta")

		self.assertFalse(self.author.country)


class CountrySourceFilterTest(TestCase):
	def setUp(self):
		self.superuser = User.objects.create_superuser(
			username="admin", email="admin@example.com", password="pw"
		)
		self.client.force_login(self.superuser)
		make = lambda name, country, source: Authors.objects.filter(
			pk=Authors.objects.create(given_name=name, family_name="Filter").pk
		).update(country=country, country_source=source)
		for name, country, source in [
			("manual", "PT", "manual"),
			("orcid", "PT", "orcid"),
			("openalex", "PT", "openalex"),
			("unknown", "PT", ""),
			("null", None, ""),
			("blank", "", ""),
		]:
			make(name, country, source)

	def names(self, value=None):
		params = {"country_source": value} if value else {}
		response = self.client.get(reverse("admin:gregory_authors_changelist"), params)
		self.assertEqual(response.status_code, 200)
		return sorted(a.given_name for a in response.context["cl"].result_list)

	def test_every_option(self):
		self.assertEqual(self.names("manual"), ["manual"])
		self.assertEqual(self.names("orcid"), ["orcid"])
		self.assertEqual(self.names("openalex"), ["openalex"])
		self.assertEqual(self.names("unknown"), ["unknown"])

	def test_no_choice_shows_everyone(self):
		self.assertEqual(
			self.names(), ["blank", "manual", "null", "openalex", "orcid", "unknown"]
		)

	def test_the_filter_lists_the_unknown_origin_option(self):
		response = self.client.get(reverse("admin:gregory_authors_changelist"))

		self.assertContains(response, "Unknown origin")
