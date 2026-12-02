"""
Trials in alert and weekly digest emails link to the site's own trial page
when CustomSetting.sitemap_include_trials is on, and to the trial registry
otherwise. The admin summary always links to the registry. See
docs/06-organisations-teams-and-sites.md#clinical-trial-page-links.

Run:
  docker exec gregory python manage.py test subscriptions.tests.test_trial_page_links
"""

import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "gregory.tests.test_settings")

import django

django.setup()

from django.contrib.sites.models import Site
from django.template.loader import get_template
from django.test import TestCase
from django.urls import reverse

from gregory.models import Trials
from sitesettings.models import CustomSetting
from templates.emails.components.content_organizer import get_optimized_email_context

REGISTRY_URL = "https://clinicaltrials.gov/study/NCT-trial-page"
READER_EMAILS = ("trial_notification", "weekly_summary")


class TrialPageLinkRenderingTest(TestCase):
	def setUp(self):
		self.site = Site.objects.create(domain="trial-pages.example.com", name="TP")
		self.custom_settings = CustomSetting.objects.create(
			site=self.site, title="Trial Pages Site"
		)
		self.trial = Trials.objects.create(title="Trial Pages Trial", link=REGISTRY_URL)
		self.page_url = f"https://trial-pages.example.com/trials/{self.trial.trial_id}/"

	def _render(self, email_type, extension, has_trial_pages):
		self.custom_settings.sitemap_include_trials = has_trial_pages
		self.custom_settings.save()
		context = get_optimized_email_context(
			email_type=email_type,
			trials=Trials.objects.filter(pk=self.trial.pk),
			subscriber={"email": "reader@example.com"},
			site=self.site,
			custom_settings=self.custom_settings,
			utm_params={"utm_source": email_type, "utm_medium": "email"},
		)
		return get_template(f"emails/{email_type}.{extension}").render(context)

	def test_reader_emails_link_to_site_when_flag_on(self):
		for email_type in READER_EMAILS:
			for extension in ("html", "txt"):
				with self.subTest(email_type=email_type, extension=extension):
					body = self._render(email_type, extension, has_trial_pages=True)
					# Our own page, so the click is tagged for Umami. Only the
					# HTML version escapes the ampersands: in plain text they
					# would end up in the address and lose the tags.
					amp = "&amp;" if extension == "html" else "&"
					self.assertIn(
						f"{self.page_url}?utm_source={email_type}{amp}utm_medium=email"
						f"{amp}utm_content=trial_card",
						body,
					)
					self.assertNotIn(REGISTRY_URL, body)

	def test_reader_emails_link_to_registry_when_flag_off(self):
		for email_type in READER_EMAILS:
			for extension in ("html", "txt"):
				with self.subTest(email_type=email_type, extension=extension):
					body = self._render(email_type, extension, has_trial_pages=False)
					self.assertIn(REGISTRY_URL, body)
					self.assertNotIn(f"{REGISTRY_URL}?", body)
					self.assertNotIn(self.page_url, body)

	def test_trial_without_registry_link_still_links_to_site(self):
		Trials.objects.filter(pk=self.trial.pk).update(link="")
		for email_type in READER_EMAILS:
			with self.subTest(email_type=email_type):
				self.assertIn(
					self.page_url, self._render(email_type, "html", has_trial_pages=True)
				)
				self.assertNotIn(
					"View Trial Details",
					self._render(email_type, "html", has_trial_pages=False),
				)

	def test_plain_text_emails_are_not_html_escaped(self):
		registry_url = "https://registry.example.com/trial?id=1&lang=en"
		Trials.objects.filter(pk=self.trial.pk).update(
			title="Alzheimer's & Parkinson's", link=registry_url
		)
		for email_type in (*READER_EMAILS, "admin_summary"):
			with self.subTest(email_type=email_type):
				body = self._render(email_type, "txt", has_trial_pages=False)
				self.assertIn("Alzheimer's & Parkinson's", body)
				self.assertIn(registry_url, body)
				self.assertNotIn("&amp;", body)

	def test_admin_summary_links_to_registry_even_when_flag_on(self):
		for extension in ("html", "txt"):
			with self.subTest(extension=extension):
				body = self._render("admin_summary", extension, has_trial_pages=True)
				self.assertIn(REGISTRY_URL, body)
				self.assertNotIn(self.page_url, body)

	def test_admin_summary_edit_button_opens_the_trial_admin_page(self):
		html = self._render("admin_summary", "html", has_trial_pages=False)
		path = reverse("admin:gregory_trials_change", args=[self.trial.trial_id])
		self.assertIn(f'href="https://api.trial-pages.example.com{path}"', html)
