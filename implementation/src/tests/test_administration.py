from datetime import date

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase

from tasting_project import models, services


class AdministrationTests(TestCase):
    def setUp(self):
        self.admin = models.Person.objects.create(name="Admin")
        self.other = models.Person.objects.create(name="Other")
        services.initialize_administrator(self.admin, "America/Chicago")

    def test_setup_timezone_and_last_administrator(self):
        # S-018, S-031, R-020, R-022
        self.assertEqual(models.SystemConfiguration.objects.get(pk=1).timezone, "America/Chicago")
        with self.assertRaises(ValidationError):
            services.initialize_administrator(self.other, "UTC")
        with self.assertRaises(ValidationError):
            services.set_administrator(self.admin, self.admin.pk, False)
        services.set_administrator(self.admin, self.other.pk, True)
        services.set_administrator(self.admin, self.admin.pk, False)
        self.assertTrue(models.Person.objects.get(pk=self.other.pk).is_administrator)
        self.assertTrue(
            models.AuditEntry.objects.filter(actor=self.admin, action="remove administrator").exists()
        )
        self.other.refresh_from_db()
        services.set_system_timezone(self.other, "UTC")
        self.assertEqual(models.SystemConfiguration.objects.get(pk=1).timezone, "UTC")

    def test_revoked_administrator_cannot_use_stale_person_object(self):
        # R-019, R-020
        services.set_administrator(self.admin, self.other.pk, True)
        self.other.refresh_from_db()
        services.set_administrator(self.other, self.admin.pk, False)
        event = services.create_event(
            self.other, title="Event", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        with self.assertRaises(PermissionDenied):
            services.edit_event(
                event.pk, self.admin, title="Changed", date=date(2026, 12, 1),
                location="Home", timezone_name="UTC",
            )

    def test_admin_can_manage_event_but_cannot_rate_without_membership(self):
        # R-019 and R-022
        event = services.create_event(
            self.other, title="Event", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        services.join_event(event.pk, models.Person.objects.create(name="Participant"))
        first = services.add_beer(event.pk, self.other, name="First")
        services.add_beer(event.pk, self.other, name="Second")
        services.start_event(event.pk, self.admin)
        with self.assertRaises(PermissionDenied):
            services.open_beer(event.pk, self.admin, first.pk)
        self.assertTrue(models.AuditEntry.objects.filter(actor=self.admin, action="start event").exists())
