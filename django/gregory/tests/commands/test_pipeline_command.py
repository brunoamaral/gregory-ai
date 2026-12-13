import os
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "gregory.tests.test_settings")
django.setup()

from io import StringIO
from unittest.mock import patch, MagicMock
from django.core.management import call_command
from django.test import TestCase


def _make_org_mock(slug, has_creds=True):
	org = MagicMock()
	org.slug = slug
	if has_creds:
		org.credentials.orcid_client_id = "test_id"
		org.credentials.orcid_client_secret = "test_secret"
	else:
		org.credentials  # access raises DoesNotExist below — configure via side_effect
	return org


class PipelineCommandTest(TestCase):
	@patch("gregory.management.commands.pipeline.call_command")
	@patch("django.apps.apps.get_model")
	def test_pipeline_runs_standard_commands_and_per_org_orcid(
		self, mock_get_model, mock_call
	):
		mock_org = MagicMock()
		mock_org.slug = "test-org"
		mock_org.credentials.orcid_client_id = "id"
		mock_org.credentials.orcid_client_secret = "secret"
		mock_org_class = MagicMock()
		mock_org_class.objects.all.return_value.order_by.return_value = [mock_org]
		mock_get_model.return_value = mock_org_class

		out = StringIO()
		call_command("pipeline", stdout=out)

		called_commands = [c[0][0] if c[0] else None for c in mock_call.call_args_list]
		standard = [
			"feedreader_articles",
			"feedreader_articles_pubmed",
			"feedreader_trials",
			"feedreader_trials_ctgov",
			"find_doi",
			"update_articles_info",
			"get_authors",
			"find_pmids",
			"refresh_pubmed_records",
			"rebuild_categories",
			"get_takeaways",
		]
		for cmd in standard:
			self.assertIn(cmd, called_commands)
		self.assertIn("update_orcid", called_commands)
		self.assertIn("predict_articles", called_commands)

	@patch("gregory.management.commands.pipeline.call_command")
	@patch("django.apps.apps.get_model")
	def test_patent_steps_run_in_order(self, mock_get_model, mock_call):
		mock_get_model.return_value.objects.all.return_value.order_by.return_value = []
		call_command("pipeline", stdout=StringIO())

		calls = [(c[0][0], c[1]) for c in mock_call.call_args_list if c[0]]
		names = [name for name, _ in calls]
		self.assertLess(names.index("feedreader_trials_ctis"), names.index("feedreader_patents_ops"))
		self.assertLess(names.index("rebuild_categories"), names.index("detect_patent_trial_links"))
		# 3d: EMA medicines, after the patent importer and before the DOI pass.
		self.assertLess(names.index("feedreader_patents_ops"), names.index("sync_ema_medicines"))
		self.assertLess(names.index("sync_ema_medicines"), names.index("find_doi"))
		self.assertEqual(dict(calls)["sync_ema_medicines"], {})
		# 7c: the FDA labels after the categories are rebuilt, then the matcher that reads them.
		self.assertLess(names.index("rebuild_categories"), names.index("sync_fda_labels"))
		self.assertLess(names.index("sync_fda_labels"), names.index("match_medicines"))
		self.assertEqual(dict(calls)["sync_fda_labels"], {})
		# Step 7c runs the labels and the matcher; 3e must not run them a second time.
		self.assertEqual(dict(calls)["sync_fda_medicines"], {"skip_follow_up": True})
		self.assertEqual(dict(calls)["feedreader_patents_ops"], {"max_families": 500})
		# A full detection pass, not --recent: links must follow trials that change.
		self.assertEqual(dict(calls)["detect_patent_trial_links"], {})

	def test_the_steps_after_predict_articles_run(self):
		"""predict_articles runs for real here. It once ended in sys.exit(0), which ended
		the pipeline too, and tests that replace every step with a mock can't see that."""
		ran = []

		def only_predict_for_real(name, *args, **kwargs):
			ran.append(name)
			if name == "predict_articles":
				call_command(name, *args, stdout=StringIO(), **kwargs)

		out = StringIO()
		with patch(
			"gregory.management.commands.pipeline.call_command",
			side_effect=only_predict_for_real,
		):
			call_command("pipeline", stdout=out, stderr=StringIO())

		self.assertIn("Finished running predict_articles", out.getvalue())
		self.assertEqual(
			ran[ran.index("predict_articles") + 1 :],
			["refresh_article_relevance", "rebuild_lab_topics", "detect_trial_references"],
		)

	@patch("gregory.management.commands.pipeline.call_command")
	def test_sent_notifications_are_not_pruned(self, mock_call):
		call_command("pipeline", stdout=StringIO(), stderr=StringIO())
		names = [c.args[0] for c in mock_call.call_args_list]
		self.assertNotIn("prune_sent_notifications", names)

	@patch("gregory.management.commands.pipeline.call_command")
	@patch("django.apps.apps.get_model")
	def test_pipeline_skips_org_without_orcid_credentials(
		self, mock_get_model, mock_call
	):
		from gregory.models import OrganizationCredentials

		mock_org = MagicMock()
		mock_org.slug = "no-creds-org"
		type(mock_org).credentials = property(
			lambda self: (_ for _ in ()).throw(OrganizationCredentials.DoesNotExist())
		)
		mock_org_class = MagicMock()
		mock_org_class.objects.all.return_value.order_by.return_value = [mock_org]
		mock_get_model.return_value = mock_org_class

		out = StringIO()
		call_command("pipeline", stdout=out)

		called_commands = [c[0][0] if c[0] else None for c in mock_call.call_args_list]
		self.assertNotIn("update_orcid", called_commands)
		self.assertIn("Skipping update_orcid", out.getvalue())

	@patch("gregory.management.commands.pipeline.call_command")
	@patch("django.apps.apps.get_model")
	def test_rebuild_categories_is_incremental_by_default(
		self, mock_get_model, mock_call
	):
		mock_org_class = MagicMock()
		mock_org_class.objects.all.return_value.order_by.return_value = []
		mock_get_model.return_value = mock_org_class

		out = StringIO()
		call_command("pipeline", stdout=out)

		rebuild_calls = [
			c
			for c in mock_call.call_args_list
			if c.args and c.args[0] == "rebuild_categories"
		]
		self.assertEqual(len(rebuild_calls), 1)
		self.assertEqual(rebuild_calls[0].kwargs.get("days"), 30)

	@patch("gregory.management.commands.pipeline.call_command")
	@patch("django.apps.apps.get_model")
	def test_full_category_rebuild_flag_disables_window(
		self, mock_get_model, mock_call
	):
		mock_org_class = MagicMock()
		mock_org_class.objects.all.return_value.order_by.return_value = []
		mock_get_model.return_value = mock_org_class

		out = StringIO()
		call_command("pipeline", "--full-category-rebuild", stdout=out)

		rebuild_calls = [
			c
			for c in mock_call.call_args_list
			if c.args and c.args[0] == "rebuild_categories"
		]
		self.assertEqual(len(rebuild_calls), 1)
		self.assertNotIn("days", rebuild_calls[0].kwargs)

	@patch("gregory.management.commands.pipeline.call_command")
	@patch("django.apps.apps.get_model")
	def test_command_errors_are_logged_and_execution_continues(
		self, mock_get_model, mock_call
	):
		mock_org_class = MagicMock()
		mock_org_class.objects.all.return_value.order_by.return_value = []
		mock_get_model.return_value = mock_org_class

		def side_effect(cmd, *args, **kwargs):
			if cmd == "feedreader_trials":
				raise Exception("boom")

		mock_call.side_effect = side_effect

		out = StringIO()
		err = StringIO()
		call_command("pipeline", stdout=out, stderr=err)
		self.assertIn("Error running command feedreader_trials", err.getvalue())
		called_commands = [c[0][0] if c[0] else None for c in mock_call.call_args_list]
		self.assertIn("detect_trial_references", called_commands)
		# A full scan: no --recent window and no days argument.
		detect_calls = [c for c in mock_call.call_args_list if c[0] and c[0][0] == "detect_trial_references"]
		self.assertEqual(len(detect_calls), 1)
		self.assertEqual(detect_calls[0].args, ("detect_trial_references",))
		self.assertEqual(detect_calls[0].kwargs, {})


class PipelineSkipTest(TestCase):
	"""--skip leaves steps out, e.g. the model-loading ones on a server without the memory."""

	def _run(self, *args):
		out = StringIO()
		with patch("gregory.management.commands.pipeline.call_command") as mock_call, patch(
			"django.apps.apps.get_model"
		) as mock_get_model:
			org = MagicMock()
			org.slug = "test-org"
			org.credentials.orcid_client_id = "id"
			org.credentials.orcid_client_secret = "secret"
			mock_get_model.return_value.objects.all.return_value.order_by.return_value = [org]
			call_command("pipeline", *args, stdout=out, stderr=StringIO())
		return [c.args[0] for c in mock_call.call_args_list], out.getvalue()

	def test_skipped_steps_do_not_run_and_the_rest_do(self):
		names, out = self._run("--skip", "get_takeaways,predict_articles")
		self.assertNotIn("get_takeaways", names)
		self.assertNotIn("predict_articles", names)
		self.assertIn("Skipping command: get_takeaways (--skip)", out)
		self.assertIn("Skipping command: predict_articles (--skip)", out)
		# Every other step still runs, in order.
		self.assertEqual(
			names[names.index("detect_patent_trial_links") :],
			[
				"detect_patent_trial_links",
				"update_orcid",
				"refresh_article_relevance",
				"rebuild_lab_topics",
				"detect_trial_references",
			],
		)
		self.assertIn("feedreader_articles", names)

	def test_skip_can_be_repeated_and_covers_every_later_step(self):
		later = [
			"update_orcid",
			"predict_articles",
			"refresh_article_relevance",
			"rebuild_lab_topics",
			"detect_trial_references",
		]
		args = []
		for name in later:
			args += ["--skip", name]
		names, _ = self._run(*args)
		for name in later:
			self.assertNotIn(name, names)
		self.assertIn("get_takeaways", names)

	def test_without_skip_every_step_runs(self):
		names, out = self._run()
		self.assertIn("get_takeaways", names)
		self.assertIn("predict_articles", names)
		self.assertNotIn("(--skip)", out)

	def test_an_unknown_step_stops_the_pipeline_before_anything_runs(self):
		from django.core.management.base import CommandError

		with patch("gregory.management.commands.pipeline.call_command") as mock_call:
			with self.assertRaisesMessage(CommandError, "Unknown step for --skip: get_takeaway"):
				call_command(
					"pipeline", "--skip", "get_takeaway", stdout=StringIO(), stderr=StringIO()
				)
		mock_call.assert_not_called()
