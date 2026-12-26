"""
Import a second Gregory instance's database into this one.

The other instance's tables sit in their own schema of this database, already
migrated to this code's version (see docs/merging-two-instances.md for how
they get there). Everything is read from that schema and written to ``public``
in one transaction, with set-based SQL: no model code runs, so no signal fires,
no history row is written and nothing is emailed.

The rules this is built on:

- **Every table needs a rule.** A source table that holds rows and has none
  stops the import, and so does a foreign key that points at a row which was
  not imported. A table added to Gregory later is an error here, never a
  silent loss.
- **Existing rows are never updated or deleted.** Where both instances hold
  the same record, this one's row stays as it is and the imported links point
  at it.
- **Every id that was imported is recorded** in ``import_log.id_map``.
"""

import re
from dataclasses import dataclass, field
from graphlib import TopologicalSorter

from django.apps import apps
from django.db import connection
from django.db.migrations.loader import MigrationLoader

COPY = "copy"
MATCH = "match"
LINK = "link"
MAP_ONLY = "map_only"
SKIP = "skip"

LOG_SCHEMA = "import_log"
ID_MAP = f"{LOG_SCHEMA}.id_map"


class ImportProblem(Exception):
	"""The import cannot go on. The message is safe to show: counts and table
	names, never a person's details."""


@dataclass(frozen=True)
class Key:
	"""One way to recognise a source row in the target.

	``expr`` is SQL with ``{r}`` for the row, and must be NULL when the row has
	no such key. ``veto`` is SQL over ``st`` (source) and ``t`` (target) that
	rejects a match the key alone would make. A ``weak`` key only serves rows no
	other key has matched, and its matches are listed for a person to check.
	"""

	expr: str
	veto: str = "false"
	weak: bool = False


@dataclass(frozen=True)
class Rule:
	"""What to do with one table.

	COPY      every row is new; a clash with an existing row stops the import.
	MATCH     a row found through ``keys`` is reused, any other is copied.
	LINK      as MATCH, on the table's own unique columns after remapping.
	MAP_ONLY  rows are looked up, never copied (permissions, content types).
	SKIP      left behind; ``why`` is printed in the report.
	"""

	action: str
	keys: tuple = ()
	# A row whose keys find two different existing rows stops the import.
	strict: bool = False
	# Keep a source id when it is free here. Links already sent by email carry it.
	keep_ids: bool = False
	# SQL over ``s``: only these source rows are imported.
	where: str = "true"
	# Column -> SQL over ``s``, for values that are not copied as they are.
	columns: dict = field(default_factory=dict)
	# Foreign keys whose row is dropped, not refused, when its target is absent.
	drop_unmapped: tuple = ()
	# A foreign key to a record that may have been matched. If that record already
	# has rows in this table here, they stand, and the imported ones are left out.
	defer_to: str = ""
	# Tables to import first although no foreign key says so.
	after: tuple = ()
	# LINK only. The columns that make two rows the same, for a table whose
	# unique indexes are partial and so are not constraints in the catalogue.
	link_on: tuple = ()
	# SKIP only. SQL over ``s``: rows that must not be left behind.
	unless: str = "false"
	why: str = ""


def _copy(**kw):
	return Rule(COPY, **kw)


def _match(*keys, **kw):
	return Rule(MATCH, keys=tuple(k if isinstance(k, Key) else Key(k) for k in keys), **kw)


def _link(**kw):
	return Rule(LINK, **kw)


def _skip(why, **kw):
	return Rule(SKIP, why=why, **kw)


def _mapped(table, column):
	return f"(SELECT m.new_id FROM {ID_MAP} m WHERE m.table_name = '{table}' AND m.old_id = {column})"


def _registry_key(name):
	return f"nullif(upper({{r}}.identifiers ->> '{name}'), '')"


def _link_in_use(table, article, author):
	"""SQL: source author ``s`` is on an article whose authors will be imported."""
	return f"""EXISTS (SELECT 1 FROM {{src}}.{table} x WHERE x.{author} = s.author_id AND NOT EXISTS (
		SELECT 1 FROM {ID_MAP} m JOIN public.{table} t ON t.{article} = m.new_id
		WHERE m.table_name = 'articles' AND m.outcome = 'matched' AND m.old_id = x.{article}))"""


_ORCID = "nullif(upper(right(trim({r}.\"ORCID\"), 19)), '')"

# Someone who had opted out of everything on the other instance, and is an
# active subscriber here, must not start receiving its lists again: their
# account stays active, so the opt-out moves onto each imported subscription.
_SUBSCRIPTION_ACTIVE = f"""(s.is_active AND NOT EXISTS (
	SELECT 1 FROM {{src}}.subscribers x
	JOIN {ID_MAP} m ON m.table_name = 'subscribers' AND m.old_id = x.subscriber_id
	WHERE x.subscriber_id = s.subscriber_id AND NOT x.active AND m.outcome = 'matched'
))"""

# Nor may lifting a suppression from there undo an opt-out made here.
_SWITCHED_OFF = f"""(s.switched_off_subscriber AND NOT EXISTS (
	SELECT 1 FROM {ID_MAP} m JOIN public.subscribers t ON t.subscriber_id = m.new_id
	WHERE m.table_name = 'subscribers' AND m.old_id = s.subscriber_id
	AND m.outcome = 'matched' AND NOT t.active
))"""

_REMAPPED_SUBSCRIPTION_IDS = f"""(CASE
	WHEN jsonb_typeof(s.deactivated_list_subscription_ids) = 'array' THEN (
		SELECT coalesce(jsonb_agg(m.new_id ORDER BY m.new_id), '[]'::jsonb)
		FROM jsonb_array_elements_text(s.deactivated_list_subscription_ids) e(id)
		JOIN {ID_MAP} m
			ON m.table_name = 'subscriptions_listsubscription' AND m.old_id = e.id::bigint
	) ELSE s.deactivated_list_subscription_ids END)"""

_REBUILT = "rebuilt here afterwards"
_SAME = "the same regulator data is already here"
_LOG = "kept in the archived dump"
_LOCAL = "belongs to the running instance"

RULES = {
	# Looked up by name, never copied.
	"django_content_type": Rule(MAP_ONLY, keys=(Key("{r}.app_label || '.' || {r}.model"),)),
	"auth_permission": Rule(
		MAP_ONLY,
		keys=(Key("{r}.content_type_id || '.' || {r}.codename"),),
		# Django keeps the content types of models that were since removed.
		drop_unmapped=("content_type_id",),
	),
	# People and organisations.
	# A superuser there was never trusted with this instance's subscribers.
	"auth_user": _copy(columns={"is_superuser": "false"}),
	"auth_user_user_permissions": _link(drop_unmapped=("permission_id",)),
	"organizations_organization": _copy(),
	"organizations_organizationuser": _link(),
	"organizations_organizationowner": _copy(),
	"gregory_organizationapisettings": _copy(),
	"gregory_organizationcredentials": _copy(),
	"gregory_team": _copy(),
	"gregory_team_members": _link(),
	"api_apiaccessscheme": _copy(),
	# Site.
	"django_site": _copy(),
	"gregory_organizationsite": _copy(),
	"sitesettings_customsetting": _copy(),
	"sitesettings_customsetting_scope_subjects": _link(),
	"sitesettings_customsetting_sitemap_subjects": _link(),
	"sitesettings_sitemcpprompt": _copy(),
	"sitesettings_sitemcpdocument": _copy(),
	# What is tracked.
	"subjects": _copy(),
	"sources": _copy(),
	"sources_excluded_publication_types": _link(),
	"team_categories": _copy(),
	"team_categories_subjects": _link(),
	# Shared vocabulary.
	"institutions": _match("nullif({r}.openalex_id, '')"),
	"mesh_terms": _match("nullif({r}.ui, '')"),
	"publication_types": _match("nullif({r}.ui, '')"),
	"gregory_sponsor": _match("nullif({r}.oms_id, '')", "{r}.name", "{r}.slug"),
	"gregory_sponsoralias": _match("{r}.key"),
	# Research records.
	"authors": _match(
		_ORCID,
		# Two people OpenAlex has folded into one still have their own ORCIDs.
		Key(
			"nullif({r}.openalex_id, '')",
			veto=f"coalesce({_ORCID.format(r='st')} <> {_ORCID.format(r='t')}, false)",
		),
		where="("
		+ _link_in_use("articles_authors", "articles_id", "authors_id")
		+ " OR "
		+ _link_in_use("article_authorships", "article_id", "author_id")
		+ ")",
		after=("articles",),
	),
	"articles": _match(
		"nullif(lower({r}.doi), '')",
		"nullif({r}.pmid::text, '')",
		# "Editorial" is a title many different papers share.
		Key(
			"{r}.title",
			veto="coalesce(lower(st.doi) <> lower(t.doi), false) OR coalesce(st.pmid <> t.pmid, false)",
			weak=True,
		),
		strict=True,
	),
	"articles_authors": _link(defer_to="articles_id"),
	"articles_sources": _link(),
	"articles_subjects": _link(),
	"articles_teams": _link(),
	"articles_team_categories": _link(),
	"articles_publication_types": _link(),
	"article_authorships": _link(defer_to="article_id"),
	"article_authorships_institutions": _link(drop_unmapped=("articleauthorship_id",)),
	"article_mesh_headings": _link(),
	"trials": _match(
		*(_registry_key(name) for name in ("nct", "euctr", "eudract", "ctis")),
		strict=True,
		keep_ids=True,
	),
	"trials_sources": _link(),
	"trials_subjects": _link(),
	"trials_teams": _link(),
	"trials_team_categories": _link(),
	"gregory_trialcountry": _link(defer_to="trial_id"),
	"article_trial_references": _link(),
	# Email.
	"subscribers": _match("nullif(lower(trim({r}.email)), '')"),
	"subscriptions_lists": _copy(keep_ids=True),
	"subscriptions_lists_subjects": _link(),
	"subscriptions_lists_latest_research_categories": _link(),
	"subscriptions_listsubscription": _link(columns={"is_active": _SUBSCRIPTION_ACTIVE}),
	# Without these, subscribers are sent everything a second time.
	"subscriptions_sentarticlenotification": _link(),
	"subscriptions_senttrialnotification": _link(),
	"subscriptions_subscribersiteprofile": _link(),
	"subscriptions_suppressionevent": _link(
		columns={
			"deactivated_list_subscription_ids": _REMAPPED_SUBSCRIPTION_IDS,
			"switched_off_subscriber": _SWITCHED_OFF,
		},
		after=("subscriptions_listsubscription",),
		link_on=(
			"record_type",
			"email",
			"changed_at",
			"source_site_id",
			"source_organization_id",
			"source_removed",
		),
	),
	# Left behind.
	"labs": _skip(_REBUILT, unless="s.is_manual OR coalesce(s.notes, '') <> ''"),
	"lab_memberships": _skip(_REBUILT, unless="s.source = 'manual'"),
	"lab_subjects": _skip(_REBUILT, unless="s.is_manual OR s.is_hidden"),
	"lab_categories": _skip(_REBUILT, unless="s.is_manual OR s.is_hidden"),
	"medicines": _skip(_SAME),
	"medicine_events": _skip(_SAME),
	"ema_sync_state": _skip(_LOCAL),
	"fda_sync_state": _skip(_LOCAL),
	"gregory_cache": _skip(_LOCAL),
	"django_session": _skip(_LOCAL),
	"django_migrations": _skip(_LOCAL),
	"django_admin_log": _skip(_LOG),
	"subscriptions_failednotification": _skip(_LOG),
	"subscriptions_emailmessage": _skip(_LOG),
	"subscriptions_emailevent": _skip(_LOG),
	"apollo_credentials": _skip("encrypted with the other instance's key; enter it again if used"),
}

_HISTORY = re.compile(r"^(gregory|subscriptions|sitesettings)_historical")


def rule_for(table):
	if table in RULES:
		return RULES[table]
	if _HISTORY.match(table):
		return _skip(_LOG)
	return None


@dataclass
class TableResult:
	table: str
	source: int = 0
	copied: int = 0
	matched: int = 0
	merged: int = 0
	left_out: int = 0
	renumbered: int = 0


@dataclass
class Report:
	tables: list = field(default_factory=list)
	skipped: list = field(default_factory=list)
	notes: list = field(default_factory=list)
	sites: list = field(default_factory=list)
	# nginx lines that keep unsubscribe links in emails already sent working.
	rewrites: list = field(default_factory=list)


def required_migrations():
	"""Every migration this code has. A function so tests, which run without
	migrations, can replace it."""
	return set(MigrationLoader(None).disk_migrations)


def _encrypted_columns():
	"""``{(table, column)}`` for values only the other instance's key can read."""
	from gregory.models import EncryptedTextField

	return {
		(model._meta.db_table, f.column)
		for model in apps.get_models(include_auto_created=True)
		for f in model._meta.local_fields
		if isinstance(f, EncryptedTextField)
	}


class InstanceImport:
	"""One run. The caller owns the transaction and decides whether to commit."""

	def __init__(self, schema):
		if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema) or schema in ("public", LOG_SCHEMA):
			raise ImportProblem(f"'{schema}' is not a usable source schema name.")
		self.src = schema
		self.report = Report()

	# --- SQL helpers ---

	def _rows(self, sql, params=None):
		self.cursor.execute(sql, params)
		return self.cursor.fetchall()

	def _one(self, sql, params=None):
		return self._rows(sql, params)[0][0]

	def _run(self, sql, params=None):
		self.cursor.execute(sql, params)
		return self.cursor.rowcount

	@staticmethod
	def _q(name):
		return connection.ops.quote_name(name)

	# --- the run ---

	def run(self):
		with connection.cursor() as self.cursor:
			self._load_catalogue()
			self._check_ready()
			order = self._order()
			self._prepare_log()
			for table in order:
				self._import_table(table)
			# Django's foreign keys are checked at commit. A dry run never gets
			# there, so check them now.
			self._run("SET CONSTRAINTS ALL IMMEDIATE")
			self._check_sites()
		return self.report

	def lock_targets(self):
		"""Keep every other writer out until the transaction ends: ids are
		assigned by hand here, not by the sequences."""
		with connection.cursor() as self.cursor:
			self._run("SET LOCAL lock_timeout = '15s'")
			existing = {
				r[0]
				for r in self._rows(
					"SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
				)
			}
			names = [t for t, r in RULES.items() if r.action not in (SKIP, MAP_ONLY) and t in existing]
			self._run(
				"LOCK TABLE "
				+ ", ".join(f"public.{self._q(t)}" for t in sorted(names))
				+ " IN SHARE ROW EXCLUSIVE MODE"
			)

	def advance_sequences(self):
		"""Move each sequence past the ids just imported. Not transactional in
		Postgres, so only for a run that is about to commit."""
		with connection.cursor() as self.cursor:
			for result in self.report.tables:
				if result.copied:
					pk = self._q(self.pk[result.table])
					self._run(
						f"SELECT setval(%s::regclass, greatest("
						f"(SELECT max({pk}) FROM public.{self._q(result.table)}),"
						f"(SELECT last_value FROM {self.sequence[result.table]})))",
						[self.sequence[result.table]],
					)

	# --- reading the two schemas ---

	def _load_catalogue(self):
		def columns(schema):
			out = {}
			for table, column, kind, generated, nullable in self._rows(
				"""SELECT c.table_name, c.column_name, c.udt_name, c.is_generated = 'ALWAYS',
					c.is_nullable = 'YES'
				FROM information_schema.columns c
				JOIN information_schema.tables t USING (table_schema, table_name)
				WHERE c.table_schema = %s AND t.table_type = 'BASE TABLE'
				ORDER BY c.table_name, c.ordinal_position""",
				[schema],
			):
				out.setdefault(table, {})[column] = (kind, generated, nullable)
			return out

		self.source_columns = columns(self.src)
		self.target_columns = columns("public")
		if not self.source_columns:
			raise ImportProblem(f"Schema '{self.src}' does not exist or is empty.")

		constraints = self._rows(
			"""SELECT k.relname, c.contype, r.relname,
				(SELECT array_agg(a.attname::text ORDER BY o.n)
				 FROM unnest(c.conkey) WITH ORDINALITY o(num, n)
				 JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = o.num)
			FROM pg_constraint c
			JOIN pg_class k ON k.oid = c.conrelid
			LEFT JOIN pg_class r ON r.oid = c.confrelid
			WHERE c.connamespace = 'public'::regnamespace AND c.contype IN ('p', 'u', 'f')"""
		)
		self.pk, self.unique, self.fks = {}, {}, {}
		for table, kind, referenced, cols in constraints:
			if kind == "p" and len(cols) == 1:
				self.pk[table] = cols[0]
			elif kind == "u":
				self.unique.setdefault(table, []).append(tuple(cols))
			elif kind == "f":
				self.fks.setdefault(table, {})[cols[0]] = referenced

		self.sequence = {}
		for table, column in self.pk.items():
			# The default first: a renamed table can own a sequence it no longer uses.
			name = self._one(
				"""SELECT substring(column_default FROM %s) FROM information_schema.columns
				WHERE table_schema = 'public' AND table_name = %s AND column_name = %s""",
				[r"nextval\('([^']+)'", table, column],
			) or self._one(
				"SELECT pg_get_serial_sequence(format('public.%%I', %s::text), %s)", [table, column]
			)
			if name:
				self.sequence[table] = name

	def _count(self, table, where="true"):
		return self._one(
			f"SELECT count(*) FROM {self.src}.{self._q(table)} s WHERE {where}"
		)

	def _check_ready(self):
		"""Every reason to stop that can be seen before writing anything."""
		problems = []

		if self._one("SELECT to_regclass(%s) IS NOT NULL", [ID_MAP]) and self._one(
			f"SELECT count(*) FROM {ID_MAP}"
		):
			raise ImportProblem(
				f"{ID_MAP} holds an earlier import. Rename that table before importing another instance."
			)
		if "django_migrations" not in self.source_columns:
			raise ImportProblem(f"Schema '{self.src}' is not a Gregory database.")
		applied = set(self._rows(f"SELECT app, name FROM {self.src}.django_migrations"))
		missing = sorted(required_migrations() - applied)
		if missing:
			names = ", ".join(f"{a}.{n}" for a, n in missing[:5])
			problems.append(
				f"The source is {len(missing)} migration(s) behind ({names}). Migrate it first."
			)

		self.active = []
		for table in sorted(self.source_columns):
			rows = self._count(table)
			if not rows:
				continue
			rule = rule_for(table)
			if rule is None:
				problems.append(f"{table}: {rows} row(s) and no rule for them.")
			elif rule.action == SKIP:
				kept = self._count(table, rule.unless)
				if kept:
					problems.append(f"{table}: {kept} row(s) that must not be left behind.")
				self.report.skipped.append((table, rows, rule.why))
			else:
				self.active.append(table)
				problems.extend(self._column_problems(table))

		for table, what, sql in (
			("auth_user", "username", "lower(s.username) = lower(t.username)"),
			("auth_user", "user email", "s.email <> '' AND lower(s.email) = lower(t.email)"),
		):
			if table in self.source_columns:
				clash = self._one(
					f"SELECT count(*) FROM {self.src}.{table} s WHERE EXISTS "
					f"(SELECT 1 FROM public.{table} t WHERE {sql})"
				)
				# Never merged: whoever holds the account here would gain the other one's access.
				if clash:
					problems.append(f"{clash} {what}(s) already exist here.")
		if "django_site" in self.source_columns:
			for (domain,) in self._rows(
				f"SELECT s.domain FROM {self.src}.django_site s"
				" JOIN public.django_site t ON lower(s.domain) = lower(t.domain)"
			):
				problems.append(f"Both have a site called {domain}.")

		if problems:
			raise ImportProblem("Nothing was imported:\n  - " + "\n  - ".join(problems))

	def _column_problems(self, table):
		ours, theirs = self.target_columns.get(table), self.source_columns[table]
		if ours is None:
			return [f"{table}: does not exist here."]

		def kind(columns, name):
			# An old instance can have int4 ids where a newer one has int8. Postgres
			# converts between them, and refuses a number that does not fit.
			found = columns.get(name, (None,))[0]
			return "integer" if found in ("int2", "int4", "int8") else found

		differing = sorted(c for c in set(ours) | set(theirs) if kind(ours, c) != kind(theirs, c))
		if differing:
			return [f"{table}: columns differ ({', '.join(differing)})."]
		if table not in self.pk:
			return [f"{table}: no single-column primary key."]
		if rule_for(table).action != MAP_ONLY and table not in self.sequence:
			return [f"{table}: no id sequence found."]
		return []

	def _order(self):
		active = set(self.active)
		graph = {
			table: (set(self.fks.get(table, {}).values()) | set(rule_for(table).after)) & active - {table}
			for table in self.active
		}
		return list(TopologicalSorter(graph).static_order())

	def _prepare_log(self):
		self._run(f"CREATE SCHEMA IF NOT EXISTS {LOG_SCHEMA}")
		self._run(
			f"""CREATE TABLE IF NOT EXISTS {ID_MAP} (
				table_name text NOT NULL, old_id bigint NOT NULL, new_id bigint NOT NULL,
				outcome text NOT NULL, imported_at timestamptz NOT NULL DEFAULT now(),
				PRIMARY KEY (table_name, old_id))"""
		)

	# --- one table ---

	def _import_table(self, table):
		rule = rule_for(table)
		result = TableResult(table, source=self._count(table))
		self._stage(table, rule)
		if rule.defer_to:
			self._defer(table, rule.defer_to)
		dropped = self._check_links(table, rule)
		staged = self._one("SELECT count(*) FROM stage")
		result.left_out = result.source - staged
		if dropped:
			self.report.notes.append(
				f"{table}: {dropped} row(s) dropped, they belong to something that was not imported."
			)

		if rule.action in (MATCH, MAP_ONLY):
			self._match(table, rule)
		elif rule.action == LINK:
			self._match_links(table, rule)

		if rule.action == MAP_ONLY:
			result.left_out += self._run("DELETE FROM stage WHERE __new IS NULL")
		else:
			self._assign_ids(table, rule)
			result.copied = self._insert(table)

		self._run(
			f"INSERT INTO {ID_MAP} (table_name, old_id, new_id, outcome)"
			" SELECT %s, __old, __new, __outcome FROM stage",
			[table],
		)
		self._run(f"ANALYZE {ID_MAP}")
		counts = dict(self._rows("SELECT __outcome, count(*) FROM stage GROUP BY 1"))
		result.matched, result.merged = counts.get("matched", 0), counts.get("merged", 0)
		result.renumbered = self._one("SELECT count(*) FROM stage WHERE __old <> __new")
		self._note(table)
		self._run("DROP TABLE stage")
		self.report.tables.append(result)

	def _note(self, table):
		"""What a person has to know or do about the rows just imported."""
		note = self.report.notes.append
		if table == "auth_user":
			superusers = self._count(table, "s.is_superuser")
			if superusers:
				note(
					f"auth_user: {superusers} superuser(s) there imported without that right."
					" Grant it in the admin if they should have it here."
				)
		elif table == "subscribers":
			matched = "FROM stage st JOIN public.subscribers t ON t.subscriber_id = st.__new WHERE st.__outcome = 'matched'"
			off = self._one(f"SELECT count(*) {matched} AND st.active AND NOT t.active")
			if off:
				note(
					f"subscribers: {off} person(s) active there have opted out of everything here. They stay opted out."
				)
			tokens = self._one(
				f"SELECT count(*) {matched} AND st.unsubscribe_token <> t.unsubscribe_token"
			)
			if tokens:
				note(
					f"subscribers: {tokens} person(s) here already have another unsubscribe token."
					" The links in emails they were sent before need a redirect, see the guide."
				)
		elif table in ("subscriptions_lists", "django_site"):
			part = "list" if table == "subscriptions_lists" else "site"
			for old, new in self._rows(
				"SELECT __old, __new FROM stage WHERE __old <> __new ORDER BY __old"
			):
				self.report.rewrites.append(
					f"rewrite ^(/subscriptions/unsubscribe/[^/]+)/{part}/{old}/$ $1/{part}/{new}/ last;"
				)

	def _defer(self, table, column):
		referenced, quoted = self.fks[table][column], self._q(column)
		kept = self._run(
			f"DELETE FROM stage st USING {ID_MAP} m WHERE m.table_name = %s AND m.outcome = 'matched'"
			f" AND m.new_id = st.{quoted}"
			f" AND EXISTS (SELECT 1 FROM public.{self._q(table)} t WHERE t.{quoted} = st.{quoted})",
			[referenced],
		)
		if kept:
			self.report.notes.append(
				f"{table}: {kept} row(s) left out, that record already has its own here."
			)

	def _data_columns(self, table):
		"""Columns to write: not the id, and not what Postgres computes itself."""
		return [
			c
			for c, (_, generated, _null) in self.target_columns[table].items()
			if not generated and c != self.pk[table]
		]

	def _stage(self, table, rule):
		"""The source rows, with foreign keys already pointing at this instance."""
		encrypted = {c for t, c in _encrypted_columns() if t == table}
		fks = self.fks.get(table, {})
		selected = []
		for column in self._data_columns(table):
			quoted = self._q(column)
			if column in encrypted:
				nullable = self.target_columns[table][column][2]
				expr = "NULL::text" if nullable else "''::text"
				held = self._count(table, f"coalesce(s.{quoted}, '') <> ''")
				if held:
					self.report.notes.append(
						f"{table}.{column}: {held} encrypted value(s) left empty. Enter them again in the admin."
					)
			elif column in rule.columns:
				expr = rule.columns[column].replace("{src}", self.src)
			elif column in fks:
				expr = _mapped(fks[column], f"s.{quoted}")
			else:
				expr = f"s.{quoted}"
			selected.append(f"{expr} AS {quoted}")
		pk = self._q(self.pk[table])
		self._run(
			f"""CREATE TEMP TABLE stage ON COMMIT DROP AS
			SELECT s.{pk}::bigint AS __old, NULL::bigint AS __new, 'copied'::text AS __outcome,
				{', '.join(selected)}
			FROM {self.src}.{self._q(table)} s
			WHERE {rule.where.replace('{src}', self.src)}"""
		)
		self._run("ALTER TABLE stage ADD PRIMARY KEY (__old)")
		self._run("ANALYZE stage")

	def _check_links(self, table, rule):
		"""Refuse a row whose foreign key was set and could not be followed."""
		dropped, pk = 0, self._q(self.pk[table])
		source = f"{self.src}.{self._q(table)} s"
		for column, referenced in self.fks.get(table, {}).items():
			lost = (
				f"s.{pk} = st.__old AND s.{self._q(column)} IS NOT NULL AND st.{self._q(column)} IS NULL"
			)
			if column in rule.drop_unmapped:
				dropped += self._run(f"DELETE FROM stage st USING {source} WHERE {lost}")
				continue
			count = self._one(f"SELECT count(*) FROM stage st JOIN {source} ON {lost}")
			if count:
				raise ImportProblem(
					f"{table}.{column}: {count} row(s) point at a row of {referenced} that was not imported."
					f" Ids there: {self._ids(f'FROM stage st JOIN {source} ON {lost}')}."
				)
		return dropped

	def _ids(self, sql):
		"""The first few source ids of ``sql``, for a message."""
		ids = [str(r[0]) for r in self._rows(f"SELECT st.__old {sql} ORDER BY 1 LIMIT 11")]
		return ", ".join(ids[:10]) + (", ..." if len(ids) > 10 else "")

	def _match(self, table, rule):
		target, pk = f"public.{self._q(table)}", self._q(self.pk[table])
		for key in rule.keys:
			pairs = (
				f"SELECT DISTINCT ON (st.__old) st.__old, t.{pk} AS id FROM stage st JOIN {target} t"
				f" ON {key.expr.format(r='st')} = {key.expr.format(r='t')} AND NOT ({key.veto})"
			)
			if rule.strict and not key.weak:
				clash = (
					f"FROM stage st JOIN ({pairs} ORDER BY st.__old, t.{pk}) p"
					" ON p.__old = st.__old AND st.__new IS NOT NULL AND st.__new <> p.id"
				)
				count = self._one(f"SELECT count(*) {clash}")
				if count:
					raise ImportProblem(
						f"{table}: {count} row(s) match two different records here. Merge those first."
						f" Ids there: {self._ids(clash)}."
					)
			if key.weak:
				for old, new in self._rows(
					f"{pairs} WHERE st.__new IS NULL ORDER BY st.__old, t.{pk}"
				):
					self.report.notes.append(
						f"{table}: {old} there was matched to {new} here by title alone. Check they are the same."
					)
			self._run(
				f"UPDATE stage SET __new = p.id, __outcome = 'matched' FROM ({pairs}"
				f" WHERE st.__new IS NULL ORDER BY st.__old, t.{pk}) p WHERE p.__old = stage.__old"
			)

	def _match_links(self, table, rule):
		candidates = [u for u in self.unique.get(table, ()) if len(u) > 1]
		if rule.link_on:
			candidates = [rule.link_on]
		if len(candidates) != 1:
			raise ImportProblem(f"{table}: expected one multi-column unique constraint to match on.")
		cols = candidates[0]

		def key(alias):
			return "ROW(" + ", ".join(f"{alias}.{self._q(c)}" for c in cols) + ")::text"

		pk = self._q(self.pk[table])
		self._run(
			f"UPDATE stage SET __new = t.{pk}, __outcome = 'matched'"
			f" FROM public.{self._q(table)} t WHERE {key('t')} = {key('stage')}"
		)
		# Two source rows can become the same link once their ends are matched.
		self._run(
			f"""UPDATE stage SET __outcome = 'merged' FROM (
				SELECT st.__old, min(st.__old) OVER (PARTITION BY {key('st')}) AS first
				FROM stage st WHERE st.__new IS NULL
			) d WHERE d.__old = stage.__old AND d.first <> d.__old"""
		)
		self._link_key = key

	def _assign_ids(self, table, rule):
		target, pk = f"public.{self._q(table)}", self._q(self.pk[table])
		if rule.keep_ids:
			self._run(
				f"UPDATE stage SET __new = __old WHERE __new IS NULL AND __outcome = 'copied'"
				f" AND NOT EXISTS (SELECT 1 FROM {target} t WHERE t.{pk} = stage.__old)"
			)
		self._run(
			f"""UPDATE stage SET __new = n.id FROM (
				SELECT __old, row_number() OVER (ORDER BY __old) + greatest(
					(SELECT coalesce(max({pk}), 0) FROM {target}),
					(SELECT last_value FROM {self.sequence[table]}),
					(SELECT coalesce(max(__new), 0) FROM stage)
				) AS id
				FROM stage WHERE __new IS NULL AND __outcome = 'copied'
			) n WHERE n.__old = stage.__old"""
		)
		if rule.action == LINK:
			self._run(
				f"UPDATE stage SET __new = k.__new FROM stage k WHERE stage.__outcome = 'merged'"
				f" AND k.__outcome = 'copied' AND {self._link_key('k')} = {self._link_key('stage')}"
			)

	def _insert(self, table):
		columns = ", ".join(self._q(c) for c in self._data_columns(table))
		return self._run(
			f"INSERT INTO public.{self._q(table)} ({self._q(self.pk[table])}, {columns})"
			f" SELECT __new, {columns} FROM stage WHERE __outcome = 'copied' ORDER BY __new"
		)

	# --- after ---

	def _check_sites(self):
		"""Each imported site must show exactly the records it showed before."""
		for old_id, new_id in self._rows(
			f"SELECT old_id, new_id FROM {ID_MAP} WHERE table_name = 'django_site' ORDER BY 1"
		):
			domain = self._one("SELECT domain FROM public.django_site WHERE id = %s", [new_id])
			shown = {}
			for table, column in (("articles", "articles_id"), ("trials", "trials_id")):
				in_scope = (
					f"FROM {{schema}}.{table}_subjects x"
					" JOIN {schema}.sitesettings_customsetting_scope_subjects sc ON sc.subject_id = x.subject_id"
					" JOIN {schema}.sitesettings_customsetting cs ON cs.setting_id = sc.customsetting_id"
					" WHERE cs.site_id = %s"
				)
				expected = self._one(
					f"SELECT count(DISTINCT m.new_id) FROM (SELECT DISTINCT x.{column} AS id "
					+ in_scope.replace("{schema}", self.src)
					+ f") r JOIN {ID_MAP} m ON m.table_name = '{table}' AND m.old_id = r.id",
					[old_id],
				)
				found = self._one(
					f"SELECT count(DISTINCT x.{column}) " + in_scope.replace("{schema}", "public"),
					[new_id],
				)
				if expected != found:
					raise ImportProblem(f"{domain}: {found} {table} in scope, expected {expected}.")
				shown[table] = found
			self.report.sites.append((domain, old_id, new_id, shown["articles"], shown["trials"]))
