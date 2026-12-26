"""
Postmark credentials per site and organisation, the webhook logins, and the
rule that a list sends from a site its organisation owns.
"""

import base64
import importlib
import os
from io import StringIO
from unittest import mock

from django.apps import apps as global_apps
from django.contrib.auth.models import Permission, User
from django.contrib.sites.models import Site
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from organizations.models import Organization

from gregory.models import (
	Articles,
	Authors,
	OrganizationCredentials,
	OrganizationSite,
	Subject,
	Team,
	Trials,
)
from sitesettings.models import CustomSetting
from subscriptions.forms import ListsAdminForm
from subscriptions.management.commands.utils.get_credentials import (
	get_postmark_credentials,
)
from subscriptions.management.commands.utils.send_email import send_email
from subscriptions.models import (
	Announcement,
	AuthorOutreach,
	AuthorOutreachCampaign,
	Lists,
	Subscribers,
)
from subscriptions.utils.announcement_send import send_announcement

STANDARD_URL = "https://api.postmarkapp.com/email"
ENV_LOGIN = {
	"POSTMARK_WEBHOOK_USERNAME": "webhook-user",
	"POSTMARK_WEBHOOK_PASSWORD": "webhook-pass",
}
NO_ENV_LOGIN = {"POSTMARK_WEBHOOK_USERNAME": "", "POSTMARK_WEBHOOK_PASSWORD": ""}


class Tenant:
	"""An organisation with one team, one site and that site's settings."""

	def __init__(self, name, site_token=None, org_token=None, **custom):
		self.organization = Organization.objects.create(name=name, slug=name)
		self.team = Team.objects.create(
			organization=self.organization, name=name, slug=f"{name}-team"
		)
		self.site = Site.objects.create(domain=f"{name}.test", name=name)
		self.link = OrganizationSite.objects.create(
			organization=self.organization, site=self.site, is_default=True
		)
		self.custom = CustomSetting.objects.create(
			site=self.site, title=name, postmark_api_token=site_token, **custom
		)
		self.credentials = OrganizationCredentials.objects.create(
			organization=self.organization, postmark_api_token=org_token
		)

	def list(self, **fields):
		fields.setdefault("list_name", f"{self.organization.name} list")
		return Lists.objects.create(team=self.team, site=self.site, **fields)


class CredentialResolutionTests(TestCase):
	def test_site_token_wins(self):
		tenant = Tenant("a", site_token="site-tok", org_token="org-tok")
		found = get_postmark_credentials(tenant.site)
		self.assertEqual((found.token, found.url), ("site-tok", STANDARD_URL))
		self.assertEqual(found.source, tenant.custom)

	def test_organisation_token_when_the_site_has_none(self):
		for blank in (None, "", "   "):
			with self.subTest(blank=blank):
				tenant = Tenant(f"b{len(blank or 'xx')}{blank is None}", site_token=blank, org_token=f"org-{blank!r}")
				found = get_postmark_credentials(tenant.site)
				self.assertEqual(found.token, f"org-{blank!r}")
				self.assertEqual(found.source, tenant.credentials)

	@override_settings(
		EMAIL_POSTMARK_API_KEY="env-token", EMAIL_POSTMARK_API_URL=STANDARD_URL
	)
	def test_none_without_a_token_even_with_the_old_variables_set(self):
		tenant = Tenant("c", org_token="  ")
		with mock.patch.dict(
			os.environ,
			{"EMAIL_POSTMARK_API_KEY": "env-token", "EMAIL_POSTMARK_API_URL": STANDARD_URL},
		):
			self.assertIsNone(get_postmark_credentials(tenant.site))

	def test_none_for_a_site_nobody_owns(self):
		site = Site.objects.create(domain="lone.test", name="lone")
		self.assertIsNone(get_postmark_credentials(site))

	def test_the_organisation_is_the_sites_own(self):
		Tenant("d", org_token="d-org")
		other = Tenant("e")
		self.assertIsNone(get_postmark_credentials(other.site))

	def test_blank_url_means_the_standard_address(self):
		for url in (None, ""):
			with self.subTest(url=url):
				tenant = Tenant(f"f{url!r}", site_token=f"f-{url!r}", org_token=f"g-{url!r}", postmark_api_url=url)
				found = get_postmark_credentials(tenant.site)
				self.assertEqual((found.token, found.url), (f"f-{url!r}", STANDARD_URL))

	def test_send_email_refuses_blank_credentials(self):
		site = Site.objects.get_current()
		for token, url in (("", STANDARD_URL), (None, STANDARD_URL), ("t", ""), ("  ", STANDARD_URL)):
			with self.subTest(token=token, url=url), mock.patch("requests.post") as post:
				with self.assertRaises(ValueError):
					send_email("a@b.test", "s", "<p/>", "t", site, api_token=token, api_url=url)
				post.assert_not_called()


class WebhookPasswordTests(TestCase):
	def test_generated_for_a_token_and_kept(self):
		tenant = Tenant("a", site_token="tok")
		password = CustomSetting.objects.get(pk=tenant.custom.pk).postmark_webhook_password
		self.assertGreaterEqual(len(password), 32)
		tenant.custom.postmark_api_token = "tok-2"
		tenant.custom.save()
		tenant.custom.refresh_from_db()
		self.assertEqual(tenant.custom.postmark_webhook_password, password)

	def test_none_without_a_token(self):
		tenant = Tenant("a", site_token="  ")
		self.assertFalse(tenant.custom.postmark_webhook_password)
		self.assertFalse(tenant.credentials.postmark_webhook_password)

	def test_written_when_saving_only_the_token(self):
		tenant = Tenant("a")
		for record in (tenant.custom, tenant.credentials):
			record.postmark_api_token = f"late-{type(record).__name__}"
			record.save(update_fields=["postmark_api_token"])
			record.refresh_from_db()
			self.assertTrue(record.postmark_webhook_password)

	def test_not_written_by_a_save_of_other_columns(self):
		tenant = Tenant("a", site_token="tok")
		CustomSetting.objects.filter(pk=tenant.custom.pk).update(postmark_webhook_password=None)
		tenant.custom.refresh_from_db()
		tenant.custom.save(update_fields=["title"])
		self.assertIsNone(tenant.custom.postmark_webhook_password)

	def test_migration_fills_records_that_have_a_token(self):
		for app, name, model in (
			("gregory", "0145_organizationcredentials_postmark_webhook_password_and_more", OrganizationCredentials),
			("sitesettings", "0031_customsetting_postmark_webhook_password_and_more", CustomSetting),
		):
			migration = importlib.import_module(f"{app}.migrations.{name}")
			with self.subTest(app=app):
				with_token = Tenant(f"{app}-t", site_token=f"{app}-s", org_token=f"{app}-o")
				without = Tenant(f"{app}-n", site_token="", org_token=None)
				model.objects.update(postmark_webhook_password=None)
				migration.fill_webhook_passwords(global_apps, mock.Mock(connection=connection))
				attr = "custom" if model is CustomSetting else "credentials"
				filled = model.objects.get(pk=getattr(with_token, attr).pk)
				self.assertTrue(filled.postmark_webhook_password)
				self.assertIsNone(model.objects.get(pk=getattr(without, attr).pk).postmark_webhook_password)
				# A second run leaves the password as it was.
				migration.fill_webhook_passwords(global_apps, mock.Mock(connection=connection))
				self.assertEqual(
					model.objects.get(pk=filled.pk).postmark_webhook_password,
					filled.postmark_webhook_password,
				)


class DuplicateTokenTests(TestCase):
	def setUp(self):
		self.a = Tenant("alpha", site_token="shared-token")
		self.b = Tenant("beta")

	def test_refused_on_another_site_or_organisation_without_naming_the_owner(self):
		for record in (self.b.custom, self.b.credentials, self.a.credentials):
			with self.subTest(record=type(record).__name__):
				record.postmark_api_token = " shared-token "
				with self.assertRaises(ValidationError) as caught:
					record.full_clean()
				message = str(caught.exception.message_dict["postmark_api_token"])
				self.assertNotIn("alpha", message)
				self.assertNotIn("shared-token", message)

	def test_an_existing_duplicate_does_not_block_other_edits(self):
		CustomSetting.objects.filter(pk=self.b.custom.pk).update(postmark_api_token="shared-token")
		self.b.custom.refresh_from_db()
		self.b.custom.sender_name = "Changed"
		self.b.custom.full_clean()

	def test_keeping_your_own_token_is_fine(self):
		self.a.custom.full_clean()

	def test_is_a_form_error_in_the_organisation_admin(self):
		self.client.force_login(User.objects.create_superuser("root", "r@x.test", "x"))
		url = reverse("admin:organizations_organization_change", args=[self.b.organization.pk])
		data = admin_post_data(self.client.get(url))
		key = next(k for k in admin_field_names(self.client.get(url)) if k.endswith("-0-postmark_api_token"))
		data[key] = "shared-token"
		response = self.client.post(url, data)
		self.assertContains(response, "already in use")
		self.b.credentials.refresh_from_db()
		self.assertFalse(self.b.credentials.postmark_api_token)


def admin_post_data(response):
	"""What the browser would submit if an admin page were saved untouched."""
	forms = [response.context["adminform"].form]
	for inline in response.context["inline_admin_formsets"]:
		forms.append(inline.formset.management_form)
		forms.extend(inline.formset.forms)
	data = {}
	for form in forms:
		for bound in form:
			value = bound.value()
			if value is None or value is False:
				continue
			data[bound.html_name] = "on" if value is True else value
	return data


class SendingWithoutCredentialsTests(TestCase):
	"""Each path is run without a token and, as a control, with one."""

	def setUp(self):
		self.tenant = Tenant("send", api_domain="api.send.test")
		self.subject = Subject.objects.create(
			subject_name="S", subject_slug="s", team=self.tenant.team
		)
		self.list = self.tenant.list(
			weekly_digest=True,
			admin_summary=True,
			clinical_trials_notifications=True,
			article_sort_order="date",
		)
		self.list.subjects.add(self.subject)
		self.subscriber = Subscribers.objects.create(
			first_name="S", email="s@example.org", active=True
		)
		self.subscriber.subscriptions.add(self.list)
		article = Articles.objects.create(title="An article", link="https://x.test/a", doi="10.1/a")
		article.subjects.add(self.subject)
		trial = Trials.objects.create(
			title="A trial",
			link="https://x.test/t",
			published_date=timezone.now(),
			discovery_date=timezone.now(),
		)
		trial.subjects.add(self.subject)

	def give_token(self):
		self.tenant.custom.postmark_api_token = "tok"
		self.tenant.custom.save()

	def requests_made(self, run):
		response = mock.Mock(status_code=200, ok=True)
		response.json.return_value = {"ErrorCode": 0, "Message": "OK", "MessageID": "m"}
		with mock.patch("requests.post", return_value=response) as post:
			run()
		return post.call_count

	def check_command(self, command):
		output = StringIO()
		run = lambda: call_command(command, stdout=output)
		with self.assertLogs(f"subscriptions.management.commands.{command}", "ERROR") as logs:
			self.assertEqual(self.requests_made(run), 0)
		self.assertIn("No Postmark credentials", "".join(logs.output))
		self.give_token()
		self.assertGreater(self.requests_made(run), 0, output.getvalue())

	def test_weekly_summary(self):
		self.check_command("send_weekly_summary")

	def test_admin_summary(self):
		self.check_command("send_admin_summary")

	def test_trials_notification(self):
		self.check_command("send_trials_notification")

	def test_author_outreach(self):
		campaign = AuthorOutreachCampaign.objects.create(
			name="C", utm_campaign_slug="c", site=self.tenant.site
		)
		author = Authors.objects.create(given_name="A", family_name="B")
		AuthorOutreach.objects.create(
			campaign=campaign, author=author, site=self.tenant.site, email="a@example.org"
		)
		with mock.patch("requests.post") as post:
			with self.assertRaisesMessage(CommandError, "No Postmark credentials"):
				call_command("send_author_outreach", campaign="c", test_to="t@example.org", stdout=StringIO())
			with self.assertRaisesMessage(CommandError, "No Postmark credentials"):
				call_command("send_author_outreach", campaign="c", stdout=StringIO())
		post.assert_not_called()

	def announcement(self):
		announcement = Announcement.objects.create(
			subject="News", body="<p>x</p>", organization=self.tenant.organization
		)
		announcement.lists.add(self.list)
		return announcement

	def test_announcement(self):
		announcement = self.announcement()
		self.assertEqual(self.requests_made(lambda: send_announcement(announcement)), 0)
		self.give_token()
		self.assertEqual(self.requests_made(lambda: send_announcement(announcement)), 1)

	def test_announcement_test_send_and_queueing(self):
		self.client.force_login(User.objects.create_superuser("root", "r@x.test", "x"))
		announcement = self.announcement()
		for name in ("subscriptions_announcement_send_test", "subscriptions_announcement_send"):
			url = reverse(f"admin:{name}", args=[announcement.pk])
			with self.subTest(view=name), mock.patch("requests.post") as post:
				response = self.client.post(url, follow=True)
				self.assertContains(response, "No Postmark token is set")
				post.assert_not_called()
		announcement.refresh_from_db()
		self.assertEqual(announcement.status, "draft")


class ListSiteTests(TestCase):
	def setUp(self):
		self.a = Tenant("alpha")
		self.b = Tenant("beta")
		self.lone = Organization.objects.create(name="lone")
		self.lone_team = Team.objects.create(organization=self.lone, name="lone", slug="lone")

	def test_another_organisations_site_is_refused(self):
		lst = Lists(list_name="x", team=self.a.team, site=self.b.site)
		with self.assertRaisesMessage(ValidationError, "must belong"):
			lst.clean()
		with self.assertRaisesMessage(ValidationError, "must belong"):
			lst.save()
		self.assertFalse(Lists.objects.exists())

	def test_organisation_without_a_site_is_refused(self):
		for site in (None, self.a.site):
			with self.subTest(named_a_site=site is not None), self.assertRaises(ValidationError):
				Lists.objects.create(list_name="x", team=self.lone_team, **({"site": site} if site else {}))
		self.assertFalse(Lists.objects.exists())

	def test_blank_site_is_filled_from_the_organisation(self):
		lst = Lists.objects.create(list_name="x", team=self.b.team)
		self.assertEqual(lst.site, self.b.site)

	def test_partial_save_does_not_trip_over_old_data(self):
		lst = self.a.list()
		Lists.objects.filter(pk=lst.pk).update(site=self.b.site)
		lst.refresh_from_db()
		lst.list_name = "renamed"
		lst.save(update_fields=["list_name"])
		with self.assertRaises(ValidationError):
			lst.save(update_fields=["site"])
		with self.assertRaises(ValidationError):
			lst.save()

	def test_admin_form_requires_a_site_and_survives_missing_fields(self):
		base = {"list_name": "x", "article_sort_order": "date", "lookback_days": 30}
		for extra in ({}, {"team": self.a.team.pk}, {"site": self.a.site.pk}):
			with self.subTest(extra=extra):
				form = ListsAdminForm(data={**base, **extra})
				self.assertFalse(form.is_valid())
		form = ListsAdminForm(data={**base, "team": self.a.team.pk})
		self.assertIn("site", form.errors)
		form = ListsAdminForm(data={**base, "team": self.a.team.pk, "site": self.b.site.pk})
		self.assertIn("must belong", str(form.non_field_errors()))


class OrganizationSiteRulesTests(TestCase):
	def setUp(self):
		self.a = Tenant("alpha")
		self.b = Tenant("beta")
		self.list = self.a.list()
		self.client.force_login(User.objects.create_superuser("root", "r@x.test", "x"))

	def test_model_refuses_delete_and_move(self):
		with self.assertRaisesMessage(ValidationError, "alpha list"):
			self.a.link.delete()
		self.a.link.organization = self.b.organization
		self.a.link.is_default = False
		with self.assertRaises(ValidationError):
			self.a.link.save()
		self.a.link.refresh_from_db()
		self.a.link.site = Site.objects.create(domain="new.test", name="new")
		with self.assertRaises(ValidationError):
			self.a.link.save(update_fields=["site"])

	def test_other_changes_and_unused_sites_are_allowed(self):
		self.a.link.is_default = False
		self.a.link.save()
		self.b.link.delete()

	def test_deleting_the_organisation_still_works(self):
		self.a.organization.delete()
		self.assertFalse(Lists.objects.filter(pk=self.list.pk).exists())
		self.assertFalse(OrganizationSite.objects.filter(pk=self.a.link.pk).exists())

	def check_inline(self, url, prefix_field, change):
		data = admin_post_data(self.client.get(url))
		prefix = next(k for k in data if k.endswith(f"-0-{prefix_field}") and "organization" in k)[: -len(prefix_field)]
		data.update({prefix + key: value for key, value in change.items()})
		response = self.client.post(url, data)
		self.assertContains(response, "while its email lists use it")
		self.a.link.refresh_from_db()
		self.assertEqual(
			(self.a.link.organization, self.a.link.site), (self.a.organization, self.a.site)
		)

	def test_organisation_admin_gives_a_form_error(self):
		url = reverse("admin:organizations_organization_change", args=[self.a.organization.pk])
		spare = Site.objects.create(domain="spare.test", name="spare")
		self.check_inline(url, "site", {"DELETE": "on"})
		self.check_inline(url, "site", {"site": spare.pk})

	def test_site_admin_gives_a_form_error(self):
		url = reverse("admin:sites_site_change", args=[self.a.site.pk])
		self.check_inline(url, "organization", {"DELETE": "on"})
		self.check_inline(url, "organization", {"organization": self.b.organization.pk, "is_default": ""})


class TeamMoveTests(TestCase):
	def setUp(self):
		self.a = Tenant("alpha")
		self.b = Tenant("beta")
		self.a.list()
		self.client.force_login(User.objects.create_superuser("root", "r@x.test", "x"))

	def stored_organization(self):
		return Team.all_objects.get(pk=self.a.team.pk).organization

	def test_model_refuses_the_move_and_names_the_lists(self):
		self.a.team.organization = self.b.organization
		for call in (self.a.team.full_clean, self.a.team.save):
			with self.assertRaisesMessage(ValidationError, "alpha list"):
				call()
		with self.assertRaises(ValidationError):
			self.a.team.save(update_fields=["organization"])
		self.a.team.save(update_fields=["slug"])
		self.assertEqual(self.stored_organization(), self.a.organization)

	def test_inactive_teams_are_covered(self):
		self.a.team.delete()
		team = Team.all_objects.get(pk=self.a.team.pk)
		team.organization = self.b.organization
		with self.assertRaises(ValidationError):
			team.save()
		self.assertEqual(self.stored_organization(), self.a.organization)

	def test_a_team_without_lists_can_move(self):
		Lists.objects.all().delete()
		self.a.team.organization = self.b.organization
		self.a.team.full_clean()
		self.a.team.save()
		self.assertEqual(self.stored_organization(), self.b.organization)

	def post_team(self, change):
		url = reverse("admin:gregory_team_change", args=[self.a.team.pk])
		data = admin_post_data(self.client.get(url))
		return self.client.post(url, {**data, **change})

	def test_admin_gives_a_form_error(self):
		for active in (True, False):
			Team.all_objects.filter(pk=self.a.team.pk).update(is_active=active)
			with self.subTest(active=active):
				change = {"organization": self.b.organization.pk}
				if not active:
					change["is_active"] = ""
				response = self.post_team(change)
				self.assertContains(response, "does not own the site used by these email lists")
				self.assertContains(response, "alpha list")
				self.assertEqual(self.stored_organization(), self.a.organization)

	def test_the_team_page_still_saves(self):
		self.assertEqual(self.post_team({"api_listed": "on"}).status_code, 302)


def basic_auth(username, password):
	token = base64.b64encode(f"{username}:{password}".encode()).decode()
	return f"Basic {token}"


class WebhookLoginTests(TestCase):
	def setUp(self):
		self.tenant = Tenant("alpha", site_token="s-tok", org_token="o-tok")
		self.logins = [
			(f"site-{self.tenant.site.pk}", self.tenant.custom.postmark_webhook_password),
			(f"org-{self.tenant.organization.pk}", self.tenant.credentials.postmark_webhook_password),
		]

	def status(self, username, password):
		return self.client.post(
			"/webhooks/",
			data="{}",
			content_type="application/json",
			HTTP_AUTHORIZATION=basic_auth(username, password),
		).status_code

	def test_tenant_logins_work_with_or_without_the_env_login(self):
		for env in (ENV_LOGIN, NO_ENV_LOGIN):
			with mock.patch.dict(os.environ, env):
				for login in self.logins:
					with self.subTest(env=env, login=login[0]):
						self.assertEqual(self.status(*login), 200)

	def test_env_login_still_works(self):
		with mock.patch.dict(os.environ, ENV_LOGIN):
			self.assertEqual(self.status("webhook-user", "webhook-pass"), 200)
			self.assertEqual(self.status("webhook-user", "wrong"), 403)

	def test_bad_logins_get_403(self):
		(site_user, site_password), (org_user, org_password) = self.logins
		unowned = Tenant("beta")
		bad = [
			(site_user, "wrong"),
			(site_user, org_password),
			(org_user, site_password),
			(site_user, "pässword"),
			(site_user, ""),
			("site-999999", site_password),
			("org-999999", org_password),
			("site-99999999999999999999", site_password),
			(f"site-0{self.tenant.site.pk}", site_password),
			(f"site_{self.tenant.site.pk}", site_password),
			(f"SITE-{self.tenant.site.pk}", site_password),
			(f"{site_user} ", site_password),
			(f"{site_user}\n", site_password),
			("site-", site_password),
			("ünicode", site_password),
			# Records that have no password.
			(f"site-{unowned.site.pk}", ""),
			(f"org-{unowned.organization.pk}", ""),
		]
		for env in (ENV_LOGIN, NO_ENV_LOGIN):
			with mock.patch.dict(os.environ, env):
				for username, password in bad:
					with self.subTest(username=username, password=password):
						self.assertEqual(self.status(username, password), 403)

	def test_a_failed_lookup_is_a_403(self):
		with mock.patch(
			"subscriptions.views.tenant_login_matches", side_effect=RuntimeError("boom")
		), self.assertLogs("subscriptions.views", "ERROR"):
			self.assertEqual(self.status(*self.logins[0]), 403)


class CredentialAdminTests(TestCase):
	def setUp(self):
		self.tenant = Tenant(
			"alpha", site_token="s-tok", org_token="o-tok", api_domain="https://api.alpha.test/"
		)
		self.root = User.objects.create_superuser("root", "r@x.test", "x")
		self.client.force_login(self.root)
		self.site_url = reverse("admin:sites_site_change", args=[self.tenant.site.pk])
		self.org_url = reverse(
			"admin:organizations_organization_change", args=[self.tenant.organization.pk]
		)

	def assertShowsLogin(self, url, username, password):
		"""URL, username and password apart, as Postmark's form asks for them."""
		response = self.client.get(url)
		for label, value in (
			("Webhook URL", "https://api.alpha.test/webhooks/"),
			("Webhook username", username),
			("Webhook password", password),
		):
			self.assertContains(response, label)
			self.assertContains(response, f'<code style="user-select: all">{value}</code>')
		self.assertNotContains(response, f"{password}@")

	def test_both_pages_show_the_login(self):
		self.assertShowsLogin(
			self.site_url,
			f"site-{self.tenant.site.pk}",
			self.tenant.custom.postmark_webhook_password,
		)
		self.assertShowsLogin(
			self.org_url,
			f"org-{self.tenant.organization.pk}",
			self.tenant.credentials.postmark_webhook_password,
		)

	def test_site_without_api_domain_uses_the_default_sites(self):
		second = Site.objects.create(domain="second.test", name="second")
		OrganizationSite.objects.create(organization=self.tenant.organization, site=second)
		custom = CustomSetting.objects.create(site=second, title="second", postmark_api_token="x")
		self.assertShowsLogin(
			reverse("admin:sites_site_change", args=[second.pk]),
			f"site-{second.pk}",
			custom.postmark_webhook_password,
		)

	def test_says_so_when_there_is_no_host(self):
		CustomSetting.objects.filter(pk=self.tenant.custom.pk).update(api_domain="")
		for url in (self.site_url, self.org_url):
			response = self.client.get(url)
			self.assertContains(response, "No URL yet")
			self.assertNotContains(response, "/webhooks/")

	def test_no_login_without_a_password(self):
		CustomSetting.objects.update(postmark_webhook_password=None)
		OrganizationCredentials.objects.update(postmark_webhook_password=None)
		for url in (self.site_url, self.org_url):
			response = self.client.get(url)
			self.assertContains(response, "Webhook URL")
			self.assertNotContains(response, "/webhooks/")
			self.assertNotContains(response, "user-select: all")

	def test_generate_a_new_password(self):
		for url, record in ((self.site_url, self.tenant.custom), (self.org_url, self.tenant.credentials)):
			with self.subTest(url=url):
				old = record.postmark_webhook_password
				self.client.get(url + "?regenerate_webhook_password=on")
				record.refresh_from_db()
				self.assertEqual(record.postmark_webhook_password, old)

				data = admin_post_data(self.client.get(url))
				self.assertEqual(self.client.post(url, data).status_code, 302)
				record.refresh_from_db()
				self.assertEqual(record.postmark_webhook_password, old)

				key = next(k for k in admin_field_names(self.client.get(url)) if k.endswith("-0-regenerate_webhook_password"))
				self.assertEqual(self.client.post(url, {**data, key: "on"}).status_code, 302)
				record.refresh_from_db()
				self.assertNotEqual(record.postmark_webhook_password, old)
				self.assertTrue(record.postmark_webhook_password)

	def staff(self, *codenames):
		user = User.objects.create_user("staff", "s@x.test", "x", is_staff=True)
		user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
		self.client.force_login(user)

	def test_hidden_from_staff_who_cannot_see_the_token(self):
		self.staff("view_site", "change_site", "view_organization", "change_organization")
		for url in (self.site_url, self.org_url):
			response = self.client.get(url)
			self.assertEqual(response.status_code, 200)
			self.assertNotContains(response, "/webhooks/")
			self.assertNotContains(response, "s-tok")
			self.assertNotContains(response, "o-tok")
			for record in (self.tenant.custom, self.tenant.credentials):
				self.assertNotContains(response, record.postmark_webhook_password)

	def test_view_only_staff_get_no_tickbox(self):
		self.staff(
			"view_site", "view_customsetting", "view_organization", "view_organizationcredentials"
		)
		for url in (self.site_url, self.org_url):
			response = self.client.get(url)
			self.assertContains(response, "/webhooks/")
			self.assertNotContains(response, "regenerate_webhook_password")


def admin_field_names(response):
	return [
		bound.html_name
		for inline in response.context["inline_admin_formsets"]
		for form in inline.formset.forms
		for bound in form
	]


class ListsAdminEmailSetupTests(TestCase):
	def setUp(self):
		self.client.force_login(User.objects.create_superuser("root", "r@x.test", "x"))
		self.ready = Tenant("ready", org_token="org-tok")
		self.missing = Tenant("missing")

	def test_column_and_warning(self):
		ok = self.ready.list(weekly_digest=True)
		broken = self.missing.list(weekly_digest=True)
		response = self.client.get(reverse("admin:subscriptions_lists_changelist"))
		self.assertContains(response, "Ready", count=1)
		self.assertContains(response, "No Postmark token", count=1)
		self.assertNotContains(response, "org-tok")

		warning = "so this list&#x27;s emails are not being sent"
		change = lambda lst: self.client.get(reverse("admin:subscriptions_lists_change", args=[lst.pk]))
		self.assertContains(change(broken), warning)
		self.assertNotContains(change(ok), warning)
		Lists.objects.filter(pk=broken.pk).update(weekly_digest=False)
		self.assertNotContains(change(broken), warning)

	def test_column_does_not_query_per_row(self):
		url = reverse("admin:subscriptions_lists_changelist")

		def queries():
			with CaptureQueriesContext(connection) as context:
				self.client.get(url)
			return [
				q for q in context.captured_queries
				if 'FROM "sitesettings_customsetting"' in q["sql"]
				or 'FROM "gregory_organizationsite"' in q["sql"]
			]

		self.ready.list()
		one = len(queries())
		for name in ("c1", "c2", "c3"):
			Tenant(name).list()
		self.assertEqual(len(queries()), one)
