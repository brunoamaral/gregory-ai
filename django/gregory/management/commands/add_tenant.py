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

from gregory.models import OrganizationApiSettings, OrganizationSite, Team
from gregory.site_resolution import bare_hostname, find_site_by_domain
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
		parser.add_argument("--team", help="Team name. Default: the same as --name, or none if the organisation has a team.")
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
		for prefix in ("www", "api", settings.MCP_EDITOR_HOST_PREFIX):
			if domain.startswith(f"{prefix}."):
				raise CommandError(
					f"--domain is the tenant's own domain, without '{prefix}.': {domain[len(prefix) + 1:]}"
				)
		api_domain = self._domain(options["api_domain"] or f"api.{domain}", "--api-domain", 253)
		name = options["name"].strip()
		title = (options["title"] or name).strip()
		team_name = (options["team"] or name).strip()
		admin_email = options["admin_email"].strip()
		if not name or not title or not team_name or not admin_email:
			raise CommandError("--name, --title, --team and --admin-email cannot be blank.")

		self.rows = []
		try:
			with transaction.atomic():
				site = self._site(domain, title, name, options["existing_organization"])
				organization = self._organization(site, name, domain, options["existing_organization"])
				self._team(organization, team_name, domain, bool(options["team"]))
				self._link(organization, site)
				custom = self._settings(site, title, api_domain, admin_email)
				switched_on = self._switched_on(site, organization)
				if not options["commit"]:
					transaction.set_rollback(True)
		except ValidationError as exc:
			raise CommandError(f"Nothing was saved. {' '.join(exc.messages)}") from None
		except IntegrityError as exc:
			first_line = str(exc).strip().splitlines()[0]
			raise CommandError(f"Nothing was saved. The database refused it: {first_line}") from None
		self._print(site, organization, custom, switched_on, options["commit"])

	def _domain(self, value, option, max_length=100):
		value = value.strip().lower()
		if len(value) > max_length:
			raise CommandError(f"{option} is too long: {max_length} characters at most.")
		if not _DOMAIN_RE.fullmatch(value):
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

	def _site(self, domain, title, name, use_existing):
		matches = [s for s in Site.objects.all() if bare_hostname(s.domain) == domain]
		if len(matches) > 1:
			raise CommandError(f"Several sites have the domain {domain}. Remove the extra ones in the admin first.")
		if matches:
			site = matches[0]
			if site.domain != domain:
				# Requests are matched to a site by its exact domain, in lower case.
				raise CommandError(
					f"Site {site.pk} is stored as '{site.domain}', so Gregory cannot find it. "
					f"Change it to {domain} in the admin first."
				)
			if not OrganizationSite.objects.filter(site=site).exists() and self._in_use(site):
				# Its subjects or lists may be someone else's, and would come with it.
				raise CommandError(
					f"{domain} exists and has settings or other data, but belongs to no organisation. "
					"Check whose it is, and link it to its organisation in the admin first."
				)
			return self._keep("Site", site, site.domain)

		# A subdomain without a site of its own counts as its parent's, so a new
		# site there takes those requests away from the parent.
		parent = find_site_by_domain(domain)
		if parent:
			link = OrganizationSite.objects.filter(site=parent).select_related("organization").first()
			if not use_existing or not link or not self._same(link.organization.name, name):
				raise CommandError(f"{domain} is part of {parent.domain}, which is already a site here.")
		for other in CustomSetting.objects.select_related("site"):
			if bare_hostname(other.api_domain) == domain:
				raise CommandError(f"{domain} is already the API address of {other.site.domain}.")
		return self._create("Site", Site(domain=domain, name=title[:50]), domain)

	def _in_use(self, site):
		"""Whether any record of any kind points at the site."""
		return any(
			rel.related_model._base_manager.filter(**{rel.field.name: site}).exists()
			for rel in Site._meta.get_fields(include_hidden=True)
			if rel.auto_created and rel.is_relation
		)

	def _same(self, a, b):
		return a.strip().lower() == b.strip().lower()

	def _organization(self, site, name, domain, use_existing):
		link = OrganizationSite.objects.filter(site=site).select_related("organization").first()
		if link:
			if not self._same(link.organization.name, name):
				raise CommandError(
					f"{site.domain} already belongs to another organisation, '{link.organization.name}'."
				)
			return self._keep("Organisation", link.organization, link.organization.name)

		found = [o for o in Organization.objects.all() if self._same(o.name, name)]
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
			if not found[0].is_active:
				raise CommandError(f"The organisation '{found[0].name}' is inactive. Reactivate it in the admin first.")
			return self._keep("Organisation", found[0], found[0].name)
		slug = self._slug(Organization.objects, name, domain)
		organization = self._create("Organisation", Organization(name=name, slug=slug), name)
		if not slugify(name):
			# On creation the slug is always made from the name, and comes out
			# as "" or "-2" when the name has no Latin letters.
			organization.slug = slug
			organization.save()
		return organization

	def _team(self, organization, name, domain, named):
		if not named:
			# Teams may have been renamed since, so any active one will do.
			team = Team.objects.filter(organization=organization).order_by("pk").first()
			if team:
				return self._keep("Team", team, team.name)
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
		# Only the first site becomes the default: with none marked, the oldest one
		# is used, and marking this one would move the organisation's lists to it.
		has_sites = OrganizationSite.objects.filter(organization=organization).exists()
		link = OrganizationSite(organization=organization, site=site, is_default=not has_sites)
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
		for other in Site.objects.exclude(pk=site.pk):
			if bare_hostname(other.domain) == api_domain:
				raise CommandError(f"{api_domain} is already the domain of another site.")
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

	def _switched_on(self, site, organization):
		"""What the public can already see, when some of the records existed before."""
		flags = (
			("API", "api_public"),
			("RSS", "rss_enabled"),
			("research assistant", "mcp_enabled"),
			("sitemap", "generate_sitemap"),
		)
		rows = CustomSetting.objects.filter(site=site)
		found = [label for label, field in flags if rows.filter(**{field: True}).exists()]
		if OrganizationApiSettings.objects.filter(organization=organization, make_api_public=True).exists():
			found.append("the organisation's own details")
		return found

	def _print(self, site, organization, custom, switched_on, commit):
		out = self.stdout.write
		for state, kind, label in self.rows:
			out(f"  {state:<14}{kind:<15}{label}")
		if switched_on:
			out(self.style.WARNING(f"\nAlready switched on: {', '.join(switched_on)}."))

		if not commit:
			out(self.style.SUCCESS("\nDry run: nothing was saved. Add --commit to keep it."))
			return
		closed = "" if switched_on else ", and nothing in it is public"
		out(self.style.SUCCESS(f"\nSaved. {site.domain} is site {site.pk}{closed}."))

		site_page = reverse("admin:sites_site_change", args=[site.pk])
		org_page = reverse("admin:organizations_organization_change", args=[organization.pk])
		out("\nStill to do:")
		api_host = bare_hostname(custom.api_domain)
		if api_host and not validate_host(api_host, settings.ALLOWED_HOSTS):
			out(f"  - Add {api_host} to EXTRA_ALLOWED_HOSTS in .env, then: docker compose up -d gregory")
		out(f"  - If its website reads the API from the browser, add https://{site.domain} to CORS_ALLOWED_ORIGINS too")
		out(
			f"  - Before adding email lists, enter a Postmark token on the site or its "
			f"organisation; without one nothing is sent: {site_page}"
		)
		out("  - Enter the webhook URL, username and password shown on that page in Postmark")
		out(f"  - Enter the ORCID keys, if used: {org_page}")
		out("  - Add the people, subjects, sources and email lists")
		out(f"  - For the research assistant: manage.py seed_mcp_prompts --site {site.pk}")
		out(f"  - Put the subjects in the site's scope, then switch on the public API: {site_page}")
