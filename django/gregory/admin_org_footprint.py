"""What belongs to an organisation, on its admin list and change pages.

Lets an operator see whether an organisation can be deleted after its teams
were moved to another one. The counting is in
``gregory.services.organization_footprint``.
"""

from django.contrib import admin
from django.urls import reverse
from django.utils.html import format_html_join, mark_safe
from django.utils.http import urlencode
from django.utils.text import capfirst

from gregory.services.organization_footprint import (
	BLOCKS,
	DELETED,
	UNLINKED,
	direct_counts,
	organization_footprint,
)

# Names for models whose own name does not say what they hold.
LABELS = {
	# Replaced by ArticleSiteContent, which has a copy; nothing writes to it.
	"gregory.ArticleOrgContent": "Old article takeaways",
}


def model_label(model, count=None):
	"""A name for ``model``, readable for many-to-many tables too."""
	if model._meta.label in LABELS:
		return LABELS[model._meta.label]
	owner = model._meta.auto_created
	if owner:
		for field in owner._meta.local_many_to_many:
			if field.remote_field.through is model:
				return f"Links: {owner._meta.verbose_name_plural} – {field.verbose_name}"
	name = model._meta.verbose_name if count == 1 else model._meta.verbose_name_plural
	return str(capfirst(name))


# Models with a column of their own on the list page.
COLUMN_MODELS = {
	"organizations.OrganizationUser",
	"gregory.Team",
	"subscriptions.Announcement",
	"gregory.OrganizationSite",
	"api.APIAccessScheme",
	"gregory.OrganizationCredentials",
}


def _count(obj, label):
	counts = getattr(obj, "footprint_counts", None)
	return "-" if counts is None else f"{counts.of(label):,}"


def _display_order(row):
	"""Teams first, then what blocks a delete, then other objects, then links."""
	return (
		row.model._meta.label != "gregory.Team",
		row.effect != BLOCKS,
		bool(row.model._meta.auto_created),
	)


class OrganizationFootprintAdminMixin:
	"""List columns and a read-only breakdown of an organisation's objects.

	List it before the other admin bases.
	"""

	def _may_see_counts(self, request, organization_id):
		"""Superusers see every organisation's counts, staff their own only."""
		if request.user.is_superuser:
			return True
		if not hasattr(request, "_footprint_org_ids"):
			request._footprint_org_ids = set(
				request.user.organizations_organizationuser.values_list(
					"organization_id", flat=True
				)
			)
		return organization_id in request._footprint_org_ids

	# List page

	def get_changelist_instance(self, request):
		"""Count for all the rows of the page at once, not once per row."""
		changelist = super().get_changelist_instance(request)
		visible = [
			obj for obj in changelist.result_list if self._may_see_counts(request, obj.pk)
		]
		counts = direct_counts([obj.pk for obj in visible])
		for obj in visible:
			obj.footprint_counts = counts[obj.pk]
		return changelist

	@admin.display(description="Users")
	def users_count(self, obj):
		return _count(obj, "organizations.OrganizationUser")

	@admin.display(description="Teams")
	def teams_count(self, obj):
		shown = _count(obj, "gregory.Team")
		counts = getattr(obj, "footprint_counts", None)
		if counts and counts.inactive_teams:
			return f"{shown} ({counts.inactive_teams} inactive)"
		return shown

	@admin.display(description="Lists")
	def lists_count(self, obj):
		counts = getattr(obj, "footprint_counts", None)
		return "-" if counts is None else f"{counts.lists:,}"

	@admin.display(description="Announcements")
	def announcements_count(self, obj):
		return _count(obj, "subscriptions.Announcement")

	@admin.display(description="Sites")
	def sites_count(self, obj):
		return _count(obj, "gregory.OrganizationSite")

	@admin.display(description="API keys")
	def api_keys_count(self, obj):
		return _count(obj, "api.APIAccessScheme")

	@admin.display(description="Credentials")
	def credentials_count(self, obj):
		return _count(obj, "gregory.OrganizationCredentials")

	@admin.display(description="Other")
	def other_objects(self, obj):
		"""Everything without a column, named, so a new model is never missed."""
		counts = getattr(obj, "footprint_counts", None)
		if counts is None:
			return "-"
		others = [
			f"{count:,} {model_label(model, count).lower()}"
			for model, count in counts.by_model.items()
			if model._meta.label not in COLUMN_MODELS
		]
		return format_html_join(mark_safe("<br>"), "{}", ((o,) for o in others)) or "0"

	# Change page

	def render_change_form(self, request, context, *args, **kwargs):
		"""Pass the breakdown to change_form.html, which shows it last."""
		obj = context.get("original")
		if obj is not None and self._may_see_counts(request, obj.pk):
			context["org_footprint"] = self._footprint_context(request, obj)
		return super().render_change_form(request, context, *args, **kwargs)

	def _footprint_context(self, request, obj):
		footprint = organization_footprint(obj)
		return {
			"is_empty": footprint.is_empty,
			"own": self._rows(request, footprint.own),
			"through_teams": self._rows(request, footprint.through_teams),
			"unlinked": self._names(footprint, UNLINKED),
			"blocked_by": self._names(footprint, BLOCKS),
			"none_found": sorted(model_label(model) for model in footprint.empty_models),
		}

	def _names(self, footprint, effect):
		return [
			f"{row.count:,} {model_label(row.model, row.count).lower()}"
			for row in footprint.own + footprint.through_teams
			if row.effect == effect
		]

	def _rows(self, request, rows):
		"""What would stop a delete or go with it. Rows that would stay are only
		named under the tables, and history is not affected at all."""
		return [
			{
				"label": model_label(row.model),
				"count": f"{row.count:,}",
				"inactive": row.inactive,
				"automatic": not row.counts_as_leftover,
				"url": self._list_url(request, row),
			}
			for row in sorted(rows, key=_display_order)
			if row.effect in (BLOCKS, DELETED)
		]

	def _list_url(self, request, row):
		"""The admin list filtered to these rows, if there is one to open."""
		model_admin = self.admin_site._registry.get(row.model)
		if (
			row.lookup is None
			or model_admin is None
			or not model_admin.has_view_permission(request)
		):
			return None
		options = row.model._meta
		url = reverse(
			f"{self.admin_site.name}:{options.app_label}_{options.model_name}_changelist"
		)
		return f"{url}?{urlencode(row.lookup)}"
