"""
Suppressions belong to the Postmark account they came from: what happens on one
tenant's account must not silence, or undo, another's.
"""

import json
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.contrib.sites.models import Site
from django.core.management import CommandError, call_command
from django.db import InterfaceError, OperationalError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from organizations.models import Organization

from gregory.models import OrganizationSite
from sitesettings.models import CustomSetting
from subscriptions.management.commands.utils.get_credentials import (
	get_postmark_credentials,
)
from subscriptions.models import (
	EmailMessage,
	ListSubscription,
	Subscribers,
	SuppressionEvent,
)
from subscriptions.tests.helpers import basic_auth, organization_credentials
from subscriptions.tests.test_postmark_tenancy import Tenant
from subscriptions.utils.author_outreach import is_contact_blocked
from subscriptions.utils.suppression import (
	deactivate_subscribers,
	suppress_after_406,
)

EMAIL = "person@example.com"


class Base(TestCase):
	"""Two tenants, A and B, each with its own Postmark account, and one person
	on a list of each."""

	def setUp(self):
		self.a = Tenant("alpha", org_token="token-a")
		self.b = Tenant("beta", org_token="token-b")
		self.a_list = self.a.list(list_name="A list")
		self.b_list = self.b.list(list_name="B list")
		self.person = Subscribers.objects.create(first_name="P", email=EMAIL)
		self.a_sub = self.join(self.a_list)
		self.b_sub = self.join(self.b_list)
		self.clock = timezone.now() - timedelta(days=30)

	def join(self, lst):
		return ListSubscription.objects.create(subscriber=self.person, list=lst)

	def login(self, record):
		if isinstance(record, CustomSetting):
			return basic_auth(f"site-{record.site_id}", record.postmark_webhook_password)
		return basic_auth(f"org-{record.organization_id}", record.postmark_webhook_password)

	def post(self, tenant, suppress, reason=None, **extra):
		"""One Subscription Change, shaped as Postmark sends it: a lift has a
		null reason and a null MessageID."""
		self.clock += timedelta(minutes=1)
		payload = {
			"RecordType": "SubscriptionChange",
			"MessageID": "00000000-0000-0000-0000-000000000000" if suppress else None,
			"ServerID": 23,
			"MessageStream": "broadcast",
			"ChangedAt": self.clock.isoformat(),
			"Recipient": EMAIL,
			"Origin": "Recipient",
			"SuppressSending": suppress,
			"SuppressionReason": reason,
			"Tag": "",
			"Metadata": {},
			**extra,
		}
		record = tenant.credentials if isinstance(tenant, Tenant) else tenant
		response = self.client.post(
			"/webhooks/",
			data=json.dumps(payload),
			content_type="application/json",
			HTTP_AUTHORIZATION=self.login(record),
		)
		self.assertEqual(response.status_code, 200)
		return SuppressionEvent.objects.order_by("-pk").first()

	def suppress(self, tenant, reason="HardBounce", **extra):
		return self.post(tenant, True, reason, **extra)

	def lift(self, tenant, reason=None, **extra):
		return self.post(tenant, False, reason, **extra)

	def assertState(self, a, b, active):
		self.a_sub.refresh_from_db()
		self.b_sub.refresh_from_db()
		self.person.refresh_from_db()
		self.assertEqual(
			(self.a_sub.is_active, self.b_sub.is_active, self.person.active),
			(a, b, active),
		)


class WhatASuppressionTurnsOffTests(Base):
	def test_hard_bounce_is_for_everyone(self):
		event = self.suppress(self.a)
		self.assertState(False, False, False)
		self.assertTrue(event.applies_globally)
		self.assertEqual(event.source_organization, self.a.organization)
		self.assertIsNone(event.source_site)

	def test_other_reasons_stay_with_the_tenant(self):
		for reason in ("ManualSuppression", "SpamComplaint", "SomethingNew", None):
			with self.subTest(reason=reason):
				ListSubscription.objects.update(is_active=True)
				event = self.suppress(self.a, reason)
				self.assertState(False, True, True)
				self.assertFalse(event.applies_globally)
				self.assertEqual(event.deactivated_list_subscription_ids, [self.a_sub.pk])

	def test_406_stays_with_the_credentials_used(self):
		suppress_after_406(self.person.pk, get_postmark_credentials(self.a.site), "406")
		self.assertState(False, True, True)
		event = SuppressionEvent.objects.get()
		self.assertEqual(event.record_type, "ReactiveSendFailure")
		self.assertEqual(event.source_organization, self.a.organization)

	def test_admin_disable_is_for_everyone(self):
		deactivate_subscribers([self.person.pk])
		self.assertState(False, False, False)
		self.assertTrue(SuppressionEvent.objects.get().applies_globally)

	def test_unsubscribe_links_work_as_before(self):
		self.client.post(
			reverse(
				"unsubscribe_site",
				args=[self.person.unsubscribe_token, self.a.site.pk],
			)
		)
		self.assertState(False, True, True)


class SharedAccountTests(Base):
	def setUp(self):
		super().setUp()
		self.shared, self.own = (self.extra_site(name) for name in ("shared", "own"))
		CustomSetting.objects.create(site=self.own, title="own", postmark_api_token="own-tok")
		self.shared_sub = self.join(self.a.list_on(self.shared))
		self.own_sub = self.join(self.a.list_on(self.own))

	def extra_site(self, name):
		site = Site.objects.create(domain=f"{name}.test", name=name)
		OrganizationSite.objects.create(organization=self.a.organization, site=site)
		self.a.list_on = lambda s: self.a.organization.teams.first().lists.create(
			list_name=f"{s.name} list", site=s
		)
		return site

	def is_on(self, sub):
		sub.refresh_from_db()
		return sub.is_active

	def test_sites_using_the_organisations_token_share_a_suppression(self):
		self.suppress(self.a, "ManualSuppression")
		self.assertFalse(self.is_on(self.a_sub))
		self.assertFalse(self.is_on(self.shared_sub))
		self.assertTrue(self.is_on(self.own_sub))

	def test_a_site_login_is_for_that_site_only(self):
		record = CustomSetting.objects.get(site=self.own)
		event = self.suppress(record, "ManualSuppression")
		self.assertEqual(event.source_site, self.own)
		self.assertFalse(self.is_on(self.own_sub))
		self.assertTrue(self.is_on(self.a_sub))

	def test_the_message_adds_a_site_that_has_since_moved(self):
		EmailMessage.objects.create(message_id="m-1", recipient=EMAIL, site=self.own)
		self.suppress(self.a, "ManualSuppression", MessageID="m-1")
		self.assertFalse(self.is_on(self.own_sub))

	def test_but_not_another_organisations(self):
		EmailMessage.objects.create(message_id="m-2", recipient=EMAIL, site=self.b.site)
		self.suppress(self.a, "ManualSuppression", MessageID="m-2")
		self.assertState(False, True, True)

	def test_an_organisation_with_no_matching_site_changes_nothing(self):
		lone = Organization.objects.create(name="lone", slug="lone")
		record = organization_credentials(lone)
		for suppress in (True, False):
			event = self.post(record, suppress, "HardBounce")
			self.assertEqual(event.action_taken, "record_only")
			self.assertIn("No site", event.flag_reason)
		self.assertState(True, True, True)


class ReplayAndOrderTests(Base):
	def test_two_tenants_at_the_same_moment_are_two_events_and_a_replay_is_none(self):
		when = self.clock.isoformat()
		self.suppress(self.a, ChangedAt=when)
		self.suppress(self.b, ChangedAt=when)
		self.suppress(self.a, ChangedAt=when)
		self.assertEqual(SuppressionEvent.objects.count(), 2)

	def test_another_tenants_later_event_does_not_make_one_look_old(self):
		self.suppress(self.b, "ManualSuppression", ChangedAt=timezone.now().isoformat())
		self.suppress(self.a, "ManualSuppression")
		self.assertState(False, False, True)

	def test_nor_does_a_406_recorded_a_moment_earlier(self):
		suppress_after_406(self.person.pk, get_postmark_credentials(self.a.site), "406")
		event = self.suppress(self.a)
		self.assertEqual(event.action_taken, "suppressed")

	def test_a_406_then_the_delayed_webhook_can_still_be_lifted(self):
		suppress_after_406(self.person.pk, get_postmark_credentials(self.a.site), "406")
		self.suppress(self.a, "ManualSuppression")
		self.lift(self.a)
		self.assertState(True, True, True)
		self.assertFalse(SuppressionEvent.objects.filter(action_taken="suppressed", resolved_at=None).exists())

	def test_a_406_alone_is_not_lifted(self):
		suppress_after_406(self.person.pk, get_postmark_credentials(self.a.site), "406")
		self.assertEqual(self.lift(self.a).action_taken, "record_only")
		self.assertState(False, True, True)


class LiftTests(Base):
	def test_real_lift_payload_restores_after_a_bounce_and_an_unsubscribe(self):
		for reason in ("HardBounce", "ManualSuppression"):
			with self.subTest(reason=reason):
				self.suppress(self.a, reason)
				self.assertEqual(self.lift(self.a).action_taken, "auto_restored")
				self.assertState(True, True, True)

	def test_but_not_after_a_complaint_or_an_unknown_reason(self):
		for reason in ("SpamComplaint", "SomethingNew", None):
			with self.subTest(reason=reason):
				SuppressionEvent.objects.all().delete()
				ListSubscription.objects.update(is_active=True)
				self.suppress(self.a, reason)
				self.assertEqual(self.lift(self.a).action_taken, "record_only")
				self.assertState(False, True, True)

	def test_a_complaint_is_never_lifted(self):
		self.suppress(self.a, "SpamComplaint")
		self.suppress(self.a, "ManualSuppression")
		self.assertEqual(self.lift(self.a, "ManualSuppression").action_taken, "record_only")
		self.assertState(False, True, True)

	def test_nor_is_a_complaint_that_arrived_late(self):
		early = self.clock.isoformat()
		self.suppress(self.a, "HardBounce")
		self.assertEqual(
			self.suppress(self.a, "SpamComplaint", ChangedAt=early).action_taken, "record_only"
		)
		self.assertEqual(self.lift(self.a).action_taken, "record_only")
		self.assertState(False, False, False)

	def test_one_tenant_cannot_lift_anothers(self):
		self.suppress(self.a)
		self.assertEqual(self.lift(self.b).action_taken, "record_only")
		self.assertState(False, False, False)

	def test_an_unsubscribe_at_b_survives_a_lift_at_a(self):
		self.suppress(self.a)
		self.suppress(self.b, "ManualSuppression")
		self.lift(self.a)
		self.assertState(True, False, True)
		self.lift(self.b)
		self.assertState(True, True, True)

	def test_two_hard_bounces_need_both_lifted(self):
		for first, second in ((self.a, self.b), (self.b, self.a)):
			with self.subTest(first=first.organization.name):
				self.suppress(self.a)
				self.suppress(self.b)
				self.lift(first)
				self.assertState(False, False, False)
				self.lift(second)
				self.assertState(True, True, True)

	def test_a_list_left_before_stays_left(self):
		ListSubscription.objects.filter(pk=self.b_sub.pk).update(is_active=False)
		self.suppress(self.a)
		self.lift(self.a)
		self.assertState(True, False, True)


class UnsubscribeWhileSuppressedTests(Base):
	def unsubscribe(self, scope, *args):
		response = self.client.post(
			reverse(
				f"unsubscribe_{scope}",
				args=[self.person.unsubscribe_token, *args],
			)
		)
		self.assertContains(response, "You have been unsubscribed")

	def test_from_a_list(self):
		self.suppress(self.a)
		self.unsubscribe("list", self.a_list.pk)
		self.lift(self.a)
		self.assertState(False, True, True)

	def test_from_a_site(self):
		self.suppress(self.a)
		self.unsubscribe("site", self.b.site.pk)
		self.lift(self.a)
		self.assertState(True, False, True)

	def test_from_everything(self):
		self.suppress(self.a)
		self.unsubscribe("all")
		self.lift(self.a)
		self.assertState(False, False, False)

	def test_opting_out_of_everything_first_is_not_undone_either(self):
		self.unsubscribe("all")
		self.suppress(self.a)
		self.lift(self.a)
		self.assertState(False, False, False)


class ResubscribeWhileSuppressedTests(Base):
	def resubscribe(self):
		self.client.post(
			"/subscriptions/new/",
			{"first_name": "P", "last_name": "Q", "email": EMAIL, "list": [self.a_list.pk]},
			HTTP_ORIGIN=f"https://{self.a.site.domain}",
		)

	def test_a_hard_bounce_blocks_it_and_the_lift_still_restores(self):
		self.suppress(self.a)
		self.resubscribe()
		self.assertState(False, False, False)
		self.lift(self.a)
		self.assertState(True, True, True)

	def test_leaving_again_is_not_undone_by_the_lift(self):
		self.suppress(self.a, "ManualSuppression")
		self.resubscribe()
		self.assertState(True, True, True)
		ListSubscription.objects.filter(pk=self.a_sub.pk).update(is_active=False)
		self.lift(self.a)
		self.assertState(False, True, True)


class AdminTests(Base):
	def setUp(self):
		super().setUp()
		self.client.force_login(User.objects.create_superuser("root", "r@x.test", "x"))

	def action(self, name):
		self.client.post(
			reverse("admin:subscriptions_subscribers_changelist"),
			{"action": name, "_selected_action": [self.person.pk]},
		)

	def save_page(self, active):
		url = reverse("admin:subscriptions_subscribers_change", args=[self.person.pk])
		page = self.client.get(url)
		data = {}
		forms = [page.context["adminform"].form]
		for inline in page.context["inline_admin_formsets"]:
			forms.append(inline.formset.management_form)
			forms.extend(inline.formset.forms)
		for form in forms:
			for field in form:
				value = field.value()
				if value is not None and value is not False:
					data[field.html_name] = value
		data.pop("active", None)
		if active:
			data["active"] = "on"
		self.assertEqual(self.client.post(url, data).status_code, 302)

	def open_admin_events(self):
		return SuppressionEvent.objects.filter(record_type="AdminManual", resolved_at=None)

	def test_disable_all_emails_outlasts_a_postmark_lift(self):
		self.suppress(self.a)
		self.action("make_inactive")
		self.lift(self.a)
		self.assertState(False, False, False)

	def test_re_enabling_resolves_admin_events_and_sourceless_406s(self):
		for way in ("action", "page"):
			with self.subTest(way=way):
				SuppressionEvent.objects.all().delete()
				self.action("make_inactive")
				SuppressionEvent.objects.create(
					subscriber=self.person,
					email=EMAIL,
					record_type="ReactiveSendFailure",
					changed_at=timezone.now(),
				)
				self.action("make_active") if way == "action" else self.save_page(True)
				self.assertFalse(SuppressionEvent.objects.filter(resolved_at=None).exists())

	def test_nothing_is_resolved_unless_active_actually_changes(self):
		deactivate_subscribers([self.person.pk])
		Subscribers.objects.filter(pk=self.person.pk).update(active=True)
		self.action("make_active")
		self.save_page(True)
		self.assertEqual(self.open_admin_events().count(), 1)

	def test_tenant_events_stay_open(self):
		self.suppress(self.a)
		self.action("make_active")
		self.assertTrue(SuppressionEvent.objects.filter(resolved_at=None).exists())

	def test_unchecking_on_the_page_outlasts_a_lift(self):
		self.suppress(self.a)
		self.action("make_active")
		self.save_page(False)
		self.lift(self.a)
		self.person.refresh_from_db()
		self.assertFalse(self.person.active)

	def test_source_fields_are_for_superusers(self):
		event = self.suppress(self.a)
		url = reverse("admin:subscriptions_suppressionevent_change", args=[event.pk])
		self.assertContains(self.client.get(url), self.a.organization.name)
		staff = User.objects.create_user("staff", password="x", is_staff=True)
		staff.user_permissions.add(Permission.objects.get(codename="view_suppressionevent"))
		self.client.force_login(staff)
		response = self.client.get(url)
		self.assertEqual(response.status_code, 200)
		self.assertNotContains(response, self.a.organization.name)


class AuthorOutreachTests(Base):
	def test_a_lift_at_one_tenant_does_not_hide_a_suppression_at_another(self):
		# Not a subscriber: the events are recorded, never applied.
		self.person.delete()
		for reason in ("HardBounce", "ManualSuppression"):
			self.suppress(self.a, reason)
		self.assertTrue(is_contact_blocked(EMAIL))
		self.lift(self.b)
		self.assertTrue(is_contact_blocked(EMAIL))
		self.lift(self.a)
		self.assertFalse(is_contact_blocked(EMAIL))

	def test_an_open_event_blocks_whatever_came_later(self):
		self.suppress(self.a, "SpamComplaint")
		self.assertTrue(is_contact_blocked(EMAIL))
		self.lift(self.a)
		self.assertTrue(is_contact_blocked(EMAIL))

	def test_a_complaint_blocks_someone_who_is_not_a_subscriber_for_good(self):
		self.person.delete()
		self.suppress(self.a, "SpamComplaint")
		self.lift(self.a)
		self.assertTrue(is_contact_blocked(EMAIL))


class RobustnessTests(Base):
	def test_an_unavailable_database_asks_for_a_retry(self):
		body = json.dumps(
			{"RecordType": "SubscriptionChange", "Recipient": EMAIL, "SuppressSending": True}
		)
		auth = self.login(self.a.credentials)
		for target in (
			"subscriptions.views.tenant_login",
			"subscriptions.utils.postmark_webhook.event_site_ids",
		):
			for error in (OperationalError, InterfaceError):
				with self.subTest(target=target, error=error.__name__), mock.patch(
					target, side_effect=error("gone")
				), self.assertLogs("subscriptions.views", "ERROR"):
					response = self.client.post(
						"/webhooks/", data=body, content_type="application/json", HTTP_AUTHORIZATION=auth
					)
					self.assertEqual(response.status_code, 503)
		self.assertState(True, True, True)

	def test_odd_payloads_answer_200_and_change_nothing(self):
		auth = self.login(self.a.credentials)
		bodies = ["not json", "[]", "null", '{"RecordType": []}', "[" * 100000]
		change = {"RecordType": "SubscriptionChange", "Recipient": EMAIL}
		for extra in (
			{},
			{"SuppressSending": None},
			{"SuppressSending": "false"},
			{"SuppressSending": True, "Recipient": 5},
		):
			bodies.append(json.dumps({**change, **extra}))
		for body in bodies:
			with self.subTest(body=body[:80]):
				response = self.client.post(
					"/webhooks/", data=body, content_type="application/json", HTTP_AUTHORIZATION=auth
				)
				self.assertEqual(response.status_code, 200)
		self.assertState(True, True, True)

	def test_wrong_types_and_long_values_do_not_lose_the_suppression(self):
		event = self.suppress(
			self.a, "HardBounce", MessageID="x" * 200, Origin=7, ChangedAt="2026-13-45T99:00:00Z"
		)
		self.assertEqual(event.action_taken, "suppressed")
		self.assertState(False, False, False)

	def test_a_failure_inside_is_logged_and_answered_200(self):
		with mock.patch(
			"subscriptions.utils.postmark_webhook.event_site_ids", side_effect=RuntimeError("boom")
		), self.assertLogs("subscriptions.utils.postmark_webhook", "ERROR"):
			self.suppress(self.a)
		self.assertState(True, True, True)


class DeletedTenantTests(Base):
	def test_events_outlive_their_tenant_without_colliding(self):
		lone = [Organization.objects.create(name=n, slug=n) for n in ("one", "two")]
		sites = [Site.objects.create(domain=f"gone{n}.test", name=f"gone{n}") for n in (1, 2)]
		when = timezone.now()
		fields = {"email": EMAIL, "record_type": "SubscriptionChange", "changed_at": when}
		SuppressionEvent.objects.create(**fields)
		for organization in lone:
			SuppressionEvent.objects.create(source_organization=organization, **fields)
		for site in sites:
			SuppressionEvent.objects.create(source_site=site, **fields)

		Site.objects.filter(pk__in=[s.pk for s in sites]).delete()
		for organization in lone:
			organization.delete()

		self.assertEqual(SuppressionEvent.objects.count(), 5)
		self.assertEqual(SuppressionEvent.objects.filter(source_removed=True).count(), 4)


class AssignSourceCommandTests(Base):
	def event(self, server_id=23, minutes=0, **fields):
		return SuppressionEvent.objects.create(
			email=EMAIL,
			record_type=fields.pop("record_type", "SubscriptionChange"),
			changed_at=self.clock + timedelta(minutes=minutes),
			raw_payload={"ServerID": server_id} if server_id else None,
			**fields,
		)

	def run_command(self, *args):
		out = StringIO()
		call_command("assign_suppression_source", *args, stdout=out)
		self.assertNotIn(EMAIL, out.getvalue())
		return out.getvalue()

	def sourced(self):
		return SuppressionEvent.objects.filter(source_organization=self.a.organization).count()

	def test_dry_run_saves_nothing_and_commit_saves(self):
		old = self.event()
		admin = self.event(record_type="AdminManual", server_id=None)
		already = self.event(minutes=1, source_site=self.b.site)
		org = ("--organization", str(self.a.organization.pk))
		self.assertIn("1 event(s) would be attached", self.run_command(*org))
		self.assertEqual(self.sourced(), 0)
		self.run_command(*org, "--commit")
		for event in (old, admin, already):
			event.refresh_from_db()
		self.assertEqual(old.source_organization, self.a.organization)
		self.assertIsNone(admin.source_organization)
		self.assertIsNone(already.source_organization)

	def test_several_servers_need_a_choice(self):
		self.event(23)
		self.event(24, minutes=1)
		site = ("--site", str(self.a.site.pk), "--commit")
		with self.assertRaisesMessage(CommandError, "--server-id"):
			self.run_command(*site)
		self.run_command(*site, "--server-id", "24")
		self.assertEqual(
			list(SuppressionEvent.objects.filter(source_site=self.a.site).values_list("raw_payload__ServerID", flat=True)),
			[24],
		)

	def test_a_collision_is_left_and_counted(self):
		self.event()
		self.event(source_organization=self.a.organization)
		self.event(minutes=1)
		output = self.run_command("--organization", str(self.a.organization.pk), "--commit")
		self.assertIn("already has the same event: 1", output)
		self.assertEqual(self.sourced(), 2)

	def test_exactly_one_known_tenant(self):
		for args in ([], ["--site", "1", "--organization", "1"], ["--site", "999999"]):
			with self.subTest(args=args), self.assertRaises(CommandError):
				self.run_command(*args)
