from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from tasting_project import models, services


class Command(BaseCommand):
    help = "Set the initial administrator and default time zone."

    def add_arguments(self, parser):
        parser.add_argument("--name", help="Name of an existing profile")
        parser.add_argument("--timezone", help="Default IANA time zone")

    def handle(self, *args, **options):
        if models.SystemConfiguration.objects.filter(pk=1).exists():
            raise CommandError("Initial administrator setup is already complete.")
        name = options["name"] or input("Existing profile name: ").strip()
        timezone = options["timezone"] or input("Default IANA time zone: ").strip()
        try:
            person = models.Person.objects.get(name__iexact=name, is_guest=False)
            services.initialize_administrator(person, timezone)
        except models.Person.DoesNotExist as exc:
            raise CommandError("An existing profile with that name was not found.") from exc
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc
        self.stdout.write(self.style.SUCCESS("Initial administrator configured."))
