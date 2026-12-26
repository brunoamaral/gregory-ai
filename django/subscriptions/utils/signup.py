"""
Signing up through the public form.

The form cannot tell the person from someone typing their address. So it never
undoes an opt-out from everything by itself: it emails a link, and only the
person who can read that mailbox can use it. See docs/subscriptions.md.
"""

import logging
from datetime import timedelta

import requests
from django.contrib.sites.models import Site
from django.core import signing
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from sitesettings.models import CustomSetting

from subscriptions.management.commands.utils.get_credentials import (
	build_unsubscribe_base_url,
	get_postmark_credentials,
)
from subscriptions.management.commands.utils.send_email import (
	record_sent_message,
	send_email,
)
from subscriptions.models import (
	EmailMessage,
	Lists,
	ListSubscription,
	Subscribers,
	SubscriberSiteProfile,
)
from subscriptions.utils.postmark import classify_postmark_response
from subscriptions.utils.suppression import (
	complaint_covers,
	last_opt_out,
	lock_subscribers,
	opted_out_by_choice,
)

logger = logging.getLogger(__name__)

CONFIRMATION_TAG = "signup_confirmation"
# How long a link works, and the least time between two emails to an address.
LINK_MAX_AGE = timedelta(days=7)
_SALT = "subscriptions.signup_confirmation"


def join_lists(subscriber, lists, *, client_ip, source_site, profile=""):
	"""Subscribe someone to `lists`, recording their consent."""
	for lst in lists:
		ls, created = ListSubscription.objects.get_or_create(
			subscriber=subscriber,
			list=lst,
			defaults={
				"consent_ip": client_ip,
				"consent_source_site": source_site,
				"consent_method": "web_form",
				"is_active": True,
			},
		)
		if not created and not ls.is_active:
			# Re-subscribing: reactivate and refresh consent
			ls.is_active = True
			ls.unsubscribed_at = None
			ls.consent_ip = client_ip
			ls.consent_source_site = source_site
			ls.consent_method = "web_form"
			ls.save(
				update_fields=[
					"is_active",
					"unsubscribed_at",
					"consent_ip",
					"consent_source_site",
					"consent_method",
				]
			)

	if profile and source_site:
		SubscriberSiteProfile.objects.update_or_create(
			subscriber=subscriber,
			site=source_site,
			defaults={"profile": profile},
		)


def lists_open_to(email, lists):
	"""`lists` without those the person has reported as spam."""
	covered = complaint_covers(email)
	return [lst for lst in lists if not covered(lst.site_id)]


def request_confirmation(subscriber_id, lists, *, source_site, profile=""):
	"""
	Email a confirmation link to someone who opted out of everything, unless
	they were sent one that still works. Does nothing if an admin or a hard
	bounce switched them off.
	"""
	with transaction.atomic():
		# Held while sending, so that two requests at once send one email.
		subscriber = lock_subscribers([subscriber_id]).get(subscriber_id)
		if subscriber is None or subscriber.active:
			return
		if not opted_out_by_choice(subscriber):
			logger.info("Signup ignored: subscriber %s stays off.", subscriber_id)
			return
		since = timezone.now() - LINK_MAX_AGE
		opt_out = last_opt_out(subscriber)
		if opt_out:
			# Links from before it no longer work.
			since = max(since, opt_out.history_date)
		if EmailMessage.objects.filter(
			recipient=subscriber.email,
			tag=CONFIRMATION_TAG,
			accepted=True,
			sent_at__gt=since,
		).exists():
			return
		_send_confirmation(subscriber, lists, source_site, profile, opt_out)


def _send_confirmation(subscriber, lists, source_site, profile, opt_out):
	site = lists[0].site
	settings = CustomSetting.objects.filter(site=site).order_by("pk").first()
	credentials = get_postmark_credentials(site)
	if credentials is None:
		logger.error(
			"No signup confirmation sent to subscriber %s: %s has no Postmark token.",
			subscriber.pk,
			site.domain,
		)
		return

	token = signing.dumps(
		{
			"subscriber": subscriber.pk,
			"lists": [lst.pk for lst in lists],
			"site": source_site.pk if source_site else None,
			"profile": profile,
			"opt_out": opt_out.history_id if opt_out else 0,
		},
		salt=_SALT,
	)
	site_name = (settings.title if settings else "") or site.name
	context = {
		# Nothing typed into the form: whoever filled it in may be a stranger.
		"site_name": site_name,
		"list_names": [lst.list_name for lst in lists],
		"confirm_url": build_unsubscribe_base_url(site, settings)
		+ reverse("confirm_signup", args=[token]),
		"days": LINK_MAX_AGE.days,
	}
	subject = f"Confirm your subscription to {site_name}"
	response = None
	try:
		response = send_email(
			to=subscriber.email,
			subject=subject,
			html=render_to_string("emails/signup_confirmation.html", context),
			text=render_to_string("emails/signup_confirmation.txt", context),
			site=site,
			sender_name=(settings.sender_name if settings else "") or site_name,
			sender_prefix=settings.sender_email_prefix if settings else None,
			api_token=credentials.token,
			api_url=credentials.url,
			tag=CONFIRMATION_TAG,
		)
	except requests.RequestException:
		logger.exception(
			"Could not send a signup confirmation to subscriber %s.", subscriber.pk
		)
	else:
		delivered, _, detail = classify_postmark_response(response)
		if not delivered:
			logger.error(
				"Postmark refused a signup confirmation to subscriber %s: %s",
				subscriber.pk,
				detail,
			)
	record_sent_message(
		response,
		recipient=subscriber.email,
		subject=subject,
		tag=CONFIRMATION_TAG,
		site=site,
		subscriber=subscriber,
	)


class Signup:
	"""What a confirmation link asks for."""

	def __init__(self, payload):
		self.subscriber = Subscribers.objects.filter(pk=payload["subscriber"]).first()
		self.lists = []
		if self.subscriber:
			self.lists = lists_open_to(
				self.subscriber.email,
				Lists.objects.filter(pk__in=payload["lists"]).order_by("list_name"),
			)
		self.source_site = Site.objects.filter(pk=payload["site"]).first()
		self.profile = payload["profile"]
		self.opt_out = payload["opt_out"]

	@classmethod
	def from_token(cls, token):
		"""The signup a link stands for, or None if it is invalid or too old."""
		try:
			return cls(signing.loads(token, salt=_SALT, max_age=LINK_MAX_AGE))
		except signing.BadSignature:
			return None

	@property
	def superseded(self):
		"""They have opted out of everything again since the link was sent."""
		opt_out = last_opt_out(self.subscriber) if self.subscriber else None
		return opt_out is not None and opt_out.history_id > self.opt_out

	@property
	def allowed(self):
		return bool(
			self.subscriber
			and self.lists
			and not self.superseded
			and (self.subscriber.active or opted_out_by_choice(self.subscriber))
		)

	def confirm(self, client_ip):
		"""Turn the person's email back on, for these lists only. Returns whether
		it was allowed."""
		if self.subscriber is None:
			return False
		with transaction.atomic():
			self.subscriber = lock_subscribers([self.subscriber.pk]).get(
				self.subscriber.pk
			)
			if not self.allowed:
				return False
			if not self.subscriber.active:
				# Lists can still be marked on from before the opt-out.
				ListSubscription.objects.filter(
					subscriber=self.subscriber, is_active=True
				).exclude(list__in=self.lists).update(
					is_active=False, unsubscribed_at=timezone.now()
				)
				self.subscriber.active = True
				self.subscriber.save(update_fields=["active"])
			join_lists(
				self.subscriber,
				self.lists,
				client_ip=client_ip,
				source_site=self.source_site,
				profile=self.profile,
			)
		return True
