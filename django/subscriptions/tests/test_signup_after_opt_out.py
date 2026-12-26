"""
Signing up through the public form after all emails were switched off.

The form cannot tell the person from someone typing their address, so only a
link sent to that address may undo an opt-out from everything.
"""

import importlib
import re
import threading
import time
from datetime import timedelta
from unittest import mock

import requests
from django.apps import apps
from django.contrib import admin
from django.contrib.auth.models import User
from django.core import signing
from django.db import connection
from django.test import RequestFactory, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from subscriptions.models import (
	EmailMessage,
	ListSubscription,
	Subscribers,
	SubscriberSiteProfile,
	SuppressionEvent,
)
from subscriptions.tests.test_postmark_tenancy import Tenant
from subscriptions.tests.test_suppression_per_tenant import EMAIL, Base
from subscriptions.utils.signup import request_confirmation
from subscriptions.utils.suppression import OPTED_OUT, deactivate_subscribers

POST = "subscriptions.management.commands.utils.send_email.requests.post"


class SignUpBase(Base):
	def setUp(self):
		super().setUp()
		patcher = mock.patch(POST)
		self.postmark = patcher.start()
		self.addCleanup(patcher.stop)
		self.postmark.return_value.status_code = 200
		self.postmark.return_value.json.return_value = {"ErrorCode": 0, "MessageID": "m-1"}

	def sign_up(self, *lists, email=EMAIL, **fields):
		response = self.client.post(
			"/subscriptions/new/",
			{
				"first_name": "Stranger",
				"last_name": "Q",
				"email": email,
				"list": [lst.pk for lst in lists],
				**fields,
			},
		)
		# The same page whatever happened.
		self.assertTrue(response.url.endswith("/thank-you/"), response.url)

	def opt_out_of_everything(self):
		self.client.post(reverse("unsubscribe_all", args=[self.person.unsubscribe_token]))
		self.assertState(False, False, active=False)

	def emails(self):
		return [call.kwargs["json"] for call in self.postmark.call_args_list]

	def link(self):
		email = self.emails()[-1]
		url = re.search(r"https://\S+", email["TextBody"]).group()
		self.assertIn(url, email["HtmlBody"])
		return url

	def path(self):
		return "/" + self.link().split("/", 3)[3]

	def in_admin(self, active):
		"""Save the subscriber's page with the "active" box as given."""
		request = RequestFactory().post("/")
		request.user = User.objects.get_or_create(username="root", is_superuser=True)[0]
		self.person.refresh_from_db()
		self.person.active = active
		admin.site._registry[Subscribers].save_model(
			request, self.person, None, change=True
		)

	def assertStaysOff(self, a=False, b=False):
		self.sign_up(self.a_list, self.b_list)
		self.assertState(a, b, active=False)
		self.assertEqual(self.emails(), [])


class SelfOptOutTests(SignUpBase):
	def setUp(self):
		super().setUp()
		self.opt_out_of_everything()

	def test_nothing_changes_until_confirmed(self):
		self.sign_up(self.a_list, profile="patient")
		self.assertState(False, False, active=False)
		self.assertEqual(self.person.first_name, "P")
		self.assertFalse(SubscriberSiteProfile.objects.exists())
		(email,) = self.emails()
		self.assertEqual((email["To"], email["Tag"]), (EMAIL, "signup_confirmation"))
		self.assertEqual(email["From"], "alpha <gregory@alpha.test>")
		self.assertIn("A list", email["TextBody"])
		# Nothing a stranger typed goes out to the address.
		self.assertNotIn("Stranger", email["TextBody"] + email["HtmlBody"])

	def test_opening_the_link_only_asks(self):
		self.sign_up(self.a_list)
		response = self.client.get(self.path())
		self.assertContains(response, "A list")
		self.assertContains(response, "<button")
		self.assertState(False, False, active=False)

	def test_confirming_restores_only_the_chosen_list(self):
		self.sign_up(self.a_list, profile="patient")
		response = self.client.post(self.path(), HTTP_X_REAL_IP="203.0.113.9")
		self.assertContains(response, "You are subscribed")
		self.assertState(True, False, active=True)
		self.assertEqual(self.a_sub.consent_ip, "203.0.113.9")
		self.assertIsNone(self.a_sub.unsubscribed_at)
		self.assertEqual(SubscriberSiteProfile.objects.get().profile, "patient")

	def test_other_lists_still_marked_on_are_turned_off(self):
		"""The form used to turn lists on while leaving the person off."""
		ListSubscription.objects.filter(pk=self.b_sub.pk).update(is_active=True)
		self.sign_up(self.a_list)
		self.client.post(self.path())
		self.assertState(True, False, active=True)

	def test_the_link_uses_the_api_domain(self):
		self.a.custom.api_domain = "api.alpha.test"
		self.a.custom.save()
		self.sign_up(self.a_list)
		self.assertTrue(
			self.link().startswith("https://api.alpha.test/subscriptions/confirm/")
		)

	def test_one_email_every_seven_days(self):
		self.sign_up(self.a_list)
		self.person.history.update(history_date=timezone.now() - timedelta(days=30))
		for days, sent in ((6, 1), (8, 2)):
			EmailMessage.objects.update(sent_at=timezone.now() - timedelta(days=days))
			self.sign_up(self.b_list)
			self.assertEqual(len(self.emails()), sent)

	def test_a_failed_send_can_be_tried_again_at_once(self):
		self.postmark.side_effect = requests.ConnectionError
		self.sign_up(self.a_list)
		self.postmark.side_effect = None
		accepted = self.postmark.return_value
		refused = mock.Mock(status_code=500)
		refused.json.return_value = {"ErrorCode": 100, "Message": "Maintenance"}
		self.postmark.return_value = refused
		self.sign_up(self.a_list)
		self.assertState(False, False, active=False)
		self.postmark.return_value = accepted
		self.sign_up(self.a_list)
		self.assertEqual(len(self.emails()), 3)
		self.sign_up(self.a_list)
		self.assertEqual(len(self.emails()), 3)

	def test_no_postmark_token(self):
		self.a.credentials.postmark_api_token = ""
		self.a.credentials.save()
		self.assertStaysOffWithoutEmail()

	def assertStaysOffWithoutEmail(self):
		with self.assertLogs("subscriptions.utils.signup", "ERROR") as logs:
			self.sign_up(self.a_list)
		self.assertNotIn(EMAIL, "".join(logs.output))
		self.assertState(False, False, active=False)
		self.assertEqual(self.emails(), [])

	def test_old_and_altered_links(self):
		self.sign_up(self.a_list)
		path = self.path()
		with mock.patch.object(
			signing.time, "time", return_value=signing.time.time() + 8 * 86400
		):
			self.assertContains(self.client.post(path), "no longer works", status_code=400)
		altered = path.replace("/confirm/", "/confirm/x")
		self.assertContains(self.client.post(altered), "no longer works", status_code=400)
		self.assertState(False, False, active=False)

	def test_a_link_does_not_overrule_what_happened_since(self):
		self.sign_up(self.a_list)
		path = self.path()
		self.suppress(self.b, "HardBounce")
		self.assertContains(self.client.get(path), "could not", status_code=400)
		self.assertContains(self.client.post(path), "could not", status_code=400)
		self.assertState(False, False, active=False)

	def test_a_complaint_since_the_link_was_sent(self):
		self.sign_up(self.a_list, self.b_list)
		path = self.path()
		self.suppress(self.a, "SpamComplaint")
		self.client.post(path)
		self.assertState(False, True, active=True)

	def test_using_the_link_twice(self):
		self.sign_up(self.a_list)
		path = self.path()
		self.client.post(path)
		self.assertContains(self.client.post(path), "You are subscribed")
		self.assertState(True, False, active=True)

	def test_the_link_stops_working_after_opting_out_again(self):
		self.sign_up(self.a_list)
		path = self.path()
		self.client.post(path)
		self.opt_out_of_everything()
		self.assertContains(self.client.get(path), "no longer works", status_code=400)
		self.assertContains(self.client.post(path), "no longer works", status_code=400)
		self.assertState(False, False, active=False)

	def test_opting_out_again_before_using_the_link(self):
		self.sign_up(self.a_list)
		self.opt_out_of_everything()
		self.assertContains(
			self.client.post(self.path()), "no longer works", status_code=400
		)
		self.assertState(False, False, active=False)

	def assertANewLinkIsSent(self, old):
		self.sign_up(self.b_list)
		self.assertEqual(len(self.emails()), 2)
		new = self.path()
		self.sign_up(self.b_list)
		self.assertEqual(len(self.emails()), 2)
		self.assertContains(self.client.post(old), "no longer works", status_code=400)
		self.assertState(False, False, active=False)
		self.client.post(new)
		self.assertState(False, True, active=True)

	def test_signing_up_the_same_day_after_opting_out_again(self):
		self.sign_up(self.a_list)
		path = self.path()
		self.client.post(path)
		self.opt_out_of_everything()
		self.assertANewLinkIsSent(old=path)

	def test_the_same_when_the_first_link_was_not_used(self):
		self.sign_up(self.a_list)
		path = self.path()
		self.opt_out_of_everything()
		self.assertANewLinkIsSent(old=path)

	def test_nothing_else_restarts_the_limit(self):
		self.sign_up(self.a_list)
		token = self.person.unsubscribe_token
		for name, pk in (
			("unsubscribe_list", self.a_list.pk),
			("unsubscribe_site", self.a.site.pk),
		):
			self.client.post(reverse(name, args=[token, pk]))
		self.suppress(self.a, "ManualSuppression")
		self.lift(self.a)
		self.in_admin(active=True)
		self.in_admin(active=False)
		# Resolved, so that only the limit can stop the email.
		SuppressionEvent.objects.update(resolved_at=timezone.now())
		self.person.history.update(history_user=None)
		self.sign_up(self.a_list)
		self.assertEqual(len(self.emails()), 1)

	def test_an_address_typed_in_capitals(self):
		self.sign_up(self.a_list, email=EMAIL.upper())
		self.assertEqual(len(self.emails()), 1)


class SwitchedOffByOthersTests(SignUpBase):
	def test_hard_bounce(self):
		self.suppress(self.a, "HardBounce")
		self.assertStaysOff()

	def test_opted_out_then_hard_bounced(self):
		self.opt_out_of_everything()
		self.suppress(self.a, "HardBounce")
		self.assertStaysOff()

	def test_disabled_by_an_admin(self):
		deactivate_subscribers([self.person.pk])
		self.assertStaysOff()

	def test_disabled_by_an_admin_after_opting_out(self):
		self.opt_out_of_everything()
		deactivate_subscribers([self.person.pk])
		self.assertStaysOff()

	def test_unticked_by_an_admin(self):
		self.in_admin(active=False)
		event = SuppressionEvent.objects.get()
		self.assertEqual(event.record_type, SuppressionEvent.RECORD_TYPE_ADMIN_MANUAL)
		self.assertTrue(event.applies_globally)
		# Unticking the box leaves the lists as they were.
		self.assertStaysOff(a=True, b=True)
		self.in_admin(active=True)
		event.refresh_from_db()
		self.assertIsNotNone(event.resolved_at)

	def history(self, active, user=None, reason=None):
		"""A past change, from before switch-offs were recorded as events."""
		Subscribers.objects.filter(pk=self.person.pk).update(active=active)
		self.person.refresh_from_db()
		self.person.history.create(
			**{
				f.attname: getattr(self.person, f.attname)
				for f in Subscribers._meta.concrete_fields
			},
			history_date=timezone.now(),
			history_type="~",
			history_user=user,
			history_change_reason=reason,
		)

	def test_unticked_by_an_admin_before_that_was_recorded(self):
		ListSubscription.objects.update(is_active=False)
		self.history(False, user=User.objects.create_user("editor"))
		# The form used to save the subscriber, leaving a row like this one.
		self.history(False)
		self.assertStaysOff()

	def test_opted_out_before_the_reason_was_recorded(self):
		self.history(False)
		self.sign_up(self.a_list)
		self.assertEqual(len(self.emails()), 1)

	def test_switched_off_with_no_history_at_all(self):
		ListSubscription.objects.update(is_active=False)
		Subscribers.objects.update(active=False)
		self.person.history.all().delete()
		self.sign_up(self.a_list)
		path = self.path()
		for _ in range(2):
			self.assertContains(self.client.post(path), "You are subscribed")
		self.assertState(True, False, active=True)
		self.opt_out_of_everything()
		self.assertContains(self.client.post(path), "no longer works", status_code=400)
		self.assertState(False, False, active=False)

	def test_opted_out_while_signed_in_to_the_admin(self):
		self.client.force_login(User.objects.create_user("editor"))
		self.opt_out_of_everything()
		self.assertEqual(self.person.history.first().history_change_reason, OPTED_OUT)
		self.sign_up(self.a_list)
		self.assertEqual(len(self.emails()), 1)


class SpamComplaintTests(SignUpBase):
	def test_the_form_does_not_undo_it(self):
		self.suppress(self.a, "SpamComplaint")
		self.sign_up(self.a_list, self.b_list)
		self.assertState(False, True, active=True)
		self.assertEqual(self.emails(), [])

	def test_after_opting_out_only_other_lists_can_return(self):
		self.suppress(self.a, "SpamComplaint")
		self.opt_out_of_everything()
		self.sign_up(self.a_list)
		self.assertEqual(self.emails(), [])
		self.sign_up(self.a_list, self.b_list)
		self.assertNotIn("A list", self.emails()[0]["TextBody"])
		self.client.post(self.path())
		self.assertState(False, True, active=True)

	def test_from_before_events_had_a_source(self):
		SuppressionEvent.objects.create(
			subscriber=self.person,
			email=EMAIL,
			suppression_reason="SpamComplaint",
			changed_at=timezone.now(),
			applies_globally=True,
		)
		self.opt_out_of_everything()
		self.assertStaysOff()

	def test_someone_who_was_not_a_subscriber(self):
		self.person.delete()
		self.suppress(self.a, "SpamComplaint")
		self.sign_up(self.a_list)
		self.assertFalse(Subscribers.objects.exists())


class UnchangedTests(SignUpBase):
	def test_new_person(self):
		self.sign_up(self.a_list, email="new@example.com")
		subscriber = Subscribers.objects.get(email="new@example.com")
		self.assertTrue(subscriber.active)
		self.assertTrue(subscriber.list_subscriptions.get().is_active)
		self.assertEqual(self.emails(), [])

	def test_returning_to_one_list(self):
		self.client.post(
			reverse("unsubscribe_list", args=[self.person.unsubscribe_token, self.a_list.pk])
		)
		self.sign_up(self.a_list)
		self.assertState(True, True, active=True)
		self.assertEqual(self.emails(), [])


class AddressesWithCapitalsTests(SignUpBase):
	def setUp(self):
		super().setUp()
		Subscribers.objects.filter(pk=self.person.pk).update(email="Person@Example.com")
		migration = importlib.import_module(
			"subscriptions.migrations.0048_lowercase_subscriber_emails"
		)
		with connection.schema_editor() as editor:
			migration.lowercase_emails(apps, editor)

	def test_signing_up(self):
		self.sign_up(self.a_list)
		self.assertState(True, True, active=True)
		self.assertEqual(self.person.email, EMAIL)

	def test_signing_up_after_opting_out(self):
		self.opt_out_of_everything()
		self.sign_up(self.a_list)
		self.assertEqual(self.emails()[0]["To"], EMAIL)

	def test_the_postmark_webhook_finds_them(self):
		self.suppress(self.a, "HardBounce")
		self.assertState(False, False, active=False)


class SimultaneousSignupsTests(TransactionTestCase):
	def test_only_one_email_is_sent(self):
		tenant = Tenant("alpha", org_token="token-a")
		lst = tenant.list()
		person = Subscribers.objects.create(first_name="P", email=EMAIL, active=False)
		start = threading.Barrier(3)
		errors = []

		def slow_send(*args, **kwargs):
			time.sleep(0.3)
			response = mock.Mock(status_code=200)
			response.json.return_value = {"ErrorCode": 0, "MessageID": "m-1"}
			return response

		def sign_up():
			try:
				start.wait(timeout=10)
				request_confirmation(person.pk, [lst], source_site=tenant.site)
			except Exception as error:
				errors.append(error)
			finally:
				connection.close()

		with mock.patch(POST, side_effect=slow_send) as postmark:
			threads = [threading.Thread(target=sign_up) for _ in range(3)]
			for thread in threads:
				thread.start()
			for thread in threads:
				thread.join()
		self.assertEqual(errors, [])
		self.assertEqual(postmark.call_count, 1)
