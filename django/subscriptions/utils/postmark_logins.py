"""
The webhook login each site and organisation has in Postmark.

The username is not stored: ``site-<Site id>`` or ``org-<Organization id>``
says which record to check the password against.
"""

import hmac
import re

from django.utils.html import format_html

from gregory.models import OrganizationCredentials, OrganizationSite
from sitesettings.models import CustomSetting
from subscriptions.utils.render_email_body import strip_scheme

_USERNAME_RE = re.compile(r"(site|org)-([1-9][0-9]{0,17})")

NO_ADDRESS_HOST = (
	"No address yet: set api_domain on this site, or on the organisation's "
	"default site."
)


def site_username(site_id):
	return f"site-{site_id}"


def organization_username(organization_id):
	return f"org-{organization_id}"


def _record_for(username):
	match = _USERNAME_RE.fullmatch(username)
	if not match:
		return None
	kind, pk = match.group(1), int(match.group(2))
	if kind == "site":
		return CustomSetting.objects.filter(site_id=pk).order_by("pk").first()
	return OrganizationCredentials.objects.filter(organization_id=pk).first()


def tenant_login_matches(username, password):
	"""Whether this username and password belong to a site or organisation."""
	record = _record_for(username)
	if record is None:
		return False
	expected = (record.postmark_webhook_password or "").strip()
	if not expected:
		return False
	return hmac.compare_digest(password.encode("utf-8"), expected.encode("utf-8"))


def _api_host(site_id):
	custom_settings = CustomSetting.objects.filter(site_id=site_id).order_by("pk").first()
	return strip_scheme(custom_settings.api_domain) if custom_settings else ""


def _default_site_api_host(organization_id):
	link = (
		OrganizationSite.objects.filter(organization_id=organization_id)
		.order_by("-is_default", "id")
		.first()
	)
	return _api_host(link.site_id) if link else ""


def site_api_host(site_id):
	"""The site's api_domain, else that of its organisation's default site."""
	host = _api_host(site_id)
	if host:
		return host
	link = OrganizationSite.objects.filter(site_id=site_id).first()
	return _default_site_api_host(link.organization_id) if link else ""


def organization_api_host(organization_id):
	return _default_site_api_host(organization_id)


def webhook_address_html(username, password, host):
	"""The address to paste into Postmark, for an admin page."""
	if not password:
		return "-"
	if not host:
		return NO_ADDRESS_HOST
	scheme = "http" if host.split(":")[0] in ("localhost", "127.0.0.1") else "https"
	return format_html(
		"<code>{}</code>", f"{scheme}://{username}:{password}@{host}/webhooks/"
	)
