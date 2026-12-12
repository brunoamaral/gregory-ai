"""
The Authors admin and ``country_source``: a country typed in the form is marked manual,
clearing it hands the author back to the automatic sources, and the source is read-only.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from gregory.models import Authors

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

	def post(self, url=None, **changes):
		url = url or self.url
		response = self.client.get(url)
		data = {
			k: v
			for k, v in response.context["adminform"].form.initial.items()
			if v is not None and not isinstance(v, list)
		}
		for formset in response.context["inline_admin_formsets"]:
			mgmt = formset.formset.management_form
			for name, field in mgmt.fields.items():
				data[f"{mgmt.prefix}-{name}"] = mgmt.initial.get(name, field.initial) or 0
		data.update(changes)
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
