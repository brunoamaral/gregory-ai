import datetime
import re
import secrets

from cryptography.fernet import Fernet
from django_countries.fields import CountryField
from django.apps import apps
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import GeneratedField, Max, OuterRef, Q, Subquery
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Upper
from django.utils.text import slugify
from django.utils import timezone
from organizations.models import Organization, OrganizationUser
from simple_history.models import HistoricalRecords
import base64
from django.db.models.functions import Lower
from gregory.utils.author_names import name_key as author_name_key
from gregory.utils.trial_field_normalizers import (
	NORMALIZED_TRIAL_FIELDS,
	SponsorType,
	TrialPhase,
	TrialRecruitmentStatus,
	TrialSexEligibility,
	TrialStudyType,
	map_sponsor_type,
	normalize_countries,
	normalize_sponsor_key,
	raw_field_names,
)

# (curated > ctgov > ctis > rules) — see Trials._update_sponsor_type_from_trial() and
# TRIALS-SPONSOR-CANONICALIZATION-PLAN.md. A non-curated sponsor_type is only overwritten
# by a source of equal or higher priority; "curated" is never overwritten automatically.
_SPONSOR_TYPE_SOURCE_PRIORITY = {"curated": 3, "ctgov": 2, "ctis": 1, "rules": 0}


class Authors(models.Model):
	author_id = models.AutoField(primary_key=True)
	family_name = models.CharField(blank=False, null=False, max_length=150)
	given_name = models.CharField(blank=False, null=False, max_length=150)
	full_name = models.CharField(
		max_length=301,
		blank=True,
		null=True,
		db_index=True,
		help_text="Auto-generated from given_name and family_name",
	)
	ORCID = models.CharField(blank=True, null=True, max_length=150, unique=True)
	country = CountryField(blank=True, null=True)  # New field

	class CountrySource(models.TextChoices):
		ORCID = "orcid", "ORCID record"
		OPENALEX = "openalex", "OpenAlex affiliations"
		MANUAL = "manual", "Set by hand"

	country_source = models.CharField(
		max_length=10,
		choices=CountrySource.choices,
		blank=True,
		default="",
		editable=False,
		help_text="Where country came from. The OpenAlex step only fills empty countries and "
				  "updates ones it set itself. Empty with a country set: origin unknown.",
	)
	biography = models.TextField(blank=True, null=True)
	orcid_check = models.DateTimeField(blank=True, null=True)
	credit_name = models.CharField(
		max_length=301,
		blank=True,
		null=True,
		help_text="Researcher's preferred display name from ORCID (person.name.credit-name).",
	)
	emails = models.JSONField(
		default=list,
		blank=True,
		help_text="Publicly visible emails from ORCID. Never exposed via the API.",
	)
	orcid_keywords = models.JSONField(
		default=list, blank=True, help_text="Research keywords from ORCID."
	)
	external_ids = models.JSONField(
		default=list,
		blank=True,
		help_text="External identifiers from ORCID, e.g. [{'type', 'value', 'url'}].",
	)
	researcher_urls = models.JSONField(
		default=list,
		blank=True,
		help_text="Researcher URLs from ORCID, e.g. [{'name', 'url'}].",
	)
	current_affiliation = models.CharField(
		max_length=255,
		blank=True,
		null=True,
		help_text="Organization name of the author's current (or most recent) employment from ORCID.",
	)
	orcid_claimed = models.BooleanField(
		null=True, blank=True, help_text="Whether the ORCID record has been claimed by the researcher."
	)
	orcid_verified_email = models.BooleanField(
		null=True, blank=True, help_text="Whether the ORCID record has a verified email."
	)
	openalex_id = models.CharField(
		max_length=20,
		blank=True,
		null=True,
		db_index=True,
		help_text="Bare OpenAlex author ID (e.g. A5086435829): the most frequent one across "
				  "this author's authorships, a tie going to the most recent article. Not unique: "
				  "two rows with the same value are probably the same person.",
	)
	name_key = models.CharField(
		max_length=310,
		blank=True,
		default="",
		db_index=True,
		editable=False,
		help_text="Normalised 'given|family' key (accents, case, dots and hyphens ignored) "
				  "used by the importers to match spelling variants. Set by save().",
	)
	# Optimized uppercase column for fast text search
	ufull_name = GeneratedField(
		expression=Upper("full_name"), output_field=models.TextField(), db_persist=True
	)
	# openalex_id is recomputed in bulk after each OpenAlex fetch; tracking it would make
	# history attribute that churn to whichever unrelated save came next.
	history = HistoricalRecords(excluded_fields=["openalex_id", "name_key"])

	def save(self, *args, **kwargs):
		# Auto-populate full_name from given_name and family_name
		self.full_name = f"{self.given_name} {self.family_name}".strip()
		self.name_key = author_name_key(self.given_name, self.family_name)
		update_fields = kwargs.get("update_fields")
		if update_fields is not None and (
			"given_name" in update_fields or "family_name" in update_fields
		):
			kwargs["update_fields"] = {*update_fields, "name_key"}
		super().save(*args, **kwargs)

	def __str__(self):
		return self.full_name or f"{self.given_name} {self.family_name}"

	class Meta:
		verbose_name_plural = "authors"
		db_table = "authors"
		indexes = [
			GinIndex(
				fields=["ufull_name"],
				opclasses=["gin_trgm_ops"],
				name="authors_ufull_name_gin_idx",
			),
			GinIndex(
				OpClass(Upper("ORCID"), name="gin_trgm_ops"),
				name="authors_uorcid_gin_idx",
			),
		]


class AuthorMergeDismissal(models.Model):
	"""A superuser's "not the same person" on a group of author rows sharing an OpenAlex ID.

	It hides the group from the merge candidates screen and the merge command only while the
	group still has exactly ``author_ids``: if a row joins or leaves the group, it shows again.
	Nothing exposes this outside the admin screen.
	"""

	openalex_id = models.CharField(max_length=20, db_index=True)
	author_ids = models.JSONField(help_text="Sorted author_ids of the group when it was dismissed.")
	dismissed_by = models.ForeignKey(
		settings.AUTH_USER_MODEL,
		on_delete=models.SET_NULL,
		null=True,
		blank=True,
		related_name="+",
	)
	dismissed_at = models.DateTimeField(auto_now_add=True)
	note = models.TextField(blank=True, default="")

	class Meta:
		db_table = "author_merge_dismissals"

	def __str__(self):
		return f"{self.openalex_id}: {self.author_ids}"


class AuthorMergeCandidate(Authors):
	"""Proxy of Authors: it exists only to give the superuser-only "Author merge candidates"
	screen an entry in the admin index. No rows of its own, no table."""

	class Meta:
		proxy = True
		verbose_name = "author merge candidate"
		verbose_name_plural = "author merge candidates"


class CategoryType(models.TextChoices):
	MANUAL = "manual", "Manual"
	AUTOMATIC = "automatic", "Automatic"


class CategoryModality(models.TextChoices):
	SMALL_MOLECULE = "small_molecule", "Small-molecule drug"
	BIOLOGIC_ANTIBODY = "biologic_antibody", "Antibody / biologic"
	CELL_GENE_THERAPY = "cell_gene_therapy", "Cell / gene therapy"
	REHABILITATION = "rehabilitation", "Rehabilitation / physical"
	DEVICE_NEUROMODULATION = "device_neuromodulation", "Device / neuromodulation"
	NATURAL_PRODUCT = "natural_product", "Natural product / supplement"
	RESEARCH_TOPIC = "research_topic", "Research topic (not an intervention)"
	OTHER = "other", "Other"


class Regulator(models.TextChoices):
	"""Which regulator a Medicine row comes from."""

	EMA = "ema", "EMA"
	FDA = "fda", "FDA"


class CategoryMatchScope(models.TextChoices):
	TITLE = "title", "Title only"
	TITLE_SUMMARY = "title_summary", "Title and summary"


# Default per-field score weights used when matching content to a category.
# These reproduce the historical hard-coded scoring so existing categories keep
# behaving exactly as before until someone edits them. A fixed bonus of 2 points
# per unique matched term is added on top of these (see rebuild_categories).
DEFAULT_ARTICLE_MATCH_WEIGHTS = {
	"title": 3,
	"summary": 1,
}
DEFAULT_TRIAL_MATCH_WEIGHTS = {
	"title": 3,
	"summary": 2,
	"scientific_title": 2,
	"intervention": 2,
	"primary_outcome": 1,
	"secondary_outcome": 1,
	"therapeutic_areas": 1,
}
DEFAULT_PATENT_MATCH_WEIGHTS = {
	"title": 3,
	"summary": 2,
	"claims": 1,
}
MATCH_WEIGHT_DEFAULTS = {
	"article": DEFAULT_ARTICLE_MATCH_WEIGHTS,
	"trial": DEFAULT_TRIAL_MATCH_WEIGHTS,
	"patent": DEFAULT_PATENT_MATCH_WEIGHTS,
}


def default_match_weights():
	"""Default for TeamCategory.match_weights (a fresh copy each time)."""
	return {
		content_type: dict(weights)
		for content_type, weights in MATCH_WEIGHT_DEFAULTS.items()
	}


class ApiKeyHistoryMixin(models.Model):
	"""Abstract mixin that adds API-key attribution fields to historical models.

	Attach to HistoricalRecords via bases=[ApiKeyHistoryMixin] so every
	historical row can record which API key triggered the change.

	Two complementary fields:
	- api_access_scheme (FK, SET_NULL): live link; NULL for admin/shell saves
	  or after key deletion.
	- api_access_scheme_label (CharField): snapshot of the key's client_name at
	  save time.  Preserved permanently even after the key or its organisation
	  is deleted, keeping the audit trail readable.

	Both fields are populated automatically by the
	``stamp_api_access_scheme_on_history`` signal handler in gregory/signals.py.
	"""

	api_access_scheme = models.ForeignKey(
		"api.APIAccessScheme",
		null=True,
		blank=True,
		on_delete=models.SET_NULL,
		related_name="+",
	)
	api_access_scheme_label = models.CharField(
		max_length=200,
		blank=True,
		help_text="Snapshot of APIAccessScheme.client_name at the time of the change. "
		"Preserved after key deletion.",
	)

	class Meta:
		abstract = True


class EditorHistoryMixin(models.Model):
	"""Abstract mixin that adds named-person attribution to historical models.

	Attach to HistoricalRecords via bases=[..., EditorHistoryMixin] so every
	historical row records who changed it and through which door. The API-key
	mixin above records a credential; this one records a person.

	- editor_user (FK, SET_NULL): live link; NULL for changes with no signed-in
	  person (API key, command, shell) or after the user is deleted.
	- editor_label (CharField): name and email at save time. Preserved after
	  the user is deleted, keeping the audit trail readable.
	- via: ``mcp`` (an editor over the MCP server), ``api_key`` (a key on the
	  REST API) or ``admin``. Blank for a change made outside a request.

	Populated by the ``stamp_editor_on_history`` signal handler in
	gregory/signals.py.
	"""

	VIA_MCP = "mcp"
	VIA_API_KEY = "api_key"
	VIA_ADMIN = "admin"
	VIA_CHOICES = [
		(VIA_MCP, "MCP"),
		(VIA_API_KEY, "API key"),
		(VIA_ADMIN, "Admin"),
	]

	editor_user = models.ForeignKey(
		settings.AUTH_USER_MODEL,
		null=True,
		blank=True,
		on_delete=models.SET_NULL,
		related_name="+",
	)
	editor_label = models.CharField(
		max_length=300,
		blank=True,
		help_text="Snapshot of the editor's name and email at the time of the "
		"change. Preserved after the user is deleted.",
	)
	via = models.CharField(
		max_length=20,
		blank=True,
		choices=VIA_CHOICES,
		help_text="Which door the change came through.",
	)

	class Meta:
		abstract = True


class RecordDatesMixin(models.Model):
	"""When a configuration record was created and last saved.

	Both columns are nullable: rows that existed before they were added have no
	truthful value until backfill_record_dates fills or estimates them. New rows
	always get both. `save()` moves updated_at (a `save(update_fields=[...])`
	must list it); QuerySet.update() and bulk_update() leave it alone, so
	importer bookkeeping does not count as a change. The history tables of the
	models that use this leave all three columns out.
	"""

	created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)
	updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)
	# Set by the backfill_record_dates command when created_at is an estimate.
	created_at_estimated = models.BooleanField(default=False)

	class Meta:
		abstract = True


class TeamCategory(RecordDatesMixin, models.Model):
	team = models.ForeignKey(
		"Team",
		on_delete=models.CASCADE,
		related_name="categories",
		null=False,
		blank=False,
	)
	subjects = models.ManyToManyField(
		"Subject", related_name="team_subjects", blank=False
	)
	category_name = models.CharField(max_length=200)
	category_description = models.TextField(blank=True, null=True)
	category_slug = models.SlugField(blank=True, null=True, unique=True)
	category_terms = ArrayField(
		models.CharField(max_length=100),
		default=list,
		verbose_name="Terms to include in category (comma separated)",
		help_text="Add terms separated by commas.",
	)
	category_exclude_terms = ArrayField(
		models.CharField(max_length=100),
		default=list,
		blank=True,
		verbose_name="Terms to exclude from category (comma separated)",
		help_text=(
			"Content containing any of these terms in a searched field is never assigned "
			"automatically, whatever its score. Manual assignments are not affected."
		),
	)
	medicine_terms = ArrayField(
		models.CharField(max_length=100),
		default=list,
		blank=True,
		verbose_name="EMA substance patterns (comma separated)",
		help_text=(
			"Substance patterns for matching EMA medicines. '*' is a wildcard over the whole "
			"substance name, e.g. *cabtagene*, tisagenlecleucel for CAR-T. When set, these "
			"replace the category terms for medicine matching, and they are the only way a "
			"research topic or other non-intervention category gets medicines."
		),
	)
	medicine_include_combinations = models.BooleanField(
		default=False,
		verbose_name="Include EMA combination products",
		help_text=(
			"Also match EMA products where the substance is one of several. Off by default: "
			"a combination product is rarely what the category is about."
		),
	)
	category_type = models.CharField(
		max_length=10,
		choices=CategoryType.choices,
		default=CategoryType.AUTOMATIC,
		help_text=(
			"Automatic categories are populated by the rebuild_categories command from the term list "
			"(manual assignments are still allowed and preserved). Manual categories are curated entirely "
			"by hand and are never touched by the command."
		),
	)
	modality = models.CharField(
		max_length=25,
		null=True,
		blank=True,
		choices=CategoryModality.choices,
		db_index=True,
		help_text=(
			"Intervention modality group. Curated by hand (seeded by "
			"sync_category_modalities); null means not yet classified."
		),
	)
	match_scope = models.CharField(
		max_length=20,
		choices=CategoryMatchScope.choices,
		default=CategoryMatchScope.TITLE_SUMMARY,
		help_text=(
			"Which fields are searched and scored when matching content to this category. "
			"'Title only' scores just the title; 'Title and summary' also scores the summary "
			"(and, for trials, the scientific title, intervention, outcomes and therapeutic areas)."
		),
	)
	match_min_score_articles = models.PositiveSmallIntegerField(
		default=3,
		help_text=(
			"Minimum score an article must reach to be assigned to this category. "
			"Articles are scored on up to 2 fields (title, summary)."
		),
	)
	match_min_score_trials = models.PositiveSmallIntegerField(
		default=3,
		help_text=(
			"Minimum score a trial must reach to be assigned to this category. "
			"Trials are scored on up to 7 fields (title, summary, scientific title, "
			"intervention, primary outcome, secondary outcome, therapeutic areas)."
		),
	)
	match_min_score_patents = models.PositiveSmallIntegerField(
		default=3,
		help_text=(
			"Minimum score a patent must reach to be assigned to this category. "
			"Patents are scored on up to 3 fields (title, summary, claims)."
		),
	)
	match_weights = models.JSONField(
		default=default_match_weights,
		blank=True,
		help_text=(
			"Per-field score weights keyed by content type ('article', 'trial'). Higher "
			"weights make a matched field count for more. A fixed bonus of 2 points per "
			"unique matched term is always added."
		),
	)
	match_config_hash = models.CharField(
		max_length=64,
		blank=True,
		null=True,
		editable=False,
		help_text=(
			"Fingerprint of the matching configuration (terms, excluded terms, subjects, score threshold) at the last "
			"rebuild_categories sync. When the configuration changes, the next incremental run performs "
			"a full re-match for this category."
		),
	)
	patent_match_config_hash = models.CharField(
		max_length=64,
		blank=True,
		null=True,
		editable=False,
		help_text=(
			"Same as match_config_hash, for the patent pass. Kept separate so that adding patent "
			"matching never forces a full article and trial re-match."
		),
	)
	last_synced_at = models.DateTimeField(
		blank=True,
		null=True,
		editable=False,
		help_text="When rebuild_categories last synced this category.",
	)
	# Who created or changed a category, and through which door (admin, an MCP
	# editor, an API key). `subjects` is tracked too, so a change of scope is
	# its own history row. The two sync-state columns are the pipeline's
	# bookkeeping, not an edit, so they are left out; rebuild_categories writes
	# them with a queryset update, which records no history row at all.
	history = HistoricalRecords(
		excluded_fields=[
			"match_config_hash",
			"patent_match_config_hash",
			"last_synced_at",
			"created_at", "updated_at", "created_at_estimated",
		],
		bases=[ApiKeyHistoryMixin, EditorHistoryMixin],
		m2m_fields=["subjects"],
	)

	def save(self, *args, **kwargs):
		if not self.category_slug:
			self.category_slug = slugify(self.category_name)
		super().save(*args, **kwargs)

	def get_match_weights(self, content_type):
		"""Return the per-field weights for 'article', 'trial' or 'patent'.

		Falls back to the historical defaults for any field missing from the
		stored configuration and ignores unknown fields, so a partial or legacy
		``match_weights`` value can never break matching.
		"""
		defaults = MATCH_WEIGHT_DEFAULTS.get(content_type, {})
		stored = {}
		if isinstance(self.match_weights, dict):
			candidate = self.match_weights.get(content_type)
			if isinstance(candidate, dict):
				stored = candidate
		weights = {}
		for field, default in defaults.items():
			try:
				weights[field] = int(stored.get(field, default))
			except (TypeError, ValueError):
				weights[field] = default
		return weights

	def get_scored_fields(self, content_type):
		"""Return {field: weight} actually used for scoring, honouring match_scope.

		In 'title only' scope every field except the title is dropped.
		"""
		weights = self.get_match_weights(content_type)
		if self.match_scope == CategoryMatchScope.TITLE:
			return {"title": weights.get("title", 0)}
		return weights

	def __str__(self):
		return f"{self.team.name} - {self.category_name}"

	def article_count(self):
		return self.articles.count()

	def trials_count(self):
		return self.trials.count()

	def patents_count(self):
		return self.patents.count()

	class Meta:
		constraints = [
			models.UniqueConstraint(
				fields=["team", "category_slug"], name="unique_team_category_slug"
			)
		]
		verbose_name = "category"
		verbose_name_plural = "categories"
		db_table = "team_categories"


class CategoryAssignmentSource(models.TextChoices):
	MANUAL = "manual", "Manual"
	AUTOMATIC = "automatic", "Automatic"


class ArticleCategoryAssignment(models.Model):
	"""Through model for Articles.categories.

	Maps onto the table Django originally auto-created for the implicit M2M.
	`source` records whether the link was made by a person (admin, API, shell —
	the default) or by the rebuild_categories command, which only adds and
	removes rows marked automatic and never touches manual assignments.
	"""

	articles = models.ForeignKey(
		"Articles", on_delete=models.CASCADE, related_name="category_assignments"
	)
	teamcategory = models.ForeignKey(
		"TeamCategory", on_delete=models.CASCADE, related_name="article_assignments"
	)
	source = models.CharField(
		max_length=10,
		choices=CategoryAssignmentSource.choices,
		default=CategoryAssignmentSource.MANUAL,
	)
	# Records a person's assignments (admin, an MCP editor). rebuild_categories
	# adds its automatic rows through the related manager, which bulk-writes and
	# records nothing; its removals are ordinary deletes, recorded with no editor.
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin, EditorHistoryMixin])

	def __str__(self):
		return f"{self.articles_id} → {self.teamcategory} ({self.source})"

	class Meta:
		db_table = "articles_team_categories"
		unique_together = (("articles", "teamcategory"),)
		verbose_name = "article category assignment"


class TrialCategoryAssignment(models.Model):
	"""Through model for Trials.categories. See ArticleCategoryAssignment."""

	trials = models.ForeignKey(
		"Trials", on_delete=models.CASCADE, related_name="category_assignments"
	)
	teamcategory = models.ForeignKey(
		"TeamCategory", on_delete=models.CASCADE, related_name="trial_assignments"
	)
	source = models.CharField(
		max_length=10,
		choices=CategoryAssignmentSource.choices,
		default=CategoryAssignmentSource.MANUAL,
	)

	def __str__(self):
		return f"{self.trials_id} → {self.teamcategory} ({self.source})"

	class Meta:
		db_table = "trials_team_categories"
		unique_together = (("trials", "teamcategory"),)
		verbose_name = "trial category assignment"


class Entities(models.Model):
	entity = models.TextField()
	label = models.TextField()

	class Meta:
		managed = True
		verbose_name_plural = "entities"
		db_table = "entities"


class Subject(RecordDatesMixin, models.Model):
	ML_CONSENSUS_CHOICES = [
		("any", "Any Model (at least one predicts relevant)"),
		("majority", "Majority Vote (at least 2 out of 3 agree)"),
		("all", "Unanimous (all models must agree)"),
	]

	subject_name = models.CharField(blank=False, null=False, max_length=50)
	description = models.TextField(blank=True, null=True)
	subject_slug = models.SlugField(editable=True)
	ema_therapeutic_areas = ArrayField(
		models.CharField(max_length=255),
		default=list,
		blank=True,
		verbose_name="EMA therapeutic areas (comma separated)",
		help_text=(
			"MeSH headings as EMA writes them, e.g. Multiple Sclerosis. Every medicine EMA "
			"approved for an area starting with one of these, ignoring case, is linked to this "
			"subject (diagnostics aside), and a medicine links to this subject's categories only "
			"when it was approved for one of them. Suggestions: Multiple Sclerosis; Alzheimer "
			"Disease, Dementia; Parkinson Disease. Leave empty when the subject has no EMA "
			"equivalent: it then lists no medicines of its own, and its categories link every "
			"medicine that matches by substance."
		),
	)
	fda_indication_terms = ArrayField(
		models.CharField(max_length=255),
		default=list,
		blank=True,
		verbose_name="FDA indication terms (comma separated)",
		help_text=(
			"Phrases looked for, as whole words and ignoring case, in the indications of an FDA "
			"medicine's DailyMed label. A medicine links to this subject's categories only when "
			"one of them appears in a label. They differ from the EMA areas on purpose: a label "
			"says \"Alzheimer's disease\", never \"Alzheimer Disease\", so the term is the word "
			"that appears in the text. Suggestions: multiple sclerosis; alzheimer; parkinson. "
			"Leave empty to skip the check: the subject's categories then link every FDA "
			"medicine that matches by substance."
		),
	)
	auto_predict = models.BooleanField(
		default=False, help_text="Enable automatic ML prediction for new articles"
	)
	ml_consensus_type = models.CharField(
		max_length=10,
		choices=ML_CONSENSUS_CHOICES,
		default="any",
		help_text="How ML models should agree for an article to be considered relevant",
	)
	team = models.ForeignKey(
		"Team",
		on_delete=models.CASCADE,  # Not sure which would be the best option here
		null=True,
		blank=False,
		related_name="subjects",  # Helps in querying from the Team model, e.g., team.subjects.all()
	)
	history = HistoricalRecords(
		excluded_fields=["created_at", "updated_at", "created_at_estimated"]
	)

	def __str__(self):
		# More readable subject representation
		if self.team:
			# Keep it short - just show the subject name and team name (no organization)
			return f"{self.subject_name} [{self.team.name}]"
		else:
			return self.subject_name

	class Meta:
		managed = True
		verbose_name_plural = "subjects"
		db_table = "subjects"
		constraints = [
			models.UniqueConstraint(
				fields=["team", "subject_slug"], name="unique_team_subject_slug"
			)
		]

	def get_full_name(self):
		"""Return a full representation of the subject including team and organization"""
		if self.team and self.team.organization:
			return f"{self.subject_name} - {self.team.name} ({self.team.organization.name})"
		elif self.team:
			return f"{self.subject_name} - {self.team.name}"
		else:
			return self.subject_name


class Sources(RecordDatesMixin, models.Model):
	TABLES = [
		("science paper", "Science Paper"),
		("trials", "Trials"),
		("news article", "News Article"),
		("patents", "Patents"),
	]
	METHODS = [
		("rss", "RSS"),
		("scrape", "Scrape"),
		("manual", "Manual submission"),
		("ctgov_api", "ClinicalTrials.gov API"),
		("ctis_api", "CTIS Public API"),
		("epo_ops", "EPO Open Patent Services"),
		("pubmed_api", "PubMed API"),
	]
	active = models.BooleanField(default=True)
	source_id = models.AutoField(primary_key=True)
	source_for = models.CharField(
		choices=TABLES, max_length=50, default="science paper"
	)
	name = models.CharField(max_length=255, blank=True, null=True)
	link = models.URLField(max_length=2000, blank=True, null=True)
	subject = models.ForeignKey(
		Subject, on_delete=models.SET_NULL, null=True, blank=True, unique=False
	)
	method = models.CharField(choices=METHODS, max_length=10, default="rss")
	ignore_ssl = models.BooleanField(default=False)
	description = models.TextField(blank=True, null=True)
	keyword_filter = models.TextField(
		blank=True,
		null=True,
		help_text='Keywords to filter articles. Use comma-separated values for multiple keywords, or quoted strings for exact phrases (e.g., "multiple sclerosis", alzheimer, parkinson). A keyword matches anywhere in a word; end it with * to match only words that start with it (e.g., oligodendro* finds "oligodendrocyte"). Applies to supported feed sources like bioRxiv and PNAS.',
	)
	ctgov_search_condition = models.TextField(
		blank=True,
		null=True,
		verbose_name="ClinicalTrials.gov Search condition/Disease",
		help_text='Search condition/Disease for ClinicalTrials.gov API. Enter conditions/diseases to search (e.g., "multiple sclerosis"). Only used when method is "ClinicalTrials.gov API".',
	)
	# The ClinicalTrials.gov search used to read these two from `description`
	# ("INTERVENTION:…" / "TERM:…" prefixes); migration 0111 moved them here.
	# `description` is notes for people only and never builds a search.
	ctgov_search_intervention = models.TextField(
		blank=True,
		null=True,
		verbose_name="ClinicalTrials.gov intervention",
		help_text='Intervention or treatment searched on ClinicalTrials.gov (query.intr), e.g. "dihydroartemisinin". Only used when method is "ClinicalTrials.gov API".',
	)
	ctgov_search_term = models.TextField(
		blank=True,
		null=True,
		verbose_name="ClinicalTrials.gov other terms",
		help_text='Terms searched anywhere in a ClinicalTrials.gov record (query.term), e.g. "cell reprogramming". Only used when method is "ClinicalTrials.gov API".',
	)
	ctis_search_criteria = models.JSONField(
		blank=True,
		null=True,
		verbose_name="CTIS Public API search criteria",
		help_text=(
			"Verbatim searchCriteria dict POSTed to the CTIS public API, e.g. "
			'{"medicalCondition": "Multiple Sclerosis"}. Supported keys: medicalCondition, '
			"sponsor, number, containAll, status. Only used when method is \"CTIS Public API\"."
		),
	)
	team = models.ForeignKey(
		"Team",
		on_delete=models.CASCADE,  # Not sure which would be the best option here
		null=True,
		blank=False,
		related_name="sources",  # Helps in querying from the Team model, e.g., team.sources.all()
	)
	ops_cql_query = models.TextField(
		blank=True,
		null=True,
		verbose_name="EPO OPS CQL query",
		help_text=(
			'CQL query for EPO Open Patent Services, e.g. ta="multiple sclerosis" and cpc=/low A61P25/00. '
			"Leave out any publication date (pd) clause: the importer adds the date window itself. "
			'Only used when method is "EPO Open Patent Services".'
		),
	)
	pubmed_query = models.TextField(
		blank=True,
		null=True,
		verbose_name="PubMed search",
		help_text=(
			'PubMed search, e.g. "multiple sclerosis"[MeSH Terms] AND (remyelination OR myelin repair). '
			"Leave out any date clause: the importer adds the creation-date window itself. "
			'Only used when method is "PubMed API".'
		),
	)
	excluded_publication_types = models.ManyToManyField(
		"PublicationType",
		blank=True,
		related_name="excluded_by_sources",
		help_text=(
			"Records with any of these PubMed publication types are left out. Excluding a "
			"type also excludes the types under it in PubMed's hierarchy (excluding Review "
			'also excludes Systematic Review). Only used when method is "PubMed API".'
		),
	)
	last_successful_fetch_at = models.DateTimeField(
		blank=True,
		null=True,
		help_text=(
			"Start time of the last fetch that completed fully (every page consumed, "
			"no errors, result cap not hit). Anchors the incremental ClinicalTrials.gov "
			"window; a failed or capped run must not advance it."
		),
	)
	# Who added or changed a source, and through which door (admin, an MCP
	# editor, an API key). `excluded_publication_types` is tracked too, so a
	# change of exclusions is its own history row. The fetch anchor is the
	# importers' bookkeeping, not an edit, so it is left out; they write it with
	# a queryset update, which records no history row at all.
	history = HistoricalRecords(
		excluded_fields=[
			"last_successful_fetch_at",
			"created_at", "updated_at", "created_at_estimated",
		],
		bases=[ApiKeyHistoryMixin, EditorHistoryMixin],
		m2m_fields=["excluded_publication_types"],
	)

	def get_latest_article_date(self):
		"""
		Returns the date of the most recent article from this source.
		"""
		latest_article = self.articles_set.order_by("-published_date").first()
		if latest_article:
			return latest_article.published_date
		return None

	def get_article_count(self):
		"""
		Returns the count of articles from this source.
		"""
		return self.articles_set.count()

	def get_latest_trial_date(self):
		"""
		Returns the date of the most recent trial from this source.
		"""
		latest_trial = self.trials_set.order_by("-last_updated").first()
		if latest_trial:
			return latest_trial.last_updated
		return None

	def get_trial_count(self):
		"""
		Returns the count of trials from this source.
		"""
		return self.trials_set.count()

	def get_patent_count(self):
		"""
		Returns the count of patent families from this source.
		"""
		return self.patents_set.count()

	def get_health_status(self):
		"""
		Returns the health status of the source based on the latest article/trial date.
		Uses the same status logic for both article and trial sources. Patent sources are
		judged by their last successful fetch instead: a narrow patent query can
		legitimately find nothing new for weeks.
		"""
		if not self.active:
			return "inactive"

		if self.source_for == "patents":
			if not self.last_successful_fetch_at:
				return "no_content"
			days_since_fetch = (timezone.now() - self.last_successful_fetch_at).days
			if days_since_fetch > 30:
				return "error"
			elif days_since_fetch > 14:
				return "warning"
			return "healthy"

		# Get the latest article or trial date depending on source type
		if self.source_for == "trials":
			# For trial sources, check the Trials model
			latest_date = self.get_latest_trial_date()
		else:
			# For article sources, check the Articles model
			latest_date = self.get_latest_article_date()

		if not latest_date:
			return "no_content"

		# Same status logic for both types of sources
		now = timezone.now()
		days_since_last_update = (now - latest_date).days

		if days_since_last_update > 60:
			return "error"
		elif days_since_last_update > 30:
			return "warning"
		else:
			return "healthy"

	def __str__(self):
		return self.name or ""

	class Meta:
		managed = True
		verbose_name_plural = "sources"
		db_table = "sources"


class PublicationType(models.Model):
	"""A MeSH publication type (e.g. "Journal Article"). Global reference data,
	seeded by sync_publication_types and extended by ingest."""

	ui = models.CharField(
		max_length=20,
		unique=True,
		help_text="MeSH unique ID, e.g. D016428. The stable key.",
	)
	name = models.CharField(
		max_length=200,
		help_text="Overwritten by ID on every sync and ingest, so NLM's renames flow through.",
	)
	scope_note = models.TextField(blank=True, help_text="NLM's definition.")

	def __str__(self):
		return self.name

	class Meta:
		db_table = "publication_types"
		ordering = ["name"]


class MeshTerm(models.Model):
	"""A MeSH descriptor or qualifier. Only ever created by ingest."""

	KIND_DESCRIPTOR = "descriptor"
	KIND_QUALIFIER = "qualifier"
	KINDS = [(KIND_DESCRIPTOR, "Descriptor"), (KIND_QUALIFIER, "Qualifier")]

	ui = models.CharField(
		max_length=20, unique=True, help_text="D... for a descriptor, Q... for a qualifier."
	)
	name = models.CharField(max_length=255, help_text="Overwritten by ID on ingest.")
	kind = models.CharField(max_length=10, choices=KINDS)

	def __str__(self):
		return self.name

	class Meta:
		db_table = "mesh_terms"
		ordering = ["name"]


class PubmedStatus(models.TextChoices):
	MEDLINE = "MEDLINE", "MEDLINE"
	PUBMED_NOT_MEDLINE = "PubMed-not-MEDLINE", "PubMed-not-MEDLINE"
	IN_DATA_REVIEW = "In-Data-Review", "In-Data-Review"
	IN_PROCESS = "In-Process", "In-Process"
	PUBLISHER = "Publisher", "Publisher"
	OLDMEDLINE = "OLDMEDLINE", "OLDMEDLINE"


class Articles(models.Model):
	KINDS = [("science paper", "Science Paper"), ("news article", "News Article")]
	ACCESS_OPTIONS = [
		("unknown", "Unknown"),
		("open", "Open"),
		("restricted", "Restricted"),
	]
	article_id = models.AutoField(primary_key=True)
	# Deliberately NOT unique: distinct papers can share a title (errata,
	# corrections, preprint vs published). Dedup is enforced in the feedreader
	# by DOI-first lookup; unique_article_title_link still guards exact dupes.
	# db_index: ordering=title is exposed on the API and was seen driving full
	# table sorts under crawler load (HOUSE-LOAD-SPIKE-PLAN.md P1 item 5).
	title = models.TextField(blank=False, null=False, db_index=True)
	link = models.URLField(
		blank=False,
		null=False,
		max_length=2000,
		help_text='First URL seen for this article; stable after first import. Corresponds to "link" in the API response.',
	)
	links = models.JSONField(
		blank=True,
		null=True,
		help_text='All known URLs for this article, keyed by registry slug (e.g. "ctgov") for known registries or by hostname otherwise. Managed automatically. Corresponds to "links" in the API response.',
	)
	doi = models.CharField(max_length=280, blank=True, null=True, db_index=True)
	summary = models.TextField(blank=True, null=True)

	# Persisted uppercase columns for performant case-insensitive search
	utitle = GeneratedField(
		expression=Upper("title"), output_field=models.TextField(), db_persist=True
	)
	usummary = GeneratedField(
		expression=Upper("summary"), output_field=models.TextField(), db_persist=True
	)

	sources = models.ManyToManyField(Sources, blank=True)
	published_date = models.DateTimeField(blank=True, null=True, db_index=True)
	discovery_date = models.DateTimeField(auto_now_add=True, db_index=True)
	last_updated = models.DateTimeField(auto_now=True, null=True, db_index=True)
	authors = models.ManyToManyField(Authors, blank=True)
	categories = models.ManyToManyField(
		"TeamCategory",
		related_name="articles",
		blank=True,
		through="ArticleCategoryAssignment",
	)
	entities = models.ManyToManyField("Entities")
	ml_predictions = models.ManyToManyField("MLPredictions", blank=True)
	noun_phrases = models.JSONField(blank=True, null=True)
	# Enrichment backoff markers: each pipeline enrichment task re-checks an
	# article only when its *_next_check is due (NULL = never attempted). A
	# fruitless COMPLETED attempt (API responded, nothing gained) pushes
	# next_check out by min(2^attempts, 30) days; a network failure advances
	# nothing; success clears the marker. See gregory/utils/enrichment.py.
	doi_lookup_next_check = models.DateTimeField(blank=True, null=True)
	doi_lookup_attempts = models.PositiveSmallIntegerField(default=0)
	authors_next_check = models.DateTimeField(blank=True, null=True)
	authors_attempts = models.PositiveSmallIntegerField(default=0)
	details_next_check = models.DateTimeField(blank=True, null=True)
	details_attempts = models.PositiveSmallIntegerField(default=0)
	# Same contract for the DOI -> PMID lookup (find_pmids): an article PubMed has no
	# record for isn't asked about again every run. Not tracked in article history.
	pmid_lookup_next_check = models.DateTimeField(blank=True, null=True)
	pmid_lookup_attempts = models.PositiveSmallIntegerField(default=0)
	kind = models.CharField(choices=KINDS, max_length=50, default="science paper")
	access = models.CharField(
		choices=ACCESS_OPTIONS, max_length=50, default=None, null=True
	)
	publisher = models.CharField(max_length=150, blank=True, null=True, default=None)
	container_title = models.CharField(
		max_length=150, blank=True, null=True, default=None
	)
	crossref_check = models.DateTimeField(blank=True, null=True)
	pdf_link = models.URLField(max_length=2000, blank=True, null=True)
	pmid = models.CharField(
		max_length=20,
		unique=True,
		blank=True,
		null=True,
		help_text="PubMed ID, digits only. The first dedup key.",
	)
	pmcid = models.CharField(
		max_length=20,
		blank=True,
		null=True,
		db_index=True,
		help_text="PubMed Central ID, with its PMC prefix.",
	)
	publication_types = models.ManyToManyField(
		PublicationType, blank=True, related_name="articles"
	)
	keywords = models.JSONField(
		default=list, blank=True, help_text="Author keywords from PubMed, in the order given."
	)
	language = models.CharField(
		max_length=3, blank=True, null=True, help_text="ISO 639-2 code, from PubMed."
	)
	pubmed_status = models.CharField(
		max_length=20,
		choices=PubmedStatus.choices,
		blank=True,
		null=True,
		help_text="PubMed's indexing status for the record.",
	)
	pubmed_checked_at = models.DateTimeField(
		blank=True,
		null=True,
		db_index=True,
		help_text="When the PubMed record was last fetched and applied.",
	)
	openalex_id = models.CharField(
		max_length=20,
		blank=True,
		null=True,
		help_text="Bare OpenAlex work ID (e.g. W4385452307).",
	)
	openalex_checked_at = models.DateTimeField(
		blank=True,
		null=True,
		db_index=True,
		help_text="When the authorships were last fetched from OpenAlex and applied.",
	)
	# Same back-off contract as the other enrichment markers: a paper OpenAlex doesn't
	# know yet is retried later. Not tracked in article history.
	openalex_next_check = models.DateTimeField(blank=True, null=True)
	openalex_attempts = models.PositiveSmallIntegerField(default=0)
	history = HistoricalRecords(
		excluded_fields=[
			# OpenAlex bookkeeping, rewritten on every fetch.
			"openalex_checked_at",
			"openalex_next_check",
			"openalex_attempts",
			# PubMed bookkeeping, rewritten on every refresh with update() (which skips
			# history); tracking these columns would make history attribute their
			# changes to whichever unrelated save came next.
			"pmid_lookup_next_check",
			"pmid_lookup_attempts",
			"pubmed_checked_at",
			"pubmed_status",
			"keywords",
			"language",
			"crossref_check",
			"crossref_retraction_check",
			"utitle",
			"usummary",
			"ml_score",
			"relevant",
		],
		bases=[ApiKeyHistoryMixin],
		m2m_fields=["sources", "subjects", "teams"],
	)
	subjects = models.ManyToManyField(
		"Subject", related_name="articles"
	)  # Ensuring that article has one or more subjects
	teams = models.ManyToManyField(
		"Team", related_name="articles"
	)  # Allows an article to belong to one or more teams
	retracted = models.BooleanField(
		default=False,
		db_index=True,
		help_text="Whether the article has been retracted. Used for filtering and display purposes.",
	)
	crossref_retraction_check = models.DateTimeField(
		blank=True,
		null=True,
		help_text="Timestamp of the last CrossRef retraction check.",
	)
	ml_score = models.FloatField(
		null=True,
		blank=True,
		default=None,
		db_index=True,
		help_text="Average ML probability score across the latest prediction per (algorithm, subject) pair. Updated automatically when predictions are saved.",
	)
	relevant = models.BooleanField(
		default=False, db_index=True,
		help_text="Denormalized: manually relevant for any subject, or ML consensus "
				  "at the 0.8 threshold for any auto_predict subject. Maintained by "
				  "signals + refresh_article_relevance.",
	)

	def is_ml_relevant_for_subject(self, subject, threshold=0.8):
		"""
		Check if this article is ML-relevant for a specific subject based on the subject's consensus type
		and probability threshold.

		Only the latest prediction per algorithm for this (article, subject) pair counts —
		a retired model_version's stale score must not keep an article "relevant" forever
		after a retrain. Ties on created_date are all considered: the algorithm qualifies
		if any tied latest row does. This must keep agreeing with the other two consensus
		implementations — api.filters.ml_relevant_articles_q and
		gregory.relevance.recompute_article_relevance — see
		gregory/tests/test_ml_consensus_equivalence.py, which asserts equivalence rather
		than merely claiming it.

		Args:
			subject: Subject instance to check relevance for
			threshold: Minimum probability score required (default: 0.8)

		Returns:
			bool: True if article meets the ML consensus criteria for the subject
		"""
		# Latest created_date per algorithm for this article+subject pair. Filtering
		# on created_date equal to that maximum keeps every tied latest row, unlike
		# DISTINCT ON, which would pick one tied row arbitrarily.
		latest_date_per_algorithm = (
			MLPredictions.objects.filter(
				article=self,
				subject=subject,
				algorithm=OuterRef("algorithm"),
			)
			.values("algorithm")
			.annotate(latest=Max("created_date"))
			.values("latest")[:1]
		)

		# Count unique algorithms whose *latest* prediction predicted relevant with
		# sufficient confidence.
		relevant_algorithms = set(
			self.ml_predictions_detail.filter(
				subject=subject,
				predicted_relevant=True,
				probability_score__gte=threshold,
				created_date=Subquery(latest_date_per_algorithm),
			).values_list("algorithm", flat=True)
		)
		total_predictions = len(relevant_algorithms)

		if total_predictions == 0:
			return False

		# Apply consensus logic based on subject's ml_consensus_type
		if subject.ml_consensus_type == "any":
			return total_predictions >= 1
		elif subject.ml_consensus_type == "majority":
			return total_predictions >= 2
		elif subject.ml_consensus_type == "all":
			return total_predictions >= 3
		else:
			# Default to 'any' if unknown consensus type
			return total_predictions >= 1

	def is_ml_relevant_any_subject(self, threshold=0.8, subjects=None):
		"""
		Check if this article is ML-relevant for any of its associated subjects.

		Args:
			threshold: Minimum probability score required (default: 0.8)
			subjects: Optional iterable/queryset of Subject instances to restrict
				the check to. Callers evaluating relevance for a specific digest
				list must pass that list's own subjects here -- otherwise an
				article tagged with both the list's subject and an unrelated
				team's auto_predict subject would be credited as relevant on the
				strength of the unrelated subject's ML prediction. Defaults to
				all of the article's auto_predict subjects when omitted.

		Returns:
			bool: True if article meets ML consensus criteria for at least one subject
		"""
		candidate_subjects = self.subjects.filter(auto_predict=True)
		if subjects is not None:
			subject_ids = (
				subjects.values_list("pk", flat=True)
				if hasattr(subjects, "values_list")
				else [s.pk for s in subjects]
			)
			candidate_subjects = candidate_subjects.filter(pk__in=subject_ids)
		for subject in candidate_subjects:
			if self.is_ml_relevant_for_subject(subject, threshold):
				return True
		return False

	def __str__(self):
		return str(self.article_id)

	class Meta:
		managed = True
		constraints = [
			models.UniqueConstraint(
				fields=["title", "link"], name="unique_article_title_link"
			),
			# One article per DOI (case-insensitive). NULL/empty DOIs are exempt so
			# rows awaiting a find_doi lookup coexist. This is the backstop that
			# survives any code path (management commands, one-off scripts, future
			# indexers) that forgets the application-level guard. Unlike `title`,
			# which is deliberately non-unique, a DOI identifies exactly one paper.
			models.UniqueConstraint(
				Lower("doi"),
				condition=Q(doi__isnull=False) & ~Q(doi=""),
				name="unique_article_doi",
			),
		]
		indexes = [
			# GIN indexes for fast text search on uppercase columns
			GinIndex(
				fields=["utitle"],
				name="articles_utitle_gin_idx",
				opclasses=["gin_trgm_ops"],
			),
			GinIndex(
				fields=["usummary"],
				name="articles_usummary_gin_idx",
				opclasses=["gin_trgm_ops"],
			),
		]
		verbose_name_plural = "articles"
		db_table = "articles"
		ordering = ["-discovery_date"]


class Institution(models.Model):
	"""A research institution as OpenAlex describes it. Only the OpenAlex fetch creates rows."""

	openalex_id = models.CharField(
		max_length=20, unique=True, help_text="Bare OpenAlex institution ID, e.g. I2801081054."
	)
	ror = models.CharField(
		max_length=20,
		blank=True,
		null=True,
		db_index=True,
		help_text="Bare ROR ID, e.g. 04tnbqb63.",
	)
	name = models.CharField(
		max_length=255, help_text="Overwritten by ID on every fetch, so renames flow through."
	)
	country_code = models.CharField(max_length=2, blank=True)
	type = models.CharField(
		max_length=20, blank=True, help_text="OpenAlex's type: education, healthcare, company, ..."
	)

	def __str__(self):
		return self.name

	class Meta:
		db_table = "institutions"
		ordering = ["name"]


class ArticleAuthorship(models.Model):
	"""Position and affiliation of one author on one article, as OpenAlex describes it.

	Sits beside the ``articles_authors`` many-to-many and doesn't replace it. An article's
	rows are replaced in full each time its OpenAlex record is fetched. A link with no row
	is normal: OpenAlex didn't know the paper, or the name didn't match.
	"""

	class Position(models.TextChoices):
		FIRST = "first", "First"
		MIDDLE = "middle", "Middle"
		LAST = "last", "Last"

	article = models.ForeignKey(
		Articles, on_delete=models.CASCADE, related_name="authorships"
	)
	author = models.ForeignKey(
		Authors, on_delete=models.CASCADE, related_name="authorships"
	)
	position = models.CharField(max_length=6, choices=Position.choices)
	author_index = models.PositiveSmallIntegerField(
		help_text="0-based place in the paper's author list."
	)
	is_corresponding = models.BooleanField(default=False)
	openalex_author_id = models.CharField(
		max_length=20,
		blank=True,
		db_index=True,
		help_text="Bare OpenAlex author ID, e.g. A5086435829.",
	)
	institutions = models.ManyToManyField(
		Institution, blank=True, related_name="authorships"
	)
	raw_affiliation = models.TextField(
		blank=True,
		help_text="The printed affiliation strings, one per line. Can contain email "
				  "addresses: admin only, never serialised.",
	)

	def __str__(self):
		return f"{self.author_id} on {self.article_id} ({self.position})"

	class Meta:
		db_table = "article_authorships"
		constraints = [
			models.UniqueConstraint(
				fields=["article", "author"], name="unique_article_authorship"
			)
		]


class Lab(RecordDatesMixin, models.Model):
	"""A research lab: a senior author (the head) plus the people who repeatedly publish
	with them. Computed by ``rebuild_labs``; a superuser can name, re-head and correct it,
	and those corrections survive every rebuild. Global data, superuser-only in the admin."""

	head = models.OneToOneField(
		Authors,
		on_delete=models.SET_NULL,
		null=True,
		blank=True,
		related_name="headed_lab",
		help_text="Null only after the head's author row was deleted.",
	)
	name = models.CharField(
		max_length=200,
		blank=True,
		help_text="When blank the lab shows as the head's full name followed by 'lab'.",
	)
	institution = models.ForeignKey(
		Institution,
		on_delete=models.SET_NULL,
		null=True,
		blank=True,
		related_name="labs",
	)
	is_manual = models.BooleanField(
		default=False,
		help_text="Set when a superuser creates the lab or edits its name, head or institution. "
				  "A rebuild never renames, re-heads, re-homes or deletes it.",
	)
	needs_review = models.BooleanField(default=False, db_index=True)
	review_reason = models.CharField(max_length=200, blank=True)
	notes = models.TextField(blank=True)
	member_count = models.PositiveIntegerField(
		default=0,
		help_text="People with the role member, not counting the head. Duplicate author "
				  "rows of one person count once.",
	)
	core_count = models.PositiveIntegerField(
		default=0,
		help_text="Of the members, those who share an institution with the head. "
				  "Members minus core is external plus unknown.",
	)
	collaborator_count = models.PositiveIntegerField(default=0)
	last_author_articles = models.PositiveIntegerField(
		default=0, help_text="Signal papers the head is last author of."
	)
	computed_at = models.DateTimeField(
		null=True,
		blank=True,
		help_text="When a rebuild last changed this lab's computed data. A rebuild that "
				  "finds nothing new writes nothing, so this stays put.",
	)
	history = HistoricalRecords(
		excluded_fields=["created_at", "updated_at", "created_at_estimated"]
	)

	def __str__(self):
		if self.name:
			return self.name
		if self.head_id:
			return f"{self.head.full_name} lab"
		return f"Lab {self.pk}"

	class Meta:
		db_table = "labs"


class LabMembership(models.Model):
	"""Which lab one author row belongs to. At most one row per author: one current lab."""

	class Role(models.TextChoices):
		HEAD = "head", "Head"
		MEMBER = "member", "Member"
		COLLABORATOR = "collaborator", "Collaborator"

	class Source(models.TextChoices):
		COMPUTED = "computed", "Computed"
		MANUAL = "manual", "Manual"

	author = models.OneToOneField(
		Authors, on_delete=models.CASCADE, related_name="lab_membership"
	)
	lab = models.ForeignKey(
		Lab,
		on_delete=models.CASCADE,
		null=True,
		blank=True,
		related_name="memberships",
		help_text="Null means pinned to no lab, which only a superuser can set.",
	)
	role = models.CharField(max_length=12, choices=Role.choices, default=Role.MEMBER)
	same_institution = models.BooleanField(
		null=True,
		blank=True,
		help_text="True shows as Core, False as External, null as Unknown.",
	)
	source = models.CharField(
		max_length=8, choices=Source.choices, default=Source.COMPUTED
	)
	shared_articles = models.PositiveIntegerField(
		default=0,
		help_text="Papers shared with the head; for a head, their last-author papers.",
	)
	last_shared_year = models.PositiveSmallIntegerField(null=True, blank=True)
	history = HistoricalRecords()

	def __str__(self):
		return f"{self.author_id} in lab {self.lab_id} ({self.role})"

	class Meta:
		db_table = "lab_memberships"
		constraints = [
			models.CheckConstraint(
				condition=models.Q(lab__isnull=False) | models.Q(source="manual"),
				name="labmember_null_lab_manual",
			)
		]


# What a rebuild writes on a lab's topic link. Left out of the link's history, which records
# what people change.
LAB_TOPIC_COMPUTED_FIELDS = [
	"article_count",
	"relevant_count",
	"recent_article_count",
	"latest_article_year",
	"computed_at",
]


class LabTopicLink(models.Model):
	"""A lab's link to a topic, with the counts that rank it. Computed by
	``rebuild_lab_topics``, which keeps a link at 3 or more papers by the lab's head and
	members; a superuser can add or hide one, and rebuilds respect both. Only reads articles."""

	article_count = models.PositiveIntegerField(
		default=0,
		help_text="Distinct papers in this topic with the lab's head or a member as an author.",
	)
	relevant_count = models.PositiveIntegerField(
		default=0,
		help_text="Of those, the papers relevant by a human or by AI (the API rule), per subject.",
	)
	recent_article_count = models.PositiveIntegerField(
		default=0,
		help_text="Of those, the papers dated from the start of the calendar year 4 years ago "
				  "onwards. Ahead-of-print papers dated later count too.",
	)
	latest_article_year = models.PositiveSmallIntegerField(
		null=True, blank=True, help_text="The latest publication year among those papers."
	)
	is_manual = models.BooleanField(
		default=False,
		help_text="A superuser added this link, so it stays below the paper threshold.",
	)
	is_hidden = models.BooleanField(
		default=False,
		help_text="A superuser hid this link. It stays stored, so a rebuild can't bring it back.",
	)
	computed_at = models.DateTimeField(
		null=True,
		blank=True,
		help_text="When a rebuild last changed this link's counts. A rebuild that finds "
				  "nothing new writes nothing, so this stays put.",
	)

	class Meta:
		abstract = True


class LabSubject(LabTopicLink):
	"""A lab's link to a subject."""

	lab = models.ForeignKey(Lab, on_delete=models.CASCADE, related_name="subject_links")
	subject = models.ForeignKey(Subject, on_delete=models.CASCADE, related_name="lab_links")
	history = HistoricalRecords(excluded_fields=LAB_TOPIC_COMPUTED_FIELDS)

	def __str__(self):
		return f"Lab {self.lab_id} in subject {self.subject_id}"

	class Meta:
		db_table = "lab_subjects"
		constraints = [
			models.UniqueConstraint(fields=["lab", "subject"], name="labsubject_unique")
		]
		indexes = [
			models.Index(
				fields=["subject", "-relevant_count", "-article_count"],
				name="labsubject_rank_idx",
			)
		]


class LabCategory(LabTopicLink):
	"""A lab's link to a category."""

	lab = models.ForeignKey(Lab, on_delete=models.CASCADE, related_name="category_links")
	category = models.ForeignKey(
		TeamCategory, on_delete=models.CASCADE, related_name="lab_links"
	)
	history = HistoricalRecords(excluded_fields=LAB_TOPIC_COMPUTED_FIELDS)

	def __str__(self):
		return f"Lab {self.lab_id} in category {self.category_id}"

	class Meta:
		db_table = "lab_categories"
		verbose_name_plural = "lab categories"
		constraints = [
			models.UniqueConstraint(fields=["lab", "category"], name="labcategory_unique")
		]
		indexes = [
			models.Index(
				fields=["category", "-relevant_count", "-article_count"],
				name="labcategory_rank_idx",
			)
		]


class ArticleMeshHeading(models.Model):
	"""One MeSH descriptor on an article, or one descriptor/qualifier pair (the
	MEDLINE flattening). Replaced in full each time the article's record is fetched."""

	article = models.ForeignKey(
		Articles, on_delete=models.CASCADE, related_name="mesh_headings"
	)
	descriptor = models.ForeignKey(
		MeshTerm, on_delete=models.PROTECT, related_name="+"
	)
	qualifier = models.ForeignKey(
		MeshTerm,
		on_delete=models.PROTECT,
		null=True,
		blank=True,
		related_name="+",
		help_text="Empty on the descriptor's own row.",
	)
	major_topic = models.BooleanField(
		default=False,
		help_text="MajorTopicYN of the descriptor on its own row, of the qualifier on a pair row.",
	)
	auto_indexed = models.BooleanField(
		default=False, help_text="Assigned by NLM's indexer without review (AutoHM)."
	)

	def __str__(self):
		if self.qualifier_id:
			return f"{self.descriptor}/{self.qualifier}"
		return str(self.descriptor)

	class Meta:
		db_table = "article_mesh_headings"
		constraints = [
			models.UniqueConstraint(
				fields=["article", "descriptor", "qualifier"],
				name="unique_article_mesh",
				nulls_distinct=False,
			)
		]


class Sponsor(RecordDatesMixin, models.Model):
	"""Canonical trial sponsor entity — see TRIALS-SPONSOR-CANONICALIZATION-PLAN.md.
	Resolved from the raw ``Trials.primary_sponsor`` string via SponsorAlias; never set
	directly on a trial by an importer."""

	name = models.CharField(max_length=500, unique=True)
	slug = models.SlugField(max_length=200, unique=True)
	sponsor_type = models.CharField(
		max_length=20, null=True, blank=True,
		choices=SponsorType.choices, db_index=True,
	)
	# Where sponsor_type came from: "curated" (set via sync_sponsor_seeds/admin, never
	# overwritten automatically), "ctgov" (leadSponsor.class), "ctis" (raw sponsor_type),
	# "rules" (keyword classifier on the name). See _SPONSOR_TYPE_SOURCE_PRIORITY above.
	sponsor_type_source = models.CharField(max_length=10, null=True, blank=True)
	# EMA OMS organisation id ("ORG-100001445"), available for CTIS trials via the public
	# API's retrieve endpoint. Nullable, filled opportunistically; a future enrichment
	# pass can anchor/merge sponsors by it. Not populated by this PR.
	oms_id = models.CharField(max_length=20, null=True, blank=True, unique=True)

	def __str__(self):
		return self.name

	class Meta:
		ordering = ["name"]


class SponsorAlias(models.Model):
	"""One raw spelling variant that resolves to a canonical Sponsor. ``key`` (the
	normalize_sponsor_key() output) is the only lookup index sponsor resolution needs —
	see Trials._resolve_primary_sponsor()."""

	sponsor = models.ForeignKey(Sponsor, related_name="aliases", on_delete=models.CASCADE)
	key = models.CharField(max_length=500, unique=True)
	raw_sample = models.TextField()

	def __str__(self):
		return self.raw_sample


class SponsorMergeCandidateBasis(models.TextChoices):
	SUFFIX_VARIANT = "suffix_variant", "Suffix variant"
	CONTAINMENT = "containment", "Containment"
	# Proposed by hand from the Sponsors list ("Propose as a merge pair").
	MANUAL = "manual", "Proposed by hand"


class SponsorMergeCandidateStatus(models.TextChoices):
	PENDING = "pending", "Pending"
	MERGED = "merged", "Merged"
	DISMISSED = "dismissed", "Dismissed"


class SponsorMergeCandidate(models.Model):
	"""A suggested duplicate pair, generated by find_sponsor_merge_candidates or
	proposed by hand from the Sponsors admin list. Always exactly two sponsors, so a
	review can never fold unrelated sponsors together; merging three variants is two
	pairs that share one sponsor. Dismissals persist so a generated pair never
	reappears (proposing a dismissed pair by hand reopens it).

	sponsor_a/sponsor_b are SET_NULL, not CASCADE: once SponsorMergeCandidateAdmin's
	"Merge" action absorbs one side into the other, that side's Sponsor row is deleted
	— CASCADE would delete this audit row right along with it, losing the "merged"
	record entirely. SET_NULL lets the row survive with the absorbed side's FK cleared;
	absorbed_sponsor_name snapshots that side's name before deletion so the audit trail
	stays readable. A plain (sponsor_a, sponsor_b) unique constraint still guards
	against duplicate *pending* pairs — Postgres never treats a NULL-containing row as
	equal to another, so a nulled-out merged row can never collide with a fresh pair,
	including a second merge into the same surviving target."""

	sponsor_a = models.ForeignKey(
		Sponsor, related_name="+", null=True, blank=True, on_delete=models.SET_NULL
	)
	sponsor_b = models.ForeignKey(
		Sponsor, related_name="+", null=True, blank=True, on_delete=models.SET_NULL
	)
	basis = models.CharField(max_length=20, choices=SponsorMergeCandidateBasis.choices)
	shared_key = models.CharField(max_length=500)  # the fold key / shared prefix
	status = models.CharField(
		max_length=10,
		choices=SponsorMergeCandidateStatus.choices,
		default=SponsorMergeCandidateStatus.PENDING,
	)
	# Snapshot of the absorbed sponsor's name, set by the "Merge" admin action right
	# before merge_sponsors() deletes it — see the SET_NULL note above.
	absorbed_sponsor_name = models.CharField(max_length=500, blank=True, default="")
	created_at = models.DateTimeField(auto_now_add=True)
	decided_at = models.DateTimeField(null=True, blank=True)

	def __str__(self):
		return f"{self.sponsor_a_id} <-> {self.sponsor_b_id} ({self.basis})"

	class Meta:
		constraints = [
			models.UniqueConstraint(
				fields=["sponsor_a", "sponsor_b"], name="unique_sponsor_candidate_pair"
			)
		]


def _unique_sponsor_slug(name: str) -> str:
	"""slugify(name), truncated to 190 chars, with a numeric suffix appended on
	collision (-2, -3, ...). Slug is for URLs/filters only; never parsed back."""
	base = slugify(name)[:190] or "sponsor"
	slug = base
	n = 2
	while Sponsor.objects.filter(slug=slug).exists():
		suffix = f"-{n}"
		slug = f"{base[: 190 - len(suffix)]}{suffix}"
		n += 1
	return slug


def _create_sponsor_for_key(key: str, display: str) -> "SponsorAlias":
	"""First-sight creation of a Sponsor + its SponsorAlias for *key*, used by
	Trials._resolve_primary_sponsor(). Handles two rare races: (a) a concurrent process
	won the same alias key first — re-fetch and reuse its sponsor; (b) *display* collides
	with an existing Sponsor.name under a different key (e.g. two source strings that
	normalize differently but happen to render identically after whitespace collapse) —
	suffix the name/slug deterministically and retry once."""
	try:
		with transaction.atomic():
			sponsor = Sponsor.objects.create(name=display, slug=_unique_sponsor_slug(display))
			return SponsorAlias.objects.create(sponsor=sponsor, key=key, raw_sample=display)
	except IntegrityError:
		existing_alias = SponsorAlias.objects.select_related("sponsor").filter(key=key).first()
		if existing_alias is not None:
			return existing_alias
		suffixed_name = f"{display} ({key[:40]})"[:500]
		try:
			with transaction.atomic():
				sponsor = Sponsor.objects.create(
					name=suffixed_name, slug=_unique_sponsor_slug(suffixed_name)
				)
				return SponsorAlias.objects.create(sponsor=sponsor, key=key, raw_sample=display)
		except IntegrityError:
			# Same rare race hit twice in a row: someone else won this key while we were
			# retrying. Reuse their alias rather than raising — this is the same
			# concurrent-importer scenario the outer except already handles once.
			existing_alias = SponsorAlias.objects.select_related("sponsor").filter(
				key=key
			).first()
			if existing_alias is not None:
				return existing_alias
			raise


def _update_sponsor_type_from_trial(sponsor: "Sponsor", trial: "Trials") -> None:
	"""Derive sponsor_type from this trial's own signals (lead_sponsor_class -> raw
	sponsor_type -> name keyword rules, see map_sponsor_type) and apply it to *sponsor*
	only when sponsor_type_source is not "curated" and the new source's priority is
	equal to or higher than the sponsor's current source. Called on sponsor creation and
	whenever a trial's sponsor resolution changes — never on the save() happy path where
	the trial already resolves to the same sponsor (see Trials._resolve_primary_sponsor)."""
	if sponsor.sponsor_type_source == "curated":
		return
	new_type, new_source = map_sponsor_type(
		trial.lead_sponsor_class, trial.sponsor_type, sponsor.name
	)
	if new_type is None:
		return
	current_priority = _SPONSOR_TYPE_SOURCE_PRIORITY.get(sponsor.sponsor_type_source, -1)
	new_priority = _SPONSOR_TYPE_SOURCE_PRIORITY.get(new_source, -1)
	if new_priority < current_priority:
		return
	if sponsor.sponsor_type == new_type and sponsor.sponsor_type_source == new_source:
		return
	sponsor.sponsor_type = new_type
	sponsor.sponsor_type_source = new_source
	sponsor.save(update_fields=["sponsor_type", "sponsor_type_source", "updated_at"])


class Trials(models.Model):
	trial_id = models.AutoField(primary_key=True)
	# db_index: ordering=discovery_date/title are exposed on the API and were
	# seen driving full table sorts under crawler load
	# (HOUSE-LOAD-SPIKE-PLAN.md P1 item 5).
	discovery_date = models.DateTimeField(blank=True, null=True, db_index=True)
	last_updated = models.DateTimeField(auto_now=True, null=True, db_index=True)
	title = models.TextField(blank=False, null=False, db_index=True)
	summary = models.TextField(blank=True, null=True)

	# Persisted uppercase columns for performant case-insensitive search
	utitle = GeneratedField(
		expression=Upper("title"), output_field=models.TextField(), db_persist=True
	)
	usummary = GeneratedField(
		expression=Upper("summary"), output_field=models.TextField(), db_persist=True
	)

	link = models.URLField(blank=False, null=False, max_length=2000)
	# All known registry URLs for this trial, keyed by registry slug (e.g.
	# {"ctgov": "https://clinicaltrials.gov/study/NCT…", "ctis": "…"}). ``link``
	# holds the canonical one: the first registry URL discovered, kept for good
	# (see gregory.utils.registry_utils.canonical_link) so importers running later
	# can no longer overwrite it.
	links = models.JSONField(
		blank=True,
		null=True,
		help_text='Registry URLs keyed by registry slug; "link" holds the canonical one',
	)
	published_date = models.DateTimeField(blank=True, null=True, db_index=True)
	sources = models.ManyToManyField("Sources", blank=True)
	categories = models.ManyToManyField(
		"TeamCategory", related_name="trials", through="TrialCategoryAssignment"
	)
	identifiers = models.JSONField(blank=True, null=True)
	teams = models.ManyToManyField("Team", related_name="trials")
	subjects = models.ManyToManyField("Subject", related_name="trials")
	history = HistoricalRecords(
		bases=[ApiKeyHistoryMixin],
		m2m_fields=["sources", "teams", "subjects"],
	)

	# WHO Fields
	export_date = models.DateTimeField(null=True, blank=True)
	internal_number = models.CharField(max_length=100, null=True, blank=True)
	last_refreshed_on = models.DateField(null=True, blank=True)
	scientific_title = models.TextField(null=True, blank=True)
	primary_sponsor = models.TextField(null=True, blank=True)
	prospective_registration = models.CharField(max_length=10, null=True, blank=True)
	date_registration = models.DateField(null=True, blank=True)
	source_register = models.CharField(max_length=200, null=True, blank=True)
	recruitment_status = models.CharField(
		max_length=200, null=True, blank=True, db_index=True
	)
	# Canonical recruitment status derived from `recruitment_status` by
	# gregory.utils.trial_field_normalizers. Recomputed on every save() below — never set
	# this directly.
	recruitment_status_normalized = models.CharField(
		max_length=30,
		null=True,
		blank=True,
		choices=TrialRecruitmentStatus.choices,
		db_index=True,
		editable=False,
		help_text="Canonical recruitment status derived from the raw 'recruitment_status' value; recomputed on every save.",
	)
	inclusion_agemin = models.CharField(max_length=100, null=True, blank=True)
	inclusion_agemax = models.CharField(max_length=100, null=True, blank=True)
	# Canonical minimum eligible age in YEARS, derived from `inclusion_agemin` by
	# gregory.utils.trial_field_normalizers. Recomputed on every save() below — never set
	# this directly. Null = no stated lower bound. Months/weeks/days are converted to a
	# fractional year (e.g. "6 Months" -> 0.5).
	inclusion_age_min_years = models.FloatField(
		null=True,
		blank=True,
		editable=False,
		db_index=True,
		help_text="Canonical minimum eligible age in years, derived from 'inclusion_agemin'; recomputed on every save.",
	)
	# Canonical maximum eligible age in YEARS, derived from `inclusion_agemax` by
	# gregory.utils.trial_field_normalizers. Recomputed on every save() below — never set
	# this directly. Null = no stated upper bound.
	inclusion_age_max_years = models.FloatField(
		null=True,
		blank=True,
		editable=False,
		db_index=True,
		help_text="Canonical maximum eligible age in years, derived from 'inclusion_agemax'; recomputed on every save.",
	)
	inclusion_gender = models.CharField(max_length=500, null=True, blank=True)
	# Canonical sex eligibility derived from `inclusion_gender` by
	# gregory.utils.trial_field_normalizers. Recomputed on every save() below — never set
	# this directly. Named for what it holds (sex, not gender identity) — see
	# INCLUSION-GENDER-NORMALIZATION-PLAN.md.
	inclusion_gender_normalized = models.CharField(
		max_length=10,
		null=True,
		blank=True,
		choices=TrialSexEligibility.choices,
		db_index=True,
		editable=False,
		help_text="Canonical sex eligibility (all/female/male) derived from the raw 'inclusion_gender' value; recomputed on every save.",
	)
	date_enrollement = models.DateField(null=True, blank=True)
	# Raw-source completion dates. Unlike results_date_completed (the date results were
	# posted), these are the trial's own primary / overall completion dates; the patent
	# sponsor-timing signal is computed on them.
	primary_completion_date = models.DateField(null=True, blank=True, db_index=True)
	completion_date = models.DateField(null=True, blank=True, db_index=True)
	completion_date_type = models.CharField(
		max_length=10,
		null=True,
		blank=True,
		choices=[("actual", "Actual"), ("estimated", "Estimated")],
		help_text="Whether the completion dates are actual or estimated, as reported by the registry.",
	)
	target_size = models.TextField(null=True, blank=True)
	study_type = models.TextField(null=True, blank=True)
	# Canonical study type derived from `study_type` by
	# gregory.utils.trial_field_normalizers. Recomputed on every save() below — never set
	# this directly.
	study_type_normalized = models.CharField(
		max_length=20,
		null=True,
		blank=True,
		choices=TrialStudyType.choices,
		db_index=True,
		editable=False,
		help_text="Canonical study type derived from the raw 'study_type' value; recomputed on every save.",
	)
	study_design = models.TextField(null=True, blank=True)  # Changed to TextField
	phase = models.TextField(null=True, blank=True)  # Changed to TextField
	# Canonical phase derived from `phase` by gregory.utils.trial_field_normalizers.
	# Recomputed on every save() below — never set this directly.
	phase_normalized = models.CharField(
		max_length=20,
		null=True,
		blank=True,
		choices=TrialPhase.choices,
		db_index=True,
		editable=False,
		help_text="Canonical trial phase derived from the raw 'phase' value; recomputed on every save.",
	)
	countries = models.TextField(null=True, blank=True)
	# Per-source raw countries values, keyed by registry slug (gregory.utils.registry_utils
	# .REGISTRY_DOMAINS, e.g. "ctgov", "ictrp"). Each importer writes only its own key
	# (mirroring Trials.links / registry_utils.merge_links) so two differently-delimited
	# per-source strings are never merged into one. EU CTIS writes its own "ctis" key too —
	# sourced from the retrieve endpoint's `rowCountriesInfo` (feedreader_trials_ctis
	# enrichment hook) — since that is the only source of non-EEA participating countries
	# for CTIS trials; `country_status`/`countries_decision_date` remain EEA-only.
	# `countries` (above) keeps its legacy last-writer-wins behaviour for API compatibility;
	# deprecated in favour of this field plus `trial_countries` below. See
	# docs/trials-multi-source-merge.md.
	countries_by_source = models.JSONField(
		blank=True,
		null=True,
		help_text='Raw countries value per source registry, e.g. {"ctgov": "France, United States", "ictrp": "France;Iran (Islamic Republic of)"}. Deprecated "countries" column keeps last-writer-wins behaviour.',
	)
	# Canonical region slugs derived from the normalized country set (trial_countries) plus
	# any literal region/continent tokens in the raw `countries` text. Recomputed on every
	# save() below via NORMALIZED_TRIAL_FIELDS — never set this directly.
	regions_normalized = models.JSONField(
		blank=True,
		null=True,
		editable=False,
		help_text="Canonical region slugs (africa, asia, europe, north_america, south_america, oceania) derived from the trial's countries; recomputed on every save.",
	)
	contact_firstname = models.TextField(null=True, blank=True)
	contact_lastname = models.TextField(null=True, blank=True)
	contact_address = models.TextField(null=True, blank=True)
	contact_email = models.EmailField(max_length=2000, null=True, blank=True)
	contact_tel = models.TextField(null=True, blank=True)
	contact_affiliation = models.TextField(null=True, blank=True)
	inclusion_criteria = models.TextField(null=True, blank=True)  # Changed to TextField
	exclusion_criteria = models.TextField(null=True, blank=True)  # Changed to TextField
	condition = models.TextField(null=True, blank=True)  # Changed to TextField
	intervention = models.TextField(null=True, blank=True)
	primary_outcome = models.TextField(null=True, blank=True)
	secondary_outcome = models.TextField(null=True, blank=True)
	secondary_id = models.TextField(null=True, blank=True)
	source_support = models.TextField(null=True, blank=True)
	ethics_review_status = models.TextField(null=True, blank=True)
	ethics_review_approval_date = models.DateField(null=True, blank=True)
	ethics_review_contact_name = models.EmailField(
		max_length=1000, null=True, blank=True
	)
	ethics_review_contact_address = models.TextField(null=True, blank=True)
	ethics_review_contact_phone = models.TextField(null=True, blank=True)
	ethics_review_contact_email = models.EmailField(
		max_length=1000, null=True, blank=True
	)
	results_date_completed = models.DateField(null=True, blank=True)
	results_url_link = models.URLField(null=True, blank=True, max_length=2000)
	acronym = models.CharField(max_length=200, null=True, blank=True)
	secondary_sponsor = models.TextField(null=True, blank=True)
	results_yes_no = models.CharField(max_length=10, null=True, blank=True)
	results_ipd_plan = models.CharField(max_length=10, null=True, blank=True)
	results_ipd_description = models.TextField(null=True, blank=True)
	ml_predictions = models.ManyToManyField("MLPredictions", blank=True)

	# Fields for euclinicaltrials.eu data
	therapeutic_areas = models.TextField(null=True, blank=True)
	country_status = models.TextField(null=True, blank=True)
	trial_region = models.CharField(max_length=500, null=True, blank=True)
	results_posted = models.BooleanField(default=False)
	overall_decision_date = models.DateField(null=True, blank=True)
	countries_decision_date = models.JSONField(null=True, blank=True)
	countries_recruitment_date = models.JSONField(
		null=True, blank=True,
		help_text='Per-country recruitment start date from the CTIS retrieve endpoint, '
			'keyed by ISO 3166-1 alpha-2 code, e.g. {"IT": "2026-06-26"}. Mirrors '
			'countries_decision_date.',
	)
	sponsor_type = models.CharField(max_length=500, null=True, blank=True)

	# New field added
	other_records = models.CharField(max_length=200, null=True, blank=True)

	# ClinicalTrials.gov API specific fields
	ctg_detailed_description = models.TextField(
		null=True,
		blank=True,
		help_text="Detailed description from ClinicalTrials.gov API",
	)
	# Verbatim protocolSection.sponsorCollaboratorsModule.leadSponsor.class value from the
	# ClinicalTrials.gov API (INDUSTRY, NIH, FED, OTHER_GOV, INDIV, NETWORK, AMBIG, OTHER,
	# UNKNOWN) — same source-fidelity rule as every other raw column. Feeds sponsor_type
	# derivation via gregory.utils.trial_field_normalizers.map_sponsor_type.
	lead_sponsor_class = models.CharField(max_length=20, null=True, blank=True)

	# Verbatim protocolSection.identificationModule.secondaryIdInfos from the
	# ClinicalTrials.gov API — [{"id", "type", "domain", "link"}, …]. Same
	# source-fidelity rule as lead_sponsor_class. [] = the API was asked and
	# listed none; NULL = never fetched yet (see backfill_trial_secondary_ids_from_ctgov).
	# Feeds identifiers_normalized below — never exposed on the API/MCP directly.
	ctg_secondary_ids = models.JSONField(
		null=True,
		blank=True,
		help_text="Verbatim secondaryIdInfos from ClinicalTrials.gov (id, type, domain, link). [] = none listed; null = not fetched yet.",
	)

	# Canonical registry IDs derived from `identifiers`, `secondary_id` and
	# `ctg_secondary_ids` by gregory.utils.trial_identifiers.normalize_trial_identifiers.
	# Recomputed on every save() below via NORMALIZED_TRIAL_FIELDS — never set this
	# directly. `identifiers` stays the raw per-registry record the importers match on;
	# this is the field to filter/search on. See docs/trials-field-normalization.md.
	identifiers_normalized = ArrayField(
		models.CharField(max_length=64),
		null=True,
		blank=True,
		editable=False,
		help_text='Canonical registry IDs as "type:VALUE", e.g. ["eudract:2021-003034-37", "isrctn:ISRCTN14048364"]. Derived from identifiers, secondary_id and ctg_secondary_ids; recomputed on every save.',
	)

	# Canonical sponsor entity resolved from the raw `primary_sponsor` value via
	# SponsorAlias — recomputed on every save() below, see _resolve_primary_sponsor().
	# Never set this directly. PROTECT: sponsors are only deleted via
	# gregory.utils.sponsor_merge.merge_sponsors(), which repoints trials first — used by
	# the merge_sponsors command, sync_sponsor_seeds' fold path, and
	# recompute_sponsor_alias_keys.
	primary_sponsor_normalized = models.ForeignKey(
		"Sponsor", null=True, blank=True, on_delete=models.PROTECT,
		related_name="trials", editable=False,
		help_text="Canonical sponsor entity resolved from the raw 'primary_sponsor' value; recomputed on every save.",
	)

	def _resolve_primary_sponsor(self):
		"""Resolve primary_sponsor_normalized from the raw `primary_sponsor` string,
		auto-creating a new Sponsor + SponsorAlias on first sight of a key. Mirrors
		sync_trial_countries(), but must run before super().save() since it sets a
		local FK field rather than syncing a related model. See
		TRIALS-SPONSOR-CANONICALIZATION-PLAN.md PR 1 §3."""
		key = normalize_sponsor_key(self.primary_sponsor)
		if key is None:
			self.primary_sponsor_normalized = None
			return

		# Compare against the FK id, not self.primary_sponsor_normalized (dereferencing
		# the descriptor would lazy-load the related Sponsor row on every save of an
		# already-resolved trial — an avoidable extra query on the happy path).
		current_id = self.primary_sponsor_normalized_id
		if current_id is not None and SponsorAlias.objects.filter(
			key=key, sponsor_id=current_id
		).exists():
			return  # already resolved to the right entity — skip writes

		alias = SponsorAlias.objects.select_related("sponsor").filter(key=key).first()
		if alias is None:
			display = re.sub(r"\s+", " ", self.primary_sponsor).strip()[:500]
			alias = _create_sponsor_for_key(key, display)

		self.primary_sponsor_normalized = alias.sponsor
		_update_sponsor_type_from_trial(alias.sponsor, self)

	def save(self, *args, **kwargs):
		# Keep every derived field in lockstep with its raw counterpart(s) on every write path
		# (feedreader_trials, feedreader_trials_ctgov, importWHOXML, TrialSerializer.create/update
		# all go through .create()/.save()). bulk_update bypasses this — the backfill command
		# and the admin "Recompute normalized fields" action handle that explicitly. See
		# gregory.utils.trial_field_normalizers.NORMALIZED_TRIAL_FIELDS for the (raw field(s),
		# derived field, normalizer) registry driving this loop — raw_field_names() normalizes
		# the raw-field slot (a single field name or a tuple, for multi-input fields like
		# regions_normalized) to a tuple either way.
		update_fields = kwargs.get("update_fields")
		extra_update_fields = []
		for raw_fields, derived_field, normalizer in NORMALIZED_TRIAL_FIELDS:
			names = raw_field_names(raw_fields)
			setattr(self, derived_field, normalizer(*(getattr(self, name) for name in names)))
			if (
				update_fields is not None
				and any(name in update_fields for name in names)
				and derived_field not in update_fields
			):
				extra_update_fields.append(derived_field)

		# Sponsor resolution is not in NORMALIZED_TRIAL_FIELDS (it needs DB lookups, not a
		# pure raw->derived mapping) and — unlike that loop — it can have DB side effects
		# (creating a Sponsor/SponsorAlias on first sight of a key). So it is gated by
		# update_fields scope entirely, not just its persistence: a scoped save that
		# doesn't touch primary_sponsor must never create sponsor rows as a side effect of
		# an unrelated update (e.g. backfill_trial_countries' update_fields=["countries",
		# "countries_by_source"], which deliberately avoids writing anything else).
		if update_fields is None or "primary_sponsor" in update_fields:
			self._resolve_primary_sponsor()
			if (
				update_fields is not None
				and "primary_sponsor_normalized" not in update_fields
			):
				extra_update_fields.append("primary_sponsor_normalized")

		if extra_update_fields:
			kwargs["update_fields"] = [*update_fields, *extra_update_fields]
		super().save(*args, **kwargs)
		# The per-country TrialCountry rows need a pk, so this runs after super().save().
		# Recomputes the full per-country row set from the raw country columns and replaces
		# it — see docs/trials-field-normalization.md. bulk_update bypasses save() entirely,
		# so the backfill command and the admin recompute action call
		# sync_trial_countries() explicitly for those paths.
		self.sync_trial_countries()

	def sync_trial_countries(self):
		"""Recompute this trial's TrialCountry rows from its raw country columns and replace
		the existing set (create/update/delete as needed). Called automatically from save();
		call directly after a bulk_update-based write, which bypasses save()."""
		rows = (
			normalize_countries(
				self.countries_by_source,
				self.countries,
				self.country_status,
				self.countries_decision_date,
				self.countries_recruitment_date,
			)
			or []
		)
		by_code = {row["country"]: row for row in rows}
		existing = {str(tc.country): tc for tc in self.trial_countries.all()}

		stale_ids = [tc.pk for code, tc in existing.items() if code not in by_code]
		if stale_ids:
			TrialCountry.objects.filter(pk__in=stale_ids).delete()

		for code, row in by_code.items():
			decision_date = None
			raw_decision_date = row.get("decision_date")
			if raw_decision_date:
				try:
					decision_date = datetime.date.fromisoformat(raw_decision_date)
				except (TypeError, ValueError):
					decision_date = None
			recruitment_start_date = None
			raw_recruitment_start_date = row.get("recruitment_start_date")
			if raw_recruitment_start_date:
				try:
					recruitment_start_date = datetime.date.fromisoformat(
						raw_recruitment_start_date
					)
				except (TypeError, ValueError):
					recruitment_start_date = None
			sources = row.get("sources") or []

			existing_row = existing.get(code)
			if existing_row is None:
				TrialCountry.objects.create(
					trial=self,
					country=code,
					status=row.get("status"),
					status_raw=row.get("status_raw"),
					decision_date=decision_date,
					recruitment_start_date=recruitment_start_date,
					sources=sources,
				)
				continue

			changed = False
			if existing_row.status != row.get("status"):
				existing_row.status = row.get("status")
				changed = True
			if existing_row.status_raw != row.get("status_raw"):
				existing_row.status_raw = row.get("status_raw")
				changed = True
			if existing_row.decision_date != decision_date:
				existing_row.decision_date = decision_date
				changed = True
			if existing_row.recruitment_start_date != recruitment_start_date:
				existing_row.recruitment_start_date = recruitment_start_date
				changed = True
			if existing_row.sources != sources:
				existing_row.sources = sources
				changed = True
			if changed:
				existing_row.save()

	def __str__(self):
		return str(self.trial_id)

	class Meta:
		managed = True
		verbose_name_plural = "trials"
		db_table = "trials"
		constraints = [
			# Partial unique constraints per major registry key.
			# Replacing the old case-insensitive title constraint that caused false
			# merges when two different trials shared the same title.
			# See docs/trials-identity-dedup.md – Phase 1 migration.
			models.UniqueConstraint(
				Upper(KeyTextTransform("nct", "identifiers")),
				condition=Q(identifiers__has_key="nct"),
				name="uniq_trial_nct",
			),
			models.UniqueConstraint(
				Upper(KeyTextTransform("euctr", "identifiers")),
				condition=Q(identifiers__has_key="euctr"),
				name="uniq_trial_euctr",
			),
			models.UniqueConstraint(
				Upper(KeyTextTransform("eudract", "identifiers")),
				condition=Q(identifiers__has_key="eudract"),
				name="uniq_trial_eudract",
			),
			models.UniqueConstraint(
				Upper(KeyTextTransform("ctis", "identifiers")),
				condition=Q(identifiers__has_key="ctis"),
				name="uniq_trial_ctis",
			),
		]
		indexes = [
			# Adopts the index migration 0022 already created as raw SQL
			# (CREATE INDEX idx_trials_discovery_date ...). Same name, so
			# Django's model state now matches reality without rebuilding
			# it -- see migration 0076's SeparateDatabaseAndState.
			models.Index(
				fields=["discovery_date"],
				name="idx_trials_discovery_date",
			),
			# Non-unique index on lower(title) to preserve fast title lookups.
			models.Index(
				Lower("title"),
				name="trials_lower_title_idx",
			),
			# GIN indexes for fast text search on uppercase columns
			GinIndex(
				fields=["utitle"],
				name="trials_utitle_gin_idx",
				opclasses=["gin_trgm_ops"],
			),
			GinIndex(
				fields=["usummary"],
				name="trials_usummary_gin_idx",
				opclasses=["gin_trgm_ops"],
			),
			# Expression index, not a persisted column: TrialFilter.search's
			# scientific_title__icontains compiles to
			# UPPER(scientific_title) LIKE UPPER(...), which Postgres serves from
			# this GIN trigram index as a third BitmapOr branch alongside utitle
			# and usummary above. A GeneratedField column was rejected because
			# simple-history mirrors generated columns onto
			# gregory_historicaltrials (842 MB), which this avoids.
			GinIndex(
				OpClass(Upper("scientific_title"), name="gin_trgm_ops"),
				name="trials_uscititle_gin_idx",
			),
			# Non-partial expression indexes on the registry-identifier keys used by
			# the /trials/ identifier filters (api.filters.TrialFilter). A dedicated
			# non-partial index is needed per key for one of two reasons:
			#  - nct/eudract/euctr/ctis already have a *partial* unique index (the
			#    constraints above), but Postgres won't use a partial index for
			#    `Upper(identifiers->>'key') = …` — it can't prove the index's
			#    `identifiers ? 'key'` predicate;
			#  - euct has no unique constraint at all, so it had no index to begin with.
			# Non-partial indexes keep every branch — and the BitmapOr behind the
			# umbrella ?identifiers= filter — off a seq scan.
			models.Index(
				Upper(KeyTextTransform("nct", "identifiers")), name="trials_unct_idx"
			),
			models.Index(
				Upper(KeyTextTransform("eudract", "identifiers")),
				name="trials_ueudract_idx",
			),
			models.Index(
				Upper(KeyTextTransform("euct", "identifiers")), name="trials_ueuct_idx"
			),
			models.Index(
				Upper(KeyTextTransform("euctr", "identifiers")),
				name="trials_ueuctr_idx",
			),
			models.Index(
				Upper(KeyTextTransform("ctis", "identifiers")), name="trials_uctis_idx"
			),
			# GIN index backing the identifiers_normalized__overlap branch every
			# registry-ID filter falls through to (api.filters.TrialFilter._match_registry_ids).
			# Named "..._ids_norm..." rather than "..._identifiers_norm..." — the latter
			# is 31 characters, one over Django's 30-character index-name limit
			# (models.E034).
			GinIndex(
				fields=["identifiers_normalized"],
				name="trials_ids_norm_gin_idx",
			),
		]


class TrialCountry(models.Model):
	"""Normalized per-country row for a trial — see docs/trials-field-normalization.md.
	Kept in sync with the raw
	`countries`/`countries_by_source`/`country_status`/`countries_decision_date` columns
	by ``Trials.sync_trial_countries()`` (called from ``Trials.save()``; the backfill
	command and admin recompute action call it explicitly for bulk_update paths).
	"""

	trial = models.ForeignKey(
		Trials, related_name="trial_countries", on_delete=models.CASCADE
	)
	country = CountryField()
	# EU CTIS per-country regulatory status (from country_status), same vocabulary as
	# Trials.recruitment_status_normalized. Null for countries only known via a site
	# location (ClinicalTrials.gov) or a WHO ICTRP recruitment-country list.
	status = models.CharField(
		max_length=30,
		null=True,
		blank=True,
		choices=TrialRecruitmentStatus.choices,
	)
	status_raw = models.CharField(max_length=200, null=True, blank=True)
	# EU CTIS per-country decision date (from countries_decision_date). Null for
	# countries not sourced from CTIS.
	decision_date = models.DateField(null=True, blank=True)
	# EU CTIS per-country recruitment start date (from countries_recruitment_date, sourced
	# from the retrieve endpoint's authorizedPartsII[].mscInfo.trialRecruitmentPeriod —
	# earliest date when a country reports more than one period). Null for countries not
	# sourced from CTIS's retrieve enrichment.
	recruitment_start_date = models.DateField(null=True, blank=True)
	# Registry slugs that mentioned this country for this trial, e.g. ["ctgov", "ctis"].
	sources = models.JSONField(default=list, blank=True)

	def __str__(self):
		return f"{self.trial_id}/{self.country}"

	class Meta:
		verbose_name = "trial country"
		verbose_name_plural = "trial countries"
		constraints = [
			models.UniqueConstraint(
				fields=["trial", "country"], name="unique_trial_country"
			)
		]
		indexes = [
			models.Index(fields=["country"], name="trialcountry_country_idx"),
		]


class TrialSite(models.Model):
	"""Per-site row for a trial, sourced from the CTIS retrieve endpoint
	(authorizedPartsII[].trialSites[]) and/or ClinicalTrials.gov's
	contactsLocationsModule.locations[] — see TRIAL-GEOGRAPHY-PLAN.md PR G2.
	Replaced wholesale per-source on each enrichment run (delete only that
	source's rows + bulk_create the new set — gregory.utils.trial_site_sync
	.replace_trial_sites) — no in-place merging, since sites are a small
	per-trial set with no natural update semantics. A trial captured by both
	registries carries both sets side by side, distinguished by `sources`,
	which is why the replace is scoped to one source rather than the whole
	trial. Investigator names are public registry data (CTIS/CTGov both
	publish them); their phone/email are deliberately never stored."""

	trial = models.ForeignKey(Trials, related_name="trial_sites", on_delete=models.CASCADE)
	# Nullable: CTIS requires organisation.name and skips sites without one, but
	# CTGov's facility is occasionally absent — city/coordinates carry the row instead
	# (see ClinicalTrialsGovAPI.extract_sites).
	name = models.CharField(max_length=500, null=True, blank=True)  # organisation.name (CTIS) / facility (CTGov)
	site_type = models.CharField(max_length=200, null=True, blank=True)  # organisation.type label; CTGov has no equivalent, always null
	address = models.TextField(null=True, blank=True)  # address.oneLine; CTGov has no equivalent, always null
	city = models.CharField(max_length=200, null=True, blank=True)
	state = models.CharField(max_length=200, null=True, blank=True)  # CTGov "state"; CTIS leaves null
	postcode = models.CharField(max_length=50, null=True, blank=True)
	country = CountryField(null=True, blank=True)  # address.countryName (CTIS) / country (CTGov), via the name->code helper
	investigator_name = models.CharField(max_length=300, null=True, blank=True)
	# personInfo firstName + " " + lastName (CTIS); CTGov puts PIs in overallOfficials, not per-site, so always null here
	latitude = models.FloatField(null=True, blank=True)  # geoPoint.lat (CTGov only; CTIS has no coordinates)
	longitude = models.FloatField(null=True, blank=True)  # geoPoint.lon (CTGov only; CTIS has no coordinates)
	sources = models.JSONField(default=list, blank=True)  # ["ctis"] or ["ctgov"]

	def __str__(self):
		# name is nullable (CTGov's facility is occasionally absent) — fall back to
		# city, then a generic label, so this never renders "123/None".
		return f"{self.trial_id}/{self.name or self.city or 'site'}"

	class Meta:
		verbose_name = "trial site"
		verbose_name_plural = "trial sites"


class ArticleOrgContent(models.Model):
	"""Per-organisation editorial content for an article.

	Read-only since ``ArticleSiteContent`` replaced it (editorial content is
	per site now); nothing writes to it. Kept until a later release drops it.
	"""

	article = models.ForeignKey(
		Articles,
		on_delete=models.CASCADE,
		related_name="org_contents",
	)
	organization = models.ForeignKey(
		Organization,
		on_delete=models.CASCADE,
		related_name="article_contents",
	)
	takeaways = models.TextField(blank=True, null=True)
	summary_plain_english = models.TextField(blank=True, null=True)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin])

	def __str__(self):
		return f"{self.article_id}/{self.organization_id}"

	class Meta:
		constraints = [
			models.UniqueConstraint(
				fields=["article", "organization"], name="unique_article_org_content"
			)
		]
		verbose_name = "article org content"
		verbose_name_plural = "article org contents"


class ArticleSiteContent(models.Model):
	"""Per-site editorial content for an article.

	Replaces ``ArticleOrgContent`` as the source of ``takeaways`` and
	``summary_plain_english``: two sites of one organisation can carry
	different text for the same article. ``ArticleOrgContent`` is read-only
	after the data migration that copied it here and is dropped in a later
	release.
	"""

	article = models.ForeignKey(
		Articles,
		on_delete=models.CASCADE,
		related_name="site_contents",
	)
	site = models.ForeignKey(
		"sites.Site",
		on_delete=models.CASCADE,
		related_name="article_contents",
	)
	takeaways = models.TextField(blank=True, null=True)
	summary_plain_english = models.TextField(blank=True, null=True)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin, EditorHistoryMixin])

	def __str__(self):
		return f"{self.article_id}/{self.site_id}"

	class Meta:
		constraints = [
			models.UniqueConstraint(
				fields=["article", "site"], name="unique_article_site_content"
			)
		]
		verbose_name = "article site content"
		verbose_name_plural = "article site contents"


class TrialOrgContent(models.Model):
	"""Per-organisation editorial content for a trial."""

	trial = models.ForeignKey(
		Trials,
		on_delete=models.CASCADE,
		related_name="org_contents",
	)
	organization = models.ForeignKey(
		Organization,
		on_delete=models.CASCADE,
		related_name="trial_contents",
	)
	takeaways = models.TextField(blank=True, null=True)
	summary_plain_english = models.TextField(blank=True, null=True)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin])

	def __str__(self):
		return f"{self.trial_id}/{self.organization_id}"

	class Meta:
		constraints = [
			models.UniqueConstraint(
				fields=["trial", "organization"], name="unique_trial_org_content"
			)
		]
		verbose_name = "trial org content"
		verbose_name_plural = "trial org contents"


def get_fernet():
	try:
		secret_key = settings.FERNET_SECRET_KEY
		return Fernet(secret_key)
	except Exception as e:
		raise ValueError(
			"FERNET_SECRET_KEY is not properly configured in settings."
		) from e


class EncryptedTextField(models.TextField):
	"""
	Custom TextField that encrypts data before saving to the database
	and decrypts it when reading from the database.
	"""

	def from_db_value(self, value, expression, connection):
		if value is None:
			return value
		fernet = get_fernet()
		return fernet.decrypt(base64.b64decode(value)).decode()

	def get_prep_value(self, value):
		if value is None:
			return value
		if not isinstance(value, str):
			raise ValueError("Only strings can be encrypted.")
		fernet = get_fernet()
		return base64.b64encode(fernet.encrypt(value.encode())).decode()


POSTMARK_DEFAULT_API_URL = "https://api.postmarkapp.com/email"


class PostmarkCredentialsMixin(models.Model):
	"""
	The Postmark fields a site and an organisation hold in common.

	One Postmark server belongs to one record. A site that shares its
	organisation's server leaves its own token blank.
	"""

	postmark_api_token = EncryptedTextField(
		blank=True,
		null=True,
		help_text=(
			"Postmark server API token. A site's own token is used first, then "
			"its organisation's. With neither, no email is sent."
		),
	)
	postmark_api_url = models.URLField(
		max_length=200,
		blank=True,
		null=True,
		default=POSTMARK_DEFAULT_API_URL,
		help_text="Postmark API URL. Leave blank for Postmark's standard address.",
	)
	postmark_webhook_password = EncryptedTextField(
		blank=True,
		null=True,
		editable=False,
		help_text="Password Postmark sends with this record's webhooks.",
	)

	class Meta:
		abstract = True

	@staticmethod
	def generate_webhook_password():
		return secrets.token_urlsafe(32)

	def clean(self):
		super().clean()
		self._refuse_duplicate_postmark_token()

	def save(self, *args, **kwargs):
		update_fields = kwargs.get("update_fields")
		# A save limited to other columns neither needs a password nor could
		# store one.
		touches_postmark = update_fields is None or bool(
			{"postmark_api_token", "postmark_webhook_password"} & set(update_fields)
		)
		if (
			touches_postmark
			and (self.postmark_api_token or "").strip()
			and not (self.postmark_webhook_password or "").strip()
		):
			self.postmark_webhook_password = self.generate_webhook_password()
			if update_fields is not None:
				kwargs["update_fields"] = set(update_fields) | {
					"postmark_webhook_password"
				}
		super().save(*args, **kwargs)

	def _refuse_duplicate_postmark_token(self):
		token = (self.postmark_api_token or "").strip()
		if not token:
			return
		model = type(self)
		if self.pk is not None:
			stored = (
				model._default_manager.filter(pk=self.pk)
				.values_list("postmark_api_token", flat=True)
				.first()
			)
			# Only a new or changed token is checked, so that duplicates which
			# already exist do not block unrelated edits.
			if (stored or "").strip() == token:
				return

		# Encryption is not deterministic, so the database cannot compare
		# tokens: decrypt and compare here.
		for label in ("sitesettings.CustomSetting", "gregory.OrganizationCredentials"):
			other_model = apps.get_model(label)
			others = other_model._default_manager.all()
			if other_model is model and self.pk is not None:
				others = others.exclude(pk=self.pk)
			for other in others.values_list("postmark_api_token", flat=True):
				if (other or "").strip() == token:
					raise ValidationError(
						{
							"postmark_api_token": (
								"This Postmark token is already in use. Each Postmark "
								"server can be entered only once. A site that shares "
								"its organisation's server leaves this field blank."
							)
						}
					)


class ActiveTeamManager(models.Manager):
	"""Default manager: returns only active (non-soft-deleted) teams."""

	def get_queryset(self):
		return super().get_queryset().filter(is_active=True)


class Team(RecordDatesMixin, models.Model):
	organization = models.ForeignKey(
		Organization, on_delete=models.CASCADE, related_name="teams"
	)
	name = models.CharField(
		max_length=200, help_text="Team name within the organization"
	)
	slug = models.SlugField(unique=True, editable=True)
	is_active = models.BooleanField(
		default=True,
		help_text="Inactive teams are soft-deleted: their data is preserved and can be reassigned to another team.",
		db_index=True,
	)
	api_listed = models.BooleanField(
		default=False,
		help_text=(
			"Whether this team is listed in /teams/. Gates listing only -- "
			"it does not affect access to this team's content, which is "
			"governed entirely by whether its subjects are in a public "
			"site's scope (CustomSetting.scope_subjects + api_public). "
			"Conflating the two would let a metadata switch quietly become "
			"a data-visibility switch. Seeded True at migration time for "
			"every team that owned a subject in a public site's scope; "
			"free to override in either direction afterwards -- e.g. to "
			"hide an internal lab's name from a public listing, or to "
			"credit a partner team that owns no in-scope subjects."
		),
	)

	# Default manager returns only active teams; all_objects returns everything.
	objects = ActiveTeamManager()
	all_objects = models.Manager()

	class Meta:
		constraints = [
			models.UniqueConstraint(
				fields=["organization", "name"], name="unique_organization_team_name"
			)
		]  # Ensure unique team names within each organization

	members = models.ManyToManyField(
		"auth.User",
		blank=True,
		related_name="teams_membership",
		help_text="Users who are members of this team.",
	)

	def __str__(self):
		label = self.name
		if self.organization:
			if self.name.lower() != self.organization.name.lower():
				label = f"{self.name} ({self.organization.name})"
		if not self.is_active:
			label = f"[Inactive] {label}"
		return label

	def refuse_if_leaving_the_sites_its_lists_use(self):
		"""
		A list must send from a site of its team's organisation, so a team
		cannot move to one that does not own the sites its lists use.
		"""
		if self.pk is None:
			return
		# all_objects: soft-deleted teams keep their lists.
		stored = (
			Team.all_objects.filter(pk=self.pk)
			.values_list("organization_id", flat=True)
			.first()
		)
		if stored is None or stored == self.organization_id:
			return
		names = list(
			apps.get_model("subscriptions", "Lists")
			._default_manager.filter(team_id=self.pk)
			.exclude(site__organization_sites__organization_id=self.organization_id)
			.order_by("list_name")
			.values_list("list_name", flat=True)
		)
		if names:
			raise ValidationError(
				"This team cannot move to that organisation: it does not own the "
				f"site used by these email lists: {', '.join(names)}."
			)

	def clean(self):
		super().clean()
		self.refuse_if_leaving_the_sites_its_lists_use()

	def save(self, *args, **kwargs):
		update_fields = kwargs.get("update_fields")
		if update_fields is None or {"organization", "organization_id"} & set(
			update_fields
		):
			self.refuse_if_leaving_the_sites_its_lists_use()
		super().save(*args, **kwargs)

	def delete(self, using=None, keep_parents=False):
		"""Soft-delete: mark as inactive instead of removing from the database."""
		self.is_active = False
		self.save(using=using, update_fields=["is_active", "updated_at"])

	def hard_delete(self, using=None, keep_parents=False):
		"""Physically remove the team row. Only safe once all related objects have been reassigned or removed."""
		super().delete(using=using, keep_parents=keep_parents)


class OrganizationCredentials(PostmarkCredentialsMixin, models.Model):
	organization = models.OneToOneField(
		Organization,
		on_delete=models.CASCADE,
		related_name="credentials",
		help_text="The organization associated with these credentials.",
	)
	orcid_client_id = EncryptedTextField(
		blank=True, null=True, help_text="ORCID Client ID for this organization."
	)
	orcid_client_secret = EncryptedTextField(
		blank=True, null=True, help_text="ORCID Client Secret for this organization."
	)
	epo_ops_consumer_key = EncryptedTextField(
		blank=True,
		null=True,
		help_text="EPO Open Patent Services consumer key for this organization.",
	)
	epo_ops_consumer_secret = EncryptedTextField(
		blank=True,
		null=True,
		help_text="EPO Open Patent Services consumer secret for this organization.",
	)
	ncbi_api_key = EncryptedTextField(
		blank=True,
		null=True,
		help_text="NCBI E-utilities API key for this organization. Without one, PubMed requests run at the shared keyless rate (3 a second).",
	)
	ncbi_email = models.EmailField(
		blank=True,
		null=True,
		help_text="Contact email sent to NCBI with every request. Falls back to the site's admin email.",
	)
	ncbi_tool = models.CharField(
		max_length=50,
		default="gregory-ai",
		help_text="Tool name sent to NCBI. NCBI says it names the software; leave the default unless NCBI asks otherwise.",
	)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	def __str__(self):
		return f"Credentials for Organization: {self.organization.name}"

	class Meta:
		verbose_name = "Organization Credential"
		verbose_name_plural = "Organization Credentials"


class OrganizationSite(models.Model):
	organization = models.ForeignKey(
		Organization,
		on_delete=models.CASCADE,
		related_name="organization_sites",
		help_text="The organization this site belongs to.",
	)
	site = models.ForeignKey(
		"sites.Site",
		on_delete=models.CASCADE,
		related_name="organization_sites",
		help_text=(
			"The Django site associated with this organization. A site "
			"belongs to exactly one organization."
		),
	)
	is_default = models.BooleanField(
		default=False,
		help_text=(
			"Mark this as the default site for the organization. Used as "
			"the fallback when a List has no explicit site "
			"(subscriptions.Lists.save()), and to resolve an organisation's "
			"API keys to one site."
		),
	)

	class Meta:
		verbose_name = "Organization Site"
		verbose_name_plural = "Organization Sites"
		unique_together = [("organization", "site")]
		constraints = [
			models.UniqueConstraint(
				fields=["organization"],
				condition=models.Q(is_default=True),
				name="unique_default_site_per_organization",
			),
			models.UniqueConstraint(
				fields=["site"],
				name="unique_site_organization",
			),
		]

	# A list must send from a site of its own organisation, so a link that
	# lists rely on cannot be removed or changed.
	def _stored_ids(self):
		"""(organization_id, site_id) as currently saved, or None."""
		if self.pk is None:
			return None
		return (
			type(self)
			._default_manager.filter(pk=self.pk)
			.values_list("organization_id", "site_id")
			.first()
		)

	def refuse_if_moving_a_site_in_use(self):
		stored = self._stored_ids()
		if stored is not None and stored != (self.organization_id, self.site_id):
			self.refuse_if_site_in_use()

	def refuse_if_site_in_use(self):
		stored = self._stored_ids()
		if stored is None:
			return
		organization_id, site_id = stored
		names = list(
			apps.get_model("subscriptions", "Lists")
			._default_manager.filter(
				site_id=site_id, team__organization_id=organization_id
			)
			.order_by("list_name")
			.values_list("list_name", flat=True)
		)
		if names:
			raise ValidationError(
				"This site cannot be removed from the organisation or moved while "
				f"its email lists use it: {', '.join(names)}."
			)

	def clean(self):
		super().clean()
		self.refuse_if_moving_a_site_in_use()

	# Model-level guards. Deleting a whole organisation cascades without calling
	# delete(), which is wanted: its lists go with it.
	def save(self, *args, **kwargs):
		update_fields = kwargs.get("update_fields")
		if update_fields is None or {
			"organization",
			"organization_id",
			"site",
			"site_id",
		} & set(update_fields):
			self.refuse_if_moving_a_site_in_use()
		super().save(*args, **kwargs)

	def delete(self, *args, **kwargs):
		self.refuse_if_site_in_use()
		return super().delete(*args, **kwargs)

	def __str__(self):
		default_label = " (default)" if self.is_default else ""
		return f"{self.site.domain}{default_label} — {self.organization.name}"


class OrganizationApiSettings(models.Model):
	"""
	Kept deliberately after the site-scoped API visibility project, which
	moved article/trial/RSS visibility onto CustomSetting.scope_subjects +
	api_public (see SITE-API-VISIBILITY-SPEC.md, "Removing Team.site" and
	its neighbouring sections). make_api_public no longer governs content --
	only this organisation-keyed surface, which was kept
	organisation-keyed on purpose:
	  - gregory.visibility.visible_org_ids()'s anonymous branch, which
	    /organizations/ and every ?team_id=/?organization= scope validation
	    (api/views.py) still read.
	It is org-shaped, not subject-shaped, so an org-level flag is still
	the right unit for it -- this is not a leftover to migrate away.
	Editorial content (?include=editorial) no longer reads it: that follows
	the caller's site, see api/editorial.py.
	"""

	organization = models.OneToOneField(
		Organization,
		on_delete=models.CASCADE,
		related_name="api_settings",
		help_text="Organisation whose API exposure these settings govern.",
	)
	make_api_public = models.BooleanField(
		default=False,
		help_text=(
			"When true, anonymous callers can see this organisation in "
			"/organizations/ and validate ?team_id=/?organization= against it. "
			"Does NOT "
			"govern article/trial/RSS content visibility -- that is "
			"CustomSetting.scope_subjects + api_public on the site(s) this "
			"organisation owns."
		),
	)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	def __str__(self):
		return f"API settings for {self.organization.name}"

	class Meta:
		verbose_name = "Organisation API settings"
		verbose_name_plural = "Organisation API settings"


class TeamMember(OrganizationUser):
	class Meta:
		proxy = True


class MLPredictions(models.Model):
	ALGORITHM_CHOICES = [
		("pubmed_bert", "PubMed BERT"),
		("lgbm_tfidf", "LGBM TF-IDF"),
		("lstm", "LSTM"),
		("unknown", "Unknown"),
	]

	created_date = models.DateTimeField(auto_now_add=True)
	subject = models.ForeignKey(
		"Subject", on_delete=models.CASCADE, related_name="ml_subject_predictions"
	)
	article = models.ForeignKey(
		"Articles",
		on_delete=models.CASCADE,
		null=True,
		related_name="ml_predictions_detail",
	)
	model_version = models.CharField(
		max_length=100,
		null=True,
		blank=True,
		help_text="Version identifier of the ML model used",
	)
	algorithm = models.CharField(
		max_length=20,
		choices=ALGORITHM_CHOICES,
		default="unknown",
		help_text="ML algorithm used for prediction",
	)
	probability_score = models.FloatField(
		null=True,
		blank=True,
		help_text="Probability score from the ML model prediction",
	)
	predicted_relevant = models.BooleanField(
		null=True,
		blank=True,
		help_text="Whether the ML model predicted this article as relevant",
	)

	class Meta:
		constraints = [
			models.UniqueConstraint(
				fields=["article", "subject", "model_version", "algorithm"],
				name="unique_article_subject_prediction",
			)
		]
		indexes = [
			models.Index(
				fields=["article", "subject", "-created_date"],
				name="mlpred_art_subj_date_idx",
			),
		]

	@classmethod
	def get_latest_prediction(cls, article, subject, model_version=None):
		"""
		Get the latest prediction for a given article and subject, optionally filtered by model version.

		Args:
			article: Articles instance or ID
			subject: Subject instance or ID
			model_version: Optional model version string to filter by

		Returns:
			Latest MLPredictions instance or None if no predictions exist
		"""
		query = cls.objects.filter(article=article, subject=subject)

		if model_version:
			query = query.filter(model_version=model_version)

		return query.order_by("-created_date").first()


class ArticleSubjectRelevance(models.Model):
	article = models.ForeignKey(
		Articles, related_name="article_subject_relevances", on_delete=models.CASCADE
	)
	subject = models.ForeignKey("Subject", on_delete=models.CASCADE)
	is_relevant = models.BooleanField(
		null=True,
		blank=True,
		default=None,
		help_text="Indicates if the article is relevant for the subject. NULL means not reviewed.",
	)
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin, EditorHistoryMixin])

	class Meta:
		constraints = [
			models.UniqueConstraint(
				fields=["article", "subject"], name="unique_article_subject_relevance"
			)
		]
		verbose_name_plural = "article subject relevances"

	def __str__(self):
		if self.is_relevant is True:
			relevance_status = "Relevant"
		elif self.is_relevant is False:
			relevance_status = "Not Relevant"
		else:
			relevance_status = "Not Reviewed"
		return f"{self.article.title} - {self.subject.subject_name}: {relevance_status}"


class ArticleTrialReference(models.Model):
	"""
	Represents a relationship between an Article and a Trial, where the Article's summary
	contains an identifier from the Trial's identifiers field.
	"""

	article = models.ForeignKey(
		"Articles", on_delete=models.CASCADE, related_name="trial_references"
	)
	trial = models.ForeignKey(
		"Trials", on_delete=models.CASCADE, related_name="article_references"
	)
	identifier_type = models.CharField(
		max_length=50, help_text="Which identifier was found (e.g., 'nct_id', 'isrctn')"
	)
	identifier_value = models.CharField(
		max_length=100, help_text="The actual identifier value"
	)
	discovered_date = models.DateTimeField(auto_now_add=True)
	SOURCE_AUTO = "auto"
	SOURCE_MANUAL = "manual"
	SOURCE_CHOICES = [
		(SOURCE_AUTO, "Auto-detected"),
		(SOURCE_MANUAL, "Added by an editor"),
	]
	source = models.CharField(
		max_length=10,
		choices=SOURCE_CHOICES,
		default=SOURCE_AUTO,
		help_text="auto: found by detect_trial_references. manual: added by an "
		"editor, with identifier_type 'manual'. Detection never touches manual rows.",
	)
	created_by = models.ForeignKey(
		settings.AUTH_USER_MODEL,
		null=True,
		blank=True,
		on_delete=models.SET_NULL,
		related_name="+",
		help_text="The editor who added a manual link. NULL for auto rows.",
	)
	suppressed = models.BooleanField(
		default=False,
		help_text="Set when an editor unlinks an auto-detected link. The row is "
		"hidden from every read and detect_trial_references leaves it alone, "
		"so the next detection run doesn't recreate the link.",
	)
	confirmed = models.BooleanField(
		default=False,
		help_text="Set when a person vouches for the link: an editor added it, or checked "
		"an auto-detected one. Detection never sets it, and --reset keeps confirmed rows.",
	)
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin, EditorHistoryMixin])

	class Meta:
		constraints = [
			models.UniqueConstraint(
				fields=["article", "trial", "identifier_type"],
				name="unique_article_trial_identifier",
			)
		]
		verbose_name_plural = "article trial references"
		db_table = "article_trial_references"
		indexes = [
			models.Index(fields=["identifier_type", "identifier_value"]),
		]

	def __str__(self):
		return f"Article {self.article.article_id} references Trial {self.trial.trial_id} via {self.identifier_type}"


class PredictionRunLog(models.Model):
	"""
	Logs both training and prediction runs for machine learning models.
	"""

	RUN_TYPE_CHOICES = [("train", "Training"), ("predict", "Prediction")]

	ALGORITHM_CHOICES = [
		("pubmed_bert", "PubMed BERT"),
		("lgbm_tfidf", "LGBM TF-IDF"),
		("lstm", "LSTM"),
		("unknown", "Unknown"),
	]

	team = models.ForeignKey(
		"Team", on_delete=models.CASCADE, related_name="prediction_run_logs"
	)
	subject = models.ForeignKey(
		"Subject", on_delete=models.CASCADE, related_name="prediction_run_logs"
	)
	model_version = models.CharField(
		max_length=100, help_text="Version identifier for the model used"
	)
	algorithm = models.CharField(
		max_length=20,
		choices=ALGORITHM_CHOICES,
		default="unknown",
		help_text="ML algorithm used for the run",
	)
	run_type = models.CharField(
		max_length=10,
		choices=RUN_TYPE_CHOICES,
		help_text="Type of run: training or prediction",
	)
	run_started = models.DateTimeField(
		auto_now_add=True, help_text="When the run was started"
	)
	run_finished = models.DateTimeField(
		null=True, blank=True, help_text="When the run was completed"
	)
	success = models.BooleanField(
		null=True, blank=True, help_text="Whether the run was successful"
	)
	triggered_by = models.CharField(
		max_length=100,
		null=True,
		blank=True,
		help_text="User or system that triggered the run",
	)
	error_message = models.TextField(
		null=True, blank=True, help_text="Error message if the run failed"
	)

	class Meta:
		verbose_name = "Prediction Run Log"
		verbose_name_plural = "Prediction Run Logs"
		indexes = [
			models.Index(fields=["team", "subject", "run_finished"]),
			models.Index(fields=["run_type", "success"]),
		]

	def __str__(self):
		status = (
			"Successful"
			if self.success
			else "Failed"
			if self.success is False
			else "Running"
		)
		return f"{self.get_run_type_display()} run for {self.team} - {self.subject} ({status})"

	@classmethod
	def get_latest_run(cls, team, subject, run_type=None):
		"""
		Get the latest completed run for a team/subject combination.

		Args:
			team: Team instance
			subject: Subject instance
			run_type: Optional filter by run type ('train' or 'predict')

		Returns:
			Latest PredictionRunLog instance or None if no completed runs
		"""
		query = cls.objects.filter(
			team=team, subject=subject, run_finished__isnull=False
		)

		if run_type:
			query = query.filter(run_type=run_type)

		return query.order_by("-run_finished").first()


class Patents(models.Model):
	"""One DOCDB simple patent family. Every published document in the family is a
	PatentPublication child row. Applicants reuse Sponsor so a patent and a trial can
	share the sponsor entity (see PatentApplicant)."""

	patent_id = models.AutoField(primary_key=True)
	# DOCDB simple family id. Nullable only for a future Lens-only record.
	family_id = models.CharField(max_length=20, unique=True, null=True, blank=True)
	title = models.TextField(db_index=True)
	# Named summary (not abstract) to match articles and trials so search, category
	# matching and serializers stay uniform.
	summary = models.TextField(blank=True, null=True)
	# Full claims of the representative publication. OPS has full text only for EP, WO,
	# CA and a few national offices, so US-, CN- or JP-only families have none.
	claims = models.TextField(blank=True, null=True)
	utitle = GeneratedField(
		expression=Upper("title"), output_field=models.TextField(), db_persist=True
	)
	usummary = GeneratedField(
		expression=Upper("summary"), output_field=models.TextField(), db_persist=True
	)
	representative_publication = models.CharField(max_length=32, blank=True, default="")
	link = models.URLField(max_length=2000, blank=True, default="")
	links = models.JSONField(
		blank=True,
		null=True,
		help_text='URLs keyed by source slug (e.g. "espacenet"); "link" holds the canonical one',
	)
	earliest_priority_date = models.DateField(null=True, blank=True, db_index=True)
	earliest_publication_date = models.DateField(null=True, blank=True, db_index=True)
	has_grant = models.BooleanField(
		default=False,
		help_text="True when any member publication has a grant kind code. Heuristic until legal status is fetched.",
	)
	cpc_classes = ArrayField(models.CharField(max_length=40), default=list, blank=True)
	ipc_classes = ArrayField(models.CharField(max_length=40), default=list, blank=True)
	# Raw names as published. Deliberately never linked to Authors.
	inventors = models.JSONField(default=list, blank=True)
	applicants = models.ManyToManyField(
		"Sponsor", through="PatentApplicant", related_name="patents", blank=True
	)
	sources = models.ManyToManyField("Sources", blank=True)
	teams = models.ManyToManyField("Team", related_name="patents", blank=True)
	subjects = models.ManyToManyField("Subject", related_name="patents", blank=True)
	categories = models.ManyToManyField(
		"TeamCategory", related_name="patents", through="PatentCategoryAssignment"
	)
	discovery_date = models.DateTimeField(auto_now_add=True, db_index=True)
	last_updated = models.DateTimeField(auto_now=True, db_index=True)
	# Refresh backoff, same pattern as the article enrichment markers.
	family_next_check = models.DateTimeField(null=True, blank=True)
	family_attempts = models.PositiveSmallIntegerField(default=0)
	history = HistoricalRecords(
		excluded_fields=["utitle", "usummary"],
		bases=[ApiKeyHistoryMixin, EditorHistoryMixin],
		m2m_fields=["sources", "subjects", "teams"],
	)

	def __str__(self):
		return self.title[:80]

	class Meta:
		db_table = "patents"
		ordering = ["-discovery_date"]
		verbose_name = "patent family"
		verbose_name_plural = "patents"
		indexes = [
			GinIndex(
				fields=["utitle"],
				name="patents_utitle_gin_idx",
				opclasses=["gin_trgm_ops"],
			),
			GinIndex(
				fields=["usummary"],
				name="patents_usummary_gin_idx",
				opclasses=["gin_trgm_ops"],
			),
			GinIndex(fields=["cpc_classes"], name="patents_cpc_gin_idx"),
		]


class PatentPublication(models.Model):
	"""One published document (EP4123456A1, WO2023123456A1, US...) in a patent family."""

	patent = models.ForeignKey(
		Patents, on_delete=models.CASCADE, related_name="publications"
	)
	# Canonical DOCDB form. The dedup key across sources.
	publication_number = models.CharField(max_length=32, unique=True)
	country = models.CharField(max_length=4, blank=True, default="")
	doc_number = models.CharField(max_length=32, blank=True, default="")
	kind = models.CharField(max_length=4, blank=True, default="")
	publication_date = models.DateField(null=True, blank=True)
	application_number = models.CharField(max_length=40, null=True, blank=True)
	application_date = models.DateField(null=True, blank=True)
	sources = models.JSONField(default=list, blank=True)  # ["epo_ops"]
	lens_id = models.CharField(max_length=40, null=True, blank=True)

	def __str__(self):
		return self.publication_number

	class Meta:
		db_table = "patent_publications"
		ordering = ["publication_date", "publication_number"]


class PatentApplicant(models.Model):
	"""Through model for Patents.applicants. ``sponsor`` is null for individual
	applicants (the applicant is also a listed inventor), which keeps thousands of
	inventor-applicants out of the sponsor table."""

	patent = models.ForeignKey(
		Patents, on_delete=models.CASCADE, related_name="patent_applicants"
	)
	# PROTECT matches Trials.primary_sponsor_normalized: sponsors are only deleted by
	# merge_sponsors(), which repoints these rows first.
	sponsor = models.ForeignKey(
		"Sponsor",
		on_delete=models.PROTECT,
		null=True,
		blank=True,
		related_name="patent_applications",
	)
	raw_name = models.CharField(max_length=500)
	sequence = models.PositiveSmallIntegerField(default=0)
	is_individual = models.BooleanField(default=False)

	def __str__(self):
		return f"{self.raw_name} ({self.patent_id})"

	class Meta:
		db_table = "patent_applicants"
		ordering = ["patent_id", "sequence"]
		constraints = [
			models.UniqueConstraint(
				fields=["patent", "sequence"], name="uniq_patent_applicant_seq"
			)
		]


class PatentCategoryAssignment(models.Model):
	"""Through model for Patents.categories. See TrialCategoryAssignment."""

	patents = models.ForeignKey(
		Patents, on_delete=models.CASCADE, related_name="category_assignments"
	)
	teamcategory = models.ForeignKey(
		"TeamCategory", on_delete=models.CASCADE, related_name="patent_assignments"
	)
	source = models.CharField(
		max_length=10,
		choices=CategoryAssignmentSource.choices,
		default=CategoryAssignmentSource.MANUAL,
	)
	# Records a person's assignments (admin, an MCP editor). rebuild_categories
	# adds its automatic rows through the related manager, which bulk-writes and
	# records nothing; its removals are ordinary deletes, recorded with no editor.
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin, EditorHistoryMixin])

	def __str__(self):
		return f"{self.patents_id} → {self.teamcategory} ({self.source})"

	class Meta:
		db_table = "patents_team_categories"
		unique_together = (("patents", "teamcategory"),)
		verbose_name = "patent category assignment"


class PatentTrialLink(models.Model):
	"""A patent tied to a clinical trial, either detected or added by an editor.

	``source="auto"`` rows come from detect_patent_trial_links: a sponsor filed a patent
	while one of its trials was running, or shortly after it ended. They always have a
	sponsor, a timing (``during`` or ``after``) and a basis. ``source="manual"`` rows are
	added by an editor, and detection never creates, changes or deletes them. Their
	sponsor, timing and basis are worked out when the link is made and can be NULL (no
	shared sponsor, unknown trial dates, nothing in common). Modelled on
	ArticleTrialReference."""

	SOURCE_AUTO = "auto"
	SOURCE_MANUAL = "manual"
	SOURCE_CHOICES = [
		(SOURCE_AUTO, "Detected by the pipeline"),
		(SOURCE_MANUAL, "Added by an editor"),
	]
	TIMING_BEFORE = "before"
	TIMING_DURING = "during"
	TIMING_AFTER = "after"
	TIMING_CHOICES = [
		(TIMING_BEFORE, "Filed before the trial started"),
		(TIMING_DURING, "Filed during the trial"),
		(TIMING_AFTER, "Filed after the trial ended"),
	]
	BASIS_CATEGORY = "category"
	BASIS_SUBJECT = "subject"
	BASIS_CHOICES = [
		(BASIS_CATEGORY, "Shared team category"),
		(BASIS_SUBJECT, "Shared subject only"),
	]

	patent = models.ForeignKey(
		Patents, on_delete=models.CASCADE, related_name="trial_links"
	)
	trial = models.ForeignKey(
		"Trials", on_delete=models.CASCADE, related_name="patent_links"
	)
	source = models.CharField(
		max_length=10,
		choices=SOURCE_CHOICES,
		default=SOURCE_AUTO,
		db_index=True,
		help_text="Who made the link. Detection never creates, changes or deletes a 'manual' row.",
	)
	created_by = models.ForeignKey(
		settings.AUTH_USER_MODEL,
		null=True,
		blank=True,
		on_delete=models.SET_NULL,
		related_name="+",
		help_text="The editor who added a manual link. NULL for detected links.",
	)
	sponsor = models.ForeignKey(
		"Sponsor", on_delete=models.CASCADE, related_name="patent_trial_links",
		null=True,
		blank=True,
		help_text="The sponsor shared by the patent (as applicant) and the trial. NULL only on a manual link whose patent and trial share no sponsor.",
	)
	timing = models.CharField(
		max_length=10,
		choices=TIMING_CHOICES,
		null=True,
		blank=True,
		help_text="When the patent was first filed against the trial. Detected links are 'during' or 'after'. A manual link is also 'before' when the patent predates the trial, and NULL when the trial's dates are unknown.",
	)
	days_after_completion = models.IntegerField(
		null=True,
		blank=True,
		help_text="For 'after' links: days between the trial's completion and the patent's earliest priority date.",
	)
	days_before_start = models.IntegerField(
		null=True,
		blank=True,
		help_text="For 'before' links: days between the patent's earliest priority date and the trial's start.",
	)
	basis = models.CharField(
		max_length=10,
		choices=BASIS_CHOICES,
		null=True,
		blank=True,
		help_text="'category' when the patent and the trial share a team category (typically the molecule), the strong signal. 'subject' when they share only a subject; noisy for large sponsors. On a manual link NULL means they share neither.",
	)
	suppressed = models.BooleanField(
		default=False,
		help_text="Set when an editor dismissed the link. Detection never recreates or changes a suppressed link.",
	)
	discovered_date = models.DateTimeField(auto_now_add=True, db_index=True)
	# Records an editor's changes: suppressing, restoring, adding and removing a
	# link (admin, an MCP editor). Detection skips history on purpose.
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin, EditorHistoryMixin])

	def __str__(self):
		return f"patent {self.patent_id} / trial {self.trial_id} ({self.timing})"

	class Meta:
		db_table = "patent_trial_links"
		verbose_name = "patent-trial link"
		constraints = [
			models.UniqueConstraint(
				fields=["patent", "trial"], name="unique_patent_trial_link"
			)
		]


class PatentSiteContent(models.Model):
	"""Per-site editorial content for a patent family: the site's own
	``takeaways`` and ``summary_plain_english``, as ``ArticleSiteContent`` is for
	articles. Two sites showing the same family can say different things."""

	patent = models.ForeignKey(
		Patents,
		on_delete=models.CASCADE,
		related_name="site_contents",
	)
	site = models.ForeignKey(
		"sites.Site",
		on_delete=models.CASCADE,
		related_name="patent_contents",
	)
	takeaways = models.TextField(blank=True, null=True)
	summary_plain_english = models.TextField(blank=True, null=True)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin, EditorHistoryMixin])

	def __str__(self):
		return f"{self.patent_id}/{self.site_id}"

	class Meta:
		db_table = "patent_site_content"
		constraints = [
			models.UniqueConstraint(
				fields=["patent", "site"], name="unique_patent_site_content"
			)
		]
		verbose_name = "patent site content"
		verbose_name_plural = "patent site contents"


class Medicine(models.Model):
	"""One medicine from a regulator: an EMA centrally authorised human medicine, keyed on
	its EMA product number, or an FDA application (an NDA or a BLA), keyed on its
	application number. ``regulator`` says which; the check constraint
	``medicine_regulator_key`` requires the matching key.

	Global reference data like PublicationType: no organisation, team or subject.
	EMA rows are written by sync_ema_medicines from EMA's public JSON export, FDA rows by
	sync_fda_medicines from Drugs@FDA and the Purple Book; ``grouped_under`` is derived by
	match_medicines. Scoping comes from the categories a medicine is linked to and, for EMA
	rows, the subjects whose EMA areas it matches. Not a row per substance: one substance
	can be several products (an originator, a biosimilar, a refused application), each
	with its own status and dates. The ``ema_*`` columns, the opinion and EC dates and the
	EMA flags stay empty on FDA rows, and the ``fda_*`` columns on EMA rows."""

	regulator = models.CharField(
		max_length=10,
		choices=Regulator.choices,
		default=Regulator.EMA,
		db_index=True,
		help_text="Which regulator's record this is.",
	)
	ema_product_number = models.CharField(
		max_length=32,
		unique=True,
		null=True,
		blank=True,
		help_text="EMA's product number. Set on EMA rows only.",
	)
	fda_application_number = models.CharField(
		max_length=12,
		unique=True,
		null=True,
		blank=True,
		help_text="The FDA application, e.g. NDA022561 or BLA125646. Set on FDA rows only.",
	)
	fda_application_type = models.CharField(
		max_length=4, blank=True, help_text="NDA or BLA. FDA rows only."
	)
	fda_center = models.CharField(
		max_length=4,
		blank=True,
		help_text="The FDA centre that regulates the product: CDER or CBER. FDA rows only.",
	)
	brand_names = ArrayField(
		models.CharField(max_length=255),
		default=list,
		blank=True,
		help_text="Every brand sold under the application, distinct and in product order. FDA rows only; name is these joined with ' / '.",
	)
	fda_original_class = models.CharField(
		max_length=30,
		blank=True,
		help_text="The original submission's class as the FDA gives it, e.g. TYPE 1 (a new molecular entity). FDA rows only.",
	)
	fda_priority_review = models.BooleanField(
		null=True,
		blank=True,
		help_text="Whether the original submission had priority review. Null when the FDA does not say. FDA rows only.",
	)
	interchangeable = models.BooleanField(
		default=False,
		help_text="A biosimilar the FDA licensed as interchangeable (Purple Book 351(k) Interchangeable).",
	)
	fda_pharm_classes = ArrayField(
		models.CharField(max_length=255),
		default=list,
		blank=True,
		help_text="Every openFDA established pharmacologic class, e.g. 'CD20-directed Cytolytic Antibody [EPC]'. The diagnostic rule reads the whole list. FDA rows only.",
	)
	label_indications = models.JSONField(
		default=list,
		blank=True,
		help_text="The indications of each DailyMed label on the application: [{setid, version, title, published, indication}]. FDA rows only.",
	)
	label_checked_at = models.DateTimeField(
		null=True,
		blank=True,
		help_text="The last time DailyMed was asked about this application. FDA rows only.",
	)
	name = models.CharField(max_length=255)
	inn = models.CharField(
		max_length=500,
		blank=True,
		help_text="International non-proprietary name, as the regulator publishes it. Empty for some EMA products. On FDA rows, the ingredient names joined with '; '.",
	)
	active_substance = models.TextField(blank=True)
	substances = ArrayField(
		models.CharField(max_length=255),
		default=list,
		blank=True,
		help_text="Lowercased substances. EMA rows: split on ';', from the INN or, when that is empty, the active substance. FDA rows: the ingredient names, with the FDA's four-letter suffix removed.",
	)
	substance_key = models.CharField(
		max_length=500,
		blank=True,
		db_index=True,
		help_text="Groups one drug's records across regulators: the substances with the salt removed (fingolimod hydrochloride -> fingolimod) and delivery enzymes dropped, sorted and joined with '+'. A record with no substances has 'medicine-<id>'. Computed by gregory.utils.substance_key; refresh_substance_keys keeps it current.",
	)
	is_combination = models.BooleanField(default=False)
	status = models.CharField(
		max_length=50,
		db_index=True,
		help_text="The regulator's wording, kept as published: new values must not break the import. FDA rows: Approved, Tentatively approved, Discontinued or Revoked.",
	)
	opinion_status = models.CharField(
		max_length=20,
		blank=True,
		help_text="Positive or Negative while the medicine is at the opinion stage; EMA clears it once the EC decides.",
	)
	therapeutic_areas = ArrayField(
		models.CharField(max_length=255), default=list, blank=True
	)
	atc_code = models.CharField(max_length=20, blank=True)
	pharmacotherapeutic_group = models.CharField(max_length=255, blank=True)
	indication = models.TextField(blank=True)
	holder = models.CharField(max_length=255, blank=True)
	advanced_therapy = models.BooleanField(default=False)
	orphan_medicine = models.BooleanField(default=False)
	conditional_approval = models.BooleanField(default=False)
	exceptional_circumstances = models.BooleanField(default=False)
	prime_priority_medicine = models.BooleanField(default=False)
	accelerated_assessment = models.BooleanField(default=False)
	additional_monitoring = models.BooleanField(default=False)
	biosimilar = models.BooleanField(default=False)
	generic = models.BooleanField(default=False)
	patient_safety = models.BooleanField(default=False)
	rolling_review_start_date = models.DateField(null=True, blank=True)
	evaluation_start_date = models.DateField(null=True, blank=True)
	opinion_date = models.DateField(null=True, blank=True, help_text="CHMP opinion.")
	authorisation_date = models.DateField(
		null=True,
		blank=True,
		db_index=True,
		help_text="The first approval. FDA rows: the original approval, or for a CBER biologic the earliest approval date among its original rows.",
	)
	latest_ec_decision_date = models.DateField(
		null=True,
		blank=True,
		verbose_name="latest EC decision",
		help_text="The latest European Commission decision, usually a variation. Not the approval date.",
	)
	refusal_date = models.DateField(null=True, blank=True)
	application_withdrawal_date = models.DateField(null=True, blank=True)
	suspension_date = models.DateField(null=True, blank=True)
	end_date = models.DateField(
		null=True,
		blank=True,
		help_text="Withdrawn, expired, revoked or lapsed; the status says which.",
	)
	latest_procedure = models.CharField(max_length=50, blank=True)
	revision_number = models.PositiveIntegerField(null=True, blank=True)
	ema_first_published = models.DateField(null=True, blank=True)
	ema_last_updated = models.DateField(null=True, blank=True)
	url = models.URLField(
		max_length=500,
		blank=True,
		help_text="The EPAR page on ema.europa.eu, or the Drugs@FDA overview page (a CBER biologic: its DailyMed label once there is one).",
	)
	raw = models.JSONField(
		default=dict,
		blank=True,
		help_text="The regulator's whole record (an EMA export row, a Drugs@FDA application, or a BLA's Purple Book rows), so a parsing fix can be re-applied without downloading again.",
	)
	raw_digest = models.CharField(
		max_length=64,
		blank=True,
		help_text="sha256 of raw as canonical JSON, set by the FDA syncs. They compare it instead of loading raw. FDA rows only.",
	)
	in_latest_export = models.BooleanField(
		default=True,
		help_text="False when the latest sync no longer found the product in the regulator's file. Rows are never deleted.",
	)
	first_seen_at = models.DateTimeField(auto_now_add=True)
	last_synced_at = models.DateTimeField(
		default=timezone.now,
		help_text="When a sync last created or changed this row. Unchanged rows are not rewritten.",
	)
	categories = models.ManyToManyField(
		"TeamCategory",
		through="MedicineCategoryAssignment",
		related_name="medicines",
		blank=True,
	)
	grouped_under = models.ForeignKey(
		"self",
		null=True,
		blank=True,
		on_delete=models.SET_NULL,
		related_name="grouped_products",
		help_text="The lead product of this product's group: same substances and the same indication. Set by match_medicines.",
	)

	def __str__(self):
		key = self.fda_application_number if self.regulator == Regulator.FDA else self.ema_product_number
		return f"{self.name} ({key})"

	class Meta:
		db_table = "medicines"
		ordering = ["name"]
		indexes = [
			GinIndex(fields=["substances"], name="medicines_substances_gin"),
		]
		constraints = [
			models.CheckConstraint(
				condition=(
					Q(regulator="ema", ema_product_number__isnull=False)
					| Q(regulator="fda", fda_application_number__isnull=False)
				),
				name="medicine_regulator_key",
			),
		]


class MedicineEvent(models.Model):
	"""One change in a medicine's regulatory life: an opinion, an authorisation, a new
	EC decision, a withdrawal, an FDA approval. ``reconstructed`` events come from the
	regulator's dates (EMA's date fields, the FDA's submission dates); ``observed`` events
	come from a difference between two syncs."""

	class Kind(models.TextChoices):
		ROLLING_REVIEW_STARTED = "rolling_review_started", "Rolling review started"
		EVALUATION_STARTED = "evaluation_started", "Evaluation started"
		OPINION_POSITIVE = "opinion_positive", "CHMP positive opinion"
		OPINION_NEGATIVE = "opinion_negative", "CHMP negative opinion"
		# EMA clears opinion_status once the EC decides, so an opinion that ended
		# in neither an authorisation nor a refusal has no outcome we can state.
		OPINION_ADOPTED = "opinion_adopted", "CHMP opinion adopted"
		AUTHORISED = "authorised", "Authorised"
		EC_DECISION = "ec_decision", "European Commission decision"
		INDICATION_CHANGED = "indication_changed", "Indication changed"
		REFUSED = "refused", "Refused"
		APPLICATION_WITHDRAWN = "application_withdrawn", "Application withdrawn"
		SUSPENDED = "suspended", "Suspended"
		ENDED = "ended", "Authorisation ended"
		STATUS_CHANGED = "status_changed", "Status changed"
		FDA_APPROVED = "fda_approved", "FDA approved"
		FDA_TENTATIVE_APPROVAL = "fda_tentative_approval", "FDA tentative approval"
		FDA_EFFICACY_SUPPLEMENT = "fda_efficacy_supplement", "FDA efficacy supplement approved"
		FDA_DISCONTINUED = "fda_discontinued", "Discontinued in the US"
		FDA_REVOKED = "fda_revoked", "US licence revoked"

	# The event as a reader's sentence ("Authorised in the EU"), where Kind's labels
	# are for the admin. One dict, shared by the RSS feeds and the API, so a kind is
	# never worded two ways.
	IN_WORDS = {
		Kind.ROLLING_REVIEW_STARTED: "Rolling review started",
		Kind.EVALUATION_STARTED: "EMA evaluation started",
		Kind.OPINION_POSITIVE: "CHMP positive opinion",
		Kind.OPINION_NEGATIVE: "CHMP negative opinion",
		Kind.OPINION_ADOPTED: "CHMP opinion adopted",
		Kind.AUTHORISED: "Authorised in the EU",
		Kind.EC_DECISION: "New European Commission decision",
		Kind.INDICATION_CHANGED: "Indication changed",
		Kind.REFUSED: "Authorisation refused",
		Kind.APPLICATION_WITHDRAWN: "Application withdrawn",
		Kind.SUSPENDED: "Authorisation suspended",
		Kind.ENDED: "Authorisation ended",
		Kind.STATUS_CHANGED: "Status changed",
		Kind.FDA_APPROVED: "Approved by the FDA",
		Kind.FDA_TENTATIVE_APPROVAL: "Tentatively approved by the FDA",
		Kind.FDA_EFFICACY_SUPPLEMENT: "FDA approved a new indication or use",
		Kind.FDA_DISCONTINUED: "Discontinued in the US",
		Kind.FDA_REVOKED: "US licence revoked",
	}

	class Basis(models.TextChoices):
		RECONSTRUCTED = "reconstructed", "Reconstructed from the regulator's dates"
		OBSERVED = "observed", "Observed between syncs"

	medicine = models.ForeignKey(
		Medicine, on_delete=models.CASCADE, related_name="events"
	)
	kind = models.CharField(max_length=30, choices=Kind.choices)
	event_date = models.DateField(
		db_index=True,
		help_text="The regulator's date where it gives one, otherwise the day the sync saw the change.",
	)
	basis = models.CharField(max_length=15, choices=Basis.choices)
	from_value = models.TextField(blank=True)
	to_value = models.TextField(blank=True)
	detected_at = models.DateTimeField(auto_now_add=True)

	def __str__(self):
		return f"{self.medicine_id} {self.kind} {self.event_date}"

	@property
	def in_words(self):
		"""The event as a reader's sentence; the raw kind if a new one has no wording yet.

		``ended`` and ``status_changed`` add what the event stored, so a withdrawal reads
		differently from an expiry ("Authorisation ended (Withdrawn)") and a status change
		says from what to what. Without those values the base wording stands.
		"""
		words = self.IN_WORDS.get(self.kind, self.get_kind_display())
		if self.kind == self.Kind.ENDED and self.to_value:
			return f"{words} ({self.to_value})"
		if self.kind == self.Kind.STATUS_CHANGED and self.from_value and self.to_value:
			return f"{words}: {self.from_value} → {self.to_value}"
		return words

	class Meta:
		db_table = "medicine_events"
		ordering = ["-event_date", "-id"]
		constraints = [
			models.UniqueConstraint(
				fields=["medicine", "kind", "event_date"], name="uniq_medicine_event"
			)
		]


class MedicineCategoryAssignment(models.Model):
	"""Through model for Medicine.categories: a medicine filed under a team category.

	``automatic`` rows are written by match_medicines, which re-derives them from the
	category's patterns on every run. An editor who removes one sets ``suppressed``
	instead of deleting it, so the matcher never brings it back; ``manual`` rows are an
	editor's own and skip every matching rule. Modelled on PatentCategoryAssignment and
	PatentTrialLink."""

	medicine = models.ForeignKey(
		Medicine, on_delete=models.CASCADE, related_name="category_assignments"
	)
	teamcategory = models.ForeignKey(
		"TeamCategory", on_delete=models.CASCADE, related_name="medicine_assignments"
	)
	source = models.CharField(
		max_length=10,
		choices=CategoryAssignmentSource.choices,
		default=CategoryAssignmentSource.MANUAL,
	)
	matched_on = models.CharField(
		max_length=255,
		blank=True,
		help_text="The pattern, and the EMA area when the disease check ran, that made the matcher link this medicine.",
	)
	suppressed = models.BooleanField(
		default=False,
		help_text="Set when an editor removed an automatic link. The matcher never recreates, changes or restores a suppressed link.",
	)
	created_at = models.DateTimeField(auto_now_add=True)
	# Records an editor's additions, suppressions and restores (admin, an MCP editor).
	# match_medicines writes its rows with bulk_create and queryset deletes, which record
	# nothing: a pipeline write has no editor, as with rebuild_categories.
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin, EditorHistoryMixin])

	def __str__(self):
		return f"{self.medicine_id} → {self.teamcategory_id} ({self.source})"

	class Meta:
		db_table = "medicines_team_categories"
		verbose_name = "medicine category assignment"
		constraints = [
			models.UniqueConstraint(
				fields=["medicine", "teamcategory"], name="uniq_medicine_category"
			)
		]


class MedicineSubjectLink(models.Model):
	"""A medicine EMA approved for one of a subject's conditions.

	Derived data written by match_medicines from ``Subject.ema_therapeutic_areas``: no
	category is needed. An editor who finds that a medicine doesn't fit the subject sets
	``suppressed`` (the Subject page); the matcher never recreates, changes or restores a
	suppressed link. Editors never add or delete a row, since a deleted row would come back
	on the next run."""

	medicine = models.ForeignKey(
		Medicine, on_delete=models.CASCADE, related_name="subject_links"
	)
	subject = models.ForeignKey(
		"Subject", on_delete=models.CASCADE, related_name="medicine_links"
	)
	matched_on = models.CharField(
		max_length=255,
		blank=True,
		help_text="The subject's EMA therapeutic area that matched this medicine.",
	)
	suppressed = models.BooleanField(
		default=False,
		help_text="Set by an editor when the medicine doesn't fit the subject's condition. The matcher never recreates, changes or restores a suppressed link.",
	)
	created_at = models.DateTimeField(auto_now_add=True)
	# Records the editor who suppressed or restored a link. match_medicines creates rows with
	# bulk_create, which records nothing. It removes them with a queryset delete, which is
	# recorded: the history row names whoever made the request that ran the matcher (a
	# category saved in the admin or the editor API), and nobody for a pipeline run.
	history = HistoricalRecords(bases=[ApiKeyHistoryMixin, EditorHistoryMixin])

	def __str__(self):
		return f"{self.medicine_id} → {self.subject_id}"

	class Meta:
		db_table = "medicines_subjects"
		verbose_name = "medicine subject link"
		constraints = [
			models.UniqueConstraint(
				fields=["medicine", "subject"], name="uniq_medicine_subject"
			)
		]


class EmaSyncState(models.Model):
	"""Single row (pk=1) remembering what the last EMA sync saw, so the next one can
	send ``If-Modified-Since`` and notice a truncated export."""

	last_modified = models.CharField(
		max_length=100, blank=True, help_text="The export's Last-Modified header, as sent."
	)
	last_human_count = models.PositiveIntegerField(default=0)
	last_export_timestamp = models.CharField(max_length=50, blank=True)
	last_run_at = models.DateTimeField(null=True, blank=True)

	def __str__(self):
		return "EMA sync state"

	class Meta:
		db_table = "ema_sync_state"


class FdaSyncState(models.Model):
	"""What the last accepted sync of one FDA file saw, so the next one can send
	``If-Modified-Since`` / ``If-None-Match`` and notice a truncated file. One row per
	``source``: ``drugsfda`` (the Drugs@FDA bulk file) and ``purplebook`` (the monthly
	Purple Book CSV)."""

	class Source(models.TextChoices):
		DRUGSFDA = "drugsfda", "Drugs@FDA"
		PURPLEBOOK = "purplebook", "Purple Book"

	source = models.CharField(max_length=20, unique=True, choices=Source.choices)
	last_modified = models.CharField(
		max_length=100, blank=True, help_text="The file's Last-Modified header, as sent."
	)
	etag = models.CharField(max_length=200, blank=True, help_text="The file's ETag header, as sent.")
	last_count = models.PositiveIntegerField(
		default=0,
		help_text="Drugs@FDA: NDA and BLA applications in the last accepted file. Purple Book: CBER BLAs.",
	)
	source_url = models.URLField(
		max_length=500,
		blank=True,
		help_text="The file the last sync read (the Purple Book file changes every month).",
	)
	last_run_at = models.DateTimeField(null=True, blank=True)

	def __str__(self):
		return f"FDA sync state ({self.source})"

	class Meta:
		db_table = "fda_sync_state"
