import re

from django_filters import rest_framework as filters
from django.db import models
from django.db.models import Exists, F, FilteredRelation, Func, OuterRef, Q, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Lower, Upper
from rest_framework.exceptions import ValidationError
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django import forms
from datetime import date, datetime, timedelta
from drf_spectacular.utils import extend_schema_field
from gregory.models import (
	Articles,
	Trials,
	Authors,
	Sources,
	TeamCategory,
	CategoryModality,
	Subject,
	Sponsor,
	TrialCountry,
	ArticleSiteContent,
	ArticleSubjectRelevance,
	ArticleTrialReference,
	TrialOrgContent,
	Patents,
	PatentApplicant,
	PatentPublication,
	Medicine,
	Regulator,
	MedicineCategoryAssignment,
	MedicineEvent,
	MedicineSubjectLink,
	Lab,
	LabMembership,
)
from api.medicine_scope import (
	category_has_subject,
	tracked_condition,
	visible_subject_ids_of,
)
from api.labs import category_subjects_visible_q, head_name_expr, request_scope, visible_labs_q
from api.patent_links import visible_patent_trial_links_queryset
from gregory.utils.patent_numbers import publication_number_q
from api.editorial import editorial_org_ids, editorial_site_ids
from gregory.utils.trial_field_normalizers import (
	SponsorType,
	TrialPhase,
	TrialRecruitmentStatus,
	TrialRegion,
	TrialSexEligibility,
	TrialStudyType,
)
from gregory.utils.trial_identifiers import extract_identifiers


def _site_scope_subject_ids(site_id):
	"""
	Subject ids in the given Django Site's scope (CustomSetting.scope_subjects),
	across every CustomSetting row for that site. Shared by ArticleFilter and
	TrialFilter's filter_site so the two cannot drift apart.
	"""
	from sitesettings.models import CustomSetting

	return CustomSetting.objects.filter(site_id=site_id).values_list(
		"scope_subjects__id", flat=True
	)


class CpcPrefixMatch(Func):
	"""True when any element of an array column starts with any of the given
	LIKE patterns: ``EXISTS (SELECT 1 FROM unnest(col) c WHERE c LIKE ANY(...))``.

	Built over ``F("cpc_classes")`` rather than a hand-written table name, so
	Django supplies the column's alias. That is what keeps it correct if a
	filtered queryset is ever used as a subquery (``pk__in=``, ``Exists``),
	where the inner table is re-aliased and a literal ``"patents"`` would
	silently bind to the outer one. The patterns are bound parameters.
	"""

	output_field = models.BooleanField()

	def as_sql(self, compiler, connection, **extra_context):
		column, patterns = self.source_expressions
		column_sql, column_params = compiler.compile(column)
		patterns_sql, patterns_params = compiler.compile(patterns)
		sql = (
			f"EXISTS (SELECT 1 FROM unnest({column_sql}) AS cpc(c) "
			f"WHERE cpc.c LIKE ANY({patterns_sql}))"
		)
		return sql, [*column_params, *patterns_params]


def _like_prefix(prefix):
	"""``prefix`` as a LIKE pattern that matches anything starting with it.
	Escapes LIKE's own wildcards so a typed ``_`` or ``%`` is literal."""
	escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
	return escaped + "%"


class _IntegerFilter(filters.NumberFilter):
	"""A whole-number filter: a non-integer value is a 400, like the other ID filters."""

	field_class = forms.IntegerField


class ChoiceInFilter(filters.BaseInFilter, filters.ChoiceFilter):
	"""Comma-separated OR filter with per-value choice validation.

	Accepts a single value (?phase_normalized=phase_2) or a comma-separated list
	(?phase_normalized=phase_2,phase_3) and matches ANY of them (__in). BaseInFilter
	supplies the CSV splitting; ChoiceFilter validates each item against `choices`.
	Backward compatible: a lone value still works.
	"""


class _DateOrDateTimeField(forms.Field):
	"""A ``YYYY-MM-DD`` date or an ISO 8601 datetime.

	Cleans to ``(date, None)`` for a date and ``(None, aware datetime)`` for a
	datetime, so the filter can tell a whole day from an exact moment. A
	datetime without an offset is read in settings.TIME_ZONE (UTC). Anything
	else, including an impossible date such as 2026-02-30, is a 400.

	Django's parsers accept far more than that (``20261117``, ISO week dates
	such as ``2026-W47``, ``2026-11-17T08``, non-ASCII digits), so the shape is
	checked first: a week date would otherwise be read silently as its Monday.
	"""

	_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
	_DATETIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", re.ASCII)

	default_error_messages = {
		"invalid": "Enter a date (YYYY-MM-DD) or an ISO 8601 datetime.",
	}

	def to_python(self, value):
		if value in self.empty_values:
			return None
		value = str(value).strip()
		moment = None
		try:
			if self._DATE_RE.fullmatch(value):
				return (parse_date(value), None)
			if self._DATETIME_RE.match(value):
				moment = parse_datetime(value)
		except ValueError:
			moment = None
		if moment is None:
			raise forms.ValidationError(self.error_messages["invalid"], code="invalid")
		if timezone.is_naive(moment):
			moment = timezone.make_aware(moment)
		return (None, moment)


def _start_of_day(day):
	return timezone.make_aware(datetime(day.year, day.month, day.day))


class DateOrDateTimeFilter(filters.Filter):
	"""Bound a datetime column by a date or a datetime.

	``bound="after"`` is inclusive: from the start of the day, or from the exact
	moment. ``bound="before"`` includes the whole day for a date (strictly before
	the next midnight, which keeps the column's btree index usable) and is
	inclusive of the exact moment for a datetime.
	"""

	field_class = _DateOrDateTimeField

	def __init__(self, *args, bound, **kwargs):
		if bound not in ("after", "before"):
			raise ValueError("bound must be 'after' or 'before'")
		self.bound = bound
		super().__init__(*args, **kwargs)
		# A schema override makes drf-spectacular skip help_text, so carry it
		# in the override itself. Plain string: it takes a date or a datetime.
		extend_schema_field(
			{"type": "string", "description": self.extra.get("help_text", "")}
		)(self)

	def filter(self, qs, value):
		if value is None:
			return qs
		day, moment = value
		if self.bound == "after":
			start = _start_of_day(day) if day is not None else moment
			return qs.filter(**{f"{self.field_name}__gte": start})
		if day is not None:
			if day == date.max:
				# No next midnight to stop before: the whole calendar is in range.
				return qs.filter(**{f"{self.field_name}__isnull": False})
			end = _start_of_day(day + timedelta(days=1))
			return qs.filter(**{f"{self.field_name}__lt": end})
		return qs.filter(**{f"{self.field_name}__lte": moment})


def _discovery_date_filters(noun):
	"""The ``discovery_date_after`` / ``discovery_date_before`` pair, worded for
	``noun`` (e.g. "Articles")."""
	after = DateOrDateTimeFilter(
		field_name="discovery_date",
		bound="after",
		label="Discovered on or after (YYYY-MM-DD or ISO 8601 datetime)",
		help_text=(
			f"{noun} Gregory first found on or after this date (YYYY-MM-DD, from the "
			"start of the day) or moment (ISO 8601 datetime such as "
			"2026-11-17T08:00:00Z; without an offset it is read in the server's "
			"time zone, UTC). Inclusive. Invalid values return 400 Bad Request."
		),
	)
	before = DateOrDateTimeFilter(
		field_name="discovery_date",
		bound="before",
		label="Discovered on or before (YYYY-MM-DD or ISO 8601 datetime)",
		help_text=(
			f"{noun} Gregory first found on or before this date (YYYY-MM-DD, the whole "
			"day included) or moment (ISO 8601 datetime, inclusive). Invalid values "
			"return 400 Bad Request."
		),
	)
	return after, before


def _record_date_filters(noun):
	"""The ``created_after`` / ``created_before`` / ``updated_after`` /
	``updated_before`` quartet for a configuration record, worded for ``noun``
	(e.g. "Sources"). Rows with an empty date match none of the four."""
	out = []
	for field, verb, past in (("created_at", "created", "added"), ("updated_at", "updated", "last changed")):
		out.append(
			DateOrDateTimeFilter(
				field_name=field,
				bound="after",
				label=f"{verb.capitalize()} on or after (YYYY-MM-DD or ISO 8601 datetime)",
				help_text=(
					f"{noun} {past} on or after this date (YYYY-MM-DD, from the "
					"start of the day) or moment (ISO 8601 datetime such as "
					"2026-11-17T08:00:00Z; without an offset it is read in the "
					"server's time zone, UTC). Inclusive. Rows with no recorded "
					"date are excluded. Invalid values return 400 Bad Request."
				),
			)
		)
		out.append(
			DateOrDateTimeFilter(
				field_name=field,
				bound="before",
				label=f"{verb.capitalize()} on or before (YYYY-MM-DD or ISO 8601 datetime)",
				help_text=(
					f"{noun} {past} on or before this date (YYYY-MM-DD, the whole "
					"day included) or moment (ISO 8601 datetime, inclusive). Rows "
					"with no recorded date are excluded. Invalid values return "
					"400 Bad Request."
				),
			)
		)
	return tuple(out)


def ml_relevant_articles_q(threshold=0.8, subject_ids=None, *, exclude_manual_irrelevant=False):
	"""
	Build a database-level Q matching articles ML-relevant by consensus.

	Only the latest prediction per (article, subject, algorithm) counts toward
	consensus — a retired model_version's stale score must not keep an article
	"relevant" forever after a retrain. The whole thing stays an unevaluated Q
	of subqueries (no Python id materialization) so the caller's queryset compiles
	to a single SQL statement.

	subject_ids=None checks every auto_predict subject (existing behavior);
	otherwise consensus is restricted to the given subjects.

	exclude_manual_irrelevant=True drops, subject by subject, any article an
	editor has marked not relevant (ArticleSubjectRelevance.is_relevant=False)
	for that subject, so a human "no" overrides the models' "yes" for that
	subject only. Another subject's consensus can still carry the article.
	The default (False) is the pure "what ML says" rule that
	Articles.is_ml_relevant_* and gregory.relevance.recompute_article_relevance
	also implement; gregory/tests/test_ml_consensus_equivalence.py pins the
	three together, so don't change it. relevant_articles_q() is the caller
	that wants the override.

	The returned Q is evaluated against Articles (it matches on article_id).
	"""
	from django.db.models import Count, Max, OuterRef, Q, Subquery

	from gregory.models import MLPredictions

	auto_predict_subjects = Subject.objects.filter(auto_predict=True)
	if subject_ids is not None:
		auto_predict_subjects = auto_predict_subjects.filter(id__in=subject_ids)
	auto_predict_subjects = auto_predict_subjects.values("id", "ml_consensus_type")

	combined_q = None
	for subject_data in auto_predict_subjects:
		subject_id = subject_data["id"]
		consensus_type = subject_data["ml_consensus_type"]

		# Determine minimum algorithm count based on consensus type
		min_algorithms = {"any": 1, "majority": 2, "all": 3}.get(
			consensus_type, 1
		)  # Default to 'any' if unknown

		# For each (article, algorithm) pair within this subject, find the most
		# recent prediction's created_date. Filtering on created_date equal to
		# that maximum isolates the latest prediction per pair (ties simply
		# match more than one row, which is harmless for the exists/count below).
		latest_date_per_pair = (
			MLPredictions.objects.filter(
				article=OuterRef("article"),
				subject_id=subject_id,
				algorithm=OuterRef("algorithm"),
			)
			.values("article", "algorithm")
			.annotate(latest=Max("created_date"))
			.values("latest")[:1]
		)

		# Find articles that meet consensus for this subject, using only the
		# latest prediction per (article, algorithm) pair.
		articles_for_subject = (
			MLPredictions.objects.filter(
				subject_id=subject_id,
				article__subjects__id=subject_id,
				algorithm__isnull=False,
				predicted_relevant=True,
				probability_score__gte=threshold,
				created_date=Subquery(latest_date_per_pair),
			)
			.values("article_id")
			.annotate(algorithm_count=Count("algorithm", distinct=True))
			.filter(algorithm_count__gte=min_algorithms)
			.values_list("article_id", flat=True)
		)

		subject_q = Q(article_id__in=articles_for_subject)
		if exclude_manual_irrelevant:
			# OuterRef("article_id") is the outer Articles row this Q is
			# applied to. Wrapped in Q() so it combines with the Q above.
			subject_q &= Q(
				~Exists(
					ArticleSubjectRelevance.objects.filter(
						article_id=OuterRef("article_id"),
						subject_id=subject_id,
						is_relevant=False,
					)
				)
			)
		combined_q = subject_q if combined_q is None else combined_q | subject_q

	if combined_q is None:
		# No auto_predict subjects (or none matching subject_ids): match nothing.
		return Q(article_id__in=[])
	return combined_q


def relevant_articles_q(subject_ids=None, threshold=0.8, *, editor_verdict_wins=True):
	"""
	Q matching articles that count as "relevant".

	There are two rules, chosen with ``editor_verdict_wins``:

	- True (the default): the EDITORIAL rule, for content Gregory publishes
	  under its own name -- relevant-only sitemaps and the RSS feeds. An
	  editor's verdict wins over the models for each subject (below).
	- False: the API rule behind ``/articles/?relevant=``. Relevant by a
	  human OR by AI: an editor marked it relevant, or the ML consensus says
	  so, even where an editor marked it not relevant. That is deliberate --
	  the API is raw material and each frontend decides how to use it.

	Editorial rule, per subject, in order of authority:
	  1. An editor marked the article relevant (ArticleSubjectRelevance
	     is_relevant=True)  -> relevant.
	  2. An editor marked it not relevant (is_relevant=False) -> NOT relevant
	     for that subject, however confident the models are.
	  3. No verdict (no row, or is_relevant NULL = not reviewed) -> the ML
	     consensus for that subject decides (see ml_relevant_articles_q).

	An article is relevant when it is relevant for at least one of the
	subjects in play. subject_ids=None means every subject (manual verdicts
	for any subject, ML consensus across every auto_predict subject); a list
	restricts both halves to those subjects, so a verdict or consensus
	reached for an unrelated subject can't leak in.

	Both halves are Exists()/subquery based, so applying this to an Articles
	queryset adds no join and can't duplicate rows. Negate it with
	.exclude() to get the exact complement.
	"""
	manual_yes = ArticleSubjectRelevance.objects.filter(
		article_id=OuterRef("article_id"), is_relevant=True
	)
	if subject_ids is not None:
		manual_yes = manual_yes.filter(subject_id__in=subject_ids)
	return Q(Exists(manual_yes)) | ml_relevant_articles_q(
		threshold, subject_ids, exclude_manual_irrelevant=editor_verdict_wins
	)


class SubjectFilterMixin:
	"""
	Mixin that provides subject filters with AND and OR semantics.

	``subjects``     — AND: returns only objects tagged with *every* listed ID.
	``subjects_any`` — OR:  returns objects tagged with *any* of the listed IDs.
	"""

	def filter_subjects_any(self, queryset, name, value: list[str]):
		if not value:
			return queryset
		ids = set()
		for raw in value:
			try:
				ids.add(int(raw))
			except (TypeError, ValueError):
				continue
		if not ids:
			return queryset.none()
		return queryset.filter(subjects__id__in=ids).distinct()

	def filter_subjects_all(self, queryset, name, value):
		if not value:
			return queryset
		ids = []
		for raw in value:
			try:
				ids.append(int(raw))
			except (TypeError, ValueError):
				continue
		if not ids:
			return queryset.none()
		unique_ids = set(ids)
		return (
			queryset.filter(subjects__id__in=unique_ids)
			.annotate(
				matched_subjects_count=models.Count(
					"subjects",
					filter=models.Q(subjects__id__in=unique_ids),
					distinct=True,
				)
			)
			.filter(matched_subjects_count=len(unique_ids))
			.distinct()
		)


_HAS_TAKEAWAYS_HELP_ARTICLES = (
	"true: records with non-empty takeaways written for the caller's own "
	"site (API key's site, the sites of the organisations of a logged-in "
	"user, or the resolved public site). false: everything else. Does not "
	"require include=editorial."
)

_HAS_TAKEAWAYS_HELP_TRIALS = (
	"true: records with non-empty takeaways written by the caller's own "
	"organisation (API key's organisation, the organisations of a logged-in "
	"user, or the organisation owning the resolved public site). false: "
	"everything else. Does not require include=editorial."
)


def _filter_has_takeaways(
	queryset, content_model, fk_name, owner_lookup, owner_ids, value
):
	"""Shared by ArticleFilter/TrialFilter. Exists() so it adds no DISTINCT and
	cannot duplicate rows. With no editorial owners (sites for articles,
	organisations for trials), true matches nothing."""
	if value is None:
		return queryset
	has = Exists(
		content_model.objects.filter(
			**{fk_name: OuterRef("pk"), owner_lookup: owner_ids},
			takeaways__isnull=False,
		).exclude(takeaways="")
	)
	return queryset.filter(has) if value else queryset.exclude(has)


class ArticleFilter(SubjectFilterMixin, filters.FilterSet):
	"""
	Filter class for Articles, allowing searching by title, summary,
	and combined search across both fields, plus filtering by author,
	category, journal, team, subject, and special article types.
	"""

	title = filters.CharFilter(
		method="filter_title",
		label="Title",
		help_text="Case-insensitive substring match against the title only.",
	)
	summary = filters.CharFilter(
		method="filter_summary",
		label="Summary",
		help_text="Case-insensitive substring match against the summary/abstract only.",
	)
	search = filters.CharFilter(
		method="filter_search",
		label="Search",
		help_text=(
			"Boolean search across title and summary. Bare terms are AND-ed; "
			'uppercase OR/NOT and "quoted phrases" are supported, e.g. '
			"?search=stem OR cells. Combines (AND) with title and summary."
		),
	)
	author_id = filters.NumberFilter(
		field_name="authors__author_id",
		lookup_expr="exact",
		label="Author ID",
		help_text="Filter by author ID (see /authors/).",
	)
	lab_id = _IntegerFilter(
		method="filter_lab_id",
		label="Lab ID",
		help_text=(
			"Papers with the lab's head or one of its members among the authors (see "
			"/labs/), each paper once. Collaborators do not count. An unknown lab, or one "
			"/labs/ does not show the caller, returns no articles."
		),
	)
	doi = filters.CharFilter(
		method="filter_doi",
		label="DOI",
		help_text=(
			"Filter by DOI, case-insensitive. Accepts a single value or a "
			"comma-separated list, e.g. ?doi=10.1/a,10.2/b."
		),
	)
	pmid = filters.CharFilter(
		field_name="pmid",
		lookup_expr="exact",
		label="PMID",
		help_text="Filter by PubMed ID (digits only), exact match, e.g. ?pmid=38812345.",
	)
	category_slug = filters.CharFilter(
		field_name="categories__category_slug",
		lookup_expr="exact",
		label="Category Slug",
		help_text="Filter by category slug (see /categories/).",
	)
	category_id = filters.NumberFilter(
		field_name="categories__id",
		lookup_expr="exact",
		label="Category ID",
		help_text="Filter by category ID (see /categories/).",
	)
	category_modality = filters.ChoiceFilter(
		field_name="categories__modality",
		choices=CategoryModality.choices,
		distinct=True,
		label="Intervention modality of the article's categories",
		help_text=(
			"Filter by the intervention modality of the article's categories; "
			"one of the CategoryModality values."
		),
	)
	journal_slug = filters.CharFilter(
		method="filter_journal",
		label="Journal",
		help_text="Filter by journal name (convert spaces to dashes), case-insensitive exact match.",
	)
	team_id = filters.NumberFilter(
		field_name="teams__id",
		lookup_expr="exact",
		label="Team ID",
		help_text="Filter by team ID.",
	)
	site_id = filters.NumberFilter(
		method="filter_site",
		label="Site ID",
		help_text=(
			"Filter by Django Site ID; returns articles carrying a subject in "
			"that site's scope (see CustomSetting.scope_subjects)."
		),
	)
	subject_id = filters.NumberFilter(
		field_name="subjects__id",
		lookup_expr="exact",
		label="Subject ID",
		help_text="Filter by subject ID (see /subjects/). Commonly combined with team_id.",
	)
	subjects = filters.BaseInFilter(
		method="filter_subjects_all",
		label="All subject IDs (comma-separated, AND match)",
		help_text=(
			"Comma-separated list of subject IDs with AND semantics — returns "
			"only articles tagged with *all* listed subjects, e.g. ?subjects=1,2."
		),
	)
	subjects_any = filters.BaseInFilter(
		method="filter_subjects_any",
		label="Any subject IDs (comma-separated, OR match)",
		help_text=(
			"Comma-separated list of subject IDs with OR semantics — returns "
			"articles tagged with *any* of the listed subjects, e.g. "
			"?subjects_any=1,2."
		),
	)
	source_id = filters.NumberFilter(
		field_name="sources__source_id",
		lookup_expr="exact",
		label="Source ID",
		help_text="Filter by source ID (see /sources/).",
	)

	# New parameters for special article types
	relevant = filters.BooleanFilter(
		method="filter_relevant",
		label="Relevant",
		help_text=(
			"Filter for relevant articles (true/false). Relevance only counts "
			"for the subjects the caller can see (the site's scope): an editor "
			"verdict or ML consensus on a subject outside it never makes an "
			"article relevant. When combined with subject_id, subjects, and/or "
			"subjects_any, relevance is further scoped to those of the subjects "
			"the caller can see — only articles relevant *for one of them* (via "
			"ML predictions or manual marking) are returned."
		),
	)
	relevance_rule = filters.ChoiceFilter(
		method="filter_relevance_rule",
		choices=(
			("api", "api"),
			("editorial", "editorial"),
		),
		label="Relevance rule",
		help_text=(
			"Which rule relevant= uses. api (the default): relevant by a human "
			"OR by AI — an editor marked it relevant, or the ML consensus says "
			"so, even where an editor marked it not relevant. editorial: an "
			"editor's verdict wins for each subject, so an article an editor "
			"marked not relevant stays out however confident the models are "
			"(the rule the RSS feeds use). Scoped like relevant=. On the list "
			"it has no effect without relevant=; on /articles/stats/ it also "
			"sets the rule behind the relevant count. ml_threshold is a separate "
			"filter on what the models say, so adding it also drops articles "
			"only an editor marked relevant. Invalid values return 400."
		),
	)
	ml_threshold = filters.NumberFilter(
		method="filter_ml_threshold",
		label="ML Threshold (0.0-1.0)",
		help_text=(
			"The consensus rule behind relevant=true, with a custom confidence. "
			"An article matches when enough models (per its subject's ML "
			"consensus setting: any, majority or all) classed it relevant with "
			"at least this probability. A model classes an article relevant only "
			"at or above the cutoff its prediction run used (0.8 by default), so "
			"values below that cutoff return the same articles as the cutoff. "
			"Subjects with ML "
			"predictions turned off never match. Scoped like relevant=: only "
			"the subjects the caller can see count, narrowed to "
			"subject_id/subjects/subjects_any when provided. Defaults to 0.8 "
			"when relevant=true and this is omitted. To filter on the displayed "
			"ml_score instead, use ml_score_min."
		),
		widget=forms.NumberInput(attrs={"step": "0.01", "min": "0.0", "max": "1.0"}),
	)
	# Unlike ml_threshold this is a plain comparison on the stored column, so it
	# can be a field_name/lookup_expr filter. min_value/max_value land on the
	# form's DecimalField, which makes an out-of-range value a 400 instead of
	# the silent empty page ml_threshold returns.
	ml_score_min = filters.NumberFilter(
		field_name="ml_score",
		lookup_expr="gte",
		min_value=0,
		max_value=1,
		label="Minimum ML score (0.0-1.0)",
		help_text=(
			"Only articles whose ml_score (the score shown on each article) is at "
			"least this value. Articles without an ml_score are left out. Not "
			"scoped by subject_id: ml_score averages the latest prediction of "
			"every model for every subject the article was scored for. Unlike "
			"ml_threshold it applies no consensus rule."
		),
		widget=forms.NumberInput(attrs={"step": "0.01", "min": "0.0", "max": "1.0"}),
	)
	open_access = filters.BooleanFilter(
		method="filter_open_access",
		label="Open Access",
		help_text="Filter for open access articles (true/false).",
	)
	last_days = filters.NumberFilter(
		method="filter_last_days",
		label="Last Days",
		help_text="Filter for articles discovered in the last N days.",
	)
	week = filters.NumberFilter(
		method="filter_week",
		label="Week",
		help_text="Filter for a specific ISO week number; requires year to be set too.",
	)
	year = filters.NumberFilter(
		method="filter_year",
		label="Year",
		help_text="Year to use together with the week parameter; has no effect on its own.",
	)
	has_clinical_trials = filters.BooleanFilter(
		method="filter_has_clinical_trials",
		label="Has Clinical Trials",
		help_text=(
			"Filter for articles linked to one or more clinical trials (true/false). "
			"A link an editor removed does not count."
		),
	)
	has_takeaways = filters.BooleanFilter(
		method="filter_has_takeaways",
		label="Has takeaways",
		help_text=_HAS_TAKEAWAYS_HELP_ARTICLES,
	)
	discovery_date_after, discovery_date_before = _discovery_date_filters("Articles")
	published_date_after = filters.DateFilter(
		method="filter_published_date_after",
		input_formats=["%Y-%m-%d"],
		label="Published date on or after (YYYY-MM-DD)",
		help_text=(
			"Articles published on or after this date (YYYY-MM-DD, inclusive). "
			"Invalid or non-ISO-8601 dates return 400 Bad Request."
		),
	)
	published_date_before = filters.DateFilter(
		method="filter_published_date_before",
		input_formats=["%Y-%m-%d"],
		label="Published date on or before (YYYY-MM-DD)",
		help_text=(
			"Articles published on or before this date (YYYY-MM-DD, inclusive — "
			"the full day is included). Invalid or non-ISO-8601 dates return 400 "
			"Bad Request."
		),
	)

	class Meta:
		model = Articles
		fields = [
			"title",
			"summary",
			"search",
			"author_id",
			"lab_id",
			"doi",
			"pmid",
			"category_slug",
			"category_id",
			"category_modality",
			"journal_slug",
			"team_id",
			"site_id",
			"subject_id",
			"source_id",
			"relevant",
			"relevance_rule",
			"ml_threshold",
			"ml_score_min",
			"open_access",
			"last_days",
			"week",
			"year",
			"has_clinical_trials",
			"has_takeaways",
			"published_date_after",
			"published_date_before",
			"discovery_date_after",
			"discovery_date_before",
		]

	def filter_lab_id(self, queryset, name, value):
		"""Papers by the lab's head or members, matching the lab's ``articles`` counts on
		/labs/ (see ``gregory.services.lab_topics``): every author row with the role head
		or member counts, duplicates of one person included, and a paper counts once.

		The author IDs are fetched first and passed as a list: a few dozen rows, and
		Postgres plans the literal list far better than a membership subquery (about
		3 ms against 500 ms on a large lab). ``pk__in`` keeps each paper once without a
		DISTINCT. A lab the caller cannot see on /labs/ matches nothing."""
		author_ids = list(
			LabMembership.objects.filter(
				lab__in=Lab.objects.filter(pk=value).filter(
					visible_labs_q(request_scope(self.request))
				),
				role__in=[LabMembership.Role.HEAD, LabMembership.Role.MEMBER],
			).values_list("author_id", flat=True)
		)
		if not author_ids:
			return queryset.none()
		return queryset.filter(
			pk__in=Articles.authors.through.objects.filter(authors_id__in=author_ids).values(
				"articles_id"
			)
		)

	def filter_doi(self, queryset, name, value):
		"""
		Filter by one or more DOIs (case-insensitive).
		Accepts a single DOI or a comma-separated list, e.g. ?doi=10.1/a or ?doi=10.1/a,10.2/b
		"""
		dois = list({d.strip().upper() for d in value.split(",") if d.strip()})
		if not dois:
			return queryset
		if len(dois) == 1:
			return queryset.filter(doi__iexact=dois[0])
		return queryset.annotate(_doi_upper=Upper("doi")).filter(_doi_upper__in=dois)

	def filter_title(self, queryset, name, value):
		"""
		Search in title field using uppercase column for performance
		"""
		return queryset.filter(utitle__contains=value.upper())

	def filter_summary(self, queryset, name, value):
		"""
		Search in summary field using uppercase column for performance
		"""
		return queryset.filter(usummary__contains=value.upper())

	def filter_search(self, queryset, name, value):
		"""
		Boolean search across title and summary using GIN-indexed uppercase columns.

		Bare terms are AND-ed; uppercase OR/NOT and "quoted phrases" are supported.
		Single-term queries behave identically to before (substring match).
		"""
		from api.utils.search import ARTICLE_SEARCH_LOOKUPS, build_search_q
		q = build_search_q(value, ARTICLE_SEARCH_LOOKUPS)
		if q is None:
			return queryset
		return queryset.filter(q)

	def filter_site(self, queryset, name, value):
		"""
		Articles carrying a subject in the given Django Site's scope
		(CustomSetting.scope_subjects).

		Uses Exists() rather than a join filter: an article with two subjects
		in the site's scope would otherwise be duplicated by the join (same
		reasoning as OrgVisibilityMixin).
		"""
		subquery = queryset.model.objects.filter(
			pk=models.OuterRef("pk"), subjects__id__in=_site_scope_subject_ids(value)
		)
		return queryset.filter(models.Exists(subquery))

	def filter_journal(self, queryset, name, value):
		"""
		Filter by journal using case-insensitive regex matching.
		Handles URL-encoded journal names.
		"""
		from urllib.parse import unquote

		journal_name = unquote(value)
		return queryset.filter(container_title__iregex=f"^{journal_name}$")

	def _parse_ml_threshold(self, default=0.8):
		"""
		Helper method to safely parse ml_threshold parameter from request.
		Returns default value if parameter is missing, empty, or invalid.
		"""
		try:
			threshold_param = self.request.GET.get("ml_threshold", str(default))
			if threshold_param == "" or threshold_param is None:
				return default
			else:
				threshold = float(threshold_param)
				if not 0.0 <= threshold <= 1.0:
					return default  # Use default if invalid range
				return threshold
		except (ValueError, TypeError):
			return default  # Use default if conversion fails

	def _relevance_rule_is_editorial(self):
		"""Whether ``relevance_rule=editorial`` was asked for. Read from the
		request, like ml_threshold, because /articles/stats/ calls
		filter_relevant directly on an unvalidated filter instance. An invalid
		value never gets this far: relevance_rule's ChoiceFilter turns it into
		a 400 when the list or stats queryset is filtered first."""
		return self.request.GET.get("relevance_rule") == "editorial"

	def _request_subject_ids(self):
		"""
		Collect the subject IDs the current request already scopes the query
		to, from ``subject_id`` (singular), ``subjects`` (AND list) and
		``subjects_any`` (OR list) -- whichever of the three the caller used.

		``filter_relevant``/``filter_ml_threshold`` need this because
		``ml_relevant_articles_q`` defaults to checking consensus across
		*every* auto_predict subject in the database when given no subject
		list. Previously these two filters only ever read ``subject_id``
		singular, so a request combining ``relevant=true`` with
		``subjects``/``subjects_any`` (or, under site-scoped visibility, any
		future subject-list scoping) had its relevance check silently widen
		back to the whole database -- an article could be returned as
		"relevant" on the strength of ML consensus reached for a completely
		different, unrelated subject. Returns ``None`` when the request names
		no subject at all. Relevance filters do not call this directly: they
		go through ``_relevance_subject_ids``, which also applies the caller's
		visible scope.
		"""
		ids = set()
		subject_id = self.request.GET.get("subject_id")
		if subject_id:
			try:
				ids.add(int(subject_id))
			except (TypeError, ValueError):
				pass
		for param in ("subjects", "subjects_any"):
			raw = self.request.GET.get(param)
			if not raw:
				continue
			for piece in raw.split(","):
				piece = piece.strip()
				if not piece:
					continue
				try:
					ids.add(int(piece))
				except (TypeError, ValueError):
					continue
		return sorted(ids) if ids else None

	def _relevance_subject_ids(self):
		"""
		The subjects whose relevance may count for this request: the ones it
		names (``_request_subject_ids``), kept to the ones the caller can see
		(``request.visible_subject_ids``, the site scope set by
		``VisibleOrgMiddleware``).

		Without the visible scope, a request that names no subject would
		read editor verdicts and ML consensus for every subject in the
		database. The article itself is visible (it carries a visible
		subject), but another site's editor "yes", or the models' consensus
		on a subject this site does not cover, would make it count as
		relevant here. Naming a subject outside the scope does not widen it
		either: that subject's verdicts are not the caller's to read, so
		the scope comes out empty and nothing counts as relevant.

		Returns ``None`` (every subject) only when no visibility scope is
		attached to the request at all -- code paths that bypass the
		middleware, as SubjectVisibilityMixin does. A scope adds no join:
		both halves of the rule already loop over or filter by subject ids,
		and a smaller list means fewer per-subject ML subqueries.
		"""
		named = self._request_subject_ids()
		visible = getattr(self.request, "visible_subject_ids", None)
		if visible is None:
			return named
		visible = set(visible)
		if named is None:
			return sorted(visible)
		return sorted(visible.intersection(named))

	def _get_ml_relevant_articles_query(self, threshold=0.8, subject_ids=None):
		"""Build a database-level query to find ML-relevant articles based on consensus logic.

		If subject_ids is provided, only check relevance for those subjects.
		"""
		return ml_relevant_articles_q(threshold, subject_ids)

	def filter_relevant(self, queryset, name, value):
		"""
		Filter for relevant articles: relevant by a human OR by AI. An editor
		marked it relevant, or the ML consensus says so -- an editor's "not
		relevant" does not hide an ML "yes" here. That is deliberate: the API
		is raw material and each frontend decides how to use it. Editorial
		surfaces (relevant-only sitemaps, RSS feeds) use the stricter rule;
		see relevant_articles_q. A frontend that wants that stricter rule
		opts in with relevance_rule=editorial; the default never changes.
		Uses ml_threshold parameter if provided, otherwise defaults to 0.8

		Relevance only counts for the subjects the caller can see; when
		subject_id, subjects, and/or subjects_any is provided, only for those
		of them (see _relevance_subject_ids).

		relevant=false is the exact complement of relevant=true.
		"""
		subject_ids = self._relevance_subject_ids()
		threshold = self._parse_ml_threshold(0.8)
		relevant_q = relevant_articles_q(
			subject_ids,
			threshold,
			editor_verdict_wins=self._relevance_rule_is_editorial(),
		)

		if value:
			return queryset.filter(relevant_q)
		return queryset.exclude(relevant_q)

	def filter_relevance_rule(self, queryset, name, value):
		"""No-op on the rows: read by filter_relevant. Declared so the value
		is validated (400 on anything but api/editorial) and documented."""
		return queryset

	def filter_ml_threshold(self, queryset, name, value):
		"""
		Filter for articles with ML predictions above the specified threshold.
		Works independently or in combination with the relevant filter.
		"""
		try:
			threshold = float(value)
			if not 0.0 <= threshold <= 1.0:
				# Invalid threshold, return empty queryset
				return queryset.none()

			# Scope to the visible subjects, and to subject_id/subjects/
			# subjects_any if provided
			subject_ids = self._relevance_subject_ids()

			# Use efficient database-level query instead of Python loop
			ml_relevant_q = self._get_ml_relevant_articles_query(
				threshold, subject_ids
			)
			return queryset.filter(ml_relevant_q)

		except (ValueError, TypeError):
			# Invalid threshold format, return empty queryset
			return queryset.none()

	def filter_open_access(self, queryset, name, value):
		"""
		Filter for open access articles
		"""
		if value:
			return queryset.filter(access="open")
		else:
			return queryset.exclude(access="open")

	def filter_last_days(self, queryset, name, value):
		"""
		Filter for articles from the last X days
		"""
		if not value:
			return queryset

		try:
			# Convert to float first, then int (handles '10.5' -> 10)
			days = int(float(value))
			if days <= 0:
				return queryset

			days_ago = timezone.now() - timedelta(days=days)
			return queryset.filter(discovery_date__gte=days_ago)
		except (ValueError, TypeError, OverflowError):
			# Return unfiltered queryset if value is invalid
			return queryset

	def filter_week(self, queryset, name, value):
		"""
		Filter for articles from a specific week (requires year parameter)
		"""
		year = self.request.GET.get("year")
		if value and year:
			try:
				week_num = int(value)
				year_num = int(year)

				# Calculate first and last day of the week
				first_day_of_week = datetime.strptime(
					f"{year_num}-W{week_num - 1}-1", "%Y-W%W-%w"
				)
				last_day_of_week = first_day_of_week + timedelta(days=6.9)

				return queryset.filter(
					discovery_date__gte=first_day_of_week.replace(
						tzinfo=timezone.get_current_timezone()
					),
					discovery_date__lte=last_day_of_week.replace(
						tzinfo=timezone.get_current_timezone()
					),
				)
			except (ValueError, TypeError):
				pass
		return queryset

	def filter_year(self, queryset, name, value):
		"""
		Filter for articles from a specific year (used with week parameter)
		This filter doesn't modify the queryset directly - it's used by filter_week
		"""
		return queryset

	def filter_has_clinical_trials(self, queryset, name, value):
		"""
		Filter articles by whether they are linked to at least one clinical trial.
		When value is None (parameter absent or empty), all articles are returned.
		"""
		if value is None:
			return queryset
		# suppressed links (unlinked by an editor) don't count as linked.
		linked = Exists(
			ArticleTrialReference.objects.filter(
				article=OuterRef("pk"), suppressed=False
			)
		)
		return queryset.filter(linked) if value else queryset.exclude(linked)

	def filter_has_takeaways(self, queryset, name, value):
		return _filter_has_takeaways(
			queryset,
			ArticleSiteContent,
			"article",
			"site_id__in",
			editorial_site_ids(self.request),
			value,
		)

	def filter_published_date_after(self, queryset, name, value):
		# Use datetime boundary so the btree index on published_date is usable.
		start = timezone.make_aware(datetime(value.year, value.month, value.day))
		return queryset.filter(published_date__gte=start)

	def filter_published_date_before(self, queryset, name, value):
		# Strict less-than start of next day keeps whole-day inclusive semantics
		# while allowing the btree index on published_date to be used.
		if value == date.max:
			# 9999-12-31 has no next day; everything dated is on or before it.
			return queryset.filter(published_date__isnull=False)
		next_day = value + timedelta(days=1)
		end = timezone.make_aware(datetime(next_day.year, next_day.month, next_day.day))
		return queryset.filter(published_date__lt=end)


class TrialFilter(SubjectFilterMixin, filters.FilterSet):
	"""
	Filter class for Trials, allowing searching by title, summary,
	and scientific title, and combined search across all three fields,
	plus filtering by recruitment status, team, and subject.
	"""

	# Core search filters
	title = filters.CharFilter(
		method="filter_title",
		label="Title",
		help_text="Case-insensitive substring match against the title only.",
	)
	summary = filters.CharFilter(
		method="filter_summary",
		label="Summary",
		help_text="Case-insensitive substring match against the summary only.",
	)
	search = filters.CharFilter(
		method="filter_search",
		label="Search",
		help_text=(
			"Boolean search across title, summary and scientific title. Bare "
			'terms are AND-ed; uppercase OR/NOT and "quoted phrases" are '
			"supported. Registries outside ClinicalTrials.gov usually put a "
			"trial's name and acronym only in the scientific title."
		),
	)

	# ID and relationship filters
	trial_id = filters.NumberFilter(
		field_name="trial_id",
		lookup_expr="exact",
		label="Trial ID",
		help_text="Filter by a specific trial ID.",
	)
	team_id = filters.NumberFilter(
		field_name="teams__id",
		lookup_expr="exact",
		label="Team ID",
		help_text="Filter by team ID.",
	)
	site_id = filters.NumberFilter(
		method="filter_site",
		label="Site ID",
		help_text=(
			"Filter by Django Site ID; returns trials carrying a subject in "
			"that site's scope (see CustomSetting.scope_subjects)."
		),
	)
	subject_id = filters.NumberFilter(
		field_name="subjects__id",
		lookup_expr="exact",
		label="Subject ID",
		help_text="Filter by subject ID (see /subjects/).",
	)
	subjects = filters.BaseInFilter(
		method="filter_subjects_all",
		label="All subject IDs (comma-separated, AND match)",
		help_text=(
			"Comma-separated list of subject IDs with AND semantics — returns "
			"only trials tagged with *all* listed subjects, e.g. ?subjects=1,2."
		),
	)
	subjects_any = filters.BaseInFilter(
		method="filter_subjects_any",
		label="Any subject IDs (comma-separated, OR match)",
		help_text=(
			"Comma-separated list of subject IDs with OR semantics — returns "
			"trials tagged with *any* of the listed subjects, e.g. "
			"?subjects_any=1,2."
		),
	)
	category_slug = filters.CharFilter(
		field_name="categories__category_slug",
		lookup_expr="exact",
		label="Category Slug",
		help_text="Filter by category slug (see /categories/).",
	)
	category_id = filters.NumberFilter(
		field_name="categories__id",
		lookup_expr="exact",
		label="Category ID",
		help_text="Filter by category ID (see /categories/).",
	)
	category_modality = filters.ChoiceFilter(
		field_name="categories__modality",
		choices=CategoryModality.choices,
		distinct=True,
		label="Intervention modality of the trial's categories",
		help_text=(
			"Filter by the intervention modality of the trial's categories; "
			"one of the CategoryModality values."
		),
	)
	source_id = filters.NumberFilter(
		field_name="sources__source_id",
		lookup_expr="exact",
		label="Source ID",
		help_text="Filter by source ID (see /sources/).",
	)

	# Registry identifier filters
	# Each accepts one or more comma-separated values and returns trials whose
	# identifiers JSON (or acronym) matches *any* of them, case-insensitively.
	# ``identifiers`` is the umbrella param: a mixed list matched across every
	# registry key at once. The typed params below scope to a single registry.
	# The format decides what a value matches, not which param it arrived in —
	# see _match_registry_ids.
	identifiers = filters.BaseInFilter(
		method="filter_identifiers",
		label="Mixed registry id(s), comma-separated; matches any registry (case-insensitive)",
		help_text=(
			"Mixed list of registry identifiers, comma-separated, matched across "
			"every registry the id's own format identifies it as, "
			"case-insensitive — not just NCT/EudraCT/EUCT/EUCTR/CTIS, e.g. "
			"?identifiers=NCT02521311,2020-001234-12,ISRCTN14048364. Any common "
			"format is accepted (a bare number, or EUDRACT/EUCTR/CTIS-prefixed). "
			"Matches ids from the trial's "
			"registry record, its secondary ids, and the sponsor's study code — "
			"a lookup can return more than one row when a trial was imported "
			"from two registries and hasn't been merged yet. Acronyms are "
			"excluded (not unique) — use acronym for those."
		),
	)
	nct = filters.BaseInFilter(
		method="filter_nct",
		label="NCT ID(s), comma-separated; matches any (case-insensitive)",
		help_text=(
			"ClinicalTrials.gov NCT id(s), comma-separated, matches any "
			"(case-insensitive), e.g. ?nct=NCT02521311,NCT06065670. Matches ids "
			"from the trial's registry record, its secondary ids, and the "
			"sponsor's study code — a lookup can return more than one row when "
			"a trial was imported from two registries and hasn't been merged yet."
		),
	)
	eudract = filters.BaseInFilter(
		method="filter_eudract",
		label="EudraCT number(s), comma-separated; matches any format",
		help_text=(
			"EudraCT number(s), comma-separated, matches any (case-insensitive). "
			"Any common format is accepted — bare (2020-001234-12), "
			"EUDRACT-prefixed, or EUCTR-prefixed with a member-state suffix "
			"(EUCTR2020-001234-12-DE) — the number's own shape decides the "
			"match, so this also finds a trial whose EudraCT number sits only "
			"in a CTIS-shaped registry key or in free-text secondary ids/study "
			"code. Matches ids from the trial's registry record, its secondary "
			"ids, and the sponsor's study code — a lookup can return more than "
			"one row when a trial was imported from two registries and hasn't "
			"been merged yet."
		),
	)
	euct = filters.BaseInFilter(
		method="filter_euct",
		label="EU CT / EUCTR number(s), comma-separated; matches any format",
		help_text=(
			"EU CT / EUCTR number(s), comma-separated, matches any "
			"(case-insensitive). Matches either the euct or euctr identifier "
			"key, plus any common format (bare, EUCTR-prefixed, …) from the "
			"trial's secondary ids or the sponsor's study code. A lookup can "
			"return more than one row when a trial was imported from two "
			"registries and hasn't been merged yet."
		),
	)
	ctis = filters.BaseInFilter(
		method="filter_ctis",
		label="CTIS number(s), comma-separated; matches any format",
		help_text=(
			"CTIS number(s), comma-separated, matches any (case-insensitive). "
			"Any common format is accepted (bare 2023-507431-37-00 or "
			"CTIS-prefixed). Matches ids from the trial's registry record, its "
			"secondary ids, and the sponsor's study code — a lookup can return "
			"more than one row when a trial was imported from two registries "
			"and hasn't been merged yet."
		),
	)
	acronym = filters.BaseInFilter(
		method="filter_acronym",
		label="Trial acronym(s), comma-separated; matches any (case-insensitive)",
		help_text=(
			"Trial acronym(s), comma-separated, matches any (case-insensitive), "
			"e.g. ?acronym=ReCOVER,MODIF-MS."
		),
	)
	acronym_contains = filters.CharFilter(
		method="filter_acronym_contains",
		label="Acronym contains",
		help_text=(
			"Case-insensitive substring match against the trial acronym, "
			"e.g. ?acronym_contains=prom finds PROMISE and PROMOTE. Single "
			"value (commas are matched literally). Trials without an acronym "
			"never match. Use ?acronym= for an exact match."
		),
	)

	# Trial-specific filters
	recruitment_status = filters.CharFilter(
		field_name="recruitment_status",
		lookup_expr="iexact",
		label="Recruitment status (raw, legacy)",
		help_text=(
			"Raw-text case-insensitive exact match against the registry's own "
			'recruitment-status string (e.g. "Recruiting" matches "RECRUITING" '
			'but not "Not Recruiting") — free text, so it silently misses '
			"spelling/format variants across registries. Prefer "
			"recruitment_status_normalized."
		),
	)
	status = filters.CharFilter(
		field_name="recruitment_status",
		lookup_expr="iexact",
		label="Recruitment status (legacy alias of recruitment_status)",
		help_text=(
			"Legacy alias for recruitment_status — same raw-text, "
			"case-insensitive exact match. Prefer recruitment_status_normalized."
		),
	)  # Legacy alias for backward compatibility
	recruitment_status_normalized = ChoiceInFilter(
		field_name="recruitment_status_normalized",
		lookup_expr="in",
		choices=TrialRecruitmentStatus.choices,
		label="One or more canonical recruitment statuses, comma-separated (OR), "
		"e.g. ?recruitment_status_normalized=recruiting,active_not_recruiting",
		help_text=(
			"Exact match against the canonical recruitment status; accepts one "
			"or more comma-separated values (OR semantics). One of: "
			"not_yet_recruiting, recruiting, enrolling_by_invitation, "
			"active_not_recruiting, not_recruiting, suspended, completed, "
			"terminated, withdrawn, unknown, other."
		),
	)
	has_takeaways = filters.BooleanFilter(
		method="filter_has_takeaways",
		label="Has takeaways",
		help_text=_HAS_TAKEAWAYS_HELP_TRIALS,
	)
	internal_number = filters.CharFilter(
		field_name="internal_number",
		lookup_expr="icontains",
		label="Internal number",
		help_text="Filter by WHO internal number (case-insensitive substring).",
	)
	phase = filters.CharFilter(
		field_name="phase",
		lookup_expr="icontains",
		label="Phase (raw, legacy)",
		help_text=(
			"Raw-text contains filter on the registry's own phase string "
			'(Phase I, II, III, etc.) — free text, so it silently misses '
			'spelling/format variants (e.g. "Phase III" vs "Phase 3"). Prefer '
			"phase_normalized."
		),
	)
	phase_normalized = ChoiceInFilter(
		field_name="phase_normalized",
		lookup_expr="in",
		choices=TrialPhase.choices,
		label="One or more canonical phases, comma-separated (OR), "
		"e.g. ?phase_normalized=phase_2,phase_3",
		help_text=(
			"Exact match against the canonical phase; accepts one or more "
			"comma-separated values (OR semantics). One of: early_phase_1, "
			"phase_1, phase_1_2, phase_2, phase_2_3, phase_3, phase_3_4, "
			"phase_4, post_market, not_applicable, other."
		),
	)
	study_type = filters.CharFilter(
		field_name="study_type",
		lookup_expr="icontains",
		label="Study type (raw, legacy)",
		help_text=(
			"Legacy free-text case-insensitive substring filter on the raw "
			"registry study-type string — can both overmatch and undermatch "
			'across registries (e.g. matches "Interventional clinical trial of '
			'medicinal product" but misses "Intervention"); prefer '
			"study_type_normalized."
		),
	)
	study_type_normalized = filters.ChoiceFilter(
		choices=TrialStudyType.choices,
		label="Canonical study type",
		help_text=(
			"Exact match against the canonical study type; one of: "
			"interventional, observational, expanded_access, basic_science, "
			"other."
		),
	)
	primary_sponsor = filters.CharFilter(
		field_name="primary_sponsor",
		lookup_expr="icontains",
		label="Primary sponsor (raw, legacy)",
		help_text=(
			"Legacy free-text case-insensitive substring filter on the raw "
			"registry sponsor string — silently misses spelling/duplicate "
			"variants across registries; prefer sponsor_id/sponsor_slug."
		),
	)  # Legacy: free-text on the raw registry string — prefer sponsor_id/sponsor_slug
	sponsor_id = filters.NumberFilter(
		field_name="primary_sponsor_normalized_id",
		lookup_expr="exact",
		label="Canonical sponsor ID (see /sponsors/)",
		help_text="Exact match against a canonical sponsor's id (see /sponsors/).",
	)
	sponsor_slug = filters.CharFilter(
		field_name="primary_sponsor_normalized__slug",
		lookup_expr="exact",
		label="Canonical sponsor slug (see /sponsors/)",
		help_text="Exact match against a canonical sponsor's slug (see /sponsors/).",
	)
	source_register = filters.CharFilter(
		field_name="source_register",
		lookup_expr="icontains",
		label="Source registry",
		help_text="Filter by source registry (case-insensitive substring).",
	)
	countries = filters.CharFilter(
		field_name="countries",
		lookup_expr="icontains",
		label="Countries (raw, legacy)",
		help_text=(
			"Raw-text case-insensitive substring filter on the registry's own "
			"countries string — free text, so it silently misses "
			"spelling/format variants across registries. See country for the "
			"normalized equivalent."
		),
	)
	country = filters.CharFilter(
		method="filter_country",
		label="Normalized country: one or more ISO 3166-1 alpha-2 codes, comma-separated, "
		"e.g. ?country=DE or ?country=DE,FR (OR semantics)",
		help_text=(
			"Match against one or more normalized country codes (ISO 3166-1 "
			"alpha-2), comma-separated, OR semantics (e.g. ?country=DE or "
			"?country=DE,FR), derived from every source's raw country data."
		),
	)
	region = filters.ChoiceFilter(
		method="filter_region",
		choices=TrialRegion.choices,
		label="Normalized region, derived from the trial's countries",
		help_text=(
			"Exact match against a normalized region derived from the trial's "
			"countries; one of: africa, asia, europe, north_america, "
			"south_america, oceania (e.g. ?region=europe)."
		),
	)

	# Medical/research filters
	condition = filters.CharFilter(
		field_name="condition",
		lookup_expr="icontains",
		label="Condition",
		help_text="Filter by medical condition (case-insensitive substring).",
	)
	intervention = filters.CharFilter(
		field_name="intervention",
		lookup_expr="icontains",
		label="Intervention",
		help_text="Filter by intervention type (case-insensitive substring).",
	)
	therapeutic_areas = filters.CharFilter(
		field_name="therapeutic_areas",
		lookup_expr="icontains",
		label="Therapeutic areas",
		help_text="Filter by therapeutic areas (case-insensitive substring).",
	)
	inclusion_agemin = filters.CharFilter(
		field_name="inclusion_agemin",
		lookup_expr="exact",
		label="Inclusion age minimum (raw, legacy)",
		help_text=(
			"Exact match against the raw inclusion age-minimum criteria string. "
			"Prefer age_eligible for a numeric range check."
		),
	)
	inclusion_agemax = filters.CharFilter(
		field_name="inclusion_agemax",
		lookup_expr="exact",
		label="Inclusion age maximum (raw, legacy)",
		help_text=(
			"Exact match against the raw inclusion age-maximum criteria string. "
			"Prefer age_eligible for a numeric range check."
		),
	)
	age_eligible = filters.NumberFilter(
		method="filter_age_eligible",
		label="Trials whose eligible age range (in years) includes this age, "
		"e.g. ?age_eligible=40. A null min is treated as no lower bound; a null max as no upper bound.",
		help_text=(
			"Trials whose eligible age range (inclusion_age_min_years..."
			"inclusion_age_max_years, in years) includes this age, e.g. "
			"?age_eligible=40. A null min is treated as no lower bound; a null "
			"max as no upper bound."
		),
	)
	# The legacy icontains filter here was removed 2026-07-20 — it returned confidently
	# wrong results (?inclusion_gender=Female matched "Female, Male", a both-sexes trial),
	# not merely weak like the other legacy filters. See
	# INCLUSION-GENDER-NORMALIZATION-PLAN.md and docs/trials-field-normalization.md.
	inclusion_gender_normalized = filters.ChoiceFilter(
		choices=TrialSexEligibility.choices,
		label="Canonical sex eligibility",
		help_text=(
			"Exact match against canonical sex eligibility; one of: all, "
			"female, male. Replaces the removed legacy inclusion_gender "
			"substring filter, which returned confidently wrong results "
			'(?inclusion_gender=Female matched "Female, Male", a both-sexes '
			"trial). **Breaking change (2026-07-20):** ?inclusion_gender=... is "
			"no longer a recognised parameter and is silently ignored "
			"(unfiltered results), not rejected — see "
			"docs/trials-field-normalization.md."
		),
	)

	# Results filters
	has_results = filters.BooleanFilter(
		method="filter_has_results",
		label="Has results posted (results_posted flag, results completion date, results link, or results available = Yes)",
		help_text=(
			"true/false; a trial counts as having results when any of "
			"results_posted, results completion date, results link, or "
			'results-available = "Yes" is set.'
		),
	)

	# Date-range filters
	discovery_date_after, discovery_date_before = _discovery_date_filters("Trials")
	date_registration_after = filters.DateFilter(
		field_name="date_registration",
		lookup_expr="gte",
		input_formats=["%Y-%m-%d"],
		label="Date registered on or after (YYYY-MM-DD)",
		help_text=(
			"Trials registered on or after this date (YYYY-MM-DD, inclusive). "
			"Invalid or non-ISO-8601 dates return 400 Bad Request."
		),
	)
	date_registration_before = filters.DateFilter(
		field_name="date_registration",
		lookup_expr="lte",
		input_formats=["%Y-%m-%d"],
		label="Date registered on or before (YYYY-MM-DD)",
		help_text=(
			"Trials registered on or before this date (YYYY-MM-DD, inclusive). "
			"Invalid or non-ISO-8601 dates return 400 Bad Request."
		),
	)

	has_patent_link = filters.BooleanFilter(
		method="filter_has_patent_link",
		label="Has a linked patent family",
		help_text=(
			"true: trials with at least one visible, unsuppressed link to a "
			"patent family; false: without. Counts category-basis links and "
			"links an editor added by hand; subject-basis detected links only "
			"with include_subject_links=true. Only sites with patents "
			"enabled count: for any other caller this matches nothing."
		),
	)
	include_subject_links = filters.BooleanFilter(
		method="filter_include_subject_links",
		label="Include subject-basis patent links",
		help_text=(
			"Count and show patent links that rest on a shared subject only "
			"(has_patent_link, patent_links on a single trial). They are "
			"noisy for large sponsors, so by default only links on a shared "
			"category, and links an editor added by hand, are used."
		),
	)

	class Meta:
		model = Trials
		fields = [
			"trial_id",
			"title",
			"summary",
			"search",
			"recruitment_status",
			"status",
			"recruitment_status_normalized",
			"team_id",
			"site_id",
			"subject_id",
			"category_slug",
			"category_id",
			"category_modality",
			"source_id",
			"identifiers",
			"nct",
			"eudract",
			"euct",
			"ctis",
			"acronym",
			"internal_number",
			"phase",
			"phase_normalized",
			"study_type",
			"study_type_normalized",
			"primary_sponsor",
			"sponsor_id",
			"sponsor_slug",
			"source_register",
			"countries",
			"country",
			"region",
			"condition",
			"intervention",
			"therapeutic_areas",
			"inclusion_agemin",
			"inclusion_agemax",
			"age_eligible",
			"inclusion_gender_normalized",
			"has_results",
			"date_registration_after",
			"date_registration_before",
			"discovery_date_after",
			"discovery_date_before",
			"has_takeaways",
			"has_patent_link",
			"include_subject_links",
		]

	def filter_has_patent_link(self, queryset, name, value):
		if value is None:
			return queryset
		has_link = Exists(
			visible_patent_trial_links_queryset(self.request).filter(
				trial=OuterRef("pk")
			)
		)
		return queryset.filter(has_link) if value else queryset.exclude(has_link)

	def filter_include_subject_links(self, queryset, name, value):
		"""No-op on the rows: read by visible_patent_trial_links_queryset()
		wherever links are counted or shown. Declared so it is validated and
		documented like any other parameter."""
		return queryset

	def filter_has_takeaways(self, queryset, name, value):
		return _filter_has_takeaways(
			queryset,
			TrialOrgContent,
			"trial",
			"organization_id__in",
			editorial_org_ids(self.request),
			value,
		)

	def filter_title(self, queryset, name, value):
		"""
		Search in title field using uppercase column for performance
		"""
		return queryset.filter(utitle__contains=value.upper())

	def filter_summary(self, queryset, name, value):
		"""
		Search in summary field using uppercase column for performance
		"""
		return queryset.filter(usummary__contains=value.upper())

	def filter_search(self, queryset, name, value):
		"""
		Boolean search across title, summary and scientific title using
		GIN-indexed uppercase columns/expressions.

		Bare terms are AND-ed; uppercase OR/NOT and "quoted phrases" are supported.
		Single-term queries behave identically to before (substring match), plus
		now also matching on scientific_title. Registries outside
		ClinicalTrials.gov usually put a trial's name and acronym only in the
		scientific title, not the (lay) public title used for `title`.
		"""
		from api.utils.search import TRIAL_SEARCH_LOOKUPS, build_search_q
		q = build_search_q(value, TRIAL_SEARCH_LOOKUPS)
		if q is None:
			return queryset
		return queryset.filter(q)

	def filter_site(self, queryset, name, value):
		"""
		Trials carrying a subject in the given Django Site's scope
		(CustomSetting.scope_subjects).

		Uses Exists() rather than a join filter: a trial with two subjects in
		the site's scope would otherwise be duplicated by the join (same
		reasoning as OrgVisibilityMixin).
		"""
		subquery = queryset.model.objects.filter(
			pk=models.OuterRef("pk"), subjects__id__in=_site_scope_subject_ids(value)
		)
		return queryset.filter(models.Exists(subquery))

	def _legacy_identifier_condition(self, tokens, keys):
		"""(annotations, Q) matching trials whose ``identifiers`` JSON has any of
		``keys`` equal (case-insensitively) to any of ``tokens`` — the exact
		raw-key match this app has always done, factored out of the old
		``_match_identifier`` so ``_match_registry_ids`` can OR it together with
		the new ``identifiers_normalized__overlap`` branch below.

		``tokens`` is stripped but NOT upper-cased by the caller (the raw case
		is what ``_match_registry_ids`` needs for ``extract_identifiers``); this
		method upper-cases its own copy so the comparison lines up with the
		non-partial ``Upper(identifiers->>'<key>')`` expression indexes on the
		model (``trials_u<key>_idx`` for nct/eudract/euct/euctr/ctis), keeping
		each branch — and the BitmapOr behind the umbrella ``?identifiers=``
		filter — an index scan rather than a seq scan. (The model's partial
		*unique* indexes on the same expressions enforce integrity but are NOT
		used for these lookups: Postgres can't prove their ``identifiers ? 'key'``
		predicate.)
		"""
		wanted = {t.upper() for t in tokens}
		annotations = {}
		condition = models.Q()
		for key in keys:
			alias = f"_id_{key}"
			annotations[alias] = Upper(KeyTextTransform(key, "identifiers"))
			condition |= models.Q(**{f"{alias}__in": wanted})
		return annotations, condition

	def _match_registry_ids(self, queryset, value, legacy_keys):
		"""Return trials matching any of ``value``'s registry ids, in any common
		format — the id's own shape decides what it matches, whichever param it
		arrived in.

		Two branches, OR'd together:

		- the legacy exact/case-insensitive match against ``legacy_keys`` in the
		  raw ``identifiers`` JSON (unchanged from before this field existed);
		- ``identifiers_normalized__overlap`` against every canonical id
		  ``extract_identifiers`` can read out of the supplied token(s) — this is
		  what lets ``eudract=2023-507431-37-00`` find a CTIS number, or
		  ``identifiers=ISRCTN14048364`` work at all.

		The legacy branch is kept so the result is a strict superset of the
		pre-existing behaviour by construction: rows the identifiers_normalized
		backfill hasn't reached yet (NULL), and truncated/malformed values
		``extract_identifiers`` can't parse, still match exactly as they do
		today.
		"""
		tokens = {v.strip() for v in (value or []) if v and v.strip()}
		if not tokens:
			return queryset
		normalized = sorted(
			{f"{t}:{v}" for token in tokens for t, v in extract_identifiers(token)}
		)
		annotations, condition = self._legacy_identifier_condition(tokens, legacy_keys)
		if normalized:
			condition |= models.Q(identifiers_normalized__overlap=normalized)
		return queryset.annotate(**annotations).filter(condition)

	def filter_identifiers(self, queryset, name, value):
		"""Match a mixed list of registry id(s), in any common format, against
		any registry the trial is known under.

		Pools every comma-separated token. Each is matched against the legacy
		raw nct/eudract/euct/euctr/ctis keys (exact, case-insensitive) AND
		against ``identifiers_normalized`` — so unlike the typed params below,
		this one is a real umbrella: any registry ``extract_identifiers``
		recognises works here, e.g. ``?identifiers=ISRCTN14048364`` or
		``?identifiers=U1111-1299-8084``, not just the five legacy keys.
		Acronym is intentionally excluded: acronyms are not unique, so acronym
		matching stays opt-in via the dedicated ``?acronym=`` param.
		"""
		return self._match_registry_ids(
			queryset, value, ["nct", "eudract", "euct", "euctr", "ctis"]
		)

	def filter_nct(self, queryset, name, value: list[str]):
		"""Match ClinicalTrials.gov NCT id(s) — from the trial's registry record,
		its secondary ids, or the sponsor's study code, whichever held it."""
		return self._match_registry_ids(queryset, value, ["nct"])

	def filter_eudract(self, queryset, name, value: list[str]):
		"""Match EudraCT number(s) in any common format (bare
		``2020-001234-12``, ``EUDRACT2020-…``, or ``EUCTR2020-…-DE``) — from
		the trial's registry record, its secondary ids, or the sponsor's study
		code, whichever held it."""
		return self._match_registry_ids(queryset, value, ["eudract"])

	def filter_euct(self, queryset, name, value: list[str]):
		"""Match EU CT / EUCTR number(s) against ``identifiers['euct']`` or
		``['euctr']`` (the two keys are used interchangeably across the
		ingestion pipeline for the EU Clinical Trials register, so both are
		checked) — plus any common format from the trial's secondary ids or the
		sponsor's study code.
		"""
		return self._match_registry_ids(queryset, value, ["euct", "euctr"])

	def filter_ctis(self, queryset, name, value: list[str]):
		"""Match CTIS number(s) in any common format — from the trial's registry
		record, its secondary ids, or the sponsor's study code, whichever held
		it. A lookup can return more than one row when a trial was imported from
		two registries and hasn't been merged yet.
		"""
		return self._match_registry_ids(queryset, value, ["ctis"])

	def filter_acronym(self, queryset, name, value):
		"""Match trial acronym(s) against the ``acronym`` column (case-insensitive)."""
		wanted = {v.strip().upper() for v in (value or []) if v and v.strip()}
		if not wanted:
			return queryset
		return queryset.annotate(_uacronym=Upper("acronym")).filter(
			_uacronym__in=wanted
		)

	def filter_acronym_contains(self, queryset, name, value):
		"""Case-insensitive substring match on the ``acronym`` column.

		Unlike ``?acronym=`` (exact, comma-separated list) this takes one value.
		No index: a full scan of trials costs ~10 ms at current size.
		"""
		value = (value or "").strip()
		if not value:
			return queryset
		return queryset.filter(acronym__icontains=value)

	def filter_has_results(self, queryset, name, value):
		"""
		Filter trials by whether results have been posted.

		A trial is considered to have results when any of the following holds:
		- results_posted is True;
		- results completion date is set;
		- results link is set (not null and not an empty string);
		- "results available" is "Yes" (case-insensitive).

		?has_results=true  -> only trials with results
		?has_results=false -> only trials without results
		"""
		has_results_q = (
			models.Q(results_posted=True)
			| models.Q(results_date_completed__isnull=False)
			| (
				models.Q(results_url_link__isnull=False)
				& ~models.Q(results_url_link="")
			)
			| models.Q(results_yes_no__iexact="yes")
		)
		if value:
			return queryset.filter(has_results_q)
		return queryset.exclude(has_results_q)

	def filter_country(self, queryset, name, value):
		"""Filter to trials whose normalized country set (TrialCountry) includes ANY of
		*value* — one or more ISO 3166-1 alpha-2 codes, comma-separated, case-insensitive
		(e.g. ?country=DE or ?country=DE,FR). Uses EXISTS rather than a join+DISTINCT:
		measured 8.8 ms vs 21.8 ms on the row fetch, and it keeps the queryset free of
		DISTINCT (see the DISTINCT-pagination trap fixed in the search views). See
		docs/trials-field-normalization.md."""
		codes = [c.strip().upper() for c in (value or "").split(",") if c.strip()]
		if not codes:
			return queryset
		matches = TrialCountry.objects.filter(trial=OuterRef("pk"), country__in=codes)
		return queryset.filter(Exists(matches))

	def filter_region(self, queryset, name, value):
		"""Filter to trials whose normalized regions (regions_normalized) include *value*."""
		if not value:
			return queryset
		return queryset.filter(regions_normalized__contains=[value])

	def filter_age_eligible(self, queryset, name, value):
		"""Keep trials whose [inclusion_age_min_years, inclusion_age_max_years] range
		includes *value* (years). A null bound is open on that side, so a trial with no
		stated min/max still matches."""
		if value is None:
			return queryset
		return queryset.filter(
			Q(inclusion_age_min_years__lte=value) | Q(inclusion_age_min_years__isnull=True),
			Q(inclusion_age_max_years__gte=value) | Q(inclusion_age_max_years__isnull=True),
		)


class AuthorFilter(filters.FilterSet):
	"""Filter class for Authors, allowing searching by full name, given name, family name and filtering by author ID."""

	full_name = filters.CharFilter(
		method="filter_full_name",
		label="Full Name",
		help_text="Case-insensitive substring match against the author's full name.",
	)
	given_name = filters.CharFilter(
		field_name="given_name",
		lookup_expr="icontains",
		label="Given Name",
		help_text="Case-insensitive substring match against the given (first) name.",
	)
	family_name = filters.CharFilter(
		field_name="family_name",
		lookup_expr="icontains",
		label="Family Name",
		help_text="Case-insensitive substring match against the family (last) name.",
	)
	author_id = filters.NumberFilter(
		field_name="author_id",
		lookup_expr="exact",
		label="Author ID",
		help_text="Filter by a specific author ID.",
	)
	orcid = filters.CharFilter(
		field_name="ORCID",
		lookup_expr="icontains",
		label="ORCID",
		help_text="Case-insensitive substring match against the author's ORCID iD.",
	)
	country = filters.CharFilter(
		field_name="country",
		lookup_expr="exact",
		label="Country",
		help_text=(
			"Exact match against the author's country code, whatever its source: "
			"`country_source` in the response says whether it was set by hand "
			"(`manual`), read from ORCID (`orcid`) or worked out from the author's "
			"recent papers (`openalex`)."
		),
	)

	subjects_any = filters.BaseInFilter(
		method="filter_subjects_any",
		label="Subjects (any)",
		help_text=(
			"Comma-separated subject IDs, OR semantics: authors with at least "
			"one article in ANY of the listed subjects, e.g. ?subjects_any=1,10. "
			"An author is reached only through their articles, so this is an "
			"Exists() over articles rather than a direct field."
		),
	)
	class Meta:
		model = Authors
		fields = [
			"full_name",
			"given_name",
			"family_name",
			"author_id",
			"orcid",
			"country",
			"subjects_any",
		]

	def filter_full_name(self, queryset, name, value):
		"""Search in the full_name database field using optimized uppercase column"""
		# Use uppercase search for better performance with GIN index
		upper_value = value.upper()
		return queryset.filter(ufull_name__contains=upper_value)

	def filter_subjects_any(self, queryset, name, value: list[str]):
		"""Authors with at least one article in ANY of the given subjects.

		Exists() over Articles rather than a join on articles__subjects:
		an author with several qualifying articles would otherwise be
		returned once per article. Same reasoning as the other
		subjects_any filters.
		"""
		if not value:
			return queryset
		ids = set()
		for raw in value:
			try:
				ids.add(int(raw))
			except (TypeError, ValueError):
				continue
		if not ids:
			return queryset.none()
		subquery = Articles.objects.filter(
			authors=models.OuterRef("pk"), subjects__id__in=ids
		)
		return queryset.filter(models.Exists(subquery))

class SourceFilter(filters.FilterSet):
	"""
	Filter class for Sources, allowing filtering by team and subject.
	"""

	source_id = filters.NumberFilter(
		field_name="source_id",
		lookup_expr="exact",
		label="Source ID",
		help_text="Filter by a specific source ID.",
	)
	team_id = filters.NumberFilter(
		field_name="team__id",
		lookup_expr="exact",
		label="Team ID",
		help_text="Filter by team ID.",
	)
	subject_id = filters.NumberFilter(
		field_name="subject__id",
		lookup_expr="exact",
		label="Subject ID",
		help_text="Filter by subject ID (see /subjects/).",
	)
	active = filters.BooleanFilter(
		field_name="active",
		label="Active",
		help_text="Filter by whether the source is actively polled (true/false).",
	)
	source_for = filters.CharFilter(
		field_name="source_for",
		lookup_expr="exact",
		label="Source For",
		help_text="Exact match against the source's content type (e.g. articles vs trials).",
	)
	link = filters.CharFilter(
		field_name="link",
		lookup_expr="icontains",
		label="Link",
		help_text="Case-insensitive substring match against the source's feed/URL.",
	)

	created_after, created_before, updated_after, updated_before = _record_date_filters(
		"Sources"
	)

	class Meta:
		model = Sources
		fields = [
			"source_id",
			"team_id",
			"subject_id",
			"active",
			"source_for",
			"link",
			"created_after",
			"created_before",
			"updated_after",
			"updated_before",
		]


class SponsorFilter(filters.FilterSet):
	"""
	Filter class for Sponsors (see /sponsors/).
	"""

	sponsor_type = filters.ChoiceFilter(
		choices=SponsorType.choices,
		label="Sponsor type",
		help_text="Exact match against the canonical sponsor type (see SponsorType values).",
	)
	subject_id = filters.NumberFilter(
		method="filter_subject_id",
		label="Subject ID",
		help_text=(
			"Restrict to sponsors with at least one trial in this subject "
			"(see /subjects/). A Sponsor carries no subject of its own — it "
			"is reached only through its trials, via Exists() on "
			"Trials.primary_sponsor_normalized (see SITE-API-VISIBILITY "
			"project, site-scoped API visibility)."
		),
	)
	subjects_any = filters.BaseInFilter(
		method="filter_subjects_any",
		label="Any subject IDs (comma-separated, OR match)",
		help_text=(
			"Comma-separated list of subject IDs, OR semantics — restrict to "
			"sponsors with at least one trial in any of the listed subjects, "
			"e.g. ?subjects_any=1,2. Same Exists()-on-trials approach as "
			"subject_id."
		),
	)

	include_patent_applicants = filters.BooleanFilter(
		method="filter_include_patent_applicants",
		label="Include sponsors that only appear as patent applicants",
		help_text=(
			"true: also list sponsors that are applicants on patent families "
			"in the caller's patent scope but have no trial in scope. Off by "
			"default, so the list is exactly the sponsors with a trial. Only "
			"sites with patents enabled contribute patent applicants."
		),
	)

	class Meta:
		model = Sponsor
		fields = ["sponsor_type", "include_patent_applicants"]

	def filter_include_patent_applicants(self, queryset, name, value):
		"""No-op on the rows: SponsorViewSet.get_queryset() reads the flag
		because it widens the visibility scope (an OR with the trial scope),
		which a filter on the already-scoped queryset cannot do. Declared so
		it is validated and documented like any other parameter."""
		return queryset

	def filter_subject_id(self, queryset, name, value):
		"""
		Sponsors with >=1 trial tagged with this subject.

		Uses Exists() rather than a plain `trials__subjects__id` join filter:
		a sponsor with several qualifying trials would otherwise be
		duplicated by the join (same reasoning as ArticleFilter.filter_site /
		OrgVisibilityMixin elsewhere in this API).
		"""
		subquery = Trials.objects.filter(
			primary_sponsor_normalized=OuterRef("pk"), subjects__id=value
		)
		return queryset.filter(Exists(subquery))

	def filter_subjects_any(self, queryset, name, value: list[str]):
		"""OR-semantics equivalent of filter_subject_id for multiple subjects."""
		if not value:
			return queryset
		ids = set()
		for raw in value:
			try:
				ids.add(int(raw))
			except (TypeError, ValueError):
				continue
		if not ids:
			return queryset.none()
		subquery = Trials.objects.filter(
			primary_sponsor_normalized=OuterRef("pk"), subjects__id__in=ids
		)
		return queryset.filter(Exists(subquery))


class SubjectFilter(filters.FilterSet):
	"""
	Filter class for Subject, allowing filtering by team.
	"""

	team_id = filters.NumberFilter(
		field_name="team__id",
		lookup_expr="exact",
		label="Team ID",
		help_text="Filter by team ID.",
	)

	created_after, created_before, updated_after, updated_before = _record_date_filters(
		"Subjects"
	)

	class Meta:
		model = Subject
		fields = [
			"team_id",
			"created_after",
			"created_before",
			"updated_after",
			"updated_before",
		]


class CategoryFilter(filters.FilterSet):
	"""
	Filter class for TeamCategory, allowing filtering by team and subject.
	"""

	category_id = filters.NumberFilter(
		field_name="id",
		lookup_expr="exact",
		label="Category ID",
		help_text="Filter by a specific category ID.",
	)
	team_id = filters.NumberFilter(
		field_name="team__id",
		lookup_expr="exact",
		label="Team ID",
		help_text="Filter by team ID.",
	)
	subject_id = filters.NumberFilter(
		field_name="subjects__id",
		lookup_expr="exact",
		label="Subject ID",
		help_text="Filter by subject ID (see /subjects/).",
	)
	subjects_any = filters.BaseInFilter(
		method="filter_subjects_any",
		label="Subjects (any)",
		help_text=(
			"Comma-separated subject IDs, OR semantics: categories used within "
			"ANY of the listed subjects, e.g. ?subjects_any=1,10. Uses Exists() "
			"rather than a join so a category tagged with several of the listed "
			"subjects appears once without DISTINCT-ing the outer query."
		),
	)
	category_terms = filters.CharFilter(
		method="filter_category_terms",
		label="Category Terms",
		help_text="Case-insensitive substring match against the category's terms.",
	)

	created_after, created_before, updated_after, updated_before = _record_date_filters(
		"Categories"
	)

	class Meta:
		model = TeamCategory
		fields = [
			"category_id",
			"team_id",
			"subject_id",
			"subjects_any",
			"category_terms",
			"created_after",
			"created_before",
			"updated_after",
			"updated_before",
		]

	def filter_subjects_any(self, queryset, name, value: list[str]):
		"""Categories used within ANY of the given subjects.

		Exists() rather than a join filter: TeamCategory.subjects is an
		M2M, so a category tagged with two of the listed subjects would
		otherwise be returned twice. Same reasoning as ArticleFilter and
		OrgVisibilityMixin.
		"""
		if not value:
			return queryset
		ids = set()
		for raw in value:
			try:
				ids.add(int(raw))
			except (TypeError, ValueError):
				continue
		if not ids:
			return queryset.none()
		subquery = TeamCategory.objects.filter(
			pk=models.OuterRef("pk"), subjects__id__in=ids
		)
		return queryset.filter(models.Exists(subquery))

	def filter_category_terms(self, queryset, name, value):
		"""Filter by category terms using array overlap"""
		return queryset.filter(category_terms__icontains=value)


class PatentFilter(SubjectFilterMixin, filters.FilterSet):
	"""
	Filter class for Patents (patent families, see /patents/).

	Every filter that reaches through a multi-valued relation (applicants,
	member publications, trial links) uses Exists(), so a family never appears
	twice and the paginator's COUNT(*) needs no DISTINCT.
	"""

	title = filters.CharFilter(
		method="filter_title",
		label="Title",
		help_text="Case-insensitive substring match against the title only.",
	)
	summary = filters.CharFilter(
		method="filter_summary",
		label="Summary",
		help_text="Case-insensitive substring match against the summary only.",
	)
	search = filters.CharFilter(
		method="filter_search",
		label="Search",
		help_text=(
			"Boolean search across title and summary. Bare terms are AND-ed; "
			'uppercase OR/NOT and "quoted phrases" are supported. Claims are '
			"not searched."
		),
	)
	subject_id = filters.NumberFilter(
		field_name="subjects__id",
		lookup_expr="exact",
		label="Subject ID",
		help_text="Filter by subject ID (see /subjects/).",
	)
	site_id = filters.NumberFilter(
		method="filter_site",
		label="Site ID",
		help_text=(
			"Filter by Django Site ID; returns patents carrying a subject in "
			"that site's scope (see CustomSetting.scope_subjects). A site that "
			"does not show patents (patents_enabled off) returns nothing."
		),
	)
	category_id = filters.NumberFilter(
		field_name="categories__id",
		lookup_expr="exact",
		label="Category ID",
		help_text="Filter by category ID (see /categories/).",
	)
	category_slug = filters.CharFilter(
		field_name="categories__category_slug",
		lookup_expr="exact",
		label="Category Slug",
		help_text="Filter by category slug (see /categories/).",
	)
	category_modality = filters.ChoiceFilter(
		method="filter_category_modality",
		choices=CategoryModality.choices,
		label="Intervention modality of the patent's categories",
		help_text=(
			"Filter by the intervention modality of the patent's categories; "
			"one of the CategoryModality values."
		),
	)
	applicant_sponsor_id = filters.NumberFilter(
		method="filter_applicant_sponsor_id",
		label="Applicant sponsor ID",
		help_text=(
			"Patents with an applicant linked to this canonical sponsor "
			"(see /sponsors/)."
		),
	)
	applicant_sponsor_slug = filters.CharFilter(
		method="filter_applicant_sponsor_slug",
		label="Applicant sponsor slug",
		help_text=(
			"Patents with an applicant linked to the sponsor with this slug "
			"(see /sponsors/)."
		),
	)
	applicant = filters.CharFilter(
		method="filter_applicant",
		label="Applicant name",
		help_text=(
			"Case-insensitive substring of an applicant's name as published. "
			"Use it for applicants that are not linked to a sponsor "
			"(individuals, small companies); linked ones are better found "
			"with applicant_sponsor_id."
		),
	)
	discovery_date_after, discovery_date_before = _discovery_date_filters("Patent families")
	priority_date_after = filters.DateFilter(
		field_name="earliest_priority_date",
		lookup_expr="gte",
		label="Earliest priority date on or after",
		help_text=(
			"Families whose earliest priority date is on or after this date "
			"(YYYY-MM-DD, inclusive). Invalid dates return 400."
		),
	)
	priority_date_before = filters.DateFilter(
		field_name="earliest_priority_date",
		lookup_expr="lte",
		label="Earliest priority date on or before",
		help_text=(
			"Families whose earliest priority date is on or before this date "
			"(YYYY-MM-DD, inclusive). Invalid dates return 400."
		),
	)
	publication_date_after = filters.DateFilter(
		field_name="earliest_publication_date",
		lookup_expr="gte",
		label="Earliest publication date on or after",
		help_text=(
			"Families whose earliest publication date is on or after this "
			"date (YYYY-MM-DD, inclusive). Invalid dates return 400."
		),
	)
	publication_date_before = filters.DateFilter(
		field_name="earliest_publication_date",
		lookup_expr="lte",
		label="Earliest publication date on or before",
		help_text=(
			"Families whose earliest publication date is on or before this "
			"date (YYYY-MM-DD, inclusive). Invalid dates return 400."
		),
	)
	has_grant = filters.BooleanFilter(
		field_name="has_grant",
		label="Has a grant",
		help_text=(
			"true: families with a granted publication; false: without. "
			"A heuristic on the kind codes, not legal status."
		),
	)
	cpc = filters.BaseInFilter(
		method="filter_cpc",
		label="CPC class prefix(es), comma-separated; matches any",
		help_text=(
			"Prefix match against any of the family's CPC classes, "
			"comma-separated, OR semantics, e.g. ?cpc=A61K31,A61P25/28. "
			"Spaces are ignored; case-insensitive."
		),
	)
	publication_number = filters.BaseInFilter(
		method="filter_publication_number",
		label="Publication number(s), comma-separated; matches any member",
		help_text=(
			"Matches any publication in the family, in any common format: "
			"EP4123456A1, EP 4123456 A1, EP-4123456-A1. Without a kind code "
			"(EP4123456) it matches every kind. Comma-separated, OR semantics."
		),
	)
	family_id = filters.CharFilter(
		field_name="family_id",
		lookup_expr="exact",
		label="DOCDB family ID",
		help_text="Exact match against the DOCDB simple family id.",
	)
	has_trial_link = filters.BooleanFilter(
		method="filter_has_trial_link",
		label="Has a linked clinical trial",
		help_text=(
			"true: families with at least one visible, unsuppressed link to a "
			"trial; false: without. Counts category-basis links and links an "
			"editor added by hand; subject-basis detected links only with "
			"include_subject_links=true."
		),
	)
	include_subject_links = filters.BooleanFilter(
		method="filter_include_subject_links",
		label="Include subject-basis trial links",
		help_text=(
			"Count and show links that rest on a shared subject only. They are "
			"noisy for large sponsors, so by default only links on a shared "
			"category, and links an editor added by hand, are used "
			"(has_trial_link, trial_links, trial_links_count)."
		),
	)

	class Meta:
		model = Patents
		fields = [
			"title",
			"summary",
			"search",
			"subject_id",
			"site_id",
			"category_id",
			"category_slug",
			"category_modality",
			"applicant_sponsor_id",
			"applicant_sponsor_slug",
			"applicant",
			"priority_date_after",
			"priority_date_before",
			"publication_date_after",
			"publication_date_before",
			"discovery_date_after",
			"discovery_date_before",
			"has_grant",
			"cpc",
			"publication_number",
			"family_id",
			"has_trial_link",
			"include_subject_links",
		]

	def filter_title(self, queryset, name, value):
		return queryset.filter(utitle__contains=value.upper())

	def filter_summary(self, queryset, name, value):
		return queryset.filter(usummary__contains=value.upper())

	def filter_search(self, queryset, name, value):
		from api.utils.search import PATENT_SEARCH_LOOKUPS, build_search_q

		q = build_search_q(value, PATENT_SEARCH_LOOKUPS)
		if q is None:
			return queryset
		return queryset.filter(q)

	def filter_site(self, queryset, name, value):
		"""Patents carrying a subject in the given Site's scope, counting only
		settings rows with patents_enabled on -- so naming a site that does not
		show patents returns nothing, not the patents of some other site."""
		from gregory.visibility import site_scope_subject_ids

		subject_ids = site_scope_subject_ids(value, public_only=False, patents=True)
		subquery = Patents.objects.filter(
			pk=models.OuterRef("pk"), subjects__id__in=subject_ids
		)
		return queryset.filter(models.Exists(subquery))

	def filter_category_modality(self, queryset, name, value):
		if not value:
			return queryset
		return queryset.filter(
			Exists(
				Patents.categories.through.objects.filter(
					patents=OuterRef("pk"), teamcategory__modality=value
				)
			)
		)

	def filter_applicant_sponsor_id(self, queryset, name, value):
		return queryset.filter(
			Exists(
				PatentApplicant.objects.filter(patent=OuterRef("pk"), sponsor_id=value)
			)
		)

	def filter_applicant_sponsor_slug(self, queryset, name, value):
		return queryset.filter(
			Exists(
				PatentApplicant.objects.filter(
					patent=OuterRef("pk"), sponsor__slug=value
				)
			)
		)

	def filter_applicant(self, queryset, name, value):
		value = value.strip()
		if not value:
			return queryset
		return queryset.filter(
			Exists(
				PatentApplicant.objects.filter(
					patent=OuterRef("pk"), raw_name__icontains=value
				)
			)
		)

	def filter_cpc(self, queryset, name, value: list[str]):
		"""Prefix match against any element of ``cpc_classes``.

		The patterns travel as a query parameter, never interpolated into the
		SQL. A seq scan over the array column is fine at this table size
		(thousands of families); the GIN index on it answers overlap, not
		prefix, so there is nothing to gain from an index here.
		"""
		prefixes = sorted({"".join(v.split()).upper() for v in (value or []) if v})
		prefixes = [p for p in prefixes if p]
		if not prefixes:
			return queryset
		patterns = [_like_prefix(p) for p in prefixes]
		return queryset.filter(CpcPrefixMatch(F("cpc_classes"), Value(patterns)))

	def filter_publication_number(self, queryset, name, value: list[str]):
		"""Match any member publication of the family, in any common format;
		see ``publication_number_q`` for exactly what a number matches."""
		tokens = [v for v in (value or []) if v and v.strip()]
		if not tokens:
			return queryset
		condition = publication_number_q(tokens)
		if not condition:
			return queryset.none()
		return queryset.filter(
			Exists(PatentPublication.objects.filter(condition, patent=OuterRef("pk")))
		)

	def filter_has_trial_link(self, queryset, name, value):
		if value is None:
			return queryset
		has_link = Exists(
			visible_patent_trial_links_queryset(self.request).filter(
				patent=OuterRef("pk")
			)
		)
		return queryset.filter(has_link) if value else queryset.exclude(has_link)

	def filter_include_subject_links(self, queryset, name, value):
		"""No-op on the rows: read by visible_patent_trial_links_queryset()
		wherever links are counted or shown. Declared so it is validated and
		documented like any other parameter."""
		return queryset


class _IdField(forms.IntegerField):
	"""A database id: a whole number from 1 up to what a 32-bit key can hold.

	Out-of-range values are rejected with a 400 instead of reaching the query.
	"""

	def __init__(self, *args, **kwargs):
		kwargs.setdefault("min_value", 1)
		kwargs.setdefault("max_value", 2147483647)
		super().__init__(*args, **kwargs)


class IdFilter(filters.NumberFilter):
	"""One database id; anything else is a 400, like every other ``*_id`` filter."""

	field_class = _IdField


class IdInFilter(filters.BaseInFilter, IdFilter):
	"""One id or a comma-separated list, matching ANY of them (``__in``).

	``?category_id=6`` is the single-id form every other endpoint takes and means
	exactly what it did there. A list with a value that is not an id
	(``?category_id=6,abc``) is a 400.
	"""


_CATEGORY_ID_HELP = (
	"Filter by category ID (see /categories/). One ID, or a comma-separated list "
	"that matches ANY of them, e.g. ?category_id=6,21. Only live links count: a "
	"link an editor removed never matches."
)
_CATEGORY_SLUG_HELP = (
	"Filter by category slug (see /categories/). Only live links count."
)
_SUBJECT_ID_HELP = (
	"Keep {things} for this subject (see /subjects/): linked to a category that has "
	"it, or approved by EMA for one of its conditions (a subject link). Only live "
	"links count. Given together with category_id or category_slug, only category "
	"links count, and all the filters must hold on the same link: "
	"?subject_id=1&category_id=6 means a live link to category 6, and category 6 "
	"has subject 1."
)
_SITE_ID_HELP = (
	"Filter by Django Site ID: keep {things} linked to a category that has a "
	"subject in that site's scope (see CustomSetting.scope_subjects), or approved "
	"by EMA for one of those subjects. Given together with category_id or "
	"category_slug, only category links count. A site that does not show medicines "
	"(medicines_enabled off) returns nothing. Only live links count."
)
_INCLUDE_GENERICS_HELP = (
	"Generic and biosimilar products (the FDA's biosimilars, such as Tyruko, too), and "
	"duplicate products (further products of the same regulator for the same medicine, "
	"grouped under a lead product: see `grouped_under`), are left out unless this is "
	"true. They are matched and stored like any other product; the default hides them "
	"so a list shows the originators."
)
_REGULATOR_HELP = (
	"ema or fda: only {things} from that regulator. Omit it for both. Any other value "
	"returns 400."
)
_EMA_ONLY_HELP = (
	" EMA-only: using it leaves the FDA's medicines out, because the FDA has no such "
	"column ({column} is null on their rows), so `false` never means \"unknown\"."
)
_TRACKED_HELP = (
	"false: no live link to a category you can see (the medicine shows only because "
	"EMA approved it for one of the site's conditions); true: filed under at least "
	"one category you can see. Exactly `categories` empty or not on each row."
)


class MedicineLinkFilterMixin:
	"""``category_id``, ``category_slug``, ``subject_id``, ``site_id``, ``tracked`` and
	the ``include_generics`` default, shared by ``/medicines/`` and
	``/medicines/events/``.

	When several link filters are given they must all hold on the SAME link:
	``?subject_id=1&category_id=6`` is one live link to category 6, which has subject
	1, not one link to category 6 and another to some category of subject 1. Chaining
	a join per filter would answer the second question, so the filters themselves do
	nothing (``_link_filter``) and ``filter_queryset`` builds ``Exists()`` conditions
	from every value given, plus the caller's own visibility, so a link the caller
	cannot see never satisfies a filter. A product in several matching links is still
	one row.

	``subject_id`` and ``site_id`` have two routes to a medicine: a live category link
	(a category with that subject) or a non-suppressed subject link (EMA approved the
	medicine for one of the subject's conditions). Without ``category_id`` /
	``category_slug`` either route satisfies them; with one of those only category
	links count, since a subject link has no category. Each route is ONE ``Exists()``
	that holds every condition on its own link.

	``tracked`` is separate: it asks whether the medicine has a live link to a category
	the caller can see, whichever route made the medicine visible.

	By default grouped copies (``grouped_under`` set) are hidden along with generics
	and biosimilars; ``include_generics=true`` shows all three.

	``medicine_ref`` is the outer column holding the medicine's id and
	``medicine_prefix`` the path from a filtered row to its medicine.
	"""

	medicine_ref = "pk"
	medicine_prefix = ""

	def _link_filter(self, queryset, name, value):
		"""No-op: applied together in ``filter_queryset``. Declared so the
		parameter is validated and documented like any other."""
		return queryset

	def filter_queryset(self, queryset):
		queryset = super().filter_queryset(queryset)
		queryset = self._apply_link_filters(queryset)
		queryset = self._apply_tracked(queryset)
		if self.form.cleaned_data.get("include_generics") is not True:
			prefix = self.medicine_prefix
			queryset = queryset.filter(
				**{
					f"{prefix}generic": False,
					f"{prefix}biosimilar": False,
					f"{prefix}grouped_under__isnull": True,
				}
			)
		return queryset

	def _apply_tracked(self, queryset):
		tracked = self.form.cleaned_data.get("tracked")
		if tracked is None:
			return queryset
		condition = tracked_condition(self.request, self.medicine_ref)
		return queryset.filter(condition if tracked else ~condition)

	def _apply_link_filters(self, queryset):
		data = self.form.cleaned_data
		category_ids = data.get("category_id")
		category_slug = data.get("category_slug")
		subject_id = data.get("subject_id")
		site_id = data.get("site_id")
		if not (category_ids or category_slug or subject_id or site_id):
			return queryset

		# Each subject condition is its own Exists(): the category may meet them
		# with different subjects. Putting two of them in one filter() would make
		# the join share one subject row, which asks for something stricter.
		subject_conditions = []
		if subject_id:
			subject_conditions.append([int(subject_id)])
		if site_id:
			from gregory.visibility import site_scope_subject_ids

			# Only settings rows with medicines_enabled on count, so naming a site
			# that does not show medicines returns nothing rather than the
			# medicines of some other site.
			subject_conditions.append(
				list(
					site_scope_subject_ids(
						int(site_id), public_only=False, medicines=True
					)
				)
			)
		visible = visible_subject_ids_of(self.request)
		if visible is not None:
			subject_conditions.append(visible)
		if any(not ids for ids in subject_conditions):
			return queryset.none()

		links = MedicineCategoryAssignment.objects.filter(
			medicine=OuterRef(self.medicine_ref), suppressed=False
		)
		if category_ids:
			links = links.filter(teamcategory_id__in=[int(i) for i in category_ids])
		if category_slug:
			links = links.filter(teamcategory__category_slug=category_slug)
		for ids in subject_conditions:
			links = links.filter(category_has_subject(ids))
		if category_ids or category_slug:
			# A subject link has no category, so it cannot satisfy a category filter.
			return queryset.filter(Exists(links))

		# Second route: a medicine EMA approved for one of the subjects. Every
		# condition holds on the same subject link, as on the category route.
		subject_links = MedicineSubjectLink.objects.filter(
			medicine=OuterRef(self.medicine_ref), suppressed=False
		)
		for ids in subject_conditions:
			subject_links = subject_links.filter(subject_id__in=ids)
		return queryset.filter(Exists(links) | Exists(subject_links))


class MedicineFilter(MedicineLinkFilterMixin, filters.FilterSet):
	"""
	Filter class for EMA medicines (see /medicines/).

	Every filter that reaches a medicine's category links uses one ``Exists()``
	(see ``MedicineLinkFilterMixin``), so a product never appears twice and the
	paginator's COUNT(*) needs no DISTINCT.
	"""

	category_id = IdInFilter(
		method="_link_filter", label="Category ID(s)", help_text=_CATEGORY_ID_HELP
	)
	category_slug = filters.CharFilter(
		method="_link_filter", label="Category Slug", help_text=_CATEGORY_SLUG_HELP
	)
	subject_id = IdFilter(
		method="_link_filter",
		label="Subject ID",
		help_text=_SUBJECT_ID_HELP.format(things="medicines"),
	)
	site_id = IdFilter(
		method="_link_filter",
		label="Site ID",
		help_text=_SITE_ID_HELP.format(things="medicines"),
	)
	regulator = filters.ChoiceFilter(
		field_name="regulator",
		choices=Regulator.choices,
		label="Regulator",
		help_text=_REGULATOR_HELP.format(things="medicines"),
	)
	substance = filters.CharFilter(
		method="filter_substance",
		label="Substance",
		help_text=(
			"A substance, as the regulator names it (the INN, or the active substance "
			"when the INN is empty; for the FDA, the ingredient). Matches one element "
			"of the product's `substances` exactly, ignoring case and extra spaces, "
			"e.g. ?substance=ocrelizumab, and also ignores the salt and the US/international "
			"name difference: ?substance=fingolimod and ?substance=fingolimod hydrochloride "
			"both find the EMA and the FDA records of Gilenya, and ?substance=dalfampridine "
			"finds EMA's Fampyra (fampridine) as well as the FDA's Ampyra. A combination product matches on any of its "
			"substances (the parts of its `substance_key`)."
		),
	)
	substance_key = filters.CharFilter(
		method="filter_substance_key",
		label="Substance key",
		help_text=(
			"The drug's `substance_key`, exactly (ignoring case): the substances without "
			"their salt, sorted and joined with '+', e.g. ?substance_key=fingolimod or "
			"?substance_key=amlodipine%2Bvalsartan (encode the + as %2B). Every record of "
			"one drug has the same key at either regulator, so this lists the EMA and the "
			"FDA records of a drug together."
		),
	)
	name = filters.CharFilter(
		field_name="name",
		lookup_expr="icontains",
		label="Name",
		help_text=(
			"Part of the product's name as the regulator publishes it (the brand "
			"name), case-insensitive, e.g. ?name=ocrevus. A substring of the whole "
			"name, which can include a former name: ?name=corbilta finds \"Corbilta "
			"(previously Levodopa/Carbidopa/Entacapone Sandoz)\". An FDA application "
			"sold under several brands has them all in `name`, joined with ' / '. Use "
			"`substance` for the active substance."
		),
	)
	status = filters.CharFilter(
		field_name="status",
		lookup_expr="iexact",
		label="Status",
		help_text=(
			"The regulator's status wording, case-insensitive. EMA: Authorised, "
			"Withdrawn, Refused, Opinion. FDA: Approved, Tentatively approved, "
			"Discontinued, Revoked. The regulator's own words are stored, so new "
			"values can appear."
		),
	)
	opinion_status = filters.CharFilter(
		method="filter_opinion_status",
		label="Opinion status",
		help_text=(
			"Positive or Negative. EMA fills it only while a medicine is at the "
			"opinion stage and clears it once the Commission decides, so most "
			"products have none."
		)
		+ _EMA_ONLY_HELP.format(column="`opinion_status`"),
	)
	advanced_therapy = filters.BooleanFilter(
		method="filter_ema_flag",
		label="Advanced therapy",
		help_text="true: gene, cell and tissue-engineered products; false: the rest."
		+ _EMA_ONLY_HELP.format(column="`advanced_therapy`"),
	)
	orphan_medicine = filters.BooleanFilter(
		method="filter_ema_flag",
		label="Orphan medicine",
		help_text="true: designated orphan medicines; false: the rest."
		+ _EMA_ONLY_HELP.format(column="`orphan_medicine`"),
	)
	is_combination = filters.BooleanFilter(
		label="Combination product",
		help_text="true: products with more than one substance; false: single-substance products.",
	)
	authorised_after = filters.DateFilter(
		field_name="authorisation_date",
		lookup_expr="gte",
		label="Authorised on or after",
		help_text=(
			"Products first authorised on or after this date (YYYY-MM-DD, "
			"inclusive). This is the first approval (the FDA's original approval), "
			"not the latest EC decision. Invalid dates return 400."
		),
	)
	authorised_before = filters.DateFilter(
		field_name="authorisation_date",
		lookup_expr="lte",
		label="Authorised on or before",
		help_text=(
			"Products first authorised on or before this date (YYYY-MM-DD, "
			"inclusive). Invalid dates return 400."
		),
	)
	tracked = filters.BooleanFilter(
		method="_link_filter",
		label="Tracked",
		help_text=_TRACKED_HELP,
	)
	include_generics = filters.BooleanFilter(
		method="_link_filter",
		label="Include generics, biosimilars and duplicates",
		help_text=_INCLUDE_GENERICS_HELP,
	)

	class Meta:
		model = Medicine
		fields = [
			"category_id",
			"category_slug",
			"subject_id",
			"site_id",
			"regulator",
			"substance",
			"substance_key",
			"name",
			"status",
			"opinion_status",
			"advanced_therapy",
			"orphan_medicine",
			"is_combination",
			"authorised_after",
			"authorised_before",
			"tracked",
			"include_generics",
		]

	def filter_opinion_status(self, queryset, name, value):
		return queryset.filter(regulator=Regulator.EMA, opinion_status__iexact=value)

	def filter_ema_flag(self, queryset, name, value):
		"""A designation flag only EMA gives: FDA rows hold the default ``false``, which
		would otherwise answer ``orphan_medicine=false`` with medicines nobody assessed."""
		return queryset.filter(**{"regulator": Regulator.EMA, name: value})

	def filter_substance(self, queryset, name, value):
		"""Today's exact match on ``substances``, or the salt-less name as one part of
		``substance_key``. The second route is what makes ``fingolimod`` find the FDA's
		``fingolimod hydrochloride`` and the other way round; the first stays so that a
		name the key rules change (a delivery enzyme) still matches itself."""
		from gregory.utils.ema import split_substances
		from gregory.utils.substance_key import canonical_substance

		substances = split_substances(value, "")
		if not substances:
			return queryset
		condition = Q(substances__overlap=substances)
		for part in {canonical_substance(s) for s in substances}:
			# One '+'-separated part of the key. re.escape output (backslash before +, -,
			# a space or a bracket) is valid in PostgreSQL's regex syntax: a backslash
			# before a non-letter stands for that character.
			condition |= Q(substance_key__iregex=rf"(^|\+){re.escape(part)}(\+|$)")
		return queryset.filter(condition)

	def filter_substance_key(self, queryset, name, value):
		value = " ".join((value or "").lower().split())
		if not value:
			return queryset
		return queryset.filter(substance_key=value)


class MedicineEventFilter(MedicineLinkFilterMixin, filters.FilterSet):
	"""
	Filter class for medicine events (see /medicines/events/).

	The link filters and ``include_generics`` act on the event's medicine and
	follow the same rules as on ``MedicineFilter``.
	"""

	medicine_ref = "medicine_id"
	medicine_prefix = "medicine__"

	category_id = IdInFilter(
		method="_link_filter", label="Category ID(s)", help_text=_CATEGORY_ID_HELP
	)
	category_slug = filters.CharFilter(
		method="_link_filter", label="Category Slug", help_text=_CATEGORY_SLUG_HELP
	)
	subject_id = IdFilter(
		method="_link_filter",
		label="Subject ID",
		help_text=_SUBJECT_ID_HELP.format(things="events of medicines"),
	)
	site_id = IdFilter(
		method="_link_filter",
		label="Site ID",
		help_text=_SITE_ID_HELP.format(things="events of medicines"),
	)
	regulator = filters.ChoiceFilter(
		field_name="medicine__regulator",
		choices=Regulator.choices,
		label="Regulator",
		help_text=_REGULATOR_HELP.format(things="events of medicines"),
	)
	kind = ChoiceInFilter(
		field_name="kind",
		choices=MedicineEvent.Kind.choices,
		label="Kind",
		help_text=(
			"One kind, or a comma-separated list that matches ANY of them, e.g. "
			"?kind=opinion_positive,authorised. EMA's kinds and the FDA's "
			"(fda_approved, fda_tentative_approval, fda_efficacy_supplement, "
			"fda_discontinued, fda_revoked) share the list; the shared `status_changed` "
			"kind belongs to both. Unknown values return 400."
		),
	)
	basis = filters.ChoiceFilter(
		field_name="basis",
		choices=MedicineEvent.Basis.choices,
		label="Basis",
		help_text=(
			"observed: Gregory saw the change between two syncs; reconstructed: "
			"read off the regulator's dates (EMA's date fields, the FDA's submission "
			"dates) the first time the product was seen."
		),
	)
	event_date_after = filters.DateFilter(
		field_name="event_date",
		lookup_expr="gte",
		label="Event on or after",
		help_text="Events dated on or after this date (YYYY-MM-DD, inclusive). Invalid dates return 400.",
	)
	event_date_before = filters.DateFilter(
		field_name="event_date",
		lookup_expr="lte",
		label="Event on or before",
		help_text="Events dated on or before this date (YYYY-MM-DD, inclusive). Invalid dates return 400.",
	)
	substance_key = filters.CharFilter(
		method="filter_substance_key",
		label="Substance key",
		help_text=(
			"Events of the medicines with this `substance_key`, exactly (ignoring case): "
			"the substances without their salt, sorted and joined with '+', e.g. "
			"?substance_key=fingolimod. Every record of one drug has the same key at "
			"either regulator, so this lists the events of its EMA and FDA records together."
		),
	)
	tracked = filters.BooleanFilter(
		method="_link_filter",
		label="Tracked",
		help_text=_TRACKED_HELP,
	)
	include_generics = filters.BooleanFilter(
		method="_link_filter",
		label="Include generics, biosimilars and duplicates",
		help_text=_INCLUDE_GENERICS_HELP,
	)

	class Meta:
		model = MedicineEvent
		fields = [
			"category_id",
			"category_slug",
			"subject_id",
			"site_id",
			"regulator",
			"kind",
			"basis",
			"event_date_after",
			"event_date_before",
			"substance_key",
			"tracked",
			"include_generics",
		]

	def filter_substance_key(self, queryset, name, value):
		value = " ".join((value or "").lower().split())
		if not value:
			return queryset
		return queryset.filter(medicine__substance_key=value)


LAB_COUNT_ORDERINGS = ("articles", "relevant_articles", "recent_articles")
LAB_ORDERING_FIELDS = ("name", *LAB_COUNT_ORDERINGS, "member_count")
LAB_ORDERING_CHOICES = [(f, f) for f in LAB_ORDERING_FIELDS] + [(f"-{f}", f"-{f}") for f in LAB_ORDERING_FIELDS]

# ordering name -> the topic annotation the count orderings sort by
_LAB_TOPIC_ORDER = {
	"articles": "topic_articles",
	"relevant_articles": "topic_relevant_articles",
	"recent_articles": "topic_recent_articles",
}


class LabFilter(filters.FilterSet):
	"""Filters and ordering for ``/labs/``.

	The viewset has already restricted the queryset to labs the caller can see and
	annotated ``display_name``. A topic filter keeps the labs with a *visible* link to
	that topic and exposes the link's counts (``topic_*``) for ``min_recent_articles``
	and the count orderings. With both topic filters the category's counts win."""

	subject_id = _IntegerFilter(
		method="filter_subject_id",
		label="Subject ID",
		help_text="Labs with a visible link to this subject. An unknown subject, or one the "
		"caller cannot see, gives an empty list. With category_id, labs linked to both.",
	)
	category_id = _IntegerFilter(
		method="filter_category_id",
		label="Category ID",
		help_text="Labs with a visible link to this category. A category is visible only when "
		"the caller can see all of its subjects. With subject_id, labs linked to both.",
	)
	search = filters.CharFilter(
		method="filter_search",
		label="Search",
		help_text="Case-insensitive substring match against the lab's name, its head's name "
		"or its institution's name.",
	)
	country = filters.CharFilter(
		method="filter_country",
		label="Country",
		help_text="Institution country code (ISO 3166-1 alpha-2), exact, case-insensitive.",
	)
	author_id = _IntegerFilter(
		method="filter_author_id",
		label="Author ID",
		help_text="The lab this author heads or is a member of. A lab the author only "
		"collaborates with does not count.",
	)
	min_recent_articles = _IntegerFilter(
		method="filter_noop",
		min_value=0,
		label="Minimum recent articles",
		help_text="Keeps labs whose link to the chosen topic has at least this many recent "
		"articles. Requires subject_id or category_id (400 otherwise). With both, it applies "
		"to the category.",
	)
	ordering = filters.ChoiceFilter(
		method="filter_noop",
		choices=LAB_ORDERING_CHOICES,
		label="Ordering",
		help_text="Sort field, prefix with `-` for descending. Default: name. articles, "
		"relevant_articles and recent_articles sort by the chosen topic link's counts and "
		"need subject_id or category_id (400 otherwise); with both they use the category's. "
		"Ties fall back to the lab ID.",
	)

	class Meta:
		model = Lab
		fields = []

	def _link_alias(self, queryset, alias, relation, ref, value, visible):
		condition = Q(**{f"{relation}__{ref}": value, f"{relation}__is_hidden": False})
		queryset = queryset.annotate(**{alias: FilteredRelation(relation, condition=condition)})
		if not visible:
			return queryset.none()
		return queryset.filter(**{f"{alias}__isnull": False})

	def filter_subject_id(self, queryset, name, value):
		scope = request_scope(self.request)
		visible = scope is None or value in scope
		return self._link_alias(queryset, "subject_link", "subject_links", "subject_id", value, visible)

	def filter_category_id(self, queryset, name, value):
		visible = TeamCategory.objects.filter(pk=value).filter(
			category_subjects_visible_q(request_scope(self.request))
		).exists()
		return self._link_alias(queryset, "category_link", "category_links", "category_id", value, visible)

	def filter_search(self, queryset, name, value):
		value = (value or "").strip()
		if not value:
			return queryset
		# head_name falls back to given plus family name, like the display name does.
		return queryset.alias(head_name=head_name_expr()).filter(
			Q(display_name__icontains=value)
			| Q(head_name__icontains=value)
			| Q(institution__name__icontains=value)
		)

	def filter_country(self, queryset, name, value):
		return queryset.filter(institution__country_code__iexact=value.strip()) if value else queryset

	def filter_author_id(self, queryset, name, value):
		return queryset.filter(
			Exists(
				LabMembership.objects.filter(
					lab_id=OuterRef("pk"),
					author_id=value,
					role__in=[LabMembership.Role.HEAD, LabMembership.Role.MEMBER],
				)
			)
		)

	def filter_noop(self, queryset, name, value):
		# min_recent_articles and ordering need the topic annotations, so
		# filter_queryset applies them once the other filters have run.
		return queryset

	def filter_queryset(self, queryset):
		data = self.form.cleaned_data
		subject_id = data.get("subject_id")
		category_id = data.get("category_id")
		min_recent = data.get("min_recent_articles")
		ordering = data.get("ordering") or "name"
		field = ordering.lstrip("-")
		has_topic = subject_id is not None or category_id is not None
		if not has_topic:
			if min_recent is not None:
				raise ValidationError(
					{"min_recent_articles": "Requires subject_id or category_id."}
				)
			if field in LAB_COUNT_ORDERINGS:
				raise ValidationError(
					{"ordering": f"Ordering by {field} requires subject_id or category_id."}
				)

		queryset = super().filter_queryset(queryset)

		if has_topic:
			link = "category_link" if category_id is not None else "subject_link"
			queryset = queryset.annotate(
				topic_articles=F(f"{link}__article_count"),
				topic_relevant_articles=F(f"{link}__relevant_count"),
				topic_recent_articles=F(f"{link}__recent_article_count"),
			)
			if min_recent is not None:
				queryset = queryset.filter(topic_recent_articles__gte=min_recent)

		descending = ordering.startswith("-")
		if field == "name":
			key = Lower("display_name")
		elif field == "member_count":
			key = F("member_count")
		else:
			key = F(_LAB_TOPIC_ORDER[field])
		key = key.desc() if descending else key.asc()
		return queryset.order_by(key, "pk")
