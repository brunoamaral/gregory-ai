"""
Where an author's country comes from, and which source wins.

``Authors.country_source`` records the origin of ``Authors.country``. The precedence is one
list, kept here so that every writer (ORCID sync, admin, merge, importer, and the OpenAlex
derivation) applies the same rules:

	manual > orcid > unknown origin > openalex > no country
"""

from collections import Counter, defaultdict

from django.db import transaction
from django.db.models import Q
from django_countries import countries

from gregory.models import ArticleAuthorship, Authors

RECENT_PAPERS = 3
BATCH_SIZE = 5000

_RANKS = {
	Authors.CountrySource.MANUAL: 4,
	Authors.CountrySource.ORCID: 3,
	Authors.CountrySource.OPENALEX: 1,
}
UNKNOWN_ORIGIN_RANK = 2


def country_rank(author):
	"""How strongly the author's country is known: 4 manual, 3 orcid, 2 unknown origin, 1 openalex, 0 none.

	An author with no country ranks 0, whatever its source says.
	"""
	if not author.country:
		return 0
	return _RANKS.get(author.country_source, UNKNOWN_ORIGIN_RANK)


def take_stronger_country(keep, other):
	"""Copy ``other``'s country and source onto ``keep`` when it outranks keep's. Doesn't save.

	On equal rank ``keep`` stays as it is. Returns whether ``keep`` changed.
	"""
	if country_rank(other) > country_rank(keep):
		keep.country = other.country
		keep.country_source = other.country_source
		return True
	return False


def derive_country(papers):
	"""The country for papers given newest first, each a list of codes in OpenAlex's order.

	Pure: no query. Returns "" when no paper has a recognised country. A code that
	``django_countries`` doesn't know is dropped, and a paper left with none doesn't use up
	one of the ``RECENT_PAPERS`` places. Each country counts once per paper; the most
	frequent wins, and a tie goes to the first tied country met reading the papers newest
	first and each paper's countries in order.
	"""
	window = []
	for codes in papers:
		known = [c for c in dict.fromkeys(codes) if c in countries]
		if known:
			window.append(known)
		if len(window) == RECENT_PAPERS:
			break
	if not window:
		return ""
	tally = Counter(c for codes in window for c in codes)
	top = max(tally.values())
	return next(c for codes in window for c in codes if tally[c] == top)


def _papers_by_author(author_ids):
	"""Per author, the papers newest first, each a list of institution country codes.

	One query. Papers are ordered by ``published_date`` (undated last), then the highest
	article ID; the codes within a paper keep the order OpenAlex listed the institutions.
	"""
	through = ArticleAuthorship.institutions.through
	rows = (
		through.objects.filter(articleauthorship__author_id__in=author_ids)
		.exclude(institution__country_code="")
		.order_by("pk")
		.values_list(
			"articleauthorship__author_id",
			"articleauthorship__article_id",
			"articleauthorship__article__published_date",
			"institution__country_code",
		)
	)
	papers = defaultdict(dict)  # author -> article -> [published, codes]
	for author_id, article_id, published, code in rows:
		paper = papers[author_id].setdefault(article_id, [published, []])
		paper[1].append(code)
	ordered = {}
	for author_id, by_article in papers.items():
		ranked = sorted(
			by_article.items(),
			key=lambda item: (
				item[1][0] is not None,
				item[1][0].timestamp() if item[1][0] else 0,
				item[0],
			),
			reverse=True,
		)
		ordered[author_id] = [codes for _, (_, codes) in ranked]
	return ordered


def recompute_author_countries(author_ids, *, dry_run=False):
	"""Fill or refresh OpenAlex-derived countries. Returns a Counter with "filled" and "updated".

	Only authors with no country, or whose country came from OpenAlex, can change; a
	``manual``, ``orcid`` or unknown-origin country is never touched, and nothing is cleared
	when the rule finds no country. Writes in bulk, one transaction per batch, so no author
	history rows are added. ``dry_run`` counts the same changes without writing or locking.
	"""
	result = Counter(filled=0, updated=0)
	author_ids = sorted(set(author_ids))
	for start in range(0, len(author_ids), BATCH_SIZE):
		chunk = author_ids[start : start + BATCH_SIZE]
		with transaction.atomic():
			authors = Authors.objects.filter(pk__in=chunk).filter(
				Q(country__isnull=True)
				| Q(country="")
				| Q(country_source=Authors.CountrySource.OPENALEX)
			)
			if not dry_run:
				authors = authors.select_for_update().order_by("pk")
			authors = list(authors.only("author_id", "country", "country_source"))
			papers = _papers_by_author([a.author_id for a in authors])
			to_update = []
			for author in authors:
				derived = derive_country(papers.get(author.author_id, []))
				if not derived or derived == author.country.code:
					continue
				result["updated" if author.country else "filled"] += 1
				author.country = derived
				author.country_source = Authors.CountrySource.OPENALEX
				to_update.append(author)
			if to_update and not dry_run:
				Authors.objects.bulk_update(to_update, ["country", "country_source"])
	return result
