import json
from datetime import date, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from tasting_project import identity, models, services


class GuestAccessTests(TestCase):
    def setUp(self):
        self.host = models.Person.objects.create(name="Host")
        self.event = services.create_event(
            self.host, title="Event", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        self.beer = services.add_beer(self.event.pk, self.host, name="First")
        services.add_beer(self.event.pk, self.host, name="Second")
        self.guest = identity.VerifiedIdentity(uuid4(), True, uuid4())
        self.verified = self.guest
        patcher = patch("tasting_project.api.identity.verify_access_token")
        verifier = patcher.start()
        verifier.side_effect = lambda *args: self.verified
        self.addCleanup(patcher.stop)
        self.headers = {"HTTP_AUTHORIZATION": "Bearer one.two.three", "secure": True}

    def post(self, url, data):
        return self.client.post(url, json.dumps(data), content_type="application/json", **self.headers)

    def join(self):
        return self.post(reverse("api-create-guest", args=(self.event.pk,)), {}).json()

    def test_guest_may_access_only_their_event_and_cannot_host(self):
        # S-010-013, S-034-035
        guest = self.join()
        self.assertEqual(guest["name"], "Guest01")
        other = services.create_event(
            self.host, title="Other", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        events = self.client.get(reverse("api-events"), **self.headers).json()["events"]
        self.assertEqual([event["id"] for event in events], [self.event.pk])
        self.assertEqual(
            self.client.get(reverse("api-event-detail", args=(other.pk,)), **self.headers).status_code, 403
        )
        self.assertEqual(
            self.post(reverse("api-event-action", args=(other.pk, "join")), {}).status_code, 403
        )
        self.assertEqual(self.post(reverse("api-events"), {
            "title": "Forbidden", "date": "2026-12-01", "location": "Home", "timezone": "UTC",
        }).status_code, 403)
        offline_headers = {
            **self.headers, "HTTP_IDEMPOTENCY_KEY": "1" * 32,
            "HTTP_X_OFFLINE_PRECONDITION": json.dumps({"event_id": other.pk, "event": 0}),
        }
        response = self.client.post(
            reverse("api-add-beer", args=(other.pk,)), json.dumps({"name": "Forbidden"}),
            content_type="application/json", **offline_headers,
        )
        self.assertEqual(response.status_code, 403)

    def test_inactive_claim_shares_one_participant_and_last_rating_wins(self):
        # S-029, S-065
        guest = self.join()
        services.start_event(self.event.pk, self.host)
        guest_person = models.Person.objects.get(pk=guest["id"])
        services.open_beer(self.event.pk, guest_person, self.beer.pk)
        criterion = self.event.criteria.order_by("pk").first()
        models.Identity.objects.filter(subject=self.guest.subject).update(
            last_success_at=timezone.now() - timedelta(seconds=61)
        )
        self.verified = identity.VerifiedIdentity(uuid4(), True, uuid4())
        listing = self.client.get(
            reverse("api-claimable-guests", args=(self.event.pk,)), **self.headers
        ).json()
        self.assertEqual(listing["guests"], [{"id": guest["id"], "name": "Guest01"}])
        claimed = self.post(
            reverse("api-claim-guest", args=(self.event.pk,)), {"person_id": guest["id"]}
        )
        self.assertEqual(claimed.status_code, 200)
        rate = reverse("api-rate-beer", args=(self.event.pk, self.beer.pk))
        self.assertEqual(self.post(rate, {"criterion_id": criterion.pk, "score": 8}).status_code, 200)
        self.verified = self.guest
        self.assertEqual(self.post(rate, {"criterion_id": criterion.pk, "score": 3}).status_code, 200)
        visit = models.BeerVisit.objects.get(participation__person=guest_person, beer=self.beer)
        self.assertEqual(visit.ratings.get(criterion=criterion).score, 3)
        self.assertFalse(services.leaderboard(self.event).beers[0].qualified)
        self.assertEqual(self.event.participants.filter(person=guest_person).count(), 1)

    def test_claim_rejects_active_guest_and_ungranted_session(self):
        # S-029
        guest = self.join()
        services.start_event(self.event.pk, self.host)
        self.verified = identity.VerifiedIdentity(uuid4(), True, uuid4())
        self.assertEqual(
            self.client.get(reverse("api-claimable-guests", args=(self.event.pk,)), **self.headers)
            .json()["guests"], []
        )
        self.assertEqual(
            self.post(reverse("api-claim-guest", args=(self.event.pk,)), {"person_id": guest["id"]}).status_code,
            400,
        )
        self.verified = identity.VerifiedIdentity(self.guest.subject, True, uuid4())
        self.assertEqual(self.client.get(reverse("api-me"), **self.headers).status_code, 403)

    def test_conversion_revokes_other_guest_sessions(self):
        # S-014 and S-029
        guest = self.join()
        services.start_event(self.event.pk, self.host)
        original_link = models.Identity.objects.get(subject=self.guest.subject)
        other_session = uuid4()
        models.SessionGrant.objects.create(identity=original_link, session_id=other_session)
        models.Identity.objects.filter(subject=self.guest.subject).update(
            last_success_at=timezone.now() - timedelta(seconds=61)
        )
        claimant = identity.VerifiedIdentity(uuid4(), True, uuid4())
        self.verified = claimant
        self.assertEqual(
            self.post(reverse("api-claim-guest", args=(self.event.pk,)), {"person_id": guest["id"]}).status_code,
            200,
        )
        self.verified = identity.VerifiedIdentity(self.guest.subject, False, self.guest.session_id)
        self.assertEqual(self.post(reverse("api-finish-guest-conversion"), {}).status_code, 200)
        person = models.Person.objects.get(pk=guest["id"])
        self.assertFalse(person.is_guest)
        self.assertEqual(self.client.get(reverse("api-me"), **self.headers).status_code, 200)
        self.verified = identity.VerifiedIdentity(self.guest.subject, False, other_session)
        self.assertEqual(self.client.get(reverse("api-me"), **self.headers).status_code, 403)
        self.verified = claimant
        self.assertEqual(self.client.get(reverse("api-me"), **self.headers).status_code, 403)
        self.assertEqual(self.event.participants.filter(person=person).count(), 1)
