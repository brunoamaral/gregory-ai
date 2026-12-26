import os
from unittest import mock

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "gregory.tests.test_settings")
django.setup()

from django.test import TestCase, RequestFactory, SimpleTestCase, override_settings
from django.contrib.sites.models import Site
from django.core.exceptions import ImproperlyConfigured
from django.conf import settings
from organizations.models import Organization
from gregory.models import Team
from sitesettings.models import CustomSetting
from subscriptions.models import ListSubscription, Subscribers
from subscriptions.views import (
	subscribe_view,
	_origin_matches_allowed,
	_check_origin_allowed,
	_get_client_ip,
	_resolve_site_from_request,
	_site_allowed_domains,
)
from admin.settings import _parse_site_id
from subscriptions.tests.helpers import create_list


class SubscribeViewTest(TestCase):
	def setUp(self):
		self.factory = RequestFactory()
		self.org = Organization.objects.create(name="Test Org")
		self.team = Team.objects.create(
			organization=self.org, name="Alpha", slug="alpha"
		)
		Site.objects.update_or_create(
			id=settings.SITE_ID, defaults={"domain": "example.com", "name": "example"}
		)
		self.lst = create_list(list_name="Daily", team=self.team)

	def test_subscribe_new_user(self):
		data = {
			"first_name": "Alice",
			"last_name": "Smith",
			"email": "ALICE@EXAMPLE.COM",
			"profile": "patient",
			"list": [str(self.lst.pk)],
		}
		request = self.factory.post("/subscribe/", data)
		response = subscribe_view(request)
		self.assertEqual(response.status_code, 302)
		self.assertIn("/thank-you/", response["Location"])
		subscriber = Subscribers.objects.get(email="alice@example.com")
		self.assertIn(self.lst, subscriber.subscriptions.all())

	def test_invalid_form(self):
		data = {
			"first_name": "",
			"last_name": "Smith",
			"email": "bademail",
			"profile": "patient",
			"list": [str(self.lst.pk)],
		}
		request = self.factory.post("/subscribe/", data)
		response = subscribe_view(request)
		self.assertEqual(response.status_code, 302)
		self.assertIn("/error/", response["Location"])

	def test_nonexistent_list_id_redirects_to_error(self):
		"""Posting a list ID that doesn't exist must redirect to /error/ and not create a subscriber."""
		data = {
			"first_name": "Bob",
			"last_name": "Jones",
			"email": "bob@example.com",
			"profile": "researcher",
			"list": ["99999"],  # does not exist
		}
		request = self.factory.post("/subscribe/", data)
		with self.assertLogs("subscriptions.views", level="ERROR") as log:
			response = subscribe_view(request)
		self.assertEqual(response.status_code, 302)
		self.assertIn("/error/", response["Location"])
		# No subscriber should have been created
		self.assertFalse(Subscribers.objects.filter(email="bob@example.com").exists())
		# Error was logged
		self.assertTrue(
			any("do not exist in the database" in msg for msg in log.output)
		)

	def test_mixed_valid_invalid_list_ids_redirects_to_error(self):
		"""If any submitted list ID is invalid the whole request should fail."""
		data = {
			"first_name": "Carol",
			"last_name": "White",
			"email": "carol@example.com",
			"profile": "doctor",
			"list": [str(self.lst.pk), "99999"],
		}
		request = self.factory.post("/subscribe/", data)
		with self.assertLogs("subscriptions.views", level="ERROR") as log:
			response = subscribe_view(request)
		self.assertEqual(response.status_code, 302)
		self.assertIn("/error/", response["Location"])
		self.assertFalse(Subscribers.objects.filter(email="carol@example.com").exists())

	def test_no_list_submitted_redirects_to_error(self):
		"""A form submitted without any list field must redirect to /error/."""
		data = {
			"first_name": "Dave",
			"last_name": "Black",
			"email": "dave@example.com",
			"profile": "patient",
			# no 'list' key
		}
		request = self.factory.post("/subscribe/", data)
		with self.assertLogs("subscriptions.views", level="ERROR") as log:
			response = subscribe_view(request)
		self.assertEqual(response.status_code, 302)
		self.assertIn("/error/", response["Location"])
		self.assertFalse(Subscribers.objects.filter(email="dave@example.com").exists())

	def test_get_returns_405(self):
		"""subscribe_view is POST-only; a GET must get 405, not the /error/ redirect."""
		request = self.factory.get("/subscribe/")
		response = subscribe_view(request)
		self.assertEqual(response.status_code, 405)
		self.assertEqual(response["Allow"], "POST")

	def test_get_does_not_log_error(self):
		"""A GET must be rejected by @require_POST before the view body — and
		therefore before the logging branch — ever runs, so it must not emit
		an ERROR-level log line the way the pre-fix 'no list IDs submitted'
		path did for every crawler/bot hit."""
		request = self.factory.get("/subscribe/")
		with self.assertNoLogs("subscriptions.views", level="ERROR"):
			subscribe_view(request)

	def test_save_failure_logs_traceback(self):
		"""An exception during save must log with a traceback (exc_info), not
		just str(e) — the single path most likely to hide a real server-side
		bug previously had the least diagnostic information."""
		data = {
			"first_name": "Erin",
			"last_name": "Grey",
			"email": "erin@example.com",
			"profile": "patient",
			"list": [str(self.lst.pk)],
		}
		request = self.factory.post("/subscribe/", data)
		with mock.patch(
			"subscriptions.views.Subscribers.objects.get_or_create",
			side_effect=RuntimeError("boom"),
		):
			with self.assertLogs("subscriptions.views", level="ERROR") as log:
				response = subscribe_view(request)
		self.assertEqual(response.status_code, 302)
		self.assertIn("/error/", response["Location"])
		self.assertEqual(len(log.records), 1)
		self.assertIsNotNone(log.records[0].exc_info)

	def test_invalid_form_logs_field_names_not_values(self):
		"""Privacy regression test — the log for an invalid form must name the
		failed *field*, never echo the submitted value. This is the mechanism
		that keeps email addresses out of application logs; it must fail if
		someone later logs form.errors or form.data directly."""
		submitted_email = "not-a-real-email"
		data = {
			"first_name": "Frank",
			"last_name": "Stone",
			"email": submitted_email,
			"profile": "patient",
			"list": [str(self.lst.pk)],
		}
		request = self.factory.post("/subscribe/", data)
		with self.assertLogs("subscriptions.views", level="ERROR") as log:
			response = subscribe_view(request)
		self.assertEqual(response.status_code, 302)
		self.assertIn("/error/", response["Location"])
		joined_output = "\n".join(log.output)
		self.assertIn("email", joined_output)
		self.assertNotIn(submitted_email, joined_output)


# ---------------------------------------------------------------------------
# _origin_matches_allowed
# ---------------------------------------------------------------------------
#
# find_site_by_domain (formerly _find_site_by_domain, defined here) moved to
# gregory/site_resolution.py as part of Phase 3 of site-scoped API
# visibility -- visibility must not import from the subscriptions app. Its
# tests moved with it: see gregory/tests/test_site_resolution.py.


class ConsentIPTest(TestCase):
	"""consent_ip is the GDPR consent record, so it must be the address nginx
	saw, not one the client chose.

	nginx's ``X-Forwarded-For $proxy_add_x_forwarded_for`` appends to whatever
	the client sent, so the first entry is client-chosen, and nginx passes a
	client-sent ``CF-Connecting-IP`` through untouched on hostnames that don't
	go through Cloudflare. ``X-Real-IP $remote_addr`` replaces any client value.
	"""

	REAL_IP = "203.0.113.10"
	SPOOFED_IP = "198.51.100.66"
	NGINX_IP = "172.18.0.1"

	def setUp(self):
		self.factory = RequestFactory()
		self.org = Organization.objects.create(name="Test Org")
		self.team = Team.objects.create(
			organization=self.org, name="Alpha", slug="alpha"
		)
		Site.objects.update_or_create(
			id=settings.SITE_ID, defaults={"domain": "example.com", "name": "example"}
		)
		self.lst = create_list(list_name="Daily", team=self.team)

	def _subscribe(self, **headers):
		data = {
			"first_name": "Alice",
			"last_name": "Smith",
			"email": "alice@example.com",
			"list": [str(self.lst.pk)],
		}
		request = self.factory.post("/subscribe/", data, **headers)
		response = subscribe_view(request)
		self.assertEqual(response.status_code, 302)
		self.assertIn("/thank-you/", response["Location"])
		return ListSubscription.objects.get(
			subscriber__email="alice@example.com", list=self.lst
		)

	def test_spoofed_x_forwarded_for_not_recorded(self):
		ls = self._subscribe(
			HTTP_X_FORWARDED_FOR=f"{self.SPOOFED_IP}, {self.REAL_IP}",
			HTTP_X_REAL_IP=self.REAL_IP,
			REMOTE_ADDR=self.NGINX_IP,
		)
		self.assertEqual(ls.consent_ip, self.REAL_IP)

	def test_spoofed_cf_connecting_ip_not_recorded(self):
		ls = self._subscribe(
			HTTP_CF_CONNECTING_IP=self.SPOOFED_IP,
			HTTP_X_REAL_IP=self.REAL_IP,
			REMOTE_ADDR=self.NGINX_IP,
		)
		self.assertEqual(ls.consent_ip, self.REAL_IP)

	def test_spoofed_headers_without_x_real_ip_record_socket_address(self):
		ls = self._subscribe(
			HTTP_CF_CONNECTING_IP=self.SPOOFED_IP,
			HTTP_X_FORWARDED_FOR=self.SPOOFED_IP,
			REMOTE_ADDR=self.REAL_IP,
		)
		self.assertEqual(ls.consent_ip, self.REAL_IP)

	def test_resubscribe_refreshes_consent_ip_from_x_real_ip(self):
		ls = self._subscribe(HTTP_X_REAL_IP=self.NGINX_IP)
		ls.is_active = False
		ls.save(update_fields=["is_active"])
		ls = self._subscribe(
			HTTP_CF_CONNECTING_IP=self.SPOOFED_IP,
			HTTP_X_FORWARDED_FOR=self.SPOOFED_IP,
			HTTP_X_REAL_IP=self.REAL_IP,
		)
		self.assertTrue(ls.is_active)
		self.assertEqual(ls.consent_ip, self.REAL_IP)

	def test_get_client_ip_ignores_cf_connecting_ip_and_x_forwarded_for(self):
		request = self.factory.get(
			"/",
			HTTP_CF_CONNECTING_IP=self.SPOOFED_IP,
			HTTP_X_FORWARDED_FOR=self.SPOOFED_IP,
			REMOTE_ADDR=self.REAL_IP,
		)
		self.assertEqual(_get_client_ip(request), self.REAL_IP)


class OriginMatchesAllowedTest(TestCase):
	def test_exact_match(self):
		self.assertTrue(_origin_matches_allowed("example.com", "example.com"))

	def test_exact_match_in_list(self):
		self.assertTrue(
			_origin_matches_allowed("example.com", "other.com, example.com")
		)

	def test_www_subdomain_matches_parent(self):
		self.assertTrue(_origin_matches_allowed("www.example.com", "example.com"))

	def test_arbitrary_subdomain_matches_parent(self):
		self.assertTrue(_origin_matches_allowed("api.example.com", "example.com"))

	def test_netloc_with_port_stripped(self):
		# _origin_matches_allowed also accepts raw netloc strings
		self.assertTrue(_origin_matches_allowed("example.com:443", "example.com"))

	def test_different_domain_no_match(self):
		self.assertFalse(_origin_matches_allowed("evil.com", "example.com"))

	def test_subdomain_of_wrong_domain_no_match(self):
		self.assertFalse(_origin_matches_allowed("example.evil.com", "example.com"))

	def test_empty_allowed_domains_no_match(self):
		self.assertFalse(_origin_matches_allowed("example.com", ""))


# ---------------------------------------------------------------------------
# _resolve_site_from_request
# ---------------------------------------------------------------------------


class ResolveSiteFromRequestTest(TestCase):
	def setUp(self):
		self.factory = RequestFactory()
		Site.objects.update_or_create(
			id=settings.SITE_ID,
			defaults={"domain": "example.com", "name": "example"},
		)

	def test_origin_header_exact(self):
		request = self.factory.post("/", HTTP_ORIGIN="https://example.com")
		self.assertEqual(_resolve_site_from_request(request).domain, "example.com")

	def test_origin_header_www_subdomain(self):
		request = self.factory.post("/", HTTP_ORIGIN="https://www.example.com")
		self.assertEqual(_resolve_site_from_request(request).domain, "example.com")

	def test_referer_header_used_when_no_origin(self):
		request = self.factory.post("/", HTTP_REFERER="https://example.com/subscribe/")
		self.assertEqual(_resolve_site_from_request(request).domain, "example.com")

	def test_origin_takes_precedence_over_referer(self):
		request = self.factory.post(
			"/",
			HTTP_ORIGIN="https://example.com",
			HTTP_REFERER="https://other.invalid/page",
		)
		self.assertEqual(_resolve_site_from_request(request).domain, "example.com")

	def test_falls_back_to_host_header(self):
		request = self.factory.post("/", SERVER_NAME="example.com", SERVER_PORT="80")
		self.assertEqual(_resolve_site_from_request(request).domain, "example.com")

	def test_unknown_origin_falls_back_to_default_site(self):
		# Origin and Host are both unregistered; falls back to Site.objects.get_current().
		request = self.factory.post("/", HTTP_ORIGIN="https://unknown.invalid")
		self.assertEqual(_resolve_site_from_request(request).domain, "example.com")


# ---------------------------------------------------------------------------
# Origin validation in subscribe_view
# ---------------------------------------------------------------------------


class OriginValidationTest(TestCase):
	def setUp(self):
		self.factory = RequestFactory()
		self.org = Organization.objects.create(name="Origin Validation Org")
		self.team = Team.objects.create(
			organization=self.org,
			name="OriginTeam",
			slug="origin-team",
		)
		self.site, _ = Site.objects.update_or_create(
			id=settings.SITE_ID,
			defaults={"domain": "example.com", "name": "example"},
		)
		self.custom = CustomSetting.objects.create(
			site=self.site,
			title="example settings",
			allowed_domains="partner.org",
		)
		self.lst = create_list(
			list_name="Daily",
			team=self.team,
		)

	def _post(self, list_obj, email, origin=None, accept=None, ajax=False):
		headers = {}
		if origin is not None:
			headers["HTTP_ORIGIN"] = origin
		if accept is not None:
			headers["HTTP_ACCEPT"] = accept
		if ajax:
			headers["HTTP_X_REQUESTED_WITH"] = "XMLHttpRequest"
		return self.factory.post(
			"/subscribe/",
			{"first_name": "Test", "email": email, "list": [str(list_obj.pk)]},
			**headers,
		)

	def test_exact_site_domain_origin_succeeds(self):
		request = self._post(self.lst, "ok@example.com", "https://example.com")
		self.assertNotEqual(subscribe_view(request).status_code, 403)

	def test_www_subdomain_of_site_domain_succeeds(self):
		request = self._post(self.lst, "www@example.com", "https://www.example.com")
		self.assertNotEqual(subscribe_view(request).status_code, 403)

	def test_configured_allowed_domain_origin_succeeds(self):
		request = self._post(self.lst, "ok@partner.org", "https://partner.org")
		self.assertNotEqual(subscribe_view(request).status_code, 403)

	def test_malicious_origin_redirects_browser_to_error(self):
		"""A plain browser form POST from an unauthorized origin redirects to /error/."""
		request = self._post(self.lst, "hax@evil.com", "https://evil.com")
		with self.assertLogs("subscriptions.views", level="WARNING") as log:
			response = subscribe_view(request)
		self.assertEqual(response.status_code, 302)
		self.assertIn("/error/", response["Location"])
		self.assertFalse(Subscribers.objects.filter(email="hax@evil.com").exists())
		self.assertTrue(any("unauthorized origin" in msg for msg in log.output))

	def test_malicious_origin_returns_json_403_for_ajax(self):
		"""An XHR from an unauthorized origin gets a JSON 403."""
		request = self._post(
			self.lst,
			"hax2@evil.com",
			"https://evil.com",
			ajax=True,
		)
		with self.assertLogs("subscriptions.views", level="WARNING"):
			response = subscribe_view(request)
		self.assertEqual(response.status_code, 403)
		self.assertIn(b"Origin not permitted", response.content)

	def test_malicious_origin_returns_json_403_for_json_accept(self):
		"""A fetch() client sending Accept: application/json gets a JSON 403."""
		request = self._post(
			self.lst,
			"hax3@evil.com",
			"https://evil.com",
			accept="application/json",
		)
		with self.assertLogs("subscriptions.views", level="WARNING"):
			response = subscribe_view(request)
		self.assertEqual(response.status_code, 403)

	def test_no_origin_header_allowed_through_with_warning(self):
		"""Server-side / API requests without Origin are allowed (with a warning log)."""
		request = self._post(self.lst, "noorigin@example.com", origin=None)
		with self.assertLogs("subscriptions.views", level="WARNING") as log:
			response = subscribe_view(request)
		self.assertNotEqual(response.status_code, 403)
		self.assertTrue(any("no Origin or Referer header" in msg for msg in log.output))

	def test_blank_custom_setting_still_accepts_site_domain(self):
		"""With no configured allowed_domains, the site's own domain is still accepted."""
		self.custom.allowed_domains = ""
		self.custom.save(update_fields=["allowed_domains"])
		request = self._post(self.lst, "bare@example.com", "https://example.com")
		self.assertNotEqual(subscribe_view(request).status_code, 403)

	def test_blank_custom_setting_rejects_foreign_origin(self):
		"""With no configured allowed_domains, a foreign origin is rejected."""
		self.custom.allowed_domains = ""
		self.custom.save(update_fields=["allowed_domains"])
		request = self._post(self.lst, "hax@evil.com", "https://evil.com")
		with self.assertLogs("subscriptions.views", level="WARNING"):
			response = subscribe_view(request)
		self.assertEqual(response.status_code, 302)
		self.assertIn("/error/", response["Location"])

	def test_site_profile_recorded_from_origin_not_host(self):
		"""SubscriberSiteProfile.site must match the Origin header domain, not the API host."""
		from subscriptions.models import SubscriberSiteProfile

		request = self.factory.post(
			"/subscribe/",
			{
				"first_name": "Origin",
				"email": "originsite@example.com",
				"profile": "patient",
				"list": [str(self.lst.pk)],
			},
			HTTP_ORIGIN="https://example.com",
		)
		response = subscribe_view(request)
		self.assertNotEqual(response.status_code, 403)
		profile = SubscriberSiteProfile.objects.filter(
			subscriber__email="originsite@example.com",
		).first()
		self.assertIsNotNone(profile)
		self.assertEqual(profile.site.domain, "example.com")


# ---------------------------------------------------------------------------
# _site_allowed_domains / _check_origin_allowed
# ---------------------------------------------------------------------------


class SiteAllowedDomainsTest(TestCase):
	def setUp(self):
		self.site, _ = Site.objects.update_or_create(
			id=settings.SITE_ID,
			defaults={"domain": "example.com", "name": "example"},
		)

	def test_returns_site_domain_when_no_custom_setting(self):
		self.assertEqual(_site_allowed_domains(self.site), "example.com")

	def test_returns_site_domain_when_custom_setting_blank(self):
		CustomSetting.objects.create(site=self.site, title="bare", allowed_domains="")
		self.assertEqual(_site_allowed_domains(self.site), "example.com")

	def test_combines_site_domain_with_configured_domains(self):
		CustomSetting.objects.create(
			site=self.site,
			title="combined",
			allowed_domains="partner.org, friend.net",
		)
		combined = _site_allowed_domains(self.site)
		self.assertIn("example.com", combined)
		self.assertIn("partner.org", combined)
		self.assertIn("friend.net", combined)


class CheckOriginAllowedTest(TestCase):
	def setUp(self):
		self.site, _ = Site.objects.update_or_create(
			id=settings.SITE_ID,
			defaults={"domain": "example.com", "name": "example"},
		)

	def test_site_domain_is_always_allowed(self):
		self.assertTrue(_check_origin_allowed("example.com", self.site))

	def test_site_subdomain_is_allowed(self):
		self.assertTrue(_check_origin_allowed("www.example.com", self.site))

	def test_foreign_origin_rejected_without_custom_setting(self):
		self.assertFalse(_check_origin_allowed("evil.com", self.site))

	def test_configured_domain_is_allowed(self):
		CustomSetting.objects.create(
			site=self.site,
			title="cfg",
			allowed_domains="partner.org",
		)
		self.assertTrue(_check_origin_allowed("partner.org", self.site))

	def test_non_configured_domain_is_rejected(self):
		CustomSetting.objects.create(
			site=self.site,
			title="cfg",
			allowed_domains="partner.org",
		)
		self.assertFalse(_check_origin_allowed("evil.com", self.site))


class ErrorRedirectSiteTest(TestCase):
	"""Where subscribe_view redirects when the request's lists name no single site."""

	def setUp(self):
		self.factory = RequestFactory()
		org = Organization.objects.create(name="Redirect Org")
		self.team = Team.objects.create(organization=org, name="Red", slug="red")
		self.default_site, _ = Site.objects.update_or_create(
			id=settings.SITE_ID,
			defaults={"domain": "example.com", "name": "example"},
		)
		self.second_site = Site.objects.create(domain="second.org", name="second")
		Site.objects.clear_cache()
		self.addCleanup(Site.objects.clear_cache)

	def _post(self, list_ids=("99999",), **headers):
		data = {"first_name": "A", "last_name": "B", "email": "a@b.org"}
		if list_ids:
			data["list"] = list(list_ids)
		request = self.factory.post("/subscribe/", data, **headers)
		with self.assertLogs("subscriptions.views", level="WARNING"):
			return subscribe_view(request)

	def assertRedirectsToError(self, response, base):
		self.assertEqual(response.status_code, 302)
		self.assertEqual(response["Location"], f"{base}/error/")
		self.assertFalse(Subscribers.objects.exists())

	@override_settings(ALLOWED_HOSTS=["testserver", "api.second.org"])
	def test_unknown_or_no_list_goes_to_the_requesting_site(self):
		cases = (
			({"HTTP_ORIGIN": "https://second.org"}, "https://second.org"),
			({"HTTP_ORIGIN": "https://www.second.org"}, "https://www.second.org"),
			({"HTTP_REFERER": "https://second.org/join/"}, "https://second.org"),
			({"HTTP_HOST": "api.second.org"}, "http://second.org"),
		)
		for list_ids in (("99999",), (), ("abc",), ("",), ("9" * 30,)):
			for headers, base in cases:
				with self.subTest(list_ids=list_ids, headers=headers):
					self.assertRedirectsToError(self._post(list_ids, **headers), base)

	def test_redirect_stays_on_our_domains(self):
		headers = (
			{"HTTP_ORIGIN": "https://evil.test"},
			{"HTTP_ORIGIN": "https://evil-second.org"},
			{"HTTP_ORIGIN": "https://second.org.evil.test"},
			{"HTTP_ORIGIN": "https://second.org@evil.test"},
			{"HTTP_REFERER": "https://evil.test/?next=second.org"},
			{"HTTP_HOST": "evil.test"},
			{"HTTP_ORIGIN": "javascript:alert(1)"},
			{"HTTP_ORIGIN": "null"},
			{"HTTP_ORIGIN": "https://[::1"},
			{"HTTP_REFERER": "http://second.org]/"},
		)
		for header in headers:
			with self.subTest(header=header):
				self.assertRedirectsToError(self._post(**header), "http://example.com")

	def test_odd_scheme_on_our_domain_is_not_echoed(self):
		for origin in ("javascript://second.org", "ftp://second.org", "//second.org"):
			with self.subTest(origin=origin):
				self.assertRedirectsToError(
					self._post(HTTP_ORIGIN=origin), "http://second.org"
				)

	def test_malformed_origin_with_a_valid_list_is_rejected(self):
		lst = create_list(list_name="Daily", team=self.team)
		response = self._post((str(lst.pk),), HTTP_ORIGIN="https://[::1")
		self.assertRedirectsToError(response, f"http://{lst.site.domain}")

	def test_site_id_is_the_last_resort(self):
		with override_settings(SITE_ID=self.second_site.pk):
			Site.objects.clear_cache()
			self.assertRedirectsToError(self._post(), "http://second.org")
			self.assertRedirectsToError(
				self._post((), HTTP_ORIGIN="https://evil.test"), "http://second.org"
			)

	def test_lists_spanning_sites_use_the_default_site(self):
		first = create_list(list_name="One", team=self.team, site=self.default_site)
		second = create_list(list_name="Two", team=self.team, site=self.second_site)
		response = self._post(
			(str(first.pk), str(second.pk)), HTTP_ORIGIN="https://second.org"
		)
		self.assertRedirectsToError(response, "http://example.com")


class ParseSiteIdTest(SimpleTestCase):
	def test_unset_or_blank_is_site_one(self):
		for value in (None, "", "  "):
			self.assertEqual(_parse_site_id(value), 1)

	def test_positive_integer(self):
		self.assertEqual(_parse_site_id("3"), 3)
		self.assertEqual(_parse_site_id(" 12 "), 12)

	def test_anything_else_is_refused(self):
		for value in ("abc", "0", "-1", "1.5", "+3", "\u00b2"):
			with self.subTest(value=value):
				with self.assertRaisesMessage(ImproperlyConfigured, "SITE_ID"):
					_parse_site_id(value)
