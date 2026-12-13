from django.core.management.base import BaseCommand, CommandError
from django.core.management import call_command

# Steps that run after the standard list, in this order. --skip accepts these names too.
LATER_STEPS = (
	"update_orcid",
	"predict_articles",
	"refresh_article_relevance",
	"rebuild_lab_topics",
	"detect_trial_references",
)


class Command(BaseCommand):
	help = "Runs a list of specified management commands."

	def add_arguments(self, parser):
		parser.add_argument(
			"--categories-days",
			type=int,
			default=30,
			help=(
				"Incremental window in days for rebuild_categories (default: 30). "
				"Categories whose matching configuration changed are fully re-matched regardless."
			),
		)
		parser.add_argument(
			"--full-category-rebuild",
			action="store_true",
			help="Run rebuild_categories over all content instead of the incremental window",
		)
		parser.add_argument(
			"--skip",
			action="append",
			default=[],
			metavar="STEP[,STEP...]",
			help=(
				"Leave out a step, by its command name. Repeat the option or separate names "
				"with commas, e.g. --skip get_takeaways,predict_articles on a server without "
				"the memory to load their models. An unknown name stops the pipeline before "
				"any step runs."
			),
		)

	def handle(self, *args, **options):
		rebuild_kwargs = {}
		if not options.get("full_category_rebuild"):
			rebuild_kwargs["days"] = options.get("categories_days", 30)

		# standard commands to run in the pipeline
		commands_to_run = [
			("feedreader_articles", {}),  # 1. Feedreader. Get articles
			("feedreader_articles_pubmed", {}),  # 1b. PubMed API sources (incremental window)
			("feedreader_trials", {}),  # 2. Feedreader. Get trials
			(
				"feedreader_trials_ctgov",
				{"max_results": 2000},
			),  # 3. ClinicalTrials.gov trials (incremental window; cap is a safety ceiling)
			(
				"feedreader_trials_ctis",
				{"limit": 2000},
			),  # 3b. CTIS public API trials (full result set per source; RSS stays active as fallback)
			(
				"feedreader_patents_ops",
				{"max_families": 500},
			),  # 3c. EPO OPS patents (incremental window; the cap is a safety ceiling for a new or broad source)
			(
				"sync_ema_medicines",
				{},
			),  # 3d. EMA medicines (one conditional download; a 304 costs nothing)
			(
				"sync_fda_medicines",
				{"skip_follow_up": True},
			),  # 3e. FDA medicines: Drugs@FDA and the Purple Book (two conditional downloads; a 304 costs nothing). Its labels and matching run once, at 7c
			(
				"refresh_substance_keys",
				{},
			),  # 3f. Recompute every medicine's substance_key (a change to the salt rules reaches rows the syncs skip as unchanged); writes nothing on an ordinary run
			("find_doi", {}),  # 4. Find missing DOI
			("update_articles_info", {}),  # 5. Find missing data
			("get_authors", {}),  # 6. Find missing authors
			(
				"find_pmids",
				{"days": 30},
			),  # 6a. PMIDs for recent articles with a DOI and no PMID (PubMed's record is applied)
			(
				"refresh_pubmed_records",
				{},
			),  # 6b. PubMed's record (abstract, publication types, MeSH, retractions) for articles with a PMID
			(
				"fetch_openalex_authorships",
				{},
			),  # 6c. Author positions and institutions from OpenAlex, for articles with a DOI and authors
			(
				"merge_author_candidates",
				{"limit": 500},
			),  # 6c-ii. Merge clear-cut duplicate authors (same OpenAlex ID, same name, no conflict), capped per run so the backlog clears over several runs
			(
				"rebuild_labs",
				{},
			),  # 6d. Group authors into labs from the authorships just fetched (writes nothing when nothing changed; refuses to delete over half the labs)
			(
				"rebuild_categories",
				rebuild_kwargs,
			),  # 7. Assign categories (incremental by default; covers patents too)
			(
				"sync_fda_labels",
				{},
			),  # 7c-i. DailyMed labels of the FDA medicines that could belong in a category (after rebuild_categories has taken category edits; a label is downloaded only when its version changed)
			(
				"match_medicines",
				{},
			),  # 7c-ii. Link EMA and FDA medicines to categories (after the labels, which the FDA disease check reads)
			(
				"detect_patent_trial_links",
				{},
			),  # 7b. Sponsor-timing signal over all patents: links follow trials that finish or gain a category
			(
				"get_takeaways",
				{"limit": 50},
			),  # 8. Get takeaways (50 > ~30 new articles/run, so the queue drains)
		]

		steps = [cmd for cmd, _ in commands_to_run] + list(LATER_STEPS)
		skip = {
			name.strip()
			for value in options.get("skip") or []
			for name in value.split(",")
			if name.strip()
		}
		unknown = sorted(skip - set(steps))
		if unknown:
			raise CommandError(
				f"Unknown step for --skip: {', '.join(unknown)}. "
				f"Steps: {', '.join(steps)}"
			)

		# First run all the standard commands
		for cmd, kwargs in commands_to_run:
			if self._skipped(cmd, skip):
				continue
			try:
				self.stdout.write(self.style.SUCCESS(f"Running command: {cmd}"))
				call_command(cmd, **kwargs)
				self.stdout.write(self.style.SUCCESS(f"Finished command: {cmd}"))
			except Exception as e:
				self.stderr.write(
					self.style.ERROR(f"Error running command {cmd}: {str(e)}")
				)
				self.stdout.write(self.style.WARNING(f"Skipping command: {cmd}"))

		# Run update_orcid per organisation — each org uses its own ORCID credentials
		from django.apps import apps
		from gregory.models import OrganizationCredentials

		if not self._skipped("update_orcid", skip):
			Organization = apps.get_model("organizations", "Organization")
			for org in Organization.objects.all().order_by("slug"):
				try:
					creds = org.credentials
				except OrganizationCredentials.DoesNotExist:
					creds = None
				if not creds or not creds.orcid_client_id or not creds.orcid_client_secret:
					self.stdout.write(
						self.style.WARNING(
							f'Skipping update_orcid for organisation "{org.slug}": no ORCID credentials configured.'
						)
					)
					continue
				try:
					self.stdout.write(
						self.style.SUCCESS(
							f"Running update_orcid for organisation: {org.slug}"
						)
					)
					call_command("update_orcid", organization=org.slug)
				except Exception as e:
					self.stderr.write(
						self.style.ERROR(f"Error running update_orcid for {org.slug}: {e}")
					)

		# Now run predict_articles with the --all-teams flag
		if not self._skipped("predict_articles", skip):
			try:
				self.stdout.write(
					self.style.SUCCESS("Running predict_articles with --all-teams flag")
				)
				call_command("predict_articles", all_teams=True)
				self.stdout.write(
					self.style.SUCCESS(
						"Finished running predict_articles with --all-teams flag"
					)
				)
			except Exception as e:
				self.stderr.write(
					self.style.ERROR(f"Error running predict_articles: {str(e)}")
				)

		# Refresh the denormalized relevant flag (predict_articles bulk_creates
		# MLPredictions, which fires no signals, so a full pass is required here)
		if not self._skipped("refresh_article_relevance", skip):
			try:
				self.stdout.write(
					self.style.SUCCESS("Running refresh_article_relevance")
				)
				call_command("refresh_article_relevance")
				self.stdout.write(
					self.style.SUCCESS("Finished running refresh_article_relevance")
				)
			except Exception as e:
				self.stderr.write(
					self.style.ERROR(f"Error running refresh_article_relevance: {str(e)}")
				)

		# Link labs to subjects and categories. This reads memberships, category assignments and
		# relevance, so it follows the steps that settle all three.
		if not self._skipped("rebuild_lab_topics", skip):
			try:
				self.stdout.write(self.style.SUCCESS("Running rebuild_lab_topics"))
				call_command("rebuild_lab_topics")
				self.stdout.write(self.style.SUCCESS("Finished running rebuild_lab_topics"))
			except Exception as e:
				self.stderr.write(
					self.style.ERROR(f"Error running rebuild_lab_topics: {str(e)}")
				)

		# Run detect_trial_references over every article: links must follow
		# trials that change after their articles were found.
		if not self._skipped("detect_trial_references", skip):
			try:
				self.stdout.write(self.style.SUCCESS("Running detect_trial_references"))
				call_command("detect_trial_references")
				self.stdout.write(
					self.style.SUCCESS("Finished running detect_trial_references")
				)
			except Exception as e:
				self.stderr.write(
					self.style.ERROR(f"Error running detect_trial_references: {str(e)}")
				)

		# prune_sent_notifications is deliberately not a step. It deletes the records that
		# stop a digest repeating itself, so its window has to be longer than every list's
		# lookback_days. It has its own cron line: see docs/subscriptions.md.

	def _skipped(self, name, skip):
		if name not in skip:
			return False
		self.stdout.write(self.style.WARNING(f"Skipping command: {name} (--skip)"))
		return True
