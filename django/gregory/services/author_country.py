"""
Where an author's country comes from, and which source wins.

``Authors.country_source`` records the origin of ``Authors.country``. The precedence is one
list, kept here so that every writer (ORCID sync, admin, merge, importer, and the OpenAlex
derivation) applies the same rules:

	manual > orcid > unknown origin > openalex > no country
"""

from gregory.models import Authors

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
