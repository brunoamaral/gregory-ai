"""Created and last-changed dates in the admin: the read-only fields on change forms,
the "Last change" line, the History buttons on subjects, categories and labs, and the
Created column and filter on the sources list."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from organizations.models import Organization

from gregory.editor_history import editing_as
from gregory.models import Sources, Sponsor, Subject, Team, TeamCategory
from gregory.tests.test_admin_labs import author, make_lab

User = get_user_model()


class RecordDatesCase(TestCase):
	@classmethod
	def setUpTestData(cls):
		cls.org = Organization.objects.create(name="RD Org", slug="rd-org")
		cls.other_org = Organization.objects.create(name="RD Other", slug="rd-other")
		cls.team = Team.objects.create(organization=cls.org, name="RD Team", slug="rd-team")
		cls.other_team = Team.objects.create(organization=cls.other_org, name="RD Other", slug="rd-other-team")
		cls.subject = Subject.objects.create(subject_name="RD Subject", subject_slug="rd-subject", team=cls.team)
		cls.other_subject = Subject.objects.create(
			subject_name="RD Foreign", subject_slug="rd-foreign", team=cls.other_team
		)
		cls.category = TeamCategory.objects.create(team=cls.team, category_name="RD Cat", category_slug="rd-cat")
		cls.other_category = TeamCategory.objects.create(
			team=cls.other_team, category_name="RD Foreign cat", category_slug="rd-foreign-cat"
		)
		cls.source = Sources.objects.create(
			name="RD Source", source_for="science paper", team=cls.team, subject=cls.subject
		)
		cls.other_source = Sources.objects.create(
			name="RD Foreign src", source_for="science paper", team=cls.other_team, subject=cls.other_subject
		)
		cls.sponsor = Sponsor.objects.create(name="RD Sponsor")
		cls.lab = make_lab(author(1))
		cls.superuser = User.objects.create_superuser("rd-root", "rd-root@example.com", "x")
		cls.staff = User.objects.create_user("rd-staff", "rd-staff@example.com", "x", is_staff=True)
		cls.org.add_user(cls.staff)
		cls.staff.user_permissions.add(
			*Permission.objects.filter(
				content_type__app_label="gregory",
				content_type__model__in=["sources", "subject", "teamcategory"],
			)
		)

	def targets(self):
		return [
			("sources", self.source),
			("subject", self.subject),
			("teamcategory", self.category),
			("lab", self.lab),
			("sponsor", self.sponsor),
			("team", self.team),
		]

	def change(self, name, obj, user=None):
		self.client.force_login(user or self.superuser)
		return self.client.get(reverse(f"admin:gregory_{name}_change", args=[obj.pk]))


class DatesOnFormsTest(RecordDatesCase):
	def test_every_change_form_shows_created_and_last_changed_first(self):
		for name, obj in self.targets():
			with self.subTest(model=name):
				response = self.change(name, obj)
				self.assertEqual(response.status_code, 200)
				fieldsets = response.context["adminform"].fieldsets
				self.assertEqual(fieldsets[0][0], "Record dates")
				self.assertEqual(fieldsets[0][1]["fields"][:2], ("created_display", "updated_display"))
				self.assertContains(response, "Created")
				self.assertContains(response, "Last changed")

	def test_add_forms_do_not_show_them(self):
		self.client.force_login(self.superuser)
		for name, _obj in self.targets():
			with self.subTest(model=name):
				response = self.client.get(reverse(f"admin:gregory_{name}_add"))
				self.assertEqual(response.status_code, 200)
				self.assertNotContains(response, "Record dates")
				self.assertNotContains(response, "created_display")

	def test_a_recorded_date_has_no_estimate_marker(self):
		response = self.change("sources", self.source)
		self.assertContains(response, "Created")
		self.assertNotContains(response, "(estimated)")

	def test_an_estimated_date_is_marked(self):
		when = timezone.now() - timedelta(days=30)
		Sources.objects.filter(pk=self.source.pk).update(created_at=when, created_at_estimated=True)
		response = self.change("sources", self.source)
		self.assertContains(response, "(estimated)")

	def test_the_estimate_note_shows_only_for_estimated_or_missing_dates(self):
		self.assertNotContains(self.change("sources", self.source), "Estimated dates come from")
		Sources.objects.filter(pk=self.source.pk).update(created_at_estimated=True)
		self.assertContains(self.change("sources", self.source), "Estimated dates come from")
		Sources.objects.filter(pk=self.source.pk).update(created_at=None, created_at_estimated=False)
		self.assertContains(self.change("sources", self.source), "Estimated dates come from")

	def test_an_empty_date_reads_not_recorded(self):
		Sponsor.objects.filter(pk=self.sponsor.pk).update(created_at=None, updated_at=None)
		response = self.change("sponsor", self.sponsor)
		self.assertContains(response, "Not recorded", count=2)

	def test_saving_through_the_form_keeps_working(self):
		# The read-only names must not leak into the posted form or the model form.
		response = self.change("team", self.team)
		form = response.context["adminform"].form
		self.assertNotIn("created_display", form.fields)
		self.assertNotIn("created_at", form.fields)


class LastChangeLineTest(RecordDatesCase):
	def last_change(self, obj=None):
		response = self.change("sources", obj or self.source)
		return response.context["adminform"].model_admin.last_change_display(
			response.context["original"]
		)

	def test_a_user_edit_names_the_user(self):
		editor = User.objects.create_user(
			"rd-ana", "ana@example.com", "x", first_name="Ana", last_name="Editor"
		)
		source = Sources.objects.create(name="User edit", source_for="science paper", team=self.team)
		row = source.history.get()
		type(row).objects.filter(pk=row.pk).update(history_user=editor)
		self.client.force_login(self.superuser)
		response = self.client.get(reverse("admin:gregory_sources_change", args=[source.pk]))
		self.assertContains(response, "Ana Editor")
		self.assertContains(response, ">History</a>")

	def test_an_mcp_edit_names_the_editor_and_the_route(self):
		editor = User.objects.create_user("rd-mcp", "mcp@example.com", "x", first_name="Mia", last_name="Mcp")
		with editing_as(editor, "mcp"):
			source = Sources.objects.create(name="Via MCP", source_for="science paper", team=self.team)
		response = self.change("sources", source)
		self.assertContains(response, "Mia Mcp &lt;mcp@example.com&gt;")
		self.assertContains(response, "via MCP")

	def test_an_api_key_edit_names_the_key(self):
		source = Sources.objects.create(name="Via key", source_for="science paper", team=self.team)
		row = source.history.get()
		type(row).objects.filter(pk=row.pk).update(api_access_scheme_label="Radar key", via="api_key")
		response = self.change("sources", source)
		self.assertContains(response, "Radar key")
		self.assertContains(response, "via API key")

	def test_a_system_edit_says_so(self):
		source = Sources.objects.create(name="Pipeline", source_for="science paper", team=self.team)
		response = self.change("sources", source)
		self.assertContains(response, "System (pipeline or import)")

	def test_the_actor_is_escaped(self):
		source = Sources.objects.create(name="Escape", source_for="science paper", team=self.team)
		row = source.history.get()
		type(row).objects.filter(pk=row.pk).update(editor_label="<script>alert(1)</script>")
		response = self.change("sources", source)
		self.assertNotContains(response, "<script>alert(1)</script>")
		self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;")

	def test_the_line_uses_the_latest_history_row(self):
		source = Sources.objects.create(name="Twice", source_for="science paper", team=self.team)
		first = source.history.get()
		type(first).objects.filter(pk=first.pk).update(editor_label="First editor")
		with editing_as(User.objects.create_user("rd-second", "second@example.com", "x"), "admin"):
			source.name = "Twice, renamed"
			source.save()
		response = self.change("sources", source)
		self.assertContains(response, "second@example.com")
		self.assertNotContains(response, "First editor")

	def test_subject_category_and_lab_have_the_line_and_team_and_sponsor_do_not(self):
		for name, obj in self.targets():
			with self.subTest(model=name):
				response = self.change(name, obj)
				has_line = "last_change_display" in response.context["adminform"].fieldsets[0][1]["fields"]
				self.assertEqual(has_line, name in {"sources", "subject", "teamcategory", "lab"})

	def test_no_history_link_without_permission(self):
		# A user with no permission on the sources: the line is built, with no link.
		nobody = User.objects.create_user("rd-nobody", "nobody@example.com", "x", is_staff=True)
		self.org.add_user(nobody)
		response = self.change("sources", self.source)
		ma = response.context["adminform"].model_admin
		request = response.wsgi_request
		request.user = nobody
		obj = Sources.objects.get(pk=self.source.pk)
		obj._record_dates_request = request
		self.assertNotIn("History", str(ma.last_change_display(obj)))
		request.user = self.superuser
		self.assertIn("History", str(ma.last_change_display(obj)))

	def test_one_history_query_for_the_line(self):
		self.client.force_login(self.superuser)
		url = reverse("admin:gregory_subject_change", args=[self.subject.pk])
		with CaptureQueriesContext(connection) as ctx:
			self.client.get(url)
		history_selects = [
			q["sql"] for q in ctx.captured_queries
			if q["sql"].startswith("SELECT") and 'FROM "gregory_historicalsubject"' in q["sql"]
		]
		self.assertEqual(len(history_selects), 1)


class HistoryPagesTest(RecordDatesCase):
	def test_subject_and_category_have_history_pages_for_their_organisation(self):
		self.client.force_login(self.staff)
		for name, obj in [("subject", self.subject), ("teamcategory", self.category)]:
			with self.subTest(model=name):
				response = self.client.get(reverse(f"admin:gregory_{name}_history", args=[obj.pk]))
				self.assertEqual(response.status_code, 200)

	def test_staff_cannot_open_another_organisations_history(self):
		self.client.force_login(self.staff)
		for name, obj in [("subject", self.other_subject), ("teamcategory", self.other_category)]:
			with self.subTest(model=name):
				response = self.client.get(reverse(f"admin:gregory_{name}_history", args=[obj.pk]))
				self.assertIn(response.status_code, (403, 404))

	def test_staff_cannot_open_another_organisations_history_version(self):
		self.client.force_login(self.staff)
		for name, obj in [("subject", self.other_subject), ("teamcategory", self.other_category)]:
			with self.subTest(model=name):
				version = obj.history.first()
				url = reverse(f"admin:gregory_{name}_simple_history", args=[obj.pk, version.pk])
				self.assertIn(self.client.get(url).status_code, (403, 404))

	def test_a_posted_revert_by_staff_is_refused(self):
		self.client.force_login(self.staff)
		self.subject.subject_name = "Changed"
		self.subject.save()
		version = self.subject.history.order_by("history_id").first()
		url = reverse("admin:gregory_subject_simple_history", args=[self.subject.pk, version.pk])
		self.assertEqual(self.client.post(url, {}).status_code, 403)
		self.subject.refresh_from_db()
		self.assertEqual(self.subject.subject_name, "Changed")

	def test_a_posted_category_revert_by_staff_is_refused(self):
		self.client.force_login(self.staff)
		self.category.category_name = "Changed cat"
		self.category.save()
		version = self.category.history.order_by("history_id").first()
		url = reverse("admin:gregory_teamcategory_simple_history", args=[self.category.pk, version.pk])
		self.assertEqual(self.client.post(url, {}).status_code, 403)
		self.category.refresh_from_db()
		self.assertEqual(self.category.category_name, "Changed cat")

	def test_the_lab_history_page_opens_for_a_superuser(self):
		self.client.force_login(self.superuser)
		response = self.client.get(reverse("admin:gregory_lab_history", args=[self.lab.pk]))
		self.assertEqual(response.status_code, 200)

	def test_the_lab_history_page_is_closed_to_staff(self):
		self.client.force_login(self.staff)
		response = self.client.get(reverse("admin:gregory_lab_history", args=[self.lab.pk]))
		self.assertIn(response.status_code, (302, 403, 404))

	def test_lab_mixins_still_apply(self):
		from gregory.admin_labs import LabAdmin
		from simple_history.admin import SimpleHistoryAdmin

		self.assertTrue(issubclass(LabAdmin, SimpleHistoryAdmin))
		response = self.change("lab", self.lab)
		self.assertEqual(response.status_code, 200)

	def test_top_labs_block_still_shows_for_a_superuser(self):
		for name, obj in [("subject", self.subject), ("teamcategory", self.category)]:
			with self.subTest(model=name):
				response = self.change(name, obj)
				titles = [title for title, _ in response.context["adminform"].fieldsets]
				self.assertEqual(titles[0], "Record dates")
				self.assertIn("Top labs", titles)


class SourcesListTest(RecordDatesCase):
	def setUp(self):
		now = timezone.now()
		Sources.objects.filter(pk=self.source.pk).update(created_at=now - timedelta(days=10))
		Sources.objects.filter(pk=self.other_source.pk).update(created_at=now - timedelta(days=100))

	def test_the_created_column_is_shown_and_sorts(self):
		self.client.force_login(self.superuser)
		url = reverse("admin:gregory_sources_changelist")
		response = self.client.get(url, {"o": "-%d" % (list(self.admin_list_display()).index("created_column") + 1)})
		self.assertEqual(response.status_code, 200)
		names = [s.name for s in response.context["cl"].result_list]
		self.assertLess(names.index("RD Source"), names.index("RD Foreign src"))
		response = self.client.get(url, {"o": "%d" % (list(self.admin_list_display()).index("created_column") + 1)})
		names = [s.name for s in response.context["cl"].result_list]
		self.assertLess(names.index("RD Foreign src"), names.index("RD Source"))

	def admin_list_display(self):
		from django.contrib.admin.sites import site

		return site._registry[Sources].list_display

	def test_the_created_filter_narrows_the_list(self):
		self.client.force_login(self.superuser)
		since = (timezone.now() - timedelta(days=30)).date().isoformat()
		response = self.client.get(
			reverse("admin:gregory_sources_changelist"), {"created_at__gte": since}
		)
		self.assertEqual(response.status_code, 200)
		names = [s.name for s in response.context["cl"].result_list]
		self.assertIn("RD Source", names)
		self.assertNotIn("RD Foreign src", names)

	def test_the_filter_is_in_the_sidebar(self):
		self.client.force_login(self.superuser)
		response = self.client.get(reverse("admin:gregory_sources_changelist"))
		self.assertContains(response, "By created")
		self.assertNotContains(response, "By created at")

	def test_the_created_column_costs_no_queries(self):
		# The list's other columns (last content, content count, health) query per row
		# already; the Created column reads a field of the row and adds nothing.
		admin_obj = self.admin_list_display_admin()
		source = Sources.objects.get(pk=self.source.pk)
		with self.assertNumQueries(0):
			admin_obj.created_column(source)

	def admin_list_display_admin(self):
		from django.contrib.admin.sites import site

		return site._registry[Sources]

	def test_changelist_queries_per_row_are_unchanged_by_the_column(self):
		"""Adding rows adds the same queries per row with or without the Created column."""
		admin_obj = self.admin_list_display_admin()
		url = reverse("admin:gregory_sources_changelist")
		self.client.force_login(self.superuser)

		def grow():
			def count():
				with CaptureQueriesContext(connection) as ctx:
					self.assertEqual(self.client.get(url).status_code, 200)
				return len(ctx.captured_queries)

			count()
			before = count()
			for i in range(4):
				Sources.objects.create(
					name=f"Extra {i}", source_for="science paper", team=self.team, subject=self.subject
				)
			return count() - before

		with_column = grow()
		original = admin_obj.list_display
		admin_obj.list_display = [c for c in original if c != "created_column"]
		try:
			without_column = grow()
		finally:
			admin_obj.list_display = original
		self.assertEqual(with_column, without_column)
