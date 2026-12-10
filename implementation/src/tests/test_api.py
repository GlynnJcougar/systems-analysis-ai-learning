import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from tasting_project import identity, models


class EventApiTests(TestCase):
    def setUp(self):
        self.subject = uuid4()
        self.member_subject = uuid4()
        self.session = uuid4()
        self.verified = identity.VerifiedIdentity(self.subject, False, self.session)
        patcher = patch("tasting_project.api.identity.verify_access_token")
        self.verify = patcher.start()
        self.addCleanup(patcher.stop)
        self.verify.side_effect = lambda *args: self.verified
        self.headers = {"HTTP_AUTHORIZATION": "Bearer one.two.three", "secure": True}

    def post_json(self, url, data):
        return self.client.post(url, json.dumps(data), content_type="application/json", **self.headers)

    def test_authentication_and_profile_creation(self):
        # S-015, S-017, S-094
        self.assertEqual(self.client.get(reverse("api-events"), secure=True).status_code, 401)
        self.assertEqual(self.client.get(reverse("api-events")).status_code, 400)
        self.verify.side_effect = identity.InvalidIdentity()
        self.assertEqual(self.client.get(reverse("api-events"), **self.headers).status_code, 401)
        self.verify.side_effect = identity.IdentityProviderUnavailable()
        self.assertEqual(self.client.get(reverse("api-events"), **self.headers).status_code, 503)
        self.verify.side_effect = lambda *args: self.verified
        self.assertEqual(self.client.get(reverse("api-events"), **self.headers).status_code, 403)
        self.assertEqual(self.post_json(reverse("api-profile"), {"name": "Host"}).status_code, 201)
        self.assertEqual(self.post_json(reverse("api-profile"), {"name": "Host"}).status_code, 400)
        self.verified = identity.VerifiedIdentity(uuid4(), True, uuid4())
        self.assertEqual(self.post_json(reverse("api-profile"), {"name": "Guest"}).status_code, 403)

    def test_administration_api_requires_admin_and_records_changes(self):
        # R-019, R-020, R-022
        self.post_json(reverse("api-profile"), {"name": "Host"})
        admin = models.Person.objects.get(name="Host")
        models.SystemConfiguration.objects.create(pk=1, timezone="UTC")
        url = reverse("api-administration")
        self.assertEqual(self.client.get(url, **self.headers).status_code, 403)
        admin.is_administrator = True
        admin.save(update_fields=("is_administrator",))
        target = models.Person.objects.create(name="Member")
        self.assertEqual(self.client.get(url, **self.headers).status_code, 200)
        response = self.post_json(
            reverse("api-administrator-profile", args=(target.pk, "role")),
            {"is_administrator": True},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(models.AuditEntry.objects.filter(
            actor=admin, action="appoint administrator"
        ).exists())

    @override_settings(INITIAL_ADMIN_TOKEN="a-test-token-of-more-than-32-characters")
    def test_initial_administrator_requires_operator_token_and_runs_once(self):
        # S-018, S-031
        self.post_json(reverse("api-profile"), {"name": "Host"})
        self.assertTrue(self.client.get(reverse("api-me"), **self.headers).json()["initial_setup_required"])
        url = reverse("api-initial-administrator")
        for token in ("wrong", "\ud800"):
            self.assertEqual(self.post_json(url, {"setup_token": token, "timezone": "UTC"}).status_code, 403)
        self.assertFalse(models.SystemConfiguration.objects.exists())
        payload = {"setup_token": "a-test-token-of-more-than-32-characters", "timezone": "UTC"}
        self.assertEqual(self.post_json(url, payload).status_code, 200)
        self.assertTrue(models.Person.objects.get(name="Host").is_administrator)
        self.assertEqual(models.SystemConfiguration.objects.get(pk=1).timezone, "UTC")
        self.assertFalse(self.client.get(reverse("api-me"), **self.headers).json()["initial_setup_required"])
        self.assertEqual(self.post_json(url, payload).status_code, 400)

    def test_profile_event_scoring_and_access_checks(self):
        # S-034, S-037, S-060-070: event and scoring operations require a verified participant.
        self.post_json(reverse("api-profile"), {"name": "Host"})
        response = self.post_json(reverse("api-events"), {
            "title": "Tasting", "date": "2026-12-01",
            "location": "Home", "timezone": "UTC",
        })
        self.assertEqual(response.status_code, 201, response.content)
        event_id = response.json()["id"]
        beer_url = reverse("api-add-beer", args=(event_id,))
        first = self.post_json(beer_url, {"name": "First"}).json()["id"]
        self.post_json(beer_url, {"name": "Second"})
        self.verified = identity.VerifiedIdentity(self.member_subject, False, uuid4())
        self.post_json(reverse("api-profile"), {"name": "Member"})
        board_url = reverse("api-leaderboard", args=(event_id,))
        self.assertEqual(self.client.get(board_url, **self.headers).status_code, 403)
        self.assertEqual(
            self.post_json(reverse("api-event-action", args=(event_id, "join")), {}).status_code, 200
        )
        self.verified = identity.VerifiedIdentity(self.subject, False, self.session)
        self.assertEqual(
            self.post_json(reverse("api-event-action", args=(event_id, "start")), {}).status_code, 200
        )
        open_url = reverse("api-open-beer", args=(event_id, first))
        response = self.post_json(open_url, {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["ratings"]), 6)
        self.verified = identity.VerifiedIdentity(self.member_subject, False, uuid4())
        self.post_json(open_url, {})
        result = self.client.get(board_url, **self.headers).json()
        self.assertEqual(result["overall_winners"], [first])
        self.assertEqual(result["beers"][0]["total"], 150)
        details = self.client.get(reverse("api-event-detail", args=(event_id,)), **self.headers).json()
        self.assertEqual({visit["person"] for visit in details["participant_ratings"]}, {"Host", "Member"})
        self.assertEqual(details["participant_ratings"][0]["ratings"][0]["score"], 5)
        models.Identity.objects.filter(subject=self.member_subject).update(revoked_at="2026-01-01T00:00:00Z")
        self.assertEqual(self.client.get(board_url, **self.headers).status_code, 403)

    def test_invalid_input_and_unknown_event_are_reported(self):
        self.post_json(reverse("api-profile"), {"name": "Host"})
        response = self.post_json(reverse("api-events"), {
            "title": "Event", "date": "2026-12-01", "location": "Home",
            "timezone": "UTC", "description": None,
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.post_json(reverse("api-add-beer", args=(9999,)), {"name": "X"}).status_code, 404)
        response = self.client.post(reverse("api-events"), "bad", content_type="application/json", **self.headers)
        self.assertEqual(response.status_code, 400)

    def test_offline_submissions_are_idempotent_and_reject_stale_beers(self):
        # S-091 and S-092
        self.post_json(reverse("api-profile"), {"name": "Host"})
        payload = {"title": "Tasting", "date": "2026-12-01", "location": "Home", "timezone": "UTC"}
        headers = {**self.headers, "HTTP_IDEMPOTENCY_KEY": "1" * 32}
        url = reverse("api-events")
        first = self.client.post(url, json.dumps(payload), content_type="application/json", **headers)
        again = self.client.post(url, json.dumps(payload), content_type="application/json", **headers)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(again.json(), first.json())
        self.assertEqual(models.Event.objects.count(), 1)
        changed = dict(payload, title="Another")
        self.assertEqual(self.client.post(
            url, json.dumps(changed), content_type="application/json", **headers
        ).status_code, 400)

        event_id = first.json()["id"]
        beer_id = self.post_json(reverse("api-add-beer", args=(event_id,)), {"name": "Beer"}).json()["id"]
        event = models.Event.objects.get(pk=event_id)
        beer = models.Beer.objects.get(pk=beer_id)
        expected = {"event_id": event_id, "event": event.scoring_generation,
                    "beer_id": beer_id, "beer": beer.revision}
        edit = reverse("api-beer-action", args=(event_id, beer_id, "edit"))
        self.post_json(edit, {"name": "Changed elsewhere"})
        stale_headers = {
            **self.headers, "HTTP_IDEMPOTENCY_KEY": "2" * 32,
            "HTTP_X_OFFLINE_PRECONDITION": json.dumps(expected),
        }
        stale = self.client.post(
            edit, json.dumps({"name": "Offline"}), content_type="application/json", **stale_headers
        )
        self.assertEqual(stale.status_code, 409)
        self.assertTrue(stale.json()["discard"])
        beer.refresh_from_db()
        self.assertEqual(beer.name, "Changed elsewhere")
        self.assertFalse(models.SubmissionReceipt.objects.filter(key="2" * 32).exists())
        wrong_owner = {**self.headers, "HTTP_X_EXPECTED_PERSON": str(models.Person.objects.get(name="Host").pk + 1)}
        denied = self.client.post(edit, json.dumps({"name": "Wrong identity"}),
                                  content_type="application/json", **wrong_owner)
        self.assertEqual(denied.status_code, 403)
        beer.refresh_from_db()
        self.assertEqual(beer.name, "Changed elsewhere")

    def test_event_details_and_deleted_visibility(self):
        # S-016, S-034, S-081
        self.post_json(reverse("api-profile"), {"name": "Host"})
        event_id = self.post_json(reverse("api-events"), {
            "title": "Tasting", "date": "2026-12-01",
            "location": "Home", "timezone": "UTC",
        }).json()["id"]
        detail = reverse("api-event-detail", args=(event_id,))
        self.verified = identity.VerifiedIdentity(self.member_subject, False, uuid4())
        self.post_json(reverse("api-profile"), {"name": "Member"})
        self.assertNotIn("participants", self.client.get(detail, **self.headers).json())
        self.post_json(reverse("api-event-action", args=(event_id, "join")), {})
        response = self.client.get(detail, **self.headers)
        self.assertEqual(len(response.json()["participants"]), 2)
        self.assertNotIn("email", str(response.json()))
        self.assertNotIn("phone", str(response.json()))
        self.verified = identity.VerifiedIdentity(self.subject, False, self.session)
        deleted = reverse("api-event-action", args=(event_id, "delete"))
        self.assertEqual(self.post_json(deleted, {
            "first_confirmation": True, "second_confirmation": True,
        }).status_code, 200)
        self.verified = identity.VerifiedIdentity(self.member_subject, False, uuid4())
        self.assertEqual(self.client.get(detail, **self.headers).status_code, 404)
        self.assertEqual(self.client.get(reverse("api-deleted-events"), **self.headers).json()["events"], [])
        self.verified = identity.VerifiedIdentity(self.subject, False, self.session)
        self.assertEqual(len(self.client.get(reverse("api-deleted-events"), **self.headers).json()["events"]), 1)
        self.assertEqual(
            self.post_json(reverse("api-event-action", args=(event_id, "restore")), {}).status_code, 200
        )

    def test_only_host_gets_qr_code_containing_event_link(self):
        # S-032
        self.post_json(reverse("api-profile"), {"name": "Host"})
        event_id = self.post_json(reverse("api-events"), {
            "title": "Tasting", "date": "2026-12-01",
            "location": "Home", "timezone": "UTC",
        }).json()["id"]
        url = reverse("api-event-qr", args=(event_id,))
        with patch("tasting_project.api.qrcode.make", wraps=__import__("qrcode").make) as make:
            response = self.client.get(url, **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/svg+xml")
        self.assertIn(b"<svg", response.content)
        self.assertEqual(make.call_args.args[0], f"https://testserver/events/{event_id}/")
        self.verified = identity.VerifiedIdentity(self.member_subject, False, uuid4())
        self.post_json(reverse("api-profile"), {"name": "Member"})
        self.assertEqual(self.client.get(url, **self.headers).status_code, 403)


class ConcurrentSubmissionTests(TransactionTestCase):
    def test_simultaneous_retries_create_only_one_event(self):
        # S-091: a timed-out submission can overlap its retry.
        subject, session = uuid4(), uuid4()
        person = models.Person.objects.create(name="Host")
        models.Identity.objects.create(subject=subject, person=person)
        if not models.DefaultCriterion.objects.exists():
            models.DefaultCriterion.objects.create(name="Aroma")
        verified = identity.VerifiedIdentity(subject, False, session)
        barrier = Barrier(2)
        payload = json.dumps({
            "title": "Tasting", "date": "2026-12-01",
            "location": "Home", "timezone": "UTC",
        })

        def submit():
            try:
                barrier.wait(timeout=10)
                response = Client().post(
                    reverse("api-events"), payload, content_type="application/json",
                    HTTP_AUTHORIZATION="Bearer token", HTTP_IDEMPOTENCY_KEY="3" * 32, secure=True,
                )
                return response.status_code, response.json()
            finally:
                connections.close_all()

        with patch("tasting_project.api.identity.verify_access_token", return_value=verified):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: submit(), range(2)))
        self.assertEqual([status for status, _ in results], [201, 201])
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(models.Event.objects.count(), 1)
        self.assertEqual(models.SubmissionReceipt.objects.count(), 1)
