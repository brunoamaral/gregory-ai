"""One-time backfill of created_at / updated_at on configuration records.

Sources, Subject, TeamCategory, Team, Lab and Sponsor gained `created_at`,
`updated_at` and `created_at_estimated`. Rows that existed before have no
recorded creation date, so this command fills them from the evidence there is
and marks anything it had to guess with `created_at_estimated=True`.

Rules, in order; the first one that gives a date wins:

1. recorded     - the earliest "+" row in the model's own history.
2. link_history - the earliest *new* link to this row in the history of a related
   record (an article, trial or patent naming a source or subject, a category
   assignment, a trial naming a sponsor). Estimated.
3. fallback     - discovery dates of linked records (sources, subjects), the
   `Sponsor` table's migration time (sponsors), or the earliest child (teams).
   Estimated. Categories and labs have no fallback.
4. none         - created_at stays empty.

New link versus old link. simple-history writes every current link each time the
parent record is saved, so the first snapshot containing a link is not when the
link was made: an article from 2021 saved for the first time in July 2026 shows
all its 2021 links in a July 2026 snapshot. For each link table the command
measures `tracking_start` (its earliest snapshot) and, for each (parent, target)
pair, takes `first_seen`, the earliest parent row that contains the link. That
is a new link only when `first_seen` is more than 24 hours after `tracking_start`
and either that row is the parent's "+" row or the parent has an earlier row
dated at or after `tracking_start`. Every other link is old: the target existed
by `first_seen`. A target with links today in a table but no snapshot there
existed by that table's `tracking_start`.

Per target, `new_link` is its earliest new-link date over all tables, and `bound`
is the earliest of its old-link dates, those tracking starts and its own earliest
history row. Rule 2 applies only when `new_link` exists and is no later than
`bound`; otherwise the fallback is used, capped at `bound`. The bound alone is
never written as a date.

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

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import Max, Min

from gregory.models import (
	ArticleCategoryAssignment,
	Articles,
	Lab,
	Patents,
	Sources,
	Sponsor,
	Subject,
	Team,
	TeamCategory,
	Trials,
)

MODEL_ORDER = ["Sources", "Subject", "TeamCategory", "Lab", "Sponsor", "Team"]
MIN_LINK_AGE = timedelta(hours=24)
SPONSOR_MIGRATION = "0084_sponsor_historicaltrials_lead_sponsor_class_and_more"
BATCH_SIZE = 500

RULE_RECORDED = "recorded"
RULE_LINK = "link_history"
RULE_FALLBACK = "fallback"
RULE_NONE = "none"
SKIP_LINK_AFTER_BOUND = "link_after_bound"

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
	"bound",
	"link_skipped",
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


class Evidence:
	"""What the link tables say about each target of one model.

	`new_link[target]` is the earliest date a link to the target was made, as far as
	history can tell. `bound[target]` is the earliest date the target is known to
	have existed by, from old links, tracking starts and its own history.
	"""

	def __init__(self):
		self.new_link = {}
		self.bound = {}

	def add_new(self, target, date):
		if target not in self.new_link or date < self.new_link[target]:
			self.new_link[target] = date

	def add_bound(self, target, date):
		if date is not None and (target not in self.bound or date < self.bound[target]):
			self.bound[target] = date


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

	def _first_by(self, history_qs, key_field, date_field="history_date", **filters):
		"""{key: earliest history date} for one history queryset, one query."""
		rows = (
			history_qs.filter(**filters)
			.exclude(**{f"{key_field}__isnull": True})
			.order_by()
			.values_list(key_field)
			.annotate(m=Min(date_field))
		)
		return {key: value for key, value in rows}

	def _own_history(self, model):
		"""(recorded, earliest, latest) dicts from a model's own history, 3 queries."""
		history = model.history.model.objects
		pk = model._meta.pk.name
		recorded = self._first_by(history, pk, history_type="+")
		earliest = self._first_by(history, pk)
		latest = {
			key: value
			for key, value in history.order_by().values_list(pk).annotate(m=Max("history_date"))
			if key is not None
		}
		return recorded, earliest, latest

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

	# ------------------------------------------------------------ link evidence

	def _scan_links(
		self,
		evidence,
		*,
		rows,
		parent_key,
		target_key,
		date_field,
		parent_history,
		parent_pk,
		start,
		current_pairs,
	):
		"""Fold one link table into `evidence`. Four grouped queries, never one per row.

		rows: the link table's snapshots; parent_key / target_key name its columns and
		date_field the snapshot date. parent_history is the parent's own history
		queryset, keyed by parent_pk, with `history_type` and `history_date`. For a
		table that is its own parent (a trial naming a sponsor, an assignment naming
		a category) it is the same queryset as rows.
		start: the table's tracking start. current_pairs: the (parent, target) links
		that exist today, from the live table.
		"""
		if start is None:
			return
		cutoff = start + MIN_LINK_AGE
		first_seen = (
			rows.exclude(**{f"{target_key}__isnull": True})
			.exclude(**{f"{parent_key}__isnull": True})
			.order_by()
			.values_list(parent_key, target_key)
			.annotate(m=Min(date_field))
		)
		plus = self._first_by(parent_history, parent_pk, history_type="+")
		after_start = self._first_by(parent_history, parent_pk, history_date__gte=start)

		seen = set()
		for parent, target, date in first_seen:
			seen.add((parent, target))
			created_with_link = plus.get(parent) == date
			earlier = after_start.get(parent)
			earlier_row = earlier is not None and earlier < date
			if date > cutoff and (created_with_link or earlier_row):
				evidence.add_new(target, date)
			else:
				evidence.add_bound(target, date)
		# A link that exists today but was never snapshotted predates tracking: a
		# link made after tracking began always writes a snapshot. Checked per link,
		# not per target, so an old untouched link still bounds a target that also
		# gained a new one later.
		for _parent, target in current_pairs - seen:
			evidence.add_bound(target, start)

	def _scan_m2m(self, evidence, parent, field, target_attr):
		"""One parent's M2M history table (articles' sources, trials' subjects, ...)."""
		hist = apps.get_model("gregory", f"Historical{parent.__name__}_{field}")
		date_field = "history__history_date"
		start = hist.objects.aggregate(m=Min(date_field))["m"]
		through = getattr(parent, field).through
		self._scan_links(
			evidence,
			rows=hist.objects,
			parent_key=f"{parent.__name__.lower()}_id",
			target_key=target_attr,
			date_field=date_field,
			parent_history=parent.history.model.objects,
			parent_pk=parent._meta.pk.name,
			start=start,
			current_pairs=set(
				through.objects.values_list(f"{parent.__name__.lower()}_id", target_attr)
			),
		)

	def _m2m_discovery(self, parent, field, key, date_field):
		"""{target id: earliest discovery_date among the linked parent rows}."""
		through = getattr(parent, field).through
		parent_fk = parent.__name__.lower()
		rows = through.objects.order_by().values_list(key).annotate(m=Min(f"{parent_fk}__{date_field}"))
		return _min_by_key(rows)

	# ----------------------------------------------------------- per-model rules

	def _compute_sources(self):
		recorded, earliest, latest = self._own_history(Sources)
		evidence = Evidence()
		for target, date in earliest.items():
			evidence.add_bound(target, date)
		for parent in (Articles, Trials, Patents):
			self._scan_m2m(evidence, parent, "sources", "sources_id")
		fallback = _merge_min(
			*[
				self._m2m_discovery(parent, "sources", "sources_id", "discovery_date")
				for parent in (Articles, Trials, Patents)
			]
		)
		return {
			"ids": list(Sources._base_manager.values_list("source_id", flat=True)),
			"recorded": recorded,
			"link": evidence.new_link,
			"bound": evidence.bound,
			"fallback": fallback,
			"latest": latest,
		}

	def _compute_subject(self, source_created):
		recorded, earliest, latest = self._own_history(Subject)
		evidence = Evidence()
		for target, date in earliest.items():
			evidence.add_bound(target, date)
		for parent in (Articles, Trials, Patents):
			self._scan_m2m(evidence, parent, "subjects", "subject_id")
		# A source row naming the subject is a link too; the source is the parent.
		source_history = Sources.history.model.objects
		self._scan_links(
			evidence,
			rows=source_history,
			parent_key="source_id",
			target_key="subject_id",
			date_field="history_date",
			parent_history=source_history,
			parent_pk="source_id",
			start=source_history.aggregate(m=Min("history_date"))["m"],
			current_pairs=set(
				Sources._base_manager.exclude(subject__isnull=True).values_list(
					"source_id", "subject_id"
				)
			),
		)
		discovery = _merge_min(
			*[
				self._m2m_discovery(parent, "subjects", "subject_id", "discovery_date")
				for parent in (Articles, Trials, Patents)
			]
		)
		by_subject = defaultdict(list)
		for source_id, subject_id in Sources._base_manager.exclude(subject__isnull=True).values_list(
			"source_id", "subject_id"
		):
			created = source_created.get(source_id)
			if created is not None:
				by_subject[subject_id].append(created)
		fallback = {}
		for key in set(discovery) | set(by_subject):
			fallback[key] = _earliest(discovery.get(key), *by_subject.get(key, []))
		return {
			"ids": list(Subject._base_manager.values_list("id", flat=True)),
			"recorded": recorded,
			"link": evidence.new_link,
			"bound": evidence.bound,
			"fallback": fallback,
			"latest": latest,
		}

	def _compute_category(self):
		recorded, earliest, latest = self._own_history(TeamCategory)
		evidence = Evidence()
		for target, date in earliest.items():
			evidence.add_bound(target, date)
		assignment_history = ArticleCategoryAssignment.history.model.objects
		self._scan_links(
			evidence,
			rows=assignment_history,
			parent_key="id",
			target_key="teamcategory_id",
			date_field="history_date",
			parent_history=assignment_history,
			parent_pk="id",
			start=assignment_history.aggregate(m=Min("history_date"))["m"],
			current_pairs=set(
				ArticleCategoryAssignment._base_manager.values_list("id", "teamcategory_id")
			),
		)
		return {
			"ids": list(TeamCategory._base_manager.values_list("id", flat=True)),
			"recorded": recorded,
			"link": evidence.new_link,
			"bound": evidence.bound,
			"fallback": {},
			"latest": latest,
		}

	def _compute_lab(self):
		recorded, earliest, latest = self._own_history(Lab)
		return {
			"ids": list(Lab._base_manager.values_list("id", flat=True)),
			"recorded": recorded,
			"link": {},
			"bound": earliest,
			"fallback": {},
			"latest": latest,
		}

	def _compute_sponsor(self):
		applied = self._sponsor_table_time()
		trial_history = Trials.history.model.objects
		named = trial_history.exclude(primary_sponsor_normalized_id__isnull=True)
		start = applied or named.aggregate(m=Min("history_date"))["m"]
		evidence = Evidence()
		self._scan_links(
			evidence,
			rows=trial_history,
			parent_key="trial_id",
			target_key="primary_sponsor_normalized_id",
			date_field="history_date",
			parent_history=trial_history,
			parent_pk="trial_id",
			start=start,
			current_pairs=set(
				Trials._base_manager.exclude(primary_sponsor_normalized__isnull=True).values_list(
					"trial_id", "primary_sponsor_normalized_id"
				)
			),
		)
		ids = list(Sponsor._base_manager.values_list("id", flat=True))
		return {
			"ids": ids,
			"recorded": {},
			"link": evidence.new_link,
			"bound": evidence.bound,
			"fallback": {pk: applied for pk in ids} if applied else {},
			# Sponsors never predate the migration that created their table.
			"floor": applied,
			"latest": {},
		}

	def _compute_team(self, created_by_model):
		children = defaultdict(list)
		for model, pk_field, name in (
			(Sources, "source_id", "Sources"),
			(Subject, "id", "Subject"),
			(TeamCategory, "id", "TeamCategory"),
		):
			created = created_by_model.get(name, {})
			for pk, team_id in model._base_manager.values_list(pk_field, "team_id"):
				if team_id is not None and created.get(pk) is not None:
					children[team_id].append(created[pk])
		fallback = {team_id: min(dates) for team_id, dates in children.items()}
		return {
			# Team.objects hides soft-deleted teams; they need dates too.
			"ids": list(Team.all_objects.values_list("id", flat=True)),
			"recorded": {},
			"link": {},
			"bound": {},
			"fallback": fallback,
			"latest": {},
		}

	# ---------------------------------------------------------------- resolution

	def _resolve(self, pk, data, current):
		"""Apply the rules to one row. `current` is its stored (created_at, estimated, updated_at)."""
		created_now, estimated_now, updated_now = current
		cand_recorded = data["recorded"].get(pk)
		cand_link = data["link"].get(pk)
		cand_fallback = data["fallback"].get(pk)
		bound = data["bound"].get(pk)
		floor = data.get("floor")
		skipped = ""

		has_created = created_now is not None
		if has_created and not (estimated_now and self.overwrite):
			created, rule, estimated, action = created_now, None, estimated_now, "skip_existing"
		else:
			created, rule, estimated = None, RULE_NONE, False
			if cand_recorded is not None:
				created, rule = cand_recorded, RULE_RECORDED
			else:
				if cand_link is not None and (bound is None or cand_link <= bound):
					created, rule, estimated = cand_link, RULE_LINK, True
				else:
					if cand_link is not None:
						skipped = SKIP_LINK_AFTER_BOUND
					if cand_fallback is not None:
						created, rule, estimated = cand_fallback, RULE_FALLBACK, True
						if bound is not None and bound < created:
							created = bound
				if created is not None and floor is not None and created < floor:
					created = floor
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
			"link_skipped": skipped,
			"write": (
				action in ("fill", "recompute")
				or (updated_now is None and updated is not None)
			),
			"candidates": (cand_recorded, cand_link, cand_fallback, bound),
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

			# _base_manager: Team.objects hides soft-deleted teams.
			stored = {}
			names = {}
			for row in model._base_manager.values_list(
				pk_field, name_field, "created_at", "created_at_estimated", "updated_at"
			):
				names[row[0]] = row[1]
				stored[row[0]] = row[2:]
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
				if r["link_skipped"]:
					counts["link_after_bound"] += 1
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
						"bound": cand[3].isoformat() if cand[3] else "",
						"link_skipped": r["link_skipped"],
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
					model._base_manager.filter(**{pk_field: pk}).update(**values)

	def _print_summary(self, summary, apply):
		verb = "Applied" if apply else "Dry run (nothing written)"
		self.stdout.write(f"{verb}:")
		for name, (counts, total) in summary.items():
			parts = [f"{rule}={counts.get(rule, 0)}" for rule in (RULE_RECORDED, RULE_LINK, RULE_FALLBACK)]
			parts.append(f"empty={counts.get('empty', 0)}")
			parts.append(f"skipped={counts.get('skipped', 0)}")
			if counts.get("link_after_bound"):
				parts.append(f"link_after_bound={counts['link_after_bound']}")
			self.stdout.write(f"  {name} ({total} rows): " + ", ".join(parts))
