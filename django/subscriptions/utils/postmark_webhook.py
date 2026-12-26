"""
Processing for Postmark's "Subscription Change" webhook event — the
suppression/reactivation signal that subscriptions.views.postmark_webhook
dispatches into. See docs/subscriptions.md for the reactivation policy this
implements and why it exists (the short version: reactivation only works if
suppression first recorded exactly what it changed — see
subscriptions.utils.suppression).

Deliberately NOT implemented here, and why:

- Signature verification: Postmark does not support HMAC webhook signatures,
  despite a TypeScript sample in their docs suggesting otherwise. Basic auth
  (subscriptions.views) is the only supported protection.
- Dedup on Postmark's MessageID alone: Subscription Change events carry an
  all-zero placeholder MessageID when the change has no originating message
  (e.g. a manual suppression in the Postmark UI). The idempotency key here is
  (record_type, email, changed_at, source) instead — see SuppressionEvent.Meta.
- Gating reactivation on the Origin field: undocumented semantics on an
  unsuppress event (see docs/subscriptions.md). Recorded as data only.

Also writes AuthorContactOptOut (docs/author-outreach.md): when a SubscriptionChange suppresses an address that
matches an existing AuthorOutreach recipient, that address is additionally
recorded as opted out of author outreach specifically, permanently — see
_maybe_record_author_contact_opt_out below. This is a side effect entirely
independent of the SuppressionEvent/reactivation logic in this module: it
does not gate on, and does not change, the ordering guard, the idempotency
key, EXPECTED_MESSAGE_STREAM, or the reactivation policy above.

The webhook login says which site or organisation an event came from, its
*source*. A hard bounce turns off every list; anything else only those on the
source's sites. Ordering and lifting only ever look at events of the same
source.
"""

import logging
from datetime import timedelta
from datetime import timezone as dt_timezone

from django.db import IntegrityError, InterfaceError, OperationalError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from subscriptions.models import AuthorOutreach, Subscribers, SuppressionEvent
from subscriptions.utils.author_optout import (
	optout_reason_for_suppression_reason,
	record_author_opt_out,
)
from subscriptions.utils.suppression import (
	deactivate_subscribers,
	event_site_ids,
	lift_suppressions,
	open_events,
	source_of,
)

logger = logging.getLogger(__name__)

# Consent decays. An unsuppress arriving long after the original suppression
# would restore subscriptions nobody has confirmed in a long time. A named
# module constant rather than a Django setting: this is a policy decision,
# not a per-deployment knob, and a settings key invites it being changed
# without the reasoning behind it being revisited.
REACTIVATION_MAX_AGE = timedelta(days=365)

# Reactivation policy (docs/subscriptions.md#suppression-and-reactivation-webhook):
# HardBounce and ManualSuppression auto-restore (subject to the staleness cap
# above); SpamComplaint never does (a recorded objection outranks a later
# unsuppress); anything else is recorded and flagged for review. Postmark sends a
# null reason on an unsuppress, so the original suppression's reason decides.
AUTO_RESTORE_REASONS = frozenset({"HardBounce", "ManualSuppression"})
STICKY_REASONS = frozenset({"SpamComplaint"})

# send_email always sends on this stream (see
# subscriptions/management/commands/utils/send_email.py); there are no
# transactional streams configured yet, so this is a sanity check to record
# and assert, not a routing decision (docs/subscriptions.md).
EXPECTED_MESSAGE_STREAM = "broadcast"


def _parse_changed_at(raw):
	"""Parse Postmark's ChangedAt; fall back to now() if missing/unparseable."""
	if raw:
		try:
			parsed = parse_datetime(raw)
		except (TypeError, ValueError):
			parsed = None
		if parsed is not None:
			if timezone.is_naive(parsed):
				parsed = timezone.make_aware(parsed, dt_timezone.utc)
			return parsed
		logger.warning(
			"postmark_webhook: could not parse ChangedAt %r; using now().", raw
		)
	return timezone.now()


def _text(payload, key):
	"""A string field of the payload, cut to fit its column; "" for anything else."""
	value = payload.get(key)
	if not isinstance(value, str):
		return ""
	column = {
		"SuppressionReason": "suppression_reason",
		"Origin": "origin",
		"MessageStream": "message_stream",
		"MessageID": "message_id",
	}.get(key)
	if column:
		value = value[: SuppressionEvent._meta.get_field(column).max_length]
	return value


def _maybe_record_author_contact_opt_out(recipient, suppression_reason):
	"""
	When a suppressed address matches an existing AuthorOutreach recipient,
	also write an AuthorContactOptOut row — see docs/author-outreach-spec.md
	"Bounce and complaint handling" ("Subscription change (unsubscribe)").

	Deliberately called before, and independent of, the ordering guard and
	MessageStream check below: Postmark is reporting a real suppression on
	its own side either way, and adding an address to a permanent
	do-not-contact list is safe even for an event this function otherwise
	only records without acting on (e.g. an out-of-order or
	unexpected-stream SubscriptionChange).

	Never raises. record_author_opt_out already never raises on its own
	(see its docstring), but this call is additionally wrapped here too —
	belt and suspenders — because a failure in this specific side effect
	must never be able to stop handle_subscription_change from creating
	its SuppressionEvent or turn this webhook call into a non-200 response
	(see subscriptions.views.postmark_webhook). Its result is discarded
	either way.
	"""
	if not AuthorOutreach.objects.filter(email__iexact=recipient).exists():
		return
	try:
		record_author_opt_out(
			recipient,
			optout_reason_for_suppression_reason(suppression_reason),
			note=(
				"Matched an AuthorOutreach recipient via Postmark "
				f"SubscriptionChange (SuppressionReason={suppression_reason or 'none'})."
			),
		)
	except Exception:
		logger.exception(
			"postmark_webhook: failed to record an author opt-out for %s.", recipient
		)


def handle_subscription_change(payload, record):
	"""
	Process one Postmark "Subscription Change" event payload. `record` is the
	CustomSetting or OrganizationCredentials whose login posted it.

	Returns the SuppressionEvent row created for this event, or None when
	nothing was applied: a replay, an event older than the latest one from the
	same source, or a payload that could not be processed.

	Raises only when the database is unavailable or gives up on a lock, so that
	the webhook can ask Postmark to send the event again.
	"""
	try:
		return _handle(payload, record)
	except (OperationalError, InterfaceError):
		raise
	except Exception:
		logger.exception("postmark_webhook: failed to process a SubscriptionChange.")
		return None


def _handle(payload, record):
	recipient = _text(payload, "Recipient").strip().lower()
	if not recipient:
		logger.warning("postmark_webhook: SubscriptionChange without a Recipient; ignoring.")
		return None

	suppress_sending = payload.get("SuppressSending")
	# Anything else must not be read as "lift the suppression".
	if not isinstance(suppress_sending, bool):
		logger.warning(
			"postmark_webhook: SubscriptionChange without a true or false "
			"SuppressSending; ignoring."
		)
		return None

	source = source_of(record)
	fields = {
		"email": recipient,
		"record_type": SuppressionEvent.RECORD_TYPE_SUBSCRIPTION_CHANGE,
		"suppress_sending": suppress_sending,
		"suppression_reason": _text(payload, "SuppressionReason"),
		"origin": _text(payload, "Origin"),
		"message_stream": _text(payload, "MessageStream"),
		"message_id": _text(payload, "MessageID"),
		"changed_at": _parse_changed_at(payload.get("ChangedAt")),
		"raw_payload": payload,
	}

	# AuthorContactOptOut side effect — see _maybe_record_author_contact_opt_out
	# above for why this runs here, unconditionally, before the ordering
	# guard, and never touches anything below.
	if suppress_sending:
		_maybe_record_author_contact_opt_out(recipient, fields["suppression_reason"])

	try:
		with transaction.atomic():
			return _apply(source, fields)
	except IntegrityError:
		return None  # replay


def _record_only(subscriber, source, fields, flag_reason):
	return SuppressionEvent.objects.create(
		subscriber=subscriber,
		action_taken=SuppressionEvent.ACTION_RECORD_ONLY,
		flag_reason=flag_reason,
		**source.fields(),
		**fields,
	)


def _events_from(source, email):
	return SuppressionEvent.objects.filter(
		email=email,
		record_type=SuppressionEvent.RECORD_TYPE_SUBSCRIPTION_CHANGE,
		source_removed=False,
		**source.fields(),
	)


def _apply(source, fields):
	recipient = fields["email"]
	# Locked before any event is read, so two calls for one person take turns.
	subscriber = (
		Subscribers.objects.select_for_update().filter(email=recipient).first()
	)

	# Ordering: events can arrive out of order. Ignore one older than the latest
	# from the same source, so a stale suppress arriving after a newer
	# unsuppress (or vice versa) can't win.
	latest = _events_from(source, recipient).order_by("-changed_at").first()
	if latest is not None and fields["changed_at"] < latest.changed_at:
		logger.info(
			"postmark_webhook: ignoring out-of-order SubscriptionChange for %s "
			"(changed_at %s < latest %s).",
			recipient,
			fields["changed_at"],
			latest.changed_at,
		)
		_record_only(
			subscriber,
			source,
			fields,
			"Out-of-order event: older than the most recent one from this source "
			"for this recipient.",
		)
		return None

	# send_email only ever sends on the "broadcast" stream today; an event on any
	# other stream may reflect something we don't understand yet.
	stream = fields["message_stream"]
	if stream and stream != EXPECTED_MESSAGE_STREAM:
		logger.warning(
			"postmark_webhook: SubscriptionChange for %s on unexpected "
			"MessageStream %r (expected %r); recording only.",
			recipient,
			stream,
			EXPECTED_MESSAGE_STREAM,
		)
		return _record_only(
			subscriber,
			source,
			fields,
			f"MessageStream {stream!r} is not {EXPECTED_MESSAGE_STREAM!r} — "
			"recorded but not acted on.",
		)

	sites = event_site_ids(source, fields["message_id"])
	if not sites:
		logger.warning(
			"postmark_webhook: no site uses the Postmark account that sent a "
			"SubscriptionChange (%s); recording only.",
			source,
		)
		return _record_only(
			subscriber,
			source,
			fields,
			"No site uses this Postmark account, so nothing was changed.",
		)

	if fields["suppress_sending"]:
		return _handle_suppress(subscriber, source, sites, fields)
	return _handle_unsuppress(subscriber, source, fields)


def _handle_suppress(subscriber, source, sites, fields):
	if subscriber is None:
		# Unknown recipient: a test send, an old address, a different system
		# on the same server. Record the event; don't error, don't create one.
		return _record_only(
			None, source, fields, "Unknown recipient — no matching Subscribers row."
		)

	reason = fields["suppression_reason"]
	_subscribers_updated, _subscriptions_updated, events = deactivate_subscribers(
		[subscriber.pk],
		reason=f"Postmark suppression ({reason or 'unknown reason'})",
		record_type=fields["record_type"],
		suppression_reason=reason,
		origin=fields["origin"],
		message_id=fields["message_id"],
		message_stream=fields["message_stream"],
		changed_at=fields["changed_at"],
		raw_payload=fields["raw_payload"],
		source=source,
		# A dead address is dead for everyone.
		applies_globally=reason == "HardBounce",
		site_ids=sites,
	)
	return events[0] if events else None


def _why_not_restored(subscriber, events, source, fields):
	"""Why this unsuppress must not restore anything, or None if it may."""
	reason = fields["suppression_reason"]
	complained = (
		reason in STICKY_REASONS
		or any(event.suppression_reason in STICKY_REASONS for event in events)
		# Also a complaint that was only recorded, having arrived late.
		or _events_from(source, fields["email"])
		.filter(
			suppress_sending=True,
			suppression_reason__in=STICKY_REASONS,
			resolved_at__isnull=True,
		)
		.exists()
	)
	if complained:
		return "Spam complaint is sticky — never auto-restored, even by a later unsuppress."

	changes = [
		event
		for event in events
		if event.record_type == SuppressionEvent.RECORD_TYPE_SUBSCRIPTION_CHANGE
	]
	if not changes:
		return (
			"No matching SuppressionEvent found for this recipient from this source — "
			"can't verify original suppression reason or age, so not restored."
		)
	original = max(changes, key=lambda event: event.changed_at)
	if (fields["changed_at"] - original.changed_at) > REACTIVATION_MAX_AGE:
		return (
			f"Original suppression ({original.changed_at.isoformat()}) is older "
			f"than the {REACTIVATION_MAX_AGE.days}-day reactivation window — not restored."
		)
	if original.suppression_reason not in AUTO_RESTORE_REASONS:
		return (
			"The original suppression's reason "
			f"({original.suppression_reason or 'none'}) is not one that is auto-restored."
		)
	if reason and reason not in AUTO_RESTORE_REASONS:
		return f"Unrecognised SuppressionReason ({reason}) on the unsuppress event — not auto-restored."
	return None


def _handle_unsuppress(subscriber, source, fields):
	events = []
	if subscriber is not None:
		events = list(
			open_events().filter(
				subscriber=subscriber,
				email=fields["email"],
				source_removed=False,
				**source.fields(),
			)
		)

	flag_reason = _why_not_restored(subscriber, events, source, fields)
	if flag_reason:
		return _record_only(subscriber, source, fields, flag_reason)

	# Created first: a replay fails here, before anything is restored.
	event = SuppressionEvent.objects.create(
		subscriber=subscriber,
		action_taken=SuppressionEvent.ACTION_AUTO_RESTORED,
		**source.fields(),
		**fields,
	)
	lift_suppressions(subscriber, events)
	return event
