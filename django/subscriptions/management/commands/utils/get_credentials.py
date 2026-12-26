import re
from typing import NamedTuple

from gregory.models import (
	POSTMARK_DEFAULT_API_URL,
	OrganizationCredentials,
	OrganizationSite,
)
from sitesettings.models import CustomSetting

_SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)


def build_unsubscribe_base_url(site, customsettings=None):
	"""
	Return the base URL (scheme + host) used for unsubscribe links.

	Prefers CustomSetting.api_domain when non-empty; falls back to site.domain.
	Strips any scheme prefix an admin may have pasted into api_domain (e.g.
	"https://api.example.com" → "api.example.com") to prevent double-scheme URLs.
	"""
	raw = ""
	if customsettings and customsettings.api_domain:
		raw = customsettings.api_domain.strip()
	if not raw:
		raw = site.domain.strip() if site and site.domain else ""

	domain = _SCHEME_RE.sub("", raw).rstrip("/")
	if not domain:
		return ""

	scheme = "http" if domain in ("localhost", "127.0.0.1") else "https"
	return f"{scheme}://{domain}"


def get_orcid_credentials(organization):
	"""
	Resolve ORCID API credentials for the given organisation.

	All-or-nothing: returns (client_id, client_secret) only when both fields are
	populated on the organisation's OrganizationCredentials row.  Returns
	(None, None) when the credentials row is missing or either field is blank.

	Parameters
	----------
	organization : Organization
		A django-organizations Organisation instance (required).

	Returns
	-------
	tuple[str | None, str | None]
	"""
	try:
		org_creds = organization.credentials
		if org_creds.orcid_client_id and org_creds.orcid_client_secret:
			return (org_creds.orcid_client_id, org_creds.orcid_client_secret)
	except OrganizationCredentials.DoesNotExist:
		pass

	return (None, None)


def get_epo_ops_credentials(organization):
	"""
	Resolve EPO Open Patent Services credentials for the given organisation.

	All-or-nothing, like get_orcid_credentials: returns (consumer_key,
	consumer_secret) only when both fields are populated, otherwise (None, None).
	"""
	try:
		org_creds = organization.credentials
		if org_creds.epo_ops_consumer_key and org_creds.epo_ops_consumer_secret:
			return (org_creds.epo_ops_consumer_key, org_creds.epo_ops_consumer_secret)
	except OrganizationCredentials.DoesNotExist:
		pass

	return (None, None)


def get_ncbi_credentials(organization):
	"""
	Resolve NCBI E-utilities credentials for the given organisation.

	Unlike the all-or-nothing EPO helper, each value stands alone: NCBI works keyless,
	so returns (api_key, email, tool) with any of them None.
	"""
	try:
		org_creds = organization.credentials
		return (
			(org_creds.ncbi_api_key or "").strip() or None,
			(org_creds.ncbi_email or "").strip() or None,
			(org_creds.ncbi_tool or "").strip() or None,
		)
	except OrganizationCredentials.DoesNotExist:
		pass

	return (None, None, None)


class PostmarkCredentials(NamedTuple):
	token: str
	url: str
	source: object  # the CustomSetting or OrganizationCredentials it came from


def resolve_postmark_credentials(custom_settings, organization_credentials):
	"""
	The first of the two records that has a token, or None. There is no further
	fallback: with no token at either level nothing may be sent.
	"""
	for source in (custom_settings, organization_credentials):
		token = (getattr(source, "postmark_api_token", None) or "").strip()
		if token:
			url = (source.postmark_api_url or "").strip() or POSTMARK_DEFAULT_API_URL
			return PostmarkCredentials(token, url, source)
	return None


def get_postmark_credentials(site):
	"""
	Resolve the Postmark credentials for `site`: the site's own CustomSetting,
	then the OrganizationCredentials of the organisation that owns the site.

	Returns PostmarkCredentials, or None.
	"""
	if site is None:
		return None
	custom_settings = CustomSetting.objects.filter(site=site).order_by("pk").first()
	credentials = resolve_postmark_credentials(custom_settings, None)
	if credentials:
		return credentials
	link = (
		OrganizationSite.objects.filter(site=site)
		.select_related("organization__credentials")
		.first()
	)
	if link is None:
		return None
	return resolve_postmark_credentials(
		None, getattr(link.organization, "credentials", None)
	)


def get_site_and_settings(list_obj):
	"""
	The Site a list sends from, and that site's CustomSetting.

	Raises CustomSetting.DoesNotExist if the site has none.
	"""
	site = list_obj.site
	return (site, CustomSetting.objects.get(site=site))
