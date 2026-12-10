import json
from datetime import date
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.urls import reverse

from tasting_project import identity, models, services


class GuestMergeTests(TestCase):
    def setUp(self):
        self.host = models.Person.objects.create(name="Host")
        self.profile_subject = uuid4()
        self.profile = identity.VerifiedIdentity(self.profile_subject, False, uuid4())
        models.Identity.objects.create(subject=self.profile_subject, person=self.host)
        self.guest_identity = identity.VerifiedIdentity(uuid4(), True, uuid4())
        self.event = services.create_event(
            self.host, title="Event", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        self.guest = services.join_as_guest(self.event.pk, self.guest_identity)
        self.first = services.add_beer(self.event.pk, self.guest, name="Guest beer")
        self.second = services.add_beer(self.event.pk, self.host, name="Second")
        services.start_event(self.event.pk, self.host)
        self.criteria = list(self.event.criteria.order_by("pk"))
        for person in (self.host, self.guest):
            services.open_beer(self.event.pk, person, self.first.pk)
            services.open_beer(self.event.pk, person, self.second.pk)
        services.set_rating(self.event.pk, self.guest, self.first.pk, self.criteria[0].pk, 9)
        services.set_rating(self.event.pk, self.host, self.first.pk, self.criteria[0].pk, 3)
        services.set_rating(self.event.pk, self.guest, self.first.pk, self.criteria[1].pk, None)
        services.set_beer_declined(self.event.pk, self.guest, self.second.pk, True)
        patcher = patch("tasting_project.api.identity.verify_access_token")
        verify = patcher.start()
        verify.side_effect = lambda url, key, token: {
            "guest.jwt.signature": self.guest_identity,
            "profile.jwt.signature": self.profile,
        }[token]
        self.addCleanup(patcher.stop)
        self.headers = {"HTTP_AUTHORIZATION": "Bearer guest.jwt.signature", "secure": True}

    def post(self, name, data):
        data["profile_access_token"] = "profile.jwt.signature"
        return self.client.post(
            reverse(name), json.dumps(data), content_type="application/json", **self.headers
        )

    def test_merge_choices_resume_and_closed_event_recalculates(self):
        # S-024-028
        self.assertTrue(services.leaderboard(self.event).overall_winners)
        services.close_event(self.event.pk, self.host)
        first = self.post("api-prepare-merge", {})
        self.assertEqual(first.status_code, 200, first.content)
        draft_id = first.json()["id"]
        keys = {item["key"] for item in first.json()["conflicts"]}
        score_key = f"criterion:{self.first.pk}:{self.criteria[0].pk}"
        declined_key = f"criterion:{self.first.pk}:{self.criteria[1].pk}"
        beer_key = f"beer:{self.second.pk}"
        self.assertEqual(keys, {score_key, declined_key, beer_key})
        partial = self.post("api-prepare-merge", {"choices": {score_key: "guest"}})
        self.assertEqual(partial.status_code, 200)
        self.assertEqual(self.post("api-commit-merge", {"draft_id": draft_id}).status_code, 400)
        resumed = self.post("api-prepare-merge", {}).json()
        self.assertEqual(
            next(item for item in resumed["conflicts"] if item["key"] == score_key)["choice"], "guest"
        )
        self.post("api-prepare-merge", {"choices": {declined_key: "profile", beer_key: "guest"}})
        self.assertEqual(self.post("api-commit-merge", {"draft_id": draft_id}).status_code, 200)
        self.assertEqual(self.post("api-commit-merge", {"draft_id": draft_id}).status_code, 200)
        self.first.refresh_from_db()
        self.assertEqual(self.first.creator_id, self.host.pk)
        self.assertEqual(self.event.participants.count(), 1)
        visit = models.BeerVisit.objects.get(participation__person=self.host, beer=self.first)
        self.assertEqual(visit.ratings.get(criterion=self.criteria[0]).score, 9)
        self.assertEqual(visit.ratings.get(criterion=self.criteria[1]).score, 5)
        self.assertTrue(models.BeerVisit.objects.get(participation__person=self.host, beer=self.second).declined)
        self.assertEqual(services.leaderboard(self.event).overall_winners, ())
        self.assertEqual(self.client.get(reverse("api-me"), **self.headers).status_code, 403)

    def test_changed_conflict_requires_new_choice(self):
        # S-025 and S-028: a previously chosen stale value cannot silently win.
        score_key = f"criterion:{self.first.pk}:{self.criteria[0].pk}"
        prepared = self.post("api-prepare-merge", {"choices": {score_key: "guest"}}).json()
        services.set_rating(self.event.pk, self.host, self.first.pk, self.criteria[0].pk, 4)
        refreshed = self.post("api-prepare-merge", {}).json()
        self.assertIsNone(next(item for item in refreshed["conflicts"] if item["key"] == score_key)["choice"])
        self.assertEqual(self.post("api-commit-merge", {"draft_id": prepared["id"]}).status_code, 400)
        self.assertEqual(self.event.participants.count(), 2)
