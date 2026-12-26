"""django-organizations' own pages are off: members are managed in the admin."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from organizations.models import Organization, OrganizationInvitation, OrganizationUser


class OrganizationPagesTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_superuser(
			"admin", "admin@example.com", "x"
		)
		self.client.force_login(self.user)

	def test_the_pages_are_gone(self):
		org = Organization.objects.create(name="Org", slug="org")
		for path in (
			"/accounts/",
			"/accounts/add/",
			f"/accounts/{org.pk}/people/add/",
			"/invitations/1-token/",
		):
			with self.subTest(path=path):
				self.assertEqual(self.client.get(path).status_code, 404)

	def test_the_admin_does_not_link_to_them(self):
		org = Organization.objects.create(name="Org", slug="org")
		member = OrganizationUser.objects.create(organization=org, user=self.user)
		invitation = OrganizationInvitation.objects.create(
			organization=org, invited_by=self.user, invitee=self.user
		)
		for obj in (org, member, invitation):
			with self.subTest(model=obj._meta.model_name):
				url = reverse(
					f"admin:organizations_{obj._meta.model_name}_change", args=[obj.pk]
				)
				page = self.client.get(url)
				self.assertEqual(page.status_code, 200)
				self.assertNotContains(page, "View on site")
