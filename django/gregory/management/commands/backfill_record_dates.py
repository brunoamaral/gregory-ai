"""One-time backfill of created_at / updated_at on configuration records.

Sources, Subject, TeamCategory, Team, Lab and Sponsor gained `created_at`,
`updated_at` and `created_at_estimated`. Rows that existed before have no
recorded creation date, so this command fills them from the evidence there is
and marks anything it had to guess with `created_at_estimated=True`.

Rules, in order; the first one that gives a date wins:

1. recorded    - the earliest "+" row in the model's own history.
2. link_history - the earliest history row of a related record that links to
   this one (an article, trial or patent history row naming a source or
   subject, a category assignment, a trial naming a sponsor). It only counts
   when it is more than 24 hours after that history table began, because a
   link dated at the very start of tracking only means the record already
   existed. Estimated.
3. fallback    - discovery dates of linked records (sources, subjects), the
   `Sponsor` table's migration time (sponsors), or the earliest child (teams).
   Estimated. Categories and labs have no fallback.
4. Ceiling: an estimate is never later than the row's earliest history row of
   any kind.
5. Otherwise created_at stays empty.

`updated_at` is the latest history row, for models that have history, and is
only set when it is empty.

Dry run by default. Writes use QuerySet.update(), so no history rows are
created and `updated_at` is not set to "now". Safe to run again: rows whose
created_at is already set are skipped, and with --overwrite-estimates the
estimated ones are recomputed. Recorded dates are never touched.
"""

import csv
from collections import Counter, defaultdict
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import Min, Max

from gregory.models import (
	ArticleCategoryAssignment,
	Articles,
	Patents,
	Sources,
	Sponsor,
	Subject,
	Team,
	TeamCategory,
	Trials,
	Lab,
)

MODEL_ORDER = ["Sources", "Subject", "TeamCategory", "Lab", "Sponsor", "Team"]
MIN_LINK_AGE = timedelta(hours=24)
SPONSOR_MIGRATION = "0084_sponsor_historicaltrials_lead_sponsor_class_and_more"
BATCH_SIZE = 500

RULE_RECORDED = "recorded"
RULE_LINK = "link_history"
RULE_FALLBACK = "fallback"
RULE_NONE = "none"
RULES = [RULE_RECORDED, RULE_LINK, RULE_FALLBACK, RULE_NONE]

MODELS = {
	"Sources": (Sources, "source_id", "name"),
	"Subject": (Subject, "id", "subject_name"),
	"TeamCategory": (TeamCategory, "id", "category_name"),
	"Lab": (Lab, "id", "name"),
	"Sponsor": (Sponsor, "id", "name"),
	"Team": (Team, "id", "name"),
}

REPORT_COLUMNS = [
	"model",
	"id",
	"name",
	"action",
	"created_at",
	"rule",
	"estimated",
	"updated_at",
	"candidate_recorded",
	"candidate_link_history",
	"candidate_fallback",
	"ceiling",
]


def _earliest(*dates):
	dates = [d for d in dates if d is not None]
	return min(dates) if dates else None


def _min_by_key(rows):
	"""Fold (key, date) pairs into {key: earliest date}, ignoring empty ones."""
	out = {}
	for key, value in rows:
		if key is None or value is None:
			continue
		if key not in out or value < out[key]:
			out[key] = value
	return out


def _merge_min(*dicts):
	out = {}
	for d in dicts:
		for key, value in d.items():
			if key not in out or value < out[key]:
				out[key] = value
	return out


class Command(BaseCommand):
	help = (
		"Fill created_at / updated_at on Sources, Subject, TeamCategory, Team, Lab and "
		"Sponsor rows that predate those columns. Dry run unless --apply is given."
	)

	def add_arguments(self, parser):
		parser.add_argument(
			"--apply",
			action="store_true",
			help="Write the dates. Without it nothing is changed.",
		)
		parser.add_argument(
			"--report",
			metavar="PATH",
			help="Write a CSV with one line per row: the date chosen, the rule, and the other candidates.",
		)
		parser.add_argument(
			"--model",
			action="append",
			choices=MODEL_ORDER,
			help="Limit to this model; repeat for several. Default: all six.",
		)
		parser.add_argument(
			"--overwrite-estimates",
			action="store_true",
			help="Also recompute rows whose created_at is an earlier estimate. Recorded dates are never touched.",
		)

	# ------------------------------------------------------------------ helpers

	def _history_start(self, qs, field="history_date"):
		return qs.aggregate(m=Min(field))["m"]

	def _first_by(self, history_qs, key_field, date_field="history_date", **filters):
		"""{key: earliest history date} for one history queryset, one query."""
		rows = (
			history_qs.filter(**filters)
			.exclude(**{f"{key_field}__isnull": True})
			.values_list(key_field)
			.annotate(m=Min(date_field))
		)
		return {key: value for key, value in rows}

	def _link_candidates(self, history_qs, key_field, date_field="history_date"):
		"""Earliest link per key, kept only when it is >24h after tracking started."""
		start = self._history_start(history_qs, date_field)
		if start is None:
			return {}
		firsts = self._first_by(history_qs, key_field, date_field)
		cutoff = start + MIN_LINK_AGE
		return {k: v for k, v in firsts.items() if v > cutoff}

	def _own_history(self, model):
		"""(recorded, ceiling, latest) dicts from a model's own history, 3 queries."""
		history = model.history.model.objects
		pk = model._meta.pk.name
		recorded = self._first_by(history, pk, history_type="+")
		ceiling = self._first_by(history, pk)
		latest = {
			key: value
			for key, value in history.values_list(pk).annotate(m=Max("history_date"))
			if key is not None
		}
		return recorded, ceiling, latest

	def _sponsor_table_time(self):
		"""When the migration that created the Sponsor table was applied, or None."""
		recorder = MigrationRecorder(connection)
		if not recorder.has_table():
			return None
		return (
			recorder.migration_qs.filter(app="gregory", name=SPONSOR_MIGRATION)
			.values_list("applied", flat=True)
			.first()
		)

	# ----------------------------------------------------------- per-model rules

	def _m2m_history(self, parent, field):
		from django.apps import apps

		return apps.get_model("gregory", f"Historical{parent.__name__}_{field}")

	def _m2m_candidates(self, parent, field, key):
		"""(candidates, tracking_start) for parent's M2M history, keyed by the target id."""
		hist = self._m2m_history(parent, field)
		start = hist.objects.aggregate(m=Min("history__history_date"))["m"]
		if start is None:
			return {}, None
		rows = (
			hist.objects.exclude(**{f"{key}__isnull": True})
			.values_list(key)
			.annotate(m=Min("history__history_date"))
		)
		cutoff = start + MIN_LINK_AGE
		return {k: v for k, v in rows if v > cutoff}, start

	def _m2m_discovery(self, parent, field, key, date_field):
		"""{target id: earliest discovery_date among the linked parent rows}."""
		through = getattr(parent, field).through
		parent_fk = parent.__name__.lower()
		rows = through.objects.values_list(key).annotate(m=Min(f"{parent_fk}__{date_field}"))
		return _min_by_key(rows)

	def _compute_sources(self):
		recorded, ceiling, latest = self._own_history(Sources)
		link_parts, starts = [], []
		for parent in (Articles, Trials, Patents):
			cand, start = self._m2m_candidates(parent, "sources", "sources_id")
			link_parts.append(cand)
			starts.append(start)
		link = _merge_min(*link_parts)
		discovery = _merge_min(
			*[
				self._m2m_discovery(parent, "sources", "sources_id", "discovery_date")
				for parent in (Articles, Trials, Patents)
			]
		)
		cap = _earliest(*starts)
		fallback = {}
		for key, value in discovery.items():
			fallback[key] = min(value, cap) if cap else value
		return {
			"ids": list(Sources.objects.values_list("source_id", flat=True)),
			"recorded": recorded,
			"link": link,
			"fallback": fallback,
			"ceiling": ceiling,
			"latest": latest,
		}

	def _compute_subject(self, source_created):
		recorded, ceiling, latest = self._own_history(Subject)
		link_parts, starts = [], []
		for parent in (Articles, Trials, Patents):
			cand, start = self._m2m_candidates(parent, "subjects", "subject_id")
			link_parts.append(cand)
			starts.append(start)
		# A source row naming the subject is a link too.
		src_hist = Sources.history.model.objects
		link_parts.append(self._link_candidates(src_hist, "subject_id"))
		starts.append(self._history_start(src_hist))
		link = _merge_min(*link_parts)
		discovery = _merge_min(
			*[
				self._m2m_discovery(parent, "subjects", "subject_id", "discovery_date")
				for parent in (Articles, Trials, Patents)
			]
		)
		by_subject = defaultdict(list)
		for source_id, subject_id in Sources.objects.exclude(subject__isnull=True).values_list(
			"source_id", "subject_id"
		):
			created = source_created.get(source_id)
			if created is not None:
				by_subject[subject_id].append(created)
		cap = _earliest(*starts)
		fallback = {}
		for key in set(discovery) | set(by_subject):
			value = _earliest(discovery.get(key), *by_subject.get(key, []))
			fallback[key] = min(value, cap) if cap else value
		return {
			"ids": list(Subject.objects.values_list("id", flat=True)),
			"recorded": recorded,
			"link": link,
			"fallback": fallback,
			"ceiling": ceiling,
			"latest": latest,
		}

	def _compute_category(self):
		recorded, ceiling, latest = self._own_history(TeamCategory)
		link = self._link_candidates(
			ArticleCategoryAssignment.history.model.objects,
			"teamcategory_id",
		)
		return {
			"ids": list(TeamCategory.objects.values_list("id", flat=True)),
			"recorded": recorded,
			"link": link,
			"fallback": {},
			"ceiling": ceiling,
			"latest": latest,
		}

	def _compute_lab(self):
		recorded, ceiling, latest = self._own_history(Lab)
		return {
			"ids": list(Lab.objects.values_list("id", flat=True)),
			"recorded": recorded,
			"link": {},
			"fallback": {},
			"ceiling": ceiling,
			"latest": latest,
		}

	def _compute_sponsor(self):
		link = self._link_candidates(Trials.history.model.objects, "primary_sponsor_normalized_id")
		ids = list(Sponsor.objects.values_list("id", flat=True))
		applied = self._sponsor_table_time()
		fallback = {pk: applied for pk in ids} if applied else {}
		return {
			"ids": ids,
			"recorded": {},
			"link": link,
			"fallback": fallback,
			"ceiling": {},
			"latest": {},
		}

	def _compute_team(self, created_by_model):
		children = defaultdict(list)
		for model, team_field, pk_field, name in (
			(Sources, "team_id", "source_id", "Sources"),
			(Subject, "team_id", "id", "Subject"),
			(TeamCategory, "team_id", "id", "TeamCategory"),
		):
			created = created_by_model.get(name, {})
			for pk, team_id in model.objects.values_list(pk_field, team_field):
				if team_id is not None and created.get(pk) is not None:
					children[team_id].append(created[pk])
		fallback = {team_id: min(dates) for team_id, dates in children.items()}
		return {
			"ids": list(Team.objects.values_list("id", flat=True)),
			"recorded": {},
			"link": {},
			"fallback": fallback,
			"ceiling": {},
			"latest": {},
		}

	# ---------------------------------------------------------------- resolution

	def _resolve(self, pk, data, current):
		"""Apply rules 1-5 to one row. `current` is its stored (created_at, estimated, updated_at)."""
		created_now, estimated_now, updated_now = current
		cand_recorded = data["recorded"].get(pk)
		cand_link = data["link"].get(pk)
		cand_fallback = data["fallback"].get(pk)
		ceiling = data["ceiling"].get(pk)

		has_created = created_now is not None
		if has_created and not (estimated_now and self.overwrite):
			created, rule, estimated, action = created_now, None, estimated_now, "skip_existing"
		else:
			if cand_recorded is not None:
				created, rule, estimated = cand_recorded, RULE_RECORDED, False
			else:
				created, rule, estimated = None, RULE_NONE, False
				for name, value in ((RULE_LINK, cand_link), (RULE_FALLBACK, cand_fallback)):
					if value is not None:
						created, rule, estimated = value, name, True
						break
				if estimated and ceiling is not None and created > ceiling:
					created = ceiling
			if created is None:
				action = "empty" if not has_created else "skip_existing"
				if has_created:
					created, rule, estimated = created_now, None, estimated_now
			else:
				action = "fill" if not has_created else "recompute"

		latest = data["latest"].get(pk)
		updated = updated_now
		if updated_now is None and latest is not None:
			updated = latest
		return {
			"created_at": created,
			"rule": rule,
			"estimated": estimated,
			"updated_at": updated,
			"action": action,
			"write": (
				action in ("fill", "recompute")
				or (updated_now is None and updated is not None)
			),
			"candidates": (cand_recorded, cand_link, cand_fallback, ceiling),
		}

	# --------------------------------------------------------------------- run

	def handle(self, *args, **options):
		self.overwrite = options["overwrite_estimates"]
		apply = options["apply"]
		wanted = options["model"] or MODEL_ORDER
		report_rows = []
		summary = {}

		# Every model is computed in dependency order even when only some are
		# written: Subject needs the Sources dates, Team needs all three.
		created_by_model = {}
		results = {}
		for name in MODEL_ORDER:
			model, pk_field, name_field = MODELS[name]
			if name == "Sources":
				data = self._compute_sources()
			elif name == "Subject":
				data = self._compute_subject(created_by_model["Sources"])
			elif name == "TeamCategory":
				data = self._compute_category()
			elif name == "Lab":
				data = self._compute_lab()
			elif name == "Sponsor":
				data = self._compute_sponsor()
			else:
				data = self._compute_team(created_by_model)

			stored = {
				row[0]: row[2:]
				for row in model.objects.values_list(
					pk_field, name_field, "created_at", "created_at_estimated", "updated_at"
				)
			}
			names = {
				row[0]: row[1]
				for row in model.objects.values_list(pk_field, name_field)
			}
			rows = {}
			for pk in data["ids"]:
				rows[pk] = self._resolve(pk, data, stored[pk])
			results[name] = (rows, names)
			created_by_model[name] = {
				pk: r["created_at"] for pk, r in rows.items() if r["created_at"] is not None
			}

		for name in wanted:
			rows, names = results[name]
			model, pk_field, _ = MODELS[name]
			counts = Counter()
			for pk, r in rows.items():
				if r["action"] in ("fill", "recompute"):
					counts[r["rule"]] += 1
				elif r["action"] == "empty":
					counts["empty"] += 1
				else:
					counts["skipped"] += 1
				cand = r["candidates"]
				report_rows.append(
					{
						"model": name,
						"id": pk,
						"name": names[pk],
						"action": r["action"],
						"created_at": r["created_at"].isoformat() if r["created_at"] else "",
						"rule": r["rule"] or "",
						"estimated": r["estimated"],
						"updated_at": r["updated_at"].isoformat() if r["updated_at"] else "",
						"candidate_recorded": cand[0].isoformat() if cand[0] else "",
						"candidate_link_history": cand[1].isoformat() if cand[1] else "",
						"candidate_fallback": cand[2].isoformat() if cand[2] else "",
						"ceiling": cand[3].isoformat() if cand[3] else "",
					}
				)
			summary[name] = (counts, len(rows))
			if apply:
				self._write(model, pk_field, rows)

		if options["report"]:
			with open(options["report"], "w", newline="") as handle:
				writer = csv.DictWriter(handle, fieldnames=REPORT_COLUMNS)
				writer.writeheader()
				writer.writerows(report_rows)
			self.stdout.write(f"Report written to {options['report']} ({len(report_rows)} rows).")

		self._print_summary(summary, apply)

	def _write(self, model, pk_field, rows):
		todo = [(pk, r) for pk, r in rows.items() if r["write"]]
		for start in range(0, len(todo), BATCH_SIZE):
			with transaction.atomic():
				for pk, r in todo[start : start + BATCH_SIZE]:
					values = {}
					if r["action"] in ("fill", "recompute"):
						values["created_at"] = r["created_at"]
						values["created_at_estimated"] = r["estimated"]
					if r["updated_at"] is not None:
						values["updated_at"] = r["updated_at"]
					# update() records no history row and leaves auto_now alone.
					model.objects.filter(**{pk_field: pk}).update(**values)

	def _print_summary(self, summary, apply):
		verb = "Applied" if apply else "Dry run (nothing written)"
		self.stdout.write(f"{verb}:")
		for name, (counts, total) in summary.items():
			parts = [f"{rule}={counts.get(rule, 0)}" for rule in (RULE_RECORDED, RULE_LINK, RULE_FALLBACK)]
			parts.append(f"empty={counts.get('empty', 0)}")
			parts.append(f"skipped={counts.get('skipped', 0)}")
			self.stdout.write(f"  {name} ({total} rows): " + ", ".join(parts))
