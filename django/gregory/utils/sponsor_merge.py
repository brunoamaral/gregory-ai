"""Shared Sponsor merge routine.

Extracted from the merge_sponsors management command so the same logic backs every
caller that folds one Sponsor into another: the merge_sponsors command itself,
sync_sponsor_seeds' stray-sponsor fold path, recompute_sponsor_alias_keys (PR D1), and
the SponsorMergeCandidate admin merge action (PR D2). One implementation, several
callers.
"""

import logging

from django.db import transaction

from gregory.models import (
	PatentApplicant,
	PatentTrialLink,
	Sponsor,
	SponsorAlias,
	_SPONSOR_TYPE_SOURCE_PRIORITY,
)

logger = logging.getLogger(__name__)

# Trailing legal-entity suffix tokens, stripped (never mid-name) to group spelling
# variants of one sponsor for human review: find_sponsor_merge_candidates' suffix_variant
# basis and the admin's "Look for duplicates" search. Never used to merge automatically.
_LEGAL_SUFFIXES = {
	"inc", "incorporated", "ltd", "limited", "llc", "llp", "plc", "gmbh", "ag", "sa",
	"srl", "bv", "nv", "as", "ab", "aps", "oy", "kk", "co", "corp", "corporation",
	"company", "pty", "pvt", "sarl", "spa", "kgaa", "lp",
	# Mostly seen dotted ("S.L.", "S.A.S.", "G.K.", "M.B.H.", "e.V.", "P.C.", "v.v.i.",
	# "s.r.o.", "Sp. z o.o.").
	"sl", "sas", "gk", "mbh", "ev", "pc", "vvi", "sro", "zoo", "sp",
}


def _join_trailing_initials(tokens: list[str]) -> list[str]:
	"""Join a trailing run of two or more single-letter tokens into one token:
	["ac", "immune", "s", "a"] -> ["ac", "immune", "sa"]. Only the end of the key,
	where a dotted legal suffix sits; initials elsewhere in a name are left alone."""
	run = 0
	while run < len(tokens) and len(tokens[-1 - run]) == 1:
		run += 1
	if run < 2 or run == len(tokens):
		return tokens
	return tokens[:-run] + ["".join(tokens[-run:])]


def _strip_legal_suffixes(key: str) -> str:
	tokens = _join_trailing_initials(key.split(" "))
	while tokens and tokens[-1] in _LEGAL_SUFFIXES:
		tokens.pop()
	return " ".join(tokens) or key


def _best_sponsor_type(sponsors: list[Sponsor]) -> tuple[str | None, str | None]:
	"""Deterministic pick among `sponsors` that have a sponsor_type set: highest
	_SPONSOR_TYPE_SOURCE_PRIORITY, then lowest id — so the result never depends on
	queryset/list ordering. Returns (None, None) if none of them has a type."""
	typed = [s for s in sponsors if s.sponsor_type]
	if not typed:
		return None, None
	best = max(
		typed,
		key=lambda s: (_SPONSOR_TYPE_SOURCE_PRIORITY.get(s.sponsor_type_source, -1), -s.pk),
	)
	return best.sponsor_type, best.sponsor_type_source


def merge_sponsors(target: Sponsor, others: list[Sponsor]) -> tuple[int, int]:
	"""Merge `others` into `target`: repoint their trials, patent applicants, patent-trial links and aliases
	onto `target`,
	carry `sponsor_type`/`sponsor_type_source` over to `target` only when it doesn't
	already have one — picking deterministically among `others` via
	_best_sponsor_type() rather than whichever happens to be processed first — then
	delete the emptied sponsors. Trials are repointed before the source sponsors are
	deleted, since Trials.primary_sponsor_normalized and PatentApplicant.sponsor are
	on_delete=PROTECT. Returns (trials_repointed, aliases_moved); the number of patent
	applicant rows repointed is logged, to keep the return shape stable for callers."""
	total_trials = 0
	total_aliases = 0
	with transaction.atomic():
		if not target.sponsor_type:
			best_type, best_source = _best_sponsor_type(others)
			if best_type is not None:
				target.sponsor_type = best_type
				target.sponsor_type_source = best_source
				target.save(update_fields=["sponsor_type", "sponsor_type_source", "updated_at"])
		for source in others:
			total_trials += source.trials.update(primary_sponsor_normalized=target)
			patents_repointed = PatentApplicant.objects.filter(sponsor=source).update(
				sponsor=target
			)
			# Links cascade-delete with their sponsor; keep them (suppressed ones
			# included) by repointing first.
			PatentTrialLink.objects.filter(sponsor=source).update(sponsor=target)
			if patents_repointed:
				logger.info(
					"merge_sponsors: repointed %d patent applicant row(s) from %r to %r",
					patents_repointed,
					source.name,
					target.name,
				)
			total_aliases += SponsorAlias.objects.filter(sponsor=source).update(sponsor=target)
			source.delete()
	return total_trials, total_aliases
