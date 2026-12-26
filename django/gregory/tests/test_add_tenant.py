"""``add_tenant``: a new tenant's records, closed to the public."""

from io import StringIO

from django.contrib.sites.models import Site
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from organizations.models import Organization

from gregory.models import OrganizationApiSettings, OrganizationSite, Sources, Subject, Team
from gregory.site_resolution import public_sites
from sitesettings.models import CustomSetting
from subscriptions.models import Lists

ARGS = {"domain": "example.org", "name": "Example Trust", "admin_email": "someone@example.org"}


def run(commit=True, **overrides):
	out = StringIO()
	call_command("add_tenant", commit=commit, stdout=out, **{**ARGS, **overrides})
	return out.getvalue()


def counts():
	return [
		m.objects.count() for m in (Site, Organization, OrganizationSite, CustomSetting, OrganizationApiSettings)
	] + [Team.all_objects.count()]


class AddTenantTests(TestCase):
	def _refused(self, message, **overrides):
		before = counts()
		with self.assertRaisesMessage(CommandError, message):
			run(**overrides)
		self.assertEqual(counts(), before)

	def test_creates_linked_records(self):
		run()
		site = Site.objects.get(domain="example.org")
		org = Organization.objects.get(name="Example Trust")
		link = OrganizationSite.objects.get(site=site)
		self.assertEqual((link.organization, link.is_default), (org, True))
		team = Team.objects.get(organization=org)
		self.assertEqual((team.name, team.slug), ("Example Trust", "example-trust"))
		custom = CustomSetting.objects.get(site=site)
		self.assertEqual(
			(custom.title, custom.admin_email, custom.api_domain),
			("Example Trust", "someone@example.org", "api.example.org"),
		)

	def test_everything_starts_closed(self):
		run()
		custom = CustomSetting.objects.get(site__domain="example.org")
		for field in ("api_public", "rss_enabled", "mcp_enabled", "generate_sitemap", "patents_enabled", "medicines_enabled"):
			self.assertFalse(getattr(custom, field), field)
		self.assertFalse(custom.scope_subjects.exists())
		org = Organization.objects.get(name="Example Trust")
		self.assertFalse(org.api_settings.make_api_public)
		self.assertFalse(Team.objects.get(organization=org).api_listed)
		self.assertNotIn("example.org", [s["domain"] for s in public_sites()])
		self.assertFalse(Subject.objects.exists() or Sources.objects.exists())

	def test_dry_run_saves_nothing(self):
		before = counts()
		out = run(commit=False)
		self.assertEqual(counts(), before)
		self.assertIn("nothing was saved", out)
		self.assertNotIn("Still to do", out)

	def test_dry_run_reports_the_same_problems(self):
		Organization.objects.create(name="Example Trust", slug="other")
		self._refused("already an organisation", commit=False)

	def test_second_run_changes_nothing(self):
		run()
		CustomSetting.objects.filter(site__domain="example.org").update(
			title="Edited", admin_email="edited@example.org", api_public=True
		)
		before = counts()
		out = run(admin_email="new@example.org")
		self.assertEqual(counts(), before)
		self.assertNotIn("  new ", out)
		custom = CustomSetting.objects.get(site__domain="example.org")
		self.assertEqual((custom.title, custom.admin_email, custom.api_public), ("Edited", "edited@example.org", True))
		self.assertIn("Already switched on: API", out)
		self.assertNotIn("nothing in it is public", out)

	def test_uses_a_bare_site_that_is_already_there(self):
		site = Site.objects.create(domain="example.org", name="Kept")
		run()
		site.refresh_from_db()
		self.assertEqual(site.name, "Kept")
		self.assertEqual(site.organization_sites.get().organization.name, "Example Trust")
		self.assertTrue(CustomSetting.objects.filter(site=site).exists())

	def test_unowned_site_with_data_is_refused(self):
		site = Site.objects.create(domain="example.org", name="Whose")
		custom = CustomSetting.objects.create(site=site, title="Whose")
		self._refused("belongs to no organisation")
		custom.delete()
		other = Organization.objects.create(name="Other")
		team = Team.objects.create(organization=other, name="Other", slug="other")
		# Old data: a list on a site its organisation does not own. save() now
		# refuses to create one, so insert it directly.
		Lists.objects.bulk_create([Lists(list_name="Other's list", team=team, site=site)])
		self._refused("belongs to no organisation")

	def test_site_stored_in_a_form_that_is_never_found_is_refused(self):
		for stored in ("Example.org", "example.org:443", "https://example.org"):
			with self.subTest(stored=stored):
				site = Site.objects.create(domain=stored, name="Stored")
				self._refused("Gregory cannot find it")
				site.delete()

	def test_subdomain_of_another_site_is_refused(self):
		run()
		self._refused("is part of example.org", domain="news.example.org", name="Someone Else")
		run(domain="news.example.org", title="News", existing_organization=True)
		self.assertEqual(Site.objects.get(domain="news.example.org").organization_sites.get().organization.name, "Example Trust")

	def test_existing_organisation_keeps_its_default_site(self):
		org = Organization.objects.create(name="Example Trust")
		old = Site.objects.create(domain="old.example", name="Old")
		OrganizationSite.objects.create(organization=org, site=old, is_default=False)
		run(existing_organization=True)
		self.assertFalse(org.organization_sites.filter(is_default=True).exists())

	def test_inactive_organisation_is_refused(self):
		Organization.objects.create(name="Example Trust", is_active=False)
		self._refused("is inactive", existing_organization=True)

	def test_organisation_name_is_compared_without_spaces(self):
		Organization.objects.create(name=" Example Trust ")
		self._refused("already an organisation")

	def test_renamed_team_is_not_created_again(self):
		run()
		Team.objects.filter(slug="example-trust").update(name="Editors")
		self.assertNotIn("  new ", run())
		run(team="Second")
		self.assertEqual(Team.objects.filter(organization__name="Example Trust").count(), 2)

	def test_says_what_is_already_public(self):
		run()
		org = Organization.objects.get(name="Example Trust")
		custom = CustomSetting.objects.get(site__domain="example.org")
		CustomSetting.objects.filter(pk=custom.pk).update(generate_sitemap=True)
		CustomSetting.objects.create(site=custom.site, title="Second row", api_public=True)
		OrganizationApiSettings.objects.filter(organization=org).update(make_api_public=True)
		for commit in (False, True):
			out = run(commit=commit)
			self.assertIn("Already switched on: API, sitemap, the organisation's own details", out)
			self.assertNotIn("nothing in it is public", out)

	def test_does_not_join_an_existing_organisation_silently(self):
		Organization.objects.create(name="EXAMPLE trust", slug="other")
		self._refused("already an organisation called 'EXAMPLE trust'")

	def test_adds_a_second_site_when_asked(self):
		run()
		run(domain="second.example", title="Second", existing_organization=True, team="Second")
		org = Organization.objects.get(name="Example Trust")
		self.assertEqual(
			sorted(org.organization_sites.values_list("site__domain", "is_default")),
			[("example.org", True), ("second.example", False)],
		)
		self.assertEqual(org.teams.count(), 2)

	def test_second_site_needs_its_own_title(self):
		run()
		self._refused("Use another --title", domain="second.example", existing_organization=True)

	def test_existing_organisation_must_exist(self):
		self._refused("there is none", existing_organization=True)

	def test_site_of_another_organisation_is_refused(self):
		run()
		self._refused("already belongs to another organisation, 'Example Trust'", name="Someone Else")

	def test_shared_api_address_is_refused(self):
		site = Site.objects.create(domain="other.example", name="Other")
		CustomSetting.objects.create(site=site, title="Other", api_domain="https://API.example.org/")
		self._refused("already the API address of other.example")

	def test_address_of_another_site_is_refused(self):
		site = Site.objects.create(domain="other.example", name="Other")
		CustomSetting.objects.create(site=site, title="Other", api_domain="data.third.example")
		self._refused("already the domain of another site", api_domain="other.example")
		self._refused("already the API address of other.example", domain="data.third.example")

	def test_inactive_team_is_refused(self):
		run()
		Team.objects.get(slug="example-trust").delete()
		self._refused("inactive")

	def test_taken_slug_gets_a_number(self):
		other = Organization.objects.create(name="Example-Trust")
		self.assertEqual(other.slug, "example-trust")
		Team.objects.create(organization=other, name="Other", slug="example-trust").delete()
		run()
		org = Organization.objects.get(name="Example Trust")
		self.assertEqual((org.slug, org.teams.get().slug), ("example-trust-2", "example-trust-2"))

	def test_name_without_latin_letters_uses_the_domain(self):
		run(name="研究")
		team = Team.objects.get(name="研究")
		self.assertEqual((team.slug, team.organization.slug), ("example-org", "example-org"))

	def test_long_domain(self):
		domain = "a." * 48 + "org"
		run(domain=domain)
		self.assertEqual(CustomSetting.objects.get(site__domain=domain).api_domain, f"api.{domain}")

	def test_long_name(self):
		name = "A very long name " * 8
		run(name=name)
		self.assertEqual(Organization.objects.get(name=name.strip()).teams.count(), 1)

	def test_bad_domains_are_refused(self):
		for domain in ("https://example.org", "example.org/x", "example.org:8000", "example", "a b.org", "a-.org", "exämple.org", ""):
			with self.subTest(domain=domain):
				self._refused("must be a plain domain", domain=domain)
		self._refused("without 'api.': example.org", domain="api.example.org")
		self._refused("without 'www.': example.org", domain="www.example.org")
		self._refused("--domain is too long", domain="a." * 60 + "org")
		self._refused("without 'gregory-ai.': example.org", domain="gregory-ai.example.org")
		self._refused("--api-domain must be", api_domain="https://api.example.org")

	def test_bad_email_is_refused(self):
		self._refused("valid email", admin_email="nobody")
		self._refused("cannot be blank", admin_email=" ")

	def test_blank_name_is_refused(self):
		self._refused("cannot be blank", name="  ")
		self._refused("cannot be blank", title="  ")

	@override_settings(ALLOWED_HOSTS=["localhost"])
	def test_says_when_the_api_address_is_not_accepted_yet(self):
		self.assertIn("Add api.example.org to EXTRA_ALLOWED_HOSTS", run())

	@override_settings(ALLOWED_HOSTS=["api.example.org"])
	def test_says_nothing_when_it_is(self):
		self.assertNotIn("EXTRA_ALLOWED_HOSTS", run())
