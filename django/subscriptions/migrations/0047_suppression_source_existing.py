"""
Describe the suppressions recorded before events had a source.

They were applied to every list on every site, so they count as global. Those
since restored, or whose subscriber is active now, are closed. No subscriber or
subscription is changed.
"""

from django.db import migrations
from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone


def describe_existing(apps, schema_editor):
	SuppressionEvent = apps.get_model("subscriptions", "SuppressionEvent")
	events = SuppressionEvent.objects.using(schema_editor.connection.alias)
	applied = events.filter(action_taken="suppressed")

	applied.update(applies_globally=True)
	# One that turned off no subscription found the person already off, or with
	# nothing to lose: lifting it must not turn them on.
	applied.exclude(deactivated_list_subscription_ids=[]).update(
		switched_off_subscriber=True
	)

	restores = events.filter(
		action_taken="auto_restored",
		email=OuterRef("email"),
		changed_at__gt=OuterRef("changed_at"),
	).order_by("changed_at")
	applied.filter(resolved_at__isnull=True).filter(Exists(restores)).update(
		resolved_at=Subquery(restores.values("changed_at")[:1])
	)
	applied.filter(resolved_at__isnull=True, subscriber__active=True).update(
		resolved_at=timezone.now()
	)


class Migration(migrations.Migration):
	dependencies = [("subscriptions", "0046_suppression_source")]

	operations = [
		# The fields go away with 0046, so there is nothing to undo here.
		migrations.RunPython(describe_existing, migrations.RunPython.noop),
	]
