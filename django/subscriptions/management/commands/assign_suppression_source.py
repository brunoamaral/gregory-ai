"""
Attach the webhook events recorded before events had a source to a tenant.

Until then, a Postmark reactivation for an old suppression is recorded but not
applied. A dry run unless --commit is given.

  docker exec gregory python manage.py assign_suppression_source --organization 1
  docker exec gregory python manage.py assign_suppression_source --organization 1 --commit
"""

from collections import Counter

from django.contrib.sites.models import Site
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from organizations.models import Organization

from subscriptions.models import SuppressionEvent


class Command(BaseCommand):
	help = (
		"Attach old Postmark webhook events, which have no source, to a site or "
		"an organisation. A dry run unless --commit is given."
	)

	def add_arguments(self, parser):
		tenant = parser.add_mutually_exclusive_group(required=True)
		tenant.add_argument("--site", type=int, help="Site id.")
		tenant.add_argument("--organization", type=int, help="Organisation id.")
		parser.add_argument(
			"--server-id",
			type=int,
			help="Only events from this Postmark ServerID. Needed when there are several.",
		)
		parser.add_argument(
			"--commit", action="store_true", help="Save. Without it, nothing is changed."
		)

	def handle(self, *args, **options):
		if options["site"] is not None:
			model, pk, field = Site, options["site"], "source_site_id"
		else:
			model, pk, field = Organization, options["organization"], "source_organization_id"
		if not model.objects.filter(pk=pk).exists():
			raise CommandError(f"There is no {model._meta.verbose_name} with id {pk}.")

		candidates = SuppressionEvent.objects.filter(
			record_type=SuppressionEvent.RECORD_TYPE_SUBSCRIPTION_CHANGE,
			source_site__isnull=True,
			source_organization__isnull=True,
			source_removed=False,
		).order_by("pk")
		found = Counter()
		for payload in candidates.values_list("raw_payload", flat=True).iterator():
			found[self._server_id(payload)] += 1
		self.stdout.write(f"Webhook events without a source: {sum(found.values())}")
		for server_id in sorted(found, key=str):
			label = "none" if server_id is None else server_id
			self.stdout.write(f"  ServerID {label}: {found[server_id]}")

		wanted = options["server_id"]
		servers = [server_id for server_id in found if server_id is not None]
		if wanted is None and len(servers) > 1:
			raise CommandError(
				"These events come from several Postmark servers. Choose one with --server-id."
			)

		attached = collisions = 0
		with transaction.atomic():
			for event_pk, payload in candidates.values_list("pk", "raw_payload").iterator():
				if wanted is not None and self._server_id(payload) != wanted:
					continue
				try:
					with transaction.atomic():
						SuppressionEvent.objects.filter(pk=event_pk).update(**{field: pk})
					attached += 1
				except IntegrityError:
					collisions += 1
			if not options["commit"]:
				transaction.set_rollback(True)

		if collisions:
			self.stdout.write(
				f"Left as they are, the tenant already has the same event: {collisions}"
			)
		if options["commit"]:
			self.stdout.write(self.style.SUCCESS(f"Attached: {attached}"))
		else:
			self.stdout.write(
				self.style.SUCCESS(
					f"Dry run: {attached} event(s) would be attached. Add --commit to save."
				)
			)

	@staticmethod
	def _server_id(payload):
		value = payload.get("ServerID") if isinstance(payload, dict) else None
		return value if isinstance(value, int) else None
