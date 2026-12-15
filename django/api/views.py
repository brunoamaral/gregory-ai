from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError
from django.db.models import F
from rest_framework.filters import OrderingFilter as _BaseOrderingFilter


class NullsLastOrderingFilter(_BaseOrderingFilter):
	"""OrderingFilter that forces NULLS LAST for fields listed in nulls_last_fields."""

	nulls_last_fields = frozenset({"ml_score"})

	def filter_queryset(self, request, queryset, view):
		ordering = self.get_ordering(request, queryset, view)
		if not ordering:
			return queryset
		processed = []
		for term in ordering:
			field = term.lstrip("-")
			if field in self.nulls_last_fields:
				expr = (
					F(field).desc(nulls_last=True)
					if term.startswith("-")
					else F(field).asc(nulls_last=True)
				)
				processed.append(expr)
			else:
				processed.append(term)
		return queryset.order_by(*processed)


class RecordDateOrderingFilter(NullsLastOrderingFilter):
	"""Ordering for ``/sources/``, ``/subjects/`` and ``/categories/``: a row with
	no recorded ``created_at`` / ``updated_at`` sorts last in both directions,
	and ``pk`` is appended as a tiebreaker. Backfilled rows can share a date, so
	without it a page boundary can repeat or skip a row between requests."""

	nulls_last_fields = frozenset({"created_at", "updated_at"})

	def filter_queryset(self, request, queryset, view):
		terms = self.get_ordering(request, queryset, view) or []
		ordered = super().filter_queryset(request, queryset, view)
		if any(term.lstrip("-") in self.nulls_last_fields for term in terms):
			return ordered.order_by(*ordered.query.order_by, "pk")
		return ordered


from api.serializers import (
	ArticleSerializer,
	PatentListSerializer,
	PatentDetailSerializer,
	MedicineSerializer,
	MedicineDetailSerializer,
	MedicineDrugSerializer,
	MedicineEventSerializer,
	TrialSerializer,
	TrialDetailSerializer,
	SourceSerializer,
	AuthorSerializer,
	CoauthorSerializer,
	CategorySerializer,
	CategoryTopAuthorSerializer,
	TeamSerializer,
	SubjectsSerializer,
	SponsorSerializer,
	PublicSiteSerializer,
	McpTenantSerializer,
)
from api.serializers.labs import LabSerializer
from api.labs import (
	with_author_lab,
	lab_display_name_expr,
	request_scope,
	visible_category_links,
	visible_labs_q,
	visible_subject_links,
)
from api.pagination import (
	CappedPageNumberPagination,
	FlexiblePagination,
	MedicinePagination,
	PatentPagination,
	TrialSitePagination,
	request_bypasses_pagination,
)
from api.direct_streaming import (
	DirectStreamingCSVRenderer,
	csv_header_fields,
	stream_csv,
)
from datetime import datetime, timedelta
from django.db.models import (
	Case,
	Count,
	Exists,
	ForeignKey,
	CharField,
	Func,
	Max,
	Q,
	Prefetch,
	OuterRef,
	Subquery,
	Value,
	When,
	IntegerField,
)
from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models.functions import Coalesce, ExtractYear, Lower, NullIf
from gregory.classes import SciencePaper, ClinicalTrial
from gregory.utils.substance_key import normal_case_if_caps, substance_key
from gregory.utils.trial_field_normalizers import (
	SponsorType,
	TrialPhase,
	TrialRecruitmentStatus,
	TrialRegion,
	TrialSexEligibility,
	TrialStudyType,
)
from gregory.models import (
	Lab,
	LabMembership,
	Articles,
	ArticleMeshHeading,
	ArticleCategoryAssignment,
	ArticleSiteContent,
	ArticleSubjectRelevance,
	ArticleTrialReference,
	Trials,
	TrialCategoryAssignment,
	TrialOrgContent,
	TrialSite,
	Sources,
	Authors,
	Team,
	Subject,
	TeamCategory,
	CategoryModality,
	MLPredictions,
	Sponsor,
	Patents,
	PatentApplicant,
	PatentCategoryAssignment,
	PatentPublication,
	Medicine,
	MedicineCategoryAssignment,
	MedicineEvent,
	Regulator,
)
from rest_framework import mixins, permissions, viewsets, generics, filters, status
from rest_framework.decorators import api_view, action
from rest_framework.exceptions import ValidationError
from rest_framework.throttling import ScopedRateThrottle
from django_filters import rest_framework as django_filters
from api.filters import (
	ArticleFilter,
	TrialFilter,
	AuthorFilter,
	SourceFilter,
	CategoryFilter,
	SubjectFilter,
	SponsorFilter,
	PatentFilter,
	MedicineFilter,
	MedicineEventFilter,
	LabFilter,
)
from rest_framework.response import Response
from rest_framework.renderers import BrowsableAPIRenderer, JSONRenderer
from django.http import Http404, HttpResponsePermanentRedirect, StreamingHttpResponse
from urllib.parse import quote
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView
from drf_spectacular.utils import (
	extend_schema,
	extend_schema_view,
	OpenApiParameter,
	OpenApiTypes,
)
from api.schema_serializers import (
	ArticlesStatsSerializer,
	ErrorResponseSerializer,
	GlobalStatsSerializer,
	PatentsStatsSerializer,
	TrialSiteRowSerializer,
	TrialsStatsSerializer,
	filterset_request_schema,
)
import hashlib
import json
import logging
import traceback
from django.utils.dateparse import parse_date
from django.utils.timezone import now as tz_now

from api.editorial import (
	article_site_contents,
	claims_requested,
	editorial_org_ids,
	editorial_requested,
	editorial_site_ids,
	patent_site_contents,
)
from api.utils.utils import (
	checkValidAccess,
	getAPIKey,
	getIPAddress,
	find_trial_by_identifier,
)
from gregory.utils.registry_utils import merge_links
from gregory.site_resolution import public_sites
from gregory.visibility import patent_scope_cache_part, site_id_for_api_scheme
from api.patent_links import flag_requested, visible_patent_trial_links_queryset
from api.medicine_scope import (
	category_has_subject,
	scope_to_visible,
	visible_links_queryset,
	visible_subject_links_queryset,
)
from api.models import APIAccessSchemeLog
from api.category_counts import _visible_content_q
from api.utils.exceptions import (
	APIAccessDeniedError,
	APIInvalidAPIKeyError,
	APIInvalidIPAddressError,
	APINoAPIKeyError,
	ArticleExistsError,
	ArticleNotFoundError,
	ArticleNotSavedError,
	CrossOrgPayloadError,
	DuplicateArticleError,
	DuplicateTrialError,
	FieldNotFoundError,
	SourceNotFoundError,
	TrialNotFoundError,
)
from api.utils.responses import (
	ACCESS_DENIED,
	ARTICLE_NOT_FOUND,
	ARTICLE_NOT_SAVED,
	ARTICLE_EXISTS,
	CROSS_ORG_PAYLOAD,
	DUPLICATE_ARTICLE,
	DUPLICATE_TRIAL,
	FIELD_NOT_FOUND,
	INVALID_API_KEY,
	INVALID_IP_ADDRESS,
	INVALID_JSON,
	NO_API_KEY,
	SOURCE_NOT_FOUND,
	TRIAL_NOT_FOUND,
	UNEXPECTED,
	returnData,
	returnError,
)


class CSVStreamingMixin:
	"""
	Viewset mixin that streams CSV list responses in bounded batches.

	Intercepts list() for ?format=csv before DRF serializes the full
	queryset: rows are serialized chunk_size at a time inside a generator
	(prefetch_related batches per chunk via .iterator()), so memory stays
	flat regardless of corpus size and the first byte leaves immediately.
	"""

	csv_stream_chunk_size = 2000

	def list(self, request, *args, **kwargs):
		if request.query_params.get("format", "").lower() != "csv":
			return super().list(request, *args, **kwargs)

		queryset = self.filter_queryset(self.get_queryset())
		page = self.paginate_queryset(queryset)
		source = page if page is not None else queryset

		header_serializer = self.get_serializer()
		header_fields = csv_header_fields(header_serializer, request)

		def serialize_batch(batch):
			return self.get_serializer(batch, many=True).data

		filename = DirectStreamingCSVRenderer().get_filename({"request": request})
		response = StreamingHttpResponse(
			stream_csv(source, serialize_batch, header_fields, self.csv_stream_chunk_size),
			content_type="text/csv; charset=utf-8",
		)
		response["Content-Disposition"] = f'attachment; filename="{filename}"'
		# Without this nginx buffers the whole stream and the TTFB win
		# evaporates in production.
		response["X-Accel-Buffering"] = "no"
		return response

	def finalize_response(self, request, response, *args, **kwargs):
		response = super().finalize_response(request, response, *args, **kwargs)
		if getattr(response, "streaming", False):
			return response
		# Fallback wrap for non-list CSV responses (e.g. detail routes),
		# which are single-object and small.
		if request.query_params.get("format", "").lower() == "csv":
			response.render()
			csv_bytes = (
				response.content
				if isinstance(response.content, bytes)
				else response.content.encode("utf-8")
			)
			filename = DirectStreamingCSVRenderer().get_filename({"request": request})
			streaming_response = StreamingHttpResponse(
				streaming_content=iter([csv_bytes]),
				content_type="text/csv; charset=utf-8",
			)
			streaming_response["Content-Disposition"] = (
				f'attachment; filename="{filename}"'
			)
			return streaming_response
		return response


class BulkExportThrottleMixin:
	"""
	Applies a scoped throttle only when the request bypasses pagination
	(``all_results=true``); normal paginated list requests are unaffected.
	"""

	throttle_scope = "bulk_export"

	def get_throttles(self):
		if request_bypasses_pagination(self.request):
			return [ScopedRateThrottle()]
		return super().get_throttles()


class BodyParamsAsQueryParamsMixin:
	"""Make POST-body params visible to DRF's filter backends.

	DjangoFilterBackend and OrderingFilter read request.query_params only, so on
	a POST every filterset param used to be dropped silently and the response
	came back unfiltered — a wrong 200, not an error. Merging the body into
	query_params gives GET and POST a single code path.

	An explicit query-string value wins over the same key in the body, so the
	documented `POST /search/?filters...` workaround keeps working unchanged.
	This precedence applies to filter/ordering keys only — NOT to pagination
	(`page`/`page_size` are read straight from the body by FlexiblePagination
	when present, ignoring the query string, so those are body-wins on POST).

	`identity_params` (set per view below) names required-parameter keys —
	team_id/subject_id, plus full_name on AuthorSearchView — that the view
	reads directly from request.data on POST for validation. Those same names
	are also ArticleFilter/TrialFilter/AuthorFilter fields, so without this
	carve-out a mismatched query-string value would leak into the filterset
	(via the normal query-string-wins merge) while validation used the body's
	value, silently intersecting the two and emptying the response. Body wins
	unconditionally for these keys instead, so the filterset always agrees with
	what the view validated.

	List-valued body params (`{"subjects": [1, 3]}`, or repeated keys in a
	form-encoded body) are joined into a single comma-separated string rather
	than set as a repeated query key. This codebase's list filters are all
	``BaseInFilter``/``ChoiceInFilter`` subclasses, whose form field reads a
	single CSV-formatted value — confirmed empirically that a repeated query
	key (`?subjects=1&subjects=3`) silently collapses to just the last value,
	while `?subjects=1,3` parses correctly. Comma-joining is what actually
	reaches the filterset intact.
	"""

	identity_params = frozenset()

	def initial(self, request, *args, **kwargs):
		super().initial(request, *args, **kwargs)
		if request.method != "POST":
			return
		data = request.data
		if not hasattr(data, "items"):  # not a JSON object / form payload
			return
		merged = request.query_params.copy()  # a mutable QueryDict
		items = data.lists() if hasattr(data, "lists") else data.items()
		for key, value in items:
			if key in merged and key not in self.identity_params:
				continue  # query string wins, except for identity_params
			if isinstance(value, (list, tuple)):
				merged[key] = ",".join(str(v) for v in value if v is not None)
			elif value is not None:
				merged[key] = str(value)
		merged._mutable = False
		request._request.GET = merged


def _mesh_headings_queryset():
	"""MeSH headings for the article serializer's ``mesh`` field, with both terms
	joined so a page costs one query."""
	return ArticleMeshHeading.objects.select_related("descriptor", "qualifier").order_by("id")


def _latest_ml_predictions_queryset():
	"""``MLPredictions`` queryset restricted to the latest row per
	(article, subject, algorithm), for use as a serializer prefetch.

	Since PR #748, "current" ML relevance is latest-per-(subject, algorithm)
	only — a retired model_version's stale score must not keep showing up
	in the API forever. Same tie-inclusive Max(created_date) correlated
	subquery as ``Articles.is_ml_relevant_for_subject``, generalised to
	correlate on article_id too (that method fixes article/subject and
	correlates only on algorithm). Index-backed by ``mlpred_art_subj_date_idx``.
	Full prediction history is never deleted; it stays reachable via the
	admin/DB for anyone who needs it.
	"""
	latest_date_per_group = (
		MLPredictions.objects.filter(
			article_id=OuterRef("article_id"),
			subject_id=OuterRef("subject_id"),
			algorithm=OuterRef("algorithm"),
		)
		.values("algorithm")
		.annotate(latest=Max("created_date"))
		.values("latest")[:1]
	)
	return MLPredictions.objects.filter(
		created_date=Subquery(latest_date_per_group)
	).select_related("subject")


class SubjectVisibilityMixin:
	"""
	Viewset mixin that scopes the queryset to subjects the caller can see.

	Uses ``request.visible_subject_ids`` (set by ``VisibleOrgMiddleware``).
	Falls back to the full queryset when the attribute is absent so tests and
	management commands that bypass middleware are not broken.

	Replaces ``OrgVisibilityMixin`` (site-scoped API visibility, Phase 4).
	The old mixin parameterised the ORM path from the model to an
	Organisation PK; this one parameterises the path to a Subject PK. The
	shapes it has to serve are:

	  - Articles, Trials:  ``subjects``          (M2M on the model itself)
	  - Subject:           ``id``                (the subject *is* the row)
	  - Sources:           ``subject_id``        (FK)
	  - TeamCategory:      ``subjects``          (M2M)

	Note what is NOT here: ``/teams/`` is not content and carries no
	subject, so it does not use this mixin. Teams are gated by the explicit
	``Team.api_listed`` flag -- see TeamsViewSet. Conflating "which rows of
	data may I read" with "whose name may I see listed" is the mistake this
	separation avoids.
	"""

	#: Name of the request attribute holding the visible subject ids. Patents
	#: read ``visible_patent_subject_ids`` instead: same rules, but only sites
	#: that show patents count.
	_visible_ids_attr = "visible_subject_ids"
	#: ORM path from the model to a Subject PK.
	_subject_filter_path = "subjects"
	# Set to False where the path reaches subjects through a single-valued
	# field (an FK, or the PK itself), so a plain filter() cannot duplicate
	# rows and the Exists() subquery would be pure overhead. True means the
	# path crosses a multi-valued (M2M) relation, where a join + distinct()
	# would otherwise make the paginator's COUNT(*) DISTINCT every column.
	_subject_filter_distinct = True

	def get_queryset(self):
		qs = super().get_queryset()
		if not hasattr(self.request, self._visible_ids_attr):
			return qs
		subject_ids = getattr(self.request, self._visible_ids_attr)
		if self._subject_filter_distinct:
			# Correlated Exists() over the subjects M2M through table.
			#
			# Kept from the OrgVisibilityMixin rewrite this replaces
			# (HOUSE-LOAD-SPIKE-P2-QUERY-COST.md item 2): filtering the outer
			# model back through its own M2M joins the table to itself just
			# to test the row it started from, and DISTINCT-ing that in the
			# paginator's COUNT(*) was measured at 946ms/request. Traversing
			# the through table directly is 15ms.
			#
			# Simpler than the org version was, and one query cheaper: that
			# one had to resolve organisation ids to team ids in Python
			# first, because the through table holds team ids and the filter
			# was on Team.organization_id. Subject ids ARE what the through
			# table holds, so there is nothing to resolve.
			return qs.filter(Exists(self._subject_visible_subquery(qs.model, subject_ids)))
		return qs.filter(**{f"{self._subject_filter_path}__in": subject_ids})

	def _subject_visible_subquery(self, model, subject_ids):
		through = getattr(model, self._subject_filter_path).through
		fk_fields = [f for f in through._meta.get_fields() if isinstance(f, ForeignKey)]
		source_field = next(f for f in fk_fields if f.related_model is model)
		subject_field = next(f for f in fk_fields if f.related_model is Subject)
		return through.objects.filter(
			**{
				source_field.attname: OuterRef("pk"),
				f"{subject_field.attname}__in": subject_ids,
			}
		)


def visible_trial_references_queryset(visible_subject_ids):
	"""``ArticleTrialReference`` rows whose TRIAL carries a visible subject.

	Used to prefetch ``Articles.trial_references`` so
	``ArticleSerializer.get_clinical_trials()`` cannot disclose a hidden
	trial's id/title/summary/link through an otherwise-visible article (PR
	#863 review finding 2) -- the row selecting the article says nothing
	about whether the article's cross-referenced trials are in scope too.

	Filtered here, in the prefetch queryset, rather than in
	``get_clinical_trials()`` itself: a per-row Python filter would need
	``ref.trial.subjects.all()``, which is not covered by this prefetch's
	``select_related("trial")`` and would reintroduce an N+1 (one query per
	referenced trial per article) -- see the query-budget tests this would
	trip. An Exists() subquery, not a join + distinct(): the through table
	already has one row per (article, trial, identifier_type), and a plain
	``trial__subjects__in=`` join would fan that out once per matching
	subject.

	``None`` means "no middleware / no scoping" -- same fallback contract as
	``SubjectVisibilityMixin``.
	"""
	# suppressed: an editor unlinked an auto-detected link. Hidden everywhere.
	qs = ArticleTrialReference.objects.select_related("trial").filter(suppressed=False)
	if visible_subject_ids is not None:
		qs = qs.filter(
			Exists(
				Trials.objects.filter(
					pk=OuterRef("trial_id"), subjects__id__in=visible_subject_ids
				)
			)
		)
	return qs


def visible_article_references_queryset(visible_subject_ids):
	"""The reverse of ``visible_trial_references_queryset``: prefetches
	``Trials.article_references`` filtered to referenced ARTICLES that carry
	a visible subject, for ``TrialSerializer.get_articles()``."""
	qs = ArticleTrialReference.objects.select_related("article").filter(
		suppressed=False
	)
	if visible_subject_ids is not None:
		qs = qs.filter(
			Exists(
				Articles.objects.filter(
					pk=OuterRef("article_id"), subjects__id__in=visible_subject_ids
				)
			)
		)
	return qs


class CachedStatsActionMixin:
	"""
	Shared machinery for filter-scoped, cached ``GET /<resource>/stats/`` actions.

	Subclasses set ``stats_cache_prefix`` (a per-endpoint string such as
	``"trials_stats"``) and implement ``build_stats_payload(filtered_qs)``
	returning a JSON-serialisable dict. The action itself then only calls
	``self._stats_response(request)``, which:

	  1. builds a tenant-safe cache key and returns the cached payload when
	     present;
	  2. otherwise runs ``self.filter_queryset(self.get_queryset())`` — so
	     every filterset parameter AND OrgVisibilityMixin's tenant scoping
	     apply to the stats exactly as they do to the list — builds the
	     payload, and caches it for ``settings.STATS_CACHE_TTL`` seconds in
	     the shared database cache.

	SECURITY: the cache key incorporates (a) the caller's sorted visible
	org ids, (b) the sorted normalised query string, and (c) the per-endpoint
	prefix, hashed with sha256 to bound key length for the DB cache. All
	three are load-bearing — dropping the org ids or the query string would
	serve one tenant's cached numbers to another caller.
	"""

	#: Per-endpoint cache-key prefix; must be unique across stats actions.
	stats_cache_prefix = None

	#: Query params that never change a stats payload — excluded from the
	#: cache key so paginated list navigation can't fragment the cache.
	_stats_key_ignored_params = frozenset({"page", "page_size", "all_results"})

	def _stats_cache_key(self, request):
		visible_subject_ids = getattr(request, "visible_subject_ids", None)
		subjects = (
			None if visible_subject_ids is None else sorted(visible_subject_ids)
		)
		# JSON of sorted (key, value) pairs is an unambiguous encoding: naive
		# "k=v&k=v" concatenation lets a param value containing '&' or '=' (easy
		# via ?search=) collide two different filter sets into one cache key.
		params = sorted(
			(key, value)
			for key in request.query_params.keys()
			if key not in self._stats_key_ignored_params
			for value in request.query_params.getlist(key)
		)
		key_parts = {"subjects": subjects, "params": params}
		patent_scope = patent_scope_cache_part(
			request, always=getattr(self, "patent_scoped", False)
		)
		if patent_scope is not None:
			# Two callers with the same subjects can differ in which of their
			# sites show patents, so the patent scope is a key part of its own.
			key_parts["patent_subjects"] = patent_scope
		if "has_takeaways" in request.query_params:
			# has_takeaways filters on the caller's editorial site(s) (articles)
			# or organisation(s) (trials), which two callers with the same
			# subject scope can differ on.
			key_parts["editorial_orgs"] = editorial_org_ids(request)
			key_parts["editorial_sites"] = editorial_site_ids(request)
		digest = hashlib.sha256(json.dumps(key_parts).encode()).hexdigest()
		return f"{self.stats_cache_prefix}:{digest}"

	def _stats_response(self, request):
		cache_key = self._stats_cache_key(request)
		cached = cache.get(cache_key)
		if cached is not None:
			return Response(cached)

		filtered_qs = self.filter_queryset(self.get_queryset())
		payload = self.build_stats_payload(filtered_qs)
		cache.set(cache_key, payload, settings.STATS_CACHE_TTL)
		return Response(payload)

	def _by_subject_counts(self, filtered_qs):
		"""``[{"subject_id", "subject_name", "count"}]`` over *filtered_qs*.

		Aggregates off the ``<model>.subjects`` M2M through-table (plain FK
		joins — immune to the row-duplication ambiguity of stacking filters
		on a multi-valued relation) with a distinct count per parent row.

		SECURITY: an article/trial visible to the caller can be tagged with
		a subject OUTSIDE the caller's scope -- that is the ordinary case for
		a row that qualified on one of its other subjects. The list
		serializers strip those (ScopedSerializerMixin); the stats must not
		leak them either, so only subjects in ``request.visible_subject_ids``
		are counted.
		"""
		model = filtered_qs.model
		through = model.subjects.through
		source_field = model._meta.model_name  # e.g. "articles" / "trials"
		qs = through.objects.filter(
			**{f"{source_field}__in": filtered_qs.order_by().values("pk")}
		)
		visible_subject_ids = getattr(self.request, "visible_subject_ids", None)
		if visible_subject_ids is not None:
			qs = qs.filter(subject_id__in=visible_subject_ids)
		rows = (
			qs.values("subject_id", "subject__subject_name")
			.annotate(count=Count(f"{source_field}_id", distinct=True))
			.order_by("-count", "subject_id")
		)
		return [
			{
				"subject_id": row["subject_id"],
				"subject_name": row["subject__subject_name"],
				"count": row["count"],
			}
			for row in rows
		]


def getDateRangeFromWeek(p_year, p_week):
	firstdayofweek = datetime.strptime(f"{p_year}-W{int(p_week) - 1}-1", "%Y-W%W-%w")
	lastdayofweek = firstdayofweek + timedelta(days=6.9)
	return (firstdayofweek, lastdayofweek)


# Util function that creates an instance of the access log model.
#
# Defensive by design: this is called from inside exception handlers, so a
# failure here (e.g. an oversized field hitting a DataError) must never
# propagate and replace the API's real response. Anything that goes wrong
# writing the audit row is logged via the `logging` module instead.
#
# Three phases:
#   1. Sanitize/truncate every value BEFORE the try block, so all of them are
#      guaranteed bound if the full-row write fails and the except handler
#      needs to reference them (payload_str in particular used to be assigned
#      inside the try, which would raise UnboundLocalError from the handler
#      if the failure happened before that line was reached).
#   2. Attempt the full row.
#   3. On failure: log full request context, then retry a minimal row (no
#      payload) so a schema-drift or encoding surprise degrades the audit
#      trail instead of silently dropping the request from it. If even the
#      minimal row fails, log and give up — this function must never raise.
#
# Note on ip_addr: it is also passed to checkValidAccess, which exact-matches
# it against the comma-separated APIAccessScheme.ip_addresses allowlist. The
# truncation below is local to this function and must stay that way — trim
# it before the allowlist check and an over-long ip_addr could be cut down into
# matching an allowlisted prefix. (getIPAddress reads X-Real-IP / REMOTE_ADDR,
# not the client-controlled X-Forwarded-For, but keep the check on the
# untruncated value regardless.)
def generateAccessSchemeLog(
	call_type, ip_addr, access_scheme, http_code, error_message, post_data
):
	if call_type is not None and len(call_type) > 200:
		call_type = call_type[:200]

	if ip_addr is not None and len(ip_addr) > 45:
		ip_addr = ip_addr[:45]

	if error_message is not None and len(error_message) > 499:
		error_message = error_message[:499]

	payload_str = post_data if isinstance(post_data, str) else str(post_data)
	if len(payload_str) > 1700:
		payload_str = payload_str[:1700]

	try:
		log = APIAccessSchemeLog()
		log.call_type = call_type
		log.ip_addr = ip_addr
		if access_scheme is not None:
			log.api_access_scheme = access_scheme
		log.http_code = http_code
		log.error_message = error_message
		log.payload_received = payload_str

		log.save()
	except Exception:
		logger = logging.getLogger(__name__)
		# Deliberately omit the payload here: it is free-form client-submitted
		# content (post_article bodies can carry author names, emails, etc.)
		# and application logs have looser access control / retention than
		# the database. This line carries exactly the fields the minimal
		# fallback row below persists, and nothing more — payload_received
		# is still written to the DB on the normal (non-failure) path.
		logger.exception(
			"Failed to write APIAccessSchemeLog row; API response is unaffected. "
			"call_type=%s ip_addr=%s http_code=%s error_message=%s",
			call_type,
			ip_addr,
			http_code,
			error_message,
		)
		try:
			APIAccessSchemeLog.objects.create(
				call_type=call_type,
				ip_addr=ip_addr,
				api_access_scheme=access_scheme,
				http_code=http_code,
				error_message="[payload dropped after write failure]",
				payload_received=None,
			)
		except Exception:
			logger.exception("Fallback APIAccessSchemeLog row also failed.")


###
# API Post
###


@extend_schema(
	request=OpenApiTypes.OBJECT,
	responses={
		200: OpenApiTypes.OBJECT,
		201: OpenApiTypes.OBJECT,
		400: ErrorResponseSerializer,
		401: ErrorResponseSerializer,
		403: ErrorResponseSerializer,
		404: ErrorResponseSerializer,
		409: ErrorResponseSerializer,
		500: ErrorResponseSerializer,
	},
	auth=[{"apiKeyAuth": []}],
	description=(
		"Allows authenticated clients to add new articles or trials to the "
		"database. The `kind` field in the payload must match the `source_for` "
		"value of the indicated source. Routing per kind: `science paper` → "
		"CrossRef enrichment, saved to Articles; `trials` → saved to Trials "
		"(dedup by identifier then title); `news article` → saved to Articles, "
		"no CrossRef lookup. Requires an API key (`Authorization` header) "
		"belonging to an organisation — see docs/03-api-and-rss-feeds.md."
	),
)
@api_view(["POST"])
def post_article(request):
	"""
	Allows authenticated clients to add new articles or trials to the database.

	The ``kind`` field in the payload must match the ``source_for`` value of the
	indicated source.  Routing per kind:
	  - ``science paper``  → CrossRef enrichment, saved to Articles
	  - ``trials``         → saved to Trials (dedup by identifier then title)
	  - ``news article``   → saved to Articles, no CrossRef lookup
	"""
	access_scheme = None
	call_type = request.method + " " + request.path
	ip_addr = getIPAddress(request)
	try:
		post_data = json.loads(request.body)
	except json.JSONDecodeError as exception:
		raw_body = request.body.decode("utf-8", errors="replace")
		generateAccessSchemeLog(
			call_type, ip_addr, None, 400, str(exception), raw_body
		)
		return returnError(INVALID_JSON, str(exception), 400)
	try:
		api_key = getAPIKey(request)
		access_scheme = checkValidAccess(api_key, ip_addr)

		# PR 7: keys without an org cannot post
		if access_scheme.organization is None:
			raise APIAccessDeniedError(
				"API keys without an associated organisation cannot post articles."
			)

		# --- Field presence checks -------------------------------------------
		if "kind" not in post_data or post_data["kind"] is None:
			raise FieldNotFoundError("field `kind` was not found in the payload")
		if "source_id" not in post_data or post_data["source_id"] is None:
			raise FieldNotFoundError("source_id field not found in payload")
		if "title" not in post_data and "doi" not in post_data:
			raise FieldNotFoundError(
				"field `doi` and `title` not in the payload. You need at least one."
			)

		# --- Source validation (existence, org, kind match) ------------------
		try:
			source = Sources.objects.get(pk=post_data["source_id"])
		except Sources.DoesNotExist:
			raise SourceNotFoundError(
				f"source_id {post_data['source_id']} was not found in the database"
			)
		if source.team is None:
			raise SourceNotFoundError(f"source_id {source.pk} has no team assigned")
		if source.team.organization_id != access_scheme.organization_id:
			raise CrossOrgPayloadError(
				f"source_id {source.pk} belongs to a different organisation than your API key."
			)
		if post_data["kind"] != source.source_for:
			raise FieldNotFoundError(
				f"payload kind '{post_data['kind']}' does not match source kind '{source.source_for}'"
			)

		# Helper: coerce empty strings to None
		def _val(key):
			v = post_data.get(key)
			return None if v == "" else v

		kind = post_data["kind"]

		# =================================================================
		# Branch: science paper
		# =================================================================
		if kind == "science paper":
			new_article = {
				"title": _val("title"),
				"link": _val("link"),
				"doi": _val("doi"),
				"access": _val("access"),
				"summary": _val("summary"),
				"published_date": _val("published_date"),
				"kind": kind,
				"publisher": _val("publisher"),
				"container_title": _val("container_title"),
				"pdf_link": _val("pdf_link"),
			}
			science_paper = SciencePaper(
				doi=new_article["doi"], title=new_article["title"]
			)
			if science_paper.doi is None:
				science_paper.doi = science_paper.find_doi(title=science_paper.title)
			if science_paper.doi is not None:
				science_paper.refresh()
			if new_article["doi"] is None:
				new_article["doi"] = science_paper.doi
			if new_article["title"] is None:
				new_article["title"] = science_paper.title
			if new_article["link"] is None:
				new_article["link"] = science_paper.link
			if new_article["summary"] is None:
				new_article["summary"] = science_paper.clean_abstract()
			if new_article["published_date"] is None:
				new_article["published_date"] = science_paper.published_date
			if new_article["access"] is None:
				new_article["access"] = science_paper.access
			if new_article["publisher"] is None:
				new_article["publisher"] = science_paper.publisher
			if new_article["container_title"] is None:
				new_article["container_title"] = science_paper.journal
			if new_article["pdf_link"] is None:
				new_article["pdf_link"] = science_paper.pdf_link

			# Dedup by DOI. The DB constraint (unique_article_doi) enforces
			# uniqueness on Lower(doi), so the pre-check must match the same
			# way — an exact filter() would let a case-variant DOI slip
			# through here and fail later with an unhandled IntegrityError.
			if new_article["doi"] is not None:
				existing = Articles.objects.filter(doi__iexact=new_article["doi"])
				if existing.exists():
					for article in existing:
						article.sources.add(source)
						article.teams.add(source.team)
						if source.subject:
							article.subjects.add(source.subject)
					raise ArticleExistsError(
						"There is already an article with the specified DOI. "
						"If the source, team, or subject were different, the article was updated."
					)
			# Dedup by title
			if new_article["title"] is not None:
				if Articles.objects.filter(title=new_article["title"]).exists():
					raise ArticleExistsError(
						"There is already an article with the specified Title"
					)

			try:
				save_article = Articles.objects.create(
					title=new_article["title"],
					summary=new_article["summary"],
					link=new_article["link"],
					links=merge_links(None, new_article["link"]),
					published_date=new_article["published_date"],
					doi=new_article["doi"],
					kind=kind,
					# NULL and "unknown" are the same semantic state; normalise
					# here so nothing writes NULL and drifts back out of sync
					# with the "unknown" spelling other code already folds
					# NULL into at read time.
					access=new_article["access"] or "unknown",
					publisher=new_article["publisher"],
					container_title=new_article["container_title"],
					pdf_link=new_article["pdf_link"],
				)
			except IntegrityError as exc:
				# Backstop for the race window between the pre-checks above and
				# this create(): another request inserted a matching row in
				# between. Fold it into the same ArticleExistsError flow instead
				# of surfacing a raw 500. Branch on the violated constraint:
				# a title+link race (unique_article_title_link) can fire even
				# when the payload carries a DOI, and must not be handled — or
				# reported — as a DOI conflict. The DOI path also must never
				# run with a NULL DOI: doi__iexact=None matches every DOI-less
				# article and would mass-attach the source to all of them.
				if new_article["doi"] is None or "unique_article_doi" not in str(exc):
					raise ArticleExistsError(
						"There is already an article with the specified Title"
					)
				existing = Articles.objects.filter(doi__iexact=new_article["doi"])
				for article in existing:
					article.sources.add(source)
					article.teams.add(source.team)
					if source.subject:
						article.subjects.add(source.subject)
				raise ArticleExistsError(
					"There is already an article with the specified DOI. "
					"If the source, team, or subject were different, the article was updated."
				)
			save_article.sources.add(source)
			save_article.teams.add(source.team)
			if source.subject:
				save_article.subjects.add(source.subject)
			if save_article.pk is None:
				raise ArticleNotSavedError("Could not create the article")

			log_data = {"article_id": save_article.pk}
			generateAccessSchemeLog(
				call_type, ip_addr, access_scheme, 201, "Article created", log_data
			)
			return returnData(
				{
					"name": "Gregory | API",
					"version": "0.1b",
					"data_received": post_data,
					"data_processed_from_doi": new_article,
					"article_id": save_article.article_id,
				}
			)

		# =================================================================
		# Branch: trials
		# =================================================================
		elif kind == "trials":
			trial_data = ClinicalTrial(
				title=_val("title"),
				summary=_val("summary"),
				link=_val("link"),
				published_date=_val("published_date"),
				identifiers=post_data.get("identifiers") or {},
			)

			# Dedup: identifiers first (via helper), then title (mirrors feedreader_trials logic)
			existing_trial = find_trial_by_identifier(
				trial_data.identifiers or {}
			).first()
			if existing_trial is None and trial_data.title:
				existing_trial = Trials.objects.filter(
					title__iexact=trial_data.title
				).first()

			if existing_trial:
				existing_trial.sources.add(source)
				existing_trial.teams.add(source.team)
				if source.subject:
					existing_trial.subjects.add(source.subject)
				raise ArticleExistsError(
					"There is already a trial matching the provided identifiers or title. "
					"If the source, team, or subject were different, the trial was updated."
				)

			save_trial = Trials.objects.create(
				discovery_date=tz_now(),
				title=trial_data.title,
				summary=trial_data.summary,
				link=trial_data.link,
				links=merge_links(None, trial_data.link),
				published_date=trial_data.published_date,
				identifiers=trial_data.identifiers or {},
			)
			save_trial.sources.add(source)
			save_trial.teams.add(source.team)
			if source.subject:
				save_trial.subjects.add(source.subject)
			if save_trial.pk is None:
				raise ArticleNotSavedError("Could not create the trial")

			log_data = {"trial_id": save_trial.pk}
			generateAccessSchemeLog(
				call_type, ip_addr, access_scheme, 201, "Trial created", log_data
			)
			return returnData(
				{
					"name": "Gregory | API",
					"version": "0.1b",
					"data_received": post_data,
					"trial_id": save_trial.trial_id,
				}
			)

		# =================================================================
		# Branch: news article
		# =================================================================
		elif kind == "news article":
			new_article = {
				"title": _val("title"),
				"link": _val("link"),
				"summary": _val("summary"),
				"published_date": _val("published_date"),
				"kind": kind,
			}
			# Dedup by title
			if new_article["title"] is not None:
				if Articles.objects.filter(title=new_article["title"]).exists():
					raise ArticleExistsError(
						"There is already an article with the specified Title"
					)
			# Dedup by link
			if new_article["link"] is not None:
				if Articles.objects.filter(link=new_article["link"]).exists():
					raise ArticleExistsError(
						"There is already an article with the specified link"
					)

			# discovery_date is auto_now_add on Articles, so it is always set
			# server-side and any value passed here would be ignored anyway.
			# News articles have no CrossRef lookup, so access is always
			# "unknown" rather than NULL -- see the science-paper branch above.
			save_article = Articles.objects.create(
				title=new_article["title"],
				summary=new_article["summary"],
				link=new_article["link"],
				links=merge_links(None, new_article["link"]),
				published_date=new_article["published_date"],
				kind=kind,
				access="unknown",
			)
			save_article.sources.add(source)
			save_article.teams.add(source.team)
			if source.subject:
				save_article.subjects.add(source.subject)
			if save_article.pk is None:
				raise ArticleNotSavedError("Could not create the news article")

			log_data = {"article_id": save_article.pk}
			generateAccessSchemeLog(
				call_type, ip_addr, access_scheme, 201, "News article created", log_data
			)
			return returnData(
				{
					"name": "Gregory | API",
					"version": "0.1b",
					"data_received": post_data,
					"article_id": save_article.article_id,
				}
			)

		else:
			raise FieldNotFoundError(f"Unsupported kind '{kind}'")

	except APINoAPIKeyError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 401, str(exception), str(post_data)
		)
		return returnError(NO_API_KEY, str(exception), 401)
	except APIInvalidAPIKeyError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 401, str(exception), str(post_data)
		)
		return returnError(INVALID_API_KEY, str(exception), 401)
	except APIInvalidIPAddressError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 401, str(exception), str(post_data)
		)
		return returnError(INVALID_IP_ADDRESS, str(exception), 401)
	except APIAccessDeniedError as exception:
		if access_scheme is not None:
			generateAccessSchemeLog(
				call_type, ip_addr, access_scheme, 403, str(exception), str(post_data)
			)
		else:
			generateAccessSchemeLog(
				call_type, ip_addr, None, 403, str(exception), str(post_data)
			)
		return returnError(ACCESS_DENIED, str(exception), 403)
	except SourceNotFoundError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 404, str(exception), str(post_data)
		)
		return returnError(SOURCE_NOT_FOUND, str(exception), 404)
	except FieldNotFoundError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 400, str(exception), str(post_data)
		)
		return returnError(FIELD_NOT_FOUND, str(exception), 400)
	except CrossOrgPayloadError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 400, str(exception), str(post_data)
		)
		return returnError(CROSS_ORG_PAYLOAD, str(exception), 400)
	except ArticleExistsError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 200, str(exception), str(post_data)
		)
		return returnError(ARTICLE_EXISTS, str(exception), 200)
	except ArticleNotSavedError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 500, str(exception), str(post_data)
		)
		return returnError(ARTICLE_NOT_SAVED, str(exception), 500)
	except Exception as exception:
		logging.error(traceback.format_exc())
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 500, str(exception), str(post_data)
		)
		return returnError(UNEXPECTED, str(exception), 500)


###
# API Edit Article
###


@extend_schema(
	request=OpenApiTypes.OBJECT,
	responses={
		200: OpenApiTypes.OBJECT,
		400: ErrorResponseSerializer,
		401: ErrorResponseSerializer,
		403: ErrorResponseSerializer,
		404: ErrorResponseSerializer,
		409: ErrorResponseSerializer,
		500: ErrorResponseSerializer,
	},
	auth=[{"apiKeyAuth": []}],
	description=(
		"Edit editorial and metadata fields on an existing article. Lookup is "
		"by `doi` (required). Raises 404 if not found, 409 if the DOI matches "
		"multiple articles (data quality issue), and 403 if the article is not "
		"associated with the API key's organisation, or 403 if the key is not "
		"bound to a site. Per-site fields (`takeaways`, `summary_plain_english`) "
		"are upserted into ArticleSiteContent for the key's site — empty string "
		"clears the field (stored as NULL). Per-article fields (`access`, "
		"`retracted`, `kind`) are written back to the Articles row directly."
	),
)
@api_view(["POST"])
def edit_article(request):
	"""
	Edit editorial and metadata fields on an existing article.

	Lookup is by ``doi`` (required).  Raises 404 if not found, 409 if the DOI
	matches multiple articles (data quality issue), and 403 if the article is
	not associated with the API key's organisation or the key is not bound to a
	site.

	Per-site fields (``takeaways``, ``summary_plain_english``) are upserted into
	``ArticleSiteContent`` for the key's site.  Empty string clears the field
	(stored as NULL).

	Per-article fields (``access``, ``retracted``, ``kind``) are written back to
	the ``Articles`` row directly.
	"""
	access_scheme = None
	call_type = request.method + " " + request.path
	ip_addr = getIPAddress(request)
	try:
		post_data = json.loads(request.body)
	except json.JSONDecodeError as exception:
		raw_body = request.body.decode("utf-8", errors="replace")
		generateAccessSchemeLog(
			call_type, ip_addr, None, 400, str(exception), raw_body
		)
		return returnError(INVALID_JSON, str(exception), 400)
	try:
		api_key = getAPIKey(request)
		access_scheme = checkValidAccess(api_key, ip_addr)

		if access_scheme.organization is None:
			raise APIAccessDeniedError(
				"API keys without an associated organisation cannot edit articles."
			)

		# Editorial content is per site, so the key must resolve to one. A key
		# whose site is unset, or belongs to another organisation, resolves to
		# None -- refuse rather than guess a site to write to.
		site_id = site_id_for_api_scheme(access_scheme)
		if site_id is None:
			raise APIAccessDeniedError(
				"API keys without a site of their organisation cannot edit articles."
			)

		doi = post_data.get("doi")
		if not doi:
			raise FieldNotFoundError("field `doi` is required")

		# Case-insensitive: the DB constraint (unique_article_doi) enforces
		# uniqueness on Lower(doi), so an exact match here could 404 on an
		# edit whose DOI casing differs from what was stored.
		matching = Articles.objects.filter(doi__iexact=doi)
		count = matching.count()
		if count == 0:
			raise ArticleNotFoundError(f"No article found with DOI {doi}")
		if count > 1:
			raise DuplicateArticleError(
				ids=list(matching.values_list("article_id", flat=True)),
				message=f"{count} articles match DOI {doi}. Resolve duplicates before editing.",
			)
		article = matching.first()

		# Cross-org check: at least one of the article's teams must belong to the key's org
		if not article.teams.filter(organization=access_scheme.organization).exists():
			raise CrossOrgPayloadError(
				"this article is not visible to your organisation."
			)

		updated_fields = []

		# --- Per-article fields -------------------------------------------
		VALID_ACCESS = [v for v, _ in Articles.ACCESS_OPTIONS]
		VALID_KINDS = [v for v, _ in Articles.KINDS]

		if "access" in post_data:
			val = post_data["access"]
			if val not in VALID_ACCESS:
				raise FieldNotFoundError(f"`access` must be one of {VALID_ACCESS}")
			article.access = val
			updated_fields.append("access")

		if "retracted" in post_data:
			val = post_data["retracted"]
			if not isinstance(val, bool):
				raise FieldNotFoundError("`retracted` must be a boolean")
			article.retracted = val
			updated_fields.append("retracted")

		if "kind" in post_data:
			val = post_data["kind"]
			if val not in VALID_KINDS:
				raise FieldNotFoundError(f"`kind` must be one of {VALID_KINDS}")
			article.kind = val
			updated_fields.append("kind")

		article_fields_changed = [
			f for f in updated_fields if f in ("access", "retracted", "kind")
		]
		if article_fields_changed:
			article.save(update_fields=article_fields_changed)

		# --- Per-site fields ----------------------------------------------
		site_fields = {}
		for field in ("takeaways", "summary_plain_english"):
			if field in post_data:
				val = post_data[field]
				site_fields[field] = None if val == "" else val

		if site_fields:
			# One history row per edit: values go into the create when the row
			# is new, instead of a create followed by a save.
			site_content, created = ArticleSiteContent.objects.get_or_create(
				article=article,
				site_id=site_id,
				defaults=site_fields,
			)
			if not created:
				for field, val in site_fields.items():
					setattr(site_content, field, val)
				site_content.save()
			updated_fields.extend(site_fields)

		generateAccessSchemeLog(
			call_type,
			ip_addr,
			access_scheme,
			200,
			"Article edited",
			{"article_id": article.article_id},
		)
		return returnData(
			{
				"article_id": article.article_id,
				"doi": article.doi,
				"organization_id": access_scheme.organization_id,
				"site_id": site_id,
				"updated_fields": updated_fields,
			}
		)

	except APINoAPIKeyError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 401, str(exception), str(post_data)
		)
		return returnError(NO_API_KEY, str(exception), 401)
	except APIInvalidAPIKeyError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 401, str(exception), str(post_data)
		)
		return returnError(INVALID_API_KEY, str(exception), 401)
	except APIInvalidIPAddressError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 401, str(exception), str(post_data)
		)
		return returnError(INVALID_IP_ADDRESS, str(exception), 401)
	except APIAccessDeniedError as exception:
		if access_scheme is not None:
			generateAccessSchemeLog(
				call_type, ip_addr, access_scheme, 403, str(exception), str(post_data)
			)
		else:
			generateAccessSchemeLog(
				call_type, ip_addr, None, 403, str(exception), str(post_data)
			)
		return returnError(ACCESS_DENIED, str(exception), 403)
	except ArticleNotFoundError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 404, str(exception), str(post_data)
		)
		return returnError(ARTICLE_NOT_FOUND, str(exception), 404)
	except DuplicateArticleError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 409, str(exception), str(post_data)
		)
		return returnError(
			DUPLICATE_ARTICLE,
			{"message": str(exception), "article_ids": exception.ids},
			409,
		)
	except FieldNotFoundError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 400, str(exception), str(post_data)
		)
		return returnError(FIELD_NOT_FOUND, str(exception), 400)
	except CrossOrgPayloadError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 403, str(exception), str(post_data)
		)
		return returnError(CROSS_ORG_PAYLOAD, str(exception), 403)
	except Exception as exception:
		logging.error(traceback.format_exc())
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 500, str(exception), str(post_data)
		)
		return returnError(UNEXPECTED, str(exception), 500)


###
# API Edit Trial
###


@extend_schema(
	request=OpenApiTypes.OBJECT,
	responses={
		200: OpenApiTypes.OBJECT,
		400: ErrorResponseSerializer,
		401: ErrorResponseSerializer,
		403: ErrorResponseSerializer,
		404: ErrorResponseSerializer,
		409: ErrorResponseSerializer,
		500: ErrorResponseSerializer,
	},
	auth=[{"apiKeyAuth": []}],
	description=(
		"Edit per-organisation editorial fields on an existing trial. Lookup "
		"is by `identifiers` dict (required, same format as post_article's "
		"trial branch: keys `nct`, `euct`, `eudract`). Raises 404 if not "
		"found, 409 if multiple trials match (dedup issue). Only per-org "
		"fields (`takeaways`, `summary_plain_english`) are editable — trial "
		"metadata comes from registries and is not client-editable."
	),
)
@api_view(["POST"])
def edit_trial(request):
	"""
	Edit per-organisation editorial fields on an existing trial.

	Lookup is by ``identifiers`` dict (required, same format as ``post_article``
	trial branch: keys ``nct``, ``euct``, ``eudract``).  Raises 404 if not
	found, 409 if multiple trials match (dedup issue).

	Only per-org fields (``takeaways``, ``summary_plain_english``) are
	editable — trial metadata comes from registries and is not client-editable.
	"""
	access_scheme = None
	call_type = request.method + " " + request.path
	ip_addr = getIPAddress(request)
	try:
		post_data = json.loads(request.body)
	except json.JSONDecodeError as exception:
		raw_body = request.body.decode("utf-8", errors="replace")
		generateAccessSchemeLog(
			call_type, ip_addr, None, 400, str(exception), raw_body
		)
		return returnError(INVALID_JSON, str(exception), 400)
	try:
		api_key = getAPIKey(request)
		access_scheme = checkValidAccess(api_key, ip_addr)

		if access_scheme.organization is None:
			raise APIAccessDeniedError(
				"API keys without an associated organisation cannot edit trials."
			)

		identifiers = post_data.get("identifiers")
		if not identifiers:
			raise FieldNotFoundError(
				'field `identifiers` is required (e.g. {"nct": "NCT..."} or {"euct": "..."})'
			)

		matching = find_trial_by_identifier(identifiers)
		count = matching.count()
		if count == 0:
			raise TrialNotFoundError(
				"No trial found matching the provided identifiers."
			)
		if count > 1:
			raise DuplicateTrialError(
				ids=list(matching.values_list("trial_id", flat=True)),
				message=f"{count} trials match the provided identifiers. Resolve duplicates before editing.",
			)
		trial = matching.first()

		# Cross-org check
		if not trial.teams.filter(organization=access_scheme.organization).exists():
			raise CrossOrgPayloadError(
				"this trial is not visible to your organisation."
			)

		updated_fields = []

		# --- Per-org fields -----------------------------------------------
		org_fields = {}
		for field in ("takeaways", "summary_plain_english"):
			if field in post_data:
				val = post_data[field]
				org_fields[field] = None if val == "" else val

		if org_fields:
			org_content, _ = TrialOrgContent.objects.get_or_create(
				trial=trial,
				organization=access_scheme.organization,
			)
			for field, val in org_fields.items():
				setattr(org_content, field, val)
				updated_fields.append(field)
			org_content.save()

		generateAccessSchemeLog(
			call_type,
			ip_addr,
			access_scheme,
			200,
			"Trial edited",
			{"trial_id": trial.trial_id},
		)
		return returnData(
			{
				"trial_id": trial.trial_id,
				"organization_id": access_scheme.organization_id,
				"updated_fields": updated_fields,
			}
		)

	except APINoAPIKeyError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 401, str(exception), str(post_data)
		)
		return returnError(NO_API_KEY, str(exception), 401)
	except APIInvalidAPIKeyError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 401, str(exception), str(post_data)
		)
		return returnError(INVALID_API_KEY, str(exception), 401)
	except APIInvalidIPAddressError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 401, str(exception), str(post_data)
		)
		return returnError(INVALID_IP_ADDRESS, str(exception), 401)
	except APIAccessDeniedError as exception:
		if access_scheme is not None:
			generateAccessSchemeLog(
				call_type, ip_addr, access_scheme, 403, str(exception), str(post_data)
			)
		else:
			generateAccessSchemeLog(
				call_type, ip_addr, None, 403, str(exception), str(post_data)
			)
		return returnError(ACCESS_DENIED, str(exception), 403)
	except TrialNotFoundError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 404, str(exception), str(post_data)
		)
		return returnError(TRIAL_NOT_FOUND, str(exception), 404)
	except DuplicateTrialError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 409, str(exception), str(post_data)
		)
		return returnError(
			DUPLICATE_TRIAL,
			{"message": str(exception), "trial_ids": exception.ids},
			409,
		)
	except FieldNotFoundError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 400, str(exception), str(post_data)
		)
		return returnError(FIELD_NOT_FOUND, str(exception), 400)
	except CrossOrgPayloadError as exception:
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 403, str(exception), str(post_data)
		)
		return returnError(CROSS_ORG_PAYLOAD, str(exception), 403)
	except Exception as exception:
		logging.error(traceback.format_exc())
		generateAccessSchemeLog(
			call_type, ip_addr, access_scheme, 500, str(exception), str(post_data)
		)
		return returnError(UNEXPECTED, str(exception), 500)


###
# ARTICLES
###
_OPTIONAL_API_KEY_SECURITY = [
	{},
	{"basicAuth": []},
	{"jwtAuth": []},
	{"cookieAuth": []},
	{"apiKeyAuth": []},
]


_INCLUDE_PARAM = OpenApiParameter(
	"include",
	OpenApiTypes.STR,
	OpenApiParameter.QUERY,
	enum=["editorial"],
	description=(
		"Opt in to extra content. Comma-separated; `editorial` is the value for "
		"this endpoint (`claims` is accepted but only patents use it), and it adds an `editorial` list of the caller's own "
		"`takeaways` and `summary_plain_english`: one entry per site on "
		"articles, one per organisation on trials (see "
		"docs/03-api-and-rss-feeds.md). Unknown values return 400. Ignored for "
		"CSV output."
	),
)

_AUTHOR_INCLUDE_PARAM = OpenApiParameter(
	"include",
	OpenApiTypes.STR,
	OpenApiParameter.QUERY,
	enum=["lab"],
	description=(
		"Opt in to extra content. Comma-separated; `lab` adds a `lab` summary to each "
		"author (`id`, `name`, `role` head or member, and `head`), or `null` for a "
		"collaborator, an author in no lab, or a lab the caller cannot see. Without it "
		"the key is absent. Unknown values return 400. Ignored for CSV output."
	),
)

_INCLUDE_BODY_SCHEMA = {
	"type": "string",
	"enum": ["editorial"],
	"description": _INCLUDE_PARAM.description,
}

_INCLUDE_PUBLIC_PARAM = OpenApiParameter(
	"include_public",
	OpenApiTypes.BOOL,
	OpenApiParameter.QUERY,
	description=(
		"Identified callers only (API key or signed-in user): add the scopes "
		"of every publicly readable site to your own, so a private site's "
		"frontend can read public content alongside its own. No-op for an "
		"anonymous caller, whose scope already is exactly that set.\n\n"
		"Undeclared but functional before Phase 4 of site-scoped API "
		"visibility, when it read 'adds public organisations' — organisations "
		"are no longer the visibility unit, so it is declared here with its "
		"current meaning rather than left to be discovered."
	),
)


def _ordering_param(fields, description):
	"""Build an explicit ``ordering`` OpenApiParameter with a real enum.

	drf-spectacular auto-detects ``ordering`` from a view's DRF
	``OrderingFilter``/``ordering_fields``, but only ever emits it as a bare
	``string`` — never an enum. That leaves every accepted value (and, more
	importantly, every *rejected* one) undocumented: DRF's ``OrderingFilter``
	silently ignores an unrecognised value rather than rejecting it, so a
	typo produces a plausible-looking, wrongly-sorted response with no error.

	Modelled as a comma-separated array of an enum (matching how this file
	already models ``subjects``/``subjects_any`` — ``style: form,
	explode: false``), not a plain string enum: ``OrderingFilter`` genuinely
	accepts multiple comma-separated fields as a tiebreaker
	(``?ordering=recruiting_first,-discovery_date``), and a string enum would
	incorrectly mark that valid combined value as not one of the allowed
	single values. Passed as a manual parameter, this overrides the
	auto-detected one — drf-spectacular matches by name+location and prefers
	the manual entry.
	"""
	values = []
	for field in fields:
		values.append(field)
		values.append(f"-{field}")
	# Two distinct fields so the example actually demonstrates a tiebreaker
	# (sorting by the same field twice doesn't); fall back to one if that's
	# all this endpoint has.
	example = (
		f"?ordering={fields[0]},-{fields[1]}" if len(fields) > 1 else f"?ordering={values[0]}"
	)
	return OpenApiParameter(
		"ordering",
		{"type": "array", "items": {"type": "string", "enum": values}},
		OpenApiParameter.QUERY,
		style="form",
		explode=False,
		description=description
		+ " Accepts a comma-separated combination of the values above to break "
		f"ties on a second field, e.g. {example}.",
	)


_ARTICLES_ORDERING_PARAM = _ordering_param(
	["discovery_date", "published_date", "title", "article_id", "ml_score"],
	"Sort field, prefix with `-` for descending. Articles without an ml_score "
	"always sort last when ordering by ml_score, in both directions.",
)


@extend_schema_view(
	list=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY,
		parameters=[_ARTICLES_ORDERING_PARAM, _INCLUDE_PUBLIC_PARAM, _INCLUDE_PARAM],
	),
	retrieve=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY, parameters=[_INCLUDE_PARAM]
	),
)
class ArticleViewSet(
	BulkExportThrottleMixin,
	CSVStreamingMixin,
	SubjectVisibilityMixin,
	CachedStatsActionMixin,
	viewsets.ReadOnlyModelViewSet,
):
	"""
	List all articles in the database with comprehensive filtering options.
	CSV responses are automatically streamed for better performance with large datasets.

	# Query Parameters:
	- **team_id** - filter by team ID
	- **site_id** - filter by Django Site ID; returns articles carrying a subject in that site's scope (see CustomSetting.scope_subjects)
	- **doi** - filter by DOI, case-insensitive; accepts a single value or a comma-separated list (e.g. `?doi=10.1/a,10.2/b`)
	- **subject_id** - filter by subject ID (used with team_id)
	- **subjects** - comma-separated list of subject IDs with AND semantics — returns only articles tagged with *all* listed subjects (e.g., `?subjects=1,2`)
	- **subjects_any** - comma-separated list of subject IDs with OR semantics — returns articles tagged with *any* of the listed subjects (e.g., `?subjects_any=1,2`)
	- **author_id** - filter by author ID
	- **lab_id** - papers by the lab's head or members, each once (see /labs/); an unknown or invisible lab returns no articles
	- **category_slug** - filter by category slug
	- **category_id** - filter by category ID
	- **journal_slug** - filter by journal (convert spaces to dashes)
	- **source_id** - filter by source ID
	- **category_modality** - filter by the intervention modality of the article's categories; one of the `CategoryModality` values
	- **has_clinical_trials** - filter for articles linked to one or more clinical trials (true/false)
	  Each article lists its linked trials in `clinical_trials`, once per trial, with `link_confirmed` (a person vouched for the link) and `link_type` (`manual`, `identifier` or `acronym`).
	- **has_takeaways** - true/false: whether the caller's own site has written takeaways for the article
	- **include** - `editorial` adds an `editorial` list (one entry per site the caller may read, each with its `takeaways` and `summary_plain_english`); JSON only
	- **search** - search in title and summary (supports boolean operators, e.g. `a OR b`)
	- **title** - search only in the title field (case-insensitive substring)
	- **summary** - search only in the summary/abstract field (case-insensitive substring)
	- **ordering** - sort field, prefix with `-` for descending. Allowed values: `discovery_date`, `published_date`, `title`, `article_id`, `ml_score`. Articles without a score always appear last when ordering by `ml_score`.
	- **page** - page number for pagination
	- **page_size** - items per page (max 100)
	- **all_results** - set to 'true' to bypass pagination and get all results (useful for CSV export)

	# Special Article Types:
	- **relevant** - filter for relevant articles (true/false). Relevance only counts for the subjects the caller can see (the site's scope): a verdict or ML consensus on a subject outside it never makes an article relevant. When combined with **subject_id** (or **subjects** / **subjects_any**), relevance is further scoped to those subjects — only articles that are relevant *for one of them* (via ML predictions or manual marking) are returned.
	- **relevance_rule** - `api` (default: relevant by a human OR by AI) or `editorial` (an editor's "not relevant" for a subject beats an ML "yes", the rule the RSS feeds use). Sets the rule behind `relevant` and the stats `relevant` count; no effect on the list without `relevant`. Adding `ml_threshold` also keeps only what the models agree on. Other values return 400
	- **ml_threshold** - the consensus rule behind `relevant=true`, with a custom confidence (float 0.0-1.0, e.g., 0.9). An article matches when enough models (per its subject's ML consensus setting: any, majority or all) classed it relevant with at least this probability. A model classes an article relevant only at or above the cutoff its prediction run used (0.8 by default), so values below that cutoff return the same articles as the cutoff. Subjects with ML predictions turned off never match. Scoped like **relevant** (visible subjects, narrowed to subject_id when provided); defaults to 0.8 when `relevant=true` and this is omitted. To filter on the displayed `ml_score` instead, use **ml_score_min**.
	- **ml_score_min** - only articles whose `ml_score` (the score shown on each article) is at least this value (float 0.0-1.0, inclusive). Articles without an `ml_score` are left out. Applies no consensus rule and is not scoped by subject_id. Values outside 0.0-1.0 and non-numeric values return **400 Bad Request**.
	- **open_access** - filter for open access articles (true/false)
	- **last_days** - filter for articles from last N days (number)
	- **week** - filter for specific week number (requires year parameter)
	- **year** - year for week filtering (used with week parameter)

	# Date Range Parameters:
	Filter by publication date. Both parameters are optional and can be used independently or together.
	Invalid or non-ISO-8601 dates return **400 Bad Request**.
	- **published_date_after** - articles published on or after this date (YYYY-MM-DD, inclusive)
	- **published_date_before** - articles published on or before this date (YYYY-MM-DD, inclusive — the full day is included)
	- **discovery_date_after** / **discovery_date_before** - articles Gregory first found in this window: a date (YYYY-MM-DD) or an ISO 8601 datetime, inclusive; a date `_before` includes the whole day

	# Stats Endpoint:
	`GET /articles/stats/` returns aggregate counts over the filtered queryset: `total`
	(distinct articles), `by_access` (`{open, restricted, unknown}` — articles without an
	access value are folded into `unknown`), `relevant`, `retracted`, `missing_doi`, and a
	`by_subject` breakdown (`[{subject_id, subject_name, count}]`, distinct per article,
	restricted to subjects visible to the caller). It accepts the same query parameters as
	the list endpoint, so e.g. `/articles/stats/?team_id=1&relevant=true` scopes the counts
	exactly like the equivalent list request. The `relevant` count uses the same semantics
	as the list's `?relevant=true` filter: when `subject_id` is present it counts articles
	relevant *for that subject* (manual review or ML consensus, honoring `ml_threshold`),
	not articles merely relevant for some other subject; without one it counts relevance
	for the caller's visible subjects only. Results are cached server-side for
	STATS_CACHE_TTL seconds (default 600).

	# Response Fields:
	Each article includes **pmid**, **pmcid**, **keywords**, **publication_types** and **mesh** when PubMed
	has a record for it (empty or `null` otherwise). Filter on PubMed ID with `?pmid=`.

	Each article includes a **ml_score** field: the average ML probability score across the most recent
	prediction per (algorithm, subject) pair. `null` when no predictions exist yet. Because it averages
	every subject the article was scored for, it is not scoped by `subject_id`.

	# Examples:
	- By DOI (single): `/articles/?doi=10.1016/j.procs.2023.01.401`
	- By DOI (multiple): `/articles/?doi=10.1016/j.procs.2023.01.401,10.1016/j.other.2024.02.001`
	- Team articles: `/articles/?team_id=1`
	- Team + subject: `/articles/?team_id=1&subject_id=4`
	- Multi-subject AND: `/articles/?subjects=1,2`
	- Multi-subject OR: `/articles/?subjects_any=1,2`
	- With search: `/articles/?team_id=1&search=stem+cells`
	- Category by slug: `/articles/?team_id=1&category_slug=natalizumab`
	- Category by ID: `/articles/?team_id=1&category_id=5`
	- Relevant articles: `/articles/?relevant=true`
	- Relevant with ML threshold: `/articles/?relevant=true&ml_threshold=0.9`
	- Top-scored for a subject: `/articles/?subject_id=1&ml_score_min=0.7&ordering=-ml_score`
	- Relevant from last 15 days: `/articles/?relevant=true&last_days=15`
	- Relevant from specific week: `/articles/?relevant=true&week=52&year=2024`
	- Open access articles: `/articles/?open_access=true`
	- Published in 2023: `/articles/?published_date_after=2023-01-01&published_date_before=2023-12-31`
	- Published since a date: `/articles/?published_date_after=2024-01-01`
	- Date range + subject + CSV: `/articles/?team_id=1&subjects=1,3&published_date_after=2022-06-01&published_date_before=2023-12-31&format=csv&all_results=true`
	- CSV export all results: `/articles/?format=csv&all_results=true`
	- Sort by AI relevance: `/articles/?ordering=-ml_score`
	- Relevant + AI relevance sort: `/articles/?relevant=true&ordering=-ml_score`
	- Complex filter: `/articles/?team_id=1&subject_id=4&author_id=123&search=regeneration&relevant=true&ml_threshold=0.8&ordering=-ml_score`
	"""

	queryset = Articles.objects.all().prefetch_related(
		Prefetch(
			"ml_predictions_detail",
			queryset=_latest_ml_predictions_queryset(),
		),
		"authors",
		"teams",
		Prefetch("subjects", queryset=Subject.objects.select_related("team")),
		"sources",
		"categories",
		"publication_types",
		Prefetch("mesh_headings", queryset=_mesh_headings_queryset()),
		Prefetch(
			"article_subject_relevances",
			queryset=ArticleSubjectRelevance.objects.select_related("subject__team"),
		),
		# trial_references is NOT prefetched here — it has to be scoped to
		# the caller's visible_subject_ids (see get_queryset below), and a
		# Prefetch object for the same lookup path cannot be added twice
		# with different querysets (Django raises ValueError: "lookup was
		# already seen with a different queryset").
	).order_by("-discovery_date")
	serializer_class = ArticleSerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	pagination_class = FlexiblePagination
	# NOTE: `search` is handled solely by ArticleFilter.filter_search (boolean
	# parser). DRF's SearchFilter is intentionally absent — it also binds to
	# ?search= and would AND its naive token match on top of the parsed Q,
	# turning a query like `a OR b` into a literal "must contain OR" and
	# wiping the results. See api/utils/search.build_search_q.
	filter_backends = [
		django_filters.DjangoFilterBackend,
		NullsLastOrderingFilter,
	]
	filterset_class = ArticleFilter
	ordering_fields = ["discovery_date", "published_date", "title", "article_id", "ml_score"]
	ordering = ["-discovery_date"]

	def get_queryset(self):
		"""Prefetch the caller's ArticleSiteContent to avoid N+1 on list responses.

		Only when ``?include=editorial`` was requested: attach the rows of the
		caller's editorial sites (see api/editorial.py) as
		``_prefetched_site_contents`` so the serializer's ``editorial`` field
		costs no query per article. Default requests skip the prefetch.
		"""
		qs = super().get_queryset()
		# Scoped here, not on the class-level `queryset` attribute, because it
		# depends on the caller's visible_subject_ids -- see
		# visible_trial_references_queryset's docstring (PR #863 review
		# finding 2).
		qs = qs.prefetch_related(
			Prefetch(
				"trial_references",
				queryset=visible_trial_references_queryset(
					getattr(self.request, "visible_subject_ids", None)
				),
			)
		)
		if editorial_requested(self.request):
			qs = qs.prefetch_related(
				Prefetch(
					"site_contents",
					queryset=article_site_contents(self.request),
					to_attr="_prefetched_site_contents",
				)
			)
		return qs

	stats_cache_prefix = "articles_stats"

	@extend_schema(responses=ArticlesStatsSerializer, auth=_OPTIONAL_API_KEY_SECURITY)
	@action(detail=False, methods=["get"], url_path="stats")
	def stats(self, request):
		"""Aggregate counts over the filtered queryset.

		Accepts the same query parameters as the list endpoint (team_id,
		subject_id, relevant, search, …) and the same org-visibility
		scoping, so the counts always match what the equivalent list
		request would return. Cached server-side; see
		``CachedStatsActionMixin``.
		"""
		return self._stats_response(request)

	def build_stats_payload(self, filtered_qs):
		# The list queryset carries heavy prefetches for the serializer;
		# aggregate queries (.values()/.aggregate()) never execute
		# prefetch_related, so none of that cost is paid here. Clear
		# ordering to prevent GROUP BY pollution; distinct counts guard
		# against join row-duplication (e.g. an article in two teams).
		qs = filtered_qs.order_by()

		access_counts = {
			row["access"]: row["count"]
			for row in qs.values("access").annotate(
				count=Count("article_id", distinct=True)
			)
		}
		# Fold NULL (never checked) and any non-canonical value into
		# "unknown" — consumers shouldn't see the internal NULL/'unknown'
		# split.
		by_access = {
			"open": access_counts.get("open", 0),
			"restricted": access_counts.get("restricted", 0),
			"unknown": sum(
				count
				for key, count in access_counts.items()
				if key not in ("open", "restricted")
			),
		}

		flags = qs.aggregate(
			retracted=Count(
				"article_id", distinct=True, filter=Q(retracted=True)
			),
			missing_doi=Count(
				"article_id",
				distinct=True,
				filter=Q(doi__isnull=True) | Q(doi=""),
			),
		)

		# ``relevant`` must mean exactly what ``?relevant=true`` means on
		# the list endpoint — scoped to subject_id and honoring ml_threshold
		# when those params are present. The denormalized Articles.relevant
		# flag is "relevant for ANY subject", which over-counts
		# subject-scoped requests: an article in subject N that is only
		# relevant for subject M would still land in N's bucket. Reuse the
		# filter's live logic instead of duplicating it here.
		article_filter = ArticleFilter(
			self.request.GET, queryset=qs, request=self.request
		)
		relevant_count = (
			article_filter.filter_relevant(qs, "relevant", True)
			.order_by()
			.values("article_id")
			.distinct()
			.count()
		)

		return {
			# access groups are disjoint per article, so their distinct
			# counts sum to the distinct total without a separate query.
			"total": sum(access_counts.values()),
			"by_access": by_access,
			"relevant": relevant_count,
			"retracted": flags["retracted"],
			"missing_doi": flags["missing_doi"],
			"by_subject": self._by_subject_counts(filtered_qs),
		}


###
# CATEGORIES
###


def _category_through_count_subquery(through_model, content_fk, visible_subject_ids=None):
	"""Correlated scalar count of a category's rows in a single M2M through
	table (article or trial category assignments).

	Annotating a category with Count("articles", distinct=True) AND
	Count("trials", distinct=True) in the same query joins both M2M
	relations at once, producing an articles x trials cross product per
	category before DISTINCT dedups it — for a category with thousands of
	rows on each side that intermediate result is large enough to spill
	Postgres's hash aggregate to disk. A correlated subquery per relation
	counts each through table independently (no cross join), and because
	each through table already has a unique_together on
	(article/trial, teamcategory), a plain COUNT(*) here already equals the
	distinct count -- UNLESS visible_subject_ids narrows it (below), which
	joins onward to the content's own subjects and can fan a single
	through-row out into several, hence Count(content_fk, distinct=True)
	rather than Count("*") whenever that join is added.

	*content_fk* is the through model's FK field name to the content model
	("articles" or "trials"), used both for that distinct-count target and
	to build the subject-visibility predicate (PR #863 review finding 4: a
	category shared by a visible and a hidden subject must not have its
	counts inflated by rows the caller cannot otherwise see).
	"""
	qs = through_model.objects.filter(teamcategory=OuterRef("pk"))
	visible_q = _visible_content_q(f"{content_fk}__", visible_subject_ids)
	if visible_q is not None:
		qs = qs.filter(visible_q)
	return Coalesce(
		Subquery(
			qs.order_by()
			.values("teamcategory")
			.annotate(c=Count(content_fk, distinct=True))
			.values("c"),
			output_field=IntegerField(),
		),
		0,
	)


def _category_medicines_count_subquery(visible_medicine_subject_ids=None):
	"""Correlated scalar count of the EMA medicines a category lists.

	Counts the category's live (non-suppressed) links, leaving out generic and
	biosimilar products and grouped copies (``grouped_under`` set) so the number
	equals what ``/medicines/?category_id=<id>`` returns by default. A medicine has
	no subject of its own, so the scope applies to the category: it counts only when
	it has a subject in the caller's medicine scope (``visible_medicine_subject_ids``,
	which only counts sites with ``medicines_enabled`` on), and is 0 otherwise -- a site that does not show
	medicines sees no count, whatever its scope lists. The through table has a
	unique (medicine, teamcategory), so a plain COUNT(*) is already the distinct
	count.

	``None`` means "no middleware / no scoping" -- same fallback contract as
	``_visible_content_q``.
	"""
	if visible_medicine_subject_ids is not None:
		visible_medicine_subject_ids = list(visible_medicine_subject_ids)
		if not visible_medicine_subject_ids:
			return Value(0, output_field=IntegerField())
	count = Coalesce(
		Subquery(
			MedicineCategoryAssignment.objects.filter(
				teamcategory=OuterRef("pk"),
				suppressed=False,
				medicine__generic=False,
				medicine__biosimilar=False,
				medicine__grouped_under__isnull=True,
			)
			.order_by()
			.values("teamcategory")
			.annotate(c=Count("pk"))
			.values("c"),
			output_field=IntegerField(),
		),
		0,
	)
	if visible_medicine_subject_ids is None:
		return count
	return Case(
		When(
			category_has_subject(visible_medicine_subject_ids, link_ref="pk"),
			then=count,
		),
		default=Value(0),
		output_field=IntegerField(),
	)


def _category_authors_count_subquery(visible_subject_ids=None):
	"""Correlated scalar count of the distinct authors behind a category's
	articles.

	Unlike the two through-table counts above, this one walks
	articles_team_categories -> articles_authors, so the DISTINCT is real
	work rather than a formality (a large category's articles can carry tens
	of thousands of author rows). It is therefore NOT part of the default
	/categories/ queryset — see CategoryViewSet.get_queryset, which adds it
	only when the client explicitly sorts by it.

	visible_subject_ids scopes which of the category's articles contribute
	authors at all (PR #863 review finding 4) -- an author reachable only
	through an article carrying solely a hidden subject must not be counted.
	"""
	qs = ArticleCategoryAssignment.objects.filter(teamcategory=OuterRef("pk"))
	visible_q = _visible_content_q("articles__", visible_subject_ids)
	if visible_q is not None:
		qs = qs.filter(visible_q)
	return Coalesce(
		Subquery(
			qs.order_by()
			.values("teamcategory")
			.annotate(c=Count("articles__authors", distinct=True))
			.values("c"),
			output_field=IntegerField(),
		),
		0,
	)


_CATEGORIES_LIST_PARAMS = [
	OpenApiParameter(
		"get_categories",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		description="Comma-separated list of category IDs, e.g. 1,2,3. Fetches exactly "
		"those categories, combined with any other filters given.",
	),
	OpenApiParameter(
		"include_authors",
		OpenApiTypes.BOOL,
		OpenApiParameter.QUERY,
		description="Include each category's top_authors list (default: true).",
	),
	OpenApiParameter(
		"max_authors",
		OpenApiTypes.INT,
		OpenApiParameter.QUERY,
		description="Maximum top authors to return per category when include_authors=true "
		"(default: 10, max: 50).",
	),
	OpenApiParameter(
		"monthly_counts",
		OpenApiTypes.BOOL,
		OpenApiParameter.QUERY,
		description="Include monthly article/trial counts, including ML-relevant article "
		"counts, per category (default: false).",
	),
	OpenApiParameter(
		"ml_threshold",
		OpenApiTypes.NUMBER,
		OpenApiParameter.QUERY,
		description="ML prediction probability threshold for monthly_counts's relevant-article "
		"count (0.0-1.0, default: 0.5). No effect unless monthly_counts=true.",
	),
	OpenApiParameter(
		"date_from",
		OpenApiTypes.DATE,
		OpenApiParameter.QUERY,
		description="Restrict monthly_counts / top-authors article counts to articles "
		"published on or after this date (YYYY-MM-DD).",
	),
	OpenApiParameter(
		"date_to",
		OpenApiTypes.DATE,
		OpenApiParameter.QUERY,
		description="Restrict monthly_counts / top-authors article counts to articles "
		"published on or before this date (YYYY-MM-DD).",
	),
	OpenApiParameter(
		"timeframe",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		enum=["year", "month", "week"],
		description="Shortcut for date_from relative to now (overridden by an explicit "
		"date_from); has no effect on date_to.",
	),
]

_CATEGORIES_ORDERING_PARAM = _ordering_param(
	["category_name", "id", "article_count_annotated", "trials_count_annotated", "authors_count_annotated"],
	"Sort field, prefix with `-` for descending. authors_count_annotated is the expensive "
	"one — ordering happens before pagination, so it counts distinct authors for every "
	"category matching the filters, not just the page returned.",
)

_CATEGORY_AUTHORS_ACTION_PARAMS = [
	OpenApiParameter(
		"min_articles",
		OpenApiTypes.INT,
		OpenApiParameter.QUERY,
		description="Minimum articles this author must have in the category to be included "
		"(default: 1).",
	),
	OpenApiParameter(
		"sort_by",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		enum=["articles_count", "author_name"],
		description="Sort field (default: articles_count).",
	),
	OpenApiParameter(
		"order",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		enum=["asc", "desc"],
		description="Sort direction (default: desc).",
	),
	OpenApiParameter(
		"date_from",
		OpenApiTypes.DATE,
		OpenApiParameter.QUERY,
		description="Restrict each author's article count to articles published on or "
		"after this date (YYYY-MM-DD).",
	),
	OpenApiParameter(
		"date_to",
		OpenApiTypes.DATE,
		OpenApiParameter.QUERY,
		description="Restrict each author's article count to articles published on or "
		"before this date (YYYY-MM-DD).",
	),
	OpenApiParameter(
		"timeframe",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		enum=["year", "month", "week"],
		description="Shortcut for date_from relative to now (overridden by an explicit "
		"date_from); has no effect on date_to.",
	),
]


@extend_schema_view(
	list=extend_schema(parameters=_CATEGORIES_LIST_PARAMS + [_CATEGORIES_ORDERING_PARAM]),
	authors=extend_schema(parameters=_CATEGORY_AUTHORS_ACTION_PARAMS),
)
class CategoryViewSet(viewsets.ReadOnlyModelViewSet):
	"""
	List all categories in the database with optional filters for team and subject.
	Now includes author statistics for each category.

	# Query Parameters:
	- **team_id** - filter by team ID
	- **subject_id** - filter by subject ID
	- **subjects_any** - comma-separated subject IDs, OR semantics: categories used
	  within ANY of the listed subjects (e.g. 1,10)
	- **category_id** - filter by specific category ID
	- **get_categories** - comma-separated list of category IDs (e.g., 1,2,3)
	- **include_authors** - Include top authors data (default: true)
	- **max_authors** - Maximum number of top authors to return per category (default: 10, max: 50)
	  Top authors are ranked by the category's articles the caller can see (ties: lower author_id first).
	- **date_from** - Filter articles from this date (YYYY-MM-DD)
	- **date_to** - Filter articles to this date (YYYY-MM-DD)
	- **timeframe** - 'year', 'month', 'week' (relative to current date)
	- **monthly_counts** - Include monthly article/trial counts with ML predictions (default: false)
	- **ml_threshold** - ML prediction probability threshold when monthly_counts=true (0.0-1.0, default: 0.5)
	- **created_after** / **created_before** / **updated_after** / **updated_before** - date (`YYYY-MM-DD`) or ISO 8601 datetime bounds on when the category was added or last changed
	- **search** - search in category name and description
	- **ordering** - sort field, prefix with `-` for descending. Allowed values: `category_name`, `id`, `article_count_annotated`, `trials_count_annotated`, `authors_count_annotated`, `created_at`, `updated_at`.
	  `created_at` and `updated_at` are plain columns, and a category with no
	  recorded date sorts last in both directions. The three `*_annotated`
	  counts sort on values the queryset already computes, so they add
	  nothing. `authors_count_annotated` is the expensive one: ordering has to
	  happen before pagination, so it counts distinct authors for every category
	  matching the filters rather than just the page being returned. It is
	  therefore annotated only for requests that sort by it — note this changes
	  *where* the count comes from, not whether it is computed, since the
	  serializer otherwise counts `authors_count` for the page in one query.
	  Either way it counts only authors of articles the caller can see.

	# Response includes:
	- Category basic information
	- Total article and trial counts
	- Authors count (unique authors in category)
	- Top authors with their article counts in this category
	- Monthly counts (when monthly_counts=true), including monthly_relevant_article_counts:
	  articles whose latest prediction from at least one ML model meets ml_threshold,
	  counted once per month regardless of how many models flagged them

	# Additional Actions:
	- `/categories/{id}/authors/` - Get detailed author statistics for a specific category

	# Examples:
	- Categories in either subject: `/categories/?subjects_any=1,10`
	- Basic: `GET /categories/?team_id=1`
	- With subject: `GET /categories/?team_id=1&subject_id=2`
	- Date filtered: `GET /categories/?team_id=1&timeframe=year`
	- More authors: `GET /categories/?team_id=1&max_authors=20`
	- Without authors: `GET /categories/?team_id=1&include_authors=false`
	- Monthly counts: `GET /categories/?category_id=6&monthly_counts=true&ml_threshold=0.8`
	- Single category with monthly counts: `GET /categories/?category_id=6&monthly_counts=true`
	- Multiple categories by ID: `GET /categories/?get_categories=1,2,3`
	"""

	serializer_class = CategorySerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	filter_backends = [
		django_filters.DjangoFilterBackend,
		filters.SearchFilter,
		RecordDateOrderingFilter,
	]
	filterset_class = CategoryFilter
	search_fields = ["category_name", "category_description"]
	ordering_fields = [
		"category_name",
		"id",
		"article_count_annotated",
		"trials_count_annotated",
		"authors_count_annotated",
		"created_at",
		"updated_at",
	]
	ordering = ["category_name"]

	def get_queryset(self):
		"""
		Article/trial counts are computed with correlated subquery
		annotations (see below) rather than prefetching the full related
		querysets, so a page of categories doesn't materialise every
		article/trial row just to produce two integers.
		"""
		queryset = TeamCategory.objects.all()

		# --- Visibility: a category is reachable when its own subjects M2M
		# intersects the caller's scope. Not the owning team's organisation:
		# a category is a view onto subjects, so the subjects it names are
		# what decides. distinct() because the M2M can match several times.
		#
		# The same set scopes the aggregates below. Filtering which category
		# ROWS are visible without scoping their counts would leave a visible
		# category reporting how much hidden content it holds (PR #863 review
		# finding 4), including through ?ordering=-authors_count_annotated.
		visible_subject_ids = getattr(self.request, "visible_subject_ids", None)
		if visible_subject_ids is not None:
			queryset = queryset.filter(
				subjects__id__in=visible_subject_ids
			).distinct()

		# Apply filters without expensive annotations
		team_id = self.request.query_params.get("team_id")
		subject_id = self.request.query_params.get("subject_id")
		category_id = self.request.query_params.get("category_id")
		get_categories = self.request.query_params.get("get_categories")

		if team_id:
			queryset = queryset.filter(team_id=team_id)

		if subject_id:
			queryset = queryset.filter(subjects__id=subject_id)

		if category_id:
			queryset = queryset.filter(id=category_id)

		# Support fetching multiple categories by ID: get_categories=1,2,3
		if get_categories:
			ids = []
			for part in get_categories.split(","):
				try:
					ids.append(int(part.strip()))
				except (ValueError, TypeError):
					continue
			if len(ids) > 0:
				queryset = queryset.filter(id__in=ids)

		# Counts are computed via correlated subqueries rather than
		# prefetching every article/trial row for the category: a large
		# category (e.g. ~7,300 articles) would otherwise materialise
		# thousands of rows just to produce two integers. See the identical
		# pattern in CategoriesByTeamAndSubject.get_queryset. Do NOT switch
		# this back to annotating both Count("articles", distinct=True) and
		# Count("trials", distinct=True) in one query — joining both M2M
		# relations at once fans out to an articles x trials cross product
		# per category, which spilled Postgres's hash aggregate to disk in
		# production (see _category_through_count_subquery docstring).
		queryset = queryset.select_related("team").prefetch_related("subjects").annotate(
			article_count_annotated=_category_through_count_subquery(
				ArticleCategoryAssignment, "articles", visible_subject_ids
			),
			trials_count_annotated=_category_through_count_subquery(
				TrialCategoryAssignment, "trials", visible_subject_ids
			),
			# Patents are scoped by the patent subject set: only sites with
			# patents_enabled on contribute.
			patents_count_annotated=_category_through_count_subquery(
				PatentCategoryAssignment,
				"patents",
				getattr(self.request, "visible_patent_subject_ids", None),
			),
			# Medicines are scoped the same way, by the medicine subject set.
			medicines_count_annotated=_category_medicines_count_subquery(
				getattr(self.request, "visible_medicine_subject_ids", None)
			),
		)

		# `authors_count_annotated` is an allowed ordering value but is NOT
		# annotated by default. Leaving it out unconditionally would be a bug
		# on its own — DRF's OrderingFilter hands the unresolvable name to
		# order_by(), which is a 500 (FieldError) rather than the graceful
		# fallback an unknown name gets, precisely because this one passes the
		# ordering_fields whitelist.
		#
		# The count itself is not avoided by skipping the annotation: when it
		# is absent, CategoryListSerializer counts authors for the page in one
		# grouped query (api.category_counts.category_authors_counts, issue
		# #816). What the annotation changes is the scope — ordering is
		# applied before pagination, so ranking by this value forces the
		# distinct-author count for every category matching the filters, not
		# just the page. Annotating on demand keeps that whole-result-set cost
		# on the requests that asked to be sorted by it. (Those requests skip
		# the page query, since the annotation is then present.)
		#
		# Deliberately not date-filtered: because the serializer prefers this
		# annotation over its own fallback, filtering it here would make a
		# category's reported authors_count change depending on whether the
		# client happened to sort by it.
		if self._orders_by_authors_count():
			queryset = queryset.annotate(
				authors_count_annotated=_category_authors_count_subquery(
					visible_subject_ids
				)
			)

		# No .distinct() needed: the count annotations are now correlated
		# subqueries (no JOIN), team is select_related via FK, subjects is
		# prefetch_related (a separate query), and subjects__id=<single id>
		# filters the default M2M through table, which has a unique
		# constraint on (teamcategory, subject) — none of these can produce
		# duplicate category rows. Adding .distinct() back would force the
		# paginator's count() down a DISTINCT-over-all-columns path,
		# undermining the cheap-count fix above.
		return queryset

	def _orders_by_authors_count(self):
		"""True when this request's `ordering` sorts by authors count.

		Reads the param the same way DRF's OrderingFilter does: one
		comma-separated value, each term optionally prefixed with `-`.
		"""
		raw = self.request.query_params.get(
			filters.OrderingFilter.ordering_param, ""
		)
		return any(
			term.strip().lstrip("-") == "authors_count_annotated"
			for term in raw.split(",")
		)

	def get_serializer_context(self):
		"""Add author parameters to serializer context"""
		context = super().get_serializer_context()

		# Get query parameters for author data
		include_authors = (
			self.request.query_params.get("include_authors", "true").lower() == "true"
		)
		try:
			max_authors = min(int(self.request.query_params.get("max_authors", 10)), 50)
		except (ValueError, TypeError):
			max_authors = 10

		# Get monthly counts parameter
		monthly_counts = (
			self.request.query_params.get("monthly_counts", "false").lower() == "true"
		)
		ml_threshold = self.request.query_params.get("ml_threshold", 0.5)
		try:
			ml_threshold = float(ml_threshold)
		except (ValueError, TypeError):
			ml_threshold = 0.5

		date_filters = self._build_date_filters(
			self.request.query_params.get("date_from"),
			self.request.query_params.get("date_to"),
			self.request.query_params.get("timeframe"),
		)

		context["author_params"] = {
			"include_authors": include_authors,
			"max_authors": max_authors,
			"date_filters": date_filters,
		}

		context["monthly_counts_params"] = {
			"include_monthly_counts": monthly_counts,
			"ml_threshold": ml_threshold,
		}

		return context

	def _build_date_filters(self, date_from, date_to, timeframe):
		"""Build date filters for articles"""
		date_filters = {}

		if timeframe:
			now = datetime.now()
			if timeframe == "year":
				date_from = now.replace(
					month=1, day=1, hour=0, minute=0, second=0, microsecond=0
				)
			elif timeframe == "month":
				date_from = now.replace(
					day=1, hour=0, minute=0, second=0, microsecond=0
				)
			elif timeframe == "week":
				# Get Monday of current week
				days_since_monday = now.weekday()
				date_from = now - timedelta(days=days_since_monday)
				date_from = date_from.replace(hour=0, minute=0, second=0, microsecond=0)

		if date_from:
			try:
				if isinstance(date_from, str):
					date_from = (
						parse_date(date_from)
						or datetime.strptime(date_from, "%Y-%m-%d").date()
					)
				date_filters["articles__published_date__gte"] = date_from
			except (ValueError, TypeError):
				pass

		if date_to:
			try:
				if isinstance(date_to, str):
					date_to = (
						parse_date(date_to)
						or datetime.strptime(date_to, "%Y-%m-%d").date()
					)
				date_filters["articles__published_date__lte"] = date_to
			except (ValueError, TypeError):
				pass

		return date_filters

	@action(detail=True, methods=["get"])
	def authors(self, request, pk=None):
		"""
		Get detailed author statistics for a specific category.

		Only the category's articles the caller can see count: an article
		must carry a subject in a site the caller can reach. Authors who
		appear only on other articles are not listed, and those articles do
		not add to anyone's ``articles_count``. Same rule as ``authors_count``
		and ``top_authors`` on the category itself.

		# Query Parameters:
		- **min_articles** - Minimum articles per author (default: 1)
		- **sort_by** - 'articles_count', 'author_name' (default: 'articles_count');
		  ties go to the lower author_id
		- **order** - 'asc', 'desc' (default: 'desc')
		- Date filtering parameters (same as main endpoint)

		**URL:** `/categories/{id}/authors/`
		"""
		category = self.get_object()

		# Get query parameters
		try:
			min_articles = int(request.query_params.get("min_articles", 1))
		except (ValueError, TypeError):
			min_articles = 1
		sort_by = request.query_params.get("sort_by", "articles_count")
		order = request.query_params.get("order", "desc")
		date_from = request.query_params.get("date_from")
		date_to = request.query_params.get("date_to")
		timeframe = request.query_params.get("timeframe")

		# Build date filters
		date_filters = self._build_date_filters(date_from, date_to, timeframe)

		# The category's articles the caller may see (a visible subject, as
		# _visible_content_q defines it) inside the date filters. Authors are
		# listed, and counted, over these only, so an article carrying solely
		# hidden subjects neither lists its authors nor lifts anyone's count --
		# the same rule as the list's authors_count and top_authors.
		articles = Articles.objects.filter(
			categories=category,
			**{
				key.removeprefix("articles__"): value
				for key, value in date_filters.items()
			},
		)
		visible_q = _visible_content_q("", getattr(request, "visible_subject_ids", None))
		if visible_q is not None:
			articles = articles.filter(visible_q)

		# One subquery for the article ids, so the subject join's fan-out
		# stays inside it and the count below is one row per author-article.
		authors_queryset = (
			Authors.objects.filter(articles__in=articles.values("pk"))
			.annotate(category_articles_count=Count("articles", distinct=True))
			.filter(category_articles_count__gte=min_articles)
		)

		# Apply sorting
		if sort_by == "articles_count":
			order_prefix = "-" if order == "desc" else ""
			authors_queryset = authors_queryset.order_by(
				f"{order_prefix}category_articles_count", "author_id"
			)
		elif sort_by == "author_name":
			order_prefix = "-" if order == "desc" else ""
			authors_queryset = authors_queryset.order_by(
				f"{order_prefix}full_name", "author_id"
			)
		else:
			authors_queryset = authors_queryset.order_by(
				"-category_articles_count", "author_id"
			)

		# Paginate results
		page = self.paginate_queryset(authors_queryset)
		if page is not None:
			serializer = CategoryTopAuthorSerializer(page, many=True)
			return self.get_paginated_response(serializer.data)

		serializer = CategoryTopAuthorSerializer(authors_queryset, many=True)
		return Response(serializer.data)


###
# TRIALS
###

# Recruitment-availability rank for ?ordering=recruiting_first — "can a patient join
# this today?" order, NOT the alphabetical order of the TrialRecruitmentStatus enum
# values. A null recruitment_status_normalized is assigned the lowest-priority rank
# via the annotation's default= branch below (len(_RECRUITING_RANK), i.e. one past
# WITHDRAWN) — for ascending ?ordering=recruiting_first that sorts last, as intended;
# reversing with ?ordering=-recruiting_first reverses the whole scale, so null-status
# trials come first there, not last.
_RECRUITING_RANK = {
	TrialRecruitmentStatus.RECRUITING: 0,
	TrialRecruitmentStatus.ENROLLING_BY_INVITATION: 1,
	TrialRecruitmentStatus.NOT_YET_RECRUITING: 2,
	TrialRecruitmentStatus.ACTIVE_NOT_RECRUITING: 3,
	TrialRecruitmentStatus.SUSPENDED: 4,
	TrialRecruitmentStatus.NOT_RECRUITING: 5,
	TrialRecruitmentStatus.UNKNOWN: 6,
	TrialRecruitmentStatus.OTHER: 7,
	TrialRecruitmentStatus.COMPLETED: 8,
	TrialRecruitmentStatus.TERMINATED: 9,
	TrialRecruitmentStatus.WITHDRAWN: 10,
}


_TRIALS_ORDERING_PARAM = _ordering_param(
	["discovery_date", "published_date", "title", "trial_id", "last_updated", "recruiting_first"],
	"Sort field, prefix with `-` for descending. `recruiting_first` is a "
	"recruitment-availability rank (recruiting -> ... -> withdrawn), NOT "
	"alphabetical on recruitment_status_normalized. Null status sorts last for "
	"plain `recruiting_first` (ascending) but FIRST for `-recruiting_first` — "
	"the `-` reverses the whole scale, null included, it does not just reverse "
	"the named statuses. Ties break on -discovery_date automatically, in both "
	"directions.",
)


@extend_schema_view(
	list=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY,
		parameters=[_TRIALS_ORDERING_PARAM, _INCLUDE_PUBLIC_PARAM, _INCLUDE_PARAM],
	),
	retrieve=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY, parameters=[_INCLUDE_PARAM]
	),
)
class TrialViewSet(
	BulkExportThrottleMixin,
	CSVStreamingMixin,
	SubjectVisibilityMixin,
	CachedStatsActionMixin,
	viewsets.ReadOnlyModelViewSet,
):
	"""
	List all clinical trials by discovery date with comprehensive filtering options.
	CSV responses are automatically streamed for better performance with large datasets.

	Each trial lists the articles that mention it in `articles`, once per article, with `link_confirmed` (a person vouched for the link) and `link_type` (`manual`, `identifier` or `acronym`).

	# Core Query Parameters:
	- **trial_id** - filter by specific trial ID
	- **team_id** - filter by team ID
	- **site_id** - filter by Django Site ID; returns trials carrying a subject in that site's scope (see CustomSetting.scope_subjects)
	- **subject_id** - filter by subject ID
	- **subjects** - comma-separated list of subject IDs with AND semantics — returns only trials tagged with *all* listed subjects (e.g., `?subjects=1,2`)
	- **subjects_any** - comma-separated list of subject IDs with OR semantics — returns trials tagged with *any* of the listed subjects (e.g., `?subjects_any=1,2`)
	- **category_slug** - filter by category slug
	- **category_id** - filter by category ID
	- **category_modality** - filter by the intervention modality of the trial's categories; one of the `CategoryModality` values
	- **source_id** - filter by source ID
	- **status/recruitment_status** - filter by recruitment status
	- **search** - search in title, summary and scientific title (supports boolean operators, e.g. `a OR b`)
	- **title** - search only in the title field (case-insensitive substring)
	- **summary** - search only in the summary field (case-insensitive substring)
	- **page** - page number for pagination
	- **page_size** - items per page (max 100)
	- **all_results** - set to 'true' to bypass pagination and get all results (useful for CSV export)

	# Ordering:
	`?ordering=<field>` (prefix with `-` to reverse). Accepted values:
	- **discovery_date** - when Gregory first ingested the trial (default: `-discovery_date`, newest first)
	- **published_date** - registry publication date
	- **title**
	- **trial_id**
	- **last_updated**
	- **recruiting_first** - recruitment-availability order, NOT alphabetical on
	  `recruitment_status_normalized`: `recruiting` → `enrolling_by_invitation` →
	  `not_yet_recruiting` → `active_not_recruiting` → `suspended` →
	  `not_recruiting` → `unknown` → `other` → `completed` → `terminated` →
	  `withdrawn`, with null status last — that ordering is for plain
	  `?ordering=recruiting_first` (ascending); `?ordering=-recruiting_first`
	  reverses the whole scale, so null-status trials come first there instead.
	  Ties (many trials share a rank) are broken by `-discovery_date`
	  automatically, in both directions.

	Unrecognised `ordering` values are silently ignored (not rejected) — a DRF
	`OrderingFilter` default — so a typo or stale field name falls back to the
	default ordering rather than erroring.

	# Sites:
	Per-site rows (`TrialSite` — name/city/state/country/coordinates, sourced from CTIS
	retrieve enrichment and/or ClinicalTrials.gov) are **detail-only**: `trial_sites`
	appears on `GET /trials/{id}/` but never on the list/CSV/search responses (sites fan
	out, mean ~12/trial, so nesting them on every list row would bloat those responses for
	a field most callers don't need there). For a flat, filterable, paginated listing
	across many trials — e.g. to build a site-level pin map — use `GET /trials/sites/`
	instead, which accepts the same filters as this endpoint (team_id, subject_id,
	country, recruitment_status_normalized, …) plus `latitude__isnull`, and rejects
	`all_results=true` (it is not a bulk export). See TRIAL-GEOGRAPHY-PLAN.md PR G2/G3.

	# Stats Endpoint:
	`GET /trials/stats/` returns `total`, `no_status` (recruitment_status_normalized is
	null), one key per `TrialRecruitmentStatus` bucket — `not_yet_recruiting`, `recruiting`,
	`enrolling_by_invitation`, `active_not_recruiting`, `not_recruiting`, `suspended`,
	`completed`, `terminated`, `withdrawn`, `unknown`, `other` (always present, 0 when
	empty) — plus five facet breakdowns computed over the filtered queryset:
	- `by_subject` — `[{subject_id, subject_name, count}]`, distinct per trial,
	  restricted to subjects visible to the caller. Sums to `total`.
	- `by_phase` — `{phase_slug: count, ...}`, one key per `TrialPhase` value
	  (always present, 0 when empty) plus `no_phase` (raw `phase` was never set).
	  Sums to `total`.
	- `by_region` — `{region_slug: count, ...}`, one key per `TrialRegion` value
	  (always present, 0 when empty) plus `no_region` (`regions_normalized` is
	  null or empty). Does **not** sum to `total` — a trial spanning several
	  regions counts once per region.
	- `by_country` — `[{country: alpha2_or_null, count}]`, sorted by `-count`
	  then country code, zero-count countries omitted, a trailing
	  `{"country": null, ...}` entry for trials with no `TrialCountry` rows
	  (omitted when 0). Does **not** sum to `total` — multi-country trials count
	  once per country.
	- `by_year` — `[{year: int_or_null, count}]`, ascending by year, zero-count
	  years omitted, a trailing `{"year": null, ...}` entry for trials with no
	  `date_registration` (omitted when 0). Derived from `date_registration`
	  only (no `published_date` fallback). Sums to `total`.
	- `by_sponsor` — `[{sponsor_id, slug, name, sponsor_type, count}]`, top 25 by
	  count then sponsor name, over the canonical `Sponsor` entity a trial's raw
	  `primary_sponsor` resolves to (see docs/trials-field-normalization.md) —
	  excludes trials with no resolved sponsor yet, reported separately as the
	  sibling key `no_sponsor`. Does not sum to `total` once truncated to 25.
	- `by_sponsor_type` — `{sponsor_type_slug: count, ...}`, one key per
	  `SponsorType` value (always present, 0 when empty) plus `no_type`
	  (resolved sponsor, no sponsor_type derived yet) — excludes the same
	  null-FK group as `no_sponsor`.
	- `by_modality` — `{modality_slug: count, ...}`, one key per
	  `CategoryModality` value (always present, 0 when empty) plus
	  `no_modality`, over the trial's `categories.modality`. **Not** a
	  partition of `total` and **not** safe to sum: this joins an M2M, so a
	  trial carrying two categories of different modalities is counted once
	  *per modality*. `no_modality` also conflates two different things —
	  "trial has no category at all" (most trials; categories are a curated
	  lens over a small subset) and "trial has a category that isn't
	  curated with a modality yet" — deliberately, to avoid the extra query
	  cost of splitting them out as separate keys; use `?category_slug=` when
	  the distinction matters.
	- `by_study_type` — `{study_type_slug: count, ...}`, one key per
	  `TrialStudyType` value (always present, 0 when empty) plus
	  `no_study_type`. `no_study_type` is large (~13.2k globally) because most
	  of it is legacy rows with no `source_register` at all, not a
	  normalization gap — see docs/trials-field-normalization.md.
	- `by_sex` — `{sex_slug: count, ...}`, one key per `TrialSexEligibility`
	  value (always present, 0 when empty) plus `no_sex_data`. `no_sex_data`
	  is large (~46% of trials globally) because it includes the legacy
	  `source_register IS NULL` population that also lacks sponsors and
	  countries — same caveat as `no_modality`/`no_sponsor`. See
	  docs/trials-field-normalization.md and
	  INCLUSION-GENDER-NORMALIZATION-PLAN.md.

	Recruitment-status buckets and `by_phase`/`by_region`/`by_country`/`by_study_type`/`by_sex` are counted on the
	`*_normalized` canonical vocabularies (same as their respective filters), not on the
	raw registry strings — see docs/trials-field-normalization.md. It accepts the
	same query parameters as the list endpoint, so e.g.
	`/trials/stats/?team_id=1&recruitment_status_normalized=recruiting` scopes the totals
	exactly like the equivalent list request — including composition across facets, e.g.
	`/trials/stats/?phase_normalized=phase_3` makes `by_country` the phase-3 × country
	slice of the matrix. Results are cached server-side for
	STATS_CACHE_TTL seconds (default 600). **Breaking change:** the `stats` block that used
	to be embedded in every paginated list response has moved here — list responses no
	longer include it, and clients that relied on `response.data["stats"]` must call
	`/trials/stats/` instead.

	# Registry Identifier Parameters:
	Each accepts one or more comma-separated values and returns trials matching *any* of them
	(case-insensitive). Combine with other filters (team, subject, status) as usual.
	- **identifiers** - mixed list matched across all registry keys at once (NCT/EudraCT/EUCT/EUCTR/CTIS),
	  e.g. `?identifiers=NCT02521311,2020-001234-12`. Acronyms are excluded (not unique) — use `acronym` for those.
	- **nct** - ClinicalTrials.gov NCT id(s), e.g. `?nct=NCT02521311,NCT06065670`
	- **eudract** - EudraCT number(s)
	- **euct** - EU CT / EUCTR number(s) (matches either `euct` or `euctr` keys)
	- **ctis** - CTIS number(s)
	- **acronym** - trial acronym(s), exact match, e.g. `?acronym=ReCOVER,MODIF-MS`
	- **acronym_contains** - case-insensitive substring of the acronym (single value, not comma-separated), e.g. `?acronym_contains=prom`

	# Trial-Specific Parameters:
	- **internal_number** - filter by WHO internal number
	- **phase** - raw-text contains filter on the registry's own phase string (Phase I, II, III, etc.) — free text, so it silently misses spelling/format variants (e.g. "Phase III" vs "Phase 3")
	- **phase_normalized** - exact match against the canonical phase; one of: early_phase_1, phase_1, phase_1_2, phase_2, phase_2_3, phase_3, phase_3_4, phase_4, post_market, not_applicable, other
	- **status** / **recruitment_status** - raw-text `iexact` filters against the registry's own recruitment-status string (e.g. "Recruiting", "RECRUITING", "recruiting" all match each other, but "Not Recruiting" does not match "not_yet_recruiting") — free text, so it silently misses spelling/format variants across registries
	- **recruitment_status_normalized** - exact match against the canonical recruitment status; one of: not_yet_recruiting, recruiting, enrolling_by_invitation, active_not_recruiting, not_recruiting, suspended, completed, terminated, withdrawn, unknown, other
	- **study_type** - legacy free-text case-insensitive substring (`icontains`) filter on the raw registry study-type string — it can both overmatch and undermatch across registries (e.g. matches "Interventional clinical trial of medicinal product" but misses "Intervention"); prefer **study_type_normalized** below
	- **study_type_normalized** - exact match against the canonical study type; one of: interventional, observational, expanded_access, basic_science, other
	- **primary_sponsor** - legacy free-text `icontains` filter on the raw registry sponsor string — silently misses spelling/duplicate variants across registries; prefer **sponsor_id**/**sponsor_slug** below (same legacy treatment as `phase` vs `phase_normalized`)
	- **sponsor_id** - exact match against a canonical sponsor's id (see `/sponsors/`)
	- **sponsor_slug** - exact match against a canonical sponsor's slug (see `/sponsors/`)
	- **source_register** - filter by source registry
	- **countries** - raw-text `icontains` filter on the registry's own countries string — free text, so it silently misses spelling/format variants across registries (see **country** below for the normalized equivalent)
	- **country** - match against one or more normalized country codes (ISO 3166-1 alpha-2), comma-separated, OR semantics (e.g. `?country=DE` or `?country=DE,FR`), derived from every source's raw country data — see docs/trials-field-normalization.md
	- **region** - exact match against a normalized region derived from the trial's countries; one of: africa, asia, europe, north_america, south_america, oceania (e.g. `?region=europe`)

	# Medical/Research Parameters:
	- **condition** - filter by medical condition
	- **intervention** - filter by intervention type
	- **therapeutic_areas** - filter by therapeutic areas
	- **inclusion_agemin/agemax** - filter by age inclusion criteria
	- **inclusion_gender_normalized** - exact match against canonical sex eligibility; one of: all, female, male. Replaces the removed legacy `inclusion_gender` substring filter, which returned confidently wrong results (`?inclusion_gender=Female` matched "Female, Male", a both-sexes trial) — see docs/trials-field-normalization.md. **Breaking change (2026-07-20):** `?inclusion_gender=...` is no longer a recognised parameter and is silently ignored (unfiltered results), not rejected.

	# Results Parameters:
	- **has_results** - `true`/`false`; a trial counts as having results when any of `results_posted`, results completion date, results link, or results-available = "Yes" is set
	- **has_takeaways** - true/false: whether the caller's own organisation has written takeaways for the trial
	- **include** - `editorial` adds an `editorial` list (the caller's organisation's `takeaways` and `summary_plain_english`); JSON only

	# Date Range Parameters:
	Filter by trial registration date (the date the trial was first registered with its registry).
	Both parameters are optional and can be used independently or together.
	Invalid or non-ISO-8601 dates return **400 Bad Request**.
	- **date_registration_after** - trials registered on or after this date (YYYY-MM-DD, inclusive)
	- **date_registration_before** - trials registered on or before this date (YYYY-MM-DD, inclusive)
	- **discovery_date_after** / **discovery_date_before** - trials Gregory first found in this window: a date (YYYY-MM-DD) or an ISO 8601 datetime, inclusive; a date `_before` includes the whole day

	# Examples:
	- All trials as CSV: `/trials/?format=csv&all_results=true`
	- Multi-subject OR: `/trials/?subjects_any=1,2`
	- Filtered trials: `/trials/?team_id=1&status=Recruiting&format=csv&all_results=true`
	- Trials with results posted: `/trials/?has_results=true`
	- Trials registered in 2019–2022: `/trials/?date_registration_after=2019-01-01&date_registration_before=2022-12-31`
	- Phase III trials registered since 2020: `/trials/?phase_normalized=phase_3&date_registration_after=2020-01-01`
	- Date range + subject + CSV: `/trials/?team_id=1&subjects=1&date_registration_after=2019-01-01&date_registration_before=2022-12-31&format=csv&all_results=true`
	"""

	queryset = Trials.objects.all().order_by("-discovery_date")
	serializer_class = TrialSerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	pagination_class = FlexiblePagination
	# `search` is handled solely by TrialFilter.filter_search (boolean parser);
	# DRF's SearchFilter is omitted to avoid double-filtering ?search=. See ArticleViewSet.
	filter_backends = [
		django_filters.DjangoFilterBackend,
		filters.OrderingFilter,
	]
	filterset_class = TrialFilter

	def _ordering_requests_recruiting_first(self):
		"""True when the ``ordering`` query param's terms include ``recruiting_first``
		(either direction). Used to annotate it on the stats action too — see
		get_queryset() below."""
		ordering_param = self.request.query_params.get("ordering", "")
		return any(
			term.strip().lstrip("-") == "recruiting_first"
			for term in ordering_param.split(",")
		)

	def get_queryset(self):
		"""Prefetch the caller's TrialOrgContent to avoid N+1 on list responses.

		Only when ``?include=editorial`` was requested: attach the rows of the
		caller's editorial orgs (see api/editorial.py) as
		``_prefetched_org_contents`` so the serializer's ``editorial`` field
		costs no query per trial. Default requests skip the prefetch.
		"""
		# Prefetch m2m/reverse-FK relations the serializer reads (sources, categories,
		# article_references, trial_countries) so list/CSV-export responses don't issue one
		# query per trial. trial_countries backs the "trial_countries" and
		# "countries_normalized" serializer fields — see
		# docs/trials-field-normalization.md.
		qs = (
			super()
			.get_queryset()
			.select_related("primary_sponsor_normalized")
			.prefetch_related(
				"sources",
				"categories",
				# Scoped to visible_subject_ids, not a plain
				# "article_references__article" string lookup: an
				# unfiltered prefetch would let TrialSerializer.get_articles()
				# disclose a hidden article's id/title/summary/link through an
				# otherwise-visible trial. See
				# visible_article_references_queryset's docstring (PR #863
				# review finding 2).
				Prefetch(
					"article_references",
					queryset=visible_article_references_queryset(
						getattr(self.request, "visible_subject_ids", None)
					),
				),
				"trial_countries",
				# TrialSerializer exposes nested subjects (added for site-scoped
				# visibility, so a caller can check a trial's scope without a
				# second request). select_related("team") is not optional:
				# SubjectsSerializer.team_id uses source="team.id", so a plain
				# M2M prefetch still dereferences team once per nested subject.
				# ArticleViewSet does exactly this for the same reason.
				Prefetch("subjects", queryset=Subject.objects.select_related("team")),
			)
		)
		# trial_sites backs TrialDetailSerializer's "trial_sites" field, used only on
		# the retrieve action (see get_serializer_class) — prefetching it on every
		# list row would cost a query per page for a field list responses never
		# render. See TRIAL-GEOGRAPHY-PLAN.md PR G3.
		if self.action == "retrieve":
			qs = qs.prefetch_related(
				"trial_sites",
				# Scoped like article_references above: a trial on a site
				# without patents_enabled must show no patent links, and a
				# link to a patent the caller cannot see must not disclose it.
				# See api/patent_links.py.
				Prefetch(
					"patent_links",
					queryset=visible_patent_trial_links_queryset(
						self.request
					)
					.select_related("patent")
					.order_by("patent_id"),
					to_attr="_visible_patent_links",
				),
			)
		if editorial_requested(self.request):
			qs = qs.prefetch_related(
				Prefetch(
					"org_contents",
					queryset=TrialOrgContent.objects.filter(
						organization_id__in=editorial_org_ids(self.request)
					),
					to_attr="_prefetched_org_contents",
				)
			)
		# Backs ?ordering=recruiting_first (see _RECRUITING_RANK above). Skipped for
		# the stats action unless explicitly requested there too: build_stats_payload's
		# facet aggregations call .order_by() to clear ordering, so annotating
		# unconditionally would be pure overhead on that path — but /trials/stats/
		# also runs filter_queryset(get_queryset()) before build_stats_payload (see
		# CachedStatsActionMixin._stats_response), so a stats request that does pass
		# ?ordering=recruiting_first must still see the annotation, or OrderingFilter
		# 500s trying to order_by a field the queryset doesn't have.
		if self.action != "stats" or self._ordering_requests_recruiting_first():
			qs = qs.annotate(
				recruiting_first=Case(
					*[
						When(recruitment_status_normalized=status, then=Value(rank))
						for status, rank in _RECRUITING_RANK.items()
					],
					default=Value(len(_RECRUITING_RANK)),
					output_field=IntegerField(),
				)
			)
		return qs

	def get_serializer_class(self):
		"""TrialDetailSerializer (adds ``trial_sites``) only for the single-trial
		retrieve response; the list/CSV/search paths keep the lighter
		TrialSerializer. See TRIAL-GEOGRAPHY-PLAN.md PR G3."""
		if self.action == "retrieve":
			return TrialDetailSerializer
		return TrialSerializer

	ordering_fields = [
		"discovery_date",
		"published_date",
		"title",
		"trial_id",
		"last_updated",
		"recruiting_first",
	]
	ordering = ["-discovery_date"]

	def filter_queryset(self, queryset):
		"""Append ``-discovery_date`` as a tiebreaker whenever ``recruiting_first``
		is the requested ordering. Many trials share a rank (see _RECRUITING_RANK
		above), so ``ordering=recruiting_first`` alone gives an unstable page order
		across requests — a pagination-correctness bug, not cosmetics.
		"""
		queryset = super().filter_queryset(queryset)
		ordering_param = self.request.query_params.get("ordering", "")
		primary_term = ordering_param.split(",")[0].strip()
		if primary_term.lstrip("-") == "recruiting_first":
			queryset = queryset.order_by(primary_term, "-discovery_date")
		return queryset

	stats_cache_prefix = "trials_stats"

	@extend_schema(responses=TrialsStatsSerializer, auth=_OPTIONAL_API_KEY_SECURITY)
	@action(detail=False, methods=["get"], url_path="stats")
	def stats(self, request):
		"""Recruitment-status totals (by ``recruitment_status_normalized``) over the
		filtered queryset.

		Accepts the same query parameters as the list endpoint (team_id,
		subject_id, recruitment_status_normalized, search, registry identifiers, …)
		and the same org-visibility scoping, so the totals always match what the
		equivalent list request would return. Cached server-side; see
		``CachedStatsActionMixin``.
		"""
		return self._stats_response(request)

	@extend_schema(
		parameters=[
			OpenApiParameter(
				"latitude__isnull",
				OpenApiTypes.BOOL,
				OpenApiParameter.QUERY,
				description=(
					"Narrow to sites without coordinates (true/1/yes) or with a pin "
					"(false/0/no). Any other value is rejected (400)."
				),
			),
		],
		responses={200: TrialSiteRowSerializer(many=True), 400: ErrorResponseSerializer},
		auth=_OPTIONAL_API_KEY_SECURITY,
	)
	@action(detail=False, methods=["get"], url_path="sites")
	def sites(self, request):
		"""Flat, paginated listing of TrialSite rows across the filtered trial set —
		accepts the same query parameters as the list endpoint (team_id,
		subject_id, country, recruitment_status_normalized, …), so the map reuses
		the same filter rail. Rows are ``{trial_id, name, city, country, latitude,
		longitude}`` — no per-trial nesting; see TrialDetailSerializer for that.

		``?all_results=true`` is rejected (400): unlike ``/trials/``, this endpoint
		is never a bulk export — at mean ~12 sites/trial an unfiltered request over
		a several-thousand-trial subject would be tens of thousands of rows.
		``?latitude__isnull=true`` (or ``1``/``yes``) narrows to sites without
		coordinates (all CTIS sites, currently — see TRIAL-GEOGRAPHY-PLAN.md PR
		G2); ``=false`` (or ``0``/``no``) narrows to sites with a pin. Any other
		value is rejected (400).
		"""
		if request_bypasses_pagination(request):
			raise ValidationError(
				"all_results is not supported on /trials/sites/ — this endpoint is "
				"not a bulk export. Use page/page_size instead."
			)

		trials_qs = self.filter_queryset(self.get_queryset())
		sites_qs = TrialSite.objects.filter(trial__in=trials_qs)

		latitude_isnull = request.query_params.get("latitude__isnull")
		if latitude_isnull is not None:
			normalized = latitude_isnull.strip().lower()
			if normalized in ("true", "1", "yes"):
				sites_qs = sites_qs.filter(latitude__isnull=True)
			elif normalized in ("false", "0", "no"):
				sites_qs = sites_qs.filter(latitude__isnull=False)
			else:
				raise ValidationError(
					f"latitude__isnull must be true/false (or 1/0, yes/no); "
					f"got {latitude_isnull!r}."
				)

		sites_qs = sites_qs.order_by("trial_id", "pk").values(
			"trial_id", "name", "city", "country", "latitude", "longitude"
		)

		paginator = TrialSitePagination()
		page = paginator.paginate_queryset(sites_qs, request, view=self)
		if page is not None:
			return paginator.get_paginated_response(list(page))
		return Response(list(sites_qs))

	def build_stats_payload(self, filtered_qs):
		# Single aggregation query — clear ordering to prevent GROUP BY pollution.
		# distinct=True guards against double-counting a trial visible under two teams.
		# Aggregates on recruitment_status_normalized (not the raw recruitment_status
		# column): the raw column has dozens of per-registry spellings, so grouping on
		# it directly would require re-deriving the same mapping trial_field_normalizers
		# already owns. See docs/trials-field-normalization.md.
		status_counts = {
			item["recruitment_status_normalized"]: item["count"]
			for item in filtered_qs.order_by()
			.values("recruitment_status_normalized")
			.annotate(count=Count("trial_id", distinct=True))
		}

		# Every canonical key is emitted even when its count is 0, so the frontend gets
		# a stable shape. Iterate the enum rather than hardcoding the key list here —
		# a bucket added to TrialRecruitmentStatus is picked up automatically.
		payload = {
			"total": sum(status_counts.values()),
			"no_status": status_counts.get(None, 0),
		}
		for value in TrialRecruitmentStatus.values:
			payload[value] = status_counts.get(value, 0)
		payload["by_subject"] = self._by_subject_counts(filtered_qs)
		payload["by_phase"] = self._by_phase_counts(filtered_qs)
		payload["by_region"] = self._by_region_counts(filtered_qs)
		payload["by_country"] = self._by_country_counts(filtered_qs)
		payload["by_year"] = self._by_year_counts(filtered_qs)
		payload["by_sponsor"] = self._by_sponsor_counts(filtered_qs)
		payload["no_sponsor"] = self._no_sponsor_count(filtered_qs)
		payload["by_sponsor_type"] = self._by_sponsor_type_counts(filtered_qs)
		payload["by_modality"] = self._by_modality_counts(filtered_qs)
		payload["by_study_type"] = self._by_study_type_counts(filtered_qs)
		payload["by_sex"] = self._by_sex_counts(filtered_qs)
		return payload

	# Phase, region, country, and year are trial-intrinsic (not org-owned data like
	# subjects), so unlike _by_subject_counts these facets need no visible_org_ids
	# filtering — every trial in filtered_qs is already scoped to what the caller
	# may see.

	def _by_phase_counts(self, filtered_qs):
		"""``{phase_slug: count, ..., "no_phase": count}`` over *filtered_qs*."""
		counts = {
			row["phase_normalized"]: row["count"]
			for row in filtered_qs.order_by()
			.values("phase_normalized")
			.annotate(count=Count("trial_id", distinct=True))
		}
		payload = {value: counts.get(value, 0) for value in TrialPhase.values}
		payload["no_phase"] = counts.get(None, 0)
		return payload

	def _by_study_type_counts(self, filtered_qs):
		"""``{study_type_slug: count, ..., "no_study_type": count}`` over *filtered_qs*.

		``no_study_type`` is large (~13.2k globally, 2026-07-20) because most of it is
		legacy rows with no ``source_register`` at all, not a normalization gap — see
		docs/trials-field-normalization.md.
		"""
		counts = {
			row["study_type_normalized"]: row["count"]
			for row in filtered_qs.order_by()
			.values("study_type_normalized")
			.annotate(count=Count("trial_id", distinct=True))
		}
		payload = {value: counts.get(value, 0) for value in TrialStudyType.values}
		payload["no_study_type"] = counts.get(None, 0)
		return payload

	def _by_sex_counts(self, filtered_qs):
		"""``{sex_slug: count, ..., "no_sex_data": count}`` over *filtered_qs*.

		``no_sex_data`` is large (~46% of trials globally, 2026-07-20) because it includes
		the legacy ``source_register IS NULL`` population that also lacks sponsors and
		countries, not a normalization gap — see docs/trials-field-normalization.md.
		"""
		counts = {
			row["inclusion_gender_normalized"]: row["count"]
			for row in filtered_qs.order_by()
			.values("inclusion_gender_normalized")
			.annotate(count=Count("trial_id", distinct=True))
		}
		payload = {value: counts.get(value, 0) for value in TrialSexEligibility.values}
		payload["no_sex_data"] = counts.get(None, 0)
		return payload

	def _by_region_counts(self, filtered_qs):
		"""``{region_slug: count, ..., "no_region": count}`` over *filtered_qs*.

		``regions_normalized`` is a JSONField array with no clean ORM GROUP BY
		over array elements, so this runs one containment-filtered count per
		region (7 indexed queries) rather than a single aggregation — acceptable
		since the response sits behind the stats cache.
		"""
		base = filtered_qs.order_by()
		payload = {
			value: base.filter(regions_normalized__contains=[value]).aggregate(
				count=Count("trial_id", distinct=True)
			)["count"]
			for value in TrialRegion.values
		}
		payload["no_region"] = base.filter(
			Q(regions_normalized__isnull=True) | Q(regions_normalized=[])
		).aggregate(count=Count("trial_id", distinct=True))["count"]
		return payload

	def _by_country_counts(self, filtered_qs):
		"""``[{"country": alpha2_or_None, "count": n}, ...]`` over *filtered_qs*,
		sorted by ``-count`` then country code, zero-count countries omitted, the
		null (no ``TrialCountry`` rows) entry last when present.
		"""
		rows = (
			filtered_qs.order_by()
			.values("trial_countries__country")
			.annotate(count=Count("trial_id", distinct=True))
			.order_by("-count", "trial_countries__country")
		)
		result = []
		null_entry = None
		for row in rows:
			code = row["trial_countries__country"]
			if code:
				result.append({"country": code, "count": row["count"]})
			else:
				null_entry = {"country": None, "count": row["count"]}
		if null_entry:
			result.append(null_entry)
		return result

	def _by_year_counts(self, filtered_qs):
		"""``[{"year": int_or_None, "count": n}, ...]`` over *filtered_qs*, from
		``date_registration`` only (no ``published_date`` fallback), ascending,
		zero-count years omitted, the null-registration entry last when present.
		"""
		rows = (
			filtered_qs.order_by()
			.annotate(registration_year=ExtractYear("date_registration"))
			.values("registration_year")
			.annotate(count=Count("trial_id", distinct=True))
			.order_by("registration_year")
		)
		result = []
		null_entry = None
		for row in rows:
			year = row["registration_year"]
			if year is None:
				null_entry = {"year": None, "count": row["count"]}
			else:
				result.append({"year": year, "count": row["count"]})
		if null_entry:
			result.append(null_entry)
		return result

	def _by_sponsor_counts(self, filtered_qs):
		"""Top 25 ``[{"sponsor_id", "slug", "name", "sponsor_type", "count"}]`` over
		*filtered_qs*, sorted ``-count`` then sponsor name, excluding the null-FK
		group (reported separately by ``_no_sponsor_count``). Sponsors are trial-
		intrinsic (not org-owned), so no visible_org_ids filtering is needed here —
		same reasoning as _by_phase_counts/_by_region_counts/_by_country_counts.
		"""
		rows = (
			filtered_qs.order_by()
			.exclude(primary_sponsor_normalized__isnull=True)
			.values(
				"primary_sponsor_normalized_id",
				"primary_sponsor_normalized__slug",
				"primary_sponsor_normalized__name",
				"primary_sponsor_normalized__sponsor_type",
			)
			.annotate(count=Count("trial_id", distinct=True))
			.order_by("-count", "primary_sponsor_normalized__name")[:25]
		)
		return [
			{
				"sponsor_id": row["primary_sponsor_normalized_id"],
				"slug": row["primary_sponsor_normalized__slug"],
				"name": row["primary_sponsor_normalized__name"],
				"sponsor_type": row["primary_sponsor_normalized__sponsor_type"],
				"count": row["count"],
			}
			for row in rows
		]

	def _no_sponsor_count(self, filtered_qs):
		"""Count of trials whose raw ``primary_sponsor`` hasn't resolved to a
		canonical Sponsor yet (null FK) — the sibling of ``by_sponsor``."""
		return (
			filtered_qs.order_by()
			.filter(primary_sponsor_normalized__isnull=True)
			.aggregate(count=Count("trial_id", distinct=True))["count"]
		)

	def _by_sponsor_type_counts(self, filtered_qs):
		"""``{sponsor_type_slug: count, ..., "no_type": count}`` over *filtered_qs*,
		excluding trials with no resolved sponsor (already reported as
		``no_sponsor`` — a trial can't be untyped and unresolved at once here).
		"""
		counts = {
			row["primary_sponsor_normalized__sponsor_type"]: row["count"]
			for row in filtered_qs.order_by()
			.exclude(primary_sponsor_normalized__isnull=True)
			.values("primary_sponsor_normalized__sponsor_type")
			.annotate(count=Count("trial_id", distinct=True))
		}
		payload = {value: counts.get(value, 0) for value in SponsorType.values}
		payload["no_type"] = counts.get(None, 0)
		return payload

	def _by_modality_counts(self, filtered_qs):
		"""``{modality_slug: count, ..., "no_modality": count}`` over *filtered_qs*.

		Joins the ``categories`` M2M, so unlike most facets here this one is
		neither a partition of ``total`` nor safe to sum: a trial in two categories
		of different modalities is counted once *per modality* it carries (this is
		intentional — see the facet test asserting it explicitly). And
		``no_modality`` conflates two different situations a caller may want to
		tell apart — a trial with no category at all (the large majority, since
		categories are a curated lens over a small subset of trials), and a trial
		whose category exists but hasn't been curated with a modality yet —
		deliberately, to avoid the extra query cost of splitting them; use
		``?category_slug=`` filtering when the distinction matters.
		"""
		counts = {
			row["categories__modality"]: row["count"]
			for row in filtered_qs.order_by()
			.values("categories__modality")
			.annotate(count=Count("trial_id", distinct=True))
		}
		payload = {value: counts.get(value, 0) for value in CategoryModality.values}
		payload["no_modality"] = counts.get(None, 0)
		return payload


###
# SPONSORS
###

_SPONSORS_ORDERING_PARAM = _ordering_param(
	["name", "trials_count"],
	"Sort field, prefix with `-` for descending (default: name).",
)


@extend_schema_view(
	list=extend_schema(parameters=[_SPONSORS_ORDERING_PARAM]),
)

class SponsorViewSet(viewsets.ReadOnlyModelViewSet):
	"""
	List canonical sponsor entities (deduplicated trial sponsors — see
	docs/trials-field-normalization.md).

	A Sponsor carries no subject of its own; it reaches content only through
	the trials that name it. So it is scoped to "has at least one trial in the
	caller's scope" rather than by a field on the row — an Exists() over
	Trials.primary_sponsor_normalized. Without that, a sponsor's existence
	(and its name) would disclose that some trial the caller cannot read
	exists, which is the thing subject scoping is for.

	It carried no scoping at all before Phase 4 of site-scoped API visibility,
	on the grounds that sponsors are global. That was defensible while
	visibility was organisation-keyed and every caller effectively saw the same
	trials; it stops being defensible with two tenants.

	Measured after the 2026-09-10 orphan-sponsor prune: scoping hides 59 of
	4,686 (1.3%), all Dihydroartemisinin (subject 15, internal research in no
	site's scope) — the intended exclusion. Before that prune it looked like
	43%, but 3,406 of those sponsors referenced no trial at all and were
	debris left behind by the PROTECT FK when their trials were deleted.

	# Query Parameters:
	- **search** - search by sponsor name
	- **sponsor_type** - filter by sponsor type; one of: industry,
	  academic_medical, government, nonprofit, other
	- **subject_id** - restrict to sponsors with >=1 trial in this subject
	- **subjects_any** - comma-separated subject IDs, OR semantics
	- **include_patent_applicants** - `true` also lists sponsors that appear only
	  as applicants on patent families in the caller's patent scope (sites with
	  `patents_enabled` on); off by default
	- **ordering** - 'name' (default) or 'trials_count' (add '-' for reverse)
	- **page_size** - items per page (max 100)

	Each row carries `trials_count` and `patents_count`, both scoped to what
	the caller may see. `patents_count` counts patent families the sponsor
	applied for within the caller's patent scope (0 for a caller whose sites do
	not show patents).

	# Examples:
	- Filter by type: `/sponsors/?sponsor_type=industry`
	- Search by name: `/sponsors/?search=novartis`
	- Most-trials first: `/sponsors/?ordering=-trials_count`
	- Sponsors active in a subject: `/sponsors/?subject_id=1`
	- Sponsors active in either subject: `/sponsors/?subjects_any=1,2`
	"""

	queryset = Sponsor.objects.all().order_by("name")
	serializer_class = SponsorSerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	pagination_class = FlexiblePagination
	filter_backends = [
		django_filters.DjangoFilterBackend,
		filters.SearchFilter,
		filters.OrderingFilter,
	]
	filterset_class = SponsorFilter
	search_fields = ["name"]
	ordering_fields = ["name", "trials_count"]
	ordering = ["name"]

	def get_queryset(self):
		qs = super().get_queryset()
		visible = getattr(self.request, "visible_subject_ids", None)
		visible_patents = getattr(self.request, "visible_patent_subject_ids", None)
		if visible_patents is not None and not visible_patents:
			# No site this caller reaches shows patents: the count is 0 for
			# every row, so don't pay for a subquery per sponsor to learn
			# that. Costs the one query that resolves the patent scope.
			patents_count = Value(0, output_field=IntegerField())
			visible_patents = frozenset()
		else:
			# A correlated count, not a second Count() join next to
			# trials_count's: two multi-valued joins in one query is the cross
			# product that _category_through_count_subquery warns about.
			patents_applied = PatentApplicant.objects.filter(sponsor=OuterRef("pk"))
			if visible_patents is not None:
				patents_applied = patents_applied.filter(
					Exists(
						Patents.objects.filter(
							pk=OuterRef("patent_id"), subjects__in=visible_patents
						)
					)
				)
			patents_count = Coalesce(
				Subquery(
					patents_applied.order_by()
					.values("sponsor")
					.annotate(c=Count("patent", distinct=True))
					.values("c"),
					output_field=IntegerField(),
				),
				0,
			)
		if visible is None:
			# No middleware (management command, some tests) -- no scoping,
			# matching every other viewset's fallback.
			return qs.annotate(
				trials_count=Count("trials", distinct=True),
				patents_count=patents_count,
			)

		# Exists() over Trials rather than a join + distinct on the outer
		# query: a sponsor with many in-scope trials must appear once, and
		# the paginator's COUNT(*) must not have to DISTINCT every column.
		has_a_trial_in_scope = Trials.objects.filter(
			primary_sponsor_normalized=OuterRef("pk"), subjects__in=visible
		)
		# trials_count is scoped too, and that is not cosmetic: an unscoped
		# count on a visible sponsor would disclose how many trials the caller
		# cannot read, and it is an orderable field (?ordering=-trials_count),
		# so the ranking itself would leak the same information.
		in_scope = Exists(has_a_trial_in_scope)
		if flag_requested(self.request, "include_patent_applicants"):
			# Also sponsors that only ever applied for patents in scope. Same
			# Exists() shape, OR-ed in, so a sponsor still appears once.
			# With an empty patent scope there is nothing to add.
			if visible_patents is None or visible_patents:
				applied_in_scope = PatentApplicant.objects.filter(sponsor=OuterRef("pk"))
				if visible_patents is not None:
					applied_in_scope = applied_in_scope.filter(
						Exists(
							Patents.objects.filter(
								pk=OuterRef("patent_id"), subjects__in=visible_patents
							)
						)
					)
				in_scope = in_scope | Exists(applied_in_scope)
		return qs.filter(in_scope).annotate(
			trials_count=Count(
				"trials",
				filter=Q(trials__subjects__in=visible),
				distinct=True,
			),
			patents_count=patents_count,
		)


###
# PATENTS
###


class PatentOrderingFilter(NullsLastOrderingFilter):
	"""Ordering for ``/patents/``: dates sort NULLS LAST in both directions, and
	``-patent_id`` is appended as a tiebreaker. Many families share a date (or
	have none), so without it a page boundary can repeat or skip a family
	between requests."""

	nulls_last_fields = frozenset({"earliest_priority_date", "earliest_publication_date"})

	def filter_queryset(self, request, queryset, view):
		queryset = super().filter_queryset(request, queryset, view)
		return queryset.order_by(*queryset.query.order_by, "-patent_id")


_PATENTS_ORDERING_PARAM = _ordering_param(
	["earliest_priority_date", "earliest_publication_date", "discovery_date", "last_updated"],
	"Sort field, prefix with `-` for descending (default `-discovery_date`). "
	"Families without the date always sort last, in both directions. Ties "
	"break on `-patent_id`.",
)

_PATENT_EDITORIAL_TEXT = (
	"`editorial` adds an `editorial` list of the caller's own sites' "
	"`takeaways` and `summary_plain_english` (one entry per site, as on "
	"articles; see docs/03-api-and-rss-feeds.md)"
)

_PATENT_LIST_INCLUDE_PARAM = OpenApiParameter(
	"include",
	OpenApiTypes.STR,
	OpenApiParameter.QUERY,
	enum=["editorial"],
	description=(
		"Opt in to extra content. Comma-separated; " + _PATENT_EDITORIAL_TEXT + ". "
		"`claims` is detail-only and ignored here. Unknown values return 400."
	),
)

_PATENT_INCLUDE_PARAM = OpenApiParameter(
	"include",
	OpenApiTypes.STR,
	OpenApiParameter.QUERY,
	enum=["claims", "editorial"],
	description=(
		"Opt in to extra content. Comma-separated. `claims` adds the family's "
		"full `claims` text (it averages ~12,000 characters and can run past "
		"200,000, so it is never in the default response and not available on "
		"the list); " + _PATENT_EDITORIAL_TEXT + ". Unknown values return 400."
	),
)


@extend_schema_view(
	list=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY,
		parameters=[
			_PATENTS_ORDERING_PARAM,
			_INCLUDE_PUBLIC_PARAM,
			_PATENT_LIST_INCLUDE_PARAM,
		],
	),
	retrieve=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY,
		parameters=[_PATENT_INCLUDE_PARAM, _INCLUDE_PUBLIC_PARAM],
	),
)
class PatentViewSet(
	SubjectVisibilityMixin,
	CachedStatsActionMixin,
	viewsets.ReadOnlyModelViewSet,
):
	"""
	List patent families (one DOCDB simple family per record), newest discovery first.

	Patents are only visible through sites that have **patents_enabled** on
	(`CustomSetting.patents_enabled`, off by default). A caller whose sites do
	not show patents gets an empty list, and a 404 on a single record.

	Every record's `link` points to its Espacenet page. Showing where the data
	comes from is a condition of the EPO OPS licence it is fetched under, so
	keep the link wherever you display a patent.

	There is no CSV export and no `all_results`: the licence rules out bulk
	export of records. `?format=csv` is not a supported format here, and
	`?all_results=true` is ignored (you get an ordinary page). Page with
	`page` / `page_size` (max 100).

	# Query Parameters:
	- **search** - boolean search over title and summary (bare terms AND-ed; uppercase `OR`/`NOT`; `"quoted phrases"`). Claims are not searched
	- **title** - case-insensitive substring of the title only
	- **summary** - case-insensitive substring of the summary only
	- **subject_id** - filter by subject ID
	- **site_id** - filter by Django Site ID; patents carrying a subject in that site's scope. A site with `patents_enabled` off returns nothing
	- **category_id** / **category_slug** - filter by category
	- **category_modality** - filter by the intervention modality of the patent's categories; one of the `CategoryModality` values
	- **applicant_sponsor_id** / **applicant_sponsor_slug** - patents with an applicant linked to that sponsor (see `/sponsors/`)
	- **applicant** - case-insensitive substring of an applicant's published name; for applicants not linked to a sponsor
	- **priority_date_after** / **priority_date_before** - earliest priority date, inclusive, `YYYY-MM-DD` (invalid dates return 400)
	- **publication_date_after** / **publication_date_before** - earliest publication date, inclusive
	- **discovery_date_after** / **discovery_date_before** - when Gregory imported the family (a date or an ISO 8601 datetime, inclusive); backfills make this "imported", not "new"
	- **has_grant** - `true`/`false`; a heuristic on kind codes, not legal status
	- **cpc** - CPC class prefix match against any of the family's classes; comma-separated, OR (`?cpc=A61K31,A61P25/28`)
	- **publication_number** - any member publication, in any common format (`EP4123456A1`, `EP 4123456 A1`, `EP-4123456-A1`); without a kind code (`EP4123456`) it matches every kind. Comma-separated, OR
	- **family_id** - exact DOCDB family id
	- **has_trial_link** - `true`/`false`; at least one visible, unsuppressed link to a clinical trial
	- **include_subject_links** - `true` also counts and shows links that rest on a shared subject only (see below)
	- **include** - `editorial` adds the caller's own sites' takeaways and plain-English summary; on the detail only, `claims` adds the full claims text
	- **page**, **page_size**, **ordering**

	# Ordering:
	`?ordering=<field>` (prefix with `-` to reverse): `earliest_priority_date`,
	`earliest_publication_date`, `discovery_date` (default `-discovery_date`),
	`last_updated`. Families without the date sort last in both directions; ties
	break on `-patent_id`. Unrecognised values are silently ignored.

	# Fields:
	The list returns `patent_id`, `family_id`, `title`, `summary`,
	`representative_publication`, `link`, `earliest_priority_date`,
	`earliest_publication_date`, `has_grant`, `cpc_classes`, `applicants`
	(`raw_name`, `sponsor_id`, `sponsor_name`, `sponsor_slug`, `is_individual`),
	`categories`, `subjects`, `publications_count` and `trial_links_count`.

	`GET /patents/{id}/` adds `publications` (every member publication),
	`inventors` (names as published), `ipc_classes`, `links`, `trial_links`, and
	`claims` only with `?include=claims`.

	# Trial links:
	`trial_links` (and `trial_links_count`, `has_trial_link`) show a link only when it is
	not suppressed, its trial is visible to the caller, and either its basis is
	`category`, meaning the patent and the trial share a team category,
	typically the molecule, or an editor added it (`source` = `manual`).
	Detected links that rest on a shared subject only (`basis` = `subject`)
	are 82% of all links and noisy for large sponsors; they appear only with
	`?include_subject_links=true`. An editor's link can have no `timing`,
	`basis` or `sponsor_id`, and its `timing` can be `before` (with
	`days_before_start`). The mirror is `patent_links` on
	`GET /trials/{id}/` and the `has_patent_link` filter on `/trials/`.

	# Stats Endpoint:
	`GET /patents/stats/` returns `total`, `with_grant`, `with_trial_link` and
	`by_priority_year` (`[{year, count}]`, ascending; a trailing `{year: null}`
	for families with no priority date) over the filtered queryset. It accepts
	the same query parameters as the list. Cached server-side.

	# Examples:
	- Granted EP patents on a molecule: `/patents/?category_slug=ocrelizumab&has_grant=true&publication_number=EP`
	- By CPC class: `/patents/?cpc=A61K31/70`
	- A publication number: `/patents/?publication_number=EP4123456`
	- Filed since 2020 with a trial: `/patents/?priority_date_after=2020-01-01&has_trial_link=true`
	- With claims: `/patents/123/?include=claims`
	"""

	queryset = Patents.objects.all().order_by("-discovery_date")
	serializer_class = PatentListSerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	pagination_class = PatentPagination
	# No CSV: see the docstring. Declared here so the project-wide default
	# (which includes DirectStreamingCSVRenderer) never applies.
	renderer_classes = (JSONRenderer, BrowsableAPIRenderer)
	filter_backends = [
		django_filters.DjangoFilterBackend,
		PatentOrderingFilter,
	]
	filterset_class = PatentFilter
	ordering_fields = [
		"earliest_priority_date",
		"earliest_publication_date",
		"discovery_date",
		"last_updated",
	]
	ordering = ["-discovery_date"]

	# Read by CachedCountMixin and CachedStatsActionMixin: the cached counts
	# and stats of this endpoint depend on the patent scope, not only on the
	# subject scope.
	patent_scoped = True
	_visible_ids_attr = "visible_patent_subject_ids"
	stats_cache_prefix = "patents_stats"

	def get_serializer_class(self):
		if self.action == "retrieve":
			return PatentDetailSerializer
		return PatentListSerializer

	def get_queryset(self):
		qs = super().get_queryset()
		if self.action == "stats":
			# build_stats_payload aggregates; nothing below is read.
			return qs
		links = visible_patent_trial_links_queryset(self.request)
		# Claims average ~12.5k characters and run past 200k, and only a detail
		# response with ?include=claims ever serializes them: a page of 100
		# would otherwise pull over 1 MB of text to throw it away. The other
		# detail-only columns are not read by the list either.
		if self.action == "retrieve":
			if not claims_requested(self.request):
				qs = qs.defer("claims")
		else:
			qs = qs.defer("claims", "inventors", "links", "ipc_classes")
		qs = qs.annotate(
			publications_count=Coalesce(
				Subquery(
					PatentPublication.objects.filter(patent=OuterRef("pk"))
					.order_by()
					.values("patent")
					.annotate(c=Count("pk"))
					.values("c"),
					output_field=IntegerField(),
				),
				0,
			),
			trial_links_count=Coalesce(
				Subquery(
					links.filter(patent=OuterRef("pk"))
					.order_by()
					.values("patent")
					.annotate(c=Count("pk"))
					.values("c"),
					output_field=IntegerField(),
				),
				0,
			),
		).prefetch_related(
			Prefetch(
				"patent_applicants",
				queryset=PatentApplicant.objects.select_related("sponsor"),
			),
			"categories",
			# select_related("team"): SubjectsSerializer.team_id reads it.
			Prefetch("subjects", queryset=Subject.objects.select_related("team")),
		)
		if self.action == "retrieve":
			qs = qs.prefetch_related(
				"publications",
				Prefetch(
					"trial_links",
					queryset=links.select_related("trial").order_by("trial_id"),
					to_attr="_visible_trial_links",
				),
			)
		if editorial_requested(self.request):
			# Only for ?include=editorial: the caller's own sites' text, so the
			# serializer's editorial field costs no query per patent.
			qs = qs.prefetch_related(
				Prefetch(
					"site_contents",
					queryset=patent_site_contents(self.request),
					to_attr="_prefetched_site_contents",
				)
			)
		return qs

	@extend_schema(responses=PatentsStatsSerializer, auth=_OPTIONAL_API_KEY_SECURITY)
	@action(detail=False, methods=["get"], url_path="stats")
	def stats(self, request):
		"""Totals over the filtered patent families: ``total``, ``with_grant``,
		``with_trial_link`` and ``by_priority_year``.

		Accepts the same query parameters as the list endpoint and the same
		patent-scope visibility, so the totals match the equivalent list
		request. Cached server-side; see ``CachedStatsActionMixin``.
		"""
		return self._stats_response(request)

	def build_stats_payload(self, filtered_qs):
		totals = filtered_qs.order_by().aggregate(
			total=Count("patent_id", distinct=True),
			with_grant=Count("patent_id", distinct=True, filter=Q(has_grant=True)),
		)
		with_trial_link = (
			filtered_qs.order_by()
			.filter(
				Exists(
					visible_patent_trial_links_queryset(self.request).filter(
						patent=OuterRef("pk")
					)
				)
			)
			.count()
		)
		rows = (
			filtered_qs.order_by()
			.annotate(priority_year=ExtractYear("earliest_priority_date"))
			.values("priority_year")
			.annotate(count=Count("patent_id", distinct=True))
			.order_by("priority_year")
		)
		by_year = []
		no_priority = 0
		for row in rows:
			if row["priority_year"] is None:
				no_priority = row["count"]
			else:
				by_year.append({"year": row["priority_year"], "count": row["count"]})
		if no_priority:
			by_year.append({"year": None, "count": no_priority})
		return {
			"total": totals["total"],
			"with_grant": totals["with_grant"],
			"with_trial_link": with_trial_link,
			"by_priority_year": by_year,
		}


###
# MEDICINES (EMA and FDA)
###


class MedicineOrderingFilter(NullsLastOrderingFilter):
	"""Ordering for ``/medicines/``: dates sort NULLS LAST in both directions and
	``-id`` is appended as a tiebreaker. EMA dates many products the same day, so
	without it a page boundary can repeat or skip a product between requests. The
	EMA-only dates are null on FDA rows, so those sort after the EMA ones."""

	nulls_last_fields = frozenset(
		{"authorisation_date", "latest_ec_decision_date", "ema_last_updated"}
	)

	def filter_queryset(self, request, queryset, view):
		queryset = super().filter_queryset(request, queryset, view)
		return queryset.order_by(*queryset.query.order_by, "-id")


def visible_medicine_records(request, queryset):
	"""The medicine rows the caller may see, ready for ``MedicineSerializer``.

	Shared by ``/medicines/`` and ``/medicines/drugs/``, so a record is visible in one
	exactly when it is in the other. ``scope_to_visible`` keeps the rows with a live
	category link or subject link in the caller's medicine scope, the columns the API
	never serializes are deferred (``raw`` holds the regulator's whole row, several KB,
	and ``label_indications`` the DailyMed labels' texts), and the caller's visible
	links are prefetched as ``_visible_links`` / ``_visible_subject_links`` so a page
	costs a constant number of queries."""
	return scope_to_visible(
		queryset.defer("raw", "label_indications"), request, "pk"
	).prefetch_related(
		Prefetch(
			"category_assignments",
			queryset=visible_links_queryset(request)
			.select_related("teamcategory")
			.order_by("teamcategory__category_name", "teamcategory_id"),
			to_attr="_visible_links",
		),
		Prefetch(
			"subject_links",
			queryset=visible_subject_links_queryset(request)
			.select_related("subject")
			.order_by("subject__subject_name", "subject_id"),
			to_attr="_visible_subject_links",
		),
	)


_MEDICINES_ORDERING_PARAM = _ordering_param(
	["authorisation_date", "latest_ec_decision_date", "ema_last_updated"],
	"Sort field, prefix with `-` for descending (default `-ema_last_updated`). "
	"Products without the date always sort last, in both directions, so FDA rows "
	"(which have no `ema_last_updated`) follow the EMA ones by default. Ties break "
	"on `-id`. `latest_ec_decision_date` is the latest Commission decision, not "
	"the approval. `authorisation_date` is the first approval at either regulator: "
	"sort on it (`-authorisation_date`) for a mixed list.",
)


@extend_schema_view(
	list=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY,
		parameters=[_MEDICINES_ORDERING_PARAM, _INCLUDE_PUBLIC_PARAM],
	),
	retrieve=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY, parameters=[_INCLUDE_PUBLIC_PARAM]
	),
)
class MedicineViewSet(viewsets.ReadOnlyModelViewSet):
	"""
	List medicines from two regulators: the human medicines the European Medicines
	Agency (EMA) has authorised in the EU, one record per EMA product, and the
	new drugs and biologics the U.S. Food and Drug Administration (FDA) has approved
	(NDAs and BLAs), one record per FDA application. Most recently updated first for
	EMA; FDA rows follow (see Ordering).

	**Source, per row.** `regulator` is `ema` or `fda`, and every record carries
	`"source": "European Medicines Agency"` or `"source": "U.S. Food and Drug
	Administration"` to match. `url` is the EPAR page on ema.europa.eu for an EMA
	record, and for an FDA one the Drugs@FDA overview page (a CBER biologic: its
	DailyMed label). Keep both wherever you display a medicine. FDA label text comes
	from DailyMed (National Library of Medicine), and the FDA data comes through
	openFDA: it is **not for clinical decisions** and the FDA does not endorse
	Gregory's use of it. Generic drugs (ANDAs), applications under review and
	unapproved products are not covered, so a missing record does not mean a product
	is unapproved.

	**One medicine can appear twice**, once per regulator, since each regulator
	authorises its own product. They are separate records (separate ids, never
	merged), but every record of one drug has the same `substance_key` (the
	substances without their salt: `fingolimod hydrochloride` at the FDA and
	`fingolimod` at EMA are both `fingolimod`), so group on it if you want one entry
	per drug. `?substance_key=` lists the records of one drug.

	**Fields that belong to the other regulator are `null`**, not `false` or `[]`.
	On an FDA row the EMA-only fields (`ema_product_number`, `opinion_status`,
	`therapeutic_areas`, `atc_code`, the designation flags, the opinion, EC, refusal,
	withdrawal, suspension and end dates, `ema_first_published`, `ema_last_updated`)
	are `null`; on an EMA row the FDA-only fields (`fda_application_number`,
	`fda_application_type`, `fda_center`, `brand_names`, `fda_priority_review`,
	`fda_original_class`, `interchangeable`) are `null`. `authorisation_date` is the
	first approval at either: EMA's authorisation, or the FDA's original approval.
	FDA rows have no `subjects` (the matcher makes no subject links for them); they
	are visible through a category link only.

	Medicines are only visible through sites that have **medicines_enabled** on
	(`CustomSetting.medicines_enabled`, off by default). A medicine has no subject of
	its own. It is visible by either of two routes, each counted against the caller's
	scope:

	- it has a live (non-suppressed) link to a **category** that has a subject in the
	  scope (a medicine an editor tracks), or
	- it has a live **subject link**: EMA approved it for one of a subject's conditions
	  (the subject's EMA therapeutic areas), with or without a category.

	The two suppressions are independent. A subject link an editor suppressed does not
	hide a medicine that still has a live category link, and the other way round.
	A caller whose sites do not show medicines gets an empty list, and a 404 on a
	single record. A link an editor removed never counts, for visibility, for
	`categories`, for `subjects` or for any filter.

	**`tracked`** says whether the medicine is filed under a category the caller can
	see: it is `true` exactly when `categories` is not empty. `tracked=false` lists
	the medicines that show only because EMA approved them for one of the site's
	conditions, which is where an editor finds candidates for a new category.
	`subjects` lists the conditions EMA approved the medicine for (`id`,
	`subject_name`, `subject_slug`, `matched_on`), limited to the subjects in the
	caller's scope.

	**Generics, biosimilars and duplicate products are hidden by default.** Products
	with `generic` or `biosimilar` set are left out of the list unless
	`?include_generics=true`. So are further EMA products for the same medicine (same
	substances and indication): one product leads, the others carry `grouped_under`
	(the lead's id) and are listed only with `include_generics=true`. The lead's
	detail lists them as `grouped_products`. A single record is returned whatever it
	is.

	**`latest_ec_decision_date` is not the approval date.** It is the date of the
	most recent European Commission decision, which is usually a variation (a new
	indication, a label change). `authorisation_date` is the first approval; the two
	usually differ. Do not show the former as
	"approved on".

	JSON only: no CSV, and `?all_results=true` is ignored (you get an ordinary
	page). Page with `page` / `page_size` (max 100).

	# Query Parameters:
	- **category_id** - one category ID, or a comma-separated list matching ANY of them (`?category_id=6,21`)
	- **category_slug** - filter by category slug
	- **subject_id** - medicines linked to a category that has this subject, or approved by EMA for one of its conditions
	- **site_id** - filter by Django Site ID; medicines linked to a category with a subject in that site's scope, or approved for one of those subjects. A site with `medicines_enabled` off returns nothing
	- **tracked** - `false`: no live link to a category you can see (shown only because EMA approved it for a condition); `true`: filed under at least one category you can see
	- **regulator** - `ema` or `fda`; omit for both (any other value returns 400)
	- **substance** - one substance. Matches the product's `substances` exactly (ignoring case), or its `substance_key` with the salt and the US/international name difference ignored: `fingolimod` and `fingolimod hydrochloride` both find EMA's Gilenya and the FDA's, `dalfampridine` finds Fampyra
	- **substance_key** - the drug's key, exactly (ignoring case): `?substance_key=fingolimod` lists the records of that drug at both regulators; a combination is `amlodipine+valsartan`
	- **name** - part of the product's name (the brand name, including a former name in brackets), case-insensitive: `?name=ocrevus`
	- **status** - the regulator's status wording, case-insensitive. EMA: `Authorised`, `Withdrawn`, `Refused`, `Opinion`, ... FDA: `Approved`, `Tentatively approved`, `Discontinued`, `Revoked`
	- **opinion_status** - `Positive` or `Negative`; EMA only fills it while a product is at the opinion stage. EMA-only: FDA rows are left out whenever it is used
	- **advanced_therapy** / **orphan_medicine** - `true`/`false`. EMA-only: FDA rows are left out whenever either is used, so `orphan_medicine=false` never returns an FDA row
	- **is_combination** - `true`/`false`, at either regulator
	- **authorised_after** / **authorised_before** - first authorisation date, inclusive, `YYYY-MM-DD` (invalid dates return 400)
	- **include_generics** - `true` also lists generic and biosimilar products (the FDA's biosimilars, such as Tyruko, too), and duplicate products
	- **page**, **page_size**, **ordering**

	The four link filters (`category_id`, `category_slug`, `subject_id`, `site_id`)
	count live links only. Given together they must all hold on the **same** link:
	`?subject_id=1&category_id=6` means a live link to category 6, and category 6
	has subject 1. `subject_id` and `site_id` on their own accept either route (a
	category link, or a subject link); as soon as `category_id` or `category_slug` is
	given, only category links count. A medicine reached by several links is still
	listed once, and an invalid ID (`?category_id=6,abc`) returns 400.

	# Ordering:
	`?ordering=<field>` (prefix with `-` to reverse): `authorisation_date`,
	`latest_ec_decision_date`, `ema_last_updated` (default `-ema_last_updated`).
	Products without the date sort last in both directions; ties break on `-id`.
	Unrecognised values are silently ignored. The default puts FDA rows after the
	EMA ones, because they have no `ema_last_updated`; for one list mixing both
	regulators, newest approvals first, use `?ordering=-authorisation_date`.

	# Fields:
	`id`, `regulator`, `ema_product_number`, `fda_application_number`,
	`fda_application_type`, `fda_center`, `name`, `brand_names`, `inn`,
	`active_substance`, `substances`, `substance_key`,
	`is_combination`, `status`, `opinion_status`, `therapeutic_areas`, `atc_code`,
	`pharmacotherapeutic_group`, `indication`, `holder`, the flags
	(`advanced_therapy`, `orphan_medicine`, `conditional_approval`,
	`exceptional_circumstances`, `prime_priority_medicine`, `accelerated_assessment`,
	`additional_monitoring`, `biosimilar`, `generic`, `interchangeable`,
	`patient_safety`), `fda_priority_review`, `fda_original_class`, the dates
	(`rolling_review_start_date`, `evaluation_start_date`, `opinion_date`,
	`authorisation_date`, `latest_ec_decision_date`, `refusal_date`,
	`application_withdrawal_date`, `suspension_date`, `end_date`,
	`ema_first_published`, `ema_last_updated`), `url`, `grouped_under`, `tracked`,
	`categories` (the live links the caller may see: `id`, `category_name`,
	`category_slug`), `subjects` (the conditions EMA approved it for the caller may
	see: `id`, `subject_name`, `subject_slug`, `matched_on`) and `source`.

	`GET /medicines/{id}/` adds `grouped_products` (the lead product's copies:
	`id`, `name`, `url`) and `events`, the product's regulatory history newest
	first. The same events across all products are at `/medicines/events/`.

	# Examples:
	- On a condition page: `/medicines/?subject_id=1&category_id=6`
	- Only the FDA's: `/medicines/?regulator=fda&ordering=-authorisation_date`
	- Every medicine EMA approved for a condition, filed or not: `/medicines/?subject_id=13`
	- Only the ones no category covers yet: `/medicines/?subject_id=13&tracked=false`
	- In either of two categories: `/medicines/?category_id=6,21`
	- One substance, with its biosimilars and duplicates: `/medicines/?substance=natalizumab&include_generics=true`
	- Both regulators' records of one drug: `/medicines/?substance_key=fingolimod`
	- By brand name: `/medicines/?name=ocrevus`
	- Authorised since 2024: `/medicines/?authorised_after=2024-01-01&ordering=-authorisation_date`
	- With its events: `/medicines/123/`
	"""

	queryset = Medicine.objects.all()
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	pagination_class = MedicinePagination
	# No CSV: see the docstring. Declared here so the project-wide default
	# (which includes DirectStreamingCSVRenderer) never applies.
	renderer_classes = (JSONRenderer, BrowsableAPIRenderer)
	filter_backends = [django_filters.DjangoFilterBackend, MedicineOrderingFilter]
	filterset_class = MedicineFilter
	ordering_fields = ["authorisation_date", "latest_ec_decision_date", "ema_last_updated"]
	ordering = ["-ema_last_updated"]
	# `events` would otherwise match the detail route's id.
	lookup_value_regex = r"\d+"

	# Read by CachedCountMixin: the cached count depends on the medicine scope.
	medicine_scoped = True

	def get_serializer_class(self):
		if self.action == "retrieve":
			return MedicineDetailSerializer
		return MedicineSerializer

	def get_queryset(self):
		request = self.request
		qs = visible_medicine_records(request, super().get_queryset())
		if self.action == "retrieve":
			# The copies are other medicines: show only the ones this caller could
			# open themselves.
			qs = qs.prefetch_related(
				"events",
				Prefetch(
					"grouped_products",
					queryset=scope_to_visible(
						Medicine.objects.only("id", "name", "url", "grouped_under_id"),
						request,
						"pk",
					).order_by("name", "id"),
				),
			)
		return qs

	def filter_queryset(self, queryset):
		# A single record is asked for by id: the list's filters (the generics
		# default above all) would 404 a generic you were sent a link to.
		if self.action == "retrieve":
			return queryset
		return super().filter_queryset(queryset)


_MEDICINE_DRUGS_ORDERING_PARAM = _ordering_param(
	["latest_authorisation", "name"],
	"Sort field, prefix with `-` for descending (default `-latest_authorisation`). "
	"`latest_authorisation` is the newest first authorisation among the drug's records "
	"shown, at either regulator; a drug whose records have no date sorts last in both "
	"directions. `name` is the drug's `name`, alphabetical and case-insensitive. Ties "
	"break on `substance_key`.",
)

_SUBSTANCE_KEY_PATH_PARAM = OpenApiParameter(
	"substance_key",
	OpenApiTypes.STR,
	OpenApiParameter.PATH,
	description=(
		"The drug's `substance_key` (case-insensitive), URL-encoded: keys contain "
		"spaces, brackets and, for a combination, `+` (`amlodipine+valsartan`). Send "
		"`+` as `%2B` or as it is; a space as `%20`."
	),
)


class _FirstOf(Func):
	"""``(array_agg(...))[1]``: the first element of an ordered array aggregate, NULL when
	the aggregate matched no row. Postgres arrays start at 1."""

	template = "(%(expressions)s)[1]"
	arity = 1
	output_field = CharField()


@extend_schema_view(
	list=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY,
		parameters=[_MEDICINE_DRUGS_ORDERING_PARAM, _INCLUDE_PUBLIC_PARAM],
	),
	retrieve=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY,
		parameters=[_SUBSTANCE_KEY_PATH_PARAM, _INCLUDE_PUBLIC_PARAM],
	),
)
class MedicineDrugViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
	"""
	List medicines **one entry per drug**: the records of a drug at both regulators
	together, so a drug approved by the EMA and by the FDA (Gilenya) is one item with
	two records, not two rows. `/medicines/` lists the same records one by one.

	A drug is identified by its `substance_key` (the substances without their salt:
	`fingolimod hydrochloride` at the FDA and `fingolimod` at EMA are both
	`fingolimod`; a combination is `amlodipine+valsartan`). Nothing is merged: each
	record keeps its own regulator, id, status, dates and indication.

	Each item is:

	- `substance_key`
	- `name`: the drug's brand name. The EMA product's name when there is one (the
	  earliest authorised that is not a duplicate of another EMA product), else the
	  FDA's first brand name in normal case (`Ocrevus Zunovo`, not `OCREVUS ZUNOVO`).
	  It is taken from the records shown, so a filter that leaves out one regulator
	  can change it.
	- `substances`: the EMA product's substances, else the key split on `+`.
	- `regulators`: which regulators have a record shown (`["ema", "fda"]`).
	- `first_authorised`: `{"ema": date|null, "fda": date|null}`, the earliest
	  `authorisation_date` of the shown records of each regulator.
	- `records`: the drug's records, each exactly a row of `/medicines/` (same fields,
	  same `source` attribution, same `categories`, `subjects` and `tracked`). EMA
	  records come first, then the FDA's, each oldest authorisation first.

	One key can cover products with different uses (cladribine is Mavenclad for MS and
	Leustatin for leukaemia): each record carries its own `name` and `indication`.

	**Filters and visibility are `/medicines/`'s.** Every filter of `/medicines/` works
	here and is applied to the records before they are grouped: a drug is listed when at
	least one of its records passes, and shows only the records that pass
	(`?subject_id=1&regulator=fda` lists the FDA's records for that subject, by drug). A
	record you cannot see on `/medicines/` is never inside a drug, and a caller whose
	sites do not show medicines (`medicines_enabled` off) gets an empty list and a 404
	on a single drug. As on `/medicines/`, generics, biosimilars and duplicate products
	are left out unless `?include_generics=true`.

	**Pages count drugs.** `count` is the number of drugs, `page_size` (max 100) the
	number of items per page. Ordered by newest authorisation by default (see Ordering).
	JSON only; `?all_results=true` is ignored, as on `/medicines/`.

	`GET /medicines/drugs/{substance_key}/` returns the same item for one drug, with the
	same filters, so the drug's page has a stable URL. Encode the key: `interferon%20beta-1a`,
	`amlodipine%2Bvalsartan` (a literal `+` also works). A name that is not a key but
	reduces to one (a salt name `fingolimod%20hydrochloride`, a US name `dalfampridine`, a
	combination in another order, a delivery enzyme) is answered with a `301` to the
	drug's key URL, query string kept, when that drug is visible and passes the filters.
	The answer is 404 when none of the
	drug's records is visible to the caller or passes the filters (`include_generics`
	included: a drug of generics only needs `?include_generics=true`).

	# Query Parameters:
	The filters of `/medicines/`: `category_id`, `category_slug`, `subject_id`,
	`site_id`, `tracked`, `regulator`, `substance`, `substance_key`, `name`, `status`,
	`opinion_status`, `advanced_therapy`, `orphan_medicine`, `is_combination`,
	`authorised_after`, `authorised_before`, `include_generics`, and `page`,
	`page_size`, `ordering`. See `/medicines/` for what each does.

	# Ordering:
	`?ordering=` (prefix with `-` to reverse): `latest_authorisation` (default
	`-latest_authorisation`: the drug with the newest approval first) or `name`. A drug
	without any authorisation date sorts last in both directions. Ties break on
	`substance_key`. Unrecognised values are silently ignored.

	# Examples:
	- A condition page, one card per drug: `/medicines/drugs/?subject_id=1`
	- Only the FDA's records, by drug: `/medicines/drugs/?subject_id=1&regulator=fda`
	- Alphabetical: `/medicines/drugs/?subject_id=1&ordering=name`
	- One drug: `/medicines/drugs/fingolimod/`
	- A combination: `/medicines/drugs/amlodipine%2Bvalsartan/`
	"""

	queryset = Medicine.objects.all()
	serializer_class = MedicineDrugSerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	pagination_class = MedicinePagination
	# No CSV, as on /medicines/.
	renderer_classes = (JSONRenderer, BrowsableAPIRenderer)
	# Ordering is by drug, not by record: see `_ordering`.
	filter_backends = [django_filters.DjangoFilterBackend]
	filterset_class = MedicineFilter
	# A key holds spaces, `+`, brackets and dots, never a slash.
	lookup_field = "substance_key"
	lookup_value_regex = r"[^/]+"

	# Read by CachedCountMixin: the cached count depends on the medicine scope.
	medicine_scoped = True

	_ORDERINGS = ("latest_authorisation", "name")
	_DEFAULT_ORDERING = ("-latest_authorisation",)
	# The records of a drug, and the order "earliest" means in the name rule.
	_RECORD_ORDER = (F("authorisation_date").asc(nulls_last=True), "id")

	def get_queryset(self):
		return visible_medicine_records(self.request, super().get_queryset())

	def _ordering(self):
		"""The valid terms of ``?ordering=``, else the default."""
		terms = []
		for term in (self.request.query_params.get("ordering") or "").split(","):
			term = term.strip()
			if term.lstrip("-") in self._ORDERINGS:
				terms.append(term)
		return terms or list(self._DEFAULT_ORDERING)

	def _sort_name(self):
		"""SQL twin of ``_drug_name``, lowercased: the EMA product that leads, else the
		FDA's first brand, else any EMA product, else the key. Casing is dropped, so
		the normal-case conversion of an FDA brand does not matter."""
		by_date = {"order_by": list(self._RECORD_ORDER)}
		ema_lead = _FirstOf(
			ArrayAgg(
				"name",
				filter=Q(regulator=Regulator.EMA, grouped_under__isnull=True),
				**by_date,
			)
		)
		fda_brand = _FirstOf(
			ArrayAgg(
				Coalesce(NullIf(F("brand_names__0"), Value("")), F("name")),
				filter=Q(regulator=Regulator.FDA),
				**by_date,
			)
		)
		ema_any = _FirstOf(ArrayAgg("name", filter=Q(regulator=Regulator.EMA), **by_date))
		return Lower(Coalesce(ema_lead, fda_brand, ema_any, F("substance_key")))

	def _key_page_queryset(self, records):
		"""One row per ``substance_key`` of ``records``, in the requested order.

		``values("substance_key")`` plus an aggregate is a GROUP BY, so the paginator's
		count (``SELECT COUNT(*) FROM (... GROUP BY ...)``) counts drugs, and a page
		slice is a LIMIT/OFFSET over drugs. ``order_by()`` first drops any ordering of
		the record queryset, which would otherwise join the GROUP BY; the prefetches
		are cleared because a values() queryset has no instances to prefetch on."""
		keys = (
			records.prefetch_related(None)
			.order_by()
			.values("substance_key")
			.annotate(latest_authorisation=Max("authorisation_date"))
		)
		order = []
		for term in self._ordering():
			descending = term.startswith("-")
			if term.lstrip("-") == "name":
				keys = keys.annotate(sort_name=self._sort_name())
				order.append(F("sort_name").desc() if descending else F("sort_name").asc())
			else:
				field = F("latest_authorisation")
				order.append(
					field.desc(nulls_last=True) if descending else field.asc(nulls_last=True)
				)
		return keys.order_by(*order, "substance_key")

	def _items(self, records, keys):
		"""One item per key of ``keys``, in that order, from the ``records`` queryset
		(already narrowed to these keys): one query, plus the prefetches."""
		by_key = {key: [] for key in keys}
		for record in records.order_by(
			Case(When(regulator=Regulator.EMA, then=0), default=1, output_field=IntegerField()),
			*self._RECORD_ORDER,
		):
			by_key[record.substance_key].append(record)
		return [_drug_item(key, by_key[key]) for key in keys if by_key[key]]

	def list(self, request, *args, **kwargs):
		records = self.filter_queryset(self.get_queryset())
		page = self.paginate_queryset(self._key_page_queryset(records))
		keys = [row["substance_key"] for row in page]
		items = self._items(records.filter(substance_key__in=keys), keys)
		return self.get_paginated_response(self.get_serializer(items, many=True).data)

	def retrieve(self, request, *args, **kwargs):
		key = " ".join(kwargs[self.lookup_field].lower().split())
		records = self.filter_queryset(self.get_queryset())
		items = self._items(records.filter(substance_key=key), [key])
		if items:
			return Response(self.get_serializer(items[0]).data)
		# Not a key as stored: a salt name, a US name, a combination in another order, a
		# delivery enzyme. Send it to the canonical key, but only when that drug is visible
		# to this caller and passes the filters, so a redirect never shows that a hidden
		# drug exists. `medicine-<id>` keys stand for one record and are left alone.
		canonical = None if key.startswith("medicine-") else substance_key(key.split("+"))
		if canonical and canonical != key and records.filter(substance_key=canonical).exists():
			# Stay on the route that served this request (/medicines/drugs/ or the editor's
			# twin): swap the key, the last non-empty path segment, for the canonical one.
			# A key never holds a "/", so splitting is safe; request.path is already decoded.
			parent = request.path.rstrip("/").rpartition("/")[0]
			location = f"{parent}/{quote(canonical, safe='')}/"
			query = request.META.get("QUERY_STRING")
			return HttpResponsePermanentRedirect(f"{location}?{query}" if query else location)
		raise Http404


def _drug_name(key, records):
	"""The drug's name from its ``records`` (EMA first, then FDA, as ``_items`` orders
	them): the EMA product that leads, else the FDA's first brand in normal case, else
	any EMA product (every EMA record shown is a duplicate of a lead that a filter left
	out), else the key. ``MedicineDrugViewSet._sort_name`` is the SQL twin."""
	ema = [r for r in records if r.regulator == Regulator.EMA]
	for record in ema:
		if record.grouped_under_id is None:
			return record.name
	for record in records:
		if record.regulator == Regulator.FDA:
			brand = record.brand_names[0] if record.brand_names else ""
			return normal_case_if_caps(brand or record.name)
	return ema[0].name if ema else key


def _drug_substances(key, records):
	"""The EMA record's substances (the lead's first), else the key split on ``+``. A key
	that only stands for one record without substances (``medicine-7``) has none."""
	ema = sorted(
		(r for r in records if r.regulator == Regulator.EMA and r.substances),
		key=lambda r: r.grouped_under_id is not None,
	)
	if ema:
		return list(ema[0].substances)
	if key.startswith("medicine-"):
		return []
	return key.split("+")


def _drug_item(key, records):
	"""The dict ``MedicineDrugSerializer`` reads: ``records`` are the drug's visible,
	filtered ``Medicine`` rows, EMA first, then FDA, each oldest authorisation first."""
	first = {}
	for record in records:
		if record.authorisation_date is not None:
			current = first.get(record.regulator)
			if current is None or record.authorisation_date < current:
				first[record.regulator] = record.authorisation_date
	return {
		"substance_key": key,
		"name": _drug_name(key, records),
		"substances": _drug_substances(key, records),
		"regulators": sorted({r.regulator for r in records}),
		"first_authorised": {
			Regulator.EMA: first.get(Regulator.EMA),
			Regulator.FDA: first.get(Regulator.FDA),
		},
		"records": records,
	}


@extend_schema_view(
	list=extend_schema(
		auth=_OPTIONAL_API_KEY_SECURITY, parameters=[_INCLUDE_PUBLIC_PARAM]
	),
)
class MedicineEventViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
	"""
	List what happened to medicines, newest first: at EMA a CHMP opinion, an
	authorisation, a new European Commission decision, a change of indication, a
	withdrawal; at the FDA an approval, a tentative approval, an approved new
	indication or use, a discontinuation, a revoked licence.

	**Source, per row.** Every row carries `"source": "European Medicines Agency"` or
	`"source": "U.S. Food and Drug Administration"`, matching the nested medicine's
	`regulator`. The nested medicine's `url` is its EPAR page on ema.europa.eu, or for
	an FDA medicine its Drugs@FDA page (a CBER biologic: its DailyMed label). Keep
	both wherever you show an event. FDA data comes through openFDA and is not for
	clinical decisions; only NDAs and BLAs are covered, so a missing event does not
	mean nothing happened.

	Visibility is `/medicines/`'s, applied through the event's medicine: a medicine
	is visible when it has a live link to a category with a subject in the caller's
	scope, or a live subject link (EMA approved it for one of a subject's conditions),
	and only on sites with **medicines_enabled** on. A caller whose sites do not show
	medicines gets an empty list. **Generics, biosimilars and duplicate products are
	hidden by default**; `?include_generics=true` lists their events too. `tracked`
	filters on whether the event's medicine is filed under a category the caller can
	see.

	Each row is `id`, `kind`, `kind_label` (the sentence the RSS feeds use, e.g.
	"Authorised in the EU" or "Approved by the FDA"), `event_date`, `basis`,
	`from_value`, `to_value`, a small `medicine` (`id`, `regulator`, `name`, `inn`,
	`substance_key`, `url`) and `source`. `basis` says where the event comes from. `observed` means
	Gregory saw the change between two syncs, and its `event_date` is the regulator's
	date or the day the change was seen. `reconstructed` means it was read off the
	regulator's dates (EMA's date fields, the FDA's submission dates) the first time
	the product was seen, so it is real history but is not news. `from_value` /
	`to_value` hold the old and new text for status and indication changes; on an FDA
	approval or efficacy supplement `to_value` is the FDA submission number (`S-38`),
	which an editor can look up on Drugs@FDA.

	An `ec_decision` event is the date of EMA's latest Commission decision, usually a
	variation. It is not the approval: that is the `authorised` event.

	JSON only, ordered `-event_date`, `-id`. Page with `page` / `page_size` (max 100);
	`?all_results=true` is ignored.

	# Query Parameters:
	- **category_id** - one category ID, or a comma-separated list matching ANY of them (`?category_id=6,21`)
	- **category_slug** - filter by category slug
	- **subject_id** - events of medicines linked to a category that has this subject, or approved by EMA for one of its conditions
	- **site_id** - filter by Django Site ID; events of medicines linked to a category with a subject in that site's scope, or approved for one of those subjects. A site with `medicines_enabled` off returns nothing
	- **tracked** - `false`: the event's medicine has no live link to a category you can see; `true`: it has one
	- **regulator** - `ema` or `fda`; omit for both (any other value returns 400)
	- **kind** - one kind or a comma-separated list (`opinion_positive`, `authorised`, `ec_decision`, `indication_changed`, `fda_approved`, `fda_efficacy_supplement`, ...)
	- **basis** - `observed` or `reconstructed`
	- **event_date_after** / **event_date_before** - inclusive, `YYYY-MM-DD` (invalid dates return 400)
	- **substance_key** - events of the medicines with this key, exactly (ignoring case): `?substance_key=fingolimod` covers the EMA and the FDA records of a drug
	- **include_generics** - `true` also lists events of generic and biosimilar products, and of duplicate products
	- **page**, **page_size**

	The link filters follow the single-link rule of `/medicines/`: given together they
	must all hold on the same live link of the event's medicine. `subject_id` and
	`site_id` without `category_id` / `category_slug` accept a category link or a
	subject link; with a category filter only category links count.

	# Examples:
	- News for a condition page: `/medicines/events/?subject_id=1&category_id=6&basis=observed`
	- For one site: `/medicines/events/?site_id=3`
	- News on medicines no category covers yet: `/medicines/events/?site_id=3&tracked=false`
	- Positive opinions since January: `/medicines/events/?kind=opinion_positive&event_date_after=2026-01-01`
	- New FDA approvals and indications: `/medicines/events/?regulator=fda&kind=fda_approved,fda_efficacy_supplement&basis=observed`
	"""

	queryset = (
		MedicineEvent.objects.select_related("medicine")
		.defer("medicine__raw", "medicine__label_indications")
		.order_by("-event_date", "-id")
	)
	serializer_class = MedicineEventSerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	pagination_class = MedicinePagination
	renderer_classes = (JSONRenderer, BrowsableAPIRenderer)
	filter_backends = [django_filters.DjangoFilterBackend]
	filterset_class = MedicineEventFilter
	medicine_scoped = True

	def get_queryset(self):
		return scope_to_visible(super().get_queryset(), self.request, "medicine_id")


###
# SOURCES
###


class SourceViewSet(SubjectVisibilityMixin, viewsets.ReadOnlyModelViewSet):
	"""
	List all sources of data with optional filters for team and subject.

	# Query Parameters:
	- **source_id** - filter by specific source ID
	- **team_id** - filter by team ID
	- **subject_id** - filter by subject ID
	- **active** - filter by active status (true/false)
	- **source_for** - filter by what the source feeds; one of: `science paper`, `trials`, `news article`, `patents`
	- **link** - filter by source link (case-insensitive substring)
	- **search** - search in source name and description
	- **ordering** - sort field, prefix with `-` for descending. Allowed values: `name`, `source_id`, `created_at`, `updated_at`. Sources with no recorded date sort last in both directions.
	- **created_after** / **created_before** - sources added on or after / on or before a date (`YYYY-MM-DD`) or ISO 8601 datetime
	- **updated_after** / **updated_before** - the same for the last change
	"""

	# Sources.subject is a plain FK, so a filter() cannot duplicate rows.
	_subject_filter_path = "subject_id"
	_subject_filter_distinct = False
	queryset = Sources.objects.all().order_by("name")
	serializer_class = SourceSerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	filter_backends = [
		django_filters.DjangoFilterBackend,
		filters.SearchFilter,
		RecordDateOrderingFilter,
	]
	filterset_class = SourceFilter
	search_fields = ["name", "description"]
	ordering_fields = ["name", "source_id", "created_at", "updated_at"]
	ordering = ["name"]


###
# AUTHORS
###


def author_articles_count_subquery(visible_subject_ids=None, relevant_only=False):
	"""Correlated count of an author's articles, immune to outer-query joins.

	A plain ``Count("articles", ...)`` annotation is corrupted whenever the
	outer queryset already filters across the ``articles__`` join (Django
	computes the aggregate over the same constrained join). A subquery avoids
	that trap entirely.

	``visible_subject_ids`` scopes the count to what the caller may see, so
	the number an author's row reports matches the articles that caller can
	actually list. None means "no scoping" (middleware absent).
	"""
	articles = Articles.objects.filter(authors__author_id=OuterRef("author_id"))
	if relevant_only:
		articles = articles.filter(relevant=True)
	if visible_subject_ids is not None:
		articles = articles.filter(subjects__in=visible_subject_ids)
	counts = (
		articles.order_by()
		.values("authors__author_id")
		.annotate(n=Count("article_id", distinct=True))
		.values("n")[:1]
	)
	return Coalesce(Subquery(counts, output_field=IntegerField()), Value(0))


_AUTHOR_ID_PATH_PARAM = OpenApiParameter(
	"id",
	OpenApiTypes.INT,
	OpenApiParameter.PATH,
	description="Author ID (Authors.author_id).",
)

_AUTHORS_LIST_PARAMS = [
	OpenApiParameter(
		"team_id",
		OpenApiTypes.INT,
		OpenApiParameter.QUERY,
		description="Restrict to authors with at least one article on this team. "
		"Required if category_slug or category_id is given — without it, the "
		"response is an empty page rather than an error. NOT required for "
		"subject_id/subjects_any.",
	),
	OpenApiParameter(
		"subject_id",
		OpenApiTypes.INT,
		OpenApiParameter.QUERY,
		description="Restrict to authors with at least one article in this subject.",
	),
	OpenApiParameter(
		"subjects_any",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		description="Comma-separated subject IDs, OR semantics — restrict to "
		"authors with at least one article in any of the listed subjects, e.g. "
		"?subjects_any=1,10.",
	),
	OpenApiParameter(
		"category_slug",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		description="Restrict to authors with at least one article in this team "
		"category (by slug, see /categories/). Requires team_id.",
	),
	OpenApiParameter(
		"category_id",
		OpenApiTypes.INT,
		OpenApiParameter.QUERY,
		description="Restrict to authors with at least one article in this team "
		"category (by ID, see /categories/). Requires team_id.",
	),
	OpenApiParameter(
		"date_from",
		OpenApiTypes.DATE,
		OpenApiParameter.QUERY,
		description="Only count articles published on or after this date (YYYY-MM-DD) "
		"toward team_id/subject_id/category filtering and article_count.",
	),
	OpenApiParameter(
		"date_to",
		OpenApiTypes.DATE,
		OpenApiParameter.QUERY,
		description="Only count articles published on or before this date (YYYY-MM-DD) "
		"toward team_id/subject_id/category filtering and article_count.",
	),
	OpenApiParameter(
		"timeframe",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		enum=["year", "month", "week"],
		description="Shortcut for date_from relative to now (overridden by an explicit "
		"date_from); has no effect on date_to.",
	),
	OpenApiParameter(
		"sort_by",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		enum=["author_id", "full_name", "country", "article_count"],
		description="Sort field (default: author_id); an unrecognised value falls back to "
		"author_id. This endpoint does not use the standard `ordering` param.",
	),
	OpenApiParameter(
		"order",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		enum=["asc", "desc"],
		description="Sort direction (default: desc when sort_by=article_count, asc otherwise).",
	),
]

_AUTHORS_BY_TEAM_SUBJECT_PARAMS = [
	OpenApiParameter(
		"team_id", OpenApiTypes.INT, OpenApiParameter.QUERY, required=True, description="Team ID."
	),
	OpenApiParameter(
		"subject_id", OpenApiTypes.INT, OpenApiParameter.QUERY, required=True, description="Subject ID."
	),
]

_AUTHORS_BY_TEAM_CATEGORY_PARAMS = [
	OpenApiParameter(
		"team_id", OpenApiTypes.INT, OpenApiParameter.QUERY, required=True, description="Team ID."
	),
	OpenApiParameter(
		"category_slug",
		OpenApiTypes.STR,
		OpenApiParameter.QUERY,
		description="Team category slug. One of category_slug/category_id is required.",
	),
	OpenApiParameter(
		"category_id",
		OpenApiTypes.INT,
		OpenApiParameter.QUERY,
		description="Team category ID. One of category_slug/category_id is required.",
	),
]


class LabViewSet(viewsets.ReadOnlyModelViewSet):
	"""
	Research labs: a head, the people who publish with them, and the subjects and
	categories they work on, with how much they have published there.

	# Visibility:

	A lab is listed when it has at least one visible link to a subject or a category.
	A subject link is visible when the caller can see the subject. A category link is
	visible only when the caller can see **every** subject of the category (stricter than
	`/categories/`, because a link's counts include the articles of all the category's
	subjects). Hidden links never appear. A lab that is not visible returns `404`.

	# Query Parameters:

	- **subject_id** - labs with a visible link to this subject
	- **category_id** - labs with a visible link to this category (both: linked to both)
	- **search** - lab, head or institution name (case-insensitive)
	- **country** - institution country code
	- **author_id** - the lab this author heads or belongs to
	- **min_recent_articles** - at least this many recent articles on the chosen topic
	  (requires `subject_id` or `category_id`)
	- **ordering** - `name` (default), `articles`, `relevant_articles`, `recent_articles`,
	  `member_count`, each with an optional `-`. The three count orderings need a topic filter.

	# Pagination:
	Standard `page` pagination (10 per page); there is no `all_results`. JSON only, no CSV.
	"""

	serializer_class = LabSerializer
	renderer_classes = (JSONRenderer, BrowsableAPIRenderer)
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	pagination_class = CappedPageNumberPagination
	filter_backends = [django_filters.DjangoFilterBackend]
	filterset_class = LabFilter

	def get_queryset(self):
		scope = request_scope(self.request)
		person_links = ("-relevant_count", "-article_count")
		return (
			Lab.objects.filter(visible_labs_q(scope))
			.select_related("head", "institution")
			.annotate(display_name=lab_display_name_expr())
			.prefetch_related(
				Prefetch(
					"subject_links",
					queryset=visible_subject_links(scope)
					.select_related("subject")
					.order_by(*person_links, "subject__subject_name", "pk"),
					to_attr="visible_subject_links",
				),
				Prefetch(
					"category_links",
					queryset=visible_category_links(scope)
					.select_related("category")
					.order_by(*person_links, "category__category_name", "pk"),
					to_attr="visible_category_links",
				),
				Prefetch(
					"memberships",
					queryset=LabMembership.objects.filter(role=LabMembership.Role.MEMBER)
					.select_related("author")
					.order_by("-shared_articles", "author_id"),
					to_attr="member_rows",
				),
			)
		)


@extend_schema_view(
	list=extend_schema(parameters=[*_AUTHORS_LIST_PARAMS, _AUTHOR_INCLUDE_PARAM]),
	retrieve=extend_schema(parameters=[_AUTHOR_ID_PATH_PARAM, _AUTHOR_INCLUDE_PARAM]),
	coauthors=extend_schema(parameters=[_AUTHOR_ID_PATH_PARAM]),
	by_team_subject=extend_schema(parameters=_AUTHORS_BY_TEAM_SUBJECT_PARAMS),
	by_team_category=extend_schema(parameters=_AUTHORS_BY_TEAM_CATEGORY_PARAMS),
)
class AuthorsViewSet(viewsets.ReadOnlyModelViewSet):
	"""
	Enhanced Authors API with sorting and filtering capabilities.

	# Query Parameters:

	- **author_id** - filter by specific author ID
	- **full_name** - search by author's full name (case-insensitive)
	- **given_name** - search by author's given name (case-insensitive)
	- **family_name** - search by author's family name (case-insensitive)
	- **orcid** - filter by ORCID identifier (case-insensitive contains search)
	- **country** - filter by country code (exact match, whatever the source; `country_source` in each result says whether it was set by hand, read from ORCID or worked out from the author's recent papers)
	- **sort_by** - 'article_count' (default: 'author_id')
	- **order** - 'asc' or 'desc' (default: 'desc' for article_count, 'asc' for others)
	- **team_id** - filter by team ID (required alongside category_slug/category_id; NOT required for subject_id/subjects_any)
	- **subject_id** - filter by subject ID
	- **subjects_any** - comma-separated subject IDs, OR semantics (e.g. `?subjects_any=1,10`)
	- **category_slug** - filter by team category slug (requires team_id)
	- **category_id** - filter by team category ID (requires team_id)
	- **date_from** - filter articles from this date (YYYY-MM-DD)
	- **date_to** - filter articles to this date (YYYY-MM-DD)
	- **timeframe** - 'year', 'month', 'week' (relative to current date)
	- **include** - `lab` adds a `lab` summary to each author (head or member only)

	# Examples:

	- Get specific author: `?author_id=380002`
	- Search by name: `?full_name=John%20Smith`
	- Search by given name: `?given_name=John`
	- Search by family name: `?family_name=Smith`
	- Filter by ORCID: `?orcid=0000-0000-0000-0001`
	- Filter by country: `?country=US`
	- Sort by article count: `?sort_by=article_count&order=desc`
	- Filter by timeframe: `?sort_by=article_count&timeframe=year`
	- Subject filter, no team_id needed: `?subject_id=5&sort_by=article_count`
	- Multi-subject OR filter: `?subjects_any=1,10&sort_by=article_count`
	- Team and subject filter: `?team_id=1&subject_id=5&sort_by=article_count`
	- Count per category: `?team_id=1&category_slug=natalizumab&sort_by=article_count&order=desc`
	- Category with ID: `?team_id=1&category_id=5&sort_by=article_count&order=desc`
	- Category with timeframe: `?team_id=1&category_slug=natalizumab&timeframe=year&sort_by=article_count`
	- Date range: `?date_from=2024-06-01&date_to=2024-12-31&team_id=1&subject_id=1&sort_by=article_count`

	# Pagination:
	Standard `page`/`page_size` pagination (`count`/`next`/`previous`/`results`
	envelope). Requests past offset 10,000 (`page * page_size`) return `400` —
	see HOUSE-LOAD-SPIKE-P2-QUERY-COST.md item 1. There is no `all_results`
	bypass on this endpoint; for a bulk/team-scoped read use
	`GET /authors/search/` instead, which supports `all_results=true`.
	"""

	serializer_class = AuthorSerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	pagination_class = CappedPageNumberPagination
	filter_backends = [django_filters.DjangoFilterBackend, filters.SearchFilter]
	filterset_class = AuthorFilter
	search_fields = ["full_name", "ORCID"]
	ordering_fields = ["author_id", "full_name", "country", "article_count"]
	ordering = ["author_id"]

	def get_queryset(self):
		queryset = Authors.objects.all()

		# --- Visibility: an author is reachable through their articles, so
		# they qualify when at least one carries a subject in scope. ---
		if hasattr(self.request, "visible_subject_ids"):
			queryset = queryset.filter(
				Exists(
					Articles.objects.filter(
						authors=OuterRef("pk"),
						subjects__in=self.request.visible_subject_ids,
					)
				)
			)

		# Get query parameters
		author_id = self.request.query_params.get("author_id")
		full_name = self.request.query_params.get("full_name")
		country = self.request.query_params.get("country")
		# sort_by feeds straight into order_by() below rather than going through
		# DjangoFilterBackend/OrderingFilter (this viewset's filter_backends has
		# no OrderingFilter), so an unrecognised value needs rejecting here or it
		# raises FieldError -> 500 instead of the silent-fallback behaviour every
		# other ordering param in this API has. self.ordering_fields is the
		# allowlist (also what the OpenApiParameter enum on `list` declares).
		sort_by = self.request.query_params.get("sort_by", "author_id")
		if sort_by not in self.ordering_fields:
			sort_by = "author_id"
		order = self.request.query_params.get(
			"order", "desc" if sort_by == "article_count" else "asc"
		)
		team_id = self.request.query_params.get("team_id")
		subject_id = self.request.query_params.get("subject_id")
		subjects_any_param = self.request.query_params.get("subjects_any")
		category_slug = self.request.query_params.get("category_slug")
		category_id = self.request.query_params.get("category_id")
		date_from = self.request.query_params.get("date_from")
		date_to = self.request.query_params.get("date_to")
		timeframe = self.request.query_params.get("timeframe")

		# Parse subjects_any into a list of ints, OR semantics -- same
		# comma-separated, invalid-pieces-dropped convention as
		# SubjectFilterMixin.filter_subjects_any on /articles/ and /trials/
		# (api/filters.py). Authors has no direct `subjects` field to hang
		# that mixin off of (it reaches subjects only via articles), so this
		# is reimplemented inline rather than shared.
		subjects_any_ids = None
		if subjects_any_param:
			subjects_any_ids = []
			for raw in subjects_any_param.split(","):
				raw = raw.strip()
				if not raw:
					continue
				try:
					subjects_any_ids.append(int(raw))
				except (TypeError, ValueError):
					continue

		# Apply simple filters first
		if author_id:
			try:
				author_id = int(author_id)
				queryset = queryset.filter(author_id=author_id)
			except ValueError:
				pass

		if full_name:
			# Use uppercase search for better performance with GIN index
			upper_value = full_name.upper()
			queryset = queryset.filter(ufull_name__contains=upper_value)

		if country:
			# Filter by country (exact match)
			queryset = queryset.filter(country=country)

		# Build date filter for articles
		date_filters = {}

		if timeframe:
			now = datetime.now()
			if timeframe == "year":
				date_from = now.replace(
					month=1, day=1, hour=0, minute=0, second=0, microsecond=0
				)
			elif timeframe == "month":
				date_from = now.replace(
					day=1, hour=0, minute=0, second=0, microsecond=0
				)
			elif timeframe == "week":
				# Get Monday of current week
				days_since_monday = now.weekday()
				date_from = now - timedelta(days=days_since_monday)
				date_from = date_from.replace(hour=0, minute=0, second=0, microsecond=0)

		if date_from:
			try:
				if isinstance(date_from, str):
					date_from = (
						parse_date(date_from)
						or datetime.strptime(date_from, "%Y-%m-%d").date()
					)
				date_filters["articles__published_date__gte"] = date_from
			except (ValueError, TypeError):
				pass

		if date_to:
			try:
				if isinstance(date_to, str):
					date_to = (
						parse_date(date_to)
						or datetime.strptime(date_to, "%Y-%m-%d").date()
					)
				date_filters["articles__published_date__lte"] = date_to
			except (ValueError, TypeError):
				pass

		# Apply team/subject/category filters using single-phase approach
		count_filters = {}  # Used for Count annotation on Authors queryset

		# Validate that team_id is provided when using category filters.
		#
		# subject_id/subjects_any are deliberately NOT included here (site-scoped
		# API visibility, Phase 2 item 2): a caller scoped to a site knows
		# subjects, not team_ids -- Subject.team is a plain FK, so a subject_id
		# already resolves unambiguously to one team with no help needed, and
		# requiring team_id anyway would make subject-based filtering unusable
		# for exactly that caller.
		#
		# category_slug/category_id keep the requirement. They ARE both
		# globally unique identifiers on their own (TeamCategory has both a
		# DB-level unique index on category_slug alone and one on category_id
		# as its PK -- verified against the schema, not just the model
		# declaration), so team_id adds nothing to disambiguate *identity*.
		# But count_filters below ANDs `articles__teams__id` (team_id) with
		# `articles__categories__id`/`__category_slug` (category) as two
		# independent predicates over two different M2M relations -- i.e. it
		# counts articles that are BOTH tagged to that team AND in that
		# category, not merely articles in a category that happens to belong
		# to that team. That is a real, separate narrowing, and TeamCategory
		# is outside the subject-based scope model this project touches
		# (CustomSetting.scope_subjects lists Subjects, never TeamCategory),
		# so there is no site-visibility reason to change it here.
		if (category_slug or category_id) and not team_id:
			# Return empty queryset if team_id is missing for category filtering
			return Authors.objects.none()

		if team_id:
			try:
				team_id = int(team_id)
				count_filters["articles__teams__id"] = team_id
			except ValueError:
				pass

		if subject_id:
			try:
				subject_id = int(subject_id)
				count_filters["articles__subjects__id"] = subject_id
			except ValueError:
				pass

		if subjects_any_ids:
			count_filters["articles__subjects__id__in"] = subjects_any_ids
		elif subjects_any_param and not subjects_any_ids:
			# subjects_any was given but every piece was invalid -- match
			# nothing, same convention as SubjectFilterMixin.filter_subjects_any.
			return Authors.objects.none()

		if category_slug:
			count_filters["articles__categories__category_slug"] = category_slug

		if category_id:
			try:
				category_id = int(category_id)
				count_filters["articles__categories__id"] = category_id
			except ValueError:
				pass

		# Add date filters to count filters
		count_filters.update(date_filters)

		# Build a visibility filter for the Count annotation so that
		# article_count always reflects only visible articles (sorting or
		# filtering by article_count would otherwise leak the size of what
		# the caller cannot read).
		has_org_scope = hasattr(self.request, "visible_subject_ids")
		org_q = (
			Q(articles__subjects__in=self.request.visible_subject_ids)
			if has_org_scope
			else Q()
		)

		# Add article count annotation for sorting
		if sort_by == "article_count":
			if count_filters:
				combined_q = (
					Q(**count_filters) & org_q if has_org_scope else Q(**count_filters)
				)
				queryset = queryset.annotate(
					article_count=Count("articles", filter=combined_q, distinct=True)
				).filter(article_count__gt=0)
			elif has_org_scope:
				queryset = queryset.annotate(
					article_count=Count("articles", filter=org_q, distinct=True)
				)
			else:
				queryset = queryset.annotate(
					article_count=Count("articles", distinct=True)
				)
		elif count_filters:
			# Even if not sorting by article_count, we still need to filter authors
			# to only those who have articles matching the criteria
			combined_q = (
				Q(**count_filters) & org_q if has_org_scope else Q(**count_filters)
			)
			queryset = queryset.annotate(
				article_count=Count("articles", filter=combined_q, distinct=True)
			).filter(article_count__gt=0)
		# NOTE: article_count/relevant_articles_count for the default (no
		# sort_by=article_count, no count_filters) case are deliberately NOT
		# annotated here. Annotating them on the full queryset forces
		# Postgres to evaluate a correlated subquery per author just to
		# compute pagination's COUNT(*) over the whole table. They're
		# attached to the paginated page only, in list() below.

		# Apply sorting
		if sort_by == "article_count":
			order_prefix = "-" if order == "desc" else ""
			queryset = queryset.order_by(f"{order_prefix}article_count", "author_id")
		else:
			# Default sorting by author_id or other fields
			order_prefix = "-" if order == "desc" else ""
			queryset = queryset.order_by(f"{order_prefix}{sort_by}")

		return with_author_lab(queryset, self.request)

	def list(self, request, *args, **kwargs):
		queryset = self.filter_queryset(self.get_queryset())
		page = self.paginate_queryset(queryset)
		target = page if page is not None else list(queryset)

		if target:
			visible_subject_ids = getattr(request, "visible_subject_ids", None)
			author_ids = [obj.author_id for obj in target]

			# article_count is already annotated on the page (via a cheap
			# Count()) whenever sort_by=article_count or count_filters were
			# applied in get_queryset(). Only fetch it here when it's
			# actually missing, so we don't pay for a correlated subquery
			# the serializer would just discard.
			needs_article_count = not hasattr(target[0], "article_count")

			annotations = {
				"_relevant_articles_count": author_articles_count_subquery(
					visible_subject_ids, relevant_only=True
				),
			}
			if needs_article_count:
				annotations["_article_count"] = author_articles_count_subquery(
					visible_subject_ids, relevant_only=False
				)

			counts_by_id = {
				row["author_id"]: row
				for row in Authors.objects.filter(author_id__in=author_ids)
				.annotate(**annotations)
				.values("author_id", *annotations.keys())
			}
			for obj in target:
				row = counts_by_id.get(obj.author_id, {})
				if needs_article_count:
					obj.article_count = row.get("_article_count", 0)
				obj.relevant_articles_count = row.get("_relevant_articles_count", 0)

		if page is not None:
			serializer = self.get_serializer(page, many=True)
			return self.get_paginated_response(serializer.data)
		serializer = self.get_serializer(target, many=True)
		return Response(serializer.data)

	@action(detail=False, methods=["get"])
	def by_team_subject(self, request):
		"""
		Get authors filtered by team and subject with article counts

		Parameters:
		- team_id (required): Team ID
		- subject_id (required): Subject ID
		- Additional filters from main queryset apply
		"""
		team_id = request.query_params.get("team_id")
		subject_id = request.query_params.get("subject_id")

		if not team_id or not subject_id:
			return Response(
				{"error": "Both team_id and subject_id are required"},
				status=status.HTTP_400_BAD_REQUEST,
			)

		queryset = self.filter_queryset(self.get_queryset())
		page = self.paginate_queryset(queryset)

		if page is not None:
			serializer = self.get_serializer(page, many=True)
			return self.get_paginated_response(serializer.data)

		serializer = self.get_serializer(queryset, many=True)
		return Response(serializer.data)

	@action(detail=False, methods=["get"])
	def by_team_category(self, request):
		"""
		Get authors filtered by team category with article counts

		Parameters:
		- team_id (required): Team ID
		- category_slug OR category_id (required): Team category slug or ID
		- Additional filters from main queryset apply
		"""
		team_id = request.query_params.get("team_id")
		category_slug = request.query_params.get("category_slug")
		category_id = request.query_params.get("category_id")

		if not team_id or (not category_slug and not category_id):
			return Response(
				{
					"error": "team_id and either category_slug or category_id are required"
				},
				status=status.HTTP_400_BAD_REQUEST,
			)

		queryset = self.filter_queryset(self.get_queryset())
		page = self.paginate_queryset(queryset)

		if page is not None:
			serializer = self.get_serializer(page, many=True)
			return self.get_paginated_response(serializer.data)

		serializer = self.get_serializer(queryset, many=True)
		return Response(serializer.data)

	@action(detail=True, methods=["get"])
	def coauthors(self, request, pk=None):
		"""Co-authors ordered by number of shared articles (desc)."""
		author = self.get_object()
		visible_subject_ids = getattr(request, "visible_subject_ids", None)

		shared = Articles.objects.filter(authors__author_id=author.author_id)
		if visible_subject_ids is not None:
			shared = shared.filter(subjects__in=visible_subject_ids)
		shared_ids = shared.values("article_id").distinct()

		coauthors_qs = (
			Authors.objects
			.filter(articles__article_id__in=shared_ids)
			.exclude(author_id=author.author_id)
			.annotate(
				shared_articles=Count(
					"articles", filter=Q(articles__article_id__in=shared_ids), distinct=True,
				),
				articles_count=author_articles_count_subquery(visible_subject_ids),
				relevant_articles_count=author_articles_count_subquery(
					visible_subject_ids, relevant_only=True,
				),
			)
			.order_by("-shared_articles", "author_id")
		)
		page = self.paginate_queryset(coauthors_qs)
		serializer = CoauthorSerializer(
			page if page is not None else coauthors_qs, many=True,
			context=self.get_serializer_context(),
		)
		if page is not None:
			return self.get_paginated_response(serializer.data)
		return Response(serializer.data)


###
# AUTHORIZATION
###
# The class below generates a new token at every successful call.
# But that token is not saved in the database and associated with the user.
# is that a problem?


class LoginView(TokenObtainPairView):
	permission_classes = (permissions.AllowAny,)


class ProtectedEndpointView(APIView):
	permission_classes = [permissions.IsAuthenticated]

	@extend_schema(responses=OpenApiTypes.OBJECT)
	def get(self, request):
		return Response({"message": "You have accessed the protected endpoint!"})


###
# TEAMS
###


class TeamsViewSet(viewsets.ReadOnlyModelViewSet):
	"""
	List teams that have opted into being listed.

	A team is listed when EITHER holds:

	  1. ``Team.api_listed`` is on -- the explicit publication switch, seeded
	     from the derived answer by ``sitesettings/0019``; or
	  2. the team owns a subject already in the caller's scope.

	Rule 1 alone was the first cut, and it is what the spec says literally. It
	has a cost that only shows up with a second tenant: a private site's own
	authenticated frontend could not list its own teams, because the teams of
	a private site are exactly the ones an operator marks unlisted. Rule 2
	buys that back without reopening anything -- a caller who can already read
	a team's articles and trials learns nothing new from its name.

	A flag is still the right primary answer, for the reason the spec gives:
	deriving listing purely from owned subjects cannot express an internal lab
	that contributes to public content but should not be named, nor a partner
	an organisation wants to credit that owns nothing in scope. Rule 2 only
	ever adds, so both of those stay expressible.

	It gates listing, not access. Being unlisted removes a team from this
	endpoint; it does not hide that team's content, which is governed by
	subject scope like everything else. Conflating the two is how a metadata
	switch quietly becomes a data-visibility switch.
	"""

	# get_queryset() below is what actually runs; this attribute exists because
	# the DRF router derives the URL basename from it, and it is set to the
	# narrower of the two rules so that any path which somehow skipped
	# get_queryset() would under-disclose rather than over-disclose.
	queryset = Team.objects.filter(api_listed=True).order_by("id")
	serializer_class = TeamSerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]

	def get_queryset(self):
		# Team.objects is ActiveTeamManager (is_active=True); soft-deleted
		# teams stay out either way.
		qs = Team.objects.all().order_by("id")
		if not hasattr(self.request, "visible_subject_ids"):
			# No middleware (management command, some tests). The flag is an
			# intrinsic property of the team rather than a per-caller scope,
			# so it still applies -- there is simply no rule 2 to add.
			return qs.filter(api_listed=True)
		owns_a_visible_subject = Subject.objects.filter(
			team_id=OuterRef("pk"), id__in=self.request.visible_subject_ids
		)
		# Exists() rather than a join on subjects, so the OR cannot duplicate
		# a team that owns several in-scope subjects and no DISTINCT is needed.
		return qs.filter(Q(api_listed=True) | Q(Exists(owns_a_visible_subject)))


###
# SUBJECTS
###

_SUBJECTS_ORDERING_PARAM = _ordering_param(
	["id", "subject_name", "team"],
	"Sort field, prefix with `-` for descending (default: id).",
)


@extend_schema_view(
	list=extend_schema(parameters=[_SUBJECTS_ORDERING_PARAM]),
)

class SubjectsViewSet(SubjectVisibilityMixin, viewsets.ReadOnlyModelViewSet):
	"""
	✅ **PREFERRED ENDPOINT**: This is the main subjects endpoint that supports filtering options.

	List all subjects in the database with optional team filtering.

	# Query Parameters:
	- **team_id** - filter by team ID (replaces /teams/{id}/subjects/)
	- **search** - search in subject name and description
	- **created_after** / **created_before** / **updated_after** / **updated_before** - date (`YYYY-MM-DD`) or ISO 8601 datetime bounds on when the subject was added or last changed
	- **ordering** - order by 'id', 'subject_name', 'team', 'created_at', 'updated_at' (add '-' for reverse; subjects with no recorded date sort last both ways)

	# Examples:
	- Filter by team: `/subjects/?team_id=1`
	- Search subjects: `/subjects/?search=multiple`
	- Team filter with search: `/subjects/?team_id=1&search=sclerosis`
	- Order by name: `/subjects/?ordering=subject_name`
	"""

	# The subject is the row itself -- no relation to traverse.
	_subject_filter_path = "id"
	_subject_filter_distinct = False
	queryset = Subject.objects.all().order_by("id")
	serializer_class = SubjectsSerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]
	filter_backends = [
		django_filters.DjangoFilterBackend,
		filters.SearchFilter,
		RecordDateOrderingFilter,
	]
	filterset_class = SubjectFilter
	search_fields = ["subject_name", "description"]
	ordering_fields = ["id", "subject_name", "team", "created_at", "updated_at"]
	ordering = ["id"]


class CategoriesByTeamAndSubject(viewsets.ModelViewSet):
	"""
	List all categories for a specific team and subject combination
	"""

	serializer_class = CategorySerializer
	permission_classes = [permissions.IsAuthenticatedOrReadOnly]

	def get_queryset(self):
		team_id = self.kwargs.get("team_id")
		subject_id = self.kwargs.get("subject_id")
		visible_subject_ids = getattr(self.request, "visible_subject_ids", None)
		if hasattr(self.request, "visible_org_ids"):
			if not Team.objects.filter(
				id=team_id, organization_id__in=self.request.visible_org_ids
			).exists():
				raise Http404
		# The team_id check above is the org-keyed validation the spec keeps
		# for team-addressed routes; it says nothing about the subject. Scope
		# the requested subject too, or naming an out-of-scope subject_id
		# returns that subject's categories and counts.
		if visible_subject_ids is not None and int(subject_id) not in visible_subject_ids:
			raise Http404
		# See CategoryViewSet.get_queryset / _category_through_count_subquery:
		# do NOT annotate both relations with Count(..., distinct=True) in
		# one query — that fans out to an articles x trials cross product
		# per category and spilled Postgres's hash aggregate to disk in
		# production.
		return (
			TeamCategory.objects.filter(team__id=team_id, subjects__id=subject_id)
			.annotate(
				article_count_annotated=_category_through_count_subquery(
					ArticleCategoryAssignment, "articles", visible_subject_ids
				),
				trials_count_annotated=_category_through_count_subquery(
					TrialCategoryAssignment, "trials", visible_subject_ids
				),
				patents_count_annotated=_category_through_count_subquery(
					PatentCategoryAssignment,
					"patents",
					getattr(self.request, "visible_patent_subject_ids", None),
				),
				medicines_count_annotated=_category_medicines_count_subquery(
					getattr(self.request, "visible_medicine_subject_ids", None)
				),
			)
			.order_by("-id")
		)


class ArticleSearchView(
	BodyParamsAsQueryParamsMixin, CSVStreamingMixin, BulkExportThrottleMixin, generics.ListAPIView
):
	"""
	Advanced search for articles by title and abstract (summary).

	This endpoint accepts both GET and POST requests with team_id and subject_id
	parameters, along with optional search parameters. Every filter on
	ArticleFilter works identically on both verbs — for GET, put them on the
	query string; for POST, put them in the JSON body. BodyParamsAsQueryParamsMixin
	merges the body into query_params before filtering, so both paths run
	through the same DjangoFilterBackend/OrderingFilter code; if the same filter
	key is set in both places, the query string wins. team_id and subject_id are
	the exception — they're forced from the body on POST (identity_params),
	both for get_queryset()'s own validation and for ArticleFilter's identically
	named fields, so a mismatched query-string team_id/subject_id has no effect
	at all rather than silently narrowing the filterset against a different
	team/subject than the one validated.

	Parameters (can be sent as query params for GET or in request body for POST):
	- title: Search only in title field
	- summary: Search only in summary/abstract field
	- search: Search in both title and summary fields
	- team_id: Required - Team ID to filter articles by (must be provided)
	- subject_id: Required - Subject ID to filter articles by (must be provided)
	- page: Page number for pagination (default: 1)
	- page_size: Number of results per page (default: 10, max: 100)
	- all_results: Set to 'true' to retrieve all results without pagination (useful for CSV export)
	- ordering: Order results by field (e.g., -discovery_date, -published_date, title, article_id)

	Every other ArticleFilter field also applies here, e.g.
	published_date_after / published_date_before, discovery_date_after /
	discovery_date_before, relevant, subjects,
	open_access:
	- Published in 2023: /articles/search/?team_id=1&subject_id=1&published_date_after=2023-01-01&published_date_before=2023-12-31
	- A lab's papers in a subject: /articles/search/?team_id=1&subject_id=1&lab_id=606

	Prefer GET where practical — it's cacheable and linkable. POST exists for
	`search` strings with long boolean expressions that would exceed practical
	URL length limits.

	Results are ordered by discovery date (newest first) by default.

	To download all search results as CSV, add format=csv and all_results=true to the query parameters.
	Example: /articles/search/?team_id=1&subject_id=1&search=covid&format=csv&all_results=true
	"""

	serializer_class = ArticleSerializer
	permission_classes = [
		permissions.AllowAny
	]  # Allow access to anyone since we require team_id and subject_id
	# `search` is parsed by build_search_q inside ArticleFilter.filter_search,
	# for both GET query params and POST body (merged in by
	# BodyParamsAsQueryParamsMixin). DRF's SearchFilter is omitted so it can't
	# AND a naive token match on top and break boolean queries. See
	# ArticleViewSet.
	filter_backends = [
		django_filters.DjangoFilterBackend,
		filters.OrderingFilter,
	]
	filterset_class = ArticleFilter
	ordering_fields = ["discovery_date", "published_date", "title", "article_id"]
	ordering = ["-discovery_date"]  # Default ordering by newest first
	pagination_class = FlexiblePagination
	http_method_names = ["get", "post"]  # Support both GET and POST
	# team_id/subject_id are also ArticleFilter fields; force them from the body
	# on POST so a mismatched query-string value can't leak into the filterset.
	# See BodyParamsAsQueryParamsMixin.
	identity_params = frozenset({"team_id", "subject_id"})

	def get_queryset(self):
		# This method handles both GET and POST requests
		if self.request.method == "GET":
			params = self.request.query_params
		else:
			params = self.request.data

		# Extract required parameters
		team_id = params.get("team_id")
		subject_id = params.get("subject_id")

		# Validate required parameters
		if not team_id or not subject_id:
			return Articles.objects.none()

		# Cast to int early — non-numeric values get a 404 rather than a 500.
		try:
			team_id = int(team_id)
			subject_id = int(subject_id)
		except (TypeError, ValueError):
			raise Http404

		# Visibility check: hidden teams return 404 (before the broad except block)
		if hasattr(self.request, "visible_org_ids"):
			if not Team.objects.filter(
				id=team_id, organization_id__in=self.request.visible_org_ids
			).exists():
				raise Http404

		# Visibility check: the requested subject_id must itself be in the
		# caller's subject scope. The team check above only proves the team's
		# ORGANISATION is reachable -- a reachable org can still own a subject
		# outside the caller's site scope (Phase 4 site-scoped visibility), and
		# without this check that subject's articles would be returned in
		# full, unfiltered by ScopedSerializerMixin (which only strips a
		# HIDDEN subject nested *inside* an otherwise-visible row, not a row
		# selected entirely because of one).
		if hasattr(self.request, "visible_subject_ids"):
			if subject_id not in self.request.visible_subject_ids:
				raise Http404

		try:
			# Filter via a correlated Exists() subquery instead of joining the
			# teams/subjects M2M tables and calling .distinct() on the outer
			# queryset — DISTINCT-ing every serialized column defeats DRF's
			# paginator COUNT(*) at scale. See OrgVisibilityMixin.get_queryset.
			match_subq = Articles.objects.filter(
				pk=OuterRef("pk"), teams__id=team_id, subjects__id=subject_id
			)
			queryset = Articles.objects.filter(Exists(match_subq))

			# Prefetch related objects to avoid N+1 queries
			queryset = queryset.prefetch_related(
				Prefetch(
					"ml_predictions_detail",
					queryset=_latest_ml_predictions_queryset(),
				),
				"authors",
				"teams",
				Prefetch("subjects", queryset=Subject.objects.select_related("team")),
				"sources",
				"categories",
				"publication_types",
				Prefetch("mesh_headings", queryset=_mesh_headings_queryset()),
				Prefetch(
					"article_subject_relevances",
					queryset=ArticleSubjectRelevance.objects.select_related("subject__team"),
				),
				Prefetch(
					"trial_references",
					queryset=visible_trial_references_queryset(
						getattr(self.request, "visible_subject_ids", None)
					),
				),
			)

			# Prefetch the caller's ArticleSiteContent (only for ?include=editorial)
			# so the serializer's editorial field doesn't issue one query per article. Mirrors
			# ArticleViewSet.get_queryset.
			if editorial_requested(self.request):
				queryset = queryset.prefetch_related(
					Prefetch(
						"site_contents",
						queryset=article_site_contents(self.request),
						to_attr="_prefetched_site_contents",
					)
				)

			return queryset
		except (AttributeError, TypeError, ValueError) as e:
			# Malformed search params (e.g. a non-string title/summary/search
			# from a JSON POST body): return no matches, but log it so a genuine
			# bug can't hide as an empty result. Anything unexpected propagates.
			logging.getLogger(__name__).warning(
				"ArticleSearchView: ignoring malformed search params (%s)", e
			)
			return Articles.objects.none()

	@extend_schema(
		request={
			"application/json": filterset_request_schema(
				ArticleFilter,
				required=["team_id", "subject_id"],
				extra_properties={"include": _INCLUDE_BODY_SCHEMA},
				extra_description=(
					"Every ArticleFilter field is accepted here (identical semantics "
					"to the matching GET query parameter — see /articles/). "
					"team_id and subject_id are required. `include` (only value: "
					"`editorial`) is also accepted in the body."
				),
			),
		},
		responses={200: OpenApiTypes.OBJECT, 400: ErrorResponseSerializer, 404: ErrorResponseSerializer},
	)
	def post(self, request, *args, **kwargs):
		# For POST requests, validate required parameters
		team_id = request.data.get("team_id")
		subject_id = request.data.get("subject_id")

		if not team_id or not subject_id:
			return Response(
				{"error": "Missing required parameters: team_id, subject_id"},
				status=400,
			)

		try:
			team_id = int(team_id)
			subject_id = int(subject_id)
		except (TypeError, ValueError):
			return Response(
				{"error": "team_id and subject_id must be integers"}, status=400
			)

		try:
			# Check if team and subject exist
			Team.objects.get(id=team_id)
			Subject.objects.get(id=subject_id, team_id=team_id)
		except Team.DoesNotExist:
			return Response({"error": f"Team with ID {team_id} not found"}, status=404)
		except Subject.DoesNotExist:
			return Response(
				{
					"error": f"Subject with ID {subject_id} not found or does not belong to team {team_id}"
				},
				status=404,
			)

		# Delegate to the list method which uses get_queryset
		return self.list(request, *args, **kwargs)

	@extend_schema(parameters=[_INCLUDE_PARAM])
	def get(self, request, *args, **kwargs):
		# Validate required parameters for GET requests
		team_id = request.query_params.get("team_id")
		subject_id = request.query_params.get("subject_id")

		if not team_id or not subject_id:
			return Response(
				{"error": "Missing required parameters: team_id, subject_id"},
				status=400,
			)

		try:
			team_id = int(team_id)
			subject_id = int(subject_id)
		except (TypeError, ValueError):
			return Response(
				{"error": "team_id and subject_id must be integers"}, status=400
			)

		try:
			# Check if team and subject exist
			Team.objects.get(id=team_id)
			Subject.objects.get(id=subject_id, team_id=team_id)
		except Team.DoesNotExist:
			return Response({"error": f"Team with ID {team_id} not found"}, status=404)
		except Subject.DoesNotExist:
			return Response(
				{
					"error": f"Subject with ID {subject_id} not found or does not belong to team {team_id}"
				},
				status=404,
			)

		# Delegate to the list method
		return self.list(request, *args, **kwargs)


class TrialSearchView(
	BodyParamsAsQueryParamsMixin, CSVStreamingMixin, BulkExportThrottleMixin, generics.ListAPIView
):
	"""
	Advanced search for clinical trials by title, summary, scientific title, and
	recruitment status.

	This endpoint accepts both GET and POST requests with team_id and subject_id
	parameters, along with optional search parameters. Every filter on
	TrialFilter works identically on both verbs — for GET, put them on the query
	string; for POST, put them in the JSON body. BodyParamsAsQueryParamsMixin
	merges the body into query_params before filtering, so both paths run
	through the same DjangoFilterBackend/OrderingFilter code; if the same filter
	key is set in both places, the query string wins. team_id and subject_id are
	the exception — they're forced from the body on POST (identity_params),
	both for get_queryset()'s own validation and for TrialFilter's identically
	named fields, so a mismatched query-string team_id/subject_id has no effect
	at all rather than silently narrowing the filterset against a different
	team/subject than the one validated.

	Parameters (can be sent as query params for GET or in request body for POST):
	- title: Search only in title field
	- summary: Search only in summary/abstract field
	- search: Search in title, summary, and scientific title fields
	- status: Filter by recruitment status (e.g., 'Recruiting', 'Completed')
	- team_id: Required - Team ID to filter trials by (must be provided)
	- subject_id: Required - Subject ID to filter trials by (must be provided)
	- page: Page number for pagination (default: 1)
	- page_size: Number of results per page (default: 10, max: 100)
	- all_results: Set to 'true' to retrieve all results without pagination (useful for CSV export)
	- ordering: Order results by field (e.g., -discovery_date, -published_date, title, trial_id, -last_updated)

	Every other TrialFilter field also applies here, e.g.
	date_registration_after / date_registration_before, discovery_date_after /
	discovery_date_before, has_results,
	phase_normalized, country, sponsor_id:
	- Registered in 2024: /trials/search/?team_id=1&subject_id=1&date_registration_after=2024-01-01&date_registration_before=2024-12-31

	Prefer GET where practical — it's cacheable and linkable. POST exists for
	`search` strings with long boolean expressions that would exceed practical
	URL length limits.

	Results are ordered by discovery date (newest first) by default.

	To download all search results as CSV, add format=csv and all_results=true to the query parameters.
	Example: /trials/search/?team_id=1&subject_id=1&search=covid&format=csv&all_results=true
	"""

	serializer_class = TrialSerializer
	permission_classes = [
		permissions.AllowAny
	]  # Allow access to anyone since we require team_id and subject_id
	# `search` is parsed by build_search_q inside TrialFilter.filter_search, for
	# both GET query params and POST body (merged in by
	# BodyParamsAsQueryParamsMixin). DRF's SearchFilter is omitted so it can't
	# AND a naive token match on top and break boolean queries. See
	# ArticleViewSet.
	filter_backends = [
		django_filters.DjangoFilterBackend,
		filters.OrderingFilter,
	]
	filterset_class = TrialFilter
	ordering_fields = [
		"discovery_date",
		"published_date",
		"title",
		"trial_id",
		"last_updated",
	]
	ordering = ["-discovery_date"]  # Default ordering by newest first
	pagination_class = FlexiblePagination
	http_method_names = ["get", "post"]  # Support both GET and POST
	# team_id/subject_id are also TrialFilter fields; force them from the body
	# on POST so a mismatched query-string value can't leak into the filterset.
	# See BodyParamsAsQueryParamsMixin.
	identity_params = frozenset({"team_id", "subject_id"})

	def get_queryset(self):
		# This method handles both GET and POST requests
		if self.request.method == "GET":
			params = self.request.query_params
		else:
			params = self.request.data

		# Extract required parameters
		team_id = params.get("team_id")
		subject_id = params.get("subject_id")

		# Validate required parameters
		if not team_id or not subject_id:
			return Trials.objects.none()

		# Cast to int early — non-numeric values get a 404 rather than a 500.
		try:
			team_id = int(team_id)
			subject_id = int(subject_id)
		except (TypeError, ValueError):
			raise Http404

		# Visibility check: hidden teams return 404 (before the broad except block)
		if hasattr(self.request, "visible_org_ids"):
			if not Team.objects.filter(
				id=team_id, organization_id__in=self.request.visible_org_ids
			).exists():
				raise Http404

		# Visibility check: the requested subject_id must itself be in the
		# caller's subject scope -- see the identical guard in
		# ArticleSearchView.get_queryset for why the team check alone is not
		# enough.
		if hasattr(self.request, "visible_subject_ids"):
			if subject_id not in self.request.visible_subject_ids:
				raise Http404

		try:
			# Check if team and subject exist
			team = Team.objects.get(id=team_id)
			subject = Subject.objects.get(id=subject_id, team=team)
		except (Team.DoesNotExist, Subject.DoesNotExist):
			return Trials.objects.none()

		# Filter via a correlated Exists() subquery instead of joining the
		# teams/subjects M2M tables and calling .distinct() on the outer
		# queryset — DISTINCT-ing every serialized column defeats DRF's
		# paginator COUNT(*) at scale. See OrgVisibilityMixin.get_queryset.
		match_subq = Trials.objects.filter(pk=OuterRef("pk"), teams=team, subjects=subject)
		queryset = Trials.objects.filter(Exists(match_subq))

		# Prefetch related objects to avoid N+1 queries
		queryset = queryset.prefetch_related(
			"sources",
			"categories",
			# Scoped to visible_subject_ids -- see
			# visible_article_references_queryset's docstring (PR #863 review
			# finding 2). subject_id itself is already validated against
			# visible_subject_ids above, but a trial can carry OTHER,
			# out-of-scope subjects too, and so can an article it references.
			Prefetch(
				"article_references",
				queryset=visible_article_references_queryset(
					getattr(self.request, "visible_subject_ids", None)
				),
			),
			"trial_countries",
			# Nested subjects on TrialSerializer. select_related("team") is
			# required because SubjectsSerializer.team_id uses source="team.id"
			# — a plain prefetch still costs a query per nested subject.
			# Mirrors TrialViewSet.get_queryset; this view builds its own
			# queryset and inherits none of that.
			Prefetch("subjects", queryset=Subject.objects.select_related("team")),
		)

		# Prefetch the caller's TrialOrgContent (only for ?include=editorial)
		# so the serializer's editorial field doesn't issue one query per trial. Mirrors
		# TrialViewSet.get_queryset.
		if editorial_requested(self.request):
			queryset = queryset.prefetch_related(
				Prefetch(
					"org_contents",
					queryset=TrialOrgContent.objects.filter(
						organization_id__in=editorial_org_ids(self.request)
					),
					to_attr="_prefetched_org_contents",
				)
			)

		return queryset

	@extend_schema(
		request={
			"application/json": filterset_request_schema(
				TrialFilter,
				required=["team_id", "subject_id"],
				extra_properties={"include": _INCLUDE_BODY_SCHEMA},
				extra_description=(
					"Every TrialFilter field is accepted here (identical semantics "
					"to the matching GET query parameter — see /trials/). "
					"team_id and subject_id are required. `include` (only value: "
					"`editorial`) is also accepted in the body."
				),
			),
		},
		responses={200: OpenApiTypes.OBJECT, 400: ErrorResponseSerializer, 404: ErrorResponseSerializer},
	)
	def post(self, request, *args, **kwargs):
		# For POST requests, validate required parameters
		team_id = request.data.get("team_id")
		subject_id = request.data.get("subject_id")

		if not team_id or not subject_id:
			return Response(
				{"error": "Missing required parameters: team_id, subject_id"},
				status=400,
			)

		try:
			team_id = int(team_id)
			subject_id = int(subject_id)
		except (TypeError, ValueError):
			return Response(
				{"error": "team_id and subject_id must be integers"}, status=400
			)

		try:
			# Check if team and subject exist
			Team.objects.get(id=team_id)
			Subject.objects.get(id=subject_id, team_id=team_id)
		except Team.DoesNotExist:
			return Response({"error": f"Team with ID {team_id} not found"}, status=404)
		except Subject.DoesNotExist:
			return Response(
				{
					"error": f"Subject with ID {subject_id} not found or does not belong to team {team_id}"
				},
				status=404,
			)

		# Delegate to the list method which uses get_queryset
		return self.list(request, *args, **kwargs)

	@extend_schema(parameters=[_INCLUDE_PARAM])
	def get(self, request, *args, **kwargs):
		# Validate required parameters for GET requests
		team_id = request.query_params.get("team_id")
		subject_id = request.query_params.get("subject_id")

		if not team_id or not subject_id:
			return Response(
				{"error": "Missing required parameters: team_id, subject_id"},
				status=400,
			)

		try:
			team_id = int(team_id)
			subject_id = int(subject_id)
		except (TypeError, ValueError):
			return Response(
				{"error": "team_id and subject_id must be integers"}, status=400
			)

		try:
			# Check if team and subject exist
			Team.objects.get(id=team_id)
			Subject.objects.get(id=subject_id, team_id=team_id)
		except Team.DoesNotExist:
			return Response({"error": f"Team with ID {team_id} not found"}, status=404)
		except Subject.DoesNotExist:
			return Response(
				{
					"error": f"Subject with ID {subject_id} not found or does not belong to team {team_id}"
				},
				status=404,
			)

		# Delegate to the list method
		return self.list(request, *args, **kwargs)


class AuthorSearchView(BodyParamsAsQueryParamsMixin, generics.ListAPIView):
	"""
	Advanced search for authors by full name.

	Supports both GET and POST requests with required team_id and subject_id
	parameters. Filtering by full_name is case-insensitive and allows partial
	matches. Pagination and CSV export options mirror the article search
	endpoint. `include=lab` (query parameter, or a body field on POST) adds each
	author's lab summary; CSV output never carries it.
	"""

	serializer_class = AuthorSerializer
	permission_classes = [permissions.AllowAny]
	filter_backends = [filters.SearchFilter, django_filters.DjangoFilterBackend]
	filterset_class = AuthorFilter
	search_fields = ["full_name"]
	pagination_class = FlexiblePagination
	http_method_names = ["get", "post"]
	# team_id/subject_id/full_name are also AuthorFilter fields (team_id/
	# subject_id are read directly in get_queryset for scoping, not via the
	# filterset — but the filterset has no team_id/subject_id field so those
	# two are moot here; full_name is the one that matters). Force full_name
	# from the body on POST so a mismatched query-string value can't leak into
	# the filterset. See BodyParamsAsQueryParamsMixin.
	identity_params = frozenset({"team_id", "subject_id", "full_name"})

	def _check_team_visibility(self, team_id):
		"""Raise Http404 if team_id is not in the caller's visible orgs."""
		if hasattr(self.request, "visible_org_ids"):
			if not Team.objects.filter(
				id=team_id, organization_id__in=self.request.visible_org_ids
			).exists():
				raise Http404

	def _check_subject_visibility(self, subject_id):
		"""Raise Http404 if subject_id is not in the caller's subject scope.

		The team check above only proves the team's ORGANISATION is
		reachable; a reachable org can still own a subject outside the
		caller's site scope (Phase 4 site-scoped visibility). Without this,
		get_queryset() would select author_ids from articles carrying this
		subject before any scoping applied to the rows themselves -- only
		the article_count/relevant_articles_count annotations were subject
		-scoped, so a hidden-only author would still be returned, just with
		a zero count (PR #863 review findings 1 and 5).
		"""
		if hasattr(self.request, "visible_subject_ids"):
			if int(subject_id) not in self.request.visible_subject_ids:
				raise Http404

	def get_queryset(self):
		params = (
			self.request.query_params
			if self.request.method == "GET"
			else self.request.data
		)

		team_id = params.get("team_id")
		subject_id = params.get("subject_id")

		if not team_id or not subject_id:
			return Authors.objects.none()

		try:
			author_ids = (
				Articles.objects.filter(teams__id=team_id, subjects__id=subject_id)
				.values_list("authors", flat=True)
				.distinct()
			)

			queryset = Authors.objects.filter(author_id__in=author_ids).order_by(
				"author_id"
			)

			full_name = params.get("full_name")
			if full_name:
				# URL decode the full_name parameter to handle %20 spaces and other encoded characters
				from urllib.parse import unquote

				full_name = unquote(full_name)
				# Use the new full_name database field for more efficient searching
				queryset = queryset.filter(full_name__icontains=full_name)

			queryset = queryset.annotate(
				article_count=author_articles_count_subquery(
					getattr(self.request, "visible_subject_ids", None), relevant_only=False
				),
				relevant_articles_count=author_articles_count_subquery(
					getattr(self.request, "visible_subject_ids", None), relevant_only=True,
				)
			)

			return with_author_lab(queryset, self.request)
		except (AttributeError, TypeError, ValueError) as e:
			# Malformed search params (e.g. a non-string full_name from a JSON
			# POST body): return no matches, but log it so a genuine bug can't
			# hide as an empty result. Anything unexpected propagates.
			logging.getLogger(__name__).warning(
				"AuthorSearchView: ignoring malformed search params (%s)", e
			)
			return Authors.objects.none()

	@extend_schema(
		request={
			"application/json": {
				"type": "object",
				"properties": {
					"team_id": {"type": "integer", "description": "Required. Team ID to scope authors by."},
					"subject_id": {"type": "integer", "description": "Required. Subject ID to scope authors by."},
					"include": {
						"type": "string",
						"enum": ["lab"],
						"description": _AUTHOR_INCLUDE_PARAM.description,
					},
					**filterset_request_schema(AuthorFilter)["properties"],
				},
				"required": ["team_id", "subject_id"],
			},
		},
		responses={200: OpenApiTypes.OBJECT, 400: ErrorResponseSerializer, 404: ErrorResponseSerializer},
	)
	def post(self, request, *args, **kwargs):
		# For POST requests, validate required parameters
		team_id = request.data.get("team_id")
		subject_id = request.data.get("subject_id")

		if not team_id or not subject_id:
			return Response(
				{"error": "Missing required parameters: team_id, subject_id"},
				status=400,
			)

		try:
			# Check if team and subject exist
			Team.objects.get(id=team_id)
			Subject.objects.get(id=subject_id, team_id=team_id)
		except Team.DoesNotExist:
			return Response({"error": f"Team with ID {team_id} not found"}, status=404)
		except Subject.DoesNotExist:
			return Response(
				{
					"error": f"Subject with ID {subject_id} not found or does not belong to team {team_id}"
				},
				status=404,
			)

		self._check_team_visibility(team_id)
		self._check_subject_visibility(subject_id)
		return self.list(request, *args, **kwargs)

	@extend_schema(parameters=[_AUTHOR_INCLUDE_PARAM])
	def get(self, request, *args, **kwargs):
		# Validate required parameters for GET requests
		team_id = request.query_params.get("team_id")
		subject_id = request.query_params.get("subject_id")

		if not team_id or not subject_id:
			return Response(
				{"error": "Missing required parameters: team_id, subject_id"},
				status=400,
			)

		try:
			# Check if team and subject exist
			Team.objects.get(id=team_id)
			Subject.objects.get(id=subject_id, team_id=team_id)
		except Team.DoesNotExist:
			return Response({"error": f"Team with ID {team_id} not found"}, status=404)
		except Subject.DoesNotExist:
			return Response(
				{
					"error": f"Subject with ID {subject_id} not found or does not belong to team {team_id}"
				},
				status=404,
			)

		self._check_team_visibility(team_id)
		self._check_subject_visibility(subject_id)
		# Delegate to the list method
		return self.list(request, *args, **kwargs)


###
# STATS
###


@extend_schema(
	summary="List publicly readable sites",
	description=(
		"Sites whose API is public, as {site_id, domain, name}. This is the "
		"discovery entry point for callers that need a site_id and do not have "
		"one, so it is deliberately UNSCOPED -- it cannot require the thing it "
		"exists to provide. Everything it returns is already public."
	),
	responses=PublicSiteSerializer(many=True),
)
class PublicSitesView(APIView):
	"""Sites with `api_public = True`.

	Unscoped by design. Site-scoped API visibility (Phase 3) fails closed
	when an anonymous caller names no site AND the public union is
	ambiguous -- two or more api_public sites exist with nothing to pick
	one (gregory.site_resolution.NoSiteResolvedError). That leaves a new
	consumer unable to call anything in that situation: it needs a
	site_id, and nothing else would tell it which exist. This endpoint
	breaks that circle.

	Read-only, no auth, no pagination -- the list is a handful of rows and
	changes when a site is onboarded, which is rare.
	"""

	permission_classes = [permissions.AllowAny]

	def get(self, request):
		# Shared with the 400 body gregory.site_resolution.NoSiteResolvedError
		# raises when an anonymous caller's request is ambiguous between two
		# or more api_public sites (Phase 3 of site-scoped API visibility) --
		# one code path, so the two can never disagree about which sites
		# exist. PublicSiteSerializer above is schema-only (see its
		# @extend_schema): public_sites() already returns plain
		# {site_id, domain, name} dicts in that exact shape.
		return Response(public_sites())


def _tenant_shows_patents(site_id, *, public_only) -> bool:
	"""Whether patents are reachable through this tenant: some settings row in
	the same slice of the site that supplies its scope has ``patents_enabled``
	on and a non-empty scope. Asked of the scope itself (rather than reading a
	flag off one row) because a site can have a public and a private settings
	row, and the visibility layer counts rows, not sites."""
	from gregory.visibility import site_scope_subject_ids

	return bool(site_scope_subject_ids(site_id, public_only=public_only, patents=True))


def _tenant_shows_medicines(site_id, *, public_only) -> bool:
	"""Whether EMA medicines are reachable through this tenant: the same rule as
	``_tenant_shows_patents``, on ``medicines_enabled``."""
	from gregory.visibility import site_scope_subject_ids

	return bool(site_scope_subject_ids(site_id, public_only=public_only, medicines=True))


@extend_schema(
	summary="List MCP tenants",
	description=(
		"Sites offering a research assistant (MCP): api_public sites with "
		"CustomSetting.mcp_enabled=True and a non-empty scope_subjects, plus, "
		"for a caller holding a site-bound API key, that caller's own site if "
		"it is a tenant -- whether or not that site is api_public. Unlike "
		"GET /sites/, this can therefore include a private site, but only to "
		"the key that owns it. Anonymous callers, signed-in users, and a key "
		"with no usable site all get the same list: every public tenant. "
		"Never gated by site resolution -- it answers the same way "
		"regardless of how many public sites exist, unlike content "
		"endpoints, which fail closed when that is ambiguous. Ordered by "
		"site_id, with no pagination. Carries Vary: Authorization, since the "
		"answer depends on the caller's key."
	),
	responses=McpTenantSerializer(many=True),
)
class McpTenantsView(APIView):
	"""Sites offering a research assistant (MCP), for the MCP server (and a
	private tenant's own key holder) to read.

	A separate endpoint from GET /sites/ (PublicSitesView) on purpose --
	see PublicSiteSerializer's docstring. /sites/ is unscoped public
	discovery and stays exactly as it is; this one carries MCP
	configuration (prompts, documents, a description written for the
	model) and, for a site-bound key, that caller's own private tenant.
	Folding the two together would leak a private site's existence and
	authored content to anyone who could call the unscoped one.

	Who sees what:
	  - Anonymous, a signed-in user, or an invalid/expired key -> every
	    public tenant.
	  - A valid key whose site belongs to its organisation -> every public
	    tenant, plus its own site if that site is a tenant (mcp_enabled and
	    a non-empty scope), whether or not it is api_public.
	  - A key with no site, or a site outside its organisation -> the same
	    as anonymous.

	Deliberately does NOT read request.visible_subject_ids: for an
	anonymous caller with two or more api_public sites, reading it raises
	gregory.site_resolution.NoSiteResolvedError (a 400) -- the fail-closed
	behaviour every content endpoint needs, but not this one. Like
	GET /sites/, this endpoint answers with no site indicator at all.
	"""

	permission_classes = [permissions.AllowAny]

	#: EditorTenantsView sets this: list every mcp_enabled site, public or not.
	include_all_mcp_sites = False

	def get(self, request):
		from django.contrib.sites.models import Site
		from django.utils.cache import patch_vary_headers

		from gregory.visibility import api_key_site_id, site_scope_subject_ids
		from sitesettings.models import CustomSetting, SiteMcpDocument, SiteMcpPrompt

		# --- Public tenants: one settings row per site (lowest setting_id
		# wins, matching public_sites()'s tie-break), api_public AND
		# mcp_enabled, and a non-empty PUBLIC scope. ---
		public_settings_qs = (
			CustomSetting.objects.filter(api_public=True, mcp_enabled=True)
			.select_related("site")
			.order_by("site__domain", "setting_id")
		)
		tenants: dict[int, tuple] = {}
		seen_site_ids = set()
		for setting in public_settings_qs:
			if setting.site_id in seen_site_ids:
				continue
			seen_site_ids.add(setting.site_id)
			subject_ids = site_scope_subject_ids(setting.site_id, public_only=True)
			if subject_ids:
				tenants[setting.site_id] = (
					setting,
					subject_ids,
					_tenant_shows_patents(setting.site_id, public_only=True),
					_tenant_shows_medicines(setting.site_id, public_only=True),
				)

		# --- Every MCP site, private included, for the MCP server's editor
		# mount (EditorTenantsView). Replaces the public-only list above, and
		# lists each site with its full published scope, since an editor reads
		# all of it. A public settings row represents its site when it has one,
		# so `api_public` says whether the site has public data at all. ---
		if self.include_all_mcp_sites:
			tenants = {}
			seen_site_ids = set()
			for setting in (
				CustomSetting.objects.filter(mcp_enabled=True)
				.select_related("site")
				.order_by("site__domain", "-api_public", "setting_id")
			):
				if setting.site_id in seen_site_ids:
					continue
				seen_site_ids.add(setting.site_id)
				subject_ids = site_scope_subject_ids(setting.site_id, public_only=False)
				if subject_ids:
					tenants[setting.site_id] = (
						setting,
						subject_ids,
						_tenant_shows_patents(setting.site_id, public_only=False),
						_tenant_shows_medicines(setting.site_id, public_only=False),
					)

		# --- The caller's own site, if a site-bound key names one. Computed
		# AFTER the public loop above, so if the site is ALSO a public
		# tenant it is overwritten here rather than listed twice -- using
		# the full (public_only=False) scope, which is what the API returns
		# to the same key. ---
		own_site_id = api_key_site_id(request)
		if own_site_id is not None:
			own_setting = (
				CustomSetting.objects.filter(site_id=own_site_id, mcp_enabled=True)
				.order_by("setting_id")
				.first()
			)
			if own_setting is not None:
				subject_ids = site_scope_subject_ids(own_site_id, public_only=False)
				if subject_ids:
					tenants[own_site_id] = (
						own_setting,
						subject_ids,
						_tenant_shows_patents(own_site_id, public_only=False),
						_tenant_shows_medicines(own_site_id, public_only=False),
					)

		site_ids_sorted = sorted(tenants.keys())
		sites_by_id = {
			site.id: site
			for site in Site.objects.filter(id__in=site_ids_sorted).prefetch_related(
				Prefetch(
					"mcp_prompts",
					queryset=SiteMcpPrompt.objects.filter(is_active=True),
				),
				Prefetch(
					"mcp_documents",
					queryset=SiteMcpDocument.objects.filter(is_active=True),
				),
			)
		}

		payload = []
		for site_id in site_ids_sorted:
			setting, subject_ids, patents_enabled, medicines_enabled = tenants[site_id]
			site = sites_by_id[site_id]
			payload.append(
				{
					"site_id": site_id,
					"domain": site.domain,
					"name": site.name,
					"title": setting.title,
					"api_public": setting.api_public,
					"mcp_description": setting.mcp_description,
					"patents_enabled": patents_enabled,
					"medicines_enabled": medicines_enabled,
					"subjects": list(
						Subject.objects.filter(id__in=subject_ids)
						.order_by("id")
						.values("id", "subject_name")
					),
					"prompts": [
						{
							"name": prompt.name,
							"title": prompt.title,
							"description": prompt.description,
							"template": prompt.template,
							"arguments": prompt.arguments,
						}
						for prompt in site.mcp_prompts.all()
					],
					"documents": [
						{
							"slug": document.slug,
							"title": document.title,
							"description": document.description,
							"mime_type": document.mime_type,
							"body": document.body,
						}
						for document in site.mcp_documents.all()
					],
				}
			)

		serializer = McpTenantSerializer(payload, many=True)
		response = Response(serializer.data)
		patch_vary_headers(response, ["Authorization"])
		return response


def stats_payload_cache_key(team_id_list, visible_subject_ids, subject_ids):
	"""Cache key for StatsView's whole-payload cache (layer 1).

	Module-level and shared with the tests rather than built inline: the key
	has three independent components and every one of them is load-bearing,
	so a test that rebuilds the string by hand drifts silently the moment one
	is added -- which is exactly what happened when the caller-scope
	component went in.

	  team_id_list         the requested ?team= narrowing; also the namespace
	                       for the per-subject-row cache (layer 2), so a row
	                       computed under one team scope is never served
	                       under another.
	  visible_subject_ids  the CALLER's own scope. Two site-bound API keys
	                       belonging to the same organisation resolve to the
	                       same team scope and, with no ?subject=, the same
	                       "subj:all" -- but to different payloads and
	                       different by_subject rosters. Without this
	                       component one site is served the other's numbers
	                       and subject names (PR #863 review finding 7).
	                       Hashed to bound key length for the DB cache.
	  subject_ids          the explicit ?subject=/?site= narrowing.
	"""
	team_part = (
		"all"
		if team_id_list is None
		else ",".join(str(i) for i in sorted(team_id_list))
	)
	scope_part = (
		"noscope"
		if visible_subject_ids is None
		else hashlib.sha256(
			json.dumps(sorted(visible_subject_ids)).encode()
		).hexdigest()[:32]
	)
	subject_part = (
		"all"
		if subject_ids is None
		else ",".join(str(i) for i in sorted(set(subject_ids)))
	)
	return f"stats:{team_part}:scope:{scope_part}:subj:{subject_part}"


class StatsView(APIView):
	"""
	Returns aggregate statistics about the data in the system.

	Filters
	-------
	?team=1,2,3
	    Scope to one or more teams (comma-separated integer IDs).
	?site=1,2
	    Scope to the subjects one or more sites publish (their
	    CustomSetting.scope_subjects). This is the filter to reach for now
	    that visibility is site-scoped; it is sugar for ?subject= with that
	    site's scope, and intersects with an explicit ?subject= rather than
	    overriding it. A site the caller cannot reach 404s, like any other
	    unreachable scope.
	?organization=1,2  (alias: ?org=)  [DEPRECATED]
	    Scope to one or more organisations (comma-separated integer IDs).
	    When combined with ?team=, the effective scope is the intersection:
	    teams that belong to the requested org(s).

	    Deprecated because organisations are no longer the visibility unit --
	    a site is. It still works, and still means exactly what it always
	    meant, which is the point: silently redefining a documented parameter
	    is the failure this project exists to prevent. Prefer ?site=.
	?subject=1,2
	    Scope to one or more subjects (comma-separated integer IDs, OR/union
	    semantics). Adds a ``by_subject`` breakdown to the payload, listing
	    every in-scope subject (including zero-count ones) with its own
	    articles/trials/authors/sources counts. Per-subject subscriber counts
	    are deliberately omitted — see docs/03-api-and-rss-feeds.md.

	All three params are validated against ``request.visible_org_ids``
	(set by VisibleOrgMiddleware). A team, org, or subject that is not visible
	to the caller returns 404 so that existence is not leaked. When the
	middleware attribute is absent (management commands, tests bypassing
	middleware) the visibility check is skipped and the params still narrow
	the queryset.

	A subject that is visible but outside the requested ``?team=``/``?organization=``
	scope does not 404 — it returns a well-formed, all-zero payload, matching
	the existing ``?team=`` + ``?organization=`` intersection behaviour.

	Results are short-lived cached (STATS_CACHE_TTL seconds, default 600) using
	Django's database cache so all gunicorn workers share the same value.
	"""

	permission_classes = [permissions.AllowAny]

	@extend_schema(
		parameters=[
			OpenApiParameter(
				"team",
				OpenApiTypes.STR,
				OpenApiParameter.QUERY,
				description="Scope to one or more teams (comma-separated integer IDs), e.g. ?team=1,2,3.",
			),
			_INCLUDE_PUBLIC_PARAM,
			OpenApiParameter(
				"site",
				OpenApiTypes.STR,
				OpenApiParameter.QUERY,
				description=(
					"Scope to the subjects one or more sites publish "
					"(comma-separated integer site IDs). Sugar for ?subject= "
					"with that site's scope; intersects with an explicit "
					"?subject= rather than overriding it."
				),
			),
			OpenApiParameter(
				"organization",
				OpenApiTypes.STR,
				OpenApiParameter.QUERY,
				deprecated=True,
				description=(
					"DEPRECATED — prefer ?site=. Scope to one or more "
					"organisations (comma-separated integer IDs). Alias: org. "
					"Organisations are no longer the visibility unit; this "
					"still works and still means what it always meant."
				),
			),
			OpenApiParameter(
				"org",
				OpenApiTypes.STR,
				OpenApiParameter.QUERY,
				deprecated=True,
				description="DEPRECATED — alias for organization. Prefer ?site=.",
			),
			OpenApiParameter(
				"subject",
				OpenApiTypes.STR,
				OpenApiParameter.QUERY,
				description=(
					"Scope to one or more subjects (comma-separated integer IDs, OR "
					"semantics). Adds a by_subject breakdown to the payload."
				),
			),
		],
		responses={200: GlobalStatsSerializer, 400: ErrorResponseSerializer, 404: ErrorResponseSerializer},
	)
	def get(self, request):
		from urllib.parse import urlparse
		from subscriptions.models import Subscribers

		# Both scopes are live here: ?team=/?organization= are org-keyed
		# parameters validated against visible_org_ids, while the subject
		# roster and every content count are subject-scoped (Phase 4).
		visible_org_ids = getattr(request, "visible_org_ids", None)
		visible_subject_ids = getattr(request, "visible_subject_ids", None)

		# --- Parse ?team= -----------------------------------------------
		team_param = request.query_params.get("team", None)
		team_ids = None
		if team_param:
			try:
				team_ids = [int(t.strip()) for t in team_param.split(",") if t.strip()]
			except ValueError:
				return Response(
					{
						"error": "Invalid team parameter. Expected integer or comma-separated integers."
					},
					status=status.HTTP_400_BAD_REQUEST,
				)

		# --- Parse ?organization= (alias ?org=) -------------------------
		org_param = request.query_params.get(
			"organization"
		) or request.query_params.get("org")
		org_ids = None
		if org_param:
			try:
				org_ids = [int(o.strip()) for o in org_param.split(",") if o.strip()]
			except ValueError:
				return Response(
					{
						"error": "Invalid organization parameter. Expected integer or comma-separated integers."
					},
					status=status.HTTP_400_BAD_REQUEST,
				)

		# --- Parse ?subject= ---------------------------------------------
		subject_param = request.query_params.get("subject")
		subject_ids = None
		if subject_param:
			try:
				subject_ids = [
					int(s.strip()) for s in subject_param.split(",") if s.strip()
				]
			except ValueError:
				return Response(
					{
						"error": "Invalid subject parameter. Expected integer or comma-separated integers."
					},
					status=status.HTTP_400_BAD_REQUEST,
				)

		# --- Parse ?site= -------------------------------------------------
		# Sugar for "?subject= everything this site publishes". Resolved here
		# rather than carried separately so it goes through exactly the same
		# visibility validation, 404 behaviour and cache key as ?subject=.
		# Combined with an explicit ?subject=, the two intersect -- a filter
		# can only ever narrow.
		site_param = request.query_params.get("site")
		if site_param:
			try:
				site_ids = [int(x.strip()) for x in site_param.split(",") if x.strip()]
			except ValueError:
				return Response(
					{
						"error": "Invalid site parameter. Expected integer or comma-separated integers."
					},
					status=status.HTTP_400_BAD_REQUEST,
				)
			from sitesettings.models import CustomSetting

			# Validate EVERY requested site, not the union. Unioning first and
			# checking only that the result is non-empty lets
			# ?site=<reachable>,<unknown> succeed on the strength of the
			# reachable one, silently ignoring the other -- so a caller
			# probing site IDs cannot tell a real site from a typo, and a
			# request that named something it cannot see still gets an
			# answer. Each site must resolve to at least one subject the
			# caller can already see, or the whole request 404s.
			scope_by_site = {}
			for row in (
				CustomSetting.objects.filter(site_id__in=site_ids)
				.exclude(scope_subjects__isnull=True)
				.values_list("site_id", "scope_subjects__id")
			):
				scope_by_site.setdefault(row[0], set()).add(row[1])

			site_subject_ids = set()
			for requested in site_ids:
				reachable = scope_by_site.get(requested, set())
				if visible_subject_ids is not None:
					reachable = reachable & set(visible_subject_ids)
				# Covers all three cases the same way, deliberately: the site
				# does not exist, it exists with an empty scope, or its whole
				# scope is outside what this caller may see. Distinguishing
				# them in the response would leak which site IDs are real.
				if not reachable:
					raise Http404
				site_subject_ids |= reachable
			subject_ids = (
				sorted(site_subject_ids)
				if subject_ids is None
				else sorted(set(subject_ids) & site_subject_ids)
			)
			if not subject_ids:
				raise Http404

		# --- Visibility validation (no extra DB queries for org check) --
		if org_ids and visible_org_ids is not None:
			if not set(org_ids).issubset(visible_org_ids):
				raise Http404

		# Team-visibility check against the requested team_ids.
		#
		# When ?organization= is NOT given, effective_org_ids below resolves
		# to exactly visible_org_ids, so a standalone
		# `Team.objects.filter(id__in=team_ids, organization_id__in=visible_org_ids)`
		# here would be the identical predicate to the team_id_list query run
		# a few lines down — i.e. the same SELECT executed twice. We skip it
		# in that case and instead derive visibility from team_id_list's
		# length once it's resolved (see below): any requested team missing
		# from the result was invisible to the caller.
		#
		# When ?organization= IS given, effective_org_ids narrows to org_ids
		# (a subset of visible_org_ids), which is NOT equivalent: a team that
		# is visible to the caller but simply doesn't belong to the requested
		# org(s) must yield a zero count, not a 404 (see
		# OrgAndTeamIntersectionTest.test_team_not_in_org_returns_zero_not_404).
		# That distinction requires the broader visible_org_ids check to run
		# as its own query, independent of the org-narrowed scoping query.
		if team_ids and visible_org_ids is not None and org_ids is not None:
			visible = Team.objects.filter(
				id__in=team_ids, organization_id__in=visible_org_ids
			)
			if visible.count() != len(set(team_ids)):
				raise Http404

		# --- Resolve effective org scope --------------------------------
		# org_ids already validated as a subset of visible_org_ids above,
		# so the effective set is exactly org_ids when given.
		if org_ids is not None:
			effective_org_ids = set(org_ids)
		else:
			effective_org_ids = visible_org_ids  # may be None (middleware absent)

		# --- Resolve in-scope team IDs (one query, reused for all counts)
		# When there is no scoping at all, fall through to .objects.all()
		# to preserve teamless articles/trials in the unscoped count.
		fully_unscoped = effective_org_ids is None and not team_ids

		if not fully_unscoped:
			teams_qs = Team.objects.all()
			if effective_org_ids is not None:
				teams_qs = teams_qs.filter(organization_id__in=effective_org_ids)
			if team_ids:
				teams_qs = teams_qs.filter(id__in=team_ids)
			team_id_list = list(teams_qs.values_list("id", flat=True))
		else:
			team_id_list = None

		# Deferred team-visibility check for the common (?organization=
		# absent) case: team_id_list above already ran the
		# id__in=team_ids / organization_id__in=visible_org_ids predicate,
		# so reuse its result instead of re-querying.
		if (
			team_ids
			and visible_org_ids is not None
			and org_ids is None
			and len(team_id_list) != len(set(team_ids))
		):
			raise Http404

		# --- Resolve subjects (one query: visibility + scope + roster) ---
		# When ?subject= is absent, this is the in-scope roster used for
		# by_subject; when present, it's looked up WITHOUT the team narrowing
		# (applied in Python below), because the team narrowing is what
		# distinguishes a 404 from an all-zero payload (decision 7 in
		# docs/spec-stats-subject-filter.md).
		subj_qs = Subject.objects.all()
		if visible_subject_ids is not None:
			# Subject scope, not the owning team's organisation (Phase 4).
			subj_qs = subj_qs.filter(id__in=visible_subject_ids)
		if subject_ids is not None:
			subj_qs = subj_qs.filter(id__in=subject_ids)
		elif team_id_list is not None:
			subj_qs = subj_qs.filter(team_id__in=team_id_list)
		visible_subjects = list(
			subj_qs.values("id", "subject_name", "team_id").order_by("subject_name")
		)

		if (
			subject_ids is not None
			and visible_org_ids is not None
			and len(visible_subjects) != len(set(subject_ids))
		):
			raise Http404

		if subject_ids is not None:
			effective_subject_ids = [
				s["id"]
				for s in visible_subjects
				if team_id_list is None or s["team_id"] in team_id_list
			]
			by_subject_roster = [
				s
				for s in visible_subjects
				if team_id_list is None or s["team_id"] in team_id_list
			]
		else:
			# No explicit ?subject=/?site=. The content counts below must
			# still be scoped, or an article, trial, source or subscriber
			# attached only to an out-of-scope subject inflates /stats/ while
			# being absent from every list endpoint -- the totals would
			# describe data the caller cannot reach (PR #863 review finding
			# 6). visible_subjects is already exactly the right default: it
			# was filtered by visible_subject_ids above, and narrowed by
			# ?team= when one was given.
			#
			# Stays None when the middleware is absent, so management commands
			# and middleware-bypassing tests keep their unscoped behaviour --
			# the same fallback contract as SubjectVisibilityMixin.
			effective_subject_ids = (
				None
				if visible_subject_ids is None
				else [s["id"] for s in visible_subjects]
			)
			by_subject_roster = visible_subjects

		apply_subject = effective_subject_ids is not None

		# --- Cache lookup -----------------------------------------------
		# team_part is also the namespace for the per-subject-row cache
		# (layer 2, see the by_subject facet below) — reused as-is so a row
		# computed under one team scope is never served under another.
		team_part = (
			"all"
			if team_id_list is None
			else ",".join(str(i) for i in sorted(team_id_list))
		)
		cache_key = stats_payload_cache_key(
			team_id_list, visible_subject_ids, subject_ids
		)
		cached = cache.get(cache_key)
		if cached is not None:
			return Response(cached)

		# --- Counts (single join per queryset) --------------------------
		if fully_unscoped and not apply_subject:
			articles_count = Articles.objects.count()
			trials_count = Trials.objects.count()
			authors_count = Authors.objects.count()
			subscribers_count = Subscribers.objects.filter(active=True).count()
			sources_qs = Sources.objects.all()
		else:
			# .order_by().values(pk).distinct().count() instead of .distinct().count():
			# the latter runs DISTINCT over every column (incl. Authors.biography,
			# a free-text field), forcing Postgres to dedupe full rows across the
			# join instead of just primary keys — ~5x slower at prod scale. The
			# .order_by() clears Meta.ordering (Articles orders by -discovery_date
			# by default), which would otherwise sneak a second column into the
			# DISTINCT and defeat the point.
			#
			# The team join is kept even when only ?subject= is given: an
			# article belonging solely to a non-visible team could carry a
			# subject the caller can see, and filtering on subject alone
			# would leak it into the count.
			articles_qs = Articles.objects.all()
			if team_id_list is not None:
				articles_qs = articles_qs.filter(teams__in=team_id_list)
			if apply_subject:
				articles_qs = articles_qs.filter(subjects__in=effective_subject_ids)
			articles_count = (
				articles_qs.order_by().values("article_id").distinct().count()
			)

			trials_qs = Trials.objects.all()
			if team_id_list is not None:
				trials_qs = trials_qs.filter(teams__in=team_id_list)
			if apply_subject:
				trials_qs = trials_qs.filter(subjects__in=effective_subject_ids)
			trials_count = (
				trials_qs.order_by().values("trial_id").distinct().count()
			)

			# Exists/OuterRef, not chained .filter() calls: Authors has no direct
			# team/subject columns, so team and subject can only be pinned to the
			# SAME article via a correlated subquery. Two chained
			# .filter(articles__teams__in=...).filter(articles__subjects__in=...)
			# calls each re-join Authors->Articles independently, so an author
			# with one article in the team and an unrelated article carrying the
			# subject would be counted — wrong. This also drops the DISTINCT
			# entirely (Exists is a boolean per author, not a fan-out join).
			authors_qs = Authors.objects.all()
			if team_id_list is not None or apply_subject:
				article_match = Articles.objects.filter(authors=OuterRef("pk"))
				if team_id_list is not None:
					article_match = article_match.filter(teams__in=team_id_list)
				if apply_subject:
					article_match = article_match.filter(
						subjects__in=effective_subject_ids
					)
				authors_qs = authors_qs.filter(Exists(article_match))
			authors_count = authors_qs.count()

			# A single filter() call, not chained ones: Subscribers reaches both
			# team and subject through the same subscriptions (Lists) relation,
			# so both predicates must land on one filter() call to force a single
			# join — a subscriber on List A (team T, no subject) and List B
			# (other team, this subject) must NOT count for ?team=T&subject=S.
			sub_filters = {"active": True}
			if team_id_list is not None:
				sub_filters["subscriptions__team__in"] = team_id_list
			if apply_subject:
				sub_filters["subscriptions__subjects__in"] = effective_subject_ids
			subscribers_count = (
				Subscribers.objects.filter(**sub_filters)
				.order_by()
				.values("subscriber_id")
				.distinct()
				.count()
			)

			# Sources has a direct FK to Team and to Subject — no distinct needed.
			sources_qs = Sources.objects.all()
			if team_id_list is not None:
				sources_qs = sources_qs.filter(team_id__in=team_id_list)
			if apply_subject:
				sources_qs = sources_qs.filter(subject_id__in=effective_subject_ids)

		# --- Sources domain aggregation (single pass) -------------------
		def extract_domain(url):
			if not url:
				return None
			try:
				return urlparse(url).netloc or None
			except Exception:
				return None

		source_data = list(sources_qs.values("link", "source_for", "subject_id"))

		all_domains = set()
		type_domains = {}
		domain_feed_count = {}
		subject_domains = {}  # subject_id -> set of netlocs, for by_subject sources
		for s in source_data:
			d = extract_domain(s["link"])
			if d:
				all_domains.add(d)
				type_domains.setdefault(s["source_for"], set()).add(d)
				domain_feed_count[d] = domain_feed_count.get(d, 0) + 1
				if s["subject_id"] is not None:
					subject_domains.setdefault(s["subject_id"], set()).add(d)

		sources_by_type = {k: len(v) for k, v in type_domains.items()}
		sources_by_domain = sorted(
			[{"domain": d, "count": c} for d, c in domain_feed_count.items()],
			key=lambda x: x["count"],
			reverse=True,
		)

		# --- by_subject facet --------------------------------------------
		# Per-(team scope, subject) row cache (layer 2), separate from the
		# whole-payload cache (layer 1, keyed by cache_key above): the same
		# row is identical no matter which OTHER subjects were requested
		# alongside it, so a warm row is reused across every ?subject=
		# combination over the same team scope instead of being recomputed
		# per combination. `sources` and `subject_name` are deliberately
		# left out of the cached value — both come for free from data this
		# call already fetched (subject_domains / the roster), so caching
		# them would only add a staleness surface for no gain.
		by_subject = []
		if by_subject_roster:
			row_keys = {
				s["id"]: f"stats:subjrow:{team_part}:{s['id']}"
				for s in by_subject_roster
			}
			cached_rows = cache.get_many(list(row_keys.values()))
			missing_ids = [
				sid for sid, key in row_keys.items() if key not in cached_rows
			]

			if missing_ids:
				subj_articles = self._subject_counts(Articles, missing_ids, team_id_list)
				subj_trials = self._subject_counts(Trials, missing_ids, team_id_list)
				subj_authors = self._subject_counts(
					Articles, missing_ids, team_id_list, count_field="articles__authors"
				)
				fresh_rows = {
					row_keys[sid]: {
						"articles": subj_articles.get(sid, 0),
						"trials": subj_trials.get(sid, 0),
						"authors": subj_authors.get(sid, 0),
					}
					for sid in missing_ids
				}
				cache.set_many(fresh_rows, settings.STATS_CACHE_TTL)
				cached_rows.update(fresh_rows)

			by_subject = [
				{
					"subject_id": s["id"],
					"subject_name": s["subject_name"],
					**cached_rows[row_keys[s["id"]]],
					"sources": len(subject_domains.get(s["id"], ())),
				}
				for s in by_subject_roster
			]

		payload = {
			"articles": articles_count,
			"trials": trials_count,
			"subscribers": subscribers_count,
			"authors": authors_count,
			"sources": {
				"total": len(all_domains),
				"by_type": sources_by_type,
				"by_domain": sources_by_domain,
			},
			"by_subject": by_subject,
		}
		cache.set(cache_key, payload, settings.STATS_CACHE_TTL)
		return Response(payload)

	@staticmethod
	def _subject_counts(model, subject_ids, team_id_list, count_field=None):
		"""Per-subject distinct count of ``count_field`` (default: model pk).

		Aggregates off ``model.subjects.through`` so each of articles/trials/
		authors is one grouped query, regardless of caller-side filtering.
		"""
		through = model.subjects.through
		src = model._meta.model_name  # "articles" / "trials"
		qs = through.objects.filter(subject_id__in=subject_ids)
		if team_id_list is not None:
			qs = qs.filter(**{f"{src}__teams__in": team_id_list})
		rows = qs.values("subject_id").annotate(
			count=Count(count_field or f"{src}_id", distinct=True)
		)
		return {r["subject_id"]: r["count"] for r in rows}
