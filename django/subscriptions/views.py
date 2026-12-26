import base64
import binascii
import io
import json
import logging

from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.sites.models import Site
from django.core.exceptions import DisallowedHost
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.db import InterfaceError, OperationalError, transaction
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render, get_object_or_404
from django.utils.timezone import now as tz_now
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from PIL import Image, ImageOps
from urllib.parse import urlparse

from api.utils.utils import getIPAddress
from gregory.site_resolution import find_site_by_domain
from sitesettings.models import CustomSetting
from subscriptions.forms import SubscribersForm
from subscriptions.models import (
	AuthorContactOptOut,
	AuthorOutreach,
	Subscribers,
	Lists,
	ListSubscription,
)
from subscriptions.utils.author_optout import record_author_opt_out
from subscriptions.utils.email_events import handle_email_event
from subscriptions.utils.postmark_logins import tenant_login
from subscriptions.utils.postmark_webhook import handle_subscription_change
from subscriptions.utils.signup import (
	Signup,
	join_lists,
	lists_open_to,
	request_confirmation,
)
from subscriptions.utils.suppression import (
	OPTED_OUT,
	OPTED_OUT_AGAIN,
	forget_subscriptions,
	keep_switched_off,
	lock_subscribers,
)

logger = logging.getLogger(__name__)


def _site_allowed_domains(site):
	"""
	Return the effective allowed_domains string for a Site.

	Combines the site's ``CustomSetting.allowed_domains`` with the Site's own
	domain so that requests from the canonical site host are always accepted,
	even when no allowed_domains are configured.
	"""
	configured = ""
	if site is not None:
		custom = CustomSetting.objects.filter(site=site).order_by("pk").first()
		if custom and custom.allowed_domains:
			configured = custom.allowed_domains
	own = (site.domain or "").strip() if site is not None else ""
	if own and configured:
		return f"{own},{configured}"
	return own or configured


def _parse_origin(value):
	"""urlparse() an Origin or Referer header; None if it cannot be parsed."""
	try:
		return urlparse(value)
	except ValueError:
		return None


def _get_redirect_base(request, site):
	"""
	Return a validated base URL (scheme + netloc) for post-subscription redirects.

	The request Origin (or Referer) must match a domain in ``site``'s
	``CustomSetting.allowed_domains`` (or the site's own domain), using
	subdomain-aware matching, over http or https. If no match is found the
	site's own domain is used as a safe fallback.
	"""
	origin = request.META.get("HTTP_ORIGIN") or request.META.get("HTTP_REFERER", "")
	parsed = _parse_origin(origin) if origin else None
	if parsed and parsed.scheme in ("http", "https"):
		origin_hostname = parsed.hostname  # IPv6-safe, no port
		if origin_hostname and _origin_matches_allowed(
			origin_hostname, _site_allowed_domains(site)
		):
			return f"{parsed.scheme}://{parsed.netloc}"
	scheme = "https" if request.is_secure() else "http"
	return f"{scheme}://{site.domain}"


def _get_client_ip(request):
	"""The client address recorded as ``ListSubscription.consent_ip``.

	Delegates to ``getIPAddress()`` (``X-Real-IP``, else ``REMOTE_ADDR``) so the
	GDPR consent record holds the address nginx saw, not one the client chose.
	``CF-Connecting-IP`` and ``X-Forwarded-For`` are not read: both arrive from
	the client unless a CDN in front overwrites them, and Django can't tell
	which happened. Behind Cloudflare, nginx's ``real_ip`` module restores the
	client address into ``$remote_addr`` (and so ``X-Real-IP``), trusting
	``CF-Connecting-IP`` only from Cloudflare's ranges; see
	``nginx-example-configuration/nginx.conf``.
	"""
	return getIPAddress(request)


def _origin_matches_allowed(origin_host, allowed_domains_str):
	"""
	Return True if origin_host (or its parent domain after stripping one
	subdomain level) appears in the comma-separated allowed_domains_str.

	origin_host may be a bare hostname or a netloc containing a port; port
	and IPv6 brackets are normalised via urlparse before comparison.
	"""
	host = urlparse(f"//{origin_host}").hostname or ""
	host = host.lower()
	allowed = {
		d.strip().lower() for d in (allowed_domains_str or "").split(",") if d.strip()
	}
	if host in allowed:
		return True
	parts = host.split(".")
	if len(parts) >= 3:
		parent = ".".join(parts[1:])
		if parent in allowed:
			return True
	return False


def _check_origin_allowed(origin_host, site):
	"""
	Return True if origin_host is permitted to submit subscribers on this site.

	The origin must match either the site's own domain or a domain listed in
	the site's ``CustomSetting.allowed_domains`` (subdomain-aware). When no
	allowed_domains are configured, only the site's own domain is accepted.
	"""
	return _origin_matches_allowed(origin_host, _site_allowed_domains(site))


def _resolve_site_from_request(request):
	"""
	Resolve the current Site from Origin/Referer headers, falling back to
	the request Host header and finally to the default SITE_ID site.

	Subdomain-aware: 'www.example.com' resolves to the 'example.com' Site.
	"""
	origin = request.META.get("HTTP_ORIGIN") or request.META.get("HTTP_REFERER", "")
	parsed = _parse_origin(origin) if origin else None
	if parsed:
		hostname = parsed.hostname  # IPv6-safe, no port
		if hostname:
			site = find_site_by_domain(hostname)
			if site:
				return site
	try:
		host = request.get_host()
	except DisallowedHost:
		host = None
	if host:
		site = find_site_by_domain(host)
		if site:
			return site
	return Site.objects.get_current()


@csrf_exempt
@require_POST
def subscribe_view(request):
	# ``request.POST`` may contain multiple ``list`` values when the user
	# checks more than one subscription option.
	list_ids = request.POST.getlist("list")
	# A non-numeric value names no list, and would make the query raise.
	numeric_ids = [lid for lid in list_ids if lid.isdecimal()]
	subscription_lists = list(Lists.objects.filter(pk__in=numeric_ids))

	# Non-identifying context echoed on every failure-path log line below —
	# resolved list IDs, origin host, target site. Enough to tell "our own
	# form is posting bad list IDs" apart from "a scraper is hitting the
	# endpoint" without ever recording who submitted the form (no email, no
	# name, no other field value — see the GDPR note in the module plan).
	origin_header = request.META.get("HTTP_ORIGIN") or request.META.get(
		"HTTP_REFERER", ""
	)
	parsed_origin = _parse_origin(origin_header) if origin_header else None
	origin_host = parsed_origin.hostname if parsed_origin else None  # IPv6-safe, no port

	# Derive the target site from the submitted lists so that origin validation
	# and redirect-base calculation use the correct site's allowed_domains in
	# multi-site deployments. With no list, use the site the request came from.
	# When lists span multiple sites, use the default site: taking the request's
	# own site would make the origin check below pass by definition.
	site_ids = {lst.site_id for lst in subscription_lists}
	if len(site_ids) == 1:
		target_site = Site.objects.get(pk=next(iter(site_ids)))
	elif site_ids:
		logger.warning(
			"subscribe_view: lists span multiple sites (%s); "
			"falling back to default site for origin validation.",
			site_ids,
		)
		target_site = Site.objects.get_current()
	else:
		target_site = _resolve_site_from_request(request)

	log_context = "list_ids=%s origin_host=%s target_site=%s" % (
		list_ids,
		origin_host,
		target_site.domain,
	)

	# Determine redirect base before processing the form so we can redirect
	# to the correct domain even when the form is invalid.
	redirect_base = _get_redirect_base(request, target_site)

	# Validate that every requested list ID resolved to a real List.
	if list_ids:
		found_ids = {str(lst.pk) for lst in subscription_lists}
		missing_ids = [lid for lid in list_ids if lid not in found_ids]
		if missing_ids:
			logger.error(
				"subscribe_view: requested list IDs %s do not exist in the database. "
				"Check that the form is posting correct list IDs. (%s)",
				missing_ids,
				log_context,
			)
			return HttpResponseRedirect(f"{redirect_base}/error/")
	else:
		# No list selected at all — nothing to subscribe to.
		logger.error(
			"subscribe_view: no list IDs submitted. "
			"The form must include at least one 'list' field value. (%s)",
			log_context,
		)
		return HttpResponseRedirect(f"{redirect_base}/error/")

	# Origin validation: reject requests unless the origin matches the
	# target site's CustomSetting.allowed_domains (or the site's own domain).
	# If no Origin/Referer header is present (e.g. server-side or API usage)
	# the request is allowed through with a warning.
	if origin_header:
		if parsed_origin is None or (
			origin_host and not _check_origin_allowed(origin_host, target_site)
		):
			logger.warning(
				"subscribe_view: request from unauthorized origin '%s' rejected. (%s)",
				origin_host,
				log_context,
			)
			accept_header = request.META.get("HTTP_ACCEPT", "")
			is_ajax = request.META.get("HTTP_X_REQUESTED_WITH") == "XMLHttpRequest"
			if is_ajax or "application/json" in accept_header:
				return JsonResponse({"error": "Origin not permitted."}, status=403)
			return HttpResponseRedirect(f"{redirect_base}/error/")
	else:
		logger.warning(
			"subscribe_view: no Origin or Referer header present; "
			"site attribution may be inaccurate. (%s)",
			log_context,
		)

	subscriber_form = SubscribersForm(request.POST)

	if subscriber_form.is_valid():
		first_name = subscriber_form.cleaned_data["first_name"]
		last_name = subscriber_form.cleaned_data["last_name"]
		# Stored in lower case, so look it up that way.
		email = subscriber_form.cleaned_data["email"].lower()
		profile = subscriber_form.cleaned_data.get("profile", "")

		try:
			source_site = _resolve_site_from_request(request)
			open_lists = lists_open_to(email, subscription_lists)
			existing = Subscribers.objects.filter(email=email).first()

			# Every outcome shows the same page, so that the form does not
			# reveal who has opted out.
			if open_lists and existing and not existing.active:
				request_confirmation(
					existing.pk, open_lists, source_site=source_site, profile=profile
				)
			elif open_lists:
				subscriber, created = Subscribers.objects.get_or_create(
					email=email,
					defaults={
						"first_name": first_name,
						"last_name": last_name,
					},
				)
				if not created:
					subscriber.first_name = first_name
					subscriber.last_name = last_name
					subscriber.save()
				join_lists(
					subscriber,
					open_lists,
					client_ip=_get_client_ip(request),
					source_site=source_site,
					profile=profile,
				)

			return HttpResponseRedirect(f"{redirect_base}/thank-you/")

		except Exception as e:
			# exc_info=True is what makes this actionable: the message alone
			# (e.g. "duplicate key value violates ...") rarely says where in
			# the save path it happened. Compare the API's catch-all at
			# django/api/views.py:875, which also emits a full traceback.
			logger.error(
				"Subscription error: %s (%s)",
				e,
				log_context,
				exc_info=True,
			)
			return HttpResponseRedirect(f"{redirect_base}/error/")

	else:
		# One emission, not two: under concurrent traffic, a separate
		# "Form is invalid." line and a separate form.errors line interleave
		# with other requests' log output and can't be reliably paired back
		# together. Log only the failed *field names* — never
		# subscriber_form.errors' values or subscriber_form.data, which would
		# put submitted PII (e.g. the attempted email) into the log.
		logger.error(
			"subscribe_view: form invalid, failed fields=%s (%s)",
			sorted(subscriber_form.errors.keys()),
			log_context,
		)
		return HttpResponseRedirect(f"{redirect_base}/error/")


def confirm_signup(request, token):
	"""
	The link emailed to someone who opted out of everything and signed up again.
	GET only asks, since mail scanners open links; POST turns the lists on.
	"""
	signup = Signup.from_token(token)
	if signup is None or signup.superseded:
		state = "expired"
	elif request.method == "POST":
		state = "done" if signup.confirm(_get_client_ip(request)) else "refused"
	else:
		state = "ask" if signup.allowed else "refused"
	return render(
		request,
		"subscriptions/signup_confirm.html",
		{"state": state, "signup": signup},
		status=200 if state in ("ask", "done") else 400,
	)


# ---------------------------------------------------------------------------
# Unsubscribe views
# ---------------------------------------------------------------------------


def _unsubscribe_confirm(request, token, scope, extra_id=None):
	"""
	Shared helper rendering GET (confirmation form) and handling POST (action).

	scope: 'list' | 'site' | 'all'
	extra_id: list_id for scope='list', site_id for scope='site', None for 'all'
	"""
	subscriber = get_object_or_404(Subscribers, unsubscribe_token=token)

	if request.method == "POST":
		with transaction.atomic():
			locked = lock_subscribers([subscriber.pk])
			mine = ListSubscription.objects.filter(subscriber=subscriber)
			if scope == "list":
				mine = mine.filter(list_id=extra_id)
			elif scope == "site":
				mine = mine.filter(list__site_id=extra_id)
			elif scope == "all":
				subscriber._change_reason = (
					OPTED_OUT if locked[subscriber.pk].active else OPTED_OUT_AGAIN
				)
				subscriber.active = False
				subscriber.save(update_fields=["active"])
				keep_switched_off(subscriber.pk)
			scope_ids = list(mine.values_list("pk", flat=True))
			updated = mine.filter(is_active=True).update(
				is_active=False, unsubscribed_at=tz_now()
			)
			# Also those a suppression has off for now, so lifting it leaves them off.
			updated += forget_subscriptions(subscriber.pk, scope_ids)

		return render(
			request,
			"subscriptions/unsubscribe_done.html",
			{
				"subscriber": subscriber,
				"scope": scope,
				"updated_count": updated,
			},
		)

	# GET: show confirmation page
	context = {
		"subscriber": subscriber,
		"scope": scope,
		"extra_id": extra_id,
		"token": token,
	}
	if scope == "list":
		context["list_obj"] = get_object_or_404(Lists, pk=extra_id)
	elif scope == "site":
		context["site_obj"] = get_object_or_404(Site, pk=extra_id)
	return render(request, "subscriptions/unsubscribe_confirm.html", context)


def unsubscribe_list(request, token, list_id):
	"""Unsubscribe from a single list."""
	return _unsubscribe_confirm(request, token, scope="list", extra_id=list_id)


def unsubscribe_site(request, token, site_id):
	"""Unsubscribe from every list whose ``Lists.site`` matches the given site."""
	return _unsubscribe_confirm(request, token, scope="site", extra_id=site_id)


def unsubscribe_all(request, token):
	"""Global opt-out — marks subscriber as inactive and deactivates all list subscriptions."""
	return _unsubscribe_confirm(request, token, scope="all")


def author_optout(request, token):
	"""
	Author outreach opt-out: ``/subscriptions/author-optout/<token>/``. See
	docs/author-outreach-spec.md "Legal basis and consent" ("Opt-out") and
	docs/author-outreach.md.

	``token`` is ``AuthorOutreach.opt_out_token`` — it resolves to exactly
	one (site, author) outreach row and is never a resolvable person
	identifier on its own (docs/author-outreach-spec.md "Non-goals"). Mirrors
	``_unsubscribe_confirm`` above: GET renders a confirmation page and
	mutates nothing — mail clients and security scanners prefetch links,
	and a prefetched GET would silently opt someone out without them
	having clicked anything. The opt-out itself only happens on POST, and
	is idempotent (``record_author_opt_out`` no-ops on an address that is
	already opted out).

	The opt-out this writes is global and keyed on the email address, not
	on this row or this site — see ``AuthorContactOptOut``'s model
	docstring. It affects future email only: it does not touch
	``AuthorOutreach.status``, ``Authors``, or anything the author's
	public profile page reads — see the spec's "Opt-out scope".
	"""
	outreach = get_object_or_404(AuthorOutreach, opt_out_token=token)

	if request.method == "POST":
		record_author_opt_out(outreach.email, AuthorContactOptOut.REASON_OPT_OUT)
		return render(
			request,
			"subscriptions/author_optout_done.html",
			{"outreach": outreach},
		)

	return render(
		request,
		"subscriptions/author_optout_confirm.html",
		{"outreach": outreach},
	)


# ---------------------------------------------------------------------------
# Postmark webhook (suppression / reactivation)
# ---------------------------------------------------------------------------

# RecordTypes Postmark is configured to send (see docs/subscriptions.md).
# Anything outside this set is logged and ignored rather than acted on —
# this endpoint is provider-agnostic (path is /webhooks/, not
# /webhooks/postmark/), so an unrecognised RecordType may just mean a
# different system started posting here.
_POSTMARK_KNOWN_RECORD_TYPES = frozenset(
	{"SubscriptionChange", "Delivery", "Bounce", "Open", "SpamComplaint", "Click"}
)


def _basic_auth_login(request):
	"""The (username, password) sent with HTTP basic auth, or None."""
	auth_header = request.META.get("HTTP_AUTHORIZATION", "")
	if not auth_header.startswith("Basic "):
		return None
	try:
		decoded = base64.b64decode(auth_header[len("Basic ") :]).decode("utf-8")
		username, password = decoded.split(":", 1)
	except (ValueError, UnicodeDecodeError, binascii.Error):
		return None
	return username, password


def _postmark_webhook_record(request):
	"""
	The site's CustomSetting or organisation's OrganizationCredentials whose
	webhook login was sent with HTTP basic auth, or None.

	Postmark does not support HMAC webhook signatures (their docs say so
	explicitly, despite a TypeScript sample suggesting otherwise) — basic
	auth is the only supported protection.
	"""
	login = _basic_auth_login(request)
	if login is None:
		return None
	try:
		return tenant_login(*login)
	except (OperationalError, InterfaceError):
		raise  # the database is unavailable: postmark_webhook asks for a retry
	except Exception:
		# Anything but a 403 makes Postmark retry for hours.
		logger.exception("postmark_webhook: could not check the login.")
		return None


@csrf_exempt
@require_POST
def postmark_webhook(request):
	"""
	Receives Postmark webhook events (Delivery, Bounce, SpamComplaint, Open,
	Click, Subscription Change).

	Only Subscription Change drives suppression/reactivation state — see
	subscriptions.utils.postmark_webhook.handle_subscription_change and
	docs/subscriptions.md for the policy. Every *other* recognised
	RecordType is appended to the EmailEvent log via
	subscriptions.utils.email_events.handle_email_event — see EmailEvent's
	model docstring for exactly what is (and, deliberately, is not) kept
	from each payload.

	Subscription Change is deliberately NOT also passed to
	handle_email_event: SuppressionEvent, written above, is the sole record
	for that type. See handle_email_event's docstring for why (the short
	version: Postmark's all-zero placeholder MessageID on these events
	collided with EmailEvent's dedup key and silently dropped genuine
	events).

	Auth failures return 403 (not 401): Postmark stops retrying on 403 and
	keeps retrying everything else, so a misconfigured credential should fail
	once and loudly rather than hammer this endpoint for hours.

	If the database is unavailable while the login is checked or a
	Subscription Change is applied, the answer is 503, so that Postmark sends
	the event again: a lost one is a lost opt-out, and a repeat is harmless.

	Every other outcome — including a payload that cannot be read — returns 200
	quickly. Postmark retries any non-200, and Subscription Change events are
	only retried for ~21 minutes, so slow or wrongly-erroring responses
	genuinely lose data. A bug in handle_email_event or
	handle_subscription_change is logged by them and must not turn a webhook
	call into a non-200 response.
	"""
	try:
		return _receive_postmark_event(request)
	except (OperationalError, InterfaceError):
		logger.exception("postmark_webhook: database unavailable; asking for a retry.")
		return HttpResponse(status=503)


def _receive_postmark_event(request):
	record = _postmark_webhook_record(request)
	if record is None:
		return HttpResponse(status=403)

	try:
		payload = json.loads(request.body)
	except Exception:
		logger.warning("postmark_webhook: request body is not valid JSON.", exc_info=True)
		return HttpResponse(status=200)

	if not isinstance(payload, dict):
		logger.warning("postmark_webhook: request body is not a JSON object.")
		return HttpResponse(status=200)

	record_type = payload.get("RecordType")
	if not isinstance(record_type, str):
		record_type = ""
	if record_type == "SubscriptionChange":
		# SuppressionEvent (above) is the sole record for this type — do
		# NOT also call handle_email_event here. See that function's
		# docstring for why: it's not an oversight.
		handle_subscription_change(payload, record)
	elif record_type in _POSTMARK_KNOWN_RECORD_TYPES:
		handle_email_event(payload)
	else:
		logger.warning(
			"postmark_webhook: unrecognised RecordType %r; ignoring.", record_type
		)

	return HttpResponse(status=200)


# ---------------------------------------------------------------------------
# Hardened CKEditor 5 upload endpoint
# ---------------------------------------------------------------------------

_UPLOAD_MAX_SIZE = 2 * 1024 * 1024  # 2 MB
# 1 200 px — 2× the standard 600 px email body width, so images stay sharp
# on retina / HiDPI mail clients when the browser scales them to 600 css px.
_UPLOAD_MAX_WIDTH = 1200
# Per-format save quality settings (used only when a resize or EXIF-orient
# correction is needed; images already ≤ _UPLOAD_MAX_WIDTH pass through
# byte-for-byte unchanged).
_JPEG_QUALITY = 88  # above the ringing threshold on screenshots/text
_WEBP_QUALITY = 90  # WebP scale ≠ JPEG scale; ~90 gives visual parity
_PNG_COMPRESS_LEVEL = 9  # PNG is lossless — max zlib effort is safe

# User-controlled content_type is the first gate; Pillow-detected format is
# the authoritative second gate (see comment in the view).
_UPLOAD_ALLOWED_TYPES = frozenset(
	{"image/jpeg", "image/png", "image/gif", "image/webp"}
)
_UPLOAD_ALLOWED_FORMATS = frozenset({"JPEG", "PNG", "GIF", "WEBP"})
_FORMAT_TO_CONTENT_TYPE = {
	"JPEG": "image/jpeg",
	"PNG": "image/png",
	"GIF": "image/gif",
	"WEBP": "image/webp",
}


@require_POST
@staff_member_required
def ckeditor_upload(request):
	"""
	Hardened CKEditor 5 image upload endpoint.

	Validates file size (≤ 2 MB), MIME type (JPEG / PNG / GIF / WebP),
	and Pillow readability.  Images wider than 1 200 px are resized
	(LANCZOS, aspect ratio preserved) before storage.  1 200 px is 2× the
	standard 600 px email body width, which keeps images sharp on retina /
	HiDPI mail clients.

	Images already ≤ 1 200 px wide are passed through byte-for-byte
	unchanged *unless* they carry a non-default EXIF orientation tag, in
	which case the orientation is baked in and the image is re-saved at
	high quality.

	Animated GIFs are flattened to their first frame when resizing is
	required; GIFs already ≤ 1 200 px wide pass through unchanged.

	Delegates storage to ``django_ckeditor_5.views.handle_uploaded_file``
	so the file ends up in the same place as a native CKEditor upload.

	Returns the JSON shape that the CKEditor 5 upload adapter expects:
	``{"url": "..."}`` on success, ``{"error": {"message": "..."}}`` on
	failure (HTTP 400).
	"""
	upload = request.FILES.get("upload")
	if not upload:
		return JsonResponse({"error": {"message": "No file provided."}}, status=400)

	# ---- size check -------------------------------------------------------
	if upload.size > _UPLOAD_MAX_SIZE:
		return JsonResponse(
			{"error": {"message": "File too large. Maximum allowed size is 2 MB."}},
			status=400,
		)

	# ---- MIME type check --------------------------------------------------
	if upload.content_type not in _UPLOAD_ALLOWED_TYPES:
		return JsonResponse(
			{
				"error": {
					"message": "File type not allowed. Please upload a JPEG, PNG, GIF, or WebP image."
				}
			},
			status=400,
		)

	# ---- Pillow integrity check -------------------------------------------
	try:
		upload.seek(0)
		Image.open(upload).verify()
	except Exception:
		return JsonResponse(
			{"error": {"message": "The file does not appear to be a valid image."}},
			status=400,
		)

	# Re-open after verify() (which exhausts the stream)
	upload.seek(0)
	try:
		image = Image.open(upload)
		image.load()
	except Exception:
		return JsonResponse(
			{"error": {"message": "Could not decode image data."}},
			status=400,
		)

	# ---- Pillow-reported format check ------------------------------------
	# content_type is user-controlled and unreliable; validate the format
	# Pillow detected from the actual file bytes.  This prevents a TIFF (or
	# other disallowed format) from slipping through with a spoofed MIME type.
	canonical_fmt = image.format  # e.g. 'JPEG', 'PNG', 'GIF', 'WEBP'
	if canonical_fmt not in _UPLOAD_ALLOWED_FORMATS:
		return JsonResponse(
			{
				"error": {
					"message": "File type not allowed. Please upload a JPEG, PNG, GIF, or WebP image."
				}
			},
			status=400,
		)
	canonical_content_type = _FORMAT_TO_CONTENT_TYPE[canonical_fmt]

	# ---- EXIF orientation --------------------------------------------------
	# Bake in the EXIF orientation tag (e.g. portrait phone photos stored
	# rotated).  This is a no-op for images without an orientation tag.
	# We detect whether a correction was actually needed so we can decide
	# whether to pass small images through unchanged.
	exif_orientation = image.getexif().get(0x0112, 1)  # tag 274 = Orientation
	needs_orient_fix = exif_orientation != 1
	image = ImageOps.exif_transpose(image)

	# ---- resize / re-encode if necessary ----------------------------------
	# If the image is already ≤ max width AND no EXIF fix was needed, send
	# the original bytes straight to storage without re-encoding, so there
	# is zero quality loss.
	needs_resize = image.width > _UPLOAD_MAX_WIDTH

	if not needs_resize and not needs_orient_fix:
		# Pass through original bytes unchanged, but normalise content_type to
		# the Pillow-detected canonical value.  A client could legally declare
		# 'image/jpeg' while uploading a PNG (both are in _UPLOAD_ALLOWED_TYPES)
		# and the user-supplied content_type would otherwise be forwarded to
		# handle_uploaded_file(), causing the stored file's metadata to lie
		# about its format.
		upload.seek(0)
		if upload.content_type != canonical_content_type:
			raw = upload.read()
			upload = InMemoryUploadedFile(
				file=io.BytesIO(raw),
				field_name="upload",
				name=upload.name,
				content_type=canonical_content_type,
				size=len(raw),
				charset=None,
			)
	else:
		if needs_resize:
			image.thumbnail((_UPLOAD_MAX_WIDTH, 10_000), Image.LANCZOS)

		# Build per-format save kwargs with quality-preserving settings.
		save_kwargs = {"format": canonical_fmt}

		# Preserve ICC colour profile so colours don't shift.
		icc = image.info.get("icc_profile")
		if icc:
			save_kwargs["icc_profile"] = icc

		if canonical_fmt == "JPEG":
			save_kwargs.update(
				quality=_JPEG_QUALITY,
				optimize=True,
				progressive=True,
				subsampling=2,  # 4:2:0 — Pillow default; keeps files small
			)
		elif canonical_fmt == "WEBP":
			save_kwargs.update(
				quality=_WEBP_QUALITY,
				method=6,  # slower encoder pass, better compression ratio
			)
		elif canonical_fmt == "PNG":
			save_kwargs.update(
				optimize=True,
				compress_level=_PNG_COMPRESS_LEVEL,
			)
		elif canonical_fmt == "GIF":
			# Animated GIFs are flattened to the first frame on resize.
			save_kwargs["save_all"] = False

		buf = io.BytesIO()
		image.save(buf, **save_kwargs)
		encoded_size = buf.getbuffer().nbytes
		if encoded_size > _UPLOAD_MAX_SIZE:
			# The re-encoded output is larger than the original upload cap
			# (possible when a heavily-compressed original is re-saved at a
			# higher quality for EXIF-orientation baking).  We proceed rather
			# than reject — the user already passed validation and a post-
			# processing rejection would be confusing UX.  Log so operators
			# can monitor and adjust _JPEG_QUALITY / _UPLOAD_MAX_SIZE if needed.
			logger.warning(
				"ckeditor_upload: re-encoded %s (%s) grew from %d to %d bytes "
				"(exceeds _UPLOAD_MAX_SIZE=%d); storing anyway.",
				upload.name,
				canonical_fmt,
				upload.size,
				encoded_size,
				_UPLOAD_MAX_SIZE,
			)
		buf.seek(0)
		upload = InMemoryUploadedFile(
			file=buf,
			field_name="upload",
			name=upload.name,
			content_type=canonical_content_type,
			size=encoded_size,
			charset=None,
		)

	# ---- delegate to django_ckeditor_5 storage ----------------------------
	from django_ckeditor_5.views import handle_uploaded_file
	from urllib.parse import urlparse as _urlparse

	url = handle_uploaded_file(upload)
	# Defensive: if the storage backend ever returns an absolute URL (e.g. S3),
	# collapse it to the relative /media/... path so CKEditor always inserts
	# relative srcs (decision D1 in specs/announcement-image-host-per-site.md).
	_parsed = _urlparse(url)
	if _parsed.scheme or _parsed.netloc:
		url = _parsed.path
	return JsonResponse({"url": url})
