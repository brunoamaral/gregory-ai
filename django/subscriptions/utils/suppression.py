"""
Turning email off for a subscriber, and back on.

Every suppression — the admin "Disable all emails" action, a Postmark
Subscription Change webhook (see subscriptions.utils.postmark_webhook) and a
406 on send — goes through `deactivate_subscribers`, which writes a
`SuppressionEvent` recording exactly which `ListSubscription` rows it turned
off. That record is what makes `lift_suppressions` possible: it restores what a
suppression changed, not a guess at what the subscriber "probably" still wants.

A suppression is either global (hard bounces and admin actions) or limited to
the sites that use the Postmark account it came from, its *source*.

Anything that reads and then changes a subscriber's events locks the
subscriber's row first, so concurrent requests take turns.
"""

import logging
from typing import NamedTuple

from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from gregory.models import OrganizationSite
from sitesettings.models import CustomSetting
from subscriptions.management.commands.utils.get_credentials import (
	resolve_postmark_credentials,
)
from subscriptions.models import (
	EmailMessage,
	ListSubscription,
	Subscribers,
	SuppressionEvent,
)

logger = logging.getLogger(__name__)

# Change reasons in a subscriber's history when they used the link themselves:
# while their email was on, and while it was already off.
OPTED_OUT = "Opted out of everything"
OPTED_OUT_AGAIN = "Opted out of everything while already off"


class Source(NamedTuple):
	"""The Postmark account a suppression came from: a site's or an organisation's."""

	site_id: int | None = None
	organization_id: int | None = None

	def fields(self):
		return {
			"source_site_id": self.site_id,
			"source_organization_id": self.organization_id,
		}


NO_SOURCE = Source()


def source_of(record):
	"""The Source of a CustomSetting or OrganizationCredentials record."""
	if isinstance(record, CustomSetting):
		return Source(site_id=record.site_id)
	return Source(organization_id=record.organization_id)


def _has_own_token(site_id):
	custom_settings = CustomSetting.objects.filter(site_id=site_id).order_by("pk").first()
	return resolve_postmark_credentials(custom_settings, None) is not None


def source_site_ids(source):
	"""The sites that send through this source's Postmark account."""
	if source.site_id:
		return {source.site_id}
	if not source.organization_id:
		return set()
	sites = OrganizationSite.objects.filter(
		organization_id=source.organization_id
	).values_list("site_id", flat=True)
	return {site_id for site_id in sites if not _has_own_token(site_id)}


def event_site_ids(source, message_id=""):
	"""
	The sites an event is about: the source's, plus that of the message it names
	when it belongs to the same organisation (a site that has since moved to its
	own Postmark account).
	"""
	sites = source_site_ids(source)
	# Postmark sends an all-zero id when there is no message.
	if source == NO_SOURCE or not (message_id or "").strip("0-"):
		return sites
	organization_id = source.organization_id or (
		OrganizationSite.objects.filter(site_id=source.site_id)
		.values_list("organization_id", flat=True)
		.first()
	)
	if organization_id is None:
		return sites
	message_sites = EmailMessage.objects.filter(
		message_id=message_id, site__isnull=False
	).values_list("site_id", flat=True)
	return sites | set(
		OrganizationSite.objects.filter(
			organization_id=organization_id, site_id__in=list(message_sites)
		).values_list("site_id", flat=True)
	)


def open_events():
	return SuppressionEvent.objects.filter(
		action_taken=SuppressionEvent.ACTION_SUPPRESSED, resolved_at__isnull=True
	)


def lock_subscribers(subscriber_ids):
	"""Lock these rows until the transaction ends. Returns {pk: Subscribers}."""
	rows = (
		Subscribers.objects.select_for_update()
		.filter(pk__in=list(subscriber_ids))
		.order_by("pk")
	)
	return {subscriber.pk: subscriber for subscriber in rows}


def deactivate_subscribers(
	subscriber_ids,
	*,
	reason="",
	record_type=SuppressionEvent.RECORD_TYPE_ADMIN_MANUAL,
	suppression_reason="",
	origin="",
	message_id="",
	message_stream="",
	changed_at=None,
	raw_payload=None,
	source=NO_SOURCE,
	applies_globally=True,
	site_ids=(),
):
	"""
	Turn email off and write one SuppressionEvent per subscriber recording the
	exact ListSubscription IDs it deactivated, stamping unsubscribed_at where it
	is not already set.

	With `applies_globally`, every list is turned off and so is
	Subscribers.active. Without it, only the lists on `site_ids`.

	Returns (subscribers_updated, subscriptions_updated, events) — events is a
	list of the SuppressionEvent rows created, one per subscriber found.
	"""
	subscriber_ids = list(subscriber_ids)
	now = timezone.now()
	event_time = changed_at or now

	with transaction.atomic():
		subscribers_by_id = lock_subscribers(subscriber_ids)

		subscribers_updated = 0
		# Whose Subscribers.active a lift of this suppression may turn back on.
		switched_off = set()
		if applies_globally:
			switched_off = {pk for pk, s in subscribers_by_id.items() if s.active}
			switched_off |= set(
				open_events()
				.filter(subscriber_id__in=subscriber_ids, switched_off_subscriber=True)
				.values_list("subscriber_id", flat=True)
			)
			subscribers_updated = Subscribers.objects.filter(
				pk__in=subscriber_ids
			).update(active=False)

		# Preserve any existing unsubscribed_at; only stamp the rows that lack one.
		stale_subs = ListSubscription.objects.filter(
			subscriber_id__in=subscriber_ids, is_active=True
		)
		if not applies_globally:
			stale_subs = stale_subs.filter(list__site_id__in=list(site_ids))
		affected_by_subscriber = {}
		for subscriber_id, list_subscription_id in stale_subs.values_list(
			"subscriber_id", "pk"
		):
			affected_by_subscriber.setdefault(subscriber_id, []).append(
				list_subscription_id
			)

		stale_subs.filter(unsubscribed_at__isnull=True).update(unsubscribed_at=now)
		subscriptions_updated = stale_subs.update(is_active=False)

		events = [
			SuppressionEvent.objects.create(
				subscriber=subscriber,
				email=subscriber.email,
				record_type=record_type,
				suppress_sending=True,
				suppression_reason=suppression_reason,
				origin=origin,
				message_stream=message_stream,
				message_id=message_id,
				changed_at=event_time,
				raw_payload=raw_payload,
				deactivated_list_subscription_ids=affected_by_subscriber.get(
					subscriber_id, []
				),
				action_taken=SuppressionEvent.ACTION_SUPPRESSED,
				applies_globally=applies_globally,
				switched_off_subscriber=subscriber_id in switched_off,
				**source.fields(),
			)
			for subscriber_id, subscriber in subscribers_by_id.items()
		]

	if reason:
		logger.warning(
			"Suppressed %d subscriber(s) / %d subscription(s) (reason: %s)",
			len(events),
			subscriptions_updated,
			reason,
		)

	return subscribers_updated, subscriptions_updated, events


def suppress_after_406(subscriber_id, credentials, detail):
	"""
	Postmark refused to send to this address. The refusal does not say why, so
	only the lists on sites using the same credentials are turned off.
	"""
	source = source_of(credentials.source)
	deactivate_subscribers(
		[subscriber_id],
		reason=detail,
		record_type=SuppressionEvent.RECORD_TYPE_REACTIVE_SEND_FAILURE,
		source=source,
		applies_globally=False,
		site_ids=source_site_ids(source),
	)


def _holder_rank(event):
	"""Which covering event to hand a held-back subscription to: one that can be
	lifted, if there is one."""
	if event.record_type == SuppressionEvent.RECORD_TYPE_ADMIN_MANUAL:
		return 2
	liftable = (
		event.record_type == SuppressionEvent.RECORD_TYPE_SUBSCRIPTION_CHANGE
		and event.suppression_reason != "SpamComplaint"
	)
	return 0 if liftable else 1


def lift_suppressions(subscriber, events):
	"""
	Resolve `events`, the open events of one source, and restore the
	subscriptions they turned off — except those another open event still
	covers, which move to that event and return when it is lifted.

	The caller holds the lock on `subscriber`.
	"""
	others = sorted(
		open_events()
		.filter(subscriber=subscriber)
		.exclude(pk__in=[event.pk for event in events]),
		key=_holder_rank,
	)
	# None stands for every site.
	coverage = [
		(
			other,
			None
			if other.applies_globally
			else event_site_ids(
				Source(other.source_site_id, other.source_organization_id),
				other.message_id,
			),
		)
		for other in others
	]

	turned_off = {
		pk
		for event in events
		for pk in event.deactivated_list_subscription_ids or []
	}
	restore, held = [], {}
	for pk, site_id in ListSubscription.objects.filter(
		pk__in=turned_off, subscriber=subscriber
	).values_list("pk", "list__site_id"):
		holder = next(
			(other for other, sites in coverage if sites is None or site_id in sites),
			None,
		)
		if holder is None:
			restore.append(pk)
		else:
			held.setdefault(holder, []).append(pk)

	for holder, pks in held.items():
		holder.deactivated_list_subscription_ids = sorted(
			{*(holder.deactivated_list_subscription_ids or []), *pks}
		)
		holder.save(update_fields=["deactivated_list_subscription_ids"])

	ListSubscription.objects.filter(pk__in=restore).update(
		is_active=True, unsubscribed_at=None
	)

	now = timezone.now()
	moved = {pk for pks in held.values() for pk in pks}
	for event in events:
		event.resolved_at = now
		event.deactivated_list_subscription_ids = [
			pk
			for pk in event.deactivated_list_subscription_ids or []
			if pk not in moved
		]
		event.save(update_fields=["resolved_at", "deactivated_list_subscription_ids"])

	if any(event.switched_off_subscriber for event in events) and not any(
		other.applies_globally for other in others
	):
		Subscribers.objects.filter(pk=subscriber.pk).update(active=True)


def forget_subscriptions(subscriber_id, subscription_ids):
	"""
	The person has decided about these subscriptions since they were suppressed:
	no later lift may restore them. Returns how many were being held.
	"""
	subscription_ids = set(subscription_ids)
	forgotten = set()
	with transaction.atomic():
		lock_subscribers([subscriber_id])
		for event in open_events().filter(subscriber_id=subscriber_id):
			held = event.deactivated_list_subscription_ids or []
			kept = [pk for pk in held if pk not in subscription_ids]
			if len(kept) != len(held):
				forgotten.update(subscription_ids.intersection(held))
				event.deactivated_list_subscription_ids = kept
				event.save(update_fields=["deactivated_list_subscription_ids"])
	return len(forgotten)


def keep_switched_off(subscriber_id):
	"""They have switched all emails off: no later lift may turn them back on."""
	open_events().filter(subscriber_id=subscriber_id).update(
		switched_off_subscriber=False
	)


def record_admin_switch_off(subscriber):
	"""
	An admin unticked "active" on the subscriber's page. Their lists are left as
	they are, and the event stays open until an admin turns them back on.
	"""
	keep_switched_off(subscriber.pk)
	SuppressionEvent.objects.create(
		subscriber=subscriber,
		email=subscriber.email,
		record_type=SuppressionEvent.RECORD_TYPE_ADMIN_MANUAL,
		changed_at=timezone.now(),
		applies_globally=True,
	)


def opted_out_by_choice(subscriber):
	"""
	Whether someone who is switched off did it themselves, as opposed to an
	admin or a suppression that covers every list.
	"""
	if open_events().filter(subscriber=subscriber, applies_globally=True).exists():
		return False
	# An admin's change from before those were recorded as events: find who
	# made the first change of the current inactive spell.
	first = None
	for row in subscriber.history.all():
		if row.active:
			break
		if row.history_change_reason == OPTED_OUT:
			return True
		first = row
	return first is None or first.history_user_id is None


def last_opt_out(subscriber):
	"""
	The history id of the last time they opted out of everything, or 0 if that
	was before the reason was recorded.
	"""
	return (
		subscriber.history.filter(
			history_change_reason__in=[OPTED_OUT, OPTED_OUT_AGAIN]
		).aggregate(last=Max("history_id"))["last"]
		or 0
	)


def complaint_covers(email):
	"""
	A function telling whether a spam complaint from this address covers a site.
	Includes complaints that were only recorded, having arrived late.
	"""
	complaints = SuppressionEvent.objects.filter(
		email__iexact=email,
		suppress_sending=True,
		suppression_reason="SpamComplaint",
		resolved_at__isnull=True,
	)
	everywhere, sites = False, set()
	for event in complaints:
		everywhere = everywhere or event.applies_globally
		sites |= event_site_ids(
			Source(event.source_site_id, event.source_organization_id),
			event.message_id,
		)
	return lambda site_id: everywhere or site_id in sites


def resolve_after_admin_reenable(subscriber_ids):
	"""
	An admin turned these subscribers back on. That overrules admin actions, and
	send refusals that name no source. Subscriptions are not restored.
	"""
	open_events().filter(subscriber_id__in=list(subscriber_ids)).filter(
		Q(record_type=SuppressionEvent.RECORD_TYPE_ADMIN_MANUAL)
		| Q(
			record_type=SuppressionEvent.RECORD_TYPE_REACTIVE_SEND_FAILURE,
			source_site__isnull=True,
			source_organization__isnull=True,
		)
	).update(resolved_at=timezone.now())
