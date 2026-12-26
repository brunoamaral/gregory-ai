from django.contrib import admin
from django.utils.html import format_html
from django.urls import path, reverse
from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse, HttpResponse, HttpResponseForbidden
import csv
from io import StringIO
from django.core.management import call_command
from django.core.management.base import CommandError
from django.contrib.admin.utils import unquote
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.db.models.functions import TruncDate, TruncWeek, TruncMonth
from django.utils import timezone
from django.contrib import messages
from datetime import timedelta
from django import forms
from django.forms import BaseInlineFormSet
from .models import (
	Subscribers,
	Lists,
	FailedNotification,
	ListSubscription,
	SubscriberSiteProfile,
	Announcement,
	AnnouncementRecipient,
	SuppressionEvent,
	EmailMessage,
	EmailEvent,
	AuthorOutreachCampaign,
	AuthorOutreach,
	AuthorContactOptOut,
)
from .forms import ListsAdminForm, AnnouncementAdminForm
from gregory.models import OrganizationSite, Team
from sitesettings.models import CustomSetting
from subscriptions.management.commands.utils.get_credentials import (
	get_postmark_credentials,
	resolve_postmark_credentials,
)
from subscriptions.utils.render_email_body import strip_scheme
from subscriptions.utils.suppression import (
	deactivate_subscribers,
	forget_subscriptions,
	lock_subscribers,
	record_admin_switch_off,
	resolve_after_admin_reenable,
)
from subscriptions.utils.author_outreach import eligible_authors
from subscriptions.utils.announcement_send import (
	render_announcement_email,
	render_announcement_text,
)


class SubscriberSiteProfileInline(admin.TabularInline):
	model = SubscriberSiteProfile
	extra = 0
	fields = ["site", "profile", "created_at", "updated_at"]
	readonly_fields = ["created_at", "updated_at"]
	verbose_name = "Site Profile"
	verbose_name_plural = "Site Profiles"


class ListSubscriptionInline(admin.TabularInline):
	"""Shows which lists this subscriber belongs to, with consent metadata."""

	model = ListSubscription
	extra = 0
	fields = [
		"list",
		"is_active",
		"consent_method",
		"consent_source_site",
		"consent_ip",
		"subscribed_at",
		"unsubscribed_at",
	]
	readonly_fields = [
		"consent_ip",
		"consent_source_site",
		"consent_method",
		"subscribed_at",
		"unsubscribed_at",
	]
	verbose_name = "List Subscription"
	verbose_name_plural = "List Subscriptions"


class FailedNotificationFormSet(BaseInlineFormSet):
	"""Limits the inline to the 5 most recent failed notifications.

	The limit is applied here — after the formset has already filtered by the
	parent Subscriber instance — to avoid the 'cannot filter a sliced queryset'
	error that would occur if the slice were applied in the inline's own
	get_queryset().
	"""

	def get_queryset(self):
		return super().get_queryset().order_by("-created_at")[:5]


class FailedNotificationInline(admin.TabularInline):
	"""Shows the last 5 failed notifications for this subscriber (read-only)."""

	model = FailedNotification
	formset = FailedNotificationFormSet
	extra = 0
	max_num = 0
	can_delete = False
	fields = ["list", "reason", "created_at"]
	readonly_fields = ["list", "reason", "created_at"]
	verbose_name = "Failed Notification"
	verbose_name_plural = "Last 5 Failed Notifications"

	def has_add_permission(self, request, obj=None):
		return False


class SubscriptionListFilter(admin.SimpleListFilter):
	"""Filter subscribers by the list they are subscribed to."""

	title = "list"
	parameter_name = "list"

	def lookups(self, request, model_admin):
		from gregory.admin import get_user_organizations

		user_orgs = get_user_organizations(request.user)
		if user_orgs is not None:
			qs = Lists.objects.filter(team__organization__id__in=user_orgs)
		else:
			qs = Lists.objects.all()
		return qs.values_list("list_id", "list_name").order_by("list_name")

	def queryset(self, request, queryset):
		if self.value():
			return queryset.filter(
				list_subscriptions__list_id=self.value(),
				list_subscriptions__is_active=True,
			)
		return queryset


class SubscriberAdmin(admin.ModelAdmin):
	"""Admin for subscribers.

	The `active` column/filter is the subscriber's GLOBAL email switch: active=False
	means they receive no email from any list (a master opt-out), independent of the
	per-list subscriptions shown in the inline below. It is distinct from the
	"Total Active Subscribers" analytics chart/KPIs, which count someone as active when
	they hold at least one active list subscription rather than by this flag. (Some
	other analytics endpoints — e.g. profile distribution and recent subscribers — do
	still filter on this flag.) See the Subscribers.active help text and the
	make_active/make_inactive actions.
	"""

	list_display = [
		"first_name",
		"last_name",
		"email",
		"active",
		"list_names",
		"number_of_subscriptions",
		"created_at",
	]
	list_filter = ["active", SubscriptionListFilter, "created_at"]
	search_fields = ["first_name", "last_name", "email"]
	actions = ["make_active", "make_inactive", "export_csv", "add_to_list"]
	readonly_fields = ["created_at", "updated_at", "unsubscribe_token"]
	inlines = [
		SubscriberSiteProfileInline,
		ListSubscriptionInline,
		FailedNotificationInline,
	]

	def get_queryset(self, request):
		from gregory.admin import get_user_organizations

		qs = super().get_queryset(request)
		qs = qs.annotate(
			active_subscription_count=Count(
				"list_subscriptions",
				filter=Q(list_subscriptions__is_active=True),
				distinct=True,
			)
		).prefetch_related("list_subscriptions__list")
		user_orgs = get_user_organizations(request.user)
		if user_orgs is not None:
			qs = qs.filter(
				list_subscriptions__list__team__organization__id__in=user_orgs
			).distinct()
		return qs

	def _get_scoped_org_ids(self, request):
		"""
		Return the effective org ID filter for the current user/request.
		- Superusers: honour the ?org= param; if absent return None (all orgs).
		- Non-superusers: always restricted to their own orgs; ?org= param is ignored.
		"""
		from gregory.admin import get_user_organizations

		user_orgs = get_user_organizations(request.user)
		if request.user.is_superuser:
			org_param = request.GET.get("org")
			if org_param:
				try:
					return [int(org_param)]
				except (ValueError, TypeError):
					pass
			return None
		return user_orgs

	def get_urls(self):
		urls = super().get_urls()
		custom_urls = [
			path(
				"analytics/",
				self.admin_site.admin_view(self.analytics_view),
				name="subscriptions_subscribers_analytics",
			),
			path(
				"analytics/data/",
				self.admin_site.admin_view(self.analytics_data),
				name="subscriptions_subscribers_analytics_data",
			),
			path(
				"analytics/list-distribution/",
				self.admin_site.admin_view(self.analytics_list_distribution),
				name="subscriptions_subscribers_analytics_list_distribution",
			),
			path(
				"analytics/profile-distribution/",
				self.admin_site.admin_view(self.analytics_profile_distribution),
				name="subscriptions_subscribers_analytics_profile_distribution",
			),
			path(
				"analytics/recent-subscribers/",
				self.admin_site.admin_view(self.analytics_recent_subscribers),
				name="subscriptions_subscribers_analytics_recent_subscribers",
			),
			path(
				"analytics/recent-unsubscriptions/",
				self.admin_site.admin_view(self.analytics_recent_unsubscriptions),
				name="subscriptions_subscribers_analytics_recent_unsubscriptions",
			),
			path(
				"analytics/list-activity/",
				self.admin_site.admin_view(self.analytics_list_activity),
				name="subscriptions_subscribers_analytics_list_activity",
			),
			path(
				"analytics/organisations/",
				self.admin_site.admin_view(self.analytics_organisations),
				name="subscriptions_subscribers_analytics_organisations",
			),
			path(
				"analytics/teams/",
				self.admin_site.admin_view(self.analytics_teams),
				name="subscriptions_subscribers_analytics_teams",
			),
			path(
				"analytics/available-lists/",
				self.admin_site.admin_view(self.analytics_available_lists),
				name="subscriptions_subscribers_analytics_available_lists",
			),
		]
		return custom_urls + urls

	def analytics_view(self, request):
		context = {
			"title": "Subscriber Analytics",
			"opts": self.model._meta,
			"has_view_permission": self.has_view_permission(request),
			"is_superuser": request.user.is_superuser,
		}
		return render(
			request, "admin/subscriptions/subscribers/analytics.html", context
		)

	def analytics_organisations(self, request):
		"""Return organisations the current user may filter by."""
		from organizations.models import Organization
		from gregory.admin import get_user_organizations

		user_orgs = get_user_organizations(request.user)
		qs = Organization.objects.all()
		if user_orgs is not None:
			qs = qs.filter(id__in=user_orgs)
		orgs = [{"id": o.id, "name": o.name} for o in qs.order_by("name")]
		return JsonResponse({"organisations": orgs})

	def analytics_teams(self, request):
		"""Return teams scoped to the effective org."""
		org_ids = self._get_scoped_org_ids(request)
		qs = Team.objects.filter(is_active=True)
		if org_ids is not None:
			qs = qs.filter(organization__id__in=org_ids)
		teams = [{"id": t.id, "name": t.name} for t in qs.order_by("name")]
		return JsonResponse({"teams": teams})

	def analytics_available_lists(self, request):
		"""Return lists scoped to the effective org (and optionally a team)."""
		org_ids = self._get_scoped_org_ids(request)
		team_param = request.GET.get("team")
		qs = Lists.objects.all()
		if org_ids is not None:
			qs = qs.filter(team__organization__id__in=org_ids)
		if team_param:
			try:
				qs = qs.filter(team_id=int(team_param))
			except (ValueError, TypeError):
				pass
		lists = [
			{"id": l.list_id, "name": l.list_name} for l in qs.order_by("list_name")
		]
		return JsonResponse({"lists": lists})

	def analytics_data(self, request):
		from datetime import date as date_type

		# Determine range and granularity from query param
		range_param = request.GET.get("range", "30d")
		RANGES = {
			"7d": (7, TruncDate, "%Y-%m-%d"),
			"30d": (30, TruncDate, "%Y-%m-%d"),
			"90d": (90, TruncWeek, "%Y-%m-%d"),
			"365d": (365, TruncMonth, "%Y-%m"),
		}
		if range_param == "custom":
			start_str = request.GET.get("start", "")
			end_str = request.GET.get("end", "")
			try:
				start_date = date_type.fromisoformat(start_str)
				end_date = date_type.fromisoformat(end_str)
			except (ValueError, TypeError):
				return JsonResponse({"error": "Invalid custom date range"}, status=400)
			if end_date < start_date:
				start_date, end_date = end_date, start_date
			span = (end_date - start_date).days
			if span <= 60:
				trunc_fn, date_fmt = TruncDate, "%Y-%m-%d"
			elif span <= 180:
				trunc_fn, date_fmt = TruncWeek, "%Y-%m-%d"
			else:
				trunc_fn, date_fmt = TruncMonth, "%Y-%m"
		else:
			if range_param not in RANGES:
				range_param = "30d"
			days, trunc_fn, date_fmt = RANGES[range_param]
			end_date = timezone.now().date()
			start_date = end_date - timedelta(days=days - 1)

		# Build full period sequence for zero-filling
		if trunc_fn is TruncDate:
			period_range = []
			d = start_date
			while d <= end_date:
				period_range.append(d)
				d += timedelta(days=1)
		elif trunc_fn is TruncWeek:
			# ISO week starts on Monday
			from datetime import date

			period_range = []
			d = start_date - timedelta(days=start_date.weekday())
			while d <= end_date:
				period_range.append(d)
				d += timedelta(weeks=1)
		else:  # TruncMonth
			from datetime import date

			period_range = []
			d = start_date.replace(day=1)
			while d <= end_date:
				period_range.append(d)
				# advance to first day of next month
				if d.month == 12:
					d = date(d.year + 1, 1, 1)
				else:
					d = date(d.year, d.month + 1, 1)

		def _build_series(qs, date_field):
			counts = (
				qs.annotate(period=trunc_fn(date_field))
				.values("period")
				.annotate(count=Count("pk", distinct=True))
				.order_by("period")
			)
			lookup = {}
			for item in counts:
				period = item["period"]
				if not period:
					continue
				if hasattr(period, "date"):
					period = period.date()
				lookup[period] = item["count"]
			return [lookup.get(p, 0) for p in period_range]

		# Apply org scoping
		org_ids = self._get_scoped_org_ids(request)

		# New subscribers
		new_subscribers_qs = Subscribers.objects.filter(
			created_at__date__gte=start_date,
			created_at__date__lte=end_date,
		)
		if org_ids is not None:
			new_subscribers_qs = new_subscribers_qs.filter(
				list_subscriptions__list__team__organization__id__in=org_ids
			).distinct()
		new_subscribers_data = _build_series(new_subscribers_qs, "created_at")

		# New subscriptions (list joins)
		new_subs_qs = ListSubscription.objects.filter(
			subscribed_at__date__gte=start_date,
			subscribed_at__date__lte=end_date,
		)
		if org_ids is not None:
			new_subs_qs = new_subs_qs.filter(list__team__organization__id__in=org_ids)
		new_subscriptions_data = _build_series(new_subs_qs, "subscribed_at")

		# Unsubscriptions
		unsubs_qs = ListSubscription.objects.filter(
			unsubscribed_at__date__gte=start_date,
			unsubscribed_at__date__lte=end_date,
		)
		if org_ids is not None:
			unsubs_qs = unsubs_qs.filter(list__team__organization__id__in=org_ids)
		unsubscriptions_data = _build_series(unsubs_qs, "unsubscribed_at")

		# Became inactive: subscribers who transitioned to an inactive state during the period.
		# Two cases:
		#   1. Active account whose last active list subscription was removed in the period
		#      (they now have zero active subscriptions).
		#   2. Account explicitly deactivated (active=False) during the period — detected via
		#      simple-history: present in period with active=False but NOT seen inactive before
		#      the period start.
		HistoricalSubscribers = Subscribers.history.model

		# Case 1 — active account, lost all subscriptions in period
		lost_subs_qs = (
			Subscribers.objects.filter(active=True)
			.annotate(
				active_subs_count=Count(
					"list_subscriptions",
					filter=Q(list_subscriptions__is_active=True),
					distinct=True,
				),
				unsub_in_period=Count(
					"list_subscriptions",
					filter=Q(
						list_subscriptions__is_active=False,
						list_subscriptions__unsubscribed_at__date__gte=start_date,
						list_subscriptions__unsubscribed_at__date__lte=end_date,
					),
					distinct=True,
				),
			)
			.filter(active_subs_count=0, unsub_in_period__gt=0)
		)
		if org_ids is not None:
			lost_subs_qs = lost_subs_qs.filter(
				list_subscriptions__list__team__organization__id__in=org_ids
			).distinct()
		lost_subs_ids = set(
			lost_subs_qs.values_list("subscriber_id", flat=True).distinct()
		)

		# Case 2 — account explicitly deactivated during the period
		in_period_inactive_ids = set(
			HistoricalSubscribers.objects.filter(
				history_date__date__gte=start_date,
				history_date__date__lte=end_date,
				active=False,
			)
			.values_list("subscriber_id", flat=True)
			.distinct()
		)
		# Exclude subscribers that were already inactive before the period
		already_inactive_ids = set(
			HistoricalSubscribers.objects.filter(
				subscriber_id__in=in_period_inactive_ids,
				history_date__date__lt=start_date,
				active=False,
			)
			.values_list("subscriber_id", flat=True)
			.distinct()
		)
		newly_deactivated_ids = in_period_inactive_ids - already_inactive_ids

		became_inactive_count = len(lost_subs_ids | newly_deactivated_ids)

		labels = [p.strftime(date_fmt) for p in period_range]

		# ── Active subscribers over time ───────────────────────────────────────
		# True historical headcount: at each period point we count the distinct
		# subscribers who held at least one active list subscription on that date,
		# reconstructed from each subscription's active interval (subscribed_at ->
		# unsubscribed_at). Unlike a cumulative join-date count this can rise *and*
		# fall, so past peaks are visible.
		#
		# "Active subscriber" is defined purely by subscription state (>=1 active
		# subscription), NOT by the Subscribers.active account flag. That flag has no
		# reliable history (most deactivations carry no timestamp) and has drifted out
		# of sync with subscription state, so it cannot be reconstructed over time. The
		# snapshot KPI (analytics_list_distribution) uses the same subscription-only
		# definition, so the final data point equals the "Total Active Subscribers" card.
		from collections import defaultdict

		# As-of date for each bucket = last day of the bucket, clamped to end_date.
		# For preset ranges the final bucket's as-of date is today, so the last
		# data point matches the "Total Active Subscribers" KPI card.
		as_of_dates = []
		for i, p in enumerate(period_range):
			if i + 1 < len(period_range):
				as_of_dates.append(
					min(period_range[i + 1] - timedelta(days=1), end_date)
				)
			else:
				as_of_dates.append(end_date)

		sub_rows = ListSubscription.objects.all()
		if org_ids is not None:
			sub_rows = sub_rows.filter(list__team__organization__id__in=org_ids)
		sub_rows = sub_rows.values_list(
			"subscriber_id", "subscribed_at", "unsubscribed_at", "is_active"
		)

		# Build each subscriber's active intervals as (start_date, end_date_or_None).
		# Trust is_active over a possibly-stale unsubscribed_at (re-subscription reuses
		# the same row). An inactive row with no unsubscribed_at can't be placed in time,
		# so it is skipped (rare).
		intervals_by_sub = defaultdict(list)
		for sub_id, sub_at, unsub_at, is_active in sub_rows:
			if not sub_at:
				continue
			start = timezone.localtime(sub_at).date()
			if is_active:
				end = None
			elif unsub_at is not None:
				end = timezone.localtime(unsub_at).date()
			else:
				continue
			intervals_by_sub[sub_id].append((start, end))

		active_subscribers_series = []
		for as_of in as_of_dates:
			count = 0
			for intervals in intervals_by_sub.values():
				for start, end in intervals:
					if start <= as_of and (end is None or end > as_of):
						count += 1
						break
			active_subscribers_series.append(count)

		return JsonResponse(
			{
				"labels": labels,
				"new_subscribers": new_subscribers_data,
				"new_subscriptions": new_subscriptions_data,
				"unsubscriptions": unsubscriptions_data,
				"active_subscribers": active_subscribers_series,
				"totals": {
					"new_subscribers": sum(new_subscribers_data),
					"new_subscriptions": sum(new_subscriptions_data),
					"unsubscriptions": sum(unsubscriptions_data),
					"became_inactive": became_inactive_count,
				},
			}
		)

	def analytics_list_distribution(self, request):
		"""Return current snapshot: total active subscribers/subscriptions + per-list breakdown.

		This is an all-time current-state view (no date range filter). The period-scoped
		'new subscribers' numbers are already shown by analytics_data / the summary cards.

		"Active" is defined purely by subscription state — a ListSubscription row with
		is_active=True — NOT by the Subscribers.active account flag. That flag has drifted
		out of sync with subscription state (accounts marked inactive that still hold active
		subscriptions) and has no reliable history, so it is intentionally not used here.
		The analytics_data time-series uses the same definition, so its final point matches
		the "Total Active Subscribers" card below.
		"""
		org_ids = self._get_scoped_org_ids(request)

		# Optional team filter for the per-list pie chart
		team_param = request.GET.get("team")
		try:
			team_id = int(team_param) if team_param else None
		except (ValueError, TypeError):
			team_id = None

		# Single base queryset — active subscription rows (is_active=True).
		# All downstream numbers derive from this so they are consistent.
		base_qs = ListSubscription.objects.filter(is_active=True)
		if org_ids is not None:
			base_qs = base_qs.filter(list__team__organization__id__in=org_ids)

		# Distinct people with at least one active subscription
		total_active_subscribers = base_qs.values("subscriber").distinct().count()

		# Total active subscription rows — this is the pie chart's 100%
		total_active_subscriptions = base_qs.count()

		# Inactive subscribers: people who have at least one subscription but none
		# currently active (i.e. they have opted out of every list). Annotate first to
		# avoid ambiguous ORM negation on reverse FK.
		inactive_sub_qs = Subscribers.objects.annotate(
			active_subs_count=Count(
				"list_subscriptions",
				filter=Q(list_subscriptions__is_active=True),
				distinct=True,
			)
		).filter(active_subs_count=0)
		if org_ids is not None:
			inactive_sub_qs = inactive_sub_qs.filter(
				list_subscriptions__list__team__organization__id__in=org_ids
			).distinct()
		total_inactive_subscribers = inactive_sub_qs.count()

		# Inactive subscriptions: is_active=False (opt-outs)
		inactive_ls_qs = ListSubscription.objects.filter(is_active=False)
		if org_ids is not None:
			inactive_ls_qs = inactive_ls_qs.filter(
				list__team__organization__id__in=org_ids
			)
		total_inactive_subscriptions = inactive_ls_qs.count()

		# Per-list breakdown — apply optional team filter only to the pie chart data.
		list_base_qs = base_qs
		if team_id is not None:
			list_base_qs = list_base_qs.filter(list__team_id=team_id)

		# Per-list active subscription totals, grouped by list ID to avoid name
		# collisions across teams. Count rows directly — ListSubscription is unique
		# per (subscriber, list) so distinct=True would be redundant overhead.
		list_counts = (
			list_base_qs.values("list__list_id", "list__list_name")
			.annotate(count=Count("pk"))
			.order_by("-count")
		)

		# Use the filtered total for percentage denominator so they sum to 100%
		filtered_total = list_base_qs.count()
		lists_data = []
		for item in list_counts:
			count = item["count"]
			percentage = (
				round(count / filtered_total * 100, 1) if filtered_total else 0.0
			)
			lists_data.append(
				{
					"id": item["list__list_id"],
					"name": item["list__list_name"],
					"count": count,
					"percentage": percentage,
				}
			)

		return JsonResponse(
			{
				"total_active_subscribers": total_active_subscribers,
				"total_active_subscriptions": total_active_subscriptions,
				"total_inactive_subscribers": total_inactive_subscribers,
				"total_inactive_subscriptions": total_inactive_subscriptions,
				"lists": lists_data,
			}
		)

	def analytics_profile_distribution(self, request):
		"""Return a breakdown of active subscribers by their site profile."""
		from subscriptions.models import SubscriberSiteProfile

		org_ids = self._get_scoped_org_ids(request)

		# Optional list filter: ?lists=1&lists=2 or ?lists[]=1&lists[]=2
		list_params = request.GET.getlist("lists") or request.GET.getlist("lists[]")
		try:
			list_ids = [int(x) for x in list_params if x]
		except (ValueError, TypeError):
			list_ids = []

		qs = SubscriberSiteProfile.objects.filter(subscriber__active=True)
		if org_ids is not None:
			qs = qs.filter(
				subscriber__list_subscriptions__list__team__organization__id__in=org_ids
			).distinct()
		if list_ids:
			qs = qs.filter(
				subscriber__list_subscriptions__list_id__in=list_ids,
				subscriber__list_subscriptions__is_active=True,
			).distinct()

		profile_counts = (
			qs.values("profile")
			.annotate(count=Count("subscriber", distinct=True))
			.order_by("-count")
		)

		profile_labels = dict(SubscriberSiteProfile.PROFILEOPTIONS)
		total = sum(item["count"] for item in profile_counts)

		profiles_data = []
		for item in profile_counts:
			count = item["count"]
			percentage = round(count / total * 100, 1) if total else 0.0
			profiles_data.append(
				{
					"profile": item["profile"],
					"label": profile_labels.get(item["profile"], item["profile"]),
					"count": count,
					"percentage": percentage,
				}
			)

		return JsonResponse(
			{
				"profiles": profiles_data,
				"total": total,
			}
		)

	def analytics_recent_subscribers(self, request):
		"""Return the 20 most recently created active subscribers with their profile and active lists."""
		from subscriptions.models import SubscriberSiteProfile
		from datetime import date as date_type

		profile_labels = dict(SubscriberSiteProfile.PROFILEOPTIONS)
		org_ids = self._get_scoped_org_ids(request)

		qs = Subscribers.objects.filter(active=True).order_by("-created_at")
		start_str = request.GET.get("start")
		end_str = request.GET.get("end")
		if start_str and end_str:
			try:
				start_date = date_type.fromisoformat(start_str)
				end_date = date_type.fromisoformat(end_str)
				qs = qs.filter(
					created_at__date__gte=start_date, created_at__date__lte=end_date
				)
			except (ValueError, TypeError):
				pass
		if org_ids is not None:
			qs = qs.filter(
				list_subscriptions__list__team__organization__id__in=org_ids
			).distinct()
		qs = qs.prefetch_related("site_profiles", "list_subscriptions__list")[:20]

		result = []
		for sub in qs:
			profiles = [
				profile_labels.get(sp.profile, sp.profile)
				for sp in sub.site_profiles.all()
			]
			active_lists = [
				ls.list.list_name
				for ls in sub.list_subscriptions.all()
				if ls.is_active and ls.list_id
			]
			result.append(
				{
					"name": f"{sub.first_name} {sub.last_name or ''}".strip()
					or sub.email,
					"profiles": profiles,
					"lists": active_lists,
					"subscribed_at": sub.created_at.strftime("%Y-%m-%d"),
				}
			)

		return JsonResponse({"subscribers": result})

	def analytics_list_activity(self, request):
		"""Return per-list counts of new subscriptions and unsubscriptions for the active date range."""
		from datetime import date as date_type

		org_ids = self._get_scoped_org_ids(request)

		# Resolve date range (mirrors analytics_data logic)
		range_param = request.GET.get("range", "30d")
		RANGES = {"7d": 7, "30d": 30, "90d": 90, "365d": 365}
		if range_param == "custom":
			start_str = request.GET.get("start", "")
			end_str = request.GET.get("end", "")
			try:
				start_date = date_type.fromisoformat(start_str)
				end_date = date_type.fromisoformat(end_str)
			except (ValueError, TypeError):
				return JsonResponse({"error": "Invalid custom date range"}, status=400)
			if end_date < start_date:
				start_date, end_date = end_date, start_date
		else:
			days = RANGES.get(range_param, 30)
			end_date = timezone.now().date()
			start_date = end_date - timedelta(days=days - 1)

		# New subscriptions per list
		new_qs = ListSubscription.objects.filter(
			subscribed_at__date__gte=start_date,
			subscribed_at__date__lte=end_date,
		)
		if org_ids is not None:
			new_qs = new_qs.filter(list__team__organization__id__in=org_ids)

		new_counts = new_qs.values("list__list_id", "list__list_name").annotate(
			count=Count("pk")
		)
		new_lookup = {
			item["list__list_id"]: {
				"name": item["list__list_name"],
				"new": item["count"],
				"unsubs": 0,
			}
			for item in new_counts
		}

		# Unsubscriptions per list
		unsub_qs = ListSubscription.objects.filter(
			is_active=False,
			unsubscribed_at__date__gte=start_date,
			unsubscribed_at__date__lte=end_date,
		)
		if org_ids is not None:
			unsub_qs = unsub_qs.filter(list__team__organization__id__in=org_ids)

		unsub_counts = unsub_qs.values("list__list_id", "list__list_name").annotate(
			count=Count("pk")
		)
		for item in unsub_counts:
			lid = item["list__list_id"]
			if lid in new_lookup:
				new_lookup[lid]["unsubs"] = item["count"]
			else:
				new_lookup[lid] = {
					"name": item["list__list_name"],
					"new": 0,
					"unsubs": item["count"],
				}

		rows = sorted(new_lookup.values(), key=lambda r: -(r["new"] + r["unsubs"]))
		return JsonResponse(
			{
				"lists": rows,
				"start": start_date.isoformat(),
				"end": end_date.isoformat(),
			}
		)

	def analytics_recent_unsubscriptions(self, request):
		"""Return the 20 most recent list opt-outs with subscriber profile and remaining lists."""
		from subscriptions.models import SubscriberSiteProfile
		from datetime import date as date_type

		profile_labels = dict(SubscriberSiteProfile.PROFILEOPTIONS)
		org_ids = self._get_scoped_org_ids(request)

		qs = (
			ListSubscription.objects.filter(
				is_active=False,
				unsubscribed_at__isnull=False,
			)
			.select_related("subscriber", "list")
			.order_by("-unsubscribed_at")
		)
		if org_ids is not None:
			qs = qs.filter(list__team__organization__id__in=org_ids)
		start_str = request.GET.get("start")
		end_str = request.GET.get("end")
		if start_str and end_str:
			try:
				start_date = date_type.fromisoformat(start_str)
				end_date = date_type.fromisoformat(end_str)
				qs = qs.filter(
					unsubscribed_at__date__gte=start_date,
					unsubscribed_at__date__lte=end_date,
				)
			except (ValueError, TypeError):
				pass
		qs = qs[:100]

		# Group by subscriber + date so multiple same-day opt-outs appear as one row
		from collections import OrderedDict

		grouped = OrderedDict()
		for ls in qs:
			sub = ls.subscriber
			date_str = ls.unsubscribed_at.strftime("%Y-%m-%d")
			key = (sub.subscriber_id, date_str)
			if key not in grouped:
				profiles = [
					profile_labels.get(sp.profile, sp.profile)
					for sp in sub.site_profiles.all()
				]
				kept_lists = [
					active_ls.list.list_name
					for active_ls in sub.list_subscriptions.filter(
						is_active=True
					).select_related("list")
				]
				grouped[key] = {
					"name": f"{sub.first_name} {sub.last_name or ''}".strip()
					or sub.email,
					"profiles": profiles,
					"removed_lists": [ls.list.list_name],
					"kept_lists": kept_lists,
					"unsubscribed_at": date_str,
				}
			else:
				grouped[key]["removed_lists"].append(ls.list.list_name)

		result = list(grouped.values())[:20]
		return JsonResponse({"unsubscriptions": result})

	def changelist_view(self, request, extra_context=None):
		extra_context = extra_context or {}
		extra_context["analytics_url"] = reverse(
			"admin:subscriptions_subscribers_analytics"
		)
		return super().changelist_view(request, extra_context)

	def list_names(self, obj):
		names = [
			ls.list.list_name
			for ls in obj.list_subscriptions.all()
			if ls.is_active and ls.list_id
		]
		return ", ".join(names) if names else "—"

	list_names.short_description = "Lists"

	def number_of_subscriptions(self, obj):
		return obj.active_subscription_count

	number_of_subscriptions.short_description = "Subscriptions"
	number_of_subscriptions.admin_order_field = "active_subscription_count"

	# The `active` flag is a GLOBAL email switch (see Subscribers.active help text):
	# active=False suppresses all email for the subscriber regardless of their list
	# subscriptions.
	#
	# make_active only clears that flag — it does NOT re-subscribe anyone to lists
	# (re-subscription is an opt-in and must be done explicitly). make_inactive mirrors
	# the "unsubscribe from everything" flow: it sets the flag AND opts the subscriber
	# out of every list, so the global switch and per-list state stay consistent and the
	# subscription-based analytics agree with the account flag (no drift).
	def make_active(self, request, queryset):
		subscriber_ids = list(queryset.values_list("pk", flat=True))
		with transaction.atomic():
			locked = lock_subscribers(subscriber_ids)
			reenabled = [pk for pk, sub in locked.items() if not sub.active]
			updated_count = Subscribers.objects.filter(pk__in=subscriber_ids).update(
				active=True
			)
			resolve_after_admin_reenable(reenabled)
		self.message_user(
			request,
			f"{updated_count} subscriber(s) marked active — global email suppression removed. "
			f"They will receive emails only for lists they are still actively subscribed to; "
			f"individual list subscriptions were not changed.",
		)

	make_active.short_description = "Enable all emails (mark as active)"
	make_active.allowed_permissions = ("change",)

	def save_model(self, request, obj, form, change):
		"""The same as the two actions, for the "active" box on the page."""
		with transaction.atomic():
			before = lock_subscribers([obj.pk]).get(obj.pk) if change else None
			super().save_model(request, obj, form, change)
			if before is None or before.active == obj.active:
				return
			if obj.active:
				resolve_after_admin_reenable([obj.pk])
			else:
				record_admin_switch_off(obj)

	def make_inactive(self, request, queryset):
		# Materialise the selected IDs: get_queryset() is annotated/distinct, which makes
		# it unreliable as an `__in` subquery.
		subscriber_ids = list(queryset.values_list("pk", flat=True))
		updated_count, unsubscribed, _events = deactivate_subscribers(subscriber_ids)
		self.message_user(
			request,
			f"{updated_count} subscriber(s) marked inactive — they will receive no emails from any "
			f"list. Also opted them out of {unsubscribed} active list subscription(s) so their list "
			f"state matches this global opt-out.",
		)

	make_inactive.short_description = "Disable all emails (mark as inactive)"
	make_inactive.allowed_permissions = ("change",)

	@admin.action(permissions=["view"], description="Export selected subscribers as CSV")
	def export_csv(self, request, queryset):
		response = HttpResponse(content_type="text/csv")
		response["Content-Disposition"] = 'attachment; filename="subscribers.csv"'
		writer = csv.writer(response)

		def _csv_safe(value):
			"""Prevent CSV injection by prefixing dangerous leading characters."""
			s = str(value)
			if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
				s = "'" + s
			return s

		writer.writerow(
			["email", "first_name", "last_name", "active", "lists", "created_at"]
		)
		qs = queryset.prefetch_related("list_subscriptions__list")
		for sub in qs:
			active_lists = ", ".join(
				ls.list.list_name
				for ls in sub.list_subscriptions.all()
				if ls.is_active and ls.list_id
			)
			writer.writerow(
				[
					_csv_safe(sub.email),
					_csv_safe(sub.first_name),
					_csv_safe(sub.last_name or ""),
					sub.active,
					_csv_safe(active_lists),
					sub.created_at.strftime("%Y-%m-%d %H:%M"),
				]
			)
		return response

	@admin.action(permissions=["change"], description="Add selected subscribers to a list…")
	def add_to_list(self, request, queryset):
		from gregory.admin import get_user_organizations

		class AddToListForm(forms.Form):
			target_list = forms.ModelChoiceField(
				queryset=Lists.objects.none(),
				label="Target list",
				help_text="Selected subscribers will be added to this list.",
			)

		user_orgs = get_user_organizations(request.user)
		if user_orgs is not None:
			available_lists = Lists.objects.filter(team__organization__id__in=user_orgs)
		else:
			available_lists = Lists.objects.all()

		if "apply" not in request.POST:
			form = AddToListForm()
			form.fields["target_list"].queryset = available_lists
			# Store PKs in session to avoid hitting DATA_UPLOAD_MAX_NUMBER_FIELDS
			# when large numbers of subscribers are selected.
			pks = list(queryset.values_list("pk", flat=True))
			request.session["add_to_list_pks"] = pks
			return render(
				request,
				"admin/subscriptions/subscribers/add_to_list_intermediate.html",
				{
					"title": "Add subscribers to list",
					"objects": queryset,
					"form": form,
					"action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
					"use_session": True,
				},
			)

		form = AddToListForm(request.POST)
		form.fields["target_list"].queryset = available_lists
		if not form.is_valid():
			self.message_user(
				request, "Invalid form — please try again.", level=messages.ERROR
			)
			return

		target_list = form.cleaned_data["target_list"]

		# Resolve the queryset: prefer session-stored PKs (avoids large POST bodies)
		# but fall back to POST-submitted _selected_action values for compatibility.
		session_pks = request.session.pop("add_to_list_pks", None)
		if session_pks is not None:
			queryset = self.model.objects.filter(pk__in=session_pks)

		added = 0
		for sub in queryset:
			_, created = ListSubscription.objects.get_or_create(
				subscriber=sub,
				list=target_list,
				defaults={
					"consent_method": "admin",
					"is_active": True,
				},
			)
			if created:
				added += 1
			else:
				# Re-activate if they previously unsubscribed
				inactive = ListSubscription.objects.filter(
					subscriber=sub, list=target_list, is_active=False
				)
				reenabled = list(inactive.values_list("pk", flat=True))
				inactive.update(is_active=True, unsubscribed_at=None)
				if reenabled:
					forget_subscriptions(sub.pk, reenabled)
		self.message_user(
			request,
			f"{added} subscriber(s) added to '{target_list}' ({queryset.count() - added} already subscribed).",
		)


admin.site.register(Subscribers, SubscriberAdmin)


class ListSubscriberInline(admin.TabularInline):
	"""Shows subscribers for a given list, with consent metadata."""

	model = ListSubscription
	extra = 0
	can_delete = True
	verbose_name = "Subscriber"
	verbose_name_plural = "Subscribers"
	fields = [
		"subscriber_link",
		"subscriber_email",
		"is_active",
		"consent_method",
		"subscribed_at",
	]
	readonly_fields = [
		"subscriber_link",
		"subscriber_email",
		"consent_method",
		"subscribed_at",
	]

	def subscriber_email(self, obj):
		if obj.subscriber_id:
			return obj.subscriber.email
		return ""

	subscriber_email.short_description = "Email"

	def subscriber_link(self, obj):
		if obj.subscriber_id:
			url = reverse(
				"admin:subscriptions_subscribers_change", args=[obj.subscriber_id]
			)
			return format_html(
				'<a href="{}" target="_blank">{} {}</a>',
				url,
				obj.subscriber.first_name,
				obj.subscriber.last_name,
			)
		return ""

	subscriber_link.short_description = "Subscriber"


class ListsAdmin(admin.ModelAdmin):
	form = ListsAdminForm
	list_display = [
		"list_name",
		"organisation_name",
		"team",
		"list_description",
		"admin_summary",
		"weekly_digest",
		"clinical_trials_notifications",
		"has_latest_research",
		"subscriber_count",
		"email_setup",
	]
	inlines = [ListSubscriberInline]
	filter_horizontal = ["subjects", "latest_research_categories"]
	actions = ["reassign_to_team_action"]

	class Media:
		js = ("subscriptions/admin/list_sort_toggle.js",)

	fieldsets = [
		(
			None,
			{
				"fields": [
					"list_name",
					"list_description",
					"list_email_subject",
					"team",
					"site",
					"utm_campaign_slug",
				]
			},
		),
		(
			"Email Header",
			{
				"fields": ["header_title", "header_tagline", "show_header_tagline"],
				"description": "Optionally override the email header title, set a tagline, and control its visibility.",
			},
		),
		(
			"Email Types",
			{
				"fields": [
					"admin_summary",
					"weekly_digest",
					"clinical_trials_notifications",
				]
			},
		),
		(
			"Content Settings",
			{
				"fields": [
					"article_sort_order",
					"lookback_days",
					"article_limit",
					"trial_limit",
					"trial_max_age_days",
					"article_max_age_days",
					"ml_threshold",
				],
				"description": "Configure content limits and ML prediction thresholds. The lookback window, and "
				"the article and trial limits, all apply to weekly digest, admin summary, and trial notification "
				"emails — content that does not fit rolls over to the next send instead of being dropped. Trial "
				"and article age are each checked against their own registration/publication date, not when "
				"GregoryAI discovered them, so a bulk import of old content can't flood a newsletter. The ML "
				"threshold determines the minimum confidence level required for ML predictions to be considered "
				'relevant. When sort order is set to "Date", the ML threshold is not used for article selection.',
			},
		),
		(
			"Main Content",
			{
				"fields": ["subjects"],
				"description": "Select subjects for which relevant articles and trials will be included in the main content of emails.",
			},
		),
		(
			"Latest Research Section",
			{
				"fields": ["latest_research_categories"],
				"description": 'Select team categories to include in the "Latest Research" section of weekly digest emails. '
				"This section will display the latest articles for each selected category.",
			},
		),
	]

	@admin.display(description="Email setup")
	def email_setup(self, obj):
		# Everything read here is loaded by get_queryset, so no query per row.
		custom_settings = next(iter(obj.site.customsetting_set.all()), None)
		link = next(iter(obj.site.organization_sites.all()), None)
		organization_credentials = (
			getattr(link.organization, "credentials", None) if link else None
		)
		if resolve_postmark_credentials(custom_settings, organization_credentials):
			return "Ready"
		if self._sends_email(obj):
			return format_html('<strong style="color:#ba2121">{}</strong>', "No Postmark token")
		return "-"

	@staticmethod
	def _sends_email(obj):
		return bool(
			obj.weekly_digest or obj.admin_summary or obj.clinical_trials_notifications
		)

	def change_view(self, request, object_id, form_url="", extra_context=None):
		if request.method == "GET":
			obj = self.get_object(request, unquote(object_id))
			if (
				obj is not None
				and self.has_view_permission(request, obj)
				and self._sends_email(obj)
				and not get_postmark_credentials(obj.site)
			):
				self.message_user(
					request,
					f"No Postmark token is set for {obj.site.domain} or its "
					"organisation, so this list's emails are not being sent.",
					level=messages.WARNING,
				)
		return super().change_view(request, object_id, form_url, extra_context)

	def has_latest_research(self, obj):
		return obj.latest_research_categories.exists()

	has_latest_research.boolean = True
	has_latest_research.short_description = "Latest Research"

	def subscriber_count(self, obj):
		return obj.list_subscriptions.filter(is_active=True).count()

	subscriber_count.short_description = "Subscribers"
	subscriber_count.admin_order_field = "active_subscriber_count"

	def get_queryset(self, request):
		from django.db.models import Count, Q

		qs = super().get_queryset(request)
		return qs.select_related("site", "team__organization").prefetch_related(
			Prefetch(
				"site__customsetting_set",
				queryset=CustomSetting.objects.order_by("pk"),
			),
			Prefetch(
				"site__organization_sites",
				queryset=OrganizationSite.objects.select_related(
					"organization__credentials"
				),
			),
		).annotate(
			active_subscriber_count=Count(
				"list_subscriptions",
				filter=Q(list_subscriptions__is_active=True),
				distinct=True,
			)
		)

	def organisation_name(self, obj):
		if obj.team and obj.team.organization:
			return obj.team.organization.name
		return ""

	organisation_name.short_description = "Organisation"
	organisation_name.admin_order_field = "team__organization__name"

	@admin.action(permissions=["change"], description="Reassign selected lists to another team…")
	def reassign_to_team_action(self, request, queryset):
		class ReassignListsForm(forms.Form):
			target_team = forms.ModelChoiceField(
				queryset=Team.objects.none(),
				label="Target team",
				help_text="Selected lists will be moved to this team.",
			)

		# Safety: lists without a team have no organisation and cannot be reassigned.
		if queryset.filter(team__isnull=True).exists():
			self.message_user(
				request,
				"Some selected lists have no team assigned and cannot be reassigned.",
				level=messages.ERROR,
			)
			return

		# Safety: all selected lists must belong to the same organisation.
		org_ids = list(
			queryset.values_list("team__organization_id", flat=True).distinct()
		)
		if len(org_ids) != 1:
			self.message_user(
				request,
				"Selected lists span multiple organisations. "
				"Please select only lists from a single organisation.",
				level=messages.ERROR,
			)
			return

		target_qs = Team.objects.filter(organization_id=org_ids[0])

		if "apply" not in request.POST:
			form = ReassignListsForm()
			form.fields["target_team"].queryset = target_qs
			return render(
				request,
				"admin/gregory/reassign_to_team_intermediate.html",
				{
					"title": "Reassign lists to team",
					"objects": queryset,
					"form": form,
					"action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
					"model_name": "lists",
				},
			)

		form = ReassignListsForm(request.POST)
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
				"Target team does not belong to the same organisation as the selected lists.",
				level=messages.ERROR,
			)
			return
		count = queryset.count()
		queryset.update(team=to_team)
		self.message_user(request, f"{count} list(s) reassigned to '{to_team}'.")


class FailedNotificationAdmin(admin.ModelAdmin):
	list_display = ["subscriber", "reason", "list", "created_at"]
	list_filter = ["list"]
	search_fields = [
		"subscriber__email",
		"subscriber__first_name",
		"subscriber__last_name",
		"reason",
	]
	readonly_fields = ["subscriber", "reason", "list", "created_at"]


admin.site.register(FailedNotification, FailedNotificationAdmin)
admin.site.register(Lists, ListsAdmin)


@admin.register(SuppressionEvent)
class SuppressionEventAdmin(admin.ModelAdmin):
	"""
	Read-only audit trail for Postmark suppress/unsuppress events and their
	local equivalents (reactive 406, admin bulk disable). `action_taken` /
	`flag_reason` show what reactivation.py decided and why — in particular,
	events predating this model always show up here as having no prior
	SuppressionEvent to restore from, which is the correct, documented
	behaviour (see docs/subscriptions.md), not a bug.
	"""

	list_display = [
		"email",
		"record_type",
		"suppress_sending",
		"suppression_reason",
		"action_taken",
		"changed_at",
		"resolved_at",
	]
	list_filter = [
		"record_type",
		"suppress_sending",
		"action_taken",
		"suppression_reason",
	]
	search_fields = ["email", "subscriber__email", "message_id"]
	readonly_fields = [
		"subscriber",
		"email",
		"record_type",
		"suppress_sending",
		"suppression_reason",
		"origin",
		"message_stream",
		"message_id",
		"changed_at",
		"raw_payload",
		"deactivated_list_subscription_ids",
		"action_taken",
		"flag_reason",
		"applies_globally",
		"switched_off_subscriber",
		"resolved_at",
		"source_site",
		"source_organization",
		"source_removed",
		"created_at",
	]
	# These name a tenant, so only superusers see them.
	source_fields = ("source_site", "source_organization", "source_removed")

	def get_fields(self, request, obj=None):
		fields = super().get_fields(request, obj)
		if request.user.is_superuser:
			return fields
		return [f for f in fields if f not in self.source_fields]

	def has_add_permission(self, request):
		return False

	def has_change_permission(self, request, obj=None):
		return False


class EmailEventInline(admin.TabularInline):
	"""Read-only: every EmailEvent recorded against one EmailMessage."""

	model = EmailEvent
	extra = 0
	fields = [
		"record_type",
		"occurred_at",
		"tag",
		"bounce_type",
		"details",
		"link_url",
		"received_at",
	]
	readonly_fields = fields
	can_delete = False

	def has_add_permission(self, request, obj=None):
		return False

	def has_change_permission(self, request, obj=None):
		return False


@admin.register(EmailMessage)
class EmailMessageAdmin(admin.ModelAdmin):
	"""
	Read-only: one row per message handed to Postmark, by any sender. See
	docs/subscriptions.md for the webhook that updates the aggregate outcome
	fields below, and EmailMessage's model docstring for what msg_token and
	message_id are for.
	"""

	list_display = [
		"recipient",
		"tag",
		"accepted",
		"sent_at",
		"delivered_at",
		"first_opened_at",
		"bounced_at",
		"complained_at",
	]
	list_filter = ["tag", "accepted", "message_stream", "bounce_type", "site"]
	search_fields = ["recipient", "message_id", "msg_token", "subject"]
	readonly_fields = [f.name for f in EmailMessage._meta.fields]
	inlines = [EmailEventInline]

	def has_add_permission(self, request):
		return False

	def has_change_permission(self, request, obj=None):
		return False


@admin.register(EmailEvent)
class EmailEventAdmin(admin.ModelAdmin):
	"""
	Read-only: the append-only Postmark webhook event log. See EmailEvent's
	model docstring for exactly what is, and deliberately is not, stored
	from each payload (no IP, geo, user agent, or raw payload — ever).
	"""

	list_display = ["recipient", "record_type", "occurred_at", "tag", "email_message"]
	list_filter = ["record_type", "tag", "message_stream"]
	search_fields = ["recipient", "message_id"]
	readonly_fields = [f.name for f in EmailEvent._meta.fields]

	def has_add_permission(self, request):
		return False

	def has_change_permission(self, request, obj=None):
		return False


@admin.register(AuthorOutreachCampaign)
class AuthorOutreachCampaignAdmin(admin.ModelAdmin):
	"""
	Configuration for one author-outreach campaign. See
	AuthorOutreachCampaign's model docstring and docs/author-outreach-spec.md
	"Configuration" for what each field controls. Queue rows are managed
	on AuthorOutreachAdmin below, not here.
	"""

	list_display = [
		"name",
		"site",
		"mode",
		"utm_campaign_slug",
		"enabled",
		"halted",
		"updated_at",
	]
	list_filter = ["site", "mode", "enabled", "halted"]
	search_fields = ["name", "utm_campaign_slug"]
	filter_horizontal = ["subjects"]
	readonly_fields = ["halted_at", "created_at", "updated_at"]

	fieldsets = [
		(None, {"fields": ["name", "site", "mode", "utm_campaign_slug", "enabled"]}),
		(
			"Halt state",
			{
				"fields": ["halted", "halted_at", "halted_reason"],
				"description": (
					"Set automatically by send_author_outreach (PR 5) when a "
					"safety-limit circuit breaker trips. Clear 'halted' by "
					"hand only after investigating halted_reason."
				),
			},
		),
		(
			"Eligibility",
			{
				"fields": ["subjects", "featured_within_days", "max_articles_per_email"],
				"description": (
					"featured_within_days only applies when mode is "
					"'retrospective' — see the model's clean()."
				),
			},
		),
		(
			"Copy",
			{"fields": ["subject_line", "body_template", "reply_to"]},
		),
		(
			"Safety limits",
			{
				"fields": [
					"daily_send_limit",
					"send_rate_per_minute",
					"complaint_halt_absolute",
					"complaint_halt_rate_percent",
					"complaint_halt_rate_min_sent",
					"bounce_halt_absolute",
					"bounce_halt_rate_percent",
					"bounce_halt_rate_min_sent",
					"inactive_halt_absolute",
				],
				"classes": ["collapse"],
			},
		),
		("Timestamps", {"fields": ["created_at", "updated_at"], "classes": ["collapse"]}),
	]

	def get_urls(self):
		urls = super().get_urls()
		custom_urls = [
			path(
				"<int:campaign_id>/build-queue/",
				self.admin_site.admin_view(self.build_queue_view),
				name="subscriptions_authoroutreachcampaign_build_queue",
			),
		]
		return custom_urls + urls

	def build_queue_view(self, request, campaign_id):
		"""
		The admin's equivalent of `build_author_outreach --campaign <slug>`,
		so the queue can be built without shell access to the container —
		see docs/author-outreach.md "Building the queue from the admin".

		GET is the preview: it calls `eligible_authors`, which is read-only
		by contract (see that module's docstring, which names the admin
		preview as one of its intended callers), and lists exactly who a
		real run would queue. That is the `--dry-run` the runbook asks for
		before every real build, shown on the page that then does the
		build, so nobody can skip it.

		POST does the write by calling the management command rather than
		reimplementing it. The `enabled` guard, the basis_note wording, and
		the row shape therefore have exactly one implementation, shared
		with the cron schedule — a button that drifted from the command
		would be a second, untested way to write rows that carry a GDPR
		lawful-basis note.

		Deliberately not offered here: --featured-since (dry-run-only, and
		the preview above already re-evaluates the campaign's own stored
		window) and --limit (a partial queue built by hand is harder to
		reason about than a full one reviewed row by row, which is what
		AuthorOutreachAdmin is for).
		"""
		campaign = get_object_or_404(AuthorOutreachCampaign, pk=campaign_id)
		if not self.has_change_permission(request, campaign):
			return HttpResponseForbidden("Access denied.")

		change_url = reverse(
			"admin:subscriptions_authoroutreachcampaign_change", args=[campaign.pk]
		)

		if request.method == "POST":
			# stderr is folded into the same buffer: CommandError is raised,
			# not printed, so anything the command writes to stderr is
			# commentary that belongs with its stdout in one message.
			output = StringIO()
			try:
				call_command(
					"build_author_outreach",
					campaign=campaign.utm_campaign_slug,
					stdout=output,
					stderr=output,
				)
			except CommandError as exc:
				self.message_user(
					request, f"Queue not built: {exc}", level=messages.ERROR
				)
				return redirect(change_url)

			self.message_user(
				request,
				output.getvalue().strip() or "build_author_outreach finished.",
				level=messages.SUCCESS,
			)
			# Land on this campaign's pending rows: reviewing them is the
			# next step of the runbook, and nothing is sent until a human
			# approves them there. Permission on the campaign doesn't imply
			# permission on the queue, though, so someone who can't open
			# that changelist goes back to the campaign instead of into a
			# 403 for work that actually succeeded.
			can_see_queue = request.user.has_perm(
				"subscriptions.view_authoroutreach"
			) or request.user.has_perm("subscriptions.change_authoroutreach")
			if not can_see_queue:
				return redirect(change_url)
			queue_url = reverse("admin:subscriptions_authoroutreach_changelist")
			return redirect(
				f"{queue_url}?campaign__id__exact={campaign.pk}"
				f"&status__exact={AuthorOutreach.STATUS_PENDING}"
			)

		candidates = eligible_authors(campaign)
		context = {
			**self.admin_site.each_context(request),
			"opts": self.model._meta,
			"original": campaign,
			"campaign": campaign,
			"candidates": candidates,
			"candidate_count": len(candidates),
			"change_url": change_url,
			"title": f"Build outreach queue: {campaign.name}",
		}
		return render(
			request,
			"admin/subscriptions/authoroutreachcampaign/build_queue.html",
			context,
		)


class AuthorOutreachArticlesInline(admin.TabularInline):
	"""Read-only: the qualifying papers named in this row's email."""

	model = AuthorOutreach.articles.through
	extra = 0
	verbose_name = "Article"
	verbose_name_plural = "Articles"

	def has_add_permission(self, request, obj=None):
		return False

	def has_change_permission(self, request, obj=None):
		return False

	def has_delete_permission(self, request, obj=None):
		return False


@admin.register(AuthorOutreach)
class AuthorOutreachAdmin(admin.ModelAdmin):
	"""
	The approval queue: rows written by build_author_outreach (PR 4) as
	status="pending", reviewed here by a human, then sent — approved rows
	only — by send_author_outreach (PR 5). See AuthorOutreach's model
	docstring and docs/author-outreach-spec.md "Queue and approval".

	Every field is read-only: state changes go through the actions below
	so approved_at/approved_by (and, for a reset, the fact that a closed
	slot was deliberately reopened) are always recorded, never a silent
	field edit. Rows can't be added here either — only
	build_author_outreach writes them. Deletion is disabled outright, not
	just the bulk action: docs/author-outreach-spec.md's retention table marks
	AuthorOutreach "Indefinite" — the record has to outlive everything
	else, the same permanence class as AuthorContactOptOut and
	SuppressionEvent.
	"""

	list_display = [
		"author",
		"email",
		"status",
		"campaign",
		"site",
		"article_titles",
		"queued_at",
		"approved_at",
		"sent_at",
	]
	list_filter = ["status", "campaign", "site"]
	search_fields = ["email", "author__full_name", "author__ORCID"]
	# Concrete fields only — "articles" (the M2M) is shown via the inline
	# below instead, so it isn't duplicated as a plain joined-string field.
	readonly_fields = [f.name for f in AuthorOutreach._meta.fields]
	exclude = ["articles"]
	inlines = [AuthorOutreachArticlesInline]
	actions = ["approve_selected", "skip_selected", "reset_for_retry"]

	def article_titles(self, obj):
		return "; ".join(obj.articles.values_list("title", flat=True)[:3])

	article_titles.short_description = "Articles"

	def has_add_permission(self, request):
		return False

	def has_delete_permission(self, request, obj=None):
		return False

	def get_actions(self, request):
		actions = super().get_actions(request)
		# reset_for_retry is superuser-only. Custom actions aren't gated by
		# has_*_permission unless registered with @admin.action(permissions=
		# [...]), so it's stripped from the dropdown here for everyone else
		# — the is_superuser check inside the action itself is the second,
		# load-bearing layer in case this method is ever bypassed.
		if not request.user.is_superuser:
			actions.pop("reset_for_retry", None)
		return actions

	@admin.action(permissions=["change"], description="Approve selected")
	def approve_selected(self, request, queryset):
		pending = queryset.filter(status=AuthorOutreach.STATUS_PENDING)
		skipped_count = queryset.exclude(status=AuthorOutreach.STATUS_PENDING).count()
		count = pending.count()
		pending.update(
			status=AuthorOutreach.STATUS_APPROVED,
			approved_at=timezone.now(),
			approved_by=request.user,
		)
		if count:
			self.message_user(
				request, f"Approved {count} row(s).", level=messages.SUCCESS
			)
		if skipped_count:
			self.message_user(
				request,
				f"Ignored {skipped_count} row(s) that were not pending.",
				level=messages.WARNING,
			)

	@admin.action(permissions=["change"], description="Skip selected")
	def skip_selected(self, request, queryset):
		eligible = queryset.filter(
			status__in=[AuthorOutreach.STATUS_PENDING, AuthorOutreach.STATUS_APPROVED]
		)
		skipped_count = queryset.exclude(
			status__in=[AuthorOutreach.STATUS_PENDING, AuthorOutreach.STATUS_APPROVED]
		).count()
		count = eligible.count()
		eligible.update(status=AuthorOutreach.STATUS_SKIPPED)
		if count:
			self.message_user(
				request, f"Skipped {count} row(s).", level=messages.SUCCESS
			)
		if skipped_count:
			self.message_user(
				request,
				f"Ignored {skipped_count} row(s) already sent, sending, or cancelled.",
				level=messages.WARNING,
			)

	@admin.action(permissions=["change"], description="Reset for retry (superuser only)")
	def reset_for_retry(self, request, queryset):
		"""
		Re-opens a slot the eligibility/send rules had closed.

		AuthorOutreach.unique_author_outreach_per_site makes (site, author)
		a one-time slot: a failed, skipped, or cancelled row burns it
		permanently, by design — see the model docstring and
		docs/author-outreach-spec.md "One row per site per author". This action
		is the sole, deliberate exception. It does not mean "retry
		automatically" or "this was probably fine" — it means a human has
		reviewed why the slot closed and decided, explicitly, to reopen it.
		Restricted to superusers, and logged the same as any other admin
		action.

		STATUS_SENDING is also reopenable here, but with a real double-send
		risk that the other three statuses don't carry. send_author_outreach
		sets SENDING as a crash-safety marker *immediately before* calling
		Postmark, so a row stuck there might mean the process died before
		Postmark was ever contacted (the common, safe-to-retry case this is
		mainly for) — or it might mean Postmark already accepted the
		message and the crash happened afterwards, before this row's own
		status/email_message fields were saved back. Reopening the second
		kind risks a genuine second send to the same person, which
		docs/author-outreach-spec.md's "one email per author per site, ever"
		rule forbids outright.

		There is no way to tell the two apart from this row alone, because
		the crash can land in the exact gap between record_sent_message()
		writing the EmailMessage row and this row's own save() linking it
		via `email_message` — so checking `row.email_message` is not
		enough; that FK is precisely what can be missing even when a send
		happened. Instead, a SENDING row is only auto-reset here when NO
		EmailMessage row exists at all for (site, recipient=row.email,
		tag="author_outreach") — that absence is the best available
		evidence nothing was ever handed to Postmark for this attempt. A
		SENDING row *with* a matching EmailMessage is left untouched and
		reported separately as refused: that is positive evidence the
		message may already be out, and it takes a human reading
		EmailMessage.accepted / that message's EmailEvent history — not a
		bulk admin action — to decide what to do next.
		"""
		if not request.user.is_superuser:
			self.message_user(
				request,
				"Only a superuser can reset a row for retry.",
				level=messages.ERROR,
			)
			return

		unconditional_statuses = [
			AuthorOutreach.STATUS_FAILED,
			AuthorOutreach.STATUS_SKIPPED,
			AuthorOutreach.STATUS_CANCELLED,
		]
		unconditional_ids = list(
			queryset.filter(status__in=unconditional_statuses).values_list(
				"pk", flat=True
			)
		)

		sending_rows = list(queryset.filter(status=AuthorOutreach.STATUS_SENDING))
		safe_sending_ids = []
		blocked_sending_ids = []
		for row in sending_rows:
			has_evidence_of_send = EmailMessage.objects.filter(
				recipient=row.email, site=row.site, tag="author_outreach"
			).exists()
			if has_evidence_of_send:
				blocked_sending_ids.append(row.pk)
			else:
				safe_sending_ids.append(row.pk)

		eligible = AuthorOutreach.objects.filter(
			Q(pk__in=unconditional_ids) | Q(pk__in=safe_sending_ids)
		)
		# Counted separately because the two carry different risk, and the
		# messages below have to say so — see the sending message.
		unconditional_count = len(unconditional_ids)
		sending_count = len(safe_sending_ids)
		count = eligible.count()
		eligible.update(
			status=AuthorOutreach.STATUS_PENDING,
			approved_at=None,
			approved_by=None,
			sent_at=None,
			error_message="",
		)

		ignored_status_count = queryset.exclude(
			status__in=unconditional_statuses + [AuthorOutreach.STATUS_SENDING]
		).count()

		if unconditional_count:
			self.message_user(
				request,
				f"Reset {unconditional_count} failed/skipped/cancelled row(s) "
				"back to pending. This reopened a slot the rules had closed "
				"— re-review before approving.",
				level=messages.WARNING,
			)
		if sending_count:
			# Not the same risk as the line above, and must not be reported as
			# though it were. A failed/skipped row is a known non-send. A
			# 'sending' row is an *unknown*: send_author_outreach calls
			# send_email() and only then record_sent_message(), so a process
			# that died between those two writes leaves no EmailMessage even
			# though Postmark accepted the message. No evidence is good
			# evidence, not proof.
			self.message_user(
				request,
				f"Reset {sending_count} row(s) that were stuck in 'sending' "
				"with no EmailMessage recorded. Absence of that row is strong "
				"but not conclusive evidence the message never went out: the "
				"send command records it immediately after the Postmark call, "
				"so a crash in between leaves no trace of a message that was "
				"in fact accepted. Before approving again, confirm with the "
				"recipient or in Postmark's own activity log that they did "
				"not receive it — a second copy breaks the one-email-per-"
				"author-per-site guarantee.",
				level=messages.WARNING,
			)
		if blocked_sending_ids:
			self.message_user(
				request,
				f"Refused to reset {len(blocked_sending_ids)} row(s) stuck in "
				"'sending': an EmailMessage already exists for that "
				"recipient/site/tag — positive evidence the message may "
				"already have gone out. Check EmailMessage.accepted and its "
				"EmailEvent history by hand before deciding whether to "
				"reopen; resetting here risks a second send.",
				level=messages.ERROR,
			)
		if ignored_status_count:
			self.message_user(
				request,
				f"Ignored {ignored_status_count} row(s) not in "
				"failed/skipped/cancelled/sending status.",
				level=messages.WARNING,
			)


@admin.register(AuthorContactOptOut)
class AuthorContactOptOutAdmin(admin.ModelAdmin):
	"""
	The global "never contact this address again" list. See
	AuthorContactOptOut's model docstring and docs/author-outreach-spec.md
	"Bounce and complaint handling". Most rows are written automatically
	(hard bounce, spam complaint, a suppressed AuthorOutreach recipient,
	the opt-out link) — reason="admin" is the one path meant to be
	created by hand here, for a staff member blocking an address
	proactively. Deletion is disabled outright: docs/author-outreach-spec.md's
	retention table marks this table indefinite — "'Never contact this
	address' cannot expire" — the same permanence class as
	SuppressionEvent.
	"""

	list_display = ["email", "reason", "author", "created_at"]
	list_filter = ["reason"]
	search_fields = ["email", "author__full_name", "author__ORCID", "note"]

	def has_delete_permission(self, request, obj=None):
		return False


@admin.register(SubscriberSiteProfile)
class SubscriberSiteProfileAdmin(admin.ModelAdmin):
	list_display = ["subscriber", "site", "profile", "created_at"]
	list_filter = ["site", "profile"]
	search_fields = [
		"subscriber__email",
		"subscriber__first_name",
		"subscriber__last_name",
	]
	readonly_fields = ["created_at", "updated_at"]


@admin.register(ListSubscription)
class ListSubscriptionAdmin(admin.ModelAdmin):
	list_display = [
		"subscriber",
		"list",
		"is_active",
		"consent_method",
		"subscribed_at",
		"unsubscribed_at",
	]
	list_filter = ["is_active", "consent_method", "subscribed_at"]
	search_fields = ["subscriber__email", "list__list_name"]
	readonly_fields = [
		"subscribed_at",
		"consent_ip",
		"consent_source_site",
		"consent_method",
		"unsubscribed_at",
	]


class AnnouncementRecipientInline(admin.TabularInline):
	model = AnnouncementRecipient
	extra = 0
	readonly_fields = [
		"subscriber",
		"list",
		"sent_at",
		"success",
		"suppressed",
		"error_message",
	]
	can_delete = False

	def has_add_permission(self, request, obj=None):
		return False


@admin.register(Announcement)
class AnnouncementAdmin(admin.ModelAdmin):
	form = AnnouncementAdminForm
	list_display = [
		"subject",
		"status_badge",
		"created_by",
		"created_at",
		"sent_at",
		"recipients_count",
		"failures_count",
	]
	list_filter = ["status", "created_at"]
	search_fields = ["subject"]
	readonly_fields = [
		"status",
		"sent_at",
		"recipients_count",
		"failures_count",
		"created_by",
		"created_at",
	]
	inlines = [AnnouncementRecipientInline]
	actions = ["duplicate_announcements", "reset_stuck_announcements"]

	class Media:
		# Loaded as a plain <script> tag AFTER the CKEditor bundle (widget
		# media loads first via form media, admin class media appends after).
		# Uses window.ckeditorRegisterCallback — no CKEditor plugin
		# infrastructure needed.
		js = ("subscriptions/ckeditor/button_plugin.js",)

	fieldsets = [
		(None, {"fields": ["subject"]}),
		(
			"Email Header",
			{
				"fields": [
					"header_title",
					"header_tagline",
					"show_header_tagline",
					"preheader_text",
				],
				"description": 'Optionally override the title (defaults to "Gregory AI"), override or hide the tagline shown in the email header, and set the email preheader text.',
			},
		),
		("Body", {"fields": ["body"]}),
		("Destination", {"fields": ["organization", "lists"]}),
		(
			"Send Status",
			{
				"fields": [
					"status",
					"created_by",
					"created_at",
					"sent_at",
					"recipients_count",
					"failures_count",
				],
				"classes": ["collapse"],
			},
		),
	]

	def status_badge(self, obj):
		colors = {
			"draft": "#6b7280",
			"queued": "#3b82f6",
			"sending": "#f59e0b",
			"sent": "#10b981",
			"failed": "#ef4444",
		}
		color = colors.get(obj.status, "#6b7280")
		return format_html(
			'<span style="background-color: {}; color: white; padding: 3px 10px; border-radius: 10px; font-size: 11px;">{}</span>',
			color,
			obj.get_status_display(),
		)

	status_badge.short_description = "Status"
	status_badge.admin_order_field = "status"

	def get_form(self, request, obj=None, **kwargs):
		form_class = super().get_form(request, obj, **kwargs)

		class FormWithRequest(form_class):
			def __init__(self, *args, **form_kwargs):
				form_kwargs["request"] = request
				super().__init__(*args, **form_kwargs)

		return FormWithRequest

	def get_queryset(self, request):
		qs = super().get_queryset(request)
		if request.user.is_superuser:
			return qs
		from gregory.admin import get_user_organizations

		user_orgs = get_user_organizations(request.user)
		if user_orgs is not None:
			return qs.filter(organization_id__in=user_orgs)
		return qs

	def get_readonly_fields(self, request, obj=None):
		readonly = list(super().get_readonly_fields(request, obj))
		if obj and obj.status == "sent":
			readonly.extend(
				[
					"subject",
					"header_title",
					"header_tagline",
					"body",
					"lists",
					"organization",
				]
			)
		return readonly

	def save_model(self, request, obj, form, change):
		if not change:
			obj.created_by = request.user
			if obj.organization_id is None:
				# Defence in depth — the form should always set this.
				from organizations.models import Organization

				user_orgs = request.user.organizations_organizationuser.order_by(
					"pk"
				).first()
				obj.organization = (
					user_orgs.organization
					if user_orgs
					else Organization.objects.order_by("pk").first()
				)
		super().save_model(request, obj, form, change)

	@admin.action(permissions=["add"], description="Duplicate selected announcements as drafts")
	def duplicate_announcements(self, request, queryset):
		from gregory.admin import get_user_organizations

		if not self.has_add_permission(request):
			self.message_user(
				request,
				"You don't have permission to create announcements.",
				level=messages.ERROR,
			)
			return None

		# Materialize org IDs once as a set to avoid re-evaluating the queryset
		# on every per-source permission check inside the loop.
		user_org_ids = (
			None
			if request.user.is_superuser
			else set(get_user_organizations(request.user))
		)

		created = []
		skipped_sending = []
		skipped_perm = 0

		for source in queryset:
			# Per-source permission re-check. Mirrors _get_announcement_or_404.
			if user_org_ids is not None:
				if source.organization_id not in user_org_ids:
					skipped_perm += 1
					continue

			if source.status in ("sending", "queued"):
				skipped_sending.append(source.subject)
				continue

			copy = Announcement.objects.create(
				subject=source.subject,
				header_title=source.header_title,
				header_tagline=source.header_tagline,
				show_header_tagline=source.show_header_tagline,
				preheader_text=source.preheader_text,
				body=source.body,
				created_by=request.user,
				organization=source.organization,
				status="draft",
			)
			# Defensive: ensure no recipients_count/failures_count/sent_at
			# carry over (defaults already handle this; keep explicit for
			# readers).
			# lists M2M intentionally left empty (see spec, Goal 4).
			created.append(copy)

		if skipped_sending:
			self.message_user(
				request,
				"Skipped %d announcement(s) currently sending or queued to send: %s"
				% (
					len(skipped_sending),
					", ".join(skipped_sending),
				),
				level=messages.WARNING,
			)

		if skipped_perm:
			self.message_user(
				request,
				"Skipped %d announcement(s) you don't have permission to duplicate."
				% skipped_perm,
				level=messages.WARNING,
			)

		if not created:
			self.message_user(
				request,
				"No announcements were duplicated.",
				level=messages.INFO,
			)
			return None

		if len(created) == 1:
			self.message_user(
				request,
				"Duplicated 1 announcement as a draft.",
				level=messages.SUCCESS,
			)
			return redirect(
				reverse("admin:subscriptions_announcement_change", args=[created[0].pk])
			)

		self.message_user(
			request,
			"Duplicated %d announcements as drafts." % len(created),
			level=messages.SUCCESS,
		)
		return None

	@admin.action(permissions=["change"], description="Reset stuck 'Sending' announcements back to Draft")
	def reset_stuck_announcements(self, request, queryset):
		"""
		Recovery for an announcement left in "sending" by a crashed or killed
		send (process restart, OOM). Resets to "draft" so the author can hit
		Send again; the idempotent send loop in
		subscriptions.utils.announcement_send.send_announcement skips any
		subscriber already recorded as a successful AnnouncementRecipient, so
		re-sending never duplicates a delivery.
		"""
		stuck = queryset.filter(status="sending")
		count = stuck.count()
		stuck.update(status="draft")
		if count:
			self.message_user(
				request,
				"Reset %d stuck announcement(s) back to draft. Re-sending will "
				"skip subscribers who already received it." % count,
				level=messages.WARNING,
			)
		else:
			self.message_user(
				request,
				"No selected announcements were stuck in 'Sending'.",
				level=messages.INFO,
			)

	def get_urls(self):
		urls = super().get_urls()
		custom_urls = [
			path(
				"<int:announcement_id>/preview/",
				self.admin_site.admin_view(self.preview_view),
				name="subscriptions_announcement_preview",
			),
			path(
				"<int:announcement_id>/send-test/",
				self.admin_site.admin_view(self.send_test_view),
				name="subscriptions_announcement_send_test",
			),
			path(
				"<int:announcement_id>/send/",
				self.admin_site.admin_view(self.send_view),
				name="subscriptions_announcement_send",
			),
		]
		return custom_urls + urls

	def _get_announcement_or_404(self, request, announcement_id):
		"""Get announcement and verify user has access."""
		announcement = get_object_or_404(Announcement, pk=announcement_id)
		if not request.user.is_superuser:
			from gregory.admin import get_user_organizations

			user_orgs = get_user_organizations(request.user)
			if user_orgs is not None:
				# Evaluate the queryset once into a set for O(1) membership check.
				if announcement.organization_id not in set(user_orgs):
					return None
		return announcement

	def _render_announcement_email(
		self,
		announcement,
		subscriber=None,
		site=None,
		list_id=None,
		custom_settings=None,
	):
		"""Render announcement as HTML email using the base template.

		Delegates to subscriptions.utils.announcement_send so the admin
		preview/test-send paths and the real send loop (used by both the
		"queued" send flow and the send_announcement command) can never
		render an announcement differently from one another.
		"""
		return render_announcement_email(
			announcement,
			subscriber=subscriber,
			site=site,
			list_id=list_id,
			custom_settings=custom_settings,
		)

	def _render_announcement_text(self, announcement, subscriber=None):
		"""Render plain-text version of the announcement."""
		return render_announcement_text(announcement, subscriber=subscriber)

	def preview_view(self, request, announcement_id):
		announcement = self._get_announcement_or_404(request, announcement_id)
		if announcement is None or not self.has_view_permission(request, announcement):
			from django.http import HttpResponseForbidden

			return HttpResponseForbidden("Access denied.")

		from subscriptions.management.commands.utils.get_credentials import (
			get_site_and_settings,
		)
		from types import SimpleNamespace

		# Resolve branding from the first selected list so the footer matches
		# what recipients actually see.
		site, custom_settings = None, None
		first_list = announcement.lists.select_related("team", "site").first()
		if first_list:
			from sitesettings.models import CustomSetting

			try:
				site, custom_settings = get_site_and_settings(first_list)
			except CustomSetting.DoesNotExist:
				# No CustomSetting for the list's site — the site alone still gives
				# the preview its domain.
				site = first_list.site
				custom_settings = None

		# Mock subscriber so the greeting and footer unsubscribe block render.
		mock_subscriber = SimpleNamespace(
			first_name="Gregory",
			email="subscriber@example.com",
			unsubscribe_token="preview-token",
		)

		list_id = first_list.list_id if first_list else None
		html = self._render_announcement_email(
			announcement,
			subscriber=mock_subscriber,
			site=site,
			list_id=list_id,
			custom_settings=custom_settings,
		)
		response = HttpResponse(html)
		response["X-Frame-Options"] = "SAMEORIGIN"
		return response

	def send_test_view(self, request, announcement_id):
		announcement = self._get_announcement_or_404(request, announcement_id)
		# Sending spends the organisation's Postmark quota (and, for the real
		# send, mails every subscriber): it needs change, not just view.
		if announcement is None or not self.has_change_permission(request, announcement):
			from django.http import HttpResponseForbidden

			return HttpResponseForbidden("Access denied.")

		if request.method == "POST":
			from subscriptions.management.commands.utils.send_email import send_email
			from subscriptions.management.commands.utils.get_credentials import (
				get_postmark_credentials,
				get_site_and_settings,
			)
			from sitesettings.models import CustomSetting
			from subscriptions.utils.announcement_send_validation import (
				validate_announcement_send_config,
			)
			from django.conf import settings as dj_settings

			# Use the first list's team for credentials
			first_list = announcement.lists.select_related("team", "site").first()
			if not first_list:
				messages.error(
					request,
					"No lists selected. Please select at least one list before sending a test.",
				)
				return redirect(
					reverse(
						"admin:subscriptions_announcement_change",
						args=[announcement.pk],
					)
				)

			try:
				site, custom_settings = get_site_and_settings(first_list)
			except CustomSetting.DoesNotExist:
				# Resolve site without CustomSetting so we can still report it.
				site = first_list.site
				custom_settings = None

			# Validate before attempting to send — abort with clear error if broken.
			errors = validate_announcement_send_config(
				announcement,
				site,
				custom_settings,
				probe_media=getattr(dj_settings, "ANNOUNCEMENT_PROBE_MEDIA", False),
			)
			if errors:
				for msg in errors:
					messages.error(request, msg)
				return redirect(
					reverse(
						"admin:subscriptions_announcement_change",
						args=[announcement.pk],
					)
				)

			# Validation above has already refused a site without credentials.
			credentials = get_postmark_credentials(site)

			html = self._render_announcement_email(
				announcement, site=site, custom_settings=custom_settings
			)
			text = self._render_announcement_text(announcement)

			sender_name = (
				(custom_settings.sender_name or custom_settings.title)
				if custom_settings
				else None
			) or "Gregory AI"
			try:
				response = send_email(
					to=request.user.email,
					subject=f"[TEST] {announcement.subject}",
					html=html,
					text=text,
					site=site,
					sender_name=sender_name,
					api_token=credentials.token,
					api_url=credentials.url,
				)
				if response.status_code == 200:
					messages.success(
						request, f"Test email sent to {request.user.email}."
					)
				else:
					messages.error(
						request, f"Failed to send test email: {response.text}"
					)
			except Exception as e:
				messages.error(request, f"Error sending test email: {e}")

			return redirect(
				reverse(
					"admin:subscriptions_announcement_change", args=[announcement.pk]
				)
			)

		# GET — show confirmation form
		from subscriptions.management.commands.utils.get_credentials import (
			get_site_and_settings,
		)
		from sitesettings.models import CustomSetting
		from bs4 import BeautifulSoup as _BeautifulSoup

		preview_info = None
		first_list = announcement.lists.select_related("team", "site").first()
		if first_list:
			try:
				_site, _cs = get_site_and_settings(first_list)
			except CustomSetting.DoesNotExist:
				_site = first_list.site
				_cs = None
			# Normalise api_domain: strip any scheme/path so we never build
			# double-scheme preview URLs like https://https://api.example.com/...
			_api_domain_raw = (getattr(_cs, "api_domain", "") or "").strip()
			_api_domain = strip_scheme(_api_domain_raw)  # bare host[:port] or ''
			_sender_prefix = (
				getattr(_cs, "sender_email_prefix", "") or "gregory"
			).strip()
			_sender_addr = f"{_sender_prefix}@{_site.domain}" if _site else ""
			# Compute rewritten src for every /media/ image in the body.
			_soup = _BeautifulSoup(announcement.body or "", "html.parser")
			image_rewrites = []
			for _img in _soup.find_all("img"):
				_src = _img.get("src", "")
				if _src.startswith("/media/") and _api_domain:
					image_rewrites.append((_src, f"https://{_api_domain}{_src}"))
				else:
					image_rewrites.append((_src, _src))
			preview_info = {
				"site_domain": _site.domain if _site else "",
				"api_domain": _api_domain,
				"sender_addr": _sender_addr,
				"sender_name": (
					getattr(_cs, "sender_name", "")
					or getattr(_cs, "title", "")
					or "Gregory AI"
				),
				"image_rewrites": image_rewrites,
				"list_name": first_list.list_name,
			}

		context = {
			**self.admin_site.each_context(request),
			"announcement": announcement,
			"user_email": request.user.email,
			"title": f"Send Test: {announcement.subject}",
			"opts": self.model._meta,
			"preview_info": preview_info,
		}
		return render(
			request, "admin/subscriptions/announcement/send_test.html", context
		)

	def send_view(self, request, announcement_id):
		announcement = self._get_announcement_or_404(request, announcement_id)
		if announcement is None or not self.has_change_permission(request, announcement):
			from django.http import HttpResponseForbidden

			return HttpResponseForbidden("Access denied.")

		if announcement.status in ("sent", "sending", "queued"):
			messages.warning(
				request,
				"This announcement has already been sent or queued to send."
				if announcement.status != "queued"
				else "This announcement is already queued to send.",
			)
			return redirect(
				reverse(
					"admin:subscriptions_announcement_change", args=[announcement.pk]
				)
			)

		target_lists = announcement.lists.select_related("team__organization").all()

		# Build subscriber info per list for display and sending
		list_info = []
		all_subscribers = {}  # email -> (subscriber, list) — deduplicate by email
		for lst in target_lists:
			active_subs = list(
				Subscribers.objects.filter(
					list_subscriptions__list=lst,
					list_subscriptions__is_active=True,
					active=True,
				).distinct()
			)
			list_info.append(
				{
					"list": lst,
					"subscriber_count": len(active_subs),
				}
			)
			for sub in active_subs:
				if sub.email not in all_subscribers:
					all_subscribers[sub.email] = (sub, lst)

		if request.method == "POST":
			from subscriptions.management.commands.utils.get_credentials import (
				get_site_and_settings,
			)
			from sitesettings.models import CustomSetting
			from subscriptions.utils.announcement_send_validation import (
				validate_announcement_send_config,
			)
			from django.conf import settings as dj_settings

			# Validate every list's config BEFORE marking the announcement as
			# 'queued' so a broken config leaves the announcement in its
			# prior state (draft/failed) and the author can fix and retry.
			# send_announcement() re-validates each list at send time too —
			# this pass exists only to give immediate, per-list feedback
			# without flipping status. Iterate target_lists (not
			# all_subscribers) so a list with zero active subscribers is
			# still validated and can block the send.
			list_errors: dict[int, list[str]] = {}
			for _lst in target_lists:
				try:
					_site, _cs = get_site_and_settings(_lst)
				except CustomSetting.DoesNotExist:
					_site = _lst.site
					_cs = None
				errs = validate_announcement_send_config(
					announcement,
					_site,
					_cs,
					probe_media=getattr(dj_settings, "ANNOUNCEMENT_PROBE_MEDIA", False),
				)
				if errs:
					list_errors[_lst.list_id] = errs

			if list_errors:
				for pk, errs in list_errors.items():
					list_name = next(
						(lst.list_name for lst in target_lists if lst.list_id == pk),
						f"List {pk}",
					)
					for msg in errs:
						messages.error(request, f"{list_name}: {msg}")
				return redirect(
					reverse(
						"admin:subscriptions_announcement_change",
						args=[announcement.pk],
					)
				)

			# All lists validated — queue rather than send here. The actual
			# Postmark calls happen in the send_announcement management
			# command (cron), so a large send can never be killed mid-flight
			# by nginx's/gunicorn's request timeouts. send_announcement()
			# skips subscribers already recorded as successfully delivered,
			# so this is safe to do again for a "failed" announcement.
			announcement.status = "queued"
			announcement.save(update_fields=["status"])
			messages.success(
				request,
				"Announcement queued for sending. It will go out with the "
				"next scheduled run of the send_announcement command.",
			)
			return redirect(
				reverse(
					"admin:subscriptions_announcement_change", args=[announcement.pk]
				)
			)

		# GET — show confirmation page
		# Mirror send_announcement()'s skip rule: a subscriber with a
		# successful AnnouncementRecipient row for this announcement won't
		# be mailed again, so the confirm page's counts (and the button
		# label) must reflect that split rather than the raw audience —
		# otherwise a resumed announcement overstates how many people will
		# actually receive it (see docs/subscriptions.md).
		already_sent_subscriber_ids = set(
			AnnouncementRecipient.objects.filter(
				announcement=announcement, success=True
			).values_list("subscriber_id", flat=True)
		)
		new_recipients_count = 0
		already_received_count = 0
		for sub, _lst in all_subscribers.values():
			if sub.subscriber_id in already_sent_subscriber_ids:
				already_received_count += 1
			else:
				new_recipients_count += 1

		context = {
			**self.admin_site.each_context(request),
			"announcement": announcement,
			"list_info": list_info,
			"total_subscribers": len(all_subscribers),
			"new_recipients_count": new_recipients_count,
			"already_received_count": already_received_count,
			"title": f"Confirm Send: {announcement.subject}",
			"opts": self.model._meta,
		}
		return render(
			request, "admin/subscriptions/announcement/send_confirm.html", context
		)

	def change_view(self, request, object_id, form_url="", extra_context=None):
		extra_context = extra_context or {}
		try:
			announcement = Announcement.objects.get(pk=object_id)
			# "failed" is included so an announcement that hit a suppressed
			# recipient or a transient error can be retried from the UI —
			# send_announcement() skips subscribers already recorded as
			# successfully delivered, so retrying never double-mails anyone.
			extra_context["show_send_buttons"] = announcement.status in (
				"draft",
				"failed",
			) and self.has_change_permission(request, announcement)
		except Announcement.DoesNotExist:
			pass
		return super().change_view(
			request, object_id, form_url, extra_context=extra_context
		)
