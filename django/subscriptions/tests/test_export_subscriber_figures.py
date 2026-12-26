import csv
import io
import os
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import Mock, patch

from django.contrib.sites.models import Site
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.migrations.recorder import MigrationRecorder
from django.test import SimpleTestCase, TestCase
from organizations.models import Organization

from gregory.models import Team
from subscriptions.management.commands.export_subscriber_figures import (
	COLUMNS,
	HIDDEN,
	OTHER_LISTS,
	band,
	generalise,
	generalise_months,
	hide_rare_flags,
	merge_rare_reasons,
)
from subscriptions.models import (
	EmailMessage,
	Lists,
	ListSubscription,
	Subscribers,
	SubscriberSiteProfile,
	SuppressionEvent,
)
from subscriptions.tests.helpers import create_list

JOINED = datetime(2026, 3, 10, 12, tzinfo=dt_timezone.utc)


class GeneraliseTests(SimpleTestCase):
	def test_large_groups_keep_their_detail(self):
		keys = [("2026-03", "patient", ("A",), None)] * 5
		self.assertEqual(generalise(keys, 5), keys)

	def test_months_fall_back_to_the_year_before_anything_else(self):
		keys = [(f"2026-0{m}", "patient", ("A",), None) for m in range(1, 6)]
		self.assertEqual(generalise(keys, 5), [("2026", "patient", ("A",), None)] * 5)

	def test_a_lone_unusual_row_never_stands_alone(self):
		keys = [("2026-03", "patient", ("A",), None)] * 5
		keys += [("2026-04", "doctor", ("A",), None)] * 6
		keys += [("2025-01", "nurse", ("B",), None)]
		result = generalise(keys, 5)
		self.assertEqual(result[-1], (HIDDEN,) * 4)
		self.assertGreaterEqual(min(Counter(result).values()), 5)
		# Only the smallest other group is given up for it.
		self.assertEqual(result.count(("2026-04", "doctor", ("A",), None)), 6)

	def test_every_group_is_large_enough_for_mixed_input(self):
		keys = [
			(f"202{i % 3}-0{i % 9 + 1}", "abc"[i % 3], (str(i % 7),), None)
			for i in range(60)
		]
		for size in (3, 5, 10, 60):
			result = generalise(keys, size)
			self.assertGreaterEqual(min(Counter(result).values()), size)

	def test_what_someone_left_is_part_of_the_group(self):
		keys = [("2026-03", "patient", ("A",), None)] * 9
		keys += [("2026-03", "patient", ("A",), (("B",), "2026-06"))]
		result = generalise(keys, 5)
		self.assertEqual(set(result), {(HIDDEN,) * 4})

		left = [(("B",), "2026-06"), (("C",), "2026-07")] * 3
		keys = [("2026-03", "patient", ("A",), item) for item in left]
		self.assertEqual(
			generalise(keys, 5), [("2026-03", "patient", ("A",), HIDDEN)] * 6
		)

	def test_rare_flags_and_reasons(self):
		self.assertEqual(hide_rare_flags([True, False, False], 2), [HIDDEN] * 3)
		self.assertEqual(hide_rare_flags([True, True, False], 2), ["yes", "yes", "no"])
		self.assertEqual(hide_rare_flags([False, False], 2), ["no", "no"])
		self.assertEqual(merge_rare_reasons(["A", "B", ""], 2), ["other", "other", ""])
		self.assertEqual(merge_rare_reasons(["A", "", ""], 2), [HIDDEN] * 3)
		self.assertEqual(merge_rare_reasons(["A", "A", ""], 2), ["A", "A", ""])

	def test_rare_months_become_a_year_then_hidden(self):
		values = ["", "2026-01", "2026-01", "2026-01", "2025-01", "2025-02", "2025-03"]
		self.assertEqual(
			generalise_months(values + ["2024-01"], 3),
			["", "2026-01", "2026-01", "2026-01", "2025", "2025", "2025", HIDDEN],
		)

	def test_bands(self):
		self.assertEqual(
			[band(n) for n in (0, 1, 4, 5, 99, 100)],
			["0", "1 to 4", "1 to 4", "5 to 19", "50 to 99", "100 or more"],
		)


class ExportSubscriberFiguresTests(TestCase):
	def setUp(self):
		organization = Organization.objects.create(name="Export Org", slug="export-org")
		self.team = Team.objects.create(
			organization=organization, name="Export Team", slug="export-team"
		)
		self.site = Site.objects.create(domain="export.example.com", name="Export")
		self.other_site = Site.objects.create(domain="other.example.com", name="Other")
		self.digest = self._list("Digest", self.site)
		self.rare = self._list("Rare list", self.site)
		self.elsewhere = self._list("Elsewhere", self.other_site)
		self.people = [self._subscriber(i) for i in range(6)]
		for person in self.people:
			self._subscribe(person, self.digest)
			SubscriberSiteProfile.objects.create(
				subscriber=person, site=self.site, profile="patient"
			)

	def _list(self, name, site):
		return create_list(list_name=name, team=self.team, site=site)

	def _subscriber(self, number):
		return Subscribers.objects.create(
			first_name=f"Firstname{number}",
			last_name=f"Lastname{number}",
			email=f"person{number}@private.example",
		)

	def _subscribe(self, person, target, joined=JOINED, **fields):
		subscription = ListSubscription.objects.create(
			subscriber=person, list=target, consent_ip="203.0.113.7", **fields
		)
		ListSubscription.objects.filter(pk=subscription.pk).update(subscribed_at=joined)
		return subscription

	def _email(self, person, site=None, **fields):
		return EmailMessage.objects.create(
			recipient=person.email,
			subscriber=person,
			site=site or self.site,
			accepted=fields.pop("accepted", True),
			**fields,
		)

	def _export(self, site="export.example.com", **options):
		out = io.StringIO()
		call_command(
			"export_subscriber_figures",
			site=str(site),
			stdout=out,
			stderr=io.StringIO(),
			**options,
		)
		self.text = out.getvalue()
		return list(csv.DictReader(io.StringIO(self.text)))

	def test_one_row_per_active_subscriber(self):
		rows = self._export()
		self.assertEqual(list(rows[0]), COLUMNS)
		self.assertEqual([row["row"] for row in rows], list("123456"))
		for row in rows:
			self.assertEqual(row["profile"], "patient")
			self.assertEqual(row["joined"], "2026-03")
			self.assertEqual(row["lists"], "Digest")
			self.assertEqual(row["lists_count"], "1")
			self.assertEqual(row["emails_sent"], "0")
			self.assertEqual(row["open_rate_pct"], "")

	def test_contains_no_personal_details(self):
		self._email(self.people[0])
		self._export()
		for person in self.people:
			for value in (
				person.first_name,
				person.last_name,
				person.email,
				str(person.unsubscribe_token),
			):
				self.assertNotIn(value, self.text)
		self.assertNotIn("203.0.113.7", self.text)

	def test_leaves_out_unsubscribed_people_and_other_sites(self):
		gone = self._subscriber(10)
		self._subscribe(gone, self.digest, is_active=False)
		self._subscribe(gone, self.elsewhere)
		self._subscribe(self.people[0], self.elsewhere)
		self.assertEqual(len(self._export()), 6)
		self.assertNotIn("Elsewhere", self.text)

	def test_a_list_with_few_subscribers_is_not_named(self):
		self._subscribe(self.people[0], self.rare)
		self._subscribe(
			self.people[1],
			self.rare,
			is_active=False,
			unsubscribed_at=JOINED + timedelta(days=40),
		)
		rows = self._export()
		self.assertNotIn("Rare list", self.text)
		self.assertNotIn(OTHER_LISTS, self.text)
		self._assert_groups(rows)

	def _assert_groups(self, rows, min_group=5):
		columns = ("joined", "profile", "lists", "lists_left", "last_unsubscribed")
		groups = Counter(tuple(row[c] for c in columns) for row in rows)
		self.assertGreaterEqual(min(groups.values()), min_group, groups)

	def test_exported_rows_never_stand_alone(self):
		for number in range(10, 17):
			person = self._subscriber(number)
			self._subscribe(person, self.digest, JOINED + timedelta(days=31))
			SubscriberSiteProfile.objects.create(
				subscriber=person, site=self.site, profile="researcher"
			)
		doctor = self._subscriber(20)
		self._subscribe(doctor, self.rare, JOINED - timedelta(days=400))
		SubscriberSiteProfile.objects.create(
			subscriber=doctor, site=self.site, profile="doctor"
		)
		rows = self._export()
		self.assertEqual(len(rows), 14)
		self._assert_groups(rows)
		for value in ("doctor", "Rare list", OTHER_LISTS, "2025"):
			self.assertNotIn(value, self.text)
		# The larger group keeps its detail.
		self.assertEqual(
			sum(
				row["profile"] == "researcher" and row["joined"] == "2026-04"
				for row in rows
			),
			7,
		)

	def test_signing_up_again_keeps_the_original_join_date(self):
		Subscribers.objects.update(
			created_at=datetime(2025, 1, 5, tzinfo=dt_timezone.utc)
		)
		name = "0009_backfill_unsubscribe_tokens_and_list_subscriptions"
		applied = {("subscriptions", name): Mock(applied=JOINED)}
		with patch.object(
			MigrationRecorder, "applied_migrations", return_value=applied
		):
			rows = self._export()
		self.assertEqual({row["joined"] for row in rows}, {"2025-01"})

	def test_imported_subscriptions_use_the_account_date(self):
		Subscribers.objects.update(
			created_at=datetime(2025, 1, 5, tzinfo=dt_timezone.utc)
		)
		ListSubscription.objects.update(consent_method="import")
		self.assertEqual({row["joined"] for row in self._export()}, {"2025-01"})

	def test_engagement_counts_only_this_site(self):
		person = self.people[0]
		for opened in (JOINED, JOINED, None, None, None, None):
			self._email(person, delivered_at=JOINED, first_opened_at=opened)
		self._email(person, accepted=False)
		for other in self.people:
			self._email(other, site=self.other_site, complained_at=JOINED)
		rows = self._export()
		(row,) = [row for row in rows if row["emails_sent"] != "0"]
		self.assertEqual(row["emails_sent"], "5 to 19")
		self.assertEqual(row["open_rate_pct"], "30")
		self.assertEqual({row["spam_complaint"] for row in rows}, {"no"})

	def test_no_open_rate_for_a_handful_of_emails(self):
		for _ in range(4):
			self._email(self.people[0], delivered_at=JOINED, first_opened_at=JOINED)
		self.assertEqual({row["open_rate_pct"] for row in self._export()}, {""})

	def test_a_lone_bounce_is_hidden_but_a_common_one_is_shown(self):
		self._email(self.people[0], bounced_at=JOINED)
		self.assertEqual({row["bounced"] for row in self._export()}, {HIDDEN})
		for person in self.people[1:5]:
			self._email(person, bounced_at=JOINED)
		bounced = Counter(row["bounced"] for row in self._export())
		self.assertEqual(bounced, {"yes": 5, "no": 1})

	def _suppress(self, subscription, reason):
		SuppressionEvent.objects.create(
			subscriber=subscription.subscriber,
			email=subscription.subscriber.email,
			suppression_reason=reason,
			changed_at=JOINED + timedelta(minutes=subscription.pk),
			deactivated_list_subscription_ids=[subscription.pk],
		)

	def test_suppression_reason_only_when_it_touched_this_site(self):
		for person in self.people:
			self._suppress(self._subscribe(person, self.elsewhere), "SpamComplaint")
		self.assertEqual({row["suppression_reason"] for row in self._export()}, {""})
		for person in self.people[:5]:
			ours = ListSubscription.objects.get(subscriber=person, list=self.digest)
			self._suppress(ours, "HardBounce")
		reasons = Counter(row["suppression_reason"] for row in self._export())
		self.assertEqual(reasons, {"": 1, "HardBounce": 5})

	def test_list_names_cannot_run_as_formulas(self):
		Lists.objects.filter(pk=self.digest.pk).update(list_name="=1+1")
		self.assertEqual({row["lists"] for row in self._export()}, {"'=1+1"})

	def test_site_by_id_and_output_file(self):
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, "figures.csv")
			self._export(site=self.site.pk, output=path)
			self.assertEqual(self.text, "")
			with open(path, newline="", encoding="utf-8") as handle:
				self.assertEqual(len(list(csv.DictReader(handle))), 6)

	def test_refuses_unsafe_or_unknown_input(self):
		for options in (
			{"site": "nowhere.example.com"},
			{"site": "other.example.com"},
			{"min_group": 2},
			{"min_group": 7},
		):
			with self.subTest(options), self.assertRaises(CommandError):
				self._export(**options)
