"""
Store every subscriber's address in lower case, as Subscribers.save() does.

Older rows can hold capitals. The signup form and the Postmark webhook look
addresses up in lower case, so they miss those. unique_lower_email already rules
out two rows that differ only by case.
"""

from django.db import migrations
from django.db.models import F
from django.db.models.functions import Lower


def lowercase_emails(apps, schema_editor):
	Subscribers = apps.get_model("subscriptions", "Subscribers")
	Subscribers.objects.using(schema_editor.connection.alias).exclude(
		email=Lower(F("email"))
	).update(email=Lower(F("email")))


class Migration(migrations.Migration):
	dependencies = [("subscriptions", "0047_suppression_source_existing")]

	operations = [
		migrations.RunPython(lowercase_emails, migrations.RunPython.noop),
	]
