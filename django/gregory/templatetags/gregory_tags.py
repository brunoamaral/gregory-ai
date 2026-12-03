from django import template
from bs4 import BeautifulSoup
import re

register = template.Library()


@register.filter
def get_item(dictionary, key):
	"""
	Get an item from a dictionary safely
	"""
	if dictionary is None:
		return None
	return dictionary.get(key)


@register.filter
def split(value, delimiter):
	"""
	Split a string by a delimiter
	Usage: {{ email|split:"@"|first }}
	"""
	if value is None:
		return []
	return str(value).split(delimiter)


@register.filter
def clean_html_tags(value):
	"""
	Clean HTML and XML tags from text for email display.
	Removes tags like <div>, <jats:title>, <jats:sec>, etc.
	Usage: {{ article.summary|clean_html_tags|truncatechars:300 }}
	"""
	if not value:
		return ""

	# Use BeautifulSoup to remove HTML/XML tags with proper spacing
	soup = BeautifulSoup(value, "html.parser")
	cleaned = soup.get_text(separator=" ")

	# Additional regex cleanup for any remaining XML tags that might be missed
	# Remove JATS tags like <jats:title>, <jats:sec>, etc.
	cleaned = re.sub(r"<[^>]*jats:[^>]*>", " ", cleaned)
	cleaned = re.sub(r"</[^>]*jats:[^>]*>", " ", cleaned)

	# Remove any remaining XML/HTML tags
	cleaned = re.sub(r"<[^>]+>", " ", cleaned)

	# Clean up extra whitespace
	cleaned = re.sub(r"\s+", " ", cleaned)
	cleaned = cleaned.strip()

	return cleaned


@register.filter
def format_subject(subject, format_type="short"):
	"""
	Format a subject name based on the format type

	format_type options:
	- 'short': Just the subject name
	- 'team': Subject name [Team]
	- 'full': Subject name - Team (Organization)
	"""
	if not subject:
		return ""

	if format_type == "short":
		return subject.subject_name
	elif format_type == "team":
		if subject.team:
			return f"{subject.subject_name} [{subject.team.name}]"
		return subject.subject_name
	elif format_type == "full":
		return subject.get_full_name()
	else:
		# Default fallback
		return str(subject)


@register.filter
def format_team(team, format_type="default"):
	"""
	Format a team name based on the format type

	format_type options:
	- 'default': Team name (with org name only if different)
	- 'short': Just the team name
	- 'full': Always Team name (Organization name)
	"""
	if not team:
		return ""

	if format_type == "short":
		return team.name
	elif format_type == "full":
		if team.organization:
			return f"{team.name} ({team.organization.name})"
		return team.name
	else:  # default
		return str(team)


@register.filter
def has_attribute(obj, attribute):
	"""
	Check if an object has a specific attribute
	Usage: {% if article|has_attribute:'filtered_ml_predictions' %}...{% endif %}
	"""
	return hasattr(obj, attribute)


@register.filter
def with_utm_content(utm_params, content):
	"""
	Return a copy of utm_params with utm_content overridden, so a single
	base dict built by the sending command can be reused across link
	slots (article card, trial card, author link, footer, ...) without
	each slot leaking the wrong utm_content value.

	A falsy utm_params (no tracking configured for this send — e.g. an
	admin preview) stays falsy, so add_utm_params still no-ops instead of
	tagging the link with utm_content alone.

	Usage: {% with utm_params=utm_params|with_utm_content:"author" %}
	"""
	if not utm_params:
		return utm_params or {}
	return {**utm_params, "utm_content": content}


@register.simple_tag
def add_utm_params(url, utm_params, site_domain=""):
	"""
	Add UTM parameters to a URL for tracking, but only when the URL points
	at the sending site itself. Third-party destinations (DOI resolvers,
	trial registries, the original publisher) never get tagged, since
	Umami cannot see those clicks and the parameters would only leak into
	someone else's analytics.

	Usage: {% add_utm_params article.link utm_params site_domain %}

	The original query string is preserved byte-for-byte; only UTM keys
	that are not already present are appended. This avoids the
	decode/re-encode round trip of parse_qs()+urlencode(), which can
	silently rewrite '+', literal '%', or repeated keys in the input URL.

	Args:
	    url: The URL to modify
	    utm_params: Dictionary of UTM parameters
	    site_domain: The sending site's domain. Required to tag anything —
	        a missing/blank site_domain fails closed to a no-op rather
	        than falling back to tagging every host, so a caller can
	        never accidentally leak UTM params onto a third-party link by
	        forgetting to pass this.

	Returns:
	    URL with UTM parameters appended, or the original URL unchanged.
	"""
	if not url or not utm_params or not site_domain:
		return url

	from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

	parsed_url = urlparse(url)

	host = parsed_url.netloc.split(":")[0].lower()
	expected = site_domain.split(":")[0].lower()
	if host != expected:
		return url

	existing = parse_qs(parsed_url.query, keep_blank_values=True)
	additions = [(k, v) for k, v in utm_params.items() if k not in existing]
	if additions:
		sep = "&" if parsed_url.query else ""
		new_query = f"{parsed_url.query}{sep}{urlencode(additions)}"
	else:
		new_query = parsed_url.query

	new_url = urlunparse(
		(
			parsed_url.scheme,
			parsed_url.netloc,
			parsed_url.path,
			parsed_url.params,
			new_query,
			parsed_url.fragment,
		)
	)

	return new_url


@register.filter
def build_article_url(article_id, domain):
	"""
	Build article URL by combining domain and article ID.
	Usage: {{ article.article_id|build_article_url:site_domain }}
	"""
	if not article_id or not domain:
		return ""
	return f"https://{domain}/articles/{article_id}/"


@register.filter
def author_profile_url(orcid, base=""):
	"""
	Link target for an author: the site's author page when configured, else orcid.org.
	Usage: {{ author.ORCID|author_profile_url:author_page_base }}
	"""
	if not orcid:
		return ""
	if not base:
		return f"https://orcid.org/{orcid}"
	return f"{base.rstrip('/')}/{orcid}/"


@register.filter
def trial_page_url(trial, base=""):
	"""
	Link target for a trial: the site's trial page when configured, else the trial registry's page.
	Usage: {{ trial|trial_page_url:trial_page_base }}
	"""
	if not trial:
		return ""
	if not base:
		return trial.link or ""
	return f"{base.rstrip('/')}/{trial.trial_id}/"


def _days(count):
	return f"{count:,} day{'' if count == 1 else 's'}"


@register.filter
def patent_link_timing(link):
	"""How a patent-trial link's timing reads in the admin summary email.

	``filed during``, ``filed 1,241 days before`` or ``filed 5 days after``; an empty
	string when the timing is unknown (a link an editor added for a trial without dates).
	One place for the text and HTML versions of the email.
	"""
	if link.timing == "during":
		return "filed during"
	if link.timing == "before" and link.days_before_start is not None:
		return f"filed {_days(link.days_before_start)} before"
	if link.timing == "after" and link.days_after_completion is not None:
		return f"filed {_days(link.days_after_completion)} after"
	return ""


@register.filter
def patent_link_basis(link):
	"""The bracketed note after a patent-trial link in the admin summary email:
	``added by an editor`` for a manual link, else what the pair shares."""
	if link.source == "manual":
		return "added by an editor"
	if link.basis == "category":
		return "shared category"
	return "shared subject only"
