from unittest.mock import patch, MagicMock

from django.contrib.admin import site as admin_site
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.contrib.sites.models import Site
from django.db import IntegrityError
from django.test import TestCase, Client
from django.urls import reverse

from organizations.models import Organization
from gregory.models import Team
from sitesettings.models import CustomSetting
from subscriptions.admin import AnnouncementAdmin
from subscriptions.models import (
	Announcement,
	AnnouncementRecipient,
	Subscribers,
	ListSubscription,
)
from subscriptions.tests.helpers import create_list


class AnnouncementStrTest(TestCase):
	def test_str_draft(self):
		ann = Announcement(subject="Hello world", status="draft")
		self.assertEqual(str(ann), "Hello world (Draft)")

	def test_str_sent(self):
		ann = Announcement(subject="Hello world", status="sent")
		self.assertEqual(str(ann), "Hello world (Sent)")

	def test_status_choices(self):
		values = [v for v, _ in Announcement.STATUS_CHOICES]
		self.assertIn("draft", values)
		self.assertIn("sending", values)
		self.assertIn("sent", values)
		self.assertIn("failed", values)


class AnnouncementRecipientUniqueTogetherTest(TestCase):
	@classmethod
	def setUpTestData(cls):
		org = Organization.objects.create(name="Test Org")
		team = Team.objects.create(organization=org, name="Team A", slug="team-a")
		cls.lst = create_list(list_name="Weekly", team=team)
		cls.ann = Announcement.objects.create(
			subject="Notice", body="<p>Hi</p>", organization=org
		)
		cls.sub = Subscribers.objects.create(
			first_name="Alice", last_name="Smith", email="alice@example.com"
		)

	def test_duplicate_raises_integrity_error(self):
		AnnouncementRecipient.objects.create(
			announcement=self.ann,
			subscriber=self.sub,
			list=self.lst,
		)
		with self.assertRaises(IntegrityError):
			AnnouncementRecipient.objects.create(
				announcement=self.ann,
				subscriber=self.sub,
				list=self.lst,
			)

	def test_update_or_create_does_not_raise(self):
		"""Retrying via update_or_create must not raise IntegrityError."""
		AnnouncementRecipient.objects.create(
			announcement=self.ann,
			subscriber=self.sub,
			list=self.lst,
			success=False,
			error_message="timeout",
		)
		obj, created = AnnouncementRecipient.objects.update_or_create(
			announcement=self.ann,
			subscriber=self.sub,
			defaults={"list": self.lst, "success": True, "error_message": ""},
		)
		self.assertFalse(created)
		self.assertTrue(obj.success)


class RenderAnnouncementEmailContextTest(TestCase):
	@classmethod
	def setUpTestData(cls):
		org = Organization.objects.create(name="Ctx Org")
		cls.team = Team.objects.create(
			organization=org, name="Ctx Team", slug="ctx-team"
		)
		cls.lst = create_list(list_name="Digest", team=cls.team)
		cls.ann = Announcement.objects.create(
			subject="Test Email",
			body="<p>Hello</p>",
			header_title="My Title",
			header_tagline="My Tagline",
			organization=org,
		)
		cls.site = Site.objects.get_or_create(
			id=1, defaults={"domain": "example.com", "name": "Example"}
		)[0]
		cls.site.domain = "example.com"
		cls.site.save()

	def setUp(self):
		# AnnouncementAdmin isn't deep-copyable (holds a reference to the
		# admin site registry), so it can't live in setUpTestData.
		self.admin = AnnouncementAdmin(Announcement, admin_site)

	def _render_and_capture_context(self, **kwargs):
		"""Call _render_announcement_email and capture the context passed to render_to_string."""
		captured = {}

		def fake_render(template_name, context):
			captured.update(context)
			return "<html></html>"

		# admin._render_announcement_email delegates to
		# announcement_send.render_announcement_email, which is where
		# render_to_string is actually called now.
		with patch(
			"subscriptions.utils.announcement_send.render_to_string",
			side_effect=fake_render,
		):
			self.admin._render_announcement_email(self.ann, **kwargs)

		return captured

	def test_current_date_always_present(self):
		ctx = self._render_and_capture_context()
		self.assertIn("current_date", ctx)
		self.assertIsNotNone(ctx["current_date"])

	def test_unsubscribe_base_url_is_site_root(self):
		sub = Subscribers.objects.create(
			first_name="Bob", last_name="Jones", email="bob@example.com"
		)
		ctx = self._render_and_capture_context(
			subscriber=sub, site=self.site, list_id=self.lst.list_id
		)
		self.assertIn("unsubscribe_base_url", ctx)
		url = ctx["unsubscribe_base_url"]
		# Must be the site root — not a token-specific path
		self.assertEqual(url, "https://example.com")
		self.assertNotIn("unsubscribe", url)
		self.assertNotIn("token", url)

	def test_list_id_passed_into_context(self):
		ctx = self._render_and_capture_context(list_id=self.lst.list_id)
		self.assertIn("list_id", ctx)
		self.assertEqual(ctx["list_id"], self.lst.list_id)

	def test_list_id_absent_when_not_provided(self):
		ctx = self._render_and_capture_context()
		self.assertNotIn("list_id", ctx)


class SendViewRedirectTest(TestCase):
	@classmethod
	def setUpTestData(cls):
		cls.superuser = User.objects.create_superuser(
			username="admin", password="password", email="admin@example.com"
		)
		cls.org = Organization.objects.create(name="Send Org")
		cls.team = Team.objects.create(
			organization=cls.org, name="Send Team", slug="send-team"
		)
		cls.lst = create_list(list_name="News", team=cls.team)

	def setUp(self):
		self.client = Client()
		self.client.force_login(self.superuser)

	def _make_announcement(self, status):
		ann = Announcement.objects.create(
			subject="Already sent",
			body="<p>content</p>",
			status=status,
			organization=self.org,
		)
		ann.lists.add(self.lst)
		return ann

	def _send_url(self, pk):
		return reverse("admin:subscriptions_announcement_send", args=[pk])

	def test_redirects_with_warning_when_already_sent(self):
		ann = self._make_announcement("sent")
		response = self.client.post(self._send_url(ann.pk))
		self.assertRedirects(
			response,
			reverse("admin:subscriptions_announcement_change", args=[ann.pk]),
			fetch_redirect_response=False,
		)
		msgs = list(get_messages(response.wsgi_request))
		self.assertTrue(any("already been sent" in str(m) for m in msgs))

	def test_redirects_with_warning_when_sending(self):
		ann = self._make_announcement("sending")
		response = self.client.post(self._send_url(ann.pk))
		self.assertRedirects(
			response,
			reverse("admin:subscriptions_announcement_change", args=[ann.pk]),
			fetch_redirect_response=False,
		)
		msgs = list(get_messages(response.wsgi_request))
		self.assertTrue(any("already been sent" in str(m) for m in msgs))


class SendViewQueuesRatherThanSendsTest(TestCase):
	"""send_view no longer calls Postmark directly — it validates and sets
	status='queued'; the send_announcement management command (cron) does
	the actual send. This keeps a large send from being killed mid-flight
	by nginx's/gunicorn's request timeouts (audit finding 12)."""

	@classmethod
	def setUpTestData(cls):
		cls.superuser = User.objects.create_superuser(
			username="admin2", password="password", email="admin2@example.com"
		)
		cls.org = Organization.objects.create(name="Norm Org")
		cls.team = Team.objects.create(
			organization=cls.org, name="Norm Team", slug="norm-team"
		)
		# Give the list a Site + CustomSetting so the validation gate passes.
		cls.norm_site = Site.objects.get_or_create(
			id=20, defaults={"domain": "norm.example.com", "name": "Norm"}
		)[0]
		cls.norm_site.domain = "norm.example.com"
		cls.norm_site.save()
		CustomSetting.objects.get_or_create(
			site=cls.norm_site,
			defaults={
				"title": "Norm CS",
				"api_domain": "api.norm.example.com",
				"postmark_api_token": "norm-token",
			},
		)
		cls.lst = create_list(
			list_name="Norm List", team=cls.team, site=cls.norm_site
		)
		cls.sub = Subscribers.objects.create(
			first_name="Carol", last_name="Danvers", email="carol@example.com"
		)
		ListSubscription.objects.create(
			subscriber=cls.sub, list=cls.lst, is_active=True
		)
		cls.sub.active = True
		cls.sub.save()

	def setUp(self):
		self.client = Client()
		self.client.force_login(self.superuser)

	def _send_url(self, pk):
		return reverse("admin:subscriptions_announcement_send", args=[pk])

	def _make_announcement(self, subject):
		ann = Announcement.objects.create(
			subject=subject, body="<p>Body</p>", status="draft", organization=self.org
		)
		ann.lists.add(self.lst)
		return ann

	def test_post_send_sets_status_queued_without_calling_postmark(self):
		ann = self._make_announcement("My Announcement")
		with patch(
			"subscriptions.utils.announcement_send.send_email",
			side_effect=AssertionError("Postmark must not be called from send_view"),
		):
			self.client.post(self._send_url(ann.pk))
		ann.refresh_from_db()
		self.assertEqual(ann.status, "queued")

	def test_second_send_post_while_queued_is_rejected(self):
		ann = self._make_announcement("My Announcement")
		self.client.post(self._send_url(ann.pk))
		ann.refresh_from_db()
		self.assertEqual(ann.status, "queued")

		response = self.client.post(self._send_url(ann.pk))
		msgs = [str(m) for m in get_messages(response.wsgi_request)]
		self.assertTrue(any("already queued" in m for m in msgs), msgs)
		ann.refresh_from_db()
		self.assertEqual(ann.status, "queued")  # unchanged, not re-validated


class SendAnnouncementSubjectNormalisationTest(TestCase):
	"""send_announcement() (invoked by the send_announcement command once an
	announcement is queued) must strip any leading [TEST] prefix."""

	@classmethod
	def setUpTestData(cls):
		cls.org = Organization.objects.create(name="Norm Org 2")
		cls.team = Team.objects.create(
			organization=cls.org, name="Norm Team 2", slug="norm-team-2"
		)
		cls.norm_site = Site.objects.get_or_create(
			id=21, defaults={"domain": "norm2.example.com", "name": "Norm2"}
		)[0]
		cls.norm_site.domain = "norm2.example.com"
		cls.norm_site.save()
		CustomSetting.objects.get_or_create(
			site=cls.norm_site,
			defaults={
				"title": "Norm CS 2",
				"api_domain": "api.norm2.example.com",
				"postmark_api_token": "norm2-token",
			},
		)
		cls.lst = create_list(
			list_name="Norm List 2", team=cls.team, site=cls.norm_site
		)
		cls.sub = Subscribers.objects.create(
			first_name="Carol", last_name="Danvers", email="carol2@example.com"
		)
		ListSubscription.objects.create(
			subscriber=cls.sub, list=cls.lst, is_active=True
		)
		cls.sub.active = True
		cls.sub.save()

	def _make_announcement(self, subject):
		ann = Announcement.objects.create(
			subject=subject, body="<p>Body</p>", status="queued", organization=self.org
		)
		ann.lists.add(self.lst)
		return ann

	def _send_and_capture(self, ann):
		from subscriptions.utils.announcement_send import send_announcement

		mock_response = MagicMock()
		mock_response.status_code = 200
		mock_response.json.return_value = {"MessageID": "test"}
		with patch(
			"subscriptions.utils.announcement_send.send_email",
			return_value=mock_response,
		) as mock_send:
			send_announcement(ann)
		return mock_send

	def test_test_prefix_stripped_on_send(self):
		ann = self._make_announcement("[TEST] My Announcement")
		mock_send = self._send_and_capture(ann)
		mock_send.assert_called_once()
		_, kwargs = mock_send.call_args
		self.assertEqual(kwargs["subject"], "My Announcement")

	def test_clean_subject_unchanged_on_send(self):
		ann = self._make_announcement("My Announcement")
		mock_send = self._send_and_capture(ann)
		mock_send.assert_called_once()
		_, kwargs = mock_send.call_args
		self.assertEqual(kwargs["subject"], "My Announcement")


class RenderAnnouncementTaglineAndPreheaderTest(TestCase):
	"""Tests for show_header_tagline and preheader_text rendering."""

	@classmethod
	def setUpTestData(cls):
		org = Organization.objects.create(name="Tag Org")
		team = Team.objects.create(organization=org, name="Tag Team", slug="tag-team")
		cls.lst = create_list(list_name="Tag List", team=team)

	def setUp(self):
		# AnnouncementAdmin isn't deep-copyable (holds a reference to the
		# admin site registry), so it can't live in setUpTestData.
		self.admin = AnnouncementAdmin(Announcement, admin_site)

	def _render(self, **ann_kwargs):
		ann = Announcement(subject="Test", body="<p>Body</p>", **ann_kwargs)
		# Bypass DB so we can test rendering without saving
		return self.admin._render_announcement_email(ann)

	def test_tagline_present_by_default(self):
		html = self._render()
		# Default tagline text should appear
		self.assertIn("Scientific Research Intelligence", html)

	def test_show_header_tagline_false_hides_tagline(self):
		# Supply a custom preheader_text so the fallback "Scientific Research Intelligence"
		# doesn't appear in the preheader and pollute this assertion.
		html = self._render(
			show_header_tagline=False, preheader_text="Custom preview text"
		)
		self.assertNotIn("Scientific Research Intelligence", html)

	def test_custom_tagline_shown_when_show_tagline_true(self):
		html = self._render(
			header_tagline="My Custom Tagline", show_header_tagline=True
		)
		self.assertIn("My Custom Tagline", html)

	def test_custom_tagline_hidden_when_show_tagline_false(self):
		html = self._render(
			header_tagline="My Custom Tagline", show_header_tagline=False
		)
		self.assertNotIn("My Custom Tagline", html)

	def test_preheader_text_used_when_set(self):
		html = self._render(preheader_text="Read the latest news")
		self.assertIn("Read the latest news", html)

	def test_preheader_fallback_when_empty(self):
		html = self._render(preheader_text="")
		self.assertIn(
			"Latest updates powered by Gregory AI Scientific Research Intelligence",
			html,
		)

	def test_preheader_fallback_not_shown_when_custom_set(self):
		html = self._render(preheader_text="Custom preview")
		self.assertNotIn(
			"Latest updates powered by Gregory AI Scientific Research Intelligence",
			html,
		)


# ---------------------------------------------------------------------------
# Validation-gate tests — send_test_view and send_view
# ---------------------------------------------------------------------------


class _SendValidationBase(TestCase):
	"""Shared setUp for validation-gate tests."""

	@classmethod
	def setUpTestData(cls):
		cls.superuser = User.objects.create_superuser(
			username="val_admin", password="password", email="val_admin@example.com"
		)
		cls.org = Organization.objects.create(name="Val Org")
		cls.team = Team.objects.create(
			organization=cls.org, name="Val Team", slug="val-team"
		)

		# Site used by tests
		cls.site = Site.objects.get_or_create(
			id=10, defaults={"domain": "val.example.com", "name": "Val Example"}
		)[0]
		cls.site.domain = "val.example.com"
		cls.site.save()

		# Default valid CustomSetting — individual tests mutate api_domain or
		# delete it; the per-test transaction rollback restores this row
		# before the next test's setUp runs.
		cls.cs = CustomSetting.objects.create(
			site=cls.site,
			title="Val CS",
			api_domain="api.val.example.com",
			postmark_api_token="val-token",
		)

		cls.lst = create_list(
			list_name="Val List", team=cls.team, site=cls.site
		)

	def setUp(self):
		self.client = Client()
		self.client.force_login(self.superuser)

	def _make_announcement(self, body="<p>Hello</p>", status="draft"):
		ann = Announcement.objects.create(
			subject="Test Ann", body=body, status=status, organization=self.org
		)
		ann.lists.add(self.lst)
		return ann

	def _send_test_url(self, pk):
		return reverse("admin:subscriptions_announcement_send_test", args=[pk])

	def _send_url(self, pk):
		return reverse("admin:subscriptions_announcement_send", args=[pk])

	def _postmark_mock(self, status_code=200):
		r = MagicMock()
		r.status_code = status_code
		r.text = '{"MessageID":"test"}'
		return r


class SendTestValidationTests(_SendValidationBase):
	"""send_test_view validation gate."""

	def test_send_test_blocks_when_api_domain_blank(self):
		"""Blank api_domain must block the test send and show an error."""
		self.cs.api_domain = ""
		self.cs.save()
		ann = self._make_announcement()
		with patch(
			"subscriptions.management.commands.utils.send_email.requests.post",
			side_effect=AssertionError("Postmark must not be called"),
		):
			response = self.client.post(self._send_test_url(ann.pk))
		self.assertRedirects(
			response,
			reverse("admin:subscriptions_announcement_change", args=[ann.pk]),
			fetch_redirect_response=False,
		)
		msgs = [str(m) for m in get_messages(response.wsgi_request)]
		self.assertTrue(any("api_domain" in m for m in msgs), msgs)

	def test_send_test_blocks_when_custom_settings_missing(self):
		"""No CustomSetting for the list's site must block the send."""
		self.cs.delete()
		ann = self._make_announcement()
		with patch(
			"subscriptions.management.commands.utils.send_email.requests.post",
			side_effect=AssertionError("Postmark must not be called"),
		):
			response = self.client.post(self._send_test_url(ann.pk))
		self.assertRedirects(
			response,
			reverse("admin:subscriptions_announcement_change", args=[ann.pk]),
			fetch_redirect_response=False,
		)
		msgs = [str(m) for m in get_messages(response.wsgi_request)]
		self.assertTrue(any("CustomSetting" in m for m in msgs), msgs)

	def test_send_test_blocks_when_body_has_foreign_img_host(self):
		"""Absolute <img> pointing at a different host must block the send."""
		body = '<img src="https://api.other.com/media/x.png" alt="x">'
		ann = self._make_announcement(body=body)
		with patch(
			"subscriptions.management.commands.utils.send_email.requests.post",
			side_effect=AssertionError("Postmark must not be called"),
		):
			response = self.client.post(self._send_test_url(ann.pk))
		self.assertRedirects(
			response,
			reverse("admin:subscriptions_announcement_change", args=[ann.pk]),
			fetch_redirect_response=False,
		)
		msgs = [str(m) for m in get_messages(response.wsgi_request)]
		combined = " ".join(msgs)
		self.assertIn("api.other.com", combined)
		self.assertIn("api.val.example.com", combined)

	def test_send_test_succeeds_with_valid_config(self):
		"""Valid config + relative /media/ src must reach Postmark exactly once."""
		ann = self._make_announcement(
			body='<p>Hello <img src="/media/x.png" alt="x"></p>'
		)
		mock_resp = self._postmark_mock()
		with patch(
			"subscriptions.management.commands.utils.send_email.requests.post",
			return_value=mock_resp,
		) as mock_post:
			response = self.client.post(self._send_test_url(ann.pk))
		self.assertRedirects(
			response,
			reverse("admin:subscriptions_announcement_change", args=[ann.pk]),
			fetch_redirect_response=False,
		)
		mock_post.assert_called_once()


class SendLiveValidationTests(_SendValidationBase):
	"""send_view validation gate."""

	def test_send_live_aborts_before_marking_sending(self):
		"""Broken config on both lists must leave announcement.status unchanged."""
		# Second list with a different site that has no CustomSetting
		site2 = Site.objects.get_or_create(
			id=11, defaults={"domain": "broken.example.com", "name": "Broken"}
		)[0]
		site2.domain = "broken.example.com"
		site2.save()
		lst2 = create_list(list_name="Broken List", team=self.team, site=site2)

		# First list also gets broken by blanking api_domain
		self.cs.api_domain = ""
		self.cs.save()

		ann = self._make_announcement()
		ann.lists.add(lst2)  # Two lists, both broken

		sub = Subscribers.objects.create(
			first_name="Dave", last_name="D", email="dave@example.com"
		)
		ListSubscription.objects.create(subscriber=sub, list=self.lst, is_active=True)
		sub.active = True
		sub.save()

		initial_status = ann.status
		with patch(
			"subscriptions.management.commands.utils.send_email.requests.post",
			side_effect=AssertionError("Postmark must not be called"),
		):
			self.client.post(self._send_url(ann.pk))

		ann.refresh_from_db()
		self.assertEqual(
			ann.status,
			initial_status,
			"announcement.status must remain unchanged when validation fails",
		)
