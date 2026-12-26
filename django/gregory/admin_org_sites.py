"""Shared by the two inlines that edit OrganizationSite rows."""

from django import forms


class OrganizationSiteFormSet(forms.BaseInlineFormSet):
	"""
	Deleting a row in an inline skips the model's validation, so check here to
	give a form error instead of a 500. Moving a row is caught by
	OrganizationSite.clean().
	"""

	def clean(self):
		super().clean()
		for form in self.forms:
			if form.instance.pk and self._should_delete_form(form):
				form.instance.refuse_if_site_in_use()
