"""Read-only created / last-changed dates on the admin change form.

Kept apart from admin.py so admin_labs.py can import it without a cycle.
"""

from django.contrib import admin
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.timezone import localtime

NOT_RECORDED = "Not recorded"
DATE_FORMAT = "j M Y, H:i"

DATES_FIELDSET_DESCRIPTION = (
	"Estimated dates come from the record's earliest recorded activity, such as the first "
	"article, trial or patent linked to it. Rows with no such activity have no created date."
)


def format_record_date(value):
	"""A date-time in the active timezone, e.g. "12 Dec 2026, 14:03"."""
	return date_format(localtime(value), DATE_FORMAT)


class CreatedDateListFilter(admin.DateFieldListFilter):
	"""The list's date filter for ``created_at``, titled like the Created column."""

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.title = "created"


class RecordDatesAdminMixin:
	"""Show Created and Last changed first on a change form, never on an add form.

	On models with simple-history it also shows a "Last change" line: when, who and
	through which route, with a link to the History page when the user may open it.
	List this mixin before the other admin bases.
	"""

	record_dates_fields = ("created_display", "updated_display")

	def _record_dates_names(self):
		names = list(self.record_dates_fields)
		if hasattr(self.model, "history"):
			names.append("last_change_display")
		return names

	def get_readonly_fields(self, request, obj=None):
		readonly = list(super().get_readonly_fields(request, obj))
		if obj is not None and obj.pk:
			# The display methods only receive the object, so keep the request on
			# it for the History link's permission check. Per-request, per-object.
			obj._record_dates_request = request
			for name in self._record_dates_names():
				if name not in readonly:
					readonly.append(name)
		return readonly

	def get_fieldsets(self, request, obj=None):
		return self.with_record_dates(super().get_fieldsets(request, obj), obj)

	def with_record_dates(self, fieldsets, obj):
		"""Put the dates box first. An admin that defines its own ``get_fieldsets`` calls this."""
		if obj is None or not obj.pk:
			return fieldsets
		names = self._record_dates_names()
		# Copies throughout: the base may hand back the class-level fieldsets.
		options = {"fields": tuple(names)}
		# The note on estimates only where the created date is estimated or missing.
		if obj.created_at_estimated or obj.created_at is None:
			options["description"] = DATES_FIELDSET_DESCRIPTION
		result = [("Record dates", options)]
		for title, options in fieldsets:
			options = dict(options)
			options["fields"] = [f for f in options["fields"] if f not in names]
			if options["fields"]:
				result.append((title, options))
		return result

	@admin.display(description="Created")
	def created_display(self, obj):
		if not obj or not obj.created_at:
			return NOT_RECORDED
		text = format_record_date(obj.created_at)
		if obj.created_at_estimated:
			text += " (estimated)"
		return text

	@admin.display(description="Last changed")
	def updated_display(self, obj):
		if not obj or not obj.updated_at:
			return NOT_RECORDED
		return format_record_date(obj.updated_at)

	@admin.display(description="Last change")
	def last_change_display(self, obj):
		if not obj or not obj.pk:
			return "-"
		row = (
			obj.history.order_by("-history_date", "-history_id")
			.select_related("history_user")
			.first()
		)
		if row is None:
			return "No history recorded"
		parts = [format_record_date(row.history_date), self._history_actor(row)]
		via = row.get_via_display() if getattr(row, "via", "") else ""
		if via:
			parts.append(f"via {via}")
		text = ", ".join(parts)
		request = getattr(obj, "_record_dates_request", None)
		if request is not None and self.has_view_history_or_change_history_permission(request, obj):
			opts = self.model._meta
			url = reverse(f"admin:{opts.app_label}_{opts.model_name}_history", args=[obj.pk])
			return format_html('{} · <a href="{}">History</a>', text, url)
		return text

	@staticmethod
	def _history_actor(row):
		user = row.history_user
		if user is not None:
			return user.get_full_name() or user.get_username()
		return (
			getattr(row, "editor_label", "")
			or getattr(row, "api_access_scheme_label", "")
			or "System (pipeline or import)"
		)
