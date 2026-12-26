"""Admin pieces shared by the site and organisation credential inlines."""

from django import forms
from django.contrib import admin
from django.utils.html import format_html

from subscriptions.utils.postmark_logins import NO_WEBHOOK_HOST, webhook_url

# In the order of the fields on Postmark's webhook form.
WEBHOOK_FIELDS = (
	"postmark_webhook_url",
	"postmark_webhook_username",
	"postmark_webhook_password_shown",
)


def _copyable(value):
	"""One click selects the whole value, hyphens included."""
	return format_html('<code style="user-select: all">{}</code>', value)


class PostmarkPasswordFormMixin(forms.ModelForm):
	"""Adds the "Generate a new password" tickbox to a credentials form."""

	regenerate_webhook_password = forms.BooleanField(
		required=False,
		label="Generate a new password",
		help_text=(
			"Tick and save to replace the webhook password. Postmark's "
			"events are refused until you enter the new one there."
		),
	)

	def save(self, commit=True):
		if self.cleaned_data.get("regenerate_webhook_password"):
			self.instance.postmark_webhook_password = (
				self.instance.generate_webhook_password()
			)
		return super().save(commit=commit)


class PostmarkInlineMixin:
	"""Shows the webhook login, to the people who can already see the token."""

	def webhook_username(self, obj):
		raise NotImplementedError

	def webhook_host(self, obj):
		raise NotImplementedError

	def get_readonly_fields(self, request, obj=None):
		return (*super().get_readonly_fields(request, obj), *WEBHOOK_FIELDS)

	@staticmethod
	def _has_webhook_login(obj):
		return bool(obj and obj.pk and obj.postmark_webhook_password)

	@admin.display(description="Webhook URL")
	def postmark_webhook_url(self, obj):
		if not self._has_webhook_login(obj):
			return "-"
		host = self.webhook_host(obj)
		return _copyable(webhook_url(host)) if host else NO_WEBHOOK_HOST

	@admin.display(description="Webhook username")
	def postmark_webhook_username(self, obj):
		if not self._has_webhook_login(obj):
			return "-"
		return _copyable(self.webhook_username(obj))

	@admin.display(description="Webhook password")
	def postmark_webhook_password_shown(self, obj):
		if not self._has_webhook_login(obj):
			return "-"
		return _copyable(obj.postmark_webhook_password)

	def get_fieldsets(self, request, obj=None):
		fieldsets = super().get_fieldsets(request, obj)
		if self.has_change_permission(request, obj):
			return fieldsets
		return [
			(
				name,
				{
					**options,
					"fields": [
						f for f in options["fields"] if f != "regenerate_webhook_password"
					],
				},
			)
			for name, options in fieldsets
		]
