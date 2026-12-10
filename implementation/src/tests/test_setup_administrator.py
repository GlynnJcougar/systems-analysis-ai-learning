from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from tasting_project import models


class AdministratorSetupCommandTests(TestCase):
    def test_setup_requires_existing_profile_and_only_runs_once(self):
        # S-018, S-031
        with self.assertRaises(CommandError):
            call_command("setup_administrator", name="Missing", timezone="UTC", stdout=StringIO())
        person = models.Person.objects.create(name="Admin")
        call_command("setup_administrator", name="Admin", timezone="UTC", stdout=StringIO())
        person.refresh_from_db()
        self.assertTrue(person.is_administrator)
        self.assertEqual(models.SystemConfiguration.objects.get(pk=1).timezone, "UTC")
        with self.assertRaises(CommandError):
            call_command("setup_administrator", name="Admin", timezone="UTC", stdout=StringIO())
