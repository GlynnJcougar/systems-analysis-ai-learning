from datetime import date
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from tasting_project import identity, models, services


class PictureTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        override = override_settings(MEDIA_ROOT=self.directory.name)
        override.enable()
        self.addCleanup(override.disable)
        self.host = models.Person.objects.create(name="Host")
        self.member = models.Person.objects.create(name="Member")
        self.host_id = identity.VerifiedIdentity(uuid4(), False, uuid4())
        self.member_id = identity.VerifiedIdentity(uuid4(), False, uuid4())
        models.Identity.objects.create(subject=self.host_id.subject, person=self.host)
        models.Identity.objects.create(subject=self.member_id.subject, person=self.member)
        self.current = self.host_id
        patcher = patch("tasting_project.api.identity.verify_access_token")
        verify = patcher.start()
        verify.side_effect = lambda *args: self.current
        self.addCleanup(patcher.stop)
        self.headers = {"HTTP_AUTHORIZATION": "Bearer one.two.three", "secure": True}
        self.event = services.create_event(
            self.host, title="Event", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        self.beer = services.add_beer(self.event.pk, self.host, name="Beer")

    def png(self):
        stream = BytesIO()
        Image.new("RGB", (2, 2), "red").save(stream, "PNG")
        return SimpleUploadedFile("picture.png", stream.getvalue(), content_type="image/png")

    def test_event_picture_validates_content_and_host_permission(self):
        # S-030, S-038, R-050
        url = reverse("api-event-picture", args=(self.event.pk,))
        self.assertEqual(self.client.post(url, {"picture": self.png()}, **self.headers).status_code, 200)
        response = self.client.get(url, **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertTrue(b"".join(response.streaming_content).startswith(b"\x89PNG"))
        invalid = SimpleUploadedFile("fake.png", b"<script>bad</script>", content_type="image/png")
        self.assertEqual(self.client.post(url, {"picture": invalid}, **self.headers).status_code, 400)
        self.current = self.member_id
        self.assertEqual(self.client.post(url, {"picture": self.png()}, **self.headers).status_code, 403)

    def test_beer_picture_requires_membership_and_changes_revision(self):
        # S-040, S-041, R-050, S-092
        url = reverse("api-beer-picture", args=(self.event.pk, self.beer.pk))
        self.assertEqual(self.client.post(url, {"picture": self.png()}, **self.headers).status_code, 200)
        self.beer.refresh_from_db()
        self.assertEqual(self.beer.revision, 1)
        self.current = self.member_id
        self.assertEqual(self.client.get(url, **self.headers).status_code, 403)
        services.join_event(self.event.pk, self.member)
        response = self.client.get(url, **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(b"".join(response.streaming_content).startswith(b"\x89PNG"))

    def test_profile_picture_only_visible_to_shared_event_members(self):
        # S-015 and S-016
        self.assertEqual(
            self.client.post(reverse("api-profile-picture-upload"), {"picture": self.png()}, **self.headers).status_code,
            200,
        )
        url = reverse("api-profile-picture", args=(self.host.pk,))
        self.current = self.member_id
        self.assertEqual(self.client.get(url, **self.headers).status_code, 403)
        services.join_event(self.event.pk, self.member)
        response = self.client.get(url, **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(b"".join(response.streaming_content).startswith(b"\x89PNG"))
