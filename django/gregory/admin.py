from io import BytesIO, StringIO
from itertools import groupby

from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.apps import apps
from django.core.management import call_command
from django.core.exceptions import (
	FieldDoesNotExist,
	ObjectDoesNotExist,
	PermissionDenied,
	ValidationError,
)
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import User
from django.contrib.sites.models import Site
from django.http import Http404, HttpResponse
from django.shortcuts import render, redirect
from django.urls import path, reverse
import csv
import json
from urllib.parse import quote_plus
import logging
import re
from simple_history.admin import SimpleHistoryAdmin  # Import SimpleHistoryAdmin
from . import source_checks, source_types
from .utils.ncbi import NcbiClient
from .utils.pubmed_search import PUBMED_VOLUME_WARNING_PER_30_DAYS
from .admin_filters import DateRangeFilter, SourceHealthFilter
from .team_scope import can_edit, team_editable, user_team_ids
from .services.author_country import recompute_author_countries
from .services.author_merge import (
	ConflictingOrcidError,
	OutreachConflictError,
	merge_authors,
	shared_orcid,
)
from .admin_author_merge import register as register_author_merge_admin
from .services.medicine_linking import link_category
from .admin_record_dates import CreatedDateListFilter, RecordDatesAdminMixin, format_record_date
from .admin_labs import (
	HideLabLinksOnDeleteMixin,
	AuthorLabMembershipInline,
	HasLabFilter,
	LabAdmin,
	ProbableDuplicateFilter,
	SuperuserOnlyAdminMixin,
	TopLabsAdminMixin,
	article_lab_line,
	assign_authors_to_lab,
	author_lab_display,
	remove_authors_from_lab,
	save_manual_memberships,
)
from .utils.dailymed import label_page_url
from .services.patent_trial_links import (
	link_patent_trial,
	patent_label,
	remove_patent_trial_link,
	visible_link as visible_patent_trial_link,
)
from .services.trial_links import link_trial, remove_link, set_confirmed, trial_label, visible_link
from django.db import models, transaction  # Add this import for models.Count
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Cast
from django.utils import timezone
from django import forms
from django.forms.formsets import DELETION_FIELD_NAME
from django.utils.html import format_html, format_html_join, mark_safe
from django.utils.text import Truncator
from organizations.models import (
	Organization,
	OrganizationInvitation,
	OrganizationUser,
)
from organizations.admin import OrganizationAdmin as BaseOrganizationAdmin
from gregory.admin_org_footprint import OrganizationFootprintAdminMixin
from gregory.admin_org_sites import OrganizationSiteFormSet
from subscriptions.admin_postmark import WEBHOOK_FIELDS, PostmarkInlineMixin, PostmarkPasswordFormMixin
from subscriptions.utils.postmark_logins import (
	organization_api_host,
	organization_username,
)

from .models import (
	Articles,
	ArticleMeshHeading,
	Institution,
	Lab,
	LabCategory,
	LabMembership,
	LabSubject,
	MeshTerm,
	PublicationType,
	Medicine,
	MedicineCategoryAssignment,
	MedicineEvent,
	MedicineSubjectLink,
	Regulator,
	CategoryModality,
	Trials,
	Sources,
	Entities,
	Authors,
	Subject,
	ArticleSubjectRelevance,
	TeamCategory,
	PredictionRunLog,
	Team,
	ArticleTrialReference,
	OrganizationCredentials,
	PatentApplicant,
	PatentCategoryAssignment,
	PatentPublication,
	PatentSiteContent,
	PatentTrialLink,
	Patents,
	OrganizationSite,
	OrganizationApiSettings,
	ArticleOrgContent,
	ArticleSiteContent,
	TrialOrgContent,
	TrialCountry,
	TrialSite,
	ArticleCategoryAssignment,
	TrialCategoryAssignment,
	CategoryAssignmentSource,
	CategoryType,
	Sponsor,
	SponsorAlias,
	SponsorMergeCandidate,
	SponsorMergeCandidateBasis,
	SponsorMergeCandidateStatus,
	default_match_weights,
)
from .utils import patent_coverage
from .utils.sponsor_merge import _strip_legal_suffixes, merge_sponsors
from .widgets import GroupedSourceCheckboxSelectMultiple, MLPredictionsWidget
from .fields import MLPredictionsField
from .utils.trial_field_normalizers import (
	NORMALIZED_TRIAL_FIELDS,
	normalize_sponsor_key,
	raw_field_names,
)

logger = logging.getLogger(__name__)


def get_user_organizations(user):
	"""Get the list of organization IDs for a user."""
	if user.is_superuser:
		return None  # None means all organizations
	return user.organizations_organizationuser.values_list(
		"organization__id", flat=True
	)


class OrganizationRestrictedFieldListFilter(admin.RelatedFieldListFilter):
	"""Custom filter that restricts related field choices to user's organization."""

	def field_choices(self, field, request, model_admin):
		"""Override to filter choices based on user's organization."""
		choices = super().field_choices(field, request, model_admin)

		if request.user.is_superuser:
			return choices

		user_orgs = get_user_organizations(request.user)

		# Filter the choices based on organization
		filtered_choices = []
		for choice_value, choice_label in choices:
			if choice_value is None:
				# Include the empty choice
				filtered_choices.append((choice_value, choice_label))
				continue

			try:
				# Get the object for this choice
				obj = field.related_model.objects.get(pk=choice_value)

				# Check if it belongs to user's organization
				if hasattr(obj, "organization"):
					if obj.organization_id in user_orgs:
						filtered_choices.append((choice_value, choice_label))
				elif hasattr(obj, "team"):
					if obj.team.organization_id in user_orgs:
						filtered_choices.append((choice_value, choice_label))
				else:
					# If no organization field, include it
					filtered_choices.append((choice_value, choice_label))
			except (ObjectDoesNotExist, AttributeError, ValueError, TypeError) as e:
				# Fail closed: if a choice's org can't be resolved, omit it rather
				# than risk leaking it; logged so a systematic failure stays visible.
				logging.getLogger(__name__).warning(
					"OrganizationRestrictedFieldListFilter: skipping choice %r (%s)",
					choice_value,
					e,
				)

		return filtered_choices


class BaseOrganizationFilter(admin.SimpleListFilter):
	"""Base filter that lists organisations scoped to the current user's access."""

	title = "organisation"
	parameter_name = "organisation"

	def lookups(self, request, model_admin):
		if request.user.is_superuser:
			orgs = Organization.objects.all().order_by("name")
		else:
			user_org_ids = get_user_organizations(request.user)
			orgs = Organization.objects.filter(id__in=user_org_ids).order_by("name")
		return [(org.pk, org.name) for org in orgs]


class ArticleOrganizationFilter(BaseOrganizationFilter):
	"""Filter articles by organisation, via sources -> team -> organization.

	Matches OrganizationFilterMixin's content-attribution path below, not the
	curated `teams` M2M this used before: a `teams`-based filter would go
	empty-handed on any article the base queryset already shows precisely
	*because* nobody has curated it yet.
	"""

	def queryset(self, request, queryset):
		if self.value():
			return queryset.filter(
				sources__team__organization__id=self.value()
			).distinct()
		return queryset


class SourceOrganizationFilter(BaseOrganizationFilter):
	"""Filter sources by organisation (via team FK → organization)."""

	def queryset(self, request, queryset):
		if self.value():
			return queryset.filter(team__organization_id=self.value())
		return queryset


class OrganizationFilterMixin:
	"""
	Mixin to restrict admin queryset visibility based on user's organization.
	Superusers see everything; staff users only see objects from their organization.

	Content (Articles, Trials -- any model carrying a `sources` M2M) is
	deliberately scoped through source -> team -> organisation, NOT through
	`teams`/`subjects`. Those are assigned by a curator after the fact, so
	scoping admin on them would hide precisely the not-yet-curated rows this
	admin exists to show -- a source, by contrast, is attached at ingestion
	and so is complete for all but a sliver of legacy rows. See
	docs/06-organisations-teams-and-sites.md ("Admin visibility") for the
	full rationale, including why this deliberately does NOT match the
	subject-scoping the public API uses.
	"""

	def get_queryset(self, request):
		"""Filter queryset by organization for non-superusers."""
		qs = super().get_queryset(request)

		# Superusers see everything
		if request.user.is_superuser:
			return qs

		# Staff users only see objects from their organization
		user_orgs = get_user_organizations(request.user)

		# Try to filter by organization directly
		if hasattr(qs.model, "organization"):
			return qs.filter(organization__id__in=user_orgs)

		# If the model has a team relationship, filter by team's organization
		if hasattr(qs.model, "team"):
			return qs.filter(team__organization__id__in=user_orgs)

		# Content: attribute through source -> team -> organisation (see class
		# docstring). A row whose sources all belong to other organisations --
		# or which has no source at all -- simply never matches this filter,
		# which is what makes a sourceless row superuser-only without a
		# separate check for it.
		try:
			qs.model._meta.get_field("sources")
		except FieldDoesNotExist:
			# Model has neither an organization/team path nor a `sources` M2M;
			# it isn't org-scoped at all, so leave it unfiltered.
			return qs
		return qs.filter(sources__team__organization__id__in=user_orgs).distinct()


class OrgScopedHistoryMixin:
	"""Keep simple-history's pages inside the user's organisations.

	simple-history's history pages fetch rows outside ``get_queryset``:
	``history_view`` falls back to the latest historical record, and
	``history_form_view`` reads the historical record directly. Without this a
	staff user could open another organisation's row through its history.
	``history_form_view`` also saves a POSTed old version after checking only
	view-or-change permission. A revert rewrites every field of a row that other
	organisations may share, so it is superuser-only.

	List it before SimpleHistoryAdmin in the bases.
	"""

	def has_view_history_or_change_history_permission(self, request, obj=None):
		if not super().has_view_history_or_change_history_permission(request, obj):
			return False
		if obj is None or request.user.is_superuser:
			return True
		return self.get_queryset(request).filter(pk=obj.pk).exists()

	def history_form_view(self, request, object_id, version_id, extra_context=None):
		if request.method == "POST" and not request.user.is_superuser:
			raise PermissionDenied
		return super().history_form_view(request, object_id, version_id, extra_context)

	def revert_disabled(self, request, obj=None):
		return not request.user.is_superuser or super().revert_disabled(request, obj)


class TeamEditMixin:
	"""Staff see their organisations' rows but edit only their teams' rows.

	OrganizationFilterMixin decides what a staff user sees. This narrows writes
	to the rows gregory.team_scope says belong to one of their teams:

	- the change page of any other row opens read-only, and saving it is
	  refused (Django checks ``has_change_permission(request, obj)`` on POST);
	- delete follows the same rule;
	- bulk actions run only on the selected rows the user may edit, apart from
	  view-only ones such as exports;
	- rows of other teams in an editable changelist are shown but locked.
	"""

	def has_add_permission(self, request, *args):
		# A staff user on no team edits nothing, adding included.
		return super().has_add_permission(request, *args) and (
			request.user.is_superuser or bool(user_team_ids(request.user))
		)

	def has_change_permission(self, request, obj=None):
		return super().has_change_permission(request, obj) and can_edit(request.user, obj)

	def has_delete_permission(self, request, obj=None):
		return super().has_delete_permission(request, obj) and can_edit(request.user, obj)

	def _selected_action(self, request):
		"""The action function the changelist form names, or None."""
		names = request.POST.getlist("action")
		try:
			index = int(request.POST.get("index", 0) or 0)
		except (TypeError, ValueError):
			return None
		if not 0 <= index < len(names):
			return None
		entry = self.get_actions(request).get(names[index])
		return entry[0] if entry else None

	def response_action(self, request, queryset):
		func = self._selected_action(request)
		# An action that declares no permissions is not view-only: narrow it too.
		perms = set(getattr(func, "allowed_permissions", None) or ())
		view_only = bool(perms) and perms <= {"view"}
		if not view_only and not request.user.is_superuser:
			editable = team_editable(request.user, queryset)
			if request.POST.get("select_across") == "1":
				skipped = queryset.count() - editable.count()
			else:
				selected = set(request.POST.getlist(admin.helpers.ACTION_CHECKBOX_NAME))
				skipped = len(selected) - editable.filter(pk__in=selected).count()
			if skipped:
				self.message_user(
					request,
					f"{skipped} selected row(s) belong to another team and were left as they are.",
					level=messages.WARNING,
				)
			queryset = editable
		return super().response_action(request, queryset)

	def get_changelist_formset(self, request, **kwargs):
		formset_class = super().get_changelist_formset(request, **kwargs)
		if request.user.is_superuser:
			return formset_class
		user = request.user

		class TeamLockedFormSet(formset_class):
			@property
			def editable_pks(self):
				# One query for the whole page rather than one per row.
				if not hasattr(self, "_editable_pks"):
					# The page's queryset is sliced (paginated), so it can't be
					# filtered again: take its ids first.
					pks = [obj.pk for obj in self.get_queryset()]
					self._editable_pks = set(
						team_editable(user, self.model._default_manager.filter(pk__in=pks))
						.values_list("pk", flat=True)
					)
				return self._editable_pks

			def add_fields(self, form, index):
				super().add_fields(form, index)
				if form.instance.pk and form.instance.pk not in self.editable_pks:
					# Disabled fields ignore what is posted, so a forged edit
					# to another team's row changes nothing.
					for field in form.fields.values():
						field.disabled = True

		return TeamLockedFormSet


class SharedFieldsReadOnlyMixin:
	"""On a saved article or trial, only superusers change or delete the shared record.

	Articles and trials are shared between teams and organisations: a title,
	abstract, DOI, author list or registry field changed by one team changes
	it for everyone. Staff edit their own layer (``staff_editable_fields``
	plus the inlines: categories, relevance, site content); everything else
	on the record is read-only for them. Adding a new record is unaffected.
	"""

	staff_editable_fields = ("teams", "subjects", "sources")

	def has_delete_permission(self, request, obj=None):
		# Deleting a shared record removes it for every team that has it.
		return request.user.is_superuser and super().has_delete_permission(request, obj)

	def get_readonly_fields(self, request, obj=None):
		readonly = list(super().get_readonly_fields(request, obj))
		if request.user.is_superuser or obj is None:
			return readonly
		opts = self.model._meta
		excluded = set(self.exclude or ())
		shared = [
			field.name
			for field in (*opts.fields, *opts.many_to_many)
			if field.editable
			and not field.primary_key
			and field.name not in self.staff_editable_fields
			and field.name not in excluded
			and field.name not in readonly
		]
		return readonly + shared


class TeamEditInlineMixin:
	"""An inline on a content page is editable only when its parent is (see
	TeamEditMixin). Django already refuses a POST to a parent the user can't
	change; this makes the page show the inline read-only to match."""

	def has_add_permission(self, request, obj=None):
		return super().has_add_permission(request, obj) and can_edit(request.user, obj)

	def has_change_permission(self, request, obj=None):
		return super().has_change_permission(request, obj) and can_edit(request.user, obj)

	def has_delete_permission(self, request, obj=None):
		return super().has_delete_permission(request, obj) and can_edit(request.user, obj)


def _scoped_subject_ids():
	"""Every Subject ID that appears in at least one site's ``scope_subjects``.

	Unlike ``gregory.visibility._public_subject_ids()`` this does NOT filter
	by ``api_public``: the admin curation queue below cares whether a subject
	has been curated onto *any* site, published or not, not whether that
	site is public yet.
	"""
	from sitesettings.models import CustomSetting

	return set(
		CustomSetting.objects.exclude(scope_subjects__isnull=True).values_list(
			"scope_subjects__id", flat=True
		)
	)


class UnpublishedContentFilter(admin.SimpleListFilter):
	"""Curation queue: content none of whose subjects is in any site's scope.

	Django's ChangeList always calls ``ModelAdmin.get_queryset()`` first and
	passes each list filter the result, so for a non-superuser the queryset
	this ``.queryset()`` receives is already restricted to their own
	organisation's content by ``OrganizationFilterMixin`` (source -> team ->
	organisation). Excluding "has a scoped subject" on top of that is what
	makes this the caller's OWN organisation's curation queue rather than
	everyone's -- curation state carries no organisation of its own to check,
	so a filter that queried it in isolation would show every organisation's
	uncurated content to every staff member. Superusers get the true global
	queue, for the same reason: their base queryset is everything.
	"""

	title = "curation queue"
	parameter_name = "unpublished"

	def lookups(self, request, model_admin):
		return (("1", "Not in any site's scope (curation queue)"),)

	def queryset(self, request, queryset):
		if self.value() != "1":
			return queryset
		return queryset.exclude(subjects__id__in=_scoped_subject_ids())


class SiteScopeFilter(admin.SimpleListFilter):
	"""Narrow the changelist to one site the caller's organisation(s) own.

	A pure narrower, never a widener: this ``.queryset()`` runs as an
	additional ``.filter()`` on top of the already organisation-scoped
	queryset ``OrganizationFilterMixin`` produced (see UnpublishedContentFilter's
	docstring for why list filters always see that queryset, not the raw
	table) -- so even a tampered ``?site=`` naming a site another
	organisation owns can only narrow further within rows already limited to
	the caller's own organisation, never add another organisation's content.
	``lookups()`` still restricts the offered choices to the caller's own
	organisation(s) via ``OrganizationSite``, so the dropdown itself never
	discloses another organisation's site domains. Superusers may pick any
	site.
	"""

	title = "site"
	parameter_name = "site"

	def lookups(self, request, model_admin):
		from sitesettings.models import CustomSetting

		if request.user.is_superuser:
			settings_qs = CustomSetting.objects.select_related("site")
		else:
			user_orgs = get_user_organizations(request.user)
			site_ids = OrganizationSite.objects.filter(
				organization_id__in=user_orgs
			).values_list("site_id", flat=True)
			settings_qs = CustomSetting.objects.filter(
				site_id__in=site_ids
			).select_related("site")
		# CustomSetting.site is a plain FK, NOT unique, so two rows for one
		# site would offer the same domain twice. Exactly this shape produced
		# duplicate rows in GET /sites/ (PR #859), so it is a latent bug here
		# rather than a hypothetical one -- there happen to be no duplicate
		# rows today. Selecting distinct (site_id, domain) pairs in SQL keeps
		# the dropdown one-entry-per-site whatever the table holds.
		return list(
			settings_qs.order_by("site__domain")
			.values_list("site_id", "site__domain")
			.distinct()
		)

	def queryset(self, request, queryset):
		if not self.value():
			return queryset
		from sitesettings.models import CustomSetting

		subject_ids = CustomSetting.objects.filter(
			site_id=self.value()
		).values_list("scope_subjects__id", flat=True)
		return queryset.filter(subjects__id__in=subject_ids).distinct()


class ArticleTrialReferenceFormSet(forms.BaseInlineFormSet):
	"""The article's trial links: every row is read-only, and ticking a row's delete box
	unlinks it with the same rule as the editor API (gregory.services.trial_links): a
	manual link is deleted, an auto-detected one is hidden so detection doesn't recreate
	it. A row that is already hidden has nothing left to remove."""

	def add_fields(self, form, index):
		super().add_fields(form, index)
		if form.instance.pk and form.instance.suppressed and DELETION_FIELD_NAME in form.fields:
			# No box on a hidden row. Disabled as well, so a forged delete is ignored.
			field = form.fields[DELETION_FIELD_NAME]
			field.widget = forms.HiddenInput()
			field.disabled = True
		if (
			form.instance.pk
			and "confirmed" in form.fields
			and (form.instance.suppressed or form.instance.source == ArticleTrialReference.SOURCE_MANUAL)
		):
			# A manual row is always confirmed and a hidden one is not vouched for. Disabled,
			# so a forged value is ignored.
			form.fields["confirmed"].disabled = True

	def delete_existing(self, obj, commit=True):
		if obj.suppressed:
			return
		if commit:
			remove_link(obj)
		if obj.source != ArticleTrialReference.SOURCE_MANUAL and obj in self.deleted_objects:
			# The row stays, so the change message should say "changed", not "deleted".
			self.deleted_objects.remove(obj)
			self.changed_objects.append((obj, ["suppressed"]))


class ArticleTrialReferenceInline(TeamEditInlineMixin, admin.TabularInline):
	"""The article's trial links, every row shown, hidden ones included. Read-only apart
	from `confirmed`, which a user who may edit the article ticks on a visible auto row
	(the formset disables it on manual and hidden rows): new links go through
	ArticleTrialLinkAddInline. The delete box is shown on a visible row of an article the
	user may edit."""

	model = ArticleTrialReference
	formset = ArticleTrialReferenceFormSet
	extra = 0
	fields = [
		"trial_label",
		"identifier_type",
		"identifier_value",
		"source",
		"confirmed",
		"suppressed",
		"discovered_date",
	]
	readonly_fields = [name for name in fields if name != "confirmed"]
	verbose_name_plural = "Referenced Trials"
	verbose_name = "Trial Reference"
	classes = ["collapse"]

	def get_queryset(self, request):
		return super().get_queryset(request).select_related("trial").order_by("id")

	def has_add_permission(self, request, obj=None):
		return False  # New links come from ArticleTrialLinkAddInline.

	@admin.display(description="Trial")
	def trial_label(self, obj):
		return trial_label(obj.trial)


class ArticleTrialLinkFormSet(forms.BaseInlineFormSet):
	"""Blank "add" rows only. Saving a row links the trial through trial_links.link_trial
	(a manual link, attributed to the user) instead of saving the form, and a trial the
	article already has a visible link to is a form error."""

	# Set by the inline: who is saving, and whether they may add.
	link_user = None
	link_allowed = False

	def get_queryset(self):
		return self.model._default_manager.none()

	def initial_form_count(self):
		# Whatever a crafted POST says, every submitted row is a new one.
		return 0

	def clean(self):
		super().clean()
		seen = set()
		for form in self.forms:
			trial = getattr(form, "cleaned_data", {}).get("trial")
			if trial is None:
				continue
			if trial.pk in seen:
				form.add_error("trial", "This trial is listed twice.")
			elif self.instance.pk and visible_link(self.instance, trial) is not None:
				form.add_error("trial", "This trial is already linked to the article.")
			seen.add(trial.pk)

	def save_new(self, form, commit=True):
		if not self.link_allowed:
			raise PermissionDenied
		reference, _created = link_trial(self.instance, form.cleaned_data["trial"], self.link_user)
		return reference


class ArticleTrialLinkAddInline(TeamEditInlineMixin, admin.TabularInline):
	"""Add a trial to an article by hand. Shown only to someone who may edit the article,
	and only as blank rows (the existing links are in ArticleTrialReferenceInline, which
	can't be both locked and have an editable new row).

	The trial picker is the Trials autocomplete, which scopes to the user's organisation
	but can't stop a forged id, so the field validates against the same scope.
	"""

	model = ArticleTrialReference
	formset = ArticleTrialLinkFormSet
	fields = ["trial"]
	autocomplete_fields = ["trial"]
	extra = 0
	can_delete = False
	verbose_name = "trial link"
	verbose_name_plural = "Add a trial link"

	def get_queryset(self, request):
		return super().get_queryset(request).none()

	def has_view_permission(self, request, obj=None):
		return False  # There is nothing to view: existing links are in the list above.

	def has_change_permission(self, request, obj=None):
		return self.has_add_permission(request, obj)

	def has_delete_permission(self, request, obj=None):
		return False

	def formfield_for_foreignkey(self, db_field, request, **kwargs):
		if db_field.name == "trial" and not request.user.is_superuser:
			# The same trials the Trials admin shows this user (source -> team ->
			# organisation). The autocomplete endpoint applies it too, but this field
			# validates against its own queryset: without it a forged id gets through.
			kwargs["queryset"] = self.admin_site._registry[Trials].get_queryset(request)
		field = super().formfield_for_foreignkey(db_field, request, **kwargs)
		if db_field.name == "trial":
			field.label_from_instance = trial_label
		return field

	def get_formset(self, request, obj=None, **kwargs):
		formset = super().get_formset(request, obj, **kwargs)
		return type(
			formset.__name__,
			(formset,),
			{"link_user": request.user, "link_allowed": self.has_add_permission(request, obj)},
		)


class PatentTrialLinkListFormSet(forms.BaseInlineFormSet):
	"""The patent-trial links of a trial or a patent: every row is read-only, and ticking a
	row's delete box unlinks it with the same rule as the editor API
	(gregory.services.patent_trial_links): a manual link is deleted, a detected one is
	hidden so detect_patent_trial_links doesn't recreate it. A row that is already hidden
	has nothing left to remove."""

	def add_fields(self, form, index):
		super().add_fields(form, index)
		if form.instance.pk and form.instance.suppressed and DELETION_FIELD_NAME in form.fields:
			# No box on a hidden row. Disabled as well, so a forged delete is ignored.
			field = form.fields[DELETION_FIELD_NAME]
			field.widget = forms.HiddenInput()
			field.disabled = True

	def delete_existing(self, obj, commit=True):
		if obj.suppressed:
			return
		if commit:
			remove_patent_trial_link(obj)
		if obj.source != PatentTrialLink.SOURCE_MANUAL and obj in self.deleted_objects:
			# The row stays, so the change message should say "changed", not "deleted".
			self.deleted_objects.remove(obj)
			self.changed_objects.append((obj, ["suppressed"]))


class PatentTrialLinkAddFormSet(forms.BaseInlineFormSet):
	"""Blank "add" rows only, for the trial page (``side = "trial"``: the parent is the
	trial and each row picks a patent) or the patent page (``side = "patent"``). Saving a
	row links the pair through patent_trial_links.link_patent_trial (a manual link,
	attributed to the user) instead of saving the form, and a pair that already has a
	visible link is a form error. A pair whose link is hidden is allowed: linking brings
	it back."""

	side = "trial"
	# Set by the inline: who is saving, and whether they may add.
	link_user = None
	link_allowed = False

	@property
	def picked_field(self):
		return "patent" if self.side == "trial" else "trial"

	def get_queryset(self):
		return self.model._default_manager.none()

	def initial_form_count(self):
		# Whatever a crafted POST says, every submitted row is a new one.
		return 0

	def validate_unique(self):
		# The unique (patent, trial) constraint would also reject a pair whose link is
		# hidden, which linking is meant to restore. clean() checks the visible ones.
		pass

	def _pair(self, picked):
		if self.side == "trial":
			return picked, self.instance
		return self.instance, picked

	def clean(self):
		super().clean()
		field = self.picked_field
		seen = set()
		for form in self.forms:
			picked = getattr(form, "cleaned_data", {}).get(field)
			if picked is None:
				continue
			if picked.pk in seen:
				form.add_error(field, f"This {field} is listed twice.")
			elif self.instance.pk:
				patent, trial = self._pair(picked)
				if visible_patent_trial_link(patent, trial) is not None:
					form.add_error(field, f"This {field} is already linked to the {self.side}.")
			seen.add(picked.pk)

	def save_new(self, form, commit=True):
		if not self.link_allowed:
			raise PermissionDenied
		patent, trial = self._pair(form.cleaned_data[self.picked_field])
		link, _created = link_patent_trial(patent, trial, self.link_user)
		return link


class PatentTrialLinkAddForm(forms.ModelForm):
	class Meta:
		model = PatentTrialLink
		fields = []

	def validate_unique(self):
		pass  # See PatentTrialLinkAddFormSet.validate_unique.

	def validate_constraints(self):
		pass


class _PatentTrialLinkListInline(TeamEditInlineMixin, admin.TabularInline):
	"""The links of a trial or a patent, every row shown, hidden ones included. Read-only:
	new links go through the matching add inline. The delete box is shown on a visible row
	of a page the user may edit."""

	model = PatentTrialLink
	formset = PatentTrialLinkListFormSet
	extra = 0
	readonly_fields = [
		"other_label",
		"source",
		"timing",
		"days_before_start",
		"days_after_completion",
		"basis",
		"sponsor",
		"suppressed",
		"discovered_date",
		"created_by",
	]
	fields = readonly_fields
	classes = ["collapse"]
	# The other end of the link on this page ("patent" on the trial page, "trial" on the
	# patent page) and its model. Set by the subclasses.
	counterpart_field = None
	counterpart_model = None

	def get_queryset(self, request):
		qs = (
			super()
			.get_queryset(request)
			.select_related("patent", "trial", "sponsor", "created_by")
			.order_by("source", "id")
		)
		if not request.user.is_superuser:
			# Only links whose other end this user's organisations can see, the same rows
			# the add inline's picker offers. A link to another organisation's patent (or
			# trial) is neither shown nor removable here, and since the formset only
			# accepts rows from this queryset, a forged delete of one is refused too.
			visible = self.admin_site._registry[self.counterpart_model].get_queryset(request)
			qs = qs.filter(**{f"{self.counterpart_field}__in": visible.order_by().values("pk")})
		return qs

	def has_add_permission(self, request, obj=None):
		return False  # New links come from the add inline.


class _PatentTrialLinkAddInline(TeamEditInlineMixin, admin.TabularInline):
	"""Add a patent-trial link by hand, from the trial page or the patent page. Shown only
	to someone who may edit the page's own record, and only as blank rows (the existing
	links are in the list inline, which can't be both locked and have an editable new
	row).

	The picker is an autocomplete, which scopes to the user's organisation but can't stop
	a forged id, so the field validates against the same scope.
	"""

	model = PatentTrialLink
	formset = PatentTrialLinkAddFormSet
	form = PatentTrialLinkAddForm
	extra = 0
	can_delete = False
	# The page this inline is on: "trial" or "patent". Set by the subclasses.
	side = "trial"

	@property
	def picked_field(self):
		return "patent" if self.side == "trial" else "trial"

	def get_queryset(self, request):
		return super().get_queryset(request).none()

	def has_view_permission(self, request, obj=None):
		return False  # There is nothing to view: existing links are in the list above.

	def has_change_permission(self, request, obj=None):
		return self.has_add_permission(request, obj)

	def has_delete_permission(self, request, obj=None):
		return False

	def formfield_for_foreignkey(self, db_field, request, **kwargs):
		picked_model, label = (Patents, patent_label) if self.side == "trial" else (Trials, trial_label)
		if db_field.name == self.picked_field and not request.user.is_superuser:
			# The same rows the picked model's admin shows this user (source -> team ->
			# organisation). The autocomplete endpoint applies it too, but this field
			# validates against its own queryset: without it a forged id gets through.
			kwargs["queryset"] = self.admin_site._registry[picked_model].get_queryset(request)
		field = super().formfield_for_foreignkey(db_field, request, **kwargs)
		if db_field.name == self.picked_field:
			field.label_from_instance = label
		return field

	def get_formset(self, request, obj=None, **kwargs):
		formset = super().get_formset(request, obj, **kwargs)
		return type(
			formset.__name__,
			(formset,),
			{
				"side": self.side,
				"link_user": request.user,
				"link_allowed": self.has_add_permission(request, obj),
			},
		)


class TrialPatentLinkInline(_PatentTrialLinkListInline):
	"""The patents linked to a trial."""

	fk_name = "trial"
	counterpart_field = "patent"
	counterpart_model = Patents
	verbose_name = "Linked patent"
	verbose_name_plural = "Linked patents"

	@admin.display(description="Patent")
	def other_label(self, obj):
		return patent_label(obj.patent)


class TrialPatentLinkAddInline(_PatentTrialLinkAddInline):
	fk_name = "trial"
	side = "trial"
	fields = ["patent"]
	autocomplete_fields = ["patent"]
	verbose_name = "patent link"
	verbose_name_plural = "Add a patent link"


class PatentTrialLinkInline(_PatentTrialLinkListInline):
	"""The trials linked to a patent."""

	fk_name = "patent"
	counterpart_field = "trial"
	counterpart_model = Trials
	verbose_name = "Linked trial"
	verbose_name_plural = "Linked trials"

	@admin.display(description="Trial")
	def other_label(self, obj):
		return trial_label(obj.trial)


class PatentTrialLinkAddInline(_PatentTrialLinkAddInline):
	fk_name = "patent"
	side = "patent"
	fields = ["trial"]
	autocomplete_fields = ["trial"]
	verbose_name = "trial link"
	verbose_name_plural = "Add a trial link"


class TrialArticleReferenceInline(admin.TabularInline):
	model = ArticleTrialReference
	extra = 0
	readonly_fields = [
		"article",
		"identifier_type",
		"identifier_value",
		"source",
		"confirmed",
		"suppressed",
		"discovered_date",
	]
	can_delete = False
	verbose_name_plural = "Referencing Articles"
	verbose_name = "Article Reference"
	classes = ["collapse"]

	def has_add_permission(self, request, obj=None):
		# Links are added from the article page (ArticleTrialLinkAddInline), by an editor
		# who may edit the article; this list stays read-only.
		return False


class TrialCountryInline(admin.TabularInline):
	"""Read-only display of the normalized per-country breakdown — see
	docs/trials-field-normalization.md. Rows are managed entirely by
	Trials.sync_trial_countries(), never edited by hand."""

	model = TrialCountry
	extra = 0
	fields = [
		"country",
		"status",
		"status_raw",
		"decision_date",
		"recruitment_start_date",
		"sources",
	]
	readonly_fields = [
		"country",
		"status",
		"status_raw",
		"decision_date",
		"recruitment_start_date",
		"sources",
	]
	can_delete = False
	verbose_name = "Country"
	verbose_name_plural = "Countries (normalized)"
	classes = ["collapse"]

	def has_add_permission(self, request, obj=None):
		return False  # Managed by Trials.sync_trial_countries(), not manual entry


class TrialSiteInline(admin.TabularInline):
	"""Read-only display of site rows captured from CTIS retrieve enrichment
	and/or ClinicalTrials.gov (see CTIS-API-PHASE-2-PLAN.md PR 2b and
	TRIAL-GEOGRAPHY-PLAN.md PR G2 — `sources` distinguishes which registry a row
	came from). Rows are managed entirely by each importer's per-source replace,
	never edited by hand."""

	model = TrialSite
	extra = 0
	fields = [
		"name",
		"site_type",
		"city",
		"state",
		"country",
		"latitude",
		"longitude",
		"investigator_name",
		"sources",
	]
	readonly_fields = fields
	can_delete = False
	verbose_name = "Site"
	verbose_name_plural = "Sites (CTIS + CTGov)"
	classes = ["collapse"]

	def has_add_permission(self, request, obj=None):
		return False  # Managed by feedreader_trials_ctis's enrichment hook


class SponsorAliasInline(admin.TabularInline):
	"""Read-only display of the raw spelling variants resolving to this Sponsor. `key` is
	the normalized lookup value
	(gregory.utils.trial_field_normalizers.normalize_sponsor_key) that
	Trials._resolve_primary_sponsor() actually keys off, so it is never hand-edited here
	— a typo would silently break resolution for every trial using that spelling. Add
	new variants via `sync_sponsor_seeds` (curated families) or `merge_sponsors`
	(ad-hoc), not through this inline."""

	model = SponsorAlias
	extra = 0
	fields = ["key", "raw_sample"]
	readonly_fields = ["key"]

	def has_add_permission(self, request, obj=None):
		return False  # key is readonly, so a blank "add" row could never be saved


class RelevanceRadioWidget(forms.RadioSelect):
	"""Custom radio widget with horizontal layout and emojis"""

	def render(self, name, value, attrs=None, renderer=None):
		from django.utils.safestring import mark_safe

		if attrs is None:
			attrs = {}

		choices_html = []
		for choice_value, choice_label in self.choices:
			# Handle None, True, False comparison properly
			if choice_value is None and value is None:
				checked = "checked"
			elif choice_value == value:
				checked = "checked"
			elif str(choice_value) == str(value):
				checked = "checked"
			else:
				checked = ""

			choice_id = f"{attrs.get('id', name)}_{choice_value or 'none'}"

			choice_html = f'''
				<label style="margin-right: 15px; white-space: nowrap; cursor: pointer;">
					<input type="radio" id="{choice_id}" name="{name}" value="{choice_value if choice_value is not None else ""}" {checked} style="margin-right: 5px;">
					{choice_label}
				</label>
			'''
			choices_html.append(choice_html)

		final_html = f'<div style="display: flex; align-items: center; gap: 10px;">{"".join(choices_html)}</div>'
		return mark_safe(final_html)


class SubjectDisplayWidget(forms.Widget):
	"""Shows subject name as bold text (with hidden pk) for existing rows."""

	def render(self, name, value, attrs=None, renderer=None):
		if value:
			try:
				subject = Subject.objects.get(pk=value)
				return mark_safe(
					f"<strong>{subject}</strong>"
					f'<input type="hidden" name="{name}" value="{value}">'
				)
			except Subject.DoesNotExist:
				pass
		return mark_safe(f'<input type="hidden" name="{name}" value="">')


class ArticleSubjectRelevanceForm(forms.ModelForm):
	RELEVANCE_CHOICES = [
		(None, "⚪ Not Reviewed"),
		(True, "✅ Relevant"),
		(False, "❌ Not Relevant"),
	]

	is_relevant = forms.ChoiceField(
		choices=RELEVANCE_CHOICES,
		widget=RelevanceRadioWidget,
		required=False,
		initial=None,
		label="Relevance",
	)

	class Meta:
		model = ArticleSubjectRelevance
		fields = ["subject", "is_relevant"]
		widgets = {
			"subject": SubjectDisplayWidget(),
		}

	def clean_is_relevant(self):
		"""Convert string choice to boolean/None value"""
		value = self.cleaned_data.get("is_relevant")
		# Convert string representations to actual values
		if value == "True" or value is True:
			return True
		elif value == "False" or value is False:
			return False
		elif value == "None" or value == "" or value is None:
			return None
		else:
			return None  # Default to "Not Reviewed"


class ArticleSubjectRelevanceFormSet(forms.BaseInlineFormSet):
	"""Custom formset that shows the subject dropdown only on new (unsaved) rows."""

	def add_fields(self, form, index):
		super().add_fields(form, index)
		if not form.instance.pk:
			# New row: show a subject select dropdown
			form.fields["subject"].widget = forms.Select()
			form.fields["subject"].queryset = Subject.objects.all().order_by(
				"subject_name"
			)
		else:
			# Existing row: show subject name as text with embedded hidden pk
			form.fields["subject"].widget = SubjectDisplayWidget()


class ArticleSubjectRelevanceInline(TeamEditInlineMixin, admin.TabularInline):
	model = ArticleSubjectRelevance
	form = ArticleSubjectRelevanceForm
	formset = ArticleSubjectRelevanceFormSet
	can_delete = True
	fields = ["subject", "is_relevant"]

	def get_extra(self, request, obj=None, **kwargs):
		"""Superusers get one extra empty form to add new subject relevances"""
		if request.user.is_superuser:
			return 1
		return 0

	@staticmethod
	def _allowed_subjects(request):
		"""Subjects the user may mark: every subject for superusers; for staff,
		their own teams' auto_predict subjects. An article can be shared with
		other teams, and its relevance for their subjects is theirs to set."""
		qs = Subject.objects.all()
		if not request.user.is_superuser:
			qs = qs.filter(team__in=user_team_ids(request.user), auto_predict=True)
		return qs

	def get_formset(self, request, obj=None, **kwargs):
		"""Pre-populate with the user's subjects among the article's teams'."""
		allowed = self._allowed_subjects(request)
		# Only on an article the user may edit: opening one read-only writes nothing.
		if obj and obj.pk and can_edit(request.user, obj):
			team_subjects = (
				allowed.filter(team__in=obj.teams.all()).distinct().order_by("subject_name")
			)

			# Create ArticleSubjectRelevance instances for any missing subjects
			for subject in team_subjects:
				ArticleSubjectRelevance.objects.get_or_create(
					article=obj, subject=subject, defaults={"is_relevant": None}
				)

		formset = super().get_formset(request, obj, **kwargs)

		class ScopedRelevanceFormSet(formset):
			def add_fields(self, form, index):
				super().add_fields(form, index)
				if form.instance.pk:
					# An existing row's subject is fixed: the widget only shows
					# it, and a hand-edited form must not move the row to
					# another subject.
					form.fields["subject"].disabled = True
				else:
					form.fields["subject"].queryset = allowed.order_by("subject_name")

		return ScopedRelevanceFormSet

	def get_queryset(self, request):
		"""Only rows for subjects the user may mark (see _allowed_subjects).
		Other rows are not shown, and saving the page leaves them as they are."""
		qs = super().get_queryset(request).select_related("subject")
		if not request.user.is_superuser:
			qs = qs.filter(subject__in=self._allowed_subjects(request))
		return qs.order_by("subject__subject_name")


class _BaseOrgContentInline(TeamEditInlineMixin, admin.StackedInline):
	"""Shared inline behaviour for ArticleOrgContent / TrialOrgContent.

	- Staff users only see/edit rows for their own organisation(s).
	- Superusers see every row and can add new rows for any organisation.
	- For staff, the organisation field is pre-filled and locked so they can
	  never reassign content between orgs.
	- Empty extra rows (both textareas blank) are skipped at save time, so
	  opening an article without typing anything does not pollute the table.
	"""

	extra = 0
	fields = ("organization", "takeaways", "summary_plain_english", "updated_at")
	readonly_fields = ("updated_at",)

	def get_queryset(self, request):
		qs = super().get_queryset(request).select_related("organization")
		if request.user.is_superuser:
			return qs
		user_orgs = get_user_organizations(request.user)
		return qs.filter(organization_id__in=user_orgs)

	def has_add_permission(self, request, obj=None):
		if not super().has_add_permission(request, obj):
			return False
		if request.user.is_superuser:
			return True
		return bool(get_user_organizations(request.user))

	def _missing_org_ids(self, request, obj):
		"""Return user-orgs that don't yet have a content row for this parent."""
		if obj is None or not obj.pk:
			return []
		user_orgs = list(get_user_organizations(request.user) or [])
		if not user_orgs:
			return []
		existing = set(
			obj.org_contents.filter(organization_id__in=user_orgs).values_list(
				"organization_id", flat=True
			)
		)
		return [oid for oid in user_orgs if oid not in existing]

	def get_extra(self, request, obj=None, **kwargs):
		if obj is None or not obj.pk:
			return 0
		if request.user.is_superuser:
			return 1
		return len(self._missing_org_ids(request, obj))

	def get_max_num(self, request, obj=None, **kwargs):
		if request.user.is_superuser:
			return None
		# Cap at user's org count so they can't create rows for orgs they don't belong to.
		user_orgs = list(get_user_organizations(request.user) or [])
		return len(user_orgs)

	def get_formset(self, request, obj=None, **kwargs):
		formset_class = super().get_formset(request, obj, **kwargs)
		is_superuser = request.user.is_superuser

		if is_superuser:
			allowed_org_qs = Organization.objects.all().order_by("name")
			extra_org_ids = []
		else:
			user_org_ids = list(get_user_organizations(request.user) or [])
			allowed_org_qs = Organization.objects.filter(id__in=user_org_ids).order_by(
				"name"
			)
			extra_org_ids = self._missing_org_ids(request, obj)

		class ScopedOrgContentFormSet(formset_class):
			def _construct_form(self, i, **form_kwargs):
				form = super()._construct_form(i, **form_kwargs)
				form.fields["organization"].queryset = allowed_org_qs
				if form.instance.pk:
					# Existing row: lock the org so content can't be reassigned.
					form.fields["organization"].disabled = True
				elif not is_superuser:
					# Extra row for staff: pre-fill and lock to their next missing org.
					extra_index = i - self.initial_form_count()
					if 0 <= extra_index < len(extra_org_ids):
						form.fields["organization"].initial = extra_org_ids[extra_index]
						form.fields["organization"].disabled = True
				return form

		return ScopedOrgContentFormSet


class ArticleSiteContentInline(TeamEditInlineMixin, admin.StackedInline):
	"""Per-site editorial content on the article page.

	Same rules as the per-organisation inline: staff only see and edit rows
	for sites their organisation(s) own, the site of an existing row is
	locked, and empty extra rows are skipped at save time.
	"""

	model = ArticleSiteContent
	#: Admin URL name of the content model's history page (PatentSiteContentInline
	#: points it at its own model).
	history_url_name = "admin:gregory_articlesitecontent_history"
	extra = 0
	fields = ("site", "takeaways", "summary_plain_english", "updated_at")
	readonly_fields = ("updated_at", "history_link")
	verbose_name = "Editorial content (per site)"
	verbose_name_plural = "Editorial content (per site)"

	def get_fields(self, request, obj=None):
		# The article's own History button covers the Articles row only; edits
		# to a site's takeaways and summary (admin, API key or MCP) are recorded
		# on this row, whose history page is otherwise reachable by URL alone.
		fields = super().get_fields(request, obj)
		history_admin = self.admin_site._registry.get(self.model)
		if history_admin and history_admin.has_view_history_or_change_history_permission(request):
			fields = (*fields, "history_link")
		return fields

	@admin.display(description="History")
	def history_link(self, obj):
		if obj is None or not obj.pk:
			return "-"
		url = reverse(self.history_url_name, args=[obj.pk])
		return format_html('<a href="{}">Changes to this site\'s content</a>', url)

	@staticmethod
	def _user_sites(request):
		"""Sites the user may write to; every site for a superuser."""
		if request.user.is_superuser:
			return Site.objects.all().order_by("domain")
		user_orgs = get_user_organizations(request.user)
		return Site.objects.filter(
			organization_sites__organization_id__in=user_orgs
		).order_by("domain")

	def get_queryset(self, request):
		qs = super().get_queryset(request).select_related("site")
		if request.user.is_superuser:
			return qs
		return qs.filter(site__in=self._user_sites(request))

	def has_add_permission(self, request, obj=None):
		# The model permission first: the site restriction only narrows it.
		if not super().has_add_permission(request, obj):
			return False
		if request.user.is_superuser:
			return True
		return self._user_sites(request).exists()

	def _missing_site_ids(self, request, obj):
		"""Return user-sites that don't yet have a content row for this article."""
		if obj is None or not obj.pk:
			return []
		existing = set(obj.site_contents.values_list("site_id", flat=True))
		return [
			site_id
			for site_id in self._user_sites(request).values_list("pk", flat=True)
			if site_id not in existing
		]

	def get_extra(self, request, obj=None, **kwargs):
		if obj is None or not obj.pk:
			return 0
		if request.user.is_superuser:
			return 1
		return len(self._missing_site_ids(request, obj))

	def get_max_num(self, request, obj=None, **kwargs):
		if request.user.is_superuser:
			return None
		# Cap at the user's site count so they can't create rows for other sites.
		return self._user_sites(request).count()

	def get_formset(self, request, obj=None, **kwargs):
		formset_class = super().get_formset(request, obj, **kwargs)
		is_superuser = request.user.is_superuser
		allowed_sites = self._user_sites(request)
		extra_site_ids = [] if is_superuser else self._missing_site_ids(request, obj)

		class ScopedSiteContentFormSet(formset_class):
			def _construct_form(self, i, **form_kwargs):
				form = super()._construct_form(i, **form_kwargs)
				form.fields["site"].queryset = allowed_sites
				if form.instance.pk:
					# Existing row: lock the site so content can't be reassigned.
					form.fields["site"].disabled = True
				elif not is_superuser:
					# Extra row for staff: pre-fill and lock to their next missing site.
					extra_index = i - self.initial_form_count()
					if 0 <= extra_index < len(extra_site_ids):
						form.fields["site"].initial = extra_site_ids[extra_index]
						form.fields["site"].disabled = True
				return form

		return ScopedSiteContentFormSet


class PatentSiteContentInline(ArticleSiteContentInline):
	"""Per-site editorial content on the patent page. Everything but the model
	is the article inline's: staff see and edit only their organisations'
	sites, an existing row's site is locked, and each missing site gets one
	extra row. ``Patents.site_contents`` has the same name as the article's."""

	model = PatentSiteContent
	history_url_name = "admin:gregory_patentsitecontent_history"

	@staticmethod
	def _user_sites(request):
		"""The article inline's sites, narrowed to those with ``patents_enabled``
		on. Patents are shown (and the editor API reachable) only through such
		sites, so offering a content row for any other would store text that is
		never shown. Applies to superusers too; existing rows on other sites
		stay visible to them."""
		return ArticleSiteContentInline._user_sites(request).filter(
			customsetting__patents_enabled=True
		).distinct()


class TrialOrgContentInline(_BaseOrgContentInline):
	model = TrialOrgContent
	verbose_name = "Editorial content (per organisation)"
	verbose_name_plural = "Editorial content (per organisation)"


class _BaseCategoryAssignmentInline(TeamEditInlineMixin, admin.TabularInline):
	"""Category assignments on a content page (article, trial or patent).

	Scoped to the user's teams: staff can only pick their own teams'
	categories, and other teams' assignments, which shared content can carry,
	are hidden and left as they are on save. Subclasses set `model`.
	"""

	extra = 0
	autocomplete_fields = ["teamcategory"]
	verbose_name = "Category assignment"
	verbose_name_plural = "Category assignments"

	def formfield_for_foreignkey(self, db_field, request, **kwargs):
		"""Limit categories to the user's teams. The autocomplete endpoint only
		scopes to the organisation, and the field validates against its own
		queryset, so without this a staff member could post another team's
		category id."""
		if db_field.name == "teamcategory" and not request.user.is_superuser:
			kwargs["queryset"] = TeamCategory.objects.filter(
				team__in=user_team_ids(request.user)
			)
		return super().formfield_for_foreignkey(db_field, request, **kwargs)

	def get_queryset(self, request):
		"""Hide other teams' assignments. Shared content can carry them, and the
		scoped category field above would reject such a row, blocking every save
		of the page."""
		qs = (
			super()
			.get_queryset(request)
			.select_related("teamcategory", "teamcategory__team")
		)
		if request.user.is_superuser:
			return qs
		return qs.filter(teamcategory__team__in=user_team_ids(request.user))


class ArticleCategoryAssignmentInline(_BaseCategoryAssignmentInline):
	model = ArticleCategoryAssignment


class TrialCategoryAssignmentInline(_BaseCategoryAssignmentInline):
	model = TrialCategoryAssignment


class SourceActionForm(forms.Form):
	"""Form for the 'Add source to selected' / 'Remove source from selected' actions."""

	source = forms.ModelChoiceField(
		queryset=Sources.objects.none(),
		label="Source",
	)


class SourceBulkActionMixin:
	"""
	Admin mixin that adds 'Add source to selected…' and 'Remove source from
	selected…' bulk actions for models with a `sources` ManyToManyField
	(Articles, Trials).

	Subclasses must set `source_for_values` to the list of Sources.source_for
	values that are valid for their model (e.g. ["trials"]), and their model
	must have a `sources` M2M field to Sources with the default reverse
	accessor (`<model_name>_set`).
	"""

	source_for_values = []

	def _get_source_queryset(self, request):
		qs = Sources.objects.filter(source_for__in=self.source_for_values).order_by(
			"name"
		)
		if request.user.is_superuser:
			return qs
		return qs.filter(team__in=user_team_ids(request.user))

	def _source_bulk_action(self, request, queryset, *, action_name, verb):
		source_qs = self._get_source_queryset(request)

		if "apply" not in request.POST:
			form = SourceActionForm()
			form.fields["source"].queryset = source_qs
			return render(
				request,
				"admin/gregory/source_bulk_action_intermediate.html",
				{
					"title": f"{verb} source",
					"objects": queryset,
					"form": form,
					"action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
					"model_name": queryset.model._meta.verbose_name_plural,
					"action": action_name,
					"verb": verb,
				},
			)

		form = SourceActionForm(request.POST)
		form.fields["source"].queryset = source_qs

		if not form.is_valid():
			self.message_user(
				request, "Invalid form — please try again.", level=messages.ERROR
			)
			return

		source = form.cleaned_data["source"]
		model_plural = queryset.model._meta.verbose_name_plural

		# Add/remove from the forward (obj.sources) side, one object at a time,
		# inside a single transaction so a mid-loop failure (e.g. a signal or DB
		# error) can't leave a partially applied change across the selection.
		# `.only("pk").iterator()` avoids materializing every selected object in
		# memory at once. django-simple-history tracks `sources` via m2m_fields
		# on Articles/Trials' HistoricalRecords; the m2m_changed signal it relies
		# on carries whichever instance initiated the change, so adding via the
		# Sources reverse accessor (source.articles_set.add(...)) fires the
		# signal with a Sources instance, which has no `.history` manager and
		# breaks history recording.
		with transaction.atomic():
			pk_queryset = queryset.prefetch_related(None).only("pk")
			if action_name == "add_source_action":
				already_linked = queryset.filter(sources=source).count()
				for obj in pk_queryset.iterator():
					obj.sources.add(source)
				newly_linked = queryset.count() - already_linked
				self.message_user(
					request,
					f"Added '{source}' to {newly_linked} {model_plural} "
					f"({already_linked} already had it).",
				)
			else:
				linked = queryset.filter(sources=source).count()
				for obj in pk_queryset.iterator():
					obj.sources.remove(source)
				self.message_user(
					request, f"Removed '{source}' from {linked} {model_plural}."
				)

	@admin.action(permissions=["change"], description="Add source to selected…")
	def add_source_action(self, request, queryset):
		return self._source_bulk_action(
			request, queryset, action_name="add_source_action", verb="Add"
		)

	@admin.action(permissions=["change"], description="Remove source from selected…")
	def remove_source_action(self, request, queryset):
		return self._source_bulk_action(
			request, queryset, action_name="remove_source_action", verb="Remove"
		)


class RequestFormMixin:
	"""Pass the request to the admin form, so it can scope its field choices."""

	def get_form(self, request, obj=None, **kwargs):
		form_class = super().get_form(request, obj, **kwargs)

		class FormWithRequest(form_class):
			def __init__(self, *args, **form_kwargs):
				form_kwargs["request"] = request
				super().__init__(*args, **form_kwargs)

		return FormWithRequest


class TeamScopedRelationsFormMixin:
	"""Limit a form's sources, teams and subjects to the user's own teams.

	The field validates against its own queryset, so without this a staff member
	could pick, or post the id of, another team's row and attach the content to
	it. Adding another organisation's subject, for instance, publishes the
	content on that organisation's site.

	Content can be shared between teams and organisations, so it may already
	link other teams' rows. Those links are hidden from the field and kept on
	save, so saving the page never drops them. Superusers see and can change
	everything.
	"""

	# Form field -> lookup from the related model to its team's id.
	scoped_relations = {
		"sources": "team__id",
		"teams": "id",
		"subjects": "team__id",
	}

	def __init__(self, *args, **kwargs):
		self.request = kwargs.pop("request", None)
		super().__init__(*args, **kwargs)
		self._kept_relation_pks = {}
		if self.request is None or self.request.user.is_superuser:
			return
		team_ids = user_team_ids(self.request.user)
		for name, team_lookup in self.scoped_relations.items():
			field = self.fields.get(name)
			if field is None:
				continue
			in_scope = {f"{team_lookup}__in": team_ids}
			field.queryset = field.queryset.filter(**in_scope)
			if not self.instance.pk:
				continue
			kept = set(
				getattr(self.instance, name).exclude(**in_scope).values_list("pk", flat=True)
			)
			self._kept_relation_pks[name] = kept
			# A required field (teams, subjects) is already satisfied by the kept
			# rows, so the user needn't pick one of their own just to save.
			if kept:
				field.required = False
			# Leave the kept rows out of the initial value too, so an untouched
			# field doesn't show up as changed.
			if name in self.initial:
				self.initial[name] = [
					obj for obj in self.initial[name] if getattr(obj, "pk", obj) not in kept
				]

	def clean(self):
		cleaned_data = super().clean()
		for name, kept in self._kept_relation_pks.items():
			if kept and cleaned_data.get(name) is not None:
				chosen = set(cleaned_data[name].values_list("pk", flat=True))
				cleaned_data[name] = self.fields[name].queryset.model.objects.filter(
					pk__in=chosen | kept
				)
		return cleaned_data


SOURCES_HELP_TEXT = (
	"Tick the sources this record came from. Groups with a linked source start open."
)


def grouped_source_choices(queryset):
	"""``queryset``'s sources grouped by team, then subject, for
	GroupedSourceCheckboxSelectMultiple. One query.

	Teams and subjects without a name sort last; ordering on the ids as well
	keeps two teams (or subjects) with the same name in separate groups.
	"""
	rows = queryset.select_related("team", "subject").only(
		"pk", "name", "team_id", "subject_id", "team__name", "subject__subject_name"
	).order_by(
		F("team__name").asc(nulls_last=True),
		"team_id",
		F("subject__subject_name").asc(nulls_last=True),
		"subject_id",
		"name",
	)
	groups = []
	for _key, items in groupby(rows, key=lambda source: (source.team_id, source.subject_id)):
		items = list(items)
		team, subject = items[0].team, items[0].subject
		label = (
			f"{team.name if team else 'No team'} · "
			f"{subject.subject_name if subject else 'No subject'}"
		)
		groups.append((label, [(source.pk, str(source)) for source in items]))
	return groups


class GroupedSourcesFormMixin:
	"""Show ``sources`` as checkboxes grouped by team and subject.

	List it before TeamScopedRelationsFormMixin: the choices are built from
	the queryset that mixin has already narrowed to the user's teams, so other
	teams' sources (and the links to them it keeps) never render. Validation
	still runs on the queryset. Replacing the widget also drops the admin's
	add/change icons, whose popup can't add to a checkbox list, and the
	"Hold down Control" help text the admin gave the select.

	Articles and trials only: patents keep filter_horizontal.
	"""

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		field = self.fields.get("sources")
		if field is None:
			# Read-only for this user: Django renders the plain list.
			return
		field.widget = GroupedSourceCheckboxSelectMultiple()
		field.widget.is_required = field.required
		field.widget.choices = grouped_source_choices(field.queryset)
		# Rebuild the help text without the admin's Ctrl message, keeping any
		# the form or model gives the field.
		own_help = (self._meta.help_texts or {}).get("sources") or self._meta.model._meta.get_field(
			"sources"
		).help_text
		field.help_text = f"{own_help} {SOURCES_HELP_TEXT}" if own_help else SOURCES_HELP_TEXT


class ArticleAdminForm(GroupedSourcesFormMixin, TeamScopedRelationsFormMixin, forms.ModelForm):
	ml_predictions_display = MLPredictionsField(required=False)

	class Meta:
		model = Articles
		fields = "__all__"
		widgets = {
			"ml_predictions": MLPredictionsWidget(),
		}
		labels = {
			"link": "Article URL (canonical)",
			"links": "All source URLs",
		}
		help_texts = {
			"link": (
				"First URL seen for this article; stable after first import. "
				'Corresponds to "link" in the API response.'
			),
			"links": (
				'All known URLs for this article, keyed by registry slug (e.g. "ctgov") '
				"for known registries or by hostname otherwise. "
				"Managed automatically — do not edit. "
				'Corresponds to "links" in the API response.'
			),
		}

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)

		if self.instance and self.instance.pk:
			self.fields[
				"ml_predictions_display"
			].initial = self.instance.ml_predictions_detail.all()


class DoiAssignedFilter(admin.SimpleListFilter):
	"""Filter articles by whether they carry a DOI (articles-missing-doi audit)."""

	title = "DOI assigned"
	parameter_name = "doi_assigned"

	def lookups(self, request, model_admin):
		return (
			("yes", "Yes"),
			("no", "No"),
		)

	def queryset(self, request, queryset):
		if self.value() == "no":
			return queryset.filter(Q(doi__isnull=True) | Q(doi=""))
		if self.value() == "yes":
			return queryset.exclude(Q(doi__isnull=True) | Q(doi=""))
		return queryset


class ReadOnlyInlineMixin:
	"""Inline that only displays rows (PubMed data is managed by ingest)."""

	extra = 0
	can_delete = False

	def has_add_permission(self, request, obj=None):
		return False

	def has_change_permission(self, request, obj=None):
		return False

	def has_delete_permission(self, request, obj=None):
		return False


class ArticlePublicationTypeInline(ReadOnlyInlineMixin, admin.TabularInline):
	model = Articles.publication_types.through
	verbose_name = "publication type"
	verbose_name_plural = "PubMed publication types"
	fields = ("publication_type_name",)
	readonly_fields = ("publication_type_name",)

	def get_queryset(self, request):
		return super().get_queryset(request).select_related("publicationtype")

	@admin.display(description="Publication type")
	def publication_type_name(self, obj):
		return obj.publicationtype.name


class ArticleMeshHeadingInline(ReadOnlyInlineMixin, admin.TabularInline):
	model = ArticleMeshHeading
	verbose_name_plural = "MeSH headings"
	fields = ("descriptor", "qualifier", "major_topic", "auto_indexed")
	readonly_fields = fields

	def get_queryset(self, request):
		return (
			super()
			.get_queryset(request)
			.select_related("descriptor", "qualifier")
			.order_by("id")
		)


class ArticleAdmin(
	TeamEditMixin,
	SharedFieldsReadOnlyMixin,
	OrganizationFilterMixin,
	SourceBulkActionMixin,
	RequestFormMixin,
	OrgScopedHistoryMixin,
	SimpleHistoryAdmin,
):
	form = ArticleAdminForm
	source_for_values = ["science paper", "news article"]
	actions = ["add_source_action", "remove_source_action"]
	inlines = [
		ArticleSiteContentInline,
		ArticleSubjectRelevanceInline,
		ArticleTrialReferenceInline,
		ArticleTrialLinkAddInline,
		ArticleCategoryAssignmentInline,
		ArticlePublicationTypeInline,
		ArticleMeshHeadingInline,
	]
	fieldsets = (
		(
			"Article Information",
			{
				"fields": (
					"title",
					"link",
					"links",
					"doi",
					"summary",
					"teams",
					"subjects",
					"sources",
					"published_date",
					"discovery_date",
					"authors",
					"entities",
					"kind",
					"access",
					"pdf_link",
					"publisher",
					"container_title",
					"crossref_check",
					"retracted",
					"crossref_retraction_check",
					"crossref_refresh_button",
				),
				"description": "This section contains general information about the article",
			},
		),
		(
			"PubMed",
			{
				"fields": (
					"pmid_link",
					"pmcid",
					"pubmed_status",
					"pubmed_checked_at",
					"language",
					"keywords",
				),
				"description": "Read-only: filled from PubMed's record by the PubMed source and the PubMed refresh.",
			},
		),
		(
			"Machine Learning Relevancy Predictions per Subject",
			{
				"fields": ("ml_predictions_display",),
				"description": "Grouping machine learning prediction indicators",
				"classes": ("ml-predictions-section",),
			},
		),
	)
	list_display = ["article_id", "title", "discovery_date", "display_sources"]
	ordering = ["-discovery_date"]

	@admin.display(description="Sources")
	def display_sources(self, obj):
		"""Display sources as comma-separated list."""
		return ", ".join([source.name for source in obj.sources.all()])

	def get_queryset(self, request):
		"""Optimize queryset with prefetch for sources."""
		qs = super().get_queryset(request)
		return qs.prefetch_related("sources")

	def get_fieldsets(self, request, obj=None):
		fieldsets = super().get_fieldsets(request, obj)
		if request.user.is_superuser:
			# Lab data is superuser-only.
			return [*fieldsets, ("Lab", {"fields": ("lab_line",)})]
		# The CrossRef refresh is superuser-only (see crossref_refresh_view).
		return [
			(name, {**opts, "fields": tuple(f for f in opts["fields"] if f != "crossref_refresh_button")})
			for name, opts in fieldsets
		]

	def crossref_refresh_button(self, obj):
		if not obj.pk:
			return "-"
		if not obj.doi:
			return "Article has no DOI — nothing to look up."
		url = reverse("admin:gregory_articles_crossref_refresh", args=[obj.pk])
		return format_html(
			'<a class="button" href="{}">Refresh from CrossRef</a>', url
		)

	crossref_refresh_button.short_description = "Refresh from CrossRef"

	@admin.display(description="Lab of the last author")
	def lab_line(self, obj):
		return article_lab_line(obj)

	@admin.display(description="PMID")
	def pmid_link(self, obj):
		if not obj.pmid:
			return "-"
		return format_html(
			'<a href="https://pubmed.ncbi.nlm.nih.gov/{pmid}/" target="_blank" rel="noopener">{pmid}</a>',
			pmid=obj.pmid,
		)

	readonly_fields = [
		"entities",
		"discovery_date",
		"links",
		"crossref_refresh_button",
		"pmid_link",
		"pmcid",
		"pubmed_status",
		"pubmed_checked_at",
		"language",
		"keywords",
		"lab_line",
	]
	search_fields = ["article_id", "title", "doi", "pmid"]
	list_filter = [
		ArticleOrganizationFilter,
		SiteScopeFilter,
		UnpublishedContentFilter,
		("teams", OrganizationRestrictedFieldListFilter),
		("subjects", OrganizationRestrictedFieldListFilter),
		("sources", OrganizationRestrictedFieldListFilter),
		DoiAssignedFilter,
	]
	raw_id_fields = ("authors",)

	def get_urls(self):
		from django.urls import path
		from .admin_views import (
			article_review_status_view,
			update_article_relevance_ajax,
			add_article_by_doi_view,
		)

		urls = super().get_urls()
		custom_urls = [
			path(
				"review-status/",
				self.admin_site.admin_view(article_review_status_view),
				name="article_review_status",
			),
			path(
				"update-article-relevance/",
				self.admin_site.admin_view(update_article_relevance_ajax),
				name="update_article_relevance",
			),
			path(
				"add-by-doi/",
				self.admin_site.admin_view(add_article_by_doi_view),
				name="article_add_by_doi",
			),
			path(
				"<int:article_id>/crossref-refresh/",
				self.admin_site.admin_view(self.crossref_refresh_view),
				name="gregory_articles_crossref_refresh",
			),
		]
		return custom_urls + urls

	def crossref_refresh_view(self, request, article_id):
		"""Diff the article's CrossRef+Unpaywall metadata against what we hold
		and let the user apply only the rows they tick.

		GET fetches CrossRef (read-only — nothing is written) and renders the
		diff/selection page. POST applies only the ticked rows using the exact
		values shown on that page — round-tripped through a signed payload
		rather than a second CrossRef fetch — so what gets applied always
		matches what was displayed.
		"""
		from django.core import signing
		from gregory.services.crossref_refresh import (
			apply_crossref_diff,
			build_crossref_diff,
		)

		article = self.get_object(request, article_id)
		if article is None:
			self.message_user(request, "Article not found.", level=messages.ERROR)
			return redirect("admin:gregory_articles_changelist")

		# Applying CrossRef's values rewrites the shared record (title, dates,
		# publisher, ...), which only superusers change (SharedFieldsReadOnlyMixin).
		if not request.user.is_superuser or not self.has_change_permission(request, article):
			raise PermissionDenied

		change_url = reverse("admin:gregory_articles_change", args=[article_id])

		if not article.doi:
			self.message_user(
				request, "This article has no DOI.", level=messages.ERROR
			)
			return redirect(change_url)

		salt = "gregory.admin.crossref_refresh"

		if request.method == "POST":
			try:
				payload = signing.loads(
					request.POST.get("payload", ""), salt=salt, max_age=900
				)
			except signing.BadSignature:
				self.message_user(
					request,
					"This review has expired or was tampered with. Please try again.",
					level=messages.ERROR,
				)
				return redirect(change_url)

			if payload.get("article_id") != article.pk:
				self.message_user(
					request,
					"This review does not match this article.",
					level=messages.ERROR,
				)
				return redirect(change_url)

			selected_fields = {
				row["field"]: row["raw"]
				for i, row in enumerate(payload.get("fields", []))
				if f"field_{i}" in request.POST
			}
			selected_authors = [
				row
				for i, row in enumerate(payload.get("authors", []))
				if f"author_{i}" in request.POST
			]

			if not selected_fields and not selected_authors:
				self.message_user(request, "Nothing was selected to apply.")
				return redirect(change_url)

			result = apply_crossref_diff(article, selected_fields, selected_authors)

			summary_parts = []
			if result.updated_fields:
				summary_parts.append(f"updated {', '.join(result.updated_fields)}")
			if result.authors_added:
				summary_parts.append(f"added {len(result.authors_added)} author(s)")
			if result.authors_removed:
				summary_parts.append(f"removed {len(result.authors_removed)} author(s)")
			self.message_user(
				request, "CrossRef refresh applied: " + "; ".join(summary_parts) + "."
			)

			log_parts = []
			if result.updated_fields:
				log_parts.append(f"Updated fields: {', '.join(result.updated_fields)}.")
			if result.authors_added:
				log_parts.append(f"Added authors: {', '.join(result.authors_added)}.")
			if result.authors_removed:
				log_parts.append(f"Removed authors: {', '.join(result.authors_removed)}.")
			if log_parts:
				self.log_change(request, article, " ".join(log_parts))

			return redirect(change_url)

		diff = build_crossref_diff(article)

		if diff.fetch_error:
			self.message_user(
				request,
				f"Could not refresh from CrossRef: {diff.fetch_error}",
				level=messages.ERROR,
			)
			return redirect(change_url)

		if not diff.fields and not diff.authors:
			self.message_user(request, "No changes found from CrossRef.")
			return redirect(change_url)

		payload = {
			"article_id": article.pk,
			"fields": [{"field": fd.field, "raw": fd.raw} for fd in diff.fields],
			"authors": [{"action": ad.action, "raw": ad.raw} for ad in diff.authors],
		}
		# compress=True: `summary` can be a large TextField, and this payload
		# round-trips through both the rendered HTML and the POST body.
		# signing.loads() below decodes it transparently either way.
		signed_payload = signing.dumps(payload, salt=salt, compress=True)

		return render(
			request,
			"admin/gregory/articles/crossref_refresh.html",
			{
				"title": f"Refresh {article} from CrossRef",
				"article": article,
				"diff": diff,
				"signed_payload": signed_payload,
				"opts": self.model._meta,
			},
		)

	def changelist_view(self, request, extra_context=None):
		"""Override changelist view to add buttons above the article list"""
		extra_context = extra_context or {}
		extra_context["review_status_url"] = reverse("admin:article_review_status")
		extra_context["add_by_doi_url"] = reverse("admin:article_add_by_doi")
		return super().changelist_view(request, extra_context=extra_context)

	class Media:
		css = {
			"all": ["admin/css/ml_predictions.css"],
		}


# Words too common in sponsor names to find a duplicate by on their own.
_DUPLICATE_SEARCH_SKIP = {
	"a", "and", "the", "of", "de", "du", "des", "del", "della", "di", "der", "la", "le",
	"university", "universite", "universitat", "universidad", "universita", "universiteit",
	"hospital", "hopital", "hopitaux", "institute", "institut", "instituto", "istituto",
	"national", "centre", "center", "centro", "medical", "clinical", "foundation",
	"fundacion", "fondazione", "research", "group", "st", "saint",
}


def sponsor_duplicate_search_terms(name: str) -> str:
	"""Search text for the Sponsors list that should bring up a sponsor's other
	spellings: its first distinctive word, or its first two when that word is short
	("AC Immune S.A." -> "ac immune", "University of Oxford" -> "oxford"). Admin
	search ANDs the words, each matched as a substring of the name or an alias."""
	key = normalize_sponsor_key(name)
	if not key:
		return ""
	# One-letter words match nearly every sponsor, so they never make a search.
	tokens = [t for t in _strip_legal_suffixes(key).split(" ") if len(t) >= 2]
	distinctive = [t for t in tokens if t not in _DUPLICATE_SEARCH_SKIP]
	if not distinctive:
		return " ".join(tokens[:2])
	if len(distinctive[0]) >= 4:
		return distinctive[0]
	return " ".join(distinctive[:2])


class SponsorAdmin(RecordDatesAdminMixin, admin.ModelAdmin):
	"""To merge two spellings of one sponsor: search the list, tick exactly the two
	rows and run "Propose the 2 selected sponsors as a merge pair", then merge the pair
	from Sponsor merge candidates. A pair is always two sponsors, so separate groups
	can't get mixed up; see docs/sponsor-merging.md."""

	list_display = ["name", "sponsor_type", "sponsor_type_source", "trial_count"]
	list_filter = ["sponsor_type", "sponsor_type_source"]
	search_fields = ["name", "aliases__raw_sample"]
	readonly_fields = ["slug", "merge_review"]
	inlines = [SponsorAliasInline]
	actions = ["propose_merge_action"]

	def get_queryset(self, request):
		return super().get_queryset(request).annotate(trial_count=models.Count("trials"))

	def trial_count(self, obj):
		return obj.trial_count

	trial_count.admin_order_field = "trial_count"
	trial_count.short_description = "Trials"

	@admin.display(description="Merging")
	def merge_review(self, obj):
		"""Pending merge pairs this sponsor is in, plus a link to the Sponsors list
		searched for its likely other spellings."""
		if obj is None or not obj.pk:
			return "-"
		pending = (
			SponsorMergeCandidate.objects.filter(
				Q(sponsor_a=obj) | Q(sponsor_b=obj),
				status=SponsorMergeCandidateStatus.PENDING,
			)
			.select_related("sponsor_a", "sponsor_b")
			.order_by("pk")
		)
		queue_url = reverse("admin:gregory_sponsormergecandidate_changelist")
		rows = []
		for candidate in pending:
			other = candidate.sponsor_b if candidate.sponsor_a_id == obj.pk else candidate.sponsor_a
			if other is None:
				continue
			rows.append(
				(
					reverse("admin:gregory_sponsor_change", args=[other.pk]),
					other.name,
					other.pk,
					candidate.get_basis_display().lower(),
				)
			)
		parts = []
		if rows:
			parts.append(
				format_html(
					'Waiting for review in <a href="{}?status__exact=pending&amp;q={}">Sponsor merge candidates</a>, paired with:<ul>{}</ul>',
					queue_url,
					quote_plus(obj.name),
					format_html_join(
						"",
						'<li><a href="{}">{}</a> (id {}, {})</li>',
						rows,
					),
				)
			)
		else:
			parts.append(format_html("{}", "Not in any pair waiting for review."))
		terms = sponsor_duplicate_search_terms(obj.name)
		if terms:
			list_url = reverse("admin:gregory_sponsor_changelist")
			parts.append(
				format_html(
					'<a href="{}?q={}">Look for other spellings</a> ("{}"). '
					"To propose a merge, tick exactly this sponsor and one other in the list, "
					"then run <em>Propose the 2 selected sponsors as a merge pair</em>.",
					list_url,
					quote_plus(terms),
					terms,
				)
			)
		return format_html_join("", "<p>{}</p>", ((part,) for part in parts))

	def has_propose_merge_permission(self, request):
		return request.user.has_perm("gregory.add_sponsormergecandidate")

	@admin.action(
		permissions=["propose_merge"],
		description="Propose the 2 selected sponsors as a merge pair",
	)
	def propose_merge_action(self, request, queryset):
		"""Queue exactly two sponsors as one SponsorMergeCandidate for review. Refuses
		any other number, so ticking four sponsors can never become one group or the
		wrong two pairs. Nothing is merged here."""
		sponsors = list(queryset.order_by("pk")[:3])
		if len(sponsors) != 2:
			self.message_user(
				request,
				f"Select exactly 2 sponsors ({'more than 2' if len(sponsors) > 2 else len(sponsors)} selected). "
				"A merge pair is always two sponsors; to merge three spellings, "
				"propose two pairs that share one sponsor.",
				level=messages.ERROR,
			)
			return None
		a, b = sponsors
		queue_url = reverse("admin:gregory_sponsormergecandidate_changelist")
		candidate, created = SponsorMergeCandidate.objects.get_or_create(
			sponsor_a=a,
			sponsor_b=b,
			defaults={"basis": SponsorMergeCandidateBasis.MANUAL, "shared_key": ""},
		)
		if created:
			outcome = "Queued for review"
		elif candidate.status == SponsorMergeCandidateStatus.DISMISSED:
			# Someone is overriding a dismissal on purpose: record it as their proposal.
			candidate.status = SponsorMergeCandidateStatus.PENDING
			candidate.decided_at = None
			candidate.basis = SponsorMergeCandidateBasis.MANUAL
			candidate.save(update_fields=["status", "decided_at", "basis"])
			outcome = "Reopened as proposed by hand (it had been dismissed)"
		else:
			outcome = "Already waiting for review"
		self.message_user(
			request,
			format_html(
				'{}: "{}" (id {}) and "{}" (id {}). Merge or dismiss it in '
				'<a href="{}?status__exact=pending">Sponsor merge candidates</a>.',
				outcome,
				a.name,
				a.pk,
				b.name,
				b.pk,
				queue_url,
			),
			level=messages.SUCCESS if created else messages.INFO,
		)
		return None


class SponsorMergeCandidateAdmin(admin.ModelAdmin):
	"""Review queue for gregory.management.commands.find_sponsor_merge_candidates and
	for pairs proposed by hand from the Sponsors list. Defaults to status=pending; "Dismiss" is the expected action for most containment
	pairs (see SPONSOR-SURFACE-PLAN.md PR D2 — Aalborg University vs Aalborg University
	Hospital are genuinely different entities)."""

	list_display = [
		"sponsor_a_display",
		"sponsor_b_display",
		"keeps_display",
		"basis",
		"shared_key",
		"status",
	]
	list_filter = ["status", "basis"]
	search_fields = ["sponsor_a__name", "sponsor_b__name", "absorbed_sponsor_name"]
	actions = ["merge_action", "dismiss_action"]
	# A pair is only ever created by the command or SponsorAdmin's propose action, and
	# never re-pointed by hand: editing sponsor_a/sponsor_b here could silently turn a
	# reviewed pair into a different one.
	readonly_fields = [
		"sponsor_a",
		"sponsor_b",
		"basis",
		"shared_key",
		"status",
		"absorbed_sponsor_name",
		"created_at",
		"decided_at",
	]

	def has_add_permission(self, request):
		return False

	def changelist_view(self, request, extra_context=None):
		# `status` has `choices=`, so Django's admin renders it with ChoicesFieldListFilter,
		# whose query param is "status__exact" — not the bare field name. Defaulting the
		# bare "status" key here (as if it were an AllValuesFieldListFilter) leaves it
		# stuck in every link the sidebar filter subsequently builds, alongside its own
		# "status__exact": e.g. clicking "Merged" would produce
		# "?status=pending&status__exact=merged", which is a contradictory AND filter on
		# the same field and returns zero rows for every option except Pending.
		if "status__exact" not in request.GET and "status" not in request.GET:
			query = request.GET.copy()
			query["status__exact"] = SponsorMergeCandidateStatus.PENDING
			request.GET = query
			request.META["QUERY_STRING"] = request.GET.urlencode()
		return super().changelist_view(request, extra_context)

	def get_queryset(self, request):
		return (
			super()
			.get_queryset(request)
			.select_related("sponsor_a", "sponsor_b")
			.annotate(
				sponsor_a_trials_count=models.Count("sponsor_a__trials", distinct=True),
				sponsor_b_trials_count=models.Count("sponsor_b__trials", distinct=True),
			)
		)

	def sponsor_a_display(self, obj):
		# None once this side has been merged away (SET_NULL) — see the model docstring.
		if obj.sponsor_a is None:
			return f"(merged away: {obj.absorbed_sponsor_name})"
		return f"{obj.sponsor_a.name} ({obj.sponsor_a_trials_count} trials)"

	sponsor_a_display.short_description = "Sponsor A"
	sponsor_a_display.admin_order_field = "sponsor_a__name"

	def sponsor_b_display(self, obj):
		if obj.sponsor_b is None:
			return f"(merged away: {obj.absorbed_sponsor_name})"
		return f"{obj.sponsor_b.name} ({obj.sponsor_b_trials_count} trials)"

	sponsor_b_display.short_description = "Sponsor B"
	sponsor_b_display.admin_order_field = "sponsor_b__name"

	@staticmethod
	def _survivor_first(a: Sponsor, b: Sponsor, a_trials: int, b_trials: int) -> tuple:
		"""Curated sponsor wins if exactly one side is curated; otherwise the side with
		more trials wins (ties to sponsor_a). Same priority as
		recompute_sponsor_alias_keys._pick_survivor, specialised for a two-way pair."""
		a_curated = a.sponsor_type_source == "curated"
		b_curated = b.sponsor_type_source == "curated"
		if a_curated != b_curated:
			return (a, b) if a_curated else (b, a)
		return (a, b) if a_trials >= b_trials else (b, a)

	def _pick_target(self, a: Sponsor, b: Sponsor) -> tuple:
		return self._survivor_first(a, b, a.trials.count(), b.trials.count())

	@admin.display(description="Merge keeps")
	def keeps_display(self, obj):
		"""The sponsor "Merge" would keep (the other is folded into it and deleted).
		Holds because merge_action refuses to merge pairs that share a sponsor in one
		run; after a merge, a swept pair shows its new sponsor on the next page load."""
		if (
			obj.status != SponsorMergeCandidateStatus.PENDING
			or obj.sponsor_a is None
			or obj.sponsor_b is None
		):
			return "-"
		target, _other = self._survivor_first(
			obj.sponsor_a, obj.sponsor_b, obj.sponsor_a_trials_count, obj.sponsor_b_trials_count
		)
		return target.name

	def _sweep_pending_candidates(self, absorbed: Sponsor, survivor: Sponsor, exclude_pk):
		"""Other pending candidates referencing the sponsor about to be absorbed: repoint
		them onto the survivor unless that would duplicate an existing pair (any status),
		in which case just drop the now-redundant row."""
		referencing = SponsorMergeCandidate.objects.filter(
			Q(sponsor_a_id=absorbed.pk) | Q(sponsor_b_id=absorbed.pk),
			status=SponsorMergeCandidateStatus.PENDING,
		).exclude(pk=exclude_pk)
		for candidate in referencing:
			other_id = (
				candidate.sponsor_b_id
				if candidate.sponsor_a_id == absorbed.pk
				else candidate.sponsor_a_id
			)
			if other_id == survivor.pk:
				candidate.delete()
				continue
			a_id, b_id = sorted([survivor.pk, other_id])
			duplicate = (
				SponsorMergeCandidate.objects.filter(sponsor_a_id=a_id, sponsor_b_id=b_id)
				.exclude(pk=candidate.pk)
				.exists()
			)
			if duplicate:
				candidate.delete()
			else:
				candidate.sponsor_a_id = a_id
				candidate.sponsor_b_id = b_id
				candidate.save(update_fields=["sponsor_a", "sponsor_b"])

	def has_merge_permission(self, request):
		# Merging deletes a sponsor and repoints its trials in every
		# organisation, so it needs change and delete on sponsors themselves,
		# not just on this review queue.
		return request.user.has_perms(["gregory.change_sponsor", "gregory.delete_sponsor"])

	@staticmethod
	def _linked_sponsor_names(candidates) -> list[str]:
		"""Names of sponsors that appear in more than one of `candidates`."""
		seen, linked = {}, {}
		for candidate in candidates:
			for sponsor in (candidate.sponsor_a, candidate.sponsor_b):
				if sponsor is None:
					continue
				if sponsor.pk in seen:
					linked[sponsor.pk] = sponsor.name
				seen[sponsor.pk] = sponsor.name
		return sorted(linked.values())

	@admin.action(permissions=["merge"], description="Merge (into curated/larger)")
	def merge_action(self, request, queryset):
		"""Merge each selected pending pair on its own.

		Pairs that share a sponsor (A+B and A+C) are refused as a batch: merging one
		changes the other, so "Merge keeps" would no longer say what happens, and the
		sweep can delete a selected pair as redundant. Merge them one run at a time."""
		pending = list(
			queryset.filter(status=SponsorMergeCandidateStatus.PENDING).select_related(
				"sponsor_a", "sponsor_b"
			)
		)
		linked = self._linked_sponsor_names(pending)
		if linked:
			self.message_user(
				request,
				"Nothing merged: these sponsors are in more than one selected pair: "
				f"{'; '.join(linked)}. Merge pairs that share a sponsor one at a time, "
				"so each merge keeps what the Merge keeps column shows.",
				level=messages.ERROR,
			)
			return None
		merged = skipped = 0
		for candidate in pending:
			# Re-read: another request may have merged, dismissed or swept this pair
			# since the page was loaded.
			try:
				candidate.refresh_from_db()
			except SponsorMergeCandidate.DoesNotExist:
				skipped += 1
				continue
			if (
				candidate.status != SponsorMergeCandidateStatus.PENDING
				or candidate.sponsor_a is None
				or candidate.sponsor_b is None
			):
				skipped += 1
				continue
			with transaction.atomic():
				self._merge_candidate(candidate)
			merged += 1
		message = f"Merged {merged} candidate pair(s)."
		if skipped:
			message += f" Skipped {skipped} that had changed since the page was loaded."
		self.message_user(request, message)
		return None

	def _merge_candidate(self, candidate):
		target, other = self._pick_target(candidate.sponsor_a, candidate.sponsor_b)

		self._sweep_pending_candidates(other, target, exclude_pk=candidate.pk)

		# Snapshot the absorbed side's name for the audit trail, then just mark this
		# row merged and leave sponsor_a/sponsor_b as-is: merge_sponsors() below
		# deletes `other`, and since the FK is on_delete=SET_NULL (not CASCADE — see
		# the model docstring), Django's own deletion collector clears whichever of
		# sponsor_a/sponsor_b pointed at `other` automatically. Manually repointing
		# it to `target` here would make both columns equal `target`, turning this
		# row into a nonsensical (target, target) self-pair and losing which sponsor
		# was actually absorbed.
		candidate.absorbed_sponsor_name = other.name
		candidate.status = SponsorMergeCandidateStatus.MERGED
		candidate.decided_at = timezone.now()
		candidate.save(update_fields=["absorbed_sponsor_name", "status", "decided_at"])

		merge_sponsors(target, [other])

	@admin.action(permissions=["change"], description="Dismiss")
	def dismiss_action(self, request, queryset):
		updated = queryset.filter(status=SponsorMergeCandidateStatus.PENDING).update(
			status=SponsorMergeCandidateStatus.DISMISSED, decided_at=timezone.now()
		)
		self.message_user(request, f"Dismissed {updated} candidate pair(s).")


class TrialAdminForm(GroupedSourcesFormMixin, TeamScopedRelationsFormMixin, forms.ModelForm):
	"""Adds plain-language labels and help text for fields that use clinical-trial jargon."""

	class Meta:
		model = Trials
		fields = "__all__"
		labels = {
			# Titles & identity
			"title": "Public title",
			"scientific_title": "Scientific title",
			"acronym": "Study acronym",
			"link": "Registry web page (canonical)",
			"links": "All registry URLs",
			"identifiers": "Trial IDs",
			"internal_number": "Registry internal number",
			"secondary_id": "Other IDs",
			# Dates & registry metadata
			"published_date": "Headline date",
			"date_registration": "Registration date",
			"date_enrollement": "Enrolment start date",
			"last_refreshed_on": "Registry last updated on",
			"export_date": "Exported from registry on",
			"source_register": "Source registry",
			"other_records": "Listed in other registries?",
			"prospective_registration": "Registered before it started?",
			# Study details
			"study_type": "Study type",
			# Not a form field (editable=False) — the label is used by the XLSX
			# export glossary, which reads TrialAdminForm.Meta.labels directly.
			"study_type_normalized": "Study type (normalized)",
			"study_design": "Study design",
			"phase": "Trial phase",
			# Not a form field (editable=False) — the label is used by the XLSX
			# export glossary, which reads TrialAdminForm.Meta.labels directly.
			"phase_normalized": "Trial phase (normalized)",
			"recruitment_status": "Recruitment status",
			# Not a form field (editable=False) — the label is used by the XLSX
			# export glossary, which reads TrialAdminForm.Meta.labels directly.
			"recruitment_status_normalized": "Recruitment status (normalized)",
			"target_size": "Target enrolment",
			"countries": "Countries (raw, legacy)",
			# Not a form field (editable) but not editable=False either — kept out of the
			# form via readonly_fields, same rationale as phase_normalized above.
			"countries_by_source": "Countries by source",
			# Not a form field (editable=False) — the label is used by the XLSX
			# export glossary, which reads TrialAdminForm.Meta.labels directly.
			"regions_normalized": "Regions (normalized)",
			# Conditions & interventions
			"condition": "Health condition",
			"intervention": "Intervention",
			"primary_outcome": "Primary outcome",
			"secondary_outcome": "Secondary outcomes",
			# Eligibility
			"inclusion_criteria": "Who can take part (inclusion)",
			"exclusion_criteria": "Who cannot take part (exclusion)",
			"inclusion_agemin": "Minimum age",
			"inclusion_agemax": "Maximum age",
			"inclusion_gender": "Eligible sex / gender",
			# Not a form field (editable=False) — the label is used by the XLSX
			# export glossary, which reads TrialAdminForm.Meta.labels directly.
			"inclusion_gender_normalized": "Eligible sex (normalized)",
			# Sponsors & contacts
			"primary_sponsor": "Main sponsor",
			"secondary_sponsor": "Co-sponsors",
			"source_support": "Funding source",
			"contact_firstname": "Contact first name",
			"contact_lastname": "Contact last name",
			"contact_address": "Contact address",
			"contact_email": "Contact email",
			"contact_tel": "Contact phone",
			"contact_affiliation": "Contact organisation",
			# Ethics review
			"ethics_review_status": "Ethics approval status",
			"ethics_review_approval_date": "Ethics approval date",
			"ethics_review_contact_name": "Ethics committee contact",
			"ethics_review_contact_address": "Ethics contact address",
			"ethics_review_contact_phone": "Ethics contact phone",
			"ethics_review_contact_email": "Ethics contact email",
			# Results
			"results_posted": "Results posted?",
			"results_date_completed": "Results completion date",
			"results_url_link": "Results link",
			"results_yes_no": "Results available?",
			"results_ipd_plan": "Plans to share participant data?",
			"results_ipd_description": "Data-sharing details",
		}
		help_texts = {
			# Titles & identity
			"title": "The plain-language title of the trial, intended for the general public. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"scientific_title": "The technical title of the trial, written using medical terminology. Sources: WHO ICTRP, ClinicalTrials.gov.",
			"acronym": "Short nickname or abbreviation for the trial (e.g. “IMPACT-MS”). Source: WHO ICTRP.",
			"link": (
				'The canonical registry URL for this trial - the first registry URL discovered, kept for good. Exposed as "link" in the API response and on the frontend. Managed automatically by importers; edit only to correct an incorrect URL. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.'
			),
			"links": (
				'All known registry URLs for this trial, keyed by registry slug (e.g. {"ctgov": "https://clinicaltrials.gov/...", "ctis": "https://euclinicaltrials.eu/..."}). Populated and merged automatically by importers - do not edit manually. Exposed as "links" in the API response.'
			),
			"identifiers": "Registry identifiers for this trial (e.g. NCT, ChiCTR, or EUCTR numbers). Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"internal_number": "Internal record number assigned by the source registry. Rarely meaningful to patients. Source: WHO ICTRP.",
			"secondary_id": "Additional identifiers used by other registries or by the sponsor. Sources: WHO ICTRP, ClinicalTrials.gov.",
			# Dates & registry metadata
			"published_date": "The trial’s headline date — its exact meaning depends on the source: WHO ICTRP uses the “Date of registration”, ClinicalTrials.gov uses the study start date, and EU CTIS feeds use the date the trial was listed in the feed. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"date_registration": "The date the trial was registered with its registry, where the source provides one: from the WHO ICTRP “Date of registration” (mirrored into the headline date above) or the ClinicalTrials.gov “first submitted” date. Not available for EU CTIS trials. Sources: WHO ICTRP, ClinicalTrials.gov.",
			"date_enrollement": "Date the first participant was (or is expected to be) enrolled. Source: WHO ICTRP.",
			"last_refreshed_on": "Date the source registry last updated this record. Source: WHO ICTRP.",
			"export_date": "Date this record was exported from the WHO ICTRP database. Source: WHO ICTRP.",
			"source_register": "The registry this record came from (e.g. ClinicalTrials.gov, ChiCTR, EU-CTR). Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"other_records": "Whether the same trial is also registered in other registries. Source: WHO ICTRP.",
			"prospective_registration": "“Yes” means the trial was listed in a public registry before it enrolled any participants — the recommended practice. “No” means it was registered afterwards. Source: WHO ICTRP.",
			# Study details
			"study_type": "The kind of study — for example interventional (testing a treatment) or observational (only observing). Sources: WHO ICTRP, ClinicalTrials.gov.",
			"study_design": "How the study is structured — for example randomised, controlled, or single-group. Source: WHO ICTRP.",
			"phase": "The stage of testing (Phase 1–4). Early phases check safety in small groups; later phases test effectiveness in larger groups. “N/A” means not applicable. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"recruitment_status": "Whether the trial is recruiting participants, not yet recruiting, completed, etc. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"target_size": "The number of participants the trial aims to enrol. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"countries": "Countries where the trial takes place (raw, legacy last-writer-wins value). Sources: WHO ICTRP, ClinicalTrials.gov.",
			"countries_by_source": 'Raw countries value kept per source registry (e.g. {"ctgov": "France, United States", "ictrp": "France;Iran (Islamic Republic of)"}), so one source can never overwrite another\'s value. Managed automatically by importers — do not edit manually. See the "Countries" tab below for the normalized, per-country breakdown.',
			"regions_normalized": "Canonical region(s) (Africa, Asia, Europe, North America, South America, Oceania) derived from the trial's normalized countries, recomputed automatically on every save.",
			# Conditions & interventions
			"condition": "The disease or health condition being studied. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"intervention": "The treatment, drug, device, or procedure being tested or compared. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"primary_outcome": "The main result the trial is designed to measure. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"secondary_outcome": "Additional results the trial measures beyond the main one. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			# Eligibility
			"inclusion_criteria": "Requirements a person must meet to take part in the trial. Sources: WHO ICTRP, ClinicalTrials.gov.",
			"exclusion_criteria": "Conditions that prevent a person from taking part in the trial. Source: WHO ICTRP (ClinicalTrials.gov combines this into the inclusion criteria).",
			"inclusion_agemin": "Youngest age eligible to participate. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"inclusion_agemax": "Oldest age eligible to participate. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"inclusion_gender": "Which sexes / genders can take part (e.g. both, female, male). Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"inclusion_gender_normalized": "Canonical sex eligibility (all/female/male) derived from the raw value above, recomputed automatically on every save. No 'other' bucket — an unrecognised raw value is left null rather than guessed at.",
			# Sponsors & contacts
			"primary_sponsor": "The lead organisation responsible for the trial. Sources: WHO ICTRP, ClinicalTrials.gov, EU CTIS.",
			"secondary_sponsor": "Additional organisations funding or running the trial, besides the main sponsor. May list several, separated by semicolons. Source: WHO ICTRP.",
			"source_support": "Organisations providing funding or material support for the trial. Source: WHO ICTRP.",
			"contact_firstname": "First name of the public contact person for the trial. Sources: WHO ICTRP, ClinicalTrials.gov.",
			"contact_lastname": "Last name of the public contact person for the trial. Sources: WHO ICTRP, ClinicalTrials.gov.",
			"contact_address": "Postal address of the trial’s contact person. Source: WHO ICTRP.",
			"contact_email": "Email address for enquiries about the trial. Sources: WHO ICTRP, ClinicalTrials.gov.",
			"contact_tel": "Phone number for enquiries about the trial. Sources: WHO ICTRP, ClinicalTrials.gov.",
			"contact_affiliation": "The organisation the contact person belongs to. Source: WHO ICTRP.",
			# Ethics review
			"ethics_review_status": "Whether the trial has been approved by an ethics committee / institutional review board. Source: WHO ICTRP.",
			"ethics_review_approval_date": "Date the ethics committee approved the trial. Source: WHO ICTRP.",
			"ethics_review_contact_name": "Name (or email) of the ethics committee contact. Source: WHO ICTRP.",
			"ethics_review_contact_address": "Postal address of the ethics committee. Source: WHO ICTRP.",
			"ethics_review_contact_phone": "Phone number of the ethics committee. Source: WHO ICTRP.",
			"ethics_review_contact_email": "Email address of the ethics committee. Source: WHO ICTRP.",
			# Results
			"results_posted": "Whether results have been posted/published for the trial. Sources: ClinicalTrials.gov (from the “has results” flag), EU CTIS (from the “Results posted” field).",
			"results_date_completed": "When the trial’s results became available. For WHO ICTRP this is the source “results completed” date; for ClinicalTrials.gov it is the date results were first posted. Sources: WHO ICTRP, ClinicalTrials.gov.",
			"results_url_link": "Link to where the trial’s results are published. Source: ClinicalTrials.gov.",
			"results_yes_no": "Whether the trial’s results have been published or posted. Source: WHO ICTRP.",
			"results_ipd_plan": "Whether the researchers plan to share de-identified data about each participant (IPD) with other researchers. Source: WHO ICTRP.",
			"results_ipd_description": "Free-text explanation of how and when the individual participant data will be shared. Source: WHO ICTRP.",
		}


class TrialAdmin(
	TeamEditMixin,
	SharedFieldsReadOnlyMixin,
	OrganizationFilterMixin,
	SourceBulkActionMixin,
	RequestFormMixin,
	OrgScopedHistoryMixin,
	SimpleHistoryAdmin,
):
	form = TrialAdminForm
	source_for_values = ["trials"]
	actions = ["add_source_action", "remove_source_action", "recompute_normalized_fields"]
	list_display = [
		"trial_id",
		"title",
		"display_identifiers",
		"discovery_date",
		"last_updated",
	]
	exclude = ["ml_predictions"]
	# Derived fields are editable=False (recomputed on save, see Trials.save()); they must be
	# listed here to appear in the "Study Details" fieldset at all. countries_by_source is
	# editable but importer-managed (like "links"), so it's readonly here too.
	readonly_fields = [
		"last_updated",
		"links",
		"phase_normalized",
		"recruitment_status_normalized",
		"study_type_normalized",
		"countries_by_source",
		"regions_normalized",
		"primary_sponsor_normalized",
		"inclusion_gender_normalized",
	]
	inlines = [
		TrialOrgContentInline,
		TrialArticleReferenceInline,
		TrialPatentLinkInline,
		TrialPatentLinkAddInline,
		TrialCategoryAssignmentInline,
		TrialCountryInline,
		TrialSiteInline,
	]
	search_fields = [
		"trial_id",
		"title",
		"summary",
		"scientific_title",
		"primary_sponsor",
		"source_register",
		"recruitment_status",
		"condition",
		"intervention",
		"primary_outcome",
		"secondary_outcome",
		"inclusion_criteria",
		"exclusion_criteria",
		"study_type",
		"study_design",
		"phase",
		"countries",
		"contact_firstname",
		"contact_lastname",
		"contact_affiliation",
		"therapeutic_areas",
		"sponsor_type",
		"internal_number",
		"secondary_id",
		"identifiers",
		"ctg_detailed_description",
	]

	def get_search_results(self, request, queryset, search_term):
		"""The changelist searches ~30 fields. The trial picker (the admin autocomplete
		endpoint, e.g. on the article page's "Add a trial link") runs on every keystroke
		over the whole table, so it searches a few: the database id when numeric, the
		title, the acronym, and the identifiers as text, so a pasted NCT, EudraCT or
		ISRCTN id finds the trial."""
		if request.path != reverse("admin:autocomplete"):
			return super().get_search_results(request, queryset, search_term)
		terms = search_term.split()
		if not terms:
			return queryset.order_by("-trial_id"), False
		queryset = queryset.annotate(
			identifiers_text=Cast("identifiers", output_field=models.TextField())
		)
		# Every word must match somewhere, as in the changelist search.
		for term in terms:
			match = (
				Q(title__icontains=term)
				| Q(acronym__icontains=term)
				| Q(identifiers_text__icontains=term)
			)
			if term.isdigit() and len(term) <= 9:  # fits the integer id
				match |= Q(trial_id=int(term))
			queryset = queryset.filter(match)
		# Newest first, and a stable order for the picker's pages.
		return queryset.order_by("-trial_id"), False

	list_filter = [
		SiteScopeFilter,
		UnpublishedContentFilter,
		("teams", OrganizationRestrictedFieldListFilter),
		("subjects", OrganizationRestrictedFieldListFilter),
		("sources", OrganizationRestrictedFieldListFilter),
		"phase_normalized",
		"recruitment_status_normalized",
		"study_type_normalized",
		"inclusion_gender_normalized",
	]
	fieldsets = (
		(
			None,
			{
				"fields": (
					"title",
					"acronym",
					"scientific_title",
					"link",
					"links",
					"identifiers",
					"discovery_date",
					"published_date",
					"last_updated",
				)
			},
		),
		(
			"Description",
			{
				"fields": ("summary", "ctg_detailed_description"),
				"classes": ("collapse",),
			},
		),
		(
			"Study Details",
			{
				"fields": (
					"study_type",
					"study_type_normalized",
					"study_design",
					"phase",
					"phase_normalized",
					"recruitment_status",
					"recruitment_status_normalized",
					"target_size",
					"date_enrollement",
					"date_registration",
					"prospective_registration",
				),
				"classes": ("collapse",),
			},
		),
		(
			"Conditions & Interventions",
			{
				"fields": (
					"condition",
					"intervention",
					"primary_outcome",
					"secondary_outcome",
				),
				"classes": ("collapse",),
			},
		),
		(
			"Eligibility",
			{
				"fields": (
					"inclusion_criteria",
					"exclusion_criteria",
					"inclusion_agemin",
					"inclusion_agemax",
					"inclusion_gender",
					"inclusion_gender_normalized",
				),
				"classes": ("collapse",),
			},
		),
		(
			"Sponsors & Contacts",
			{
				"fields": (
					"primary_sponsor",
					"primary_sponsor_normalized",
					"secondary_sponsor",
					"source_support",
					"sponsor_type",
					"lead_sponsor_class",
					"contact_firstname",
					"contact_lastname",
					"contact_address",
					"contact_email",
					"contact_tel",
					"contact_affiliation",
				),
				"classes": ("collapse",),
			},
		),
		(
			"Location & Registry",
			{
				"fields": (
					"countries",
					"countries_by_source",
					"regions_normalized",
					"source_register",
					"secondary_id",
					"internal_number",
					"other_records",
					"last_refreshed_on",
					"export_date",
				),
				"description": (
					"Per-country breakdown (normalized country, recruitment status, "
					"decision date, sources) is in the \"Countries\" inline below."
				),
				"classes": ("collapse",),
			},
		),
		(
			"Relationships",
			{
				"fields": ("sources", "teams", "subjects"),
			},
		),
		(
			"EU Clinical Trials",
			{
				"fields": (
					"therapeutic_areas",
					"country_status",
					"trial_region",
					"overall_decision_date",
					"countries_decision_date",
				),
				"classes": ("collapse",),
			},
		),
		(
			"Ethics Review",
			{
				"fields": (
					"ethics_review_status",
					"ethics_review_approval_date",
					"ethics_review_contact_name",
					"ethics_review_contact_address",
					"ethics_review_contact_phone",
					"ethics_review_contact_email",
				),
				"classes": ("collapse",),
			},
		),
		(
			"Results",
			{
				"fields": (
					"results_posted",
					"results_date_completed",
					"results_url_link",
					"results_yes_no",
					"results_ipd_plan",
					"results_ipd_description",
				),
				"classes": ("collapse",),
			},
		),
	)

	def display_identifiers(self, obj):
		# Customize this depending on how you want to display the JSON
		if obj.identifiers:
			return ", ".join([f"{k}: {v}" for k, v in obj.identifiers.items()])
		return "No Identifiers"

	display_identifiers.short_description = "Identifiers"

	@admin.action(permissions=["change"], description="Recompute normalized fields")
	def recompute_normalized_fields(self, request, queryset):
		"""Tuning tool: filter to e.g. phase_normalized='other', extend the mapping table in
		gregory/utils/trial_field_normalizers.py for the raw values you see, then select-all
		and run this to re-derive every registered normalized field (see
		NORMALIZED_TRIAL_FIELDS) without waiting for the next save(). Also rebuilds each
		selected trial's TrialCountry rows and re-resolves primary_sponsor_normalized
		(bulk_update below bypasses Trials.save(), which is what normally triggers both —
		see Trials.sync_trial_countries() / Trials._resolve_primary_sponsor())."""
		select_fields = [
			"trial_id",
			"primary_sponsor",
			"primary_sponsor_normalized_id",
			"lead_sponsor_class",
			"sponsor_type",
		]
		for raw_fields, derived_field, _normalizer in NORMALIZED_TRIAL_FIELDS:
			select_fields += [*raw_field_names(raw_fields), derived_field]

		trials = list(queryset.only(*select_fields))
		for trial in trials:
			for raw_fields, derived_field, normalizer in NORMALIZED_TRIAL_FIELDS:
				names = raw_field_names(raw_fields)
				setattr(
					trial, derived_field, normalizer(*(getattr(trial, name) for name in names))
				)
			# Sponsor resolution can create a Sponsor/SponsorAlias as a side effect (first
			# sight of a new key) — that write happens here, immediately; only the FK
			# assignment on `trial` itself is deferred to the bulk_update below.
			trial._resolve_primary_sponsor()

		derived_fields = [derived_field for _, derived_field, _ in NORMALIZED_TRIAL_FIELDS]
		derived_fields.append("primary_sponsor_normalized")
		# batch_size keeps a "select all" over the whole table under Postgres's bind-parameter
		# limit — without it bulk_update builds one UPDATE with a CASE per row per field.
		Trials.objects.bulk_update(trials, derived_fields, batch_size=1000)
		for trial in trials:
			trial.sync_trial_countries()
		self.message_user(
			request, f"Recomputed normalized fields for {len(trials)} trial(s)."
		)


class SourceInline(admin.StackedInline):
	model = Sources
	extra = 1


class SourceAdminForm(forms.ModelForm):
	"""Add/change form for Sources.

	Offers one "Source type" choice (gregory/source_types.py) in place of the raw
	`source_for` + `method` pair, so only pairs an importer actually fetches can be
	picked, then checks the settings that type needs before saving. Team and subject
	are limited to the user's organisation, and the subject must belong to the team.
	source_type_toggle.js shows only the chosen type's settings and narrows the
	subject list to the chosen team; these checks hold without it.
	"""

	source_type = forms.ChoiceField(
		label="Source type",
		help_text=(
			"Decides how Gregory gets this source's content. "
			"Only the settings this type needs are shown below."
		),
	)

	LABELS = {
		"link": "Link",
		"ignore_ssl": "Ignore SSL certificate errors",
		"keyword_filter": "Keyword filter",
		"ctgov_search_condition": "Condition or disease",
		"ctgov_search_intervention": "Intervention or treatment",
		"ctgov_search_term": "Other search terms",
		"ctis_search_criteria": "CTIS search criteria",
		"ops_cql_query": "EPO search query (CQL)",
		"pubmed_query": "PubMed search",
		"excluded_publication_types": "Leave out these publication types",
		"description": "Notes",
	}
	HELP = {
		"team": "The team that owns this source and everything it brings in.",
		"subject": (
			"Everything this source brings in is tagged with this subject. Sites only show "
			"content that has a subject. The list shows the chosen team's subjects."
		),
		"link": (
			"RSS feeds: the feed's URL (required). Sources that receive content through the "
			"API: the website's address, optional and for reference only. Searches don't use it."
		),
		"ignore_ssl": (
			"Only for a feed whose website has a broken security certificate. "
			"Leave unticked otherwise."
		),
		"keyword_filter": (
			"Meant for broad feeds that cover many topics, such as bioRxiv, medRxiv or PNAS. "
			"Only papers whose title or summary contains one of these keywords are kept; leave "
			"empty to keep everything. Separate keywords with commas and put phrases in quotes: "
			'"multiple sclerosis", alzheimer, parkinson. A keyword matches anywhere in a word; '
			"end it with * to match only words that start with it (oligodendro* finds "
			'"oligodendrocyte", not "preoligodendrocyte").'
		),
		"ctgov_search_condition": "Searched in each trial's conditions, e.g. \"multiple sclerosis\".",
		"ctgov_search_intervention": "Searched in each trial's interventions, e.g. \"dihydroartemisinin\".",
		"ctgov_search_term": (
			"Searched anywhere in a trial's record, e.g. \"cell reprogramming\". Fill in at least "
			"one of these three; a trial must match every one you fill in."
		),
		"ctis_search_criteria": (
			'A JSON object, e.g. {"medicalCondition": "Multiple Sclerosis"}. Allowed keys, '
			"case-sensitive: " + ", ".join(source_types.CTIS_SEARCH_KEYS) + "."
		),
		"ops_cql_query": (
			'For example ta="multiple sclerosis" and cpc=/low A61P25/00. Don\'t add a '
			"publication-date (pd) clause: Gregory adds the date window itself on every run."
		),
		"pubmed_query": (
			'For example "multiple sclerosis"[MeSH Terms] AND (remyelination OR myelin repair). '
			"Don't add a date clause ([dp], [crdt], \"last 5 years\", …): Gregory adds the "
			"creation-date window itself on every run. Test the search on pubmed.ncbi.nlm.nih.gov first."
		),
		"excluded_publication_types": (
			"Records with any of these publication types are left out. Excluding a type also "
			"excludes the types under it in PubMed's hierarchy: excluding Review also excludes "
			"Systematic Review."
		),
		"name": (
			"Shown in lists, logs and digests. The convention is where it comes from, then the "
			'subject, e.g. "CTGov | Multiple Sclerosis".'
		),
		"description": (
			"Notes for people: what this source covers and why its settings were chosen. "
			"Gregory never reads it."
		),
		"active": (
			"Untick to pause this source without deleting it. Active sources are read "
			"whenever their importer runs."
		),
	}

	class Meta:
		model = Sources
		fields = [
			"team",
			"subject",
			"link",
			"ignore_ssl",
			"keyword_filter",
			"ctgov_search_condition",
			"ctgov_search_intervention",
			"ctgov_search_term",
			"ctis_search_criteria",
			"ops_cql_query",
			"pubmed_query",
			"excluded_publication_types",
			"name",
			"description",
			"active",
		]

	def __init__(self, *args, **kwargs):
		self.request = kwargs.pop("request", None)
		super().__init__(*args, **kwargs)
		# What the PubMed check in clean() learned, for SourceAdmin.save_model to report.
		self.pubmed_check = None
		self.pubmed_unreachable = False

		# Filter team and subject choices based on user's organization
		if self.request and "team" in self.fields and "subject" in self.fields:
			if self.request.user.is_superuser:
				self.fields["team"].queryset = Team.objects.all()
				self.fields["subject"].queryset = Subject.objects.all()
			else:
				team_ids = user_team_ids(self.request.user)
				self.fields["team"].queryset = Team.objects.filter(pk__in=team_ids)
				self.fields["subject"].queryset = Subject.objects.filter(team__in=team_ids)

		choices = [("", "---------"), *source_types.grouped_choices()]
		if self.instance.pk:
			current = source_types.type_for(self.instance.source_for, self.instance.method)
			if current is None:
				choices.append((
					source_types.LEGACY_KEY,
					f"Keep the current setting: {self.instance.get_source_for_display()} "
					f"via {self.instance.get_method_display()} (never fetched)",
				))
			self.fields["source_type"].initial = current.key if current else source_types.LEGACY_KEY
		self.fields["source_type"].choices = choices
		self.fields["source_type"].widget.attrs.update({
			"data-rows": json.dumps(
				{t.key: list(t.fields) for t in source_types.SOURCE_TYPES}
			),
			"data-help": json.dumps({
				**{t.key: t.help for t in source_types.SOURCE_TYPES},
				source_types.LEGACY_KEY: (
					"No importer fetches this combination, so this source never gets new "
					"content. Pick the type it should be."
				),
			}),
			"data-connection-fields": json.dumps(list(source_types.CONNECTION_FIELDS)),
		})

		for name, label in self.LABELS.items():
			if name in self.fields:
				self.fields[name].label = label
		for name, text in self.HELP.items():
			if name in self.fields:
				self.fields[name].help_text = text
		for name in ("name", "subject"):
			if name in self.fields:
				self.fields[name].required = True
		if "excluded_publication_types" in self.fields:
			field = self.fields["excluded_publication_types"]
			if not PublicationType.objects.exists():
				field.help_text += (
					" The list is empty: run `manage.py sync_publication_types` to fill it."
				)

		if "subject" in self.fields:
			# The admin wraps the select in RelatedFieldWidgetWrapper; the data
			# attribute belongs on the select itself.
			widget = self.fields["subject"].widget
			select = getattr(widget, "widget", widget)
			select.attrs["data-subject-teams"] = json.dumps({
				str(pk): team_id
				for pk, team_id in self.fields["subject"].queryset.values_list("pk", "team_id")
			})

	def clean(self):
		cleaned = super().clean()
		key = cleaned.get("source_type")
		team, subject = cleaned.get("team"), cleaned.get("subject")
		if team and subject and subject.team_id != team.pk:
			self.add_error(
				"subject",
				f"{subject.subject_name} belongs to {subject.team}. Pick one of "
				f"{team.name}'s subjects, or change the team.",
			)

		if key == source_types.LEGACY_KEY:
			if not self.instance.pk or source_types.type_for(
				self.instance.source_for, self.instance.method
			):
				self.add_error("source_type", "Choose a source type.")
			return cleaned  # keeps the stored pair untouched
		source_type = source_types.BY_KEY.get(key)
		if source_type is None:
			return cleaned  # the field's own required/choice error already applies

		self.instance.source_for = source_type.source_for
		self.instance.method = source_type.method

		values = {
			field: cleaned.get(field)
			for field in (
				"link",
				"ctgov_search_condition",
				"ctgov_search_intervention",
				"ctgov_search_term",
				"ctis_search_criteria",
				"ops_cql_query",
				"pubmed_query",
			)
		}
		problems = source_checks.check_settings(source_type.key, values)
		for field, messages in problems.items():
			for message in messages:
				self.add_error(field, message)
		if source_type.key == "pubmed":
			self._check_pubmed_search(cleaned, problems)
		return cleaned

	def _check_pubmed_search(self, cleaned, problems):
		if problems or self._errors:
			return  # fix the other fields first; don't spend a PubMed call on a form that can't save
		search_changed = {"source_type", "pubmed_query", "excluded_publication_types"}
		if self.instance.pk and not search_changed & set(self.changed_data):
			return  # a rename or a pause doesn't need the search checked again
		excluded = [t.name for t in cleaned.get("excluded_publication_types") or []]
		check = source_checks.check_pubmed_search(
			cleaned["pubmed_query"],
			excluded,
			client=NcbiClient.for_site(timeout=10, max_retries=1),
		)
		if check.rejection:
			self.add_error("pubmed_query", check.rejection)
		elif check.unreachable:
			# An NCBI outage shouldn't block editing; save_model warns that it wasn't checked.
			self.pubmed_unreachable = True
		else:
			self.pubmed_check = check.result


class ReassignToTeamForm(forms.Form):
	"""Simple form for granular per-object 'reassign to team' actions."""

	target_team = forms.ModelChoiceField(
		queryset=Team.objects.none(),
		label="Target team",
		help_text="All selected objects will be moved to this team.",
	)


class ReassignToTeamMixin:
	"""
	Admin mixin that adds a 'Reassign to team' bulk action.

	Subclasses must ensure their model has a ``team`` ForeignKey field.
	"""

	def _get_reassign_template(self):
		return "admin/gregory/reassign_to_team_intermediate.html"

	@admin.action(permissions=["change"], description="Reassign selected to another team…")
	def reassign_to_team_action(self, request, queryset):
		# Safety: all selected objects must belong to the same organisation.
		team_ids = queryset.values_list("team_id", flat=True).distinct()
		org_ids = list(
			Team.all_objects.filter(pk__in=team_ids)
			.values_list("organization_id", flat=True)
			.distinct()
		)
		if len(org_ids) != 1:
			self.message_user(
				request,
				"Selected objects span multiple organisations. "
				"Please select only objects from a single organisation.",
				level=messages.ERROR,
			)
			return

		target_qs = Team.objects.filter(organization_id=org_ids[0])
		if not request.user.is_superuser:
			# Only to a team of the user's own: anything else would hand the
			# rows to a team they can't edit.
			target_qs = target_qs.filter(pk__in=user_team_ids(request.user))

		if "apply" not in request.POST:
			form = ReassignToTeamForm()
			form.fields["target_team"].queryset = target_qs
			return render(
				request,
				self._get_reassign_template(),
				{
					"title": "Reassign to team",
					"objects": queryset,
					"form": form,
					"action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
					"model_name": queryset.model._meta.verbose_name_plural,
				},
			)

		form = ReassignToTeamForm(request.POST)
		form.fields["target_team"].queryset = target_qs

		if not form.is_valid():
			self.message_user(
				request, "Invalid form — please try again.", level=messages.ERROR
			)
			return

		to_team = form.cleaned_data["target_team"]
		# Final guard: target team must belong to the same organisation.
		if to_team.organization_id != org_ids[0]:
			self.message_user(
				request,
				"Target team does not belong to the same organisation as the selected objects.",
				level=messages.ERROR,
			)
			return

		count = queryset.count()
		queryset.update(team=to_team)
		self.message_user(request, f"{count} object(s) reassigned to '{to_team}'.")


class SourceAdmin(
	RecordDatesAdminMixin,
	TeamEditMixin,
	OrganizationFilterMixin,
	ReassignToTeamMixin,
	OrgScopedHistoryMixin,
	SimpleHistoryAdmin,
):
	form = SourceAdminForm
	list_display = [
		"name",
		"active",
		"source_type_label",
		"subject",
		"last_article_date",
		"article_count",
		"health_status_indicator",
		"created_column",
	]
	list_filter = [
		"active",
		"source_for",
		"method",
		SourceHealthFilter,
		SourceOrganizationFilter,
		("team", OrganizationRestrictedFieldListFilter),
		("subject", OrganizationRestrictedFieldListFilter),
		("created_at", CreatedDateListFilter),
	]
	search_fields = ["name", "link", "description", "keyword_filter"]
	filter_horizontal = ("excluded_publication_types",)
	actions = ["activate_sources", "deactivate_sources", "reassign_to_team_action"]
	readonly_fields = ["api_submission_note"]
	fieldsets = (
		("1. What kind of source is this?", {"fields": ("source_type",)}),
		("2. Where should its content go?", {"fields": ("team", "subject")}),
		(
			"3. How Gregory gets the content",
			{
				"fields": source_types.CONNECTION_FIELDS,
				"description": "Only the settings the chosen source type needs are shown.",
			},
		),
		("4. Name and notes", {"fields": ("name", "description", "active")}),
	)

	class Media:
		js = ("admin/js/source_type_toggle.js",)

	def history_view(self, request, object_id, extra_context=None):
		"""Only show the history of a source the user may see.

		simple-history looks the history rows up by primary key and uses the admin
		queryset only to name the page, falling back to the last historical copy when
		the live row is not in it. Without this check a staff user could read another
		organisation's source history by its ID.
		"""
		if not request.user.is_superuser:
			try:
				visible = self.get_queryset(request).filter(pk=unquote(object_id)).exists()
			except (ValueError, ValidationError):
				visible = False
			if not visible:
				raise Http404
		return super().history_view(request, object_id, extra_context)

	@admin.display(description="Created", ordering="created_at")
	def created_column(self, obj):
		return format_record_date(obj.created_at) if obj.created_at else "-"

	@admin.display(description="Type")
	def source_type_label(self, obj):
		source_type = source_types.type_for(obj.source_for, obj.method)
		if source_type:
			return source_type.label
		return format_html(
			'<span style="color: #ba2121;">{} via {} (never fetched)</span>',
			obj.get_source_for_display(),
			obj.get_method_display(),
		)

	@admin.display(description="How to send content")
	def api_submission_note(self, obj):
		if obj and obj.pk:
			return format_html(
				"Send content to <code>POST /articles/post/</code> with "
				'<code>"source_id": {}</code> and <code>"kind": "{}"</code>, using an API key '
				"of this team's organisation.",
				obj.pk,
				obj.source_for,
			)
		return (
			"Send content to POST /articles/post/ with this source's ID, "
			"which appears here once you save."
		)

	def get_form(self, request, obj=None, **kwargs):
		"""Pass the request to the form so it can filter field choices."""
		form_class = super().get_form(request, obj, **kwargs)

		class FormWithRequest(form_class):
			def __init__(self, *args, **form_kwargs):
				form_kwargs["request"] = request
				super().__init__(*args, **form_kwargs)

		return FormWithRequest

	def save_model(self, request, obj, form, change):
		"""Point out what the saved source still needs before it can work."""
		if obj.method == "pubmed_api" and not obj.link and obj.pubmed_query:
			# So editors can open the search on PubMed; the importer never reads it.
			# Skipped for a search too long for the 2,000-character link column.
			link = "https://pubmed.ncbi.nlm.nih.gov/?term=" + quote_plus(obj.pubmed_query.strip())
			if len(link) <= Sources._meta.get_field("link").max_length:
				obj.link = link
		super().save_model(request, obj, form, change)
		if obj.method == "pubmed_api":
			self._report_pubmed_check(request, obj, form)
		if not obj.team:
			messages.warning(
				request,
				f"Source '{obj.name}' has no team assigned. "
				f"Feedreaders will skip team association for content from this source.",
			)
			return
		if obj.method == "epo_ops":
			from subscriptions.management.commands.utils.get_credentials import (
				get_epo_ops_credentials,
			)

			key, _secret = get_epo_ops_credentials(obj.team.organization)
			if not key:
				messages.warning(
					request,
					f"{obj.team.organization} has no EPO credentials yet, so '{obj.name}' is "
					"skipped until they're added under Organization credentials.",
				)
		if obj.method == "pubmed_api":
			from subscriptions.management.commands.utils.get_credentials import (
				get_ncbi_credentials,
			)

			api_key, _email, _tool = get_ncbi_credentials(obj.team.organization)
			if not api_key:
				messages.warning(
					request,
					f"{obj.team.organization} has no NCBI API key, so '{obj.name}' runs at the "
					"shared keyless rate (3 requests a second). Add a key under Organization credentials.",
				)
		source_type = source_types.type_for(obj.source_for, obj.method)
		if source_type and not source_type.fetched:
			messages.info(
				request,
				f"'{obj.name}' is source ID {obj.pk}: quote it as \"source_id\" when "
				"sending content through the API.",
			)

	def _report_pubmed_check(self, request, obj, form):
		"""Tell the editor what the 30-day check found, and warn about a broad search."""
		if getattr(form, "pubmed_unreachable", False):
			messages.warning(
				request,
				f"PubMed could not be reached, so the search for '{obj.name}' was not checked. "
				"Saved anyway; the first run will show whether it works.",
			)
			return
		check = getattr(form, "pubmed_check", None)
		if check is None:
			return
		messages.info(
			request,
			f"PubMed found {check.count} papers created in the last 30 days for this search. "
			f"PubMed read it as: {check.querytranslation}",
		)
		if check.warnings:
			messages.warning(
				request,
				"PubMed warned about this search: " + "; ".join(check.warnings)
				+ ". It may not be searching what you meant.",
			)
		if check.count > PUBMED_VOLUME_WARNING_PER_30_DAYS:
			messages.warning(
				request,
				f"That is more than {PUBMED_VOLUME_WARNING_PER_30_DAYS} new papers in 30 days "
				"(all the PubMed RSS sources together bring in about 1,400 a month). The search "
				"may be broader than you meant: narrow it, or leave out publication types.",
			)

	def last_article_date(self, obj):
		"""Display the date of the latest article or trial from this source."""
		if obj.source_for == "trials":
			latest_date = obj.get_latest_trial_date()
			if latest_date:
				days_since = (timezone.now() - latest_date).days
				return f"{latest_date.strftime('%Y-%m-%d')} ({days_since} days ago)"
			return "No trials"
		else:
			latest_date = obj.get_latest_article_date()
			if latest_date:
				days_since = (timezone.now() - latest_date).days
				return f"{latest_date.strftime('%Y-%m-%d')} ({days_since} days ago)"
			return "No articles"

	last_article_date.short_description = "Last Content"
	last_article_date.short_description = "Last Article"

	def article_count(self, obj):
		"""Display the count of articles or trials from this source."""
		if obj.source_for == "trials":
			return obj.get_trial_count()
		elif obj.source_for == "patents":
			return obj.get_patent_count()
		else:
			return obj.get_article_count()

	article_count.short_description = "Content Count"

	def health_status_indicator(self, obj):
		"""Display a visual indicator of the source's health status."""
		status = obj.get_health_status()

		if status == "healthy":
			return format_html(
				'<span style="color: green; font-size: 14px;">{}</span>', "●"
			)
		elif status == "warning":
			return format_html(
				'<span style="color: orange; font-size: 14px;">{}</span>', "●"
			)
		elif status == "error":
			return format_html(
				'<span style="color: red; font-size: 14px;">{}</span>', "●"
			)
		elif status == "inactive":
			return format_html(
				'<span style="color: gray; font-size: 14px;">{}</span>', "●"
			)
		else:  # no_content
			return format_html(
				'<span style="color: blue; font-size: 14px;">{}</span>', "●"
			)

	health_status_indicator.short_description = "Status"

	def activate_sources(self, request, queryset):
		"""Admin action to activate selected sources."""
		updated_count = queryset.update(active=True)
		self.message_user(request, f"Successfully activated {updated_count} source(s).")

	activate_sources.short_description = "Activate selected sources"
	activate_sources.allowed_permissions = ("change",)

	def deactivate_sources(self, request, queryset):
		"""Admin action to deactivate selected sources."""
		updated_count = queryset.update(active=False)
		self.message_user(
			request, f"Successfully deactivated {updated_count} source(s)."
		)

	deactivate_sources.short_description = "Deactivate selected sources"
	deactivate_sources.allowed_permissions = ("change",)

	def get_urls(self):
		from django.urls import path
		from .admin_views import (
			source_detail_view,
			source_activity_json,
			sources_overview_view,
		)

		urls = super().get_urls()
		custom_urls = [
			path(
				"overview/",
				self.admin_site.admin_view(sources_overview_view),
				name="sources_overview",
			),
			path(
				"<int:source_id>/detail/",
				self.admin_site.admin_view(source_detail_view),
				name="sources_detail",
			),
			path(
				"<int:source_id>/detail/activity.json/",
				self.admin_site.admin_view(source_activity_json),
				name="sources_activity_json",
			),
		]
		return custom_urls + urls

	def changelist_view(self, request, extra_context=None):
		extra_context = extra_context or {}
		extra_context["sources_overview_url"] = reverse("admin:sources_overview")
		return super().changelist_view(request, extra_context=extra_context)


class SourcesInline(TeamEditInlineMixin, admin.StackedInline):
	"""Inline admin for managing sources within a subject"""

	model = Sources
	extra = 1  # Show 1 empty form by default for adding new sources
	fields = [
		"name",
		"link",
		"source_for",
		"method",
		"active",
		"keyword_filter",
		"description",
	]
	verbose_name = "New Source"
	verbose_name_plural = "Add New Source"

	def get_queryset(self, request):
		"""Return empty queryset to hide existing sources from inline forms"""
		return super().get_queryset(request).none()

	# The new source's team is set from the subject in SubjectAdmin.save_formset:
	# save_formset is a ModelAdmin hook, so Django never calls it on an inline.


class MedicineSubjectLinkInline(TeamEditInlineMixin, admin.TabularInline):
	"""The EMA medicines approved for this subject's condition (see
	``Subject.ema_therapeutic_areas``). match_medicines derives the rows, so nobody can add
	one, or delete one either: it would come back on the next run. Ticking ``suppressed``
	takes a medicine that doesn't fit off the subject. Generics and grouped copies are
	listed too, so a whole family can be suppressed. Saved one row at a time, so the history
	names the editor. Only users who may change the Subject can use it (superusers, and
	staff given that permission); the Editor role suppresses from MedicineSubjectLinkAdmin."""

	model = MedicineSubjectLink
	extra = 0
	can_delete = False
	fields = ("medicine", "medicine_status", "matched_on", "suppressed")
	readonly_fields = ("medicine", "medicine_status", "matched_on")
	verbose_name = "Medicine (EMA)"
	verbose_name_plural = "Medicines (EMA) approved for this condition"

	def get_queryset(self, request):
		return super().get_queryset(request).select_related("medicine").order_by("medicine__name")

	def has_add_permission(self, request, obj=None):
		return False

	def has_delete_permission(self, request, obj=None):
		return False

	@admin.display(description="EMA status")
	def medicine_status(self, obj):
		return obj.medicine.status if obj.medicine_id else "-"


class SubjectAdminForm(forms.ModelForm):
	"""Custom form for Subject admin with organization-based team access"""

	class Meta:
		model = Subject
		fields = "__all__"

	def __init__(self, *args, **kwargs):
		# Get the request from kwargs if passed
		self.request = kwargs.pop("request", None)
		super().__init__(*args, **kwargs)

		# Filter teams based on user's organization. A subject the user may only view
		# (another team's) is rendered read-only, with no team field to filter.
		if self.request and "team" in self.fields:
			if self.request.user.is_superuser:
				self.fields["team"].queryset = Team.objects.all()
			else:
				self.fields["team"].queryset = Team.objects.filter(
					pk__in=user_team_ids(self.request.user)
				)


@admin.register(Subject)
class SubjectAdmin(
	RecordDatesAdminMixin,
	TopLabsAdminMixin,
	TeamEditMixin,
	OrganizationFilterMixin,
	ReassignToTeamMixin,
	OrgScopedHistoryMixin,
	SimpleHistoryAdmin,
):
	top_labs_link_model = LabSubject
	top_labs_topic_field = "subject"
	list_display = [
		"formatted_subject_name",
		"description",
		"article_count",
		"trial_count",
		"view_sources",
		"team",
	]  # Updated list display
	readonly_fields = ["linked_sources"]  # Display in the edit form
	list_filter = [
		("team", OrganizationRestrictedFieldListFilter)
	]  # Add the team filter
	form = SubjectAdminForm
	inlines = [SourcesInline, MedicineSubjectLinkInline]
	actions = ["reassign_to_team_action"]

	def get_queryset(self, request):
		qs = super().get_queryset(request)
		article_subq = (
			Articles.objects.filter(subjects=OuterRef("pk"))
			.values("subjects")
			.annotate(c=models.Count("pk"))
			.values("c")
		)
		trial_subq = (
			Trials.objects.filter(subjects=OuterRef("pk"))
			.values("subjects")
			.annotate(c=models.Count("pk"))
			.values("c")
		)
		return qs.prefetch_related("sources_set").annotate(
			article_count=Subquery(article_subq),
			trial_count=Subquery(trial_subq),
		)

	def article_count(self, obj):
		return obj.article_count

	article_count.short_description = "Articles"
	article_count.admin_order_field = "article_count"

	def trial_count(self, obj):
		return obj.trial_count

	trial_count.short_description = "Trials"
	trial_count.admin_order_field = "trial_count"

	def formatted_subject_name(self, obj):
		"""Display subject name with emphasis"""
		return format_html("<strong>{}</strong>", obj.subject_name)

	formatted_subject_name.short_description = "Subject"
	formatted_subject_name.admin_order_field = "subject_name"

	def get_form(self, request, obj=None, **kwargs):
		"""Pass the request to the form so it can check user permissions"""
		form_class = super().get_form(request, obj, **kwargs)

		# Create a wrapper that passes the request to the form
		class FormWithRequest(form_class):
			def __init__(self, *args, **form_kwargs):
				form_kwargs["request"] = request
				super().__init__(*args, **form_kwargs)

		return FormWithRequest

	def view_sources(self, obj):
		"""Display sources as clickable links in the list view."""
		sources = obj.sources_set.all()
		if sources.exists():
			links = [
				format_html(
					'<a href="{}">{}</a>',
					reverse("admin:gregory_sources_change", args=[source.source_id]),
					source.name,
				)
				for source in sources
			]
			return mark_safe("<br>".join(links))
		return "No sources"

	view_sources.short_description = "Linked Sources"

	def save_formset(self, request, form, formset, change):
		"""Sources added from a subject page belong to the subject's team.

		The inline has no team field, and a source with no team is invisible
		to every staff user and fed to no site. This grants nothing new: the
		subject's team is one the subject form already let this user pick (or
		keep), and the inline is only editable when the subject is.
		"""
		if formset.model is not Sources:
			return super().save_formset(request, form, formset, change)
		for instance in formset.save(commit=False):
			instance.subject = form.instance
			instance.team = form.instance.team
			instance.save()
		formset.save_m2m()

	def linked_sources(self, obj):
		"""Display sources as clickable links in the form view."""
		sources = obj.sources_set.all()
		if sources.exists():
			links = [
				format_html(
					'<a href="{}">{}</a>',
					reverse("admin:gregory_sources_change", args=[source.source_id]),
					source.name,
				)
				for source in sources
			]
			return mark_safe("<br>".join(links))
		return "No sources"

	linked_sources.short_description = "Linked Sources"

	def delete_view(self, request, object_id, extra_context=None):
		from django.contrib.admin.utils import unquote

		obj = self.get_object(request, unquote(object_id))
		if obj is None or not self.has_delete_permission(request, obj):
			# Let Django answer (404 or 403) before anything is touched.
			return super().delete_view(request, object_id, extra_context=extra_context)

		can_view_sources = request.user.has_perm("gregory.view_sources")
		can_delete_sources = request.user.has_perm("gregory.delete_sources")
		# Only sources the user may edit: another team's source stays.
		orphaned_sources = team_editable(request.user, Sources.objects.filter(subject=obj))
		delete_sources = (
			request.method == "POST"
			and request.POST.get("delete_orphaned_sources") == "yes"
			and orphaned_sources.exists()
		)
		source_pks = list(orphaned_sources.values_list("pk", flat=True)) if delete_sources else []

		extra_context = extra_context or {}
		if orphaned_sources.exists() and can_view_sources:
			extra_context["orphaned_sources"] = orphaned_sources
			extra_context["can_delete_sources"] = can_delete_sources

		response = super().delete_view(request, object_id, extra_context=extra_context)
		# Delete the sources only once the subject itself is gone.
		if delete_sources and not Subject.objects.filter(pk=obj.pk).exists():
			if can_delete_sources:
				Sources.objects.filter(pk__in=source_pks).delete()
			else:
				self.message_user(
					request,
					"You do not have permission to delete sources. The subject was deleted but the sources were kept.",
					level=messages.WARNING,
				)
		return response

	def get_urls(self):
		from django.urls import path
		from .admin_views import (
			subject_analytics_view,
			subject_analytics_data,
			subject_analytics_orgs,
			subject_analytics_teams,
			subject_analytics_subjects,
		)

		urls = super().get_urls()
		custom_urls = [
			path(
				"analytics/",
				self.admin_site.admin_view(subject_analytics_view),
				name="gregory_subject_analytics",
			),
			path(
				"analytics/data/",
				self.admin_site.admin_view(subject_analytics_data),
				name="gregory_subject_analytics_data",
			),
			path(
				"analytics/orgs/",
				self.admin_site.admin_view(subject_analytics_orgs),
				name="gregory_subject_analytics_orgs",
			),
			path(
				"analytics/teams/",
				self.admin_site.admin_view(subject_analytics_teams),
				name="gregory_subject_analytics_teams",
			),
			path(
				"analytics/subjects/",
				self.admin_site.admin_view(subject_analytics_subjects),
				name="gregory_subject_analytics_subjects",
			),
		]
		return custom_urls + urls

	def changelist_view(self, request, extra_context=None):
		extra_context = extra_context or {}
		extra_context["subject_analytics_url"] = reverse(
			"admin:gregory_subject_analytics"
		)
		return super().changelist_view(request, extra_context=extra_context)


class AuthorArticlesInline(admin.TabularInline):
	model = Articles.authors.through
	verbose_name = "Article"
	verbose_name_plural = "Author's Articles"
	extra = 0
	can_delete = False
	fields = ["article_info", "article_summary", "article_doi_link", "admin_link"]
	readonly_fields = [
		"article_info",
		"article_summary",
		"article_doi_link",
		"admin_link",
	]
	ordering = ["-articles__published_date"]  # Order by most recent articles first

	def get_queryset(self, request):
		# Authors are shared, their articles are not: staff see only the
		# articles their organisations can see (source -> team -> organisation,
		# as in OrganizationFilterMixin).
		qs = super().get_queryset(request)
		if request.user.is_superuser:
			return qs
		return qs.filter(
			articles__in=Articles.objects.filter(
				sources__team__organization__id__in=get_user_organizations(request.user)
			)
		)

	def article_info(self, obj):
		try:
			article = obj.articles
			title = article.title
			published_date = article.published_date
			if published_date:
				return format_html(
					'{}<br/><span style="color: #666; font-size: 0.8em;">Published: {}</span>',
					title,
					published_date.strftime("%Y-%m-%d"),
				)
			return title
		except Exception as e:
			return f"Error accessing article: {str(e)}"

	article_info.short_description = "Title"

	def article_summary(self, obj):
		try:
			article = obj.articles
			summary = article.summary
			if summary:
				return summary[:200] + "..." if len(summary) > 200 else summary
			return "-"
		except Exception as e:
			return f"Error accessing article summary: {str(e)}"

	article_summary.short_description = "Summary"

	def article_doi_link(self, obj):
		try:
			article = obj.articles
			if article.doi:
				doi_link = f"https://doi.org/{article.doi}"
				return format_html(
					'<a href="{}" target="_blank">{}</a>', doi_link, article.doi
				)
			elif article.link:
				return format_html(
					'<a href="{}" target="_blank">Link to article</a>', article.link
				)
			return "-"
		except Exception as e:
			return f"Error accessing article link: {str(e)}"

	article_doi_link.short_description = "External Link"

	def admin_link(self, obj):
		try:
			article = obj.articles
			url = reverse("admin:gregory_articles_change", args=[article.pk])
			return format_html('<a href="{}" target="_blank">View Article</a>', url)
		except Exception as e:
			return f"Error generating admin link: {str(e)}"

	admin_link.short_description = "Admin Link"

	def has_add_permission(self, request, obj=None):
		return False


class CountrySourceFilter(admin.SimpleListFilter):
	title = "country source"
	parameter_name = "country_source"
	UNKNOWN = "unknown"

	def lookups(self, request, model_admin):
		return [*Authors.CountrySource.choices, (self.UNKNOWN, "Unknown origin")]

	def queryset(self, request, queryset):
		value = self.value()
		if value == self.UNKNOWN:
			# A country with no recorded source (written by import_articles_from_api).
			return queryset.filter(country_source="").exclude(country__isnull=True).exclude(country="")
		if value in Authors.CountrySource.values:
			return queryset.filter(country_source=value)
		return queryset


class ArticleCountFilter(admin.SimpleListFilter):
	title = "Number of Articles"
	parameter_name = "article_count"

	def lookups(self, request, model_admin):
		return (
			("0", "No articles"),
			("1-5", "1 to 5 articles"),
			("6-10", "6 to 10 articles"),
			("11+", "More than 10 articles"),
		)

	def queryset(self, request, queryset):
		if self.value() == "0":
			# Authors with no articles
			return queryset.annotate(count=models.Count("articles_set")).filter(count=0)
		elif self.value() == "1-5":
			# Authors with 1-5 articles
			return queryset.annotate(count=models.Count("articles_set")).filter(
				count__gte=1, count__lte=5
			)
		elif self.value() == "6-10":
			# Authors with 6-10 articles
			return queryset.annotate(count=models.Count("articles_set")).filter(
				count__gte=6, count__lte=10
			)
		elif self.value() == "11+":
			# Authors with more than 10 articles
			return queryset.annotate(count=models.Count("articles_set")).filter(
				count__gt=10
			)
		return queryset


class AuthorsAdmin(admin.ModelAdmin):
	search_fields = ["family_name", "given_name", "ORCID"]
	list_display = [
		"author_id",
		"given_name",
		"family_name",
		"display_orcid",
		"country",
		"article_count",
	]
	list_filter = ["country", CountrySourceFilter, ArticleCountFilter]
	inlines = [AuthorArticlesInline]
	# openalex_id is set by fetch_openalex_authorships, name_key by Authors.save() and
	# country_source by whichever writer sets the country (see save_model), so all three are
	# shown but never edited here.
	readonly_fields = [
		"biography",
		"recheck_orcid_button",
		"openalex_id",
		"name_key",
		"country_source",
	]
	actions = [
		"merge_selected_authors",
		"assign_selected_authors_to_lab",
		"remove_selected_authors_from_lab",
	]

	# Everything about labs below is superuser-only; for anyone else it doesn't render.

	def has_lab_permission(self, request):
		return request.user.is_superuser

	def get_inlines(self, request, obj):
		inlines = list(super().get_inlines(request, obj))
		if request.user.is_superuser:
			inlines.append(AuthorLabMembershipInline)
		return inlines

	def get_list_display(self, request):
		display = list(super().get_list_display(request))
		if request.user.is_superuser:
			display.append("lab_display")
		return display

	def get_list_filter(self, request):
		filters = list(super().get_list_filter(request))
		if request.user.is_superuser:
			filters += [HasLabFilter, ProbableDuplicateFilter]
		return filters

	def formfield_for_dbfield(self, db_field, request, **kwargs):
		if db_field.name == "country":
			# Keep the country the form was opened with in a hidden field, so that
			# ``changed_data`` says whether this superuser edited it. Without it the form is
			# compared with the database at save time, and a country that ORCID set while the
			# page was open would look like an edit.
			kwargs["show_hidden_initial"] = True
		return super().formfield_for_dbfield(db_field, request, **kwargs)

	def save_model(self, request, obj, form, change):
		if "country" in form.changed_data:
			# A country typed into this form is a superuser's decision: it is marked manual
			# and the automatic sources leave it alone. Clearing it hands the author back to
			# them.
			obj.country_source = Authors.CountrySource.MANUAL if obj.country else ""
		elif change:
			# Not edited: the form has put the value it was opened with on obj, which may be
			# out of date. Keep what the database holds now. The row is locked so that a batch
			# of derived countries that is writing it has committed before this is read.
			current = (
				Authors.objects.select_for_update()
				.filter(pk=obj.pk)
				.values("country", "country_source")
				.first()
			)
			if current is not None:
				obj.country = current["country"]
				obj.country_source = current["country_source"]
		super().save_model(request, obj, form, change)
		if "country" in form.changed_data and not obj.country:
			# Handed back to automatic: derive it straight away from the author's papers.
			recompute_author_countries([obj.pk])
			obj.refresh_from_db(fields=["country", "country_source"])
			if obj.country:
				self.message_user(
					request,
					f"Country cleared. It is now {obj.country.name}, worked out from the author's "
					"OpenAlex affiliations.",
				)
			else:
				self.message_user(
					request,
					"Country cleared. No country could be worked out from the author's "
					"OpenAlex affiliations.",
					level=messages.WARNING,
				)

	def get_list_select_related(self, request):
		if request.user.is_superuser:
			return ("lab_membership__lab__head",)
		return super().get_list_select_related(request)

	@admin.display(description="Lab")
	def lab_display(self, obj):
		return author_lab_display(obj)

	@admin.action(permissions=["lab"], description="Assign selected authors to a lab…")
	def assign_selected_authors_to_lab(self, request, queryset):
		return assign_authors_to_lab(self, request, queryset)

	@admin.action(permissions=["lab"], description="Remove selected authors from their lab")
	def remove_selected_authors_from_lab(self, request, queryset):
		return remove_authors_from_lab(self, request, queryset)

	def save_formset(self, request, form, formset, change):
		if formset.model is LabMembership:
			save_manual_memberships(formset)
		else:
			super().save_formset(request, form, formset, change)

	def get_search_results(self, request, queryset, search_term):
		id_list = self._parse_id_list(search_term)
		if id_list is not None:
			return queryset.filter(author_id__in=id_list), False
		return super().get_search_results(request, queryset, search_term)

	# author_id is a plain (32-bit) AutoField; anything larger can't exist as an ID
	# and would make PostgreSQL raise on the __in lookup instead of matching nothing.
	_AUTOFIELD_MAX = 2147483647
	_AUTOFIELD_MAX_DIGITS = len(str(_AUTOFIELD_MAX))

	@classmethod
	def _parse_id_list(cls, search_term):
		"""If every token in search_term is a bare author_id, return the list of ints.

		Tokens may be separated by commas, whitespace, or newlines, so pasting a CSV
		column of author_ids (one per line or comma-joined) works. A token must be
		plain ASCII digits only (no sign, no "_" grouping, unlike Python's int()) and
		fit in a 32-bit AutoField. Digit length is checked, and overlong tokens
		rejected, *before* calling int() on them: CPython caps how many digits it
		will convert (4300 by default, since it's a known DoS vector), so int() on
		an arbitrarily long numeric paste can raise ValueError. Returns None if the
		search term is empty or any token fails these checks, so normal name/ORCID
		searches (and anything that merely looks numeric-ish) are unaffected.
		"""
		tokens = [t for t in re.split(r"[,\s]+", search_term.strip()) if t]
		if not tokens or not all(re.fullmatch(r"[0-9]+", t) for t in tokens):
			return None
		normalized = [t.lstrip("0") or "0" for t in tokens]
		if any(len(t) > cls._AUTOFIELD_MAX_DIGITS for t in normalized):
			return None
		ids = [int(t) for t in normalized]
		if any(i > cls._AUTOFIELD_MAX for i in ids):
			return None
		return ids

	def display_orcid(self, obj):
		if obj.ORCID:
			orcid_url = f"https://orcid.org/{obj.ORCID}"
			return format_html(
				'<a href="{}" target="_blank">{}</a>', orcid_url, obj.ORCID
			)
		return "-"

	display_orcid.short_description = "ORCID"
	display_orcid.admin_order_field = "ORCID"

	def article_count(self, obj):
		return obj.articles_count

	article_count.short_description = "Number of Articles"
	article_count.admin_order_field = "articles_count"

	def recheck_orcid_button(self, obj):
		if not obj.pk:
			return "-"
		if not obj.ORCID:
			return "Author has no ORCID iD."
		url = reverse("admin:gregory_authors_recheck_orcid", args=[obj.pk])
		return format_html(
			'<a class="button" href="{}">Recheck ORCID now</a>', url
		)

	recheck_orcid_button.short_description = "Refresh from ORCID"

	def get_queryset(self, request):
		queryset = super().get_queryset(request)
		queryset = queryset.annotate(articles_count=models.Count("articles"))
		return queryset

	def get_inline_instances(self, request, obj=None):
		if not obj:  # If we're adding a new object, don't display inlines
			return []
		return super().get_inline_instances(request, obj)

	def merge_selected_authors(self, request, queryset):
		"""Merge two or more selected authors, using the same mechanics as the
		``merge_authors`` management command. ORCIDs must agree (blank ORCID is
		treated as compatible with any value) since stored values mix bare IDs
		and http/https URLs.
		"""
		if not self.has_delete_permission(request):
			raise PermissionDenied

		if queryset.count() < 2:
			self.message_user(
				request, "Select at least two authors to merge.", level=messages.ERROR
			)
			return

		try:
			orcid_id = shared_orcid(queryset)
		except ConflictingOrcidError as e:
			self.message_user(request, str(e), level=messages.ERROR)
			return

		authors = list(
			queryset.annotate(article_count=models.Count("articles")).order_by(
				"-article_count", "author_id"
			)
		)

		if "apply" in request.POST:
			try:
				author_to_keep = queryset.get(author_id=request.POST.get("keep_author"))
			except (Authors.DoesNotExist, ValueError, TypeError):
				self.message_user(
					request, "Choose which author to keep.", level=messages.ERROR
				)
				return

			others = [a for a in authors if a.author_id != author_to_keep.author_id]

			try:
				with transaction.atomic():
					if orcid_id and author_to_keep.ORCID != orcid_id:
						author_to_keep.ORCID = orcid_id
					_, transferred = merge_authors(author_to_keep, others)
			except OutreachConflictError as e:
				self.message_user(request, str(e), level=messages.ERROR)
				return
			except Exception:
				logger.exception(
					"Author merge failed (keep=%s, others=%s)",
					author_to_keep.author_id,
					[a.author_id for a in others],
				)
				self.message_user(
					request,
					"Merge failed due to an internal error. Check the server logs "
					"for details.",
					level=messages.ERROR,
				)
				return

			self.message_user(
				request,
				f"Merged {len(others)} author(s) into {author_to_keep.full_name} "
				f"(ID: {author_to_keep.author_id}); {transferred} article(s) transferred.",
			)
			return

		return render(
			request,
			"admin/gregory/authors/merge_confirmation.html",
			{
				"title": "Merge selected authors",
				"authors": authors,
				"default_keep_id": authors[0].author_id,
				"orcid_id": orcid_id,
				"opts": self.model._meta,
			},
		)

	merge_selected_authors.short_description = "Merge selected authors"
	merge_selected_authors.allowed_permissions = ("delete",)

	def get_urls(self):
		custom = [
			path(
				"<int:author_id>/recheck-orcid/",
				self.admin_site.admin_view(self.recheck_orcid_view),
				name="gregory_authors_recheck_orcid",
			),
		]
		return custom + super().get_urls()

	def recheck_orcid_view(self, request, author_id):
		"""Refresh country/biography for a single author from the ORCID public API.

		GET renders a confirmation page; the actual API call and save only
		happen on POST, since this is a state-changing action.
		"""
		author = self.get_object(request, author_id)
		if author is None:
			self.message_user(request, "Author not found.", level=messages.ERROR)
			return redirect("admin:gregory_authors_changelist")

		if not self.has_change_permission(request, author):
			raise PermissionDenied

		change_url = reverse("admin:gregory_authors_change", args=[author_id])

		if request.method != "POST":
			return render(
				request,
				"admin/gregory/authors/recheck_orcid_confirmation.html",
				{
					"title": f"Recheck ORCID for {author}",
					"author": author,
					"opts": self.model._meta,
				},
			)

		import orcid
		import requests
		from gregory.functions import normalize_orcid
		from gregory.services.orcid_sync import apply_orcid_record_to_author
		from subscriptions.management.commands.utils.get_credentials import (
			get_orcid_credentials,
		)

		if not author.ORCID:
			self.message_user(
				request, "This author has no ORCID iD.", level=messages.ERROR
			)
			return redirect(change_url)

		author_orcid_number = normalize_orcid(author.ORCID)
		if not author_orcid_number:
			self.message_user(
				request,
				"This author has an invalid ORCID iD value.",
				level=messages.ERROR,
			)
			return redirect(change_url)

		org = (
			Organization.objects.filter(teams__articles__authors=author)
			.distinct()
			.first()
		)
		if org is None:
			self.message_user(
				request,
				"Could not determine an organisation for this author (no articles assigned to a team).",
				level=messages.ERROR,
			)
			return redirect(change_url)

		orcid_key, orcid_secret = get_orcid_credentials(organization=org)
		if not orcid_key or not orcid_secret:
			self.message_user(
				request,
				f"ORCID credentials are not configured for organisation '{org}'.",
				level=messages.ERROR,
			)
			return redirect(change_url)

		try:
			orcid_api = orcid.PublicAPI(orcid_key, orcid_secret, sandbox=False)
			token = orcid_api.get_search_token_from_orcid()
			record = orcid_api.read_record_public(author_orcid_number, "record", token)
		except requests.exceptions.HTTPError as e:
			self.message_user(
				request,
				f"Failed to refresh data from ORCID: {e}",
				level=messages.ERROR,
			)
			return redirect(change_url)

		try:
			result = apply_orcid_record_to_author(
				author, record, change_reason_suffix="(manual recheck)"
			)
		except Authors.DoesNotExist:
			self.message_user(
				request,
				"This author no longer exists (it may have been merged or deleted).",
				level=messages.ERROR,
			)
			return redirect("admin:gregory_authors_changelist")
		if result.country_kept:
			self.message_user(
				request,
				"ORCID lists a different country, but the one set by hand was kept. "
				"Clear the country on this page to let ORCID set it again.",
				level=messages.WARNING,
			)
		if result.changed_fields:
			self.message_user(
				request, f"Refreshed {' and '.join(result.changed_fields)} from ORCID."
			)
		elif not result.country_kept:
			self.message_user(request, "No new data found on ORCID.")

		return redirect(change_url)


# Maps each stored weight (content type → field) to the admin form field that
# edits it. Keeps the JSON ``match_weights`` column out of the form in favour of
# friendly per-field integer inputs.
TEAMCATEGORY_WEIGHT_FIELDS = {
	"article": {
		"title": "weight_article_title",
		"summary": "weight_article_summary",
	},
	"trial": {
		"title": "weight_trial_title",
		"summary": "weight_trial_summary",
		"scientific_title": "weight_trial_scientific_title",
		"intervention": "weight_trial_intervention",
		"primary_outcome": "weight_trial_primary_outcome",
		"secondary_outcome": "weight_trial_secondary_outcome",
		"therapeutic_areas": "weight_trial_therapeutic_areas",
	},
	"patent": {
		"title": "weight_patent_title",
		"summary": "weight_patent_summary",
		"claims": "weight_patent_claims",
	},
}


class TeamCategoryAdminForm(TeamScopedRelationsFormMixin, forms.ModelForm):
	# A category's subjects may only be the user's teams' (the team field is
	# scoped in TeamCategoryAdmin.formfield_for_foreignkey).
	scoped_relations = {"subjects": "team__id"}

	"""Edits TeamCategory matching settings, exposing the per-field weights stored
	in the ``match_weights`` JSON column as friendly integer inputs."""

	weight_article_title = forms.IntegerField(min_value=0, label="Title")
	weight_article_summary = forms.IntegerField(min_value=0, label="Summary")
	weight_trial_title = forms.IntegerField(min_value=0, label="Title")
	weight_trial_summary = forms.IntegerField(min_value=0, label="Summary")
	weight_trial_scientific_title = forms.IntegerField(
		min_value=0, label="Scientific title"
	)
	weight_trial_intervention = forms.IntegerField(min_value=0, label="Intervention")
	weight_trial_primary_outcome = forms.IntegerField(
		min_value=0, label="Primary outcome"
	)
	weight_trial_secondary_outcome = forms.IntegerField(
		min_value=0, label="Secondary outcome"
	)
	weight_trial_therapeutic_areas = forms.IntegerField(
		min_value=0, label="Therapeutic areas"
	)
	weight_patent_title = forms.IntegerField(min_value=0, label="Title")
	weight_patent_summary = forms.IntegerField(min_value=0, label="Abstract")
	weight_patent_claims = forms.IntegerField(min_value=0, label="Claims")

	class Meta:
		model = TeamCategory
		exclude = ["match_weights"]

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		if self.instance and self.instance.pk:
			weights = {
				content_type: self.instance.get_match_weights(content_type)
				for content_type in TEAMCATEGORY_WEIGHT_FIELDS
			}
		else:
			weights = default_match_weights()
		for content_type, fmap in TEAMCATEGORY_WEIGHT_FIELDS.items():
			ct_weights = weights.get(content_type, {})
			for field_key, form_field in fmap.items():
				self.fields[form_field].initial = ct_weights.get(field_key, 0)

	def save(self, commit=True):
		instance = super().save(commit=False)
		instance.match_weights = {
			content_type: {
				field_key: self.cleaned_data[form_field]
				for field_key, form_field in fmap.items()
			}
			for content_type, fmap in TEAMCATEGORY_WEIGHT_FIELDS.items()
		}
		if commit:
			instance.save()
			self.save_m2m()
		return instance


class MedicineCategoryAssignmentForm(forms.ModelForm):
	"""A saved link keeps its medicine: picking a different one would turn an automatic
	link into something the matcher never made."""

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		if self.instance.pk and "medicine" in self.fields:
			self.fields["medicine"].disabled = True


class MedicineCategoryAssignmentFormSet(forms.BaseInlineFormSet):
	"""Removing an automatic link suppresses it instead of deleting it.

	A deleted automatic row would come back on the next match_medicines run. A suppressed
	one is never recreated. It is saved (not updated in bulk) so its history row names the
	editor. Manual links are the editor's own and delete normally."""

	def delete_existing(self, obj, commit=True):
		if obj.source != CategoryAssignmentSource.AUTOMATIC:
			return super().delete_existing(obj, commit=commit)
		if commit and not obj.suppressed:
			obj.suppressed = True
			obj.save(update_fields=["suppressed"])
		# The change message should say "changed", not "deleted": the row is still there.
		if obj in self.deleted_objects:
			self.deleted_objects.remove(obj)
			self.changed_objects.append((obj, ["suppressed"]))


class MedicineCategoryAssignmentInline(TeamEditInlineMixin, admin.TabularInline):
	"""EMA and FDA medicines linked to a category. Editors of the category's team add manual
	links, tick ``suppressed`` or remove a link; the matcher keeps the automatic ones current."""

	model = MedicineCategoryAssignment
	form = MedicineCategoryAssignmentForm
	formset = MedicineCategoryAssignmentFormSet
	extra = 0
	autocomplete_fields = ["medicine"]
	fields = ("medicine", "medicine_regulator", "medicine_status", "matched_on", "source", "suppressed")
	readonly_fields = ("medicine_regulator", "medicine_status", "matched_on", "source")
	verbose_name = "Medicine"
	verbose_name_plural = "Medicines"

	def get_queryset(self, request):
		return super().get_queryset(request).select_related("medicine").order_by("medicine__name")

	@admin.display(description="Regulator")
	def medicine_regulator(self, obj):
		return obj.medicine.get_regulator_display() if obj.medicine_id else "-"

	@admin.display(description="Status")
	def medicine_status(self, obj):
		return obj.medicine.status if obj.medicine_id else "-"


@admin.register(TeamCategory)
class TeamCategoryAdmin(
	RecordDatesAdminMixin,
	TopLabsAdminMixin,
	HideLabLinksOnDeleteMixin,
	TeamEditMixin,
	OrganizationFilterMixin,
	ReassignToTeamMixin,
	RequestFormMixin,
	OrgScopedHistoryMixin,
	SimpleHistoryAdmin,
):
	form = TeamCategoryAdminForm
	top_labs_link_model = LabCategory
	top_labs_topic_field = "category"

	def formfield_for_foreignkey(self, db_field, request, **kwargs):
		# Without this the team picker lists, and accepts, every team, and a
		# category put on another team writes category assignments onto that
		# team's content.
		if db_field.name == "team" and not request.user.is_superuser:
			kwargs["queryset"] = Team.objects.filter(pk__in=user_team_ids(request.user))
		return super().formfield_for_foreignkey(db_field, request, **kwargs)
	list_display = (
		"category_name",
		"team",
		"category_type",
		"modality",
		"display_match_scope",
		"article_count",
		"trial_count",
		"patent_count",
		"medicine_count",
		"display_subjects",
	)
	inlines = [MedicineCategoryAssignmentInline]
	list_editable = ("modality",)
	list_per_page = 100
	search_fields = ("category_name", "team__name", "subjects__subject_name")
	list_filter = [
		"category_type",
		"modality",
		"match_scope",
		("team", OrganizationRestrictedFieldListFilter),
		("subjects", OrganizationRestrictedFieldListFilter),
	]
	filter_horizontal = ("subjects",)
	actions = ["reassign_to_team_action"]
	fieldsets = (
		(
			None,
			{
				"fields": (
					"team",
					"category_name",
					"category_slug",
					"category_description",
					"subjects",
					"category_type",
					"modality",
				)
			},
		),
		(
			"Matching",
			{
				"fields": (
					"category_terms",
					"category_exclude_terms",
					"match_scope",
					"match_min_score_articles",
					"match_min_score_trials",
					"match_min_score_patents",
				),
				"description": (
					"Automatic categories match content whose in-scope fields contain these "
					"terms and whose score reaches the minimum. A fixed bonus of 2 points per "
					"unique matched term is added on top of the field weights below. In "
					"'Title only' scope every field except the title is ignored. "
					"Articles are scored on up to 2 fields; trials on up to 7, so separate "
					"thresholds let you tune both independently. Content containing any "
					"excluded term in a searched field is never assigned automatically, "
					"whatever its score."
				),
			},
		),
		(
			"Medicines (EMA)",
			{
				"fields": ("medicine_terms", "medicine_include_combinations"),
				"description": (
					"Links EMA's authorised medicines to this category by substance name. "
					"Intervention categories (small molecule, antibody / biologic, cell / "
					"gene therapy, natural product) use their category terms; fill in the "
					"patterns below to use different ones. Every other category gets "
					"medicines only through these patterns. Use * for a wildcard over the "
					"whole substance name, e.g. *cabtagene* and tisagenlecleucel for CAR-T. "
					"A medicine links only when EMA approved it for one of the category's "
					"subjects' EMA therapeutic areas, when they have any. Medicines are "
					"matched on every pipeline run; remove a wrong link in the table below."
				),
			},
		),
		(
			"Article score weights",
			{"fields": ("weight_article_title", "weight_article_summary")},
		),
		(
			"Trial score weights",
			{
				"classes": ("collapse",),
				"fields": (
					"weight_trial_title",
					"weight_trial_summary",
					"weight_trial_scientific_title",
					"weight_trial_intervention",
					"weight_trial_primary_outcome",
					"weight_trial_secondary_outcome",
					"weight_trial_therapeutic_areas",
				),
			},
		),
		(
			"Patent score weights",
			{
				"classes": ("collapse",),
				"fields": (
					"weight_patent_title",
					"weight_patent_summary",
					"weight_patent_claims",
				),
			},
		),
	)

	# Form fields that affect which articles/trials match the category
	MATCHING_CONFIG_FIELDS = {
		"category_terms",
		"category_exclude_terms",
		"subjects",
		"category_type",
		"match_scope",
		"match_min_score_articles",
		"match_min_score_trials",
		"match_min_score_patents",
		"weight_patent_title",
		"weight_patent_summary",
		"weight_patent_claims",
		"weight_article_title",
		"weight_article_summary",
		"weight_trial_title",
		"weight_trial_summary",
		"weight_trial_scientific_title",
		"weight_trial_intervention",
		"weight_trial_primary_outcome",
		"weight_trial_secondary_outcome",
		"weight_trial_therapeutic_areas",
	}

	# Form fields the medicine rule reads (see gregory/services/medicine_matching.py):
	# a change to any of them re-links the category's medicines.
	MEDICINE_MATCHING_FIELDS = {
		"category_terms",
		"category_exclude_terms",
		"subjects",
		"category_type",
		"modality",
		"medicine_terms",
		"medicine_include_combinations",
	}

	def save_related(self, request, form, formsets, change):
		"""Re-match an automatic category as soon as its configuration is saved.

		Runs after the subjects M2M is saved, so the matcher sees the full
		configuration. New automatic categories are backfilled immediately;
		edited ones are re-matched only when a field that affects matching
		changed. Manual categories are never touched. Articles and trials
		(MATCHING_CONFIG_FIELDS) and medicines (MEDICINE_MATCHING_FIELDS)
		depend on different fields, so each is checked on its own.
		"""
		super().save_related(request, form, formsets, change)
		category = form.instance
		if category.category_type != CategoryType.AUTOMATIC:
			return
		changed = set(form.changed_data)
		if not change or self.MATCHING_CONFIG_FIELDS & changed:
			self._rematch_content(request, category, change)
		if not change or self.MEDICINE_MATCHING_FIELDS & changed:
			self._link_medicines(request, category)

	def _link_medicines(self, request, category):
		"""Link the category's medicines now, inside a savepoint so a failure rolls
		back only the links and never the category save."""
		try:
			with transaction.atomic():
				counts = link_category(category)
		except Exception as exc:
			logger.exception("Could not link medicines for category %s", category.pk)
			self.message_user(
				request,
				f"Could not link the medicines of '{category.category_name}' now ({exc}); "
				"the pipeline will link them on its next run.",
				messages.WARNING,
			)
			return
		linked = counts["created"] + counts["kept"] + counts["updated"]
		self.message_user(
			request,
			f"{linked} medicines linked to '{category.category_name}'.",
			messages.SUCCESS,
		)

	def _rematch_content(self, request, category, change):
		verb = "Re-matched" if change else "Backfilled"
		try:
			call_command("rebuild_categories", category=category.pk, stdout=StringIO())
			self.message_user(
				request,
				f"{verb} '{category.category_name}': {category.articles.count()} articles "
				f"and {category.trials.count()} trials assigned.",
				messages.SUCCESS,
			)
		except Exception as exc:
			self.message_user(
				request,
				f"Could not re-match '{category.category_name}' now ({exc}); "
				"the pipeline will categorize it on its next run.",
				messages.WARNING,
			)

	def get_queryset(self, request):
		"""Add prefetch_related to avoid multiple DB queries"""
		return (
			super()
			.get_queryset(request)
			.prefetch_related("subjects", "articles")
			.annotate(
				medicine_total=models.Count(
					"medicine_assignments",
					filter=Q(medicine_assignments__suppressed=False),
					distinct=True,
				)
			)
		)

	def article_count(self, obj):
		"""Display number of articles in this category"""
		return obj.articles.count()

	article_count.short_description = "Articles"

	@admin.display(description="Trials")
	def trial_count(self, obj):
		return obj.trials.count()

	@admin.display(description="Patents")
	def patent_count(self, obj):
		return obj.patents.count()

	@admin.display(description="Medicines", ordering="medicine_total")
	def medicine_count(self, obj):
		return obj.medicine_total

	@admin.display(description="Match scope", ordering="match_scope")
	def display_match_scope(self, obj):
		"""Human-readable label for the category's match scope."""
		return obj.get_match_scope_display()

	def display_subjects(self, obj):
		"""Display subjects as a comma-separated list"""
		subjects = list(obj.subjects.all())
		if len(subjects) == 0:
			return "-"
		elif len(subjects) <= 3:
			return ", ".join(str(subject) for subject in subjects)
		else:
			return f"{', '.join(str(subject) for subject in subjects[:3])} (+{len(subjects) - 3})"

	display_subjects.short_description = "Subjects"


class TeamSubjectInline(TeamEditInlineMixin, admin.TabularInline):
	model = Subject
	extra = 0
	fields = ("subject_name", "subject_slug", "auto_predict", "ml_consensus_type")
	readonly_fields = (
		"subject_name",
		"subject_slug",
		"auto_predict",
		"ml_consensus_type",
	)
	show_change_link = True
	verbose_name = "Subject"
	verbose_name_plural = "Subjects"
	classes = ("collapse",)
	can_delete = False

	def has_add_permission(self, request, obj=None):
		return False


class OrganizationSiteInline(admin.TabularInline):
	"""Inline to manage sites associated with an organization."""

	model = OrganizationSite
	formset = OrganizationSiteFormSet
	extra = 1
	fields = ("site", "is_default")
	verbose_name = "Site"
	verbose_name_plural = "Sites"


class OrganizationCredentialsForm(PostmarkPasswordFormMixin):
	class Meta:
		model = OrganizationCredentials
		fields = "__all__"


class OrganizationCredentialsInline(PostmarkInlineMixin, admin.StackedInline):
	"""Inline to manage Postmark/ORCID/EPO OPS credentials for an organization."""

	model = OrganizationCredentials
	form = OrganizationCredentialsForm
	extra = 0
	max_num = 1
	fields = (
		"postmark_api_token",
		"postmark_api_url",
		*WEBHOOK_FIELDS,
		"regenerate_webhook_password",
		"orcid_client_id",
		"orcid_client_secret",
		"epo_ops_consumer_key",
		"epo_ops_consumer_secret",
		"ncbi_api_key",
		"ncbi_email",
		"ncbi_tool",
	)
	verbose_name = "Credentials"
	verbose_name_plural = "Credentials"
	def webhook_username(self, obj):
		return organization_username(obj.organization_id)

	def webhook_host(self, obj):
		return organization_api_host(obj.organization_id)


class OrganizationApiSettingsInline(admin.StackedInline):
	"""Inline to manage API visibility settings for an organization."""

	model = OrganizationApiSettings
	extra = 0
	max_num = 1
	fields = ("make_api_public",)
	verbose_name = "API settings"
	verbose_name_plural = "API settings"
	can_delete = False

	def has_add_permission(self, request, obj=None):
		return False


class OrganizationTeamInline(admin.TabularInline):
	"""Inline to display teams belonging to an organization."""

	model = Team
	extra = 0
	fields = ("name", "slug")
	readonly_fields = ("name", "slug")
	show_change_link = True
	verbose_name = "Team"
	verbose_name_plural = "Teams"
	can_delete = False

	def has_add_permission(self, request, obj=None):
		return False


admin.site.unregister(Organization)

# "View on site" would link to django-organizations' own pages, which are not
# in admin/urls.py.
for _model in (OrganizationUser, OrganizationInvitation):
	admin.site.get_model_admin(_model).view_on_site = False


@admin.register(Organization)
class OrganizationAdmin(OrganizationFootprintAdminMixin, BaseOrganizationAdmin):
	"""Custom Organization admin that shows associated teams, and what a delete
	would touch (see OrganizationFootprintAdminMixin)."""

	list_display = [
		"name",
		"delete_check",
		"users_count",
		"teams_count",
		"lists_count",
		"announcements_count",
		"sites_count",
		"api_keys_count",
		"credentials_count",
		"other_objects",
		"slug",
	]
	readonly_fields = ("lists_display",)
	view_on_site = False

	def get_fieldsets(self, request, obj=None):
		fieldsets = list(super().get_fieldsets(request, obj))
		if obj is not None:
			fieldsets.append(("Lists", {"fields": ("lists_display",)}))
		return fieldsets

	def get_inline_instances(self, request, obj=None):
		inlines = super().get_inline_instances(request, obj)
		if obj is not None:
			inlines.append(OrganizationTeamInline(self.model, self.admin_site))
			inlines.append(OrganizationSiteInline(self.model, self.admin_site))
			inlines.append(OrganizationCredentialsInline(self.model, self.admin_site))
			inlines.append(OrganizationApiSettingsInline(self.model, self.admin_site))
		return inlines

	def lists_display(self, obj):
		from subscriptions.models import Lists

		lists = list(
			Lists.objects.filter(team__organization=obj)
			.select_related("team")
			.order_by("team__name", "list_name")
		)
		if not lists:
			return "-"
		from django.utils.html import format_html_join

		items = format_html_join(
			"",
			'<li><a href="{}">{}</a> <span style="color:#666;font-size:0.9em">({})</span></li>',
			(
				(
					reverse("admin:subscriptions_lists_change", args=[lst.pk]),
					lst.list_name,
					lst.team.name,
				)
				for lst in lists
			),
		)
		return format_html('<ul style="margin:0;padding-left:1.2em">{}</ul>', items)

	lists_display.short_description = "Lists"


class TeamSourceInline(TeamEditInlineMixin, admin.TabularInline):
	model = Sources
	extra = 0
	fields = ("name", "source_for", "method", "subject", "active")
	readonly_fields = ("name", "source_for", "method", "subject", "active")
	show_change_link = True
	verbose_name = "Source"
	verbose_name_plural = "Sources"
	classes = ("collapse",)
	can_delete = False

	def has_add_permission(self, request, obj=None):
		return False


class TeamCategoryInline(TeamEditInlineMixin, admin.TabularInline):
	model = TeamCategory
	extra = 0
	fields = ("category_name", "category_slug", "category_description")
	readonly_fields = ("category_name", "category_slug", "category_description")
	show_change_link = True
	verbose_name = "Category"
	verbose_name_plural = "Categories"
	classes = ("collapse",)
	can_delete = False

	def has_add_permission(self, request, obj=None):
		return False


class TeamAdminForm(forms.ModelForm):
	"""Custom form for Team admin that allows creating organization and team together"""

	team_name = forms.CharField(
		max_length=200,
		required=False,
		help_text="Enter team name, or select an existing organization below.",
	)

	class Meta:
		model = Team
		fields = [
			"organization",
			"slug",
			"api_listed",
		]  # Exclude 'name' since we use 'team_name' instead

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)

		# If editing an existing team, populate the team_name field with the actual team name
		if self.instance and self.instance.pk:
			self.fields["team_name"].initial = self.instance.name
			# For existing teams, team_name updates the actual team name
			self.fields["team_name"].help_text = "Team name within the organization."

		# Make organization field optional for new teams
		if not self.instance.pk:
			self.fields["organization"].required = False
			self.fields[
				"organization"
			].help_text = "Select an existing organization, or leave blank to create a new one with the team name above."

	def clean(self):
		cleaned_data = super().clean()
		team_name = cleaned_data.get("team_name")
		organization = cleaned_data.get("organization")

		# For new teams, require either team_name or organization
		if not self.instance.pk:
			if not team_name and not organization:
				raise forms.ValidationError(
					"Please provide either a team name or select an existing organization."
				)
		else:
			# For existing teams, always require a team name
			if not team_name:
				raise forms.ValidationError("Team name is required.")

		# Check for unique team name within organization
		if team_name and organization:
			existing_team = Team.objects.filter(
				organization=organization, name=team_name
			).exclude(pk=self.instance.pk if self.instance.pk else None)

			if existing_team.exists():
				raise forms.ValidationError(
					f"A team named '{team_name}' already exists in organization '{organization.name}'."
				)

		return cleaned_data

	def save(self, commit=True):
		from django.utils.text import slugify
		from organizations.models import Organization

		team_name = self.cleaned_data.get("team_name")
		organization = self.cleaned_data.get("organization")

		# For new teams, create organization if team_name is provided and no organization selected
		if not self.instance.pk:
			if organization:
				# If organization is selected, use it
				self.instance.organization = organization
				self.instance.name = team_name or organization.name
				# Auto-generate slug if not provided
				if not self.instance.slug:
					self.instance.slug = slugify(
						f"{organization.name}-{team_name or 'team'}"
					)
			elif team_name:
				# If only team_name is provided, create new organization
				organization = Organization.objects.create(name=team_name.strip())
				self.instance.organization = organization
				self.instance.name = team_name.strip()

				# Auto-generate slug if not provided
				if not self.instance.slug:
					self.instance.slug = slugify(team_name)
		else:
			# For existing teams, update the name
			if team_name:
				self.instance.name = team_name.strip()

		return super().save(commit)


class TeamMembersInline(TeamEditInlineMixin, admin.TabularInline):
	model = Team.members.through
	extra = 1
	verbose_name = "Member"
	verbose_name_plural = "Members"
	classes = ("collapse",)
	autocomplete_fields = ["user"]


class TeamListsInline(TeamEditInlineMixin, admin.TabularInline):
	"""Inline to display lists belonging to a team."""

	model = apps.get_model("subscriptions", "Lists")
	extra = 0
	fields = ("list_name", "list_description", "weekly_digest", "admin_summary")
	readonly_fields = (
		"list_name",
		"list_description",
		"weekly_digest",
		"admin_summary",
	)
	show_change_link = True
	verbose_name = "List"
	verbose_name_plural = "Lists"
	classes = ("collapse",)
	can_delete = False

	def has_add_permission(self, request, obj=None):
		return False


def _ensure_user_in_organization(user, organization):
	"""Add user to organization if not already a member."""
	if not OrganizationUser.objects.filter(
		user=user, organization=organization
	).exists():
		OrganizationUser.objects.create(user=user, organization=organization)


class ReassignTeamForm(forms.Form):
	"""Intermediate form for the 'Reassign to team' admin action."""

	target_team = forms.ModelChoiceField(
		queryset=Team.objects.none(),  # filled dynamically
		label="Target team",
		help_text="All objects will be moved to this team. Must be in the same organisation.",
	)
	conflict = forms.ChoiceField(
		choices=[
			("skip", "Skip — leave conflicting subjects on the old team"),
			("rename", "Rename — append a suffix to conflicting subject slugs"),
			("merge", "Merge — fold conflicting subjects into the existing one"),
		],
		initial="skip",
		label="Subject slug conflict handling",
	)


@admin.register(Team)
class TeamAdmin(RecordDatesAdminMixin, OrganizationFilterMixin, admin.ModelAdmin):
	form = TeamAdminForm
	inlines = [
		TeamMembersInline,
		TeamSubjectInline,
		TeamCategoryInline,
		TeamSourceInline,
		TeamListsInline,
	]
	list_display = [
		"id",
		"formatted_team_name",
		"organization_link",
		"slug",
		"subjects_count",
		"sources_count",
		"active_badge",
	]
	list_display_links = ["id", "formatted_team_name"]
	list_filter = ["organization", "is_active"]
	search_fields = ["name", "organization__name", "slug"]
	actions = [
		"soft_delete_teams",
		"reassign_to_team",
		"hard_delete_empty_inactive_teams",
	]

	fieldsets = (
		(None, {"fields": ("team_name", "organization", "slug", "is_active")}),
		(
			"API visibility",
			{
				"fields": ("api_listed",),
				"description": (
					"Whether this team appears in GET /teams/. Seeded from the teams "
					"that own a subject in a public site's scope, then free to override "
					"in either direction. Gates listing only — it does not hide this "
					"team's articles or trials, which are governed by subject scope."
				),
			},
		),
	)
	readonly_fields = ("organization_link",)

	# A team's settings and members are access control: membership is what
	# lets someone edit the team's content, and joining a team adds the person
	# to its organisation. Staff can view teams; only superusers change them.
	def has_add_permission(self, request):
		return request.user.is_superuser and super().has_add_permission(request)

	def has_change_permission(self, request, obj=None):
		return request.user.is_superuser and super().has_change_permission(request, obj)

	def has_delete_permission(self, request, obj=None):
		return request.user.is_superuser and super().has_delete_permission(request, obj)

	def get_queryset(self, request):
		# Show all teams (active and inactive) in the admin.
		qs = Team.all_objects.select_related("organization").prefetch_related(
			"subjects", "sources", "members"
		)
		# Apply organisation-based filtering from OrganizationFilterMixin if needed.
		if not request.user.is_superuser:
			user_orgs = get_user_organizations(request.user)
			if user_orgs is not None:
				qs = qs.filter(organization__in=user_orgs)
		return qs

	# ------------------------------------------------------------------ #
	# Display helpers                                                      #
	# ------------------------------------------------------------------ #

	def organization_link(self, obj):
		if obj.organization_id:
			url = reverse(
				"admin:organizations_organization_change", args=[obj.organization_id]
			)
			return format_html('<a href="{}">{}</a>', url, obj.organization.name)
		return "-"

	organization_link.short_description = "Organisation"
	organization_link.admin_order_field = "organization__name"

	def formatted_team_name(self, obj):
		if obj.is_active:
			return format_html("<strong>{}</strong>", obj.name)
		return format_html(
			'<strong style="color:#999;text-decoration:line-through;">{}</strong> '
			'<span style="color:#c0392b;font-size:0.85em;">[inactive]</span>',
			obj.name,
		)

	formatted_team_name.short_description = "Team Name"
	formatted_team_name.admin_order_field = "name"

	def active_badge(self, obj):
		if obj.is_active:
			return format_html(
				'<span style="color:green;font-weight:bold;">{}</span>', "✓ Active"
			)
		return format_html(
			'<span style="color:#c0392b;font-weight:bold;">{}</span>', "✗ Inactive"
		)

	active_badge.short_description = "Status"
	active_badge.admin_order_field = "is_active"

	def subjects_count(self, obj):
		return obj.subjects.count()

	subjects_count.short_description = "Subjects"

	def sources_count(self, obj):
		return obj.sources.count()

	sources_count.short_description = "Sources"

	# ------------------------------------------------------------------ #
	# Soft-delete: override delete_model and delete_queryset               #
	# ------------------------------------------------------------------ #

	def delete_model(self, request, obj):
		"""Soft-delete a single team from the change view."""
		obj.delete()  # calls Team.delete() which sets is_active=False

	def delete_queryset(self, request, queryset):
		"""Soft-delete all selected teams from the list view."""
		for team in queryset:
			team.delete()

	# ------------------------------------------------------------------ #
	# Admin actions                                                        #
	# ------------------------------------------------------------------ #

	@admin.action(permissions=["delete"], description="Deactivate selected teams (soft delete)")
	def soft_delete_teams(self, request, queryset):
		count = 0
		for team in queryset:
			if team.is_active:
				team.delete()
				count += 1
		self.message_user(request, f"{count} team(s) deactivated.")

	@admin.action(permissions=["change"], description="Reassign all objects to another team…")
	def reassign_to_team(self, request, queryset):
		from gregory.services.team_reassignment import reassign_team

		# Step 1 — show the intermediate form.
		if "apply" not in request.POST:
			# Build queryset of valid target teams: active, not in the selection,
			# but sharing the same organisation as the selected teams.
			org_ids = queryset.values_list("organization_id", flat=True).distinct()
			target_qs = Team.objects.filter(organization_id__in=org_ids).exclude(
				pk__in=queryset.values_list("pk", flat=True)
			)
			form = ReassignTeamForm()
			form.fields["target_team"].queryset = target_qs
			return render(
				request,
				"admin/gregory/team/reassign_intermediate.html",
				{
					"title": "Reassign team objects",
					"teams": queryset,
					"form": form,
					"action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
				},
			)

		# Step 2 — process the form.
		org_ids = queryset.values_list("organization_id", flat=True).distinct()
		target_qs = Team.objects.filter(organization_id__in=org_ids).exclude(
			pk__in=queryset.values_list("pk", flat=True)
		)
		form = ReassignTeamForm(request.POST)
		form.fields["target_team"].queryset = target_qs

		if not form.is_valid():
			self.message_user(
				request, "Invalid form — please try again.", level=messages.ERROR
			)
			return

		to_team = form.cleaned_data["target_team"]
		conflict = form.cleaned_data["conflict"]

		errors = []
		for from_team in queryset:
			try:
				report = reassign_team(
					from_team=from_team, to_team=to_team, conflict=conflict
				)
				self.message_user(
					request,
					f"Reassigned '{from_team.name}' → '{to_team.name}': "
					f"{len(report.subjects_moved)} subjects, {report.sources_moved} sources, "
					f"{report.lists_moved} lists moved.",
				)
			except ValueError as exc:
				errors.append(str(exc))

		if errors:
			self.message_user(
				request, "Errors: " + "; ".join(errors), level=messages.ERROR
			)

	@admin.action(permissions=["delete"], description="Hard-delete selected inactive teams (only if empty)")
	def hard_delete_empty_inactive_teams(self, request, queryset):
		deleted = 0
		skipped = []
		for team in queryset:
			if team.is_active:
				skipped.append(f"'{team.name}' is still active")
				continue
			has_objects = (
				team.subjects.exists()
				or team.sources.exists()
				or team.categories.exists()
				or team.lists.exists()
				or team.prediction_run_logs.exists()
			)
			if has_objects:
				skipped.append(
					f"'{team.name}' still has related objects — reassign first"
				)
				continue
			team.hard_delete()
			deleted += 1

		if deleted:
			self.message_user(request, f"{deleted} team(s) permanently deleted.")
		if skipped:
			self.message_user(
				request, "Skipped: " + "; ".join(skipped), level=messages.WARNING
			)

	# ------------------------------------------------------------------ #
	# URLs for custom views                                                #
	# ------------------------------------------------------------------ #

	def get_urls(self):
		from django.urls import path as url_path

		urls = super().get_urls()
		custom = [
			url_path(
				"<int:team_id>/reassign/",
				self.admin_site.admin_view(self.reassign_view),
				name="gregory_team_reassign",
			),
		]
		return custom + urls

	def reassign_view(self, request, team_id):
		"""Detail-level reassign view (accessible from the change form)."""
		from gregory.services.team_reassignment import reassign_team

		# Through get_queryset, so another organisation's team is a 404.
		from_team = self.get_queryset(request).filter(pk=team_id).first()
		if from_team is None:
			raise Http404("Team not found.")
		if not self.has_change_permission(request, from_team):
			raise PermissionDenied
		org_id = from_team.organization_id
		target_qs = Team.objects.filter(organization_id=org_id).exclude(pk=team_id)

		if request.method == "POST":
			form = ReassignTeamForm(request.POST)
			form.fields["target_team"].queryset = target_qs
			if form.is_valid():
				to_team = form.cleaned_data["target_team"]
				conflict = form.cleaned_data["conflict"]
				try:
					report = reassign_team(
						from_team=from_team, to_team=to_team, conflict=conflict
					)
					self.message_user(
						request, f"Reassignment complete.\n{report.summary()}"
					)
				except ValueError as exc:
					self.message_user(request, str(exc), level=messages.ERROR)
				return self._response_post_save(request, from_team)
		else:
			form = ReassignTeamForm()
			form.fields["target_team"].queryset = target_qs

		return render(
			request,
			"admin/gregory/team/reassign_intermediate.html",
			{
				"title": f'Reassign objects from "{from_team}"',
				"teams": [from_team],
				"form": form,
				"action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
				"original": from_team,
				"opts": self.model._meta,
			},
		)

	def save_related(self, request, form, formsets, change):
		super().save_related(request, form, formsets, change)
		# Auto-add new members to the team's organization
		team = form.instance
		if team.organization_id:
			for user in team.members.all():
				_ensure_user_in_organization(user, team.organization)


@admin.register(PredictionRunLog)
class PredictionRunLogAdmin(TeamEditMixin, OrganizationFilterMixin, admin.ModelAdmin):
	list_display = [
		"id",
		"team",
		"subject",
		"run_type",
		"algorithm",
		"model_version",
		"run_started",
		"run_finished",
		"status_label",
		"triggered_by",
	]
	list_filter = [
		DateRangeFilter,
		"team",
		"subject",
		"run_type",
		"algorithm",
		"success",
		"model_version",
	]
	search_fields = [
		"team__organization__name",
		"subject__subject_name",
		"model_version",
		"triggered_by",
		"algorithm",
	]
	readonly_fields = ["run_started"]  # Auto-populated field
	date_hierarchy = "run_started"
	actions = ["mark_as_failed", "mark_as_successful", "export_as_csv"]

	fieldsets = (
		(
			"Run Information",
			{
				"fields": (
					"team",
					"subject",
					"run_type",
					"algorithm",
					"model_version",
					"triggered_by",
				),
			},
		),
		(
			"Status",
			{
				"fields": ("run_started", "run_finished", "success", "error_message"),
			},
		),
	)

	def status_label(self, obj):
		if obj.success is True:
			color, label = "green", "Success"
		elif obj.success is False:
			color, label = "red", "Failed"
		else:
			color, label = "orange", "Running"
		return format_html(
			'<span style="color: {}; font-weight: bold;">{}</span>',
			color,
			label,
		)

	status_label.short_description = "Status"

	def get_queryset(self, request):
		# Order by most recent runs first
		return super().get_queryset(request).order_by("-run_started")

	def mark_as_failed(self, request, queryset):
		"""Mark selected unfinished runs as failed"""
		from django.utils import timezone

		# Only update runs that are still in progress (success is None)
		updated = queryset.filter(success__isnull=True).update(
			success=False,
			run_finished=timezone.now(),
			error_message="Manually marked as failed by admin.",
		)

		if updated == 0:
			self.message_user(request, "No unfinished runs were selected.")
		else:
			self.message_user(
				request, f"Successfully marked {updated} run(s) as failed."
			)

	mark_as_failed.short_description = "Mark selected unfinished runs as failed"
	mark_as_failed.allowed_permissions = ("change",)

	def mark_as_successful(self, request, queryset):
		"""Mark selected unfinished runs as successful"""
		from django.utils import timezone

		# Only update runs that are still in progress (success is None)
		updated = queryset.filter(success__isnull=True).update(
			success=True, run_finished=timezone.now()
		)

		if updated == 0:
			self.message_user(request, "No unfinished runs were selected.")
		else:
			self.message_user(
				request, f"Successfully marked {updated} run(s) as successful."
			)

	mark_as_successful.short_description = "Mark selected unfinished runs as successful"
	mark_as_successful.allowed_permissions = ("change",)

	def export_as_csv(self, request, queryset):
		"""Export selected logs to CSV file"""
		meta = self.model._meta
		field_names = [
			"id",
			"team",
			"subject",
			"run_type",
			"algorithm",
			"model_version",
			"run_started",
			"run_finished",
			"success",
			"triggered_by",
			"error_message",
		]

		response = HttpResponse(content_type="text/csv")
		response["Content-Disposition"] = (
			f"attachment; filename={meta.verbose_name_plural}.csv"
		)

		writer = csv.writer(response)
		writer.writerow([field for field in field_names])

		for obj in queryset:
			row = []
			for field in field_names:
				if field == "team":
					value = str(getattr(obj, field))
				elif field == "subject":
					value = str(getattr(obj, field))
				elif field == "run_type":
					value = obj.get_run_type_display()
				else:
					value = getattr(obj, field)
				row.append(value)
			writer.writerow(row)

		return response

	export_as_csv.short_description = "Export selected logs to CSV"
	export_as_csv.allowed_permissions = ("view",)

	def changelist_view(self, request, extra_context=None):
		# Add dashboard statistics to the context, from the user's own
		# organisations' runs only.
		extra_context = extra_context or {}
		runs = self.get_queryset(request)

		# Training runs statistics
		extra_context["training_success_count"] = runs.filter(
			run_type="train", success=True
		).count()
		extra_context["training_failed_count"] = runs.filter(
			run_type="train", success=False
		).count()
		extra_context["training_running_count"] = runs.filter(
			run_type="train", success__isnull=True
		).count()

		# Prediction runs statistics
		extra_context["prediction_success_count"] = runs.filter(
			run_type="predict", success=True
		).count()
		extra_context["prediction_failed_count"] = runs.filter(
			run_type="predict", success=False
		).count()
		extra_context["prediction_running_count"] = runs.filter(
			run_type="predict", success__isnull=True
		).count()

		# Recent runs (last 10)
		extra_context["recent_runs"] = runs.order_by("-run_started")[:10]

		return super().changelist_view(request, extra_context=extra_context)

	def get_urls(self):
		urls = super().get_urls()
		custom_urls = [
			path(
				"ml-coverage/",
				self.admin_site.admin_view(self.ml_coverage_view),
				name="predictionrunlog_ml_coverage",
			),
		]
		return custom_urls + urls

	def ml_coverage_view(self, request):
		"""View to show ML coverage across teams and subjects"""
		if not self.has_view_permission(request):
			raise PermissionDenied

		teams = Team.objects.prefetch_related("subjects")
		all_subjects = Subject.objects.select_related("team")
		if not request.user.is_superuser:
			user_orgs = get_user_organizations(request.user)
			teams = teams.filter(organization__id__in=user_orgs)
			all_subjects = all_subjects.filter(team__organization__id__in=user_orgs)

		# Create dictionaries to store the latest runs per subject
		training_data = {}
		prediction_data = {}

		# For each subject, get its latest training and prediction runs
		for subject in all_subjects:
			latest_training = PredictionRunLog.get_latest_run(
				subject.team, subject, run_type="train"
			)
			latest_prediction = PredictionRunLog.get_latest_run(
				subject.team, subject, run_type="predict"
			)

			if latest_training:
				training_data[subject.id] = latest_training

			if latest_prediction:
				prediction_data[subject.id] = latest_prediction

		context = {
			"title": "ML Coverage Report",
			"teams": teams,
			"training_data": training_data,
			"prediction_data": prediction_data,
		}

		# Render the template
		return render(
			request, "admin/gregory/predictionrunlog/ml_coverage.html", context
		)



class PatentPublicationInline(admin.TabularInline):
	model = PatentPublication
	extra = 0
	can_delete = False
	fields = (
		"publication_number",
		"publication_date",
		"application_number",
		"application_date",
		"sources",
	)
	readonly_fields = fields

	def has_add_permission(self, request, obj=None):
		return False


class PatentApplicantInline(admin.TabularInline):
	model = PatentApplicant
	extra = 0
	can_delete = False
	fields = ("sequence", "raw_name", "sponsor", "is_individual")
	readonly_fields = fields

	def has_add_permission(self, request, obj=None):
		return False

	def get_queryset(self, request):
		return super().get_queryset(request).select_related("sponsor")


class PatentCategoryAssignmentInline(_BaseCategoryAssignmentInline):
	model = PatentCategoryAssignment


class LinkBasisFilter(admin.SimpleListFilter):
	"""Defaults to the strong signal (a shared team category) plus the links an editor
	added, whatever they share (the API's rule too); 'all' shows everything."""

	title = "basis"
	parameter_name = "basis"

	def lookups(self, request, model_admin):
		return (
			("category", "Shared category or added by an editor"),
			("subject", "Shared subject only"),
			("all", "All"),
		)

	def value(self):
		return super().value() or "category"

	def choices(self, changelist):
		for lookup, title in self.lookup_choices:
			yield {
				"selected": self.value() == lookup,
				"query_string": changelist.get_query_string({self.parameter_name: lookup}),
				"display": title,
			}

	def queryset(self, request, queryset):
		if self.value() == "category":
			return queryset.filter(
				Q(basis=PatentTrialLink.BASIS_CATEGORY) | Q(source=PatentTrialLink.SOURCE_MANUAL)
			)
		if self.value() == "subject":
			return queryset.filter(basis=PatentTrialLink.BASIS_SUBJECT)
		return queryset


class PatentExportForm(forms.Form):
	"""Asks which site an XLSX patent export is attributed to."""

	site = forms.ModelChoiceField(
		queryset=Site.objects.none(),
		label="Attribute this export to site",
		help_text="Sets the publisher, licence and citation on the workbook's About sheet.",
	)


def _patent_export_response(modeladmin, request, patent_qs, action_name):
	"""Shared flow of the two "Export to XLSX" admin actions.

	First POST: ask for the site. Second POST (``apply``): build the workbook and return
	it. Staff only get their organisations' sites, and relations, categories and trial
	links in the file are limited to their organisations (ExportScope).
	"""
	from gregory.exports.patents_xlsx import ExportScope, build_patents_workbook
	from gregory.exports.xlsx_common import attribution_for_site

	user = request.user
	user_orgs = None if user.is_superuser else list(get_user_organizations(user))
	if user_orgs is None:
		sites = Site.objects.order_by("domain")
	else:
		sites = Site.objects.filter(
			organization_sites__organization__id__in=user_orgs
		).distinct().order_by("domain")
	if not sites.exists():
		modeladmin.message_user(
			request,
			"No site is available to attribute the export to.",
			level=messages.ERROR,
		)
		return None

	patent_qs = patent_qs.order_by().distinct()
	if "apply" not in request.POST:
		form = PatentExportForm()
		form.fields["site"].queryset = sites
		if sites.count() == 1:
			form.fields["site"].initial = sites.first()
		select_across = request.POST.get("select_across") == "1"
		return render(
			request,
			"admin/gregory/patent_export_intermediate.html",
			{
				"title": "Export to XLSX",
				"form": form,
				"count": patent_qs.count(),
				"form_action": request.get_full_path(),
				"action_name": action_name,
				"action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
				# "Select all" posts back as a flag, not as thousands of hidden fields.
				"select_across": select_across,
				"selected": [] if select_across else request.POST.getlist(
					admin.helpers.ACTION_CHECKBOX_NAME
				),
				"opts": modeladmin.model._meta,
			},
		)

	form = PatentExportForm(request.POST)
	form.fields["site"].queryset = sites
	if not form.is_valid():
		modeladmin.message_user(
			request, "Invalid form — please try again.", level=messages.ERROR
		)
		return None
	site = form.cleaned_data["site"]

	subject_qs = Subject.objects.filter(patents__in=patent_qs.values("pk"))
	if user_orgs is not None:
		subject_qs = subject_qs.filter(team__organization__id__in=user_orgs)
	subjects = list(subject_qs.distinct().order_by("subject_name"))

	summary = (
		f"admin export by {user.get_username()}: {patent_qs.count()} patent families; "
		f"site: {site.domain}"
	)
	wb = build_patents_workbook(
		subjects,
		attribution_for_site(site),
		patent_qs=patent_qs,
		scope=None if user_orgs is None else ExportScope(org_ids=user_orgs),
		include_unassigned=True,
		options_summary=summary,
	)
	buffer = BytesIO()
	wb.save(buffer)
	filename = f"patents_export_{timezone.now().strftime('%Y%m%d')}.xlsx"
	response = HttpResponse(
		buffer.getvalue(),
		content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
	)
	response["Content-Disposition"] = f'attachment; filename="{filename}"'
	return response


class PatentTrialLinkAdmin(TeamEditMixin, admin.ModelAdmin):
	"""Sponsor-timing signals, grouped by patent. Scoped to the caller's organisations
	through the patent's sources (OrganizationFilterMixin cannot do this: the model has
	no sources of its own)."""

	list_display = [
		"patent",
		"trial",
		"sponsor",
		"timing",
		"days_after_completion",
		"basis",
		"source",
		"created_by",
		"suppressed",
		"discovered_date",
	]
	list_filter = [LinkBasisFilter, "source", "timing", "suppressed"]
	list_select_related = ["patent", "trial", "sponsor", "created_by"]
	ordering = ["patent_id", "trial_id"]
	search_fields = ["patent__title", "trial__title", "sponsor__name"]
	readonly_fields = [
		"patent",
		"trial",
		"sponsor",
		"timing",
		"days_before_start",
		"days_after_completion",
		"basis",
		"source",
		"created_by",
		"discovered_date",
	]
	fields = readonly_fields + ["suppressed"]
	actions = ["suppress_links", "restore_links", "export_patents_xlsx_action"]

	def get_queryset(self, request):
		qs = super().get_queryset(request)
		if request.user.is_superuser:
			return qs
		user_orgs = get_user_organizations(request.user)
		return qs.filter(patent__sources__team__organization__id__in=user_orgs).distinct()

	@admin.action(permissions=["view"], description="Export patents of selected links to XLSX…")
	def export_patents_xlsx_action(self, request, queryset):
		patent_qs = Patents.objects.filter(pk__in=queryset.values("patent_id"))
		if not request.user.is_superuser:
			patent_qs = patent_qs.filter(
				sources__team__organization__id__in=get_user_organizations(request.user)
			)
		return _patent_export_response(
			self, request, patent_qs, "export_patents_xlsx_action"
		)

	def has_delete_permission(self, request, obj=None):
		# Editors remove a link from the trial or patent page, where an editor's link is
		# deleted and a detected one hidden. Deleting here (the delete view or the
		# "delete selected" action) would hard-delete a detected link, and detection would
		# recreate it, so it is for superusers only. The inlines check the model
		# permission themselves and are not affected.
		return request.user.is_superuser

	def has_add_permission(self, request):
		return False

	@admin.action(permissions=["change"], description="Suppress selected links (dismiss)")
	def suppress_links(self, request, queryset):
		updated = queryset.update(suppressed=True)
		self.message_user(request, f"Suppressed {updated} link(s).")

	@admin.action(permissions=["change"], description="Restore selected suppressed links")
	def restore_links(self, request, queryset):
		updated = queryset.update(suppressed=False)
		self.message_user(request, f"Restored {updated} link(s).")


class ArticleTrialReferenceAdmin(TeamEditMixin, admin.ModelAdmin):
	"""Every article-trial link, for review: confirm the ones that are right, hide the
	ones that are not. Scoped to the caller's organisations through the article's sources
	(OrganizationFilterMixin cannot do this: the model has no sources of its own). Links
	are added from the article page, so there is no add form."""

	list_display = [
		"article",
		"trial_name",
		"identifier_type",
		"identifier_value",
		"source",
		"confirmed",
		"suppressed",
		"discovered_date",
	]
	list_filter = ["confirmed", "source", "identifier_type", "suppressed"]
	list_select_related = ["article", "trial"]
	ordering = ["-id"]
	search_fields = ["article__title", "trial__title", "identifier_value"]
	readonly_fields = [
		"article",
		"trial",
		"identifier_type",
		"identifier_value",
		"source",
		"created_by",
		"suppressed",
		"discovered_date",
	]
	fields = readonly_fields + ["confirmed"]
	actions = ["confirm_links", "hide_links"]

	def get_queryset(self, request):
		qs = super().get_queryset(request)
		if request.user.is_superuser:
			return qs
		user_orgs = get_user_organizations(request.user)
		return qs.filter(article__sources__team__organization__id__in=user_orgs).distinct()

	@admin.display(description="Trial", ordering="trial__title")
	def trial_name(self, obj):
		return trial_label(obj.trial)

	def has_add_permission(self, request):
		return False

	def has_delete_permission(self, request, obj=None):
		# Hiding is "Hide selected links", which keeps a detected link from coming back.
		# Deleting here would hard-delete a detected link and detection would recreate it,
		# so it is for superusers only.
		return request.user.is_superuser

	def get_readonly_fields(self, request, obj=None):
		readonly = list(super().get_readonly_fields(request, obj))
		if obj is not None and (obj.suppressed or obj.source == ArticleTrialReference.SOURCE_MANUAL):
			readonly.append("confirmed")  # See ArticleTrialReferenceFormSet.add_fields.
		return readonly

	@admin.action(permissions=["change"], description="Confirm selected links")
	def confirm_links(self, request, queryset):
		changed = 0
		for pair in set(queryset.filter(suppressed=False).values_list("article_id", "trial_id")):
			changed += len(set_confirmed(Articles(pk=pair[0]), Trials(pk=pair[1]), True))
		self.message_user(request, f"Confirmed {changed} link(s).")

	@admin.action(permissions=["change"], description="Hide selected links")
	def hide_links(self, request, queryset):
		hidden = 0
		for link in queryset.filter(suppressed=False):
			remove_link(link)
			hidden += 1
		self.message_user(request, f"Hid {hidden} link(s).")


class PriorityYearFilter(admin.SimpleListFilter):
	"""Filter patent families by the year of their earliest priority date."""

	title = "priority year"
	parameter_name = "priority_year"

	def lookups(self, request, model_admin):
		years = (
			Patents.objects.exclude(earliest_priority_date__isnull=True)
			.dates("earliest_priority_date", "year", order="DESC")
		)
		return [(str(d.year), str(d.year)) for d in years]

	def queryset(self, request, queryset):
		if self.value() and self.value().isdigit():
			return queryset.filter(earliest_priority_date__year=int(self.value()))
		return queryset


class PatentCoverageFilter(admin.SimpleListFilter):
	"""What a patent family covers (new substance, new use, device, diagnostic), read
	from its CPC classes. A heuristic; see gregory/utils/patent_coverage.py."""

	title = "what it covers"
	parameter_name = "covers"

	def lookups(self, request, model_admin):
		return patent_coverage.COVERAGE_CHOICES

	def queryset(self, request, queryset):
		if self.value() in patent_coverage.COVERAGE_LABELS:
			return patent_coverage.with_cpc_text(queryset).filter(
				patent_coverage.coverage_q(self.value())
			)
		return queryset


class PatentCategoryModalityFilter(admin.SimpleListFilter):
	"""Patent families with a category of the given modality. Staff only match their
	own organisations' categories, so another organisation's tagging never shows."""

	title = "category modality"
	parameter_name = "modality"

	def lookups(self, request, model_admin):
		return CategoryModality.choices

	def queryset(self, request, queryset):
		if self.value() not in CategoryModality.values:
			return queryset
		assignments = PatentCategoryAssignment.objects.filter(
			patents=OuterRef("pk"), teamcategory__modality=self.value()
		)
		if not request.user.is_superuser:
			assignments = assignments.filter(
				teamcategory__team__organization__id__in=get_user_organizations(request.user)
			)
		return queryset.filter(Exists(assignments))


class PatentAdminForm(TeamScopedRelationsFormMixin, forms.ModelForm):
	"""Limits the editable relations to the caller's organisations (see
	TeamScopedRelationsFormMixin). OrganizationFilterMixin only scopes the
	patent queryset itself."""

	class Meta:
		model = Patents
		fields = ["sources", "teams", "subjects"]


class PatentAdmin(
	TeamEditMixin,
	OrganizationFilterMixin,
	RequestFormMixin,
	OrgScopedHistoryMixin,
	SimpleHistoryAdmin,
):
	"""Patent families. Importer-managed fields are read-only; editors curate
	subjects, teams and category assignments."""

	list_display = [
		"patent_id",
		"title",
		"representative_publication",
		"display_applicants",
		"display_coverage",
		"earliest_priority_date",
		"has_grant",
		"discovery_date",
	]
	list_filter = [
		PatentCoverageFilter,
		PatentCategoryModalityFilter,
		("teams", OrganizationRestrictedFieldListFilter),
		("subjects", OrganizationRestrictedFieldListFilter),
		("sources", OrganizationRestrictedFieldListFilter),
		("categories", OrganizationRestrictedFieldListFilter),
		"applicants__sponsor_type",
		"has_grant",
		PriorityYearFilter,
	]
	search_fields = [
		"title",
		"summary",
		"representative_publication",
		"family_id",
		"publications__publication_number",
	]
	form = PatentAdminForm
	date_hierarchy = "earliest_priority_date"
	readonly_fields = [
		"family_id",
		"title",
		"summary",
		"claims",
		"representative_publication",
		"link",
		"links",
		"earliest_priority_date",
		"earliest_publication_date",
		"has_grant",
		"cpc_classes",
		"ipc_classes",
		"inventors",
		"discovery_date",
		"last_updated",
		"family_next_check",
		"family_attempts",
	]
	fields = readonly_fields + ["sources", "teams", "subjects"]
	filter_horizontal = ("sources", "teams", "subjects")
	inlines = [
		PatentPublicationInline,
		PatentApplicantInline,
		PatentTrialLinkInline,
		PatentTrialLinkAddInline,
		PatentCategoryAssignmentInline,
		PatentSiteContentInline,
	]

	actions = ["export_xlsx_action"]

	def has_delete_permission(self, request, obj=None):
		# Deleting a shared patent family removes it for every team that has it.
		return request.user.is_superuser and super().has_delete_permission(request, obj)

	def get_queryset(self, request):
		return super().get_queryset(request).prefetch_related("patent_applicants")

	@admin.action(permissions=["view"], description="Export selected to XLSX…")
	def export_xlsx_action(self, request, queryset):
		return _patent_export_response(self, request, queryset, "export_xlsx_action")

	@admin.display(description="What it covers")
	def display_coverage(self, obj):
		return patent_coverage.COVERAGE_SHORT_LABELS[patent_coverage.classify(obj.cpc_classes)]

	@admin.display(description="Applicants")
	def display_applicants(self, obj):
		names = [a.raw_name for a in obj.patent_applicants.all()]
		text = "; ".join(names[:3])
		return text + ("…" if len(names) > 3 else "")

	def has_add_permission(self, request):
		return False


admin.site.register(Articles, ArticleAdmin)


class ReadOnlyReferenceAdmin(admin.ModelAdmin):
	"""Global PubMed reference data: browsable and searchable, never edited by hand."""

	search_fields = ["name", "ui"]

	def has_add_permission(self, request):
		return False

	def has_change_permission(self, request, obj=None):
		return False

	def has_delete_permission(self, request, obj=None):
		return False


@admin.register(PublicationType)
class PublicationTypeAdmin(ReadOnlyReferenceAdmin):
	list_display = ["name", "ui"]


@admin.register(MeshTerm)
class MeshTermAdmin(ReadOnlyReferenceAdmin):
	list_display = ["name", "ui", "kind"]
	list_filter = ["kind"]


class MedicineEventInline(ReadOnlyInlineMixin, admin.TabularInline):
	"""A medicine's regulatory history, newest first. Written only by the EMA and FDA syncs."""

	model = MedicineEvent
	verbose_name_plural = "Events"
	fields = ("event_date", "kind", "basis", "change", "detected_at")
	readonly_fields = fields
	ordering = ("-event_date", "-id")

	def has_view_permission(self, request, obj=None):
		return request.user.is_active and request.user.is_staff

	@admin.display(description="Change")
	def change(self, obj):
		# Indication changes carry whole texts; show enough to recognise them.
		parts = [Truncator(v).chars(120) for v in (obj.from_value, obj.to_value) if v]
		return " → ".join(parts)


class MedicineCategoryLinkInline(ReadOnlyInlineMixin, admin.TabularInline):
	"""The categories a medicine is linked to. Links belong to teams, so staff see only
	their own teams' (superusers see all); edit them from the category's page."""

	model = MedicineCategoryAssignment
	verbose_name = "Category link"
	verbose_name_plural = "Category links"
	fields = ("teamcategory", "source", "matched_on", "suppressed")
	readonly_fields = fields

	def has_view_permission(self, request, obj=None):
		return request.user.is_active and request.user.is_staff

	def get_queryset(self, request):
		qs = super().get_queryset(request).select_related("teamcategory", "teamcategory__team")
		if request.user.is_superuser:
			return qs
		return qs.filter(teamcategory__team__in=user_team_ids(request.user))


class MedicineSubjectLinkReadInline(ReadOnlyInlineMixin, admin.TabularInline):
	"""The subjects a medicine is approved for (its EMA areas match the subject's). Links
	belong to teams through their subject, so staff see only their own teams' (superusers
	see all); an editor suppresses one from the Medicine subject links page."""

	model = MedicineSubjectLink
	verbose_name = "Subject link"
	verbose_name_plural = "Subject links"
	fields = ("subject", "matched_on", "suppressed")
	readonly_fields = fields

	def has_view_permission(self, request, obj=None):
		return request.user.is_active and request.user.is_staff

	def get_queryset(self, request):
		qs = super().get_queryset(request).select_related("subject", "subject__team")
		if request.user.is_superuser:
			return qs
		return qs.filter(subject__team__in=user_team_ids(request.user))


class TrackedFilter(admin.SimpleListFilter):
	"""Medicines with, or without, a live (not suppressed) link to one of the caller's
	categories. "Untracked" is the list an editor works from: medicines EMA approved that
	no category follows yet. Scoped like the inline, so it never reveals another team's
	links."""

	title = "tracked"
	parameter_name = "tracked"

	def lookups(self, request, model_admin):
		return (("yes", "Tracked (in a category)"), ("no", "Untracked"))

	def queryset(self, request, queryset):
		if self.value() not in ("yes", "no"):
			return queryset
		links = MedicineCategoryAssignment.objects.filter(
			medicine=OuterRef("pk"), suppressed=False
		)
		if not request.user.is_superuser:
			links = links.filter(teamcategory__team__in=user_team_ids(request.user))
		return queryset.filter(Exists(links)) if self.value() == "yes" else queryset.exclude(Exists(links))


class ConditionFilter(admin.SimpleListFilter):
	"""Medicines approved for one subject's condition: those with a non-suppressed subject
	link to it. Offers only subjects with EMA therapeutic areas that the caller's teams own
	(superusers: all), and ignores any other subject id, so it never reveals another team's
	links."""

	title = "condition"
	parameter_name = "condition"

	def _subjects(self, request):
		subjects = Subject.objects.exclude(ema_therapeutic_areas=[])
		if not request.user.is_superuser:
			subjects = subjects.filter(team__in=user_team_ids(request.user))
		return subjects.order_by("subject_name", "pk")

	def lookups(self, request, model_admin):
		return [(subject.pk, subject.subject_name) for subject in self._subjects(request)]

	def queryset(self, request, queryset):
		value = self.value()
		if not value:
			return queryset
		subject = self._subjects(request).filter(pk=value).first() if value.isdigit() else None
		if subject is None:
			return queryset.none()
		return queryset.filter(
			Exists(
				MedicineSubjectLink.objects.filter(
					medicine=OuterRef("pk"), subject=subject, suppressed=False
				)
			)
		)


@admin.register(Medicine)
class MedicineAdmin(admin.ModelAdmin):
	"""EMA's centrally authorised human medicines and the FDA's NDA and BLA approvals.
	Read-only: sync_ema_medicines and sync_fda_medicines write the rows (match_medicines adds
	``grouped_under``). The data is public, so every staff user can browse it; it has no team
	or organisation to scope by. Tracked and Condition filters pick out the medicines no
	category follows yet. The detail page shows the EMA fields on an EMA row and the FDA
	fields on an FDA row."""

	list_display = (
		"name",
		"regulator",
		"inn",
		"status",
		"opinion_status",
		"authorisation_date",
		"advanced_therapy",
		"orphan_medicine",
		"generic",
		"biosimilar",
		"in_latest_export",
	)
	list_filter = (
		"regulator",
		"status",
		"opinion_status",
		"advanced_therapy",
		"orphan_medicine",
		"generic",
		"biosimilar",
		"is_combination",
		"in_latest_export",
		TrackedFilter,
		ConditionFilter,
	)
	# brand_names is an array: the admin's default icontains lookup searches its text.
	search_fields = (
		"name",
		"inn",
		"active_substance",
		"substance_key",
		"ema_product_number",
		"fda_application_number",
		"brand_names",
	)
	ordering = ("name",)
	list_per_page = 100
	inlines = [MedicineEventInline, MedicineCategoryLinkInline, MedicineSubjectLinkReadInline]
	ema_fieldsets = (
		(
			None,
			{
				"fields": (
					"name",
					"regulator",
					"ema_product_number",
					"status",
					"opinion_status",
					"epar_link",
				)
			},
		),
		(
			"Substance",
			{
				"fields": (
					"inn",
					"active_substance",
					"substances",
					"substance_key",
					"is_combination",
					"holder",
					"atc_code",
					"pharmacotherapeutic_group",
				)
			},
		),
		("Indication", {"fields": ("therapeutic_areas", "indication")}),
		(
			"Grouping",
			{
				"fields": ("grouped_under", "grouped_products"),
				"description": (
					"Products with the same substances and the same indication are copies of "
					"one medicine. match_medicines picks the lead, and re-derives the "
					"groups on every run."
				),
			},
		),
		(
			"Flags",
			{
				"fields": (
					"advanced_therapy",
					"orphan_medicine",
					"conditional_approval",
					"exceptional_circumstances",
					"prime_priority_medicine",
					"accelerated_assessment",
					"additional_monitoring",
					"biosimilar",
					"generic",
					"patient_safety",
				)
			},
		),
		(
			"Dates",
			{
				"fields": (
					"rolling_review_start_date",
					"evaluation_start_date",
					"opinion_date",
					"authorisation_date",
					"latest_ec_decision_date",
					"refusal_date",
					"application_withdrawal_date",
					"suspension_date",
					"end_date",
				)
			},
		),
		(
			"EMA record",
			{
				"fields": (
					"latest_procedure",
					"revision_number",
					"ema_first_published",
					"ema_last_updated",
					"in_latest_export",
					"first_seen_at",
					"last_synced_at",
					"raw",
				),
				"classes": ("collapse",),
			},
		),
	)
	fda_fieldsets = (
		(
			None,
			{
				"fields": (
					"name",
					"regulator",
					"fda_application_number",
					"fda_application_type",
					"fda_center",
					"status",
					"fda_link",
				)
			},
		),
		(
			"Substance",
			{
				"fields": (
					"brand_names",
					"inn",
					"active_substance",
					"substances",
					"substance_key",
					"is_combination",
					"holder",
					"pharmacotherapeutic_group",
					"fda_pharm_classes",
				)
			},
		),
		(
			"Indication",
			{
				"fields": ("indication", "dailymed_labels"),
				"description": (
					"The indication shown is the main label's. The disease check of a category "
					"reads every label below. sync_fda_labels fetches them for the medicines "
					"that could belong in a category; a medicine with none has not been a "
					"candidate yet, or DailyMed holds no label for it."
				),
			},
		),
		(
			"Approval",
			{
				"fields": (
					"authorisation_date",
					"fda_original_class",
					"fda_priority_review",
					"biosimilar",
					"interchangeable",
				)
			},
		),
		(
			"FDA record",
			{
				"fields": (
					"in_latest_export",
					"first_seen_at",
					"last_synced_at",
					"label_checked_at",
					"raw",
				),
				"classes": ("collapse",),
			},
		),
	)
	fieldsets = ema_fieldsets
	readonly_fields = tuple(
		dict.fromkeys(
			name for _, options in ema_fieldsets + fda_fieldsets for name in options["fields"]
		)
	)

	def get_fieldsets(self, request, obj=None):
		if obj is not None and obj.regulator == Regulator.FDA:
			return self.fda_fieldsets
		return self.ema_fieldsets

	def has_module_permission(self, request):
		return request.user.is_active and request.user.is_staff

	def has_view_permission(self, request, obj=None):
		return request.user.is_active and request.user.is_staff

	def has_add_permission(self, request):
		return False

	def has_change_permission(self, request, obj=None):
		return False

	def has_delete_permission(self, request, obj=None):
		return False

	@admin.display(description="Grouped products")
	def grouped_products(self, obj):
		"""The copies that point at this product as their lead."""
		products = list(obj.grouped_products.order_by("name"))
		if not products:
			return "-"
		return format_html_join(
			mark_safe("<br>"),
			'<a href="{}">{}</a>',
			(
				(reverse("admin:gregory_medicine_change", args=[product.pk]), product.name)
				for product in products
			),
		)

	@admin.display(description="EPAR page")
	def epar_link(self, obj):
		if obj.url.startswith(("https://", "http://")):
			return format_html('<a href="{0}" target="_blank" rel="noopener">{0}</a>', obj.url)
		return obj.url or "-"

	@admin.display(description="DailyMed labels")
	def dailymed_labels(self, obj):
		"""One block per label: its title, published date, version and indications text."""
		entries = [entry for entry in obj.label_indications or [] if isinstance(entry, dict)]
		if not entries:
			return "-"
		return format_html_join(
			mark_safe("<hr>"),
			'<strong><a href="{}" target="_blank" rel="noopener">{}</a></strong><br>'
			"Published {} (version {})<br>{}",
			(
				(
					label_page_url(entry.get("setid", "")),
					entry.get("title") or entry.get("setid") or "Label",
					entry.get("published") or "unknown",
					entry.get("version") or "unknown",
					entry.get("indication") or "No indications section.",
				)
				for entry in entries
			),
		)

	@admin.display(description="Public page")
	def fda_link(self, obj):
		"""The Drugs@FDA overview page, or DailyMed's label for a CBER biologic."""
		if obj.url.startswith(("https://", "http://")):
			site = "DailyMed" if "dailymed" in obj.url else "Drugs@FDA"
			return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>', obj.url, site)
		return obj.url or "-"


@admin.register(MedicineCategoryAssignment)
class MedicineCategoryAssignmentAdmin(TeamEditMixin, admin.ModelAdmin):
	"""Every medicine-category link, for suppressing and restoring in bulk.

	Staff see the links of their organisations' categories and change only their own
	teams' (TeamEditMixin). Links are created by match_medicines or from a category's
	page, and removed there too (an automatic link is suppressed, never deleted), so this
	page adds and deletes nothing. OrganizationFilterMixin can't scope this model, which
	has no team of its own, so get_queryset follows the category's team."""

	list_display = (
		"medicine",
		"medicine_regulator",
		"teamcategory",
		"source",
		"matched_on",
		"suppressed",
		"created_at",
	)
	list_filter = ("suppressed", "source", "medicine__regulator", "medicine__status")
	list_select_related = ("medicine", "teamcategory", "teamcategory__team")
	search_fields = ("medicine__name", "medicine__inn", "teamcategory__category_name")
	ordering = ("teamcategory__category_name", "medicine__name")
	list_per_page = 100
	readonly_fields = ("medicine", "teamcategory", "source", "matched_on", "created_at")
	fields = readonly_fields + ("suppressed",)
	actions = ["suppress_links", "restore_links"]

	@admin.display(description="Regulator", ordering="medicine__regulator")
	def medicine_regulator(self, obj):
		return obj.medicine.get_regulator_display()

	def get_queryset(self, request):
		qs = super().get_queryset(request)
		if request.user.is_superuser:
			return qs
		return qs.filter(
			teamcategory__team__organization__id__in=get_user_organizations(request.user)
		)

	def has_add_permission(self, request):
		return False

	def has_delete_permission(self, request, obj=None):
		return False

	def _set_suppressed(self, request, queryset, suppressed):
		"""Save each row so its history row records the editor. A queryset update would
		write no history at all."""
		changed = 0
		for link in queryset.exclude(suppressed=suppressed):
			link.suppressed = suppressed
			link.save(update_fields=["suppressed"])
			changed += 1
		return changed

	@admin.action(permissions=["change"], description="Suppress selected links (remove from the category)")
	def suppress_links(self, request, queryset):
		changed = self._set_suppressed(request, queryset, True)
		self.message_user(request, f"Suppressed {changed} link(s).")

	@admin.action(permissions=["change"], description="Restore selected suppressed links")
	def restore_links(self, request, queryset):
		changed = self._set_suppressed(request, queryset, False)
		self.message_user(request, f"Restored {changed} link(s).")


@admin.register(MedicineSubjectLink)
class MedicineSubjectLinkAdmin(TeamEditMixin, admin.ModelAdmin):
	"""Every medicine-subject link, for suppressing and restoring in bulk. This is how an
	editor takes a medicine that doesn't fit off a subject: the Editor role can't change
	the Subject page itself.

	Staff see the links of their organisations' subjects and change only their own
	teams' (TeamEditMixin). match_medicines derives the rows, so this page adds nothing,
	and deletes nothing either: a deleted row would come back on the next run, so an
	editor suppresses it instead. OrganizationFilterMixin can't scope this model, which
	has no team of its own, so get_queryset follows the subject's team."""

	list_display = (
		"medicine",
		"medicine_regulator",
		"subject",
		"matched_on",
		"medicine_status",
		"suppressed",
		"created_at",
	)
	list_filter = (
		"suppressed",
		("subject", OrganizationRestrictedFieldListFilter),
		"medicine__regulator",
		"medicine__status",
		"medicine__generic",
		"medicine__biosimilar",
	)
	list_select_related = ("medicine", "subject", "subject__team")
	search_fields = ("medicine__name", "medicine__inn", "subject__subject_name")
	ordering = ("subject__subject_name", "medicine__name")
	list_per_page = 100
	readonly_fields = ("medicine", "subject", "matched_on", "created_at")
	fields = readonly_fields + ("suppressed",)
	actions = ["suppress_links", "restore_links"]

	def get_queryset(self, request):
		qs = super().get_queryset(request)
		if request.user.is_superuser:
			return qs
		return qs.filter(
			subject__team__organization__id__in=get_user_organizations(request.user)
		)

	def has_add_permission(self, request):
		return False

	def has_delete_permission(self, request, obj=None):
		return False

	@admin.display(description="Regulator", ordering="medicine__regulator")
	def medicine_regulator(self, obj):
		return obj.medicine.get_regulator_display()

	@admin.display(description="Status", ordering="medicine__status")
	def medicine_status(self, obj):
		return obj.medicine.status

	def _set_suppressed(self, request, queryset, suppressed):
		"""Save each row so its history row records the editor. A queryset update would
		write no history at all."""
		changed = 0
		for link in queryset.exclude(suppressed=suppressed):
			link.suppressed = suppressed
			link.save(update_fields=["suppressed"])
			changed += 1
		return changed

	@admin.action(permissions=["change"], description="Suppress selected links (take off the subject)")
	def suppress_links(self, request, queryset):
		changed = self._set_suppressed(request, queryset, True)
		self.message_user(request, f"Suppressed {changed} link(s).")

	@admin.action(permissions=["change"], description="Restore selected suppressed links")
	def restore_links(self, request, queryset):
		changed = self._set_suppressed(request, queryset, False)
		self.message_user(request, f"Restored {changed} link(s).")


admin.site.register(Authors, AuthorsAdmin)


class InstitutionAdmin(SuperuserOnlyAdminMixin, admin.ModelAdmin):
	"""Read-only and superuser-only: rows come from the OpenAlex fetch. Registered so the
	autocompletes that work on labs can search institutions by name and ROR."""

	list_display = ["name", "country_code", "type", "ror", "openalex_id"]
	list_filter = ["type", "country_code"]
	search_fields = ["name", "ror"]
	ordering = ["name"]

	def has_add_permission(self, request, *args, **kwargs):
		return False

	def has_change_permission(self, request, obj=None):
		return False

	def has_delete_permission(self, request, obj=None):
		return False


admin.site.register(Institution, InstitutionAdmin)
admin.site.register(Lab, LabAdmin)
register_author_merge_admin(admin.site)
admin.site.register(Entities)
admin.site.register(Sources, SourceAdmin)
admin.site.register(Trials, TrialAdmin)
admin.site.register(Patents, PatentAdmin)
admin.site.register(PatentTrialLink, PatentTrialLinkAdmin)
admin.site.register(ArticleTrialReference, ArticleTrialReferenceAdmin)
admin.site.register(Sponsor, SponsorAdmin)
admin.site.register(SponsorMergeCandidate, SponsorMergeCandidateAdmin)


class _BaseOrgContentAdmin(OrganizationFilterMixin, OrgScopedHistoryMixin, SimpleHistoryAdmin):
	"""Shared admin for ArticleOrgContent / TrialOrgContent standalone pages.

	Use the parent Article/Trial admin for routine editing; this admin exists
	so users can browse audit history and so superusers can clean up rows
	across organisations.
	"""

	list_filter = ("organization",)
	readonly_fields = ("created_at", "updated_at")
	search_fields = ("takeaways", "summary_plain_english")

	def get_form(self, request, obj=None, **kwargs):
		form_class = super().get_form(request, obj, **kwargs)
		if request.user.is_superuser:
			return form_class

		user_org_ids = list(get_user_organizations(request.user) or [])

		class ScopedOrgForm(form_class):
			def __init__(self, *args, **form_kwargs):
				super().__init__(*args, **form_kwargs)
				if "organization" in self.fields:
					self.fields["organization"].queryset = Organization.objects.filter(
						id__in=user_org_ids
					).order_by("name")
					if self.instance and self.instance.pk:
						self.fields["organization"].disabled = True

		return ScopedOrgForm


@admin.register(ArticleOrgContent)
class ArticleOrgContentAdmin(_BaseOrgContentAdmin):
	"""Read-only: editorial content is per site now (ArticleSiteContent). Kept
	so the legacy rows and their history stay browsable until the table is
	dropped."""

	list_display = ("article", "organization", "updated_at")
	raw_id_fields = ("article",)
	search_fields = _BaseOrgContentAdmin.search_fields + (
		"article__title",
		"article__doi",
	)

	def has_module_perms(self, request):
		return False

	def has_add_permission(self, request):
		return False

	def has_change_permission(self, request, obj=None):
		return False

	def has_delete_permission(self, request, obj=None):
		return False


@admin.register(ArticleSiteContent)
class ArticleSiteContentAdmin(OrgScopedHistoryMixin, SimpleHistoryAdmin):
	"""Standalone page for browsing audit history; routine editing happens in
	the Article page's inline."""

	#: The inline whose site rules scope this admin (PatentSiteContentAdmin
	#: points it at the patent one).
	inline_class = ArticleSiteContentInline

	list_display = ("article", "site", "updated_at")
	list_filter = ("site",)
	raw_id_fields = ("article",)
	readonly_fields = ("created_at", "updated_at")
	search_fields = ("takeaways", "summary_plain_english", "article__title", "article__doi")

	def has_module_perms(self, request):
		return False

	# Read-only for staff: these forms would offer every site and any article,
	# so a direct add or change URL could write another organisation's content.
	# Staff edit through the Article page's inline, which scopes and locks both.
	def has_add_permission(self, request):
		return request.user.is_superuser

	def has_change_permission(self, request, obj=None):
		return request.user.is_superuser

	def has_delete_permission(self, request, obj=None):
		return request.user.is_superuser

	def get_queryset(self, request):
		# OrganizationFilterMixin has no path for this model (no organization,
		# team or sources), so scope to the user's organisations' sites here.
		qs = super().get_queryset(request)
		if request.user.is_superuser:
			return qs
		return qs.filter(
			site__organization_sites__organization_id__in=get_user_organizations(
				request.user
			)
		)

	def has_view_history_or_change_history_permission(self, request, obj=None):
		# simple_history fetches the object outside get_queryset in two places:
		# history_view falls back to the latest historical record when the
		# scoped queryset misses, and history_form_view reads the historical
		# record directly. Both then check this permission with that object,
		# so refusing out-of-scope sites here turns those into a 403. Checked
		# here rather than in has_view_permission so it holds whether or not
		# SIMPLE_HISTORY_ENFORCE_HISTORY_MODEL_PERMISSIONS is on.
		if not super().has_view_history_or_change_history_permission(request, obj):
			return False
		if obj is None or request.user.is_superuser:
			return True
		return self.inline_class._user_sites(request).filter(
			pk=obj.site_id
		).exists()

	def get_history_queryset(self, request, history_manager, pk_name, object_id):
		# The history list covers every record of the row, including ones from
		# before a superuser moved it to another site. Drop the records whose
		# site is out of scope, so neither the list nor its change diffs show
		# another organisation's text. If the row's latest record is itself out
		# of scope, list nothing, so a deleted row that ended on a foreign site
		# 404s instead of showing its earlier in-scope records.
		qs = super().get_history_queryset(request, history_manager, pk_name, object_id)
		if request.user.is_superuser:
			return qs
		site_ids = self.inline_class._user_sites(request).values("pk")
		latest_site_id = (
			qs.order_by("-history_date").values_list("site_id", flat=True).first()
		)
		if latest_site_id is None or not site_ids.filter(pk=latest_site_id).exists():
			return qs.none()
		return qs.filter(site_id__in=site_ids)


@admin.register(PatentSiteContent)
class PatentSiteContentAdmin(ArticleSiteContentAdmin):
	"""Audit history for a patent's per-site content; routine editing happens in
	the patent page's inline. Same scoping as the article's."""

	inline_class = PatentSiteContentInline

	list_display = ("patent", "site", "updated_at")
	raw_id_fields = ("patent",)
	search_fields = ("takeaways", "summary_plain_english", "patent__title", "patent__family_id")


@admin.register(TrialOrgContent)
class TrialOrgContentAdmin(_BaseOrgContentAdmin):
	"""Standalone page for browsing history; staff edit trial organisation
	content in the trial page's inline, which follows the trial's team. Here
	the trial is a raw id that could name any trial, so writes are
	superuser-only, as on ArticleSiteContentAdmin."""

	def has_add_permission(self, request):
		return request.user.is_superuser

	def has_change_permission(self, request, obj=None):
		return request.user.is_superuser

	def has_delete_permission(self, request, obj=None):
		return request.user.is_superuser

	list_display = ("trial", "organization", "updated_at")
	raw_id_fields = ("trial",)
	search_fields = _BaseOrgContentAdmin.search_fields + ("trial__title",)


# --- Custom UserAdmin with Team membership inline ---


class UserTeamInline(admin.TabularInline):
	model = Team.members.through
	extra = 1
	verbose_name = "Team membership"
	verbose_name_plural = "Team memberships"
	autocomplete_fields = ["team"]


class CustomUserAdmin(BaseUserAdmin):
	inlines = list(BaseUserAdmin.inlines) + [UserTeamInline]

	def save_related(self, request, form, formsets, change):
		super().save_related(request, form, formsets, change)
		# Auto-add user to each team's organization
		user = form.instance
		for team in Team.objects.filter(members=user):
			if team.organization_id:
				_ensure_user_in_organization(user, team.organization)


try:
	admin.site.unregister(User)
except admin.sites.NotRegistered:
	pass
admin.site.register(User, CustomUserAdmin)
