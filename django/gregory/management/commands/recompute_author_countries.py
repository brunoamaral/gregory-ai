"""
Fill ``Authors.country`` from the OpenAlex affiliations stored in ``ArticleAuthorship``.

Applies the rule in ``gregory.services.author_country`` to every author with at least one
authorship. An author with no country gets the one derived from their three newest papers
that name an institution country, marked ``openalex``. An author whose country already came
from OpenAlex is updated when it changes. A country set by hand, taken from ORCID or of
unknown origin is never changed, and an OpenAlex country is never cleared. Safe to run again:
a second run changes nothing. Makes no OpenAlex requests and adds no author history rows.

Run:
	docker exec gregory python manage.py recompute_author_countries --dry-run
	docker exec gregory python manage.py recompute_author_countries
	docker exec gregory python manage.py recompute_author_countries --author-id 123
"""

from collections import Counter

from django.core.management.base import CommandError

from gregory.management.base import GregoryBaseCommand
from gregory.models import ArticleAuthorship, Authors
from gregory.services.author_country import BATCH_SIZE, recompute_author_countries


class Command(GregoryBaseCommand):
	help = "Fill or refresh author countries from OpenAlex affiliations."

	def add_arguments(self, parser):
		parser.add_argument("--author-id", type=int, help="Recompute this one author only.")
		parser.add_argument(
			"--dry-run",
			action="store_true",
			help="Report how many countries would be filled or updated without writing anything.",
		)

	def handle(self, *args, **options):
		dry_run = options["dry_run"]
		author_id = options["author_id"]
		prefix = "[dry run] " if dry_run else ""

		if author_id is not None:
			author = Authors.objects.filter(pk=author_id).first()
			if author is None:
				raise CommandError(f"No author with ID {author_id}.")
			ids = [author.author_id]
			if author.country and author.country_source != Authors.CountrySource.OPENALEX:
				origin = author.country_source or "unknown origin"
				self.log(
					f"Author {author_id} keeps country {author.country.code} ({origin}); "
					"only an empty or OpenAlex-derived country is ever changed.",
					level=1,
				)
		else:
			ids = sorted(
				ArticleAuthorship.objects.values_list("author_id", flat=True).distinct()
			)

		total = Counter(filled=0, updated=0)
		for start in range(0, len(ids), BATCH_SIZE):
			chunk = ids[start : start + BATCH_SIZE]
			total.update(recompute_author_countries(chunk, dry_run=dry_run))
			self.log(
				f"{prefix}{min(start + BATCH_SIZE, len(ids))}/{len(ids)} authors checked, "
				f"{total['filled']} filled, {total['updated']} updated so far.",
				level=1,
			)
		self.log(
			f"{prefix}{len(ids)} authors checked: {total['filled']} countries filled, "
			f"{total['updated']} updated.",
			level=1,
		)
