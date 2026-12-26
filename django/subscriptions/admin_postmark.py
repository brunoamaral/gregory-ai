"""Admin pieces shared by the site and organisation credential inlines."""

from django import forms


class PostmarkPasswordFormMixin(forms.ModelForm):
	"""Adds the "Generate a new password" tickbox to a credentials form."""

	regenerate_webhook_password = forms.BooleanField(
		required=False,
		label="Generate a new password",
		help_text=(
			"Tick and save to replace the webhook password. The address in "
			"Postmark stops working until you paste in the new one."
		),
	)

	def save(self, commit=True):
		if self.cleaned_data.get("regenerate_webhook_password"):
			self.instance.postmark_webhook_password = (
				self.instance.generate_webhook_password()
			)
		return super().save(commit=commit)


class PostmarkInlineMixin:
	"""Shows the webhook address, to the people who can already see the token."""

	def get_readonly_fields(self, request, obj=None):
		return (*super().get_readonly_fields(request, obj), "postmark_webhook_address")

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
