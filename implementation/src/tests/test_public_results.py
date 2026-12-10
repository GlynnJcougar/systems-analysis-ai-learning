from datetime import date

from django.test import TestCase
from django.urls import reverse

from tasting_project import models, services


class PublicResultsTests(TestCase):
    def test_only_closed_non_deleted_event_winners_are_public(self):
        # S-036, S-067, R-068, S-081
        host = models.Person.objects.create(name="Host")
        member = models.Person.objects.create(name="Member")
        event = services.create_event(
            host, title="<Event>", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        beer = services.add_beer(event.pk, host, name="<Winner>")
        services.add_beer(event.pk, host, name="Other")
        services.join_event(event.pk, member)
        url = reverse("closed-event-results", args=(event.pk,))
        self.assertEqual(self.client.get(url).status_code, 404)
        services.start_event(event.pk, host)
        services.open_beer(event.pk, host, beer.pk)
        services.open_beer(event.pk, member, beer.pk)
        self.assertEqual(self.client.get(url).status_code, 404)
        services.close_event(event.pk, host)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "&lt;Event&gt;")
        self.assertContains(response, "&lt;Winner&gt;")
        services.delete_event(
            event.pk, host, first_confirmation=True, second_confirmation=True,
        )
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_closed_event_without_eligible_beers_has_no_winner(self):
        host = models.Person.objects.create(name="Host")
        member = models.Person.objects.create(name="Member")
        event = services.create_event(
            host, title="Event", date=date(2026, 12, 1), location="Home", timezone_name="UTC",
        )
        services.add_beer(event.pk, host, name="First")
        services.add_beer(event.pk, host, name="Second")
        services.join_event(event.pk, member)
        services.start_event(event.pk, host)
        services.close_event(event.pk, host)
        response = self.client.get(reverse("closed-event-results", args=(event.pk,)))
        self.assertContains(response, "No winner was declared.")
