"""
Export one row per active subscriber of a site, without personal details.

The file is meant to be shared outside the team, so leaving out names and
emails is not enough: "a patient on these three lists who joined in March 2026"
can be a single, recognisable person. Two rules deal with that:

- Join date, profile and list membership are what somebody else could already
  know about a subscriber. Every combination of the three that appears in the
  file is shared by at least --min-group rows. Rows in smaller groups lose
  detail step by step (see LADDER) until they fit in a large enough group.
- Counts and dates that could identify a row, or match it to the same person in
  another export, are written as ranges or months.

Row numbers are assigned after a random shuffle and mean nothing outside the
file. See docs/subscriptions.md#exporting-subscriber-figures.
"""

import csv
import random
from collections import Counter, defaultdict

from django.contrib.sites.models import Site
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Max, Q
from django.utils import timezone

from subscriptions.models import (
	EmailMessage,
	Lists,
	ListSubscription,
	Subscribers,
	SubscriberSiteProfile,
	SuppressionEvent,
)

HIDDEN = "hidden"
OTHER_LISTS = "other lists"
NOT_GIVEN = "not given"

COLUMNS = [
	"row",
	"profile",
	"joined",
	"lists_count",
	"lists",
	"lists_left",
	"last_unsubscribed",
	"emails_sent",
	"emails_delivered",
	"open_rate_pct",
	"last_opened",
	"bounced",
	"spam_complaint",
	"suppression_reason",
]


def month(value):
	return timezone.localtime(value).strftime("%Y-%m") if value else ""


def band(count):
	"""An exact count of emails would give away the join date, so use a range."""
	for low, high in ((0, 0), (1, 4), (5, 19), (20, 49), (50, 99)):
		if count <= high:
			return str(low) if low == high else f"{low} to {high}"
	return "100 or more"


def csv_safe(value):
	"""Stop spreadsheet apps from running a value (a list name) as a formula."""
	text = str(value)
	return f"'{text}" if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


# Applied in order, and only to rows whose group is still too small. A key is
# (joined, profile, lists).
LADDER = [
	lambda joined, profile, lists: (joined[:4], profile, lists),
	lambda joined, profile, lists: (HIDDEN, profile, lists),
	lambda joined, profile, lists: (HIDDEN, profile, HIDDEN),
	lambda joined, profile, lists: (HIDDEN, HIDDEN, HIDDEN),
]


def generalise(keys, min_group):
	"""Return the keys with detail removed until each one occurs min_group times.

	Needs at least min_group keys.
	"""
	keys = list(keys)
	for step in LADDER:
		sizes = Counter(keys)
		keys = [key if sizes[key] >= min_group else step(*key) for key in keys]

	# The fully hidden group can itself end up too small. Move the smallest other
	# groups into it until it is not.
	fully_hidden = (HIDDEN, HIDDEN, HIDDEN)
	sizes = Counter(keys)
	while 0 < sizes[fully_hidden] < min_group:
		smallest = min(
			(key for key in sizes if key != fully_hidden),
			key=lambda key: (sizes[key], str(key)),
		)
		keys = [fully_hidden if key == smallest else key for key in keys]
		sizes = Counter(keys)
	return keys


def generalise_months(values, min_group):
	"""Months shared by fewer than min_group rows become a year, then "hidden"."""
	for shorten in (lambda value: value[:4], lambda value: HIDDEN):
		sizes = Counter(values)
		values = [
			value if not value or sizes[value] >= min_group else shorten(value)
			for value in values
		]
	return values


def name_lists(list_ids_by_row, names, min_group):
	"""Name the lists on each row, merging those on too few rows into one label."""
	sizes = Counter(list_id for ids in list_ids_by_row for list_id in ids)
	return [
		tuple(
			sorted(
				{
					names[list_id] if sizes[list_id] >= min_group else OTHER_LISTS
					for list_id in ids
				}
			)
		)
		for ids in list_ids_by_row
	]


class Command(BaseCommand):
	help = (
		"Exports a CSV with one anonymised row per active subscriber of a site: "
		"profile, join date, lists, engagement and deliverability. Contains no "
		"names, emails, IP addresses or database IDs. Writes to standard output "
		"unless --output is given; the summary goes to standard error."
	)

	def add_arguments(self, parser):
		parser.add_argument("--site", required=True, help="Site ID or domain")
		parser.add_argument("--output", help="File to write (default: standard output)")
		parser.add_argument(
			"--min-group",
			type=int,
			default=5,
			help=(
				"Smallest number of rows that may share the same join date, "
				"profile and lists. Higher hides more (default: 5, minimum: 3)"
			),
		)

	def handle(self, *args, **options):
		min_group = options["min_group"]
		if min_group < 3:
			raise CommandError("--min-group must be 3 or more.")
		site = self._get_site(options["site"])

		rows = self._build_rows(site, min_group)

		if options["output"]:
			try:
				with open(
					options["output"], "w", newline="", encoding="utf-8"
				) as handle:
					self._write(handle, rows)
			except OSError as error:
				raise CommandError(f"Could not write the file: {error}")
		else:
			self._write(self.stdout, rows)

		reduced = sum(1 for row in rows if HIDDEN in (row["joined"], row["lists"]))
		self.stderr.write(
			f"{site.domain}: {len(rows)} active subscribers exported, "
			f"{reduced} with the join date or lists hidden "
			f"(groups under {min_group})."
		)

	def _get_site(self, value):
		lookup = Q(domain__iexact=value)
		if value.isdecimal():
			lookup |= Q(pk=int(value))
		site = Site.objects.filter(lookup).first()
		if site is None:
			raise CommandError(f"No site with ID or domain '{value}'.")
		return site

	def _write(self, handle, rows):
		# OutputWrapper adds a newline to text that lacks one, and csv always
		# ends its lines, so the same writer works for a file and for stdout.
		writer = csv.DictWriter(handle, fieldnames=COLUMNS, lineterminator="\n")
		writer.writeheader()
		for row in rows:
			writer.writerow({key: csv_safe(value) for key, value in row.items()})

	def _build_rows(self, site, min_group):
		# "Active" means at least one active subscription to a list of this site,
		# the same definition as the admin's "Total Active Subscribers" figure.
		subscriptions = defaultdict(list)
		for subscription in ListSubscription.objects.filter(list__site=site):
			subscriptions[subscription.subscriber_id].append(subscription)
		ids = [
			subscriber_id
			for subscriber_id, items in subscriptions.items()
			if any(item.is_active for item in items)
		]
		if len(ids) < min_group:
			raise CommandError(
				f"{site.domain} has fewer than {min_group} active subscribers, "
				"too few to export without identifying them."
			)
		random.SystemRandom().shuffle(ids)

		names = dict(Lists.objects.filter(site=site).values_list("pk", "list_name"))
		created = dict(
			Subscribers.objects.filter(pk__in=ids).values_list("pk", "created_at")
		)
		profiles = dict(
			SubscriberSiteProfile.objects.filter(
				site=site, subscriber_id__in=ids
			).values_list("subscriber_id", "profile")
		)
		reasons = self._suppression_reasons(ids, subscriptions)
		emails = {
			item["subscriber_id"]: item
			for item in EmailMessage.objects.filter(
				site=site, subscriber_id__in=ids, accepted=True
			)
			.order_by()
			.values("subscriber_id")
			.annotate(
				sent=Count("pk"),
				delivered=Count("delivered_at"),
				opened=Count(
					"pk",
					filter=Q(delivered_at__isnull=False, first_opened_at__isnull=False),
				),
				last_opened=Max("first_opened_at"),
				bounced=Count("bounced_at"),
				complained=Count("complained_at"),
			)
		}

		lists = name_lists(
			[[s.list_id for s in subscriptions[i] if s.is_active] for i in ids],
			names,
			min_group,
		)
		lists_left = name_lists(
			[[s.list_id for s in subscriptions[i] if not s.is_active] for i in ids],
			names,
			min_group,
		)
		keys = generalise(
			[
				(
					month(self._joined(subscriptions[i], created[i])),
					profiles.get(i) or NOT_GIVEN,
					row_lists,
				)
				for i, row_lists in zip(ids, lists)
			],
			min_group,
		)
		unsubscribed = generalise_months(
			[
				month(
					max(
						(
							s.unsubscribed_at
							for s in subscriptions[i]
							if not s.is_active and s.unsubscribed_at
						),
						default=None,
					)
				)
				for i in ids
			],
			min_group,
		)
		last_opened = generalise_months(
			[month(emails.get(i, {}).get("last_opened")) for i in ids], min_group
		)

		rows = []
		for index, subscriber_id in enumerate(ids):
			joined, profile, row_lists = keys[index]
			stats = emails.get(subscriber_id, {})
			delivered = stats.get("delivered", 0)
			hidden = row_lists == HIDDEN
			rows.append(
				{
					"row": index + 1,
					"profile": profile,
					"joined": joined,
					"lists_count": HIDDEN if hidden else len(row_lists),
					"lists": HIDDEN if hidden else "; ".join(row_lists),
					"lists_left": "; ".join(lists_left[index]),
					"last_unsubscribed": unsubscribed[index],
					"emails_sent": band(stats.get("sent", 0)),
					"emails_delivered": band(delivered),
					# Nearest 10%: exact rates reveal the exact counts.
					"open_rate_pct": (
						round(stats["opened"] / delivered * 10) * 10
						if delivered
						else ""
					),
					"last_opened": last_opened[index],
					"bounced": "yes" if stats.get("bounced") else "no",
					"spam_complaint": "yes" if stats.get("complained") else "no",
					"suppression_reason": reasons.get(subscriber_id, ""),
				}
			)
		return rows

	def _joined(self, subscriptions, account_created):
		"""When the subscriber first joined a list of this site.

		Subscriptions carried over by migration 0009 are marked "import" and
		dated the day it ran, so for those the account's creation date is the
		best evidence.
		"""
		return min(
			account_created if s.consent_method == "import" else s.subscribed_at
			for s in subscriptions
		)

	def _suppression_reasons(self, ids, subscriptions):
		"""Latest suppression that turned off one of this site's subscriptions."""
		reasons = {}
		events = SuppressionEvent.objects.filter(
			subscriber_id__in=ids, suppress_sending=True
		).order_by("changed_at")
		for event in events:
			site_ids = {s.pk for s in subscriptions[event.subscriber_id]}
			if site_ids.intersection(event.deactivated_list_subscription_ids or []):
				reasons[event.subscriber_id] = (
					event.suppression_reason or event.get_record_type_display()
				)
		return reasons
