"""
Create the records a new tenant needs: an organisation, a team, a site and the
site's settings.

Everything starts closed: the API is private, the research assistant is off,
and there are no subjects, sources or email lists. The command ends with a list
of what to do in the admin.

A record that already exists is left exactly as it is, so the command can be
run again. Without --commit nothing is kept.

  docker exec gregory python manage.py add_tenant --domain example.org \\
      --name "Example" --admin-email someone@example.org
  ... --commit

docs/adding-a-tenant.md has the whole procedure.
"""

import re

from django.conf import settings
from django.contrib.sites.models import Site
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.http.request import validate_host
from django.urls import reverse
from django.utils.text import slugify
from organizations.models import Organization

from gregory.models import OrganizationSite, Team
from gregory.site_resolution import bare_hostname
from sitesettings.models import CustomSetting

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN_RE = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")


class Command(BaseCommand):
	help = (
		"Create the organisation, team, site and site settings for a new tenant, "
		"all closed to the public. A dry run unless --commit is given."
	)

	def add_arguments(self, parser):
		parser.add_argument(
			"--domain", required=True, help="The tenant's domain, without https:// or api. (example.org)."
		)
		parser.add_argument(
			"--name", required=True, help="Name of the organisation."
		)
		parser.add_argument(
			"--admin-email", required=True, help="Contact address saved in the site's settings."
		)
		parser.add_argument("--title", help="Name of the site, also used in its emails. Default: the same as --name.")
		parser.add_argument("--team", help="Team name. Default: the same as --name.")
		parser.add_argument("--api-domain", help="Address of the API. Default: api.<domain>.")
		parser.add_argument(
			"--existing-organization",
			action="store_true",
			help="Add the site to the organisation called --name, which must already exist.",
		)
		parser.add_argument(
			"--commit", action="store_true", help="Keep the result. Without it, nothing is saved."
		)

	def handle(self, *args, **options):
		domain = self._domain(options["domain"], "--domain")
		for prefix in ("api", settings.MCP_EDITOR_HOST_PREFIX):
			if domain.startswith(f"{prefix}."):
				raise CommandError(
					f"--domain is the tenant's own domain, without '{prefix}.': {domain[len(prefix) + 1:]}"
				)
		api_domain = self._domain(options["api_domain"] or f"api.{domain}", "--api-domain")
		name = options["name"].strip()
		title = (options["title"] or name).strip()
		team_name = (options["team"] or name).strip()
		if not name or not title or not team_name:
			raise CommandError("--name, --title and --team cannot be blank.")

		self.rows = []
		try:
			with transaction.atomic():
				site = self._site(domain, title)
				organization = self._organization(site, name, domain, options["existing_organization"])
				self._team(organization, team_name, domain)
				self._link(organization, site)
				custom = self._settings(site, title, api_domain, options["admin_email"].strip())
				if not options["commit"]:
					transaction.set_rollback(True)
		except ValidationError as exc:
			raise CommandError(f"Nothing was saved. {' '.join(exc.messages)}") from None
		except IntegrityError as exc:
			first_line = str(exc).strip().splitlines()[0]
			raise CommandError(f"Nothing was saved. The database refused it: {first_line}") from None
		self._print(site, organization, custom, options["commit"])

	def _domain(self, value, option):
		value = value.strip().lower()
		if len(value) > 100 or not _DOMAIN_RE.fullmatch(value):
			raise CommandError(
				f"{option} must be a plain domain such as example.org, with no https://, port or path."
			)
		return value

	def _keep(self, kind, obj, label):
		self.rows.append(("already there", kind, label))
		return obj

	def _create(self, kind, obj, label):
		obj.full_clean()
		obj.save()
		self.rows.append(("new", kind, label))
		return obj

	def _slug(self, manager, name, domain):
		"""An unused slug from the name, or from the domain if the name has no Latin letters."""
		base = (slugify(name) or slugify(domain.replace(".", "-")))[:40].strip("-")
		slug, n = base, 2
		while manager.filter(slug=slug).exists():
			slug, n = f"{base}-{n}", n + 1
		return slug

	def _site(self, domain, title):
		site = Site.objects.filter(domain__iexact=domain).first()
		if site:
			return self._keep("Site", site, site.domain)
		return self._create("Site", Site(domain=domain, name=title[:50]), domain)

	def _organization(self, site, name, domain, use_existing):
		link = OrganizationSite.objects.filter(site=site).select_related("organization").first()
		if link:
			if link.organization.name.strip().lower() != name.lower():
				raise CommandError(
					f"{site.domain} already belongs to another organisation, '{link.organization.name}'."
				)
			return self._keep("Organisation", link.organization, link.organization.name)

		found = list(Organization.objects.filter(name__iexact=name)[:2])
		if found and not use_existing:
			# Joining it would show this tenant's data to that organisation's people.
			raise CommandError(
				f"There is already an organisation called '{found[0].name}'. Use another --name, or "
				"--existing-organization to add this site to it."
			)
		if use_existing:
			if len(found) != 1:
				raise CommandError(
					f"--existing-organization needs exactly one organisation called '{name}'; "
					f"there {'are several' if found else 'is none'}."
				)
			return self._keep("Organisation", found[0], found[0].name)
		slug = self._slug(Organization.objects, name, domain)
		organization = self._create("Organisation", Organization(name=name, slug=slug), name)
		if not slugify(name):
			# On creation the slug is always made from the name, and comes out
			# as "" or "-2" when the name has no Latin letters.
			organization.slug = slug
			organization.save()
		return organization

	def _team(self, organization, name, domain):
		team = Team.all_objects.filter(organization=organization, name__iexact=name).first()
		if team:
			if not team.is_active:
				raise CommandError(
					f"The team '{team.name}' exists but is inactive. Reactivate it in the admin, or use --team."
				)
			return self._keep("Team", team, team.name)
		slug = self._slug(Team.all_objects, name, domain)
		return self._create("Team", Team(organization=organization, name=name, slug=slug), name)

	def _link(self, organization, site):
		link = OrganizationSite.objects.filter(organization=organization, site=site).first()
		if link:
			return self._keep("Site link", link, str(link))
		# An organisation has one default site; the first one it gets is that one.
		has_default = OrganizationSite.objects.filter(organization=organization, is_default=True).exists()
		link = OrganizationSite(organization=organization, site=site, is_default=not has_default)
		return self._create("Site link", link, str(link))

	def _settings(self, site, title, api_domain, admin_email):
		custom = CustomSetting.objects.filter(site=site).order_by("setting_id").first()
		if custom:
			return self._keep("Site settings", custom, custom.title)
		if CustomSetting.objects.filter(title=title).exists():
			raise CommandError(f"Another site is already called '{title}'. Use another --title.")
		# Two sites on one API address would leave Gregory unable to tell them apart.
		for other in CustomSetting.objects.select_related("site"):
			if bare_hostname(other.api_domain) == api_domain:
				raise CommandError(f"{api_domain} is already the API address of {other.site.domain}.")
		custom = CustomSetting(
			site=site,
			title=title,
			admin_email=admin_email,
			api_domain=api_domain,
			api_public=False,
			rss_enabled=False,
			mcp_enabled=False,
		)
		return self._create("Site settings", custom, title)

	def _print(self, site, organization, custom, commit):
		out = self.stdout.write
		for state, kind, label in self.rows:
			out(f"  {state:<14}{kind:<15}{label}")

		if not commit:
			out(self.style.SUCCESS("\nDry run: nothing was saved. Add --commit to keep it."))
			return

		open_to_public = [
			label
			for label, on in (
				("API", custom.api_public),
				("RSS", custom.rss_enabled),
				("research assistant", custom.mcp_enabled),
			)
			if on
		]
		if open_to_public:
			out(self.style.WARNING(f"\nSaved. Already switched on for this site: {', '.join(open_to_public)}."))
		else:
			out(self.style.SUCCESS(f"\nSaved. {site.domain} is site {site.pk}, and nothing in it is public."))

		site_page = reverse("admin:sites_site_change", args=[site.pk])
		org_page = reverse("admin:organizations_organization_change", args=[organization.pk])
		out("\nStill to do:")
		api_host = bare_hostname(custom.api_domain)
		if api_host and not validate_host(api_host, settings.ALLOWED_HOSTS):
			out(f"  - Add {api_host} to EXTRA_ALLOWED_HOSTS in .env, then: docker compose up -d gregory")
		out(f"  - Enter the Postmark token: {site_page}")
		out(f"  - Enter the ORCID keys, if used: {org_page}")
		out("  - Add the people, subjects, sources and email lists")
		out(f"  - Put the subjects in the site's scope, then switch on the public API: {site_page}")
