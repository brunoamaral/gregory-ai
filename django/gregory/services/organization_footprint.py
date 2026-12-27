"""What belongs to an organisation, and what deleting it would do to each row.

Deleting an organisation cascades. Moving its teams elsewhere first saves what
hangs off the teams, but not what points at the organisation itself (API keys,
credentials, members, announcements...). This module counts both, so an
operator can see that nothing is left before deleting.

The relations are read from the model metadata and followed the way Django's
deletion collector follows them, so a model added later is counted without
touching this file. ``gregory/tests/test_organization_footprint.py`` compares
the result with the collector itself.

Rows are read through ``_base_manager``, as the collector does. It matters for
teams: ``Team.objects`` hides the inactive ones, but a delete removes them and
everything in them.
"""

from dataclasses import dataclass, field
from graphlib import TopologicalSorter

from django.apps import apps
from django.db.models import CASCADE, DO_NOTHING, PROTECT, RESTRICT, Count, Q
from django.db.models.deletion import get_candidate_relations_to_delete
from organizations.models import Organization

DELETED = "deleted"
UNLINKED = "unlinked"
BLOCKS = "blocks"
KEPT = "kept"

# Every organisation gets one of these when it is created
# (gregory.signals), so it says nothing about whether the organisation is
# still in use. It is listed in the breakdown but never counted as a leftover.
CREATED_WITH_THE_ORGANIZATION = {"gregory.OrganizationApiSettings"}

# Up to this many parent rows are passed to the next query as literal ids,
# which lets Postgres use the foreign key's index. Above it, a subquery.
MAX_LITERAL_IDS = 1000


def _team_model():
	from gregory.models import Team

	return Team


def effect_of(field):
	"""What deleting the row ``field`` points at does to the row holding it."""
	on_delete = field.remote_field.on_delete
	if on_delete is CASCADE:
		return DELETED
	if on_delete in (PROTECT, RESTRICT):
		return BLOCKS
	if on_delete is DO_NOTHING:
		# With a database constraint, Postgres refuses the delete. Without one
		# (simple-history's tables) the row stays, still holding the old id.
		return BLOCKS if field.db_constraint else KEPT
	# SET_NULL, SET_DEFAULT, SET() and subscriptions.models.forget_source.
	return UNLINKED


def incoming_fields(model):
	"""Foreign keys and one-to-ones pointing at ``model``, hidden ones included."""
	return [relation.field for relation in get_candidate_relations_to_delete(model._meta)]


# --------------------------------------------------------------------------- #
# The list page: one level deep, for many organisations at once
# --------------------------------------------------------------------------- #


@dataclass
class DirectCounts:
	"""Rows pointing straight at one organisation, and its email lists."""

	# {model: count}, only for models with rows. The settings row created with
	# every organisation and history rows are left out.
	by_model: dict = field(default_factory=dict)
	inactive_teams: int = 0
	# Reached through the teams, so already implied by them.
	lists: int = 0
	blocked: bool = False

	def of(self, label):
		"""The count for a model given as ``app_label.ModelName``."""
		return self.by_model.get(apps.get_model(label), 0)

	@property
	def is_empty(self):
		return not self.by_model


def direct_counts(organization_ids):
	"""``{organization_id: DirectCounts}``, with one grouped query per relation.

	One level is enough to tell an empty organisation: anything deeper is
	reached through a row counted here. The number of queries depends on how
	many models point at Organization, not on how many organisations are asked
	for, and no large content table is read.
	"""
	Team = _team_model()
	counts = {pk: DirectCounts() for pk in organization_ids}
	if not counts:
		return counts
	for relation in incoming_fields(Organization):
		model = relation.model
		effect = effect_of(relation)
		if effect == KEPT or model._meta.label in CREATED_WITH_THE_ORGANIZATION:
			continue
		aggregates = {"total": Count("pk")}
		if model is Team:
			aggregates["inactive"] = Count("pk", filter=Q(is_active=False))
		rows = (
			model._base_manager.filter(**{f"{relation.name}__in": list(counts)})
			.order_by()
			.values_list(relation.attname)
			.annotate(**aggregates)
		)
		for organization_id, total, *inactive in rows:
			entry = counts[organization_id]
			entry.by_model[model] = entry.by_model.get(model, 0) + total
			entry.blocked = entry.blocked or effect == BLOCKS
			if model is Team:
				entry.inactive_teams = inactive[0]
	lists = (
		apps.get_model("subscriptions.Lists")
		._base_manager.filter(team__organization__in=list(counts))
		.order_by()
		.values_list("team__organization")
		.annotate(total=Count("pk"))
	)
	for organization_id, total in lists:
		counts[organization_id].lists = total
	return counts


# --------------------------------------------------------------------------- #
# The organisation's own page: everything a delete would touch
# --------------------------------------------------------------------------- #


@dataclass
class FootprintRow:
	model: type
	effect: str
	count: int
	# The foreign key that makes the row unlinked or blocking. None for deleted
	# rows, which can be reached through several.
	field: object = None
	# Changelist filter selecting these rows, or None when there is no simple one.
	lookup: dict | None = None
	inactive: int = 0

	@property
	def counts_as_leftover(self):
		return (
			self.effect != KEPT
			and self.model._meta.label not in CREATED_WITH_THE_ORGANIZATION
		)


@dataclass
class Footprint:
	# What points at the organisation itself, and what hangs off that. None of
	# it follows a team that moves.
	own: list
	# What is reached through the organisation's teams. It moves with them.
	through_teams: list
	# Models pointing at the organisation with no rows for it.
	empty_models: list

	@property
	def leftovers(self):
		return [row for row in self.own if row.counts_as_leftover]

	@property
	def blocking(self):
		return [row for row in self.own + self.through_teams if row.effect == BLOCKS]

	@property
	def is_empty(self):
		return not self.leftovers and not self.through_teams


def cascade_order(root_fields):
	"""Models deleted by following ``root_fields``, parents before children.

	Returns ``(order, fields_by_model)``. Raises ``graphlib.CycleError`` if the
	cascades ever form a loop (a test guards against adding one).
	"""
	fields_by_model = {}
	pending = [field for field in root_fields if effect_of(field) == DELETED]
	sorter = TopologicalSorter()
	expanded = set()
	while pending:
		field = pending.pop()
		model = field.model
		fields_by_model.setdefault(model, []).append(field)
		sorter.add(model, field.related_model)
		if model not in expanded:
			expanded.add(model)
			pending += [f for f in incoming_fields(model) if effect_of(f) == DELETED]
	order = [model for model in sorter.static_order() if model in fields_by_model]
	return order, fields_by_model


class _Walk:
	"""The rows deleted when ``root_fields`` of one organisation cascade."""

	def __init__(self, organization_id, root_fields):
		self.organization_id = organization_id
		self.root_fields = root_fields
		self.order, self.fields_by_model = cascade_order(root_fields)
		self.deleted = {}
		self.literal_ids = {}
		for model in self.order:
			condition = Q()
			for field in self.fields_by_model[model]:
				condition |= self.points_at_deleted(field)
			self.deleted[model] = model._base_manager.filter(condition).order_by()
			if any(effect_of(f) != KEPT for f in incoming_fields(model)):
				ids = list(
					self.deleted[model].values_list("pk", flat=True)[: MAX_LITERAL_IDS + 1]
				)
				if len(ids) <= MAX_LITERAL_IDS:
					self.literal_ids[model] = ids
					self.deleted[model] = model._base_manager.filter(pk__in=ids).order_by()

	def points_at_deleted(self, field):
		if field.related_model is Organization:
			return Q(**{field.name: self.organization_id})
		parents = self.deleted[field.related_model]
		if field.target_field.primary_key and field.related_model in self.literal_ids:
			parents = self.literal_ids[field.related_model]
		else:
			parents = parents.values(field.target_field.attname)
		return Q(**{f"{field.name}__in": parents})

	def other_fields(self):
		"""Foreign keys to a deleted row that do something else than cascade.

		History rows are kept whatever happens. They are only reported where
		they name the organisation itself, not at every level below it.
		"""
		for field in self.root_fields:
			if effect_of(field) != DELETED:
				yield field
		for model in self.order:
			for field in incoming_fields(model):
				if effect_of(field) not in (DELETED, KEPT):
					yield field

	def lookup(self, field):
		if field.related_model is Organization:
			return {f"{field.name}__id__exact": self.organization_id}
		ids = self.literal_ids.get(field.related_model)
		# Longer lists would not fit comfortably in a URL.
		if ids and len(ids) <= 50 and field.target_field.primary_key:
			target = field.target_field.name
			return {f"{field.name}__{target}__in": ",".join(str(pk) for pk in ids)}
		return None

	def rows(self, reported_elsewhere, deleted_elsewhere):
		"""Non-empty FootprintRows, each row of the database in one of them.

		Both arguments map a model to a queryset: the deleted rows the other walk
		reports, and all the rows it deletes.
		"""
		rows = []
		Team = _team_model()
		for model in self.order:
			queryset = self.deleted[model]
			if model in reported_elsewhere:
				queryset = queryset.exclude(
					pk__in=reported_elsewhere[model].values("pk")
				)
			count = queryset.count()
			if count:
				fields = self.fields_by_model[model]
				row = FootprintRow(model, DELETED, count)
				if len(fields) == 1 and model not in reported_elsewhere:
					row.lookup = self.lookup(fields[0])
				if model is Team:
					row.inactive = queryset.filter(is_active=False).count()
				rows.append(row)
		for field in self.other_fields():
			effect = effect_of(field)
			queryset = field.model._base_manager.filter(
				self.points_at_deleted(field)
			).order_by()
			lookup = self.lookup(field)
			# A row that is deleted anyway is not also "unlinked", and RESTRICT
			# gives way when the row goes in the same delete. PROTECT does not.
			if field.remote_field.on_delete is not PROTECT:
				for deleted in (self.deleted, deleted_elsewhere):
					if field.model in deleted:
						queryset = queryset.exclude(
							pk__in=deleted[field.model].values("pk")
						)
						lookup = None
			count = queryset.count()
			if count:
				rows.append(FootprintRow(field.model, effect, count, field, lookup))
		return rows


def organization_footprint(organization):
	"""Every row that deleting ``organization`` would touch, as a Footprint."""
	Team = _team_model()
	fields = incoming_fields(Organization)
	own_walk = _Walk(organization.pk, [f for f in fields if f.model is not Team])
	team_walk = _Walk(organization.pk, [f for f in fields if f.model is Team])
	own = own_walk.rows(reported_elsewhere={}, deleted_elsewhere=team_walk.deleted)
	seen = {row.model for row in own}
	return Footprint(
		own=own,
		through_teams=team_walk.rows(
			reported_elsewhere=own_walk.deleted, deleted_elsewhere=own_walk.deleted
		),
		empty_models=[
			f.model
			for f in fields
			if f.model is not Team and f.model not in seen and effect_of(f) != KEPT
		],
	)
