"""What belongs to an organisation, on its admin list and change pages.

Lets an operator see whether an organisation can be deleted after its teams
were moved to another one. The counting is in
``gregory.services.organization_footprint``.
"""

from django.contrib import admin
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.html import format_html, format_html_join, mark_safe
from django.utils.http import urlencode
from django.utils.text import capfirst

from gregory.services.organization_footprint import (
	BLOCKS,
	DELETED,
	KEPT,
	UNLINKED,
	direct_counts,
	organization_footprint,
)

EFFECT_LABELS = {
	DELETED: "Deleted",
	UNLINKED: "Unlinked: the row stays, without its reference",
	BLOCKS: "Blocks the delete",
	KEPT: "Kept: history is never deleted",
}

GREEN, AMBER, RED = "#2e7d32", "#b26a00", "#c0392b"


# Blocking rows first: they are what has to be dealt with.
EFFECT_ORDER = (BLOCKS, DELETED, UNLINKED, KEPT)


# Names for models whose own name does not say what they hold.
LABELS = {
	# Replaced by ArticleSiteContent, which has a copy; nothing writes to it.
	"gregory.ArticleOrgContent": "Old article takeaways (copied to the sites)",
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
	"""Teams first, then objects in the order a delete reaches them, then links."""
	return (
		row.model._meta.label != "gregory.Team",
		EFFECT_ORDER.index(row.effect),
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
		return (
			format_html_join(
				mark_safe("<br>"),
				'<span style="white-space:nowrap">{}</span>',
				((other,) for other in others),
			)
			or "0"
		)

	@admin.display(description="If deleted")
	def delete_check(self, obj):
		counts = getattr(obj, "footprint_counts", None)
		if counts is None:
			return "-"
		if counts.is_empty:
			color, text = GREEN, "Empty, safe to delete"
		elif counts.blocked:
			color, text = RED, "Blocked by announcements"
			if not counts.of("subscriptions.Announcement"):
				text = "Blocked"
		elif counts.of("gregory.Team"):
			color, text = RED, "Deletes its teams and their content"
		else:
			color, text = AMBER, "No teams, but not empty"
		return format_html('<span style="color:{}">{}</span>', color, text)

	# Change page

	def get_readonly_fields(self, request, obj=None):
		return (*super().get_readonly_fields(request, obj), "footprint_display")

	def get_fields(self, request, obj=None):
		# Django appends the read-only fields to the main fieldset; this one has
		# a fieldset of its own, for the users who may see it.
		fields = super().get_fields(request, obj)
		return [name for name in fields if name != "footprint_display"]

	def get_fieldsets(self, request, obj=None):
		fieldsets = list(super().get_fieldsets(request, obj))
		if obj is not None and self._may_see_counts(request, obj.pk):
			# The display method only receives the object, and needs the request
			# to link to the lists this user may open.
			obj._footprint_request = request
			fieldsets.append(
				("What belongs to this organisation", {"fields": ("footprint_display",)})
			)
		return fieldsets

	@admin.display(description="If it is deleted")
	def footprint_display(self, obj):
		request = getattr(obj, "_footprint_request", None)
		if request is None:
			return "-"
		footprint = organization_footprint(obj)
		return render_to_string(
			"admin/organizations/organization/footprint.html",
			{
				"footprint": footprint,
				"own": self._rows(request, footprint.own),
				"through_teams": self._rows(request, footprint.through_teams),
				"empty": sorted(model_label(model) for model in footprint.empty_models),
				"blocked_by": [
					f"{row.count:,} {model_label(row.model, row.count).lower()}"
					for row in footprint.blocking
				],
			},
		)

	def _rows(self, request, rows):
		return [self._row(request, row) for row in sorted(rows, key=_display_order)]

	def _row(self, request, row):
		return {
			"label": model_label(row.model),
			"count": f"{row.count:,}",
			"inactive": row.inactive,
			"effect": EFFECT_LABELS[row.effect],
			"blocks": row.effect == BLOCKS,
			"automatic": row.effect != KEPT and not row.counts_as_leftover,
			"url": self._list_url(request, row),
		}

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
