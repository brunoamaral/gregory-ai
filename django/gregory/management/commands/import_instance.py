"""
Import another Gregory instance's database into this one.

Its tables must already be in a schema of this database, migrated to this
version. docs/merging-two-instances.md has the whole procedure.

Without --commit nothing is kept: the import runs in full, so every clash and
constraint is found, and is then rolled back.

  docker exec gregory python manage.py import_instance --schema import_src
  docker exec gregory python manage.py import_instance --schema import_src --commit
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, transaction

from gregory.utils.instance_import import ID_MAP, ImportProblem, InstanceImport


class Command(BaseCommand):
	help = (
		"Import another Gregory instance from a schema of this database. "
		"A dry run unless --commit is given."
	)

	def add_arguments(self, parser):
		parser.add_argument(
			"--schema", required=True, help="Schema holding the other instance's tables."
		)
		parser.add_argument(
			"--commit", action="store_true", help="Keep the result. Without it, nothing is saved."
		)

	def handle(self, *args, **options):
		commit = options["commit"]
		try:
			run = InstanceImport(options["schema"])
			with transaction.atomic():
				if commit:
					run.lock_targets()
				report = run.run()
				if commit:
					run.advance_sequences()
				else:
					transaction.set_rollback(True)
		except ImportProblem as exc:
			raise CommandError(str(exc)) from None
		except DatabaseError as exc:
			# Postgres puts the offending row in DETAIL, which can be a person's email.
			first_line = str(exc).strip().splitlines()[0]
			raise CommandError(f"Nothing was imported. The database refused it: {first_line}") from None
		self._print(report, commit)

	def _print(self, report, commit):
		out = self.stdout.write
		out(f"{'Table':<48}{'source':>8}{'copied':>8}{'matched':>9}{'merged':>8}{'left out':>10}{'new id':>8}")
		for r in report.tables:
			out(
				f"{r.table:<48}{r.source:>8}{r.copied:>8}{r.matched:>9}{r.merged:>8}{r.left_out:>10}{r.renumbered:>8}"
			)
		out("\nLeft behind:")
		for table, rows, why in report.skipped:
			out(f"  {table}: {rows} ({why})")
		if report.notes:
			out("\nTo note:")
			for note in report.notes:
				out(self.style.WARNING(f"  {note}"))
		out("\nSites:")
		for domain, old_id, new_id, articles, trials in report.sites:
			out(f"  {domain}: site {old_id} is now site {new_id}, {articles} articles and {trials} trials in scope")
		if report.rewrites:
			out("\nUnsubscribe links in old emails need these lines in nginx, on the old API address only:")
			for line in report.rewrites:
				out(f"  {line}")
			if not commit:
				out("  (the numbers can change until the real import)")
		if commit:
			out(self.style.SUCCESS(f"\nImported. Old and new ids are in {ID_MAP}."))
		else:
			out(self.style.SUCCESS("\nDry run: nothing was saved. Add --commit to keep it."))
