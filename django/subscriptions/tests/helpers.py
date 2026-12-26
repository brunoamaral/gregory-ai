"""Shared set-up for tests that need email lists."""

import base64

from django.contrib.sites.models import Site

from gregory.models import OrganizationCredentials, OrganizationSite
from subscriptions.models import Lists


def give_organization_site(organization, site=None):
	"""
	Make sure `organization` owns a site, and return it.

	Links `site` when given. Otherwise returns the organisation's site, or links
	the current site (SITE_ID) if nobody owns it, or creates a new one. A site
	another organisation owns is left alone, so the list rules still apply.
	"""
	if site is None:
		link = (
			OrganizationSite.objects.filter(organization=organization)
			.order_by("-is_default", "id")
			.first()
		)
		if link:
			return link.site
		site = Site.objects.get_current()
		if OrganizationSite.objects.filter(site=site).exists():
			site = Site.objects.create(
				domain=f"org-{organization.pk}.test", name=organization.name[:50]
			)
	if not OrganizationSite.objects.filter(site=site).exists():
		OrganizationSite.objects.create(organization=organization, site=site)
	return site


def basic_auth(username, password):
	token = base64.b64encode(f"{username}:{password}".encode()).decode()
	return f"Basic {token}"


def organization_credentials(organization):
	"""The organisation's credentials, with a Postmark token and so a webhook login."""
	credentials, _ = OrganizationCredentials.objects.get_or_create(
		organization=organization
	)
	if not credentials.postmark_api_token:
		credentials.postmark_api_token = f"token-{organization.pk}"
		credentials.save()
	return credentials


def webhook_auth(credentials):
	return basic_auth(
		f"org-{credentials.organization_id}", credentials.postmark_webhook_password
	)


def create_list(**fields):
	"""`Lists.objects.create`, with the organisation given a site first."""
	site = give_organization_site(fields["team"].organization, fields.get("site"))
	fields.setdefault("site", site)
	return Lists.objects.create(**fields)
