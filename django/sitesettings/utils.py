from .models import CustomSetting


def _page_base(site, custom_settings, flag, path):
	"""Base URL of a section of the site's frontend, or "" when it has none.

	`flag` names the CustomSetting boolean that says the site publishes the
	section. Resolves the CustomSetting itself when not passed —
	CustomSetting.site is a plain FK (not unique), so the lookup is ordered by
	setting_id for a deterministic choice if more than one row ever exists for
	a site.
	"""
	if site is None:
		return ""

	if custom_settings is None:
		custom_settings = (
			CustomSetting.objects.filter(site=site).order_by("setting_id").first()
		)

	if custom_settings is None or not getattr(custom_settings, flag):
		return ""

	domain = site.domain.strip() if site.domain else ""
	if not domain:
		return ""

	scheme = "http" if domain in ("localhost", "127.0.0.1") else "https"
	return f"{scheme}://{domain}/{path}"


def author_page_base(site, custom_settings=None):
	"""Base URL for this site's author profile pages, or "" when it has none.

	Callers append "/<orcid>/" to build the full link.
	"""
	return _page_base(site, custom_settings, "has_author_pages", "authors")


def trial_page_base(site, custom_settings=None):
	"""Base URL for this site's clinical trial pages, or "" when it has none.

	Callers append "/<trial_id>/" to build the full link. The flag is
	sitemap_include_trials, which means "this frontend publishes
	/trials/<trial_id>/" — the same one rss.feed_items.trial_url reads.
	"""
	return _page_base(site, custom_settings, "sitemap_include_trials", "trials")
