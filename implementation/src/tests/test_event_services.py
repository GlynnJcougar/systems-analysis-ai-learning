from datetime import date
from fractions import Fraction

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase

from tasting_project import models, services


class EventServicesTests(TestCase):
    def setUp(self):
        self.host = models.Person.objects.create(name="Host")
        self.member = models.Person.objects.create(name="Member")
        self.other = models.Person.objects.create(name="Other")
        self.event = services.create_event(
            self.host, title="Tasting", date=date(2026, 12, 1),
            location="Home", timezone_name="America/Chicago",
        )
        self.beer1 = services.add_beer(self.event.pk, self.host, name="First")
        self.beer2 = services.add_beer(self.event.pk, self.host, name="Second")

    def start(self):
        services.join_event(self.event.pk, self.member)
        services.start_event(self.event.pk, self.host)

    def test_creation_defaults_and_start_requirements(self):
        # S-030, S-037, S-044, S-046
        self.assertEqual(
            set(self.event.criteria.values_list("name", flat=True)),
            {"Label Design", "Aroma", "Appearance", "Flavor", "Mouthfeel", "Overall"},
        )
        self.assertEqual(set(self.event.criteria.values_list("weight", flat=True)), {5})
        with self.assertRaises(ValidationError):
            services.start_event(self.event.pk, self.host)
        services.join_event(self.event.pk, self.member)
        with self.assertRaises(PermissionDenied):
            services.start_event(self.event.pk, self.member)
        services.start_event(self.event.pk, self.host)
        self.event.refresh_from_db()
        self.assertEqual(self.event.stage, models.Event.Stage.STARTED)

    def test_guest_is_restricted_to_associated_event(self):
        # S-010 and S-011
        guest = models.Person.objects.create(name="Guest01", is_guest=True, guest_event=self.event)
        services.join_event(self.event.pk, guest)
        with self.assertRaises(PermissionDenied):
            services.create_event(
                guest, title="Guest event", date=date(2026, 12, 1),
                location="Home", timezone_name="UTC",
            )
        another = services.create_event(
            self.other, title="Another", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        with self.assertRaises(PermissionDenied):
            services.join_event(another.pk, guest)

    def test_contributor_permissions_and_criterion_validation(self):
        # S-040, S-042, S-043, S-046
        with self.assertRaises(PermissionDenied):
            services.add_beer(self.event.pk, self.other, name="Forbidden")
        services.join_event(self.event.pk, self.member)
        services.add_beer(self.event.pk, self.member, name="Allowed")
        with self.assertRaises(PermissionDenied):
            services.add_criterion(self.event.pk, self.member, name="New", weight=6)
        with self.assertRaises(ValidationError):
            services.add_criterion(self.event.pk, self.host, name="aroma")
        with self.assertRaises(ValidationError):
            services.add_criterion(self.event.pk, self.host, name="New", weight=True)
        services.start_event(self.event.pk, self.host)
        with self.assertRaises(PermissionDenied):
            services.add_beer(self.event.pk, self.member, name="Forbidden")
        services.add_beer(self.event.pk, self.host, name="Allowed")

    def test_last_criterion_cannot_be_removed(self):
        # S-043
        criteria = list(self.event.criteria.order_by("pk"))
        for criterion in criteria[:-1]:
            services.remove_criterion(self.event.pk, self.host, criterion.pk)
        with self.assertRaises(ValidationError):
            services.remove_criterion(self.event.pk, self.host, criteria[-1].pk)
        self.assertEqual(self.event.criteria.filter(removed_at__isnull=True).count(), 1)

    def test_ratings_defaults_declines_and_reopening(self):
        # S-060-063, S-071-072
        with self.assertRaises(ValidationError):
            services.open_beer(self.event.pk, self.host, self.beer1.pk)
        self.start()
        first = self.event.criteria.order_by("pk").first()
        visit = services.open_beer(self.event.pk, self.host, self.beer1.pk)
        self.assertEqual(visit.ratings.count(), 6)
        services.set_rating(self.event.pk, self.host, self.beer1.pk, first.pk, 8)
        services.open_beer(self.event.pk, self.host, self.beer1.pk)
        self.assertEqual(visit.ratings.get(criterion=first).score, 8)
        services.set_beer_declined(self.event.pk, self.host, self.beer1.pk, True)
        added = services.add_criterion(self.event.pk, self.host, name="Finish")
        self.assertFalse(visit.ratings.filter(criterion=added).exists())
        services.set_beer_declined(self.event.pk, self.host, self.beer1.pk, False)
        self.assertEqual(visit.ratings.get(criterion=added).score, 5)
        self.assertEqual(visit.ratings.get(criterion=first).score, 8)
        services.close_event(self.event.pk, self.host)
        with self.assertRaises(ValidationError):
            services.set_rating(self.event.pk, self.host, self.beer1.pk, first.pk, 2)
        services.reopen_event(self.event.pk, self.host)
        services.set_rating(self.event.pk, self.host, self.beer1.pk, first.pk, None)
        self.assertIsNone(visit.ratings.get(criterion=first).score)

    def test_offline_decline_discards_changes_to_beer_criteria_or_event(self):
        # S-091 and S-092
        self.start()

        def revision():
            self.event.refresh_from_db()
            self.beer1.refresh_from_db()
            return {
                "event": self.event.scoring_generation,
                "beer": self.beer1.revision,
                "criteria": {
                    str(item.pk): item.revision
                    for item in self.event.criteria.filter(removed_at__isnull=True)
                },
            }

        expected = revision()
        services.set_beer_declined(self.event.pk, self.host, self.beer1.pk, True, expected=expected)
        criterion = self.event.criteria.first()
        services.set_criterion_weight(self.event.pk, self.host, criterion.pk, 6)
        with self.assertRaises(services.StaleRating):
            services.set_beer_declined(self.event.pk, self.host, self.beer1.pk, False, expected=expected)
        expected = revision()
        services.add_criterion(self.event.pk, self.host, name="Finish")
        with self.assertRaises(services.StaleRating):
            services.set_beer_declined(self.event.pk, self.host, self.beer1.pk, False, expected=expected)
        expected = revision()
        services.close_event(self.event.pk, self.host)
        with self.assertRaises(services.StaleRating):
            services.set_beer_declined(self.event.pk, self.host, self.beer1.pk, False, expected=expected)

    def test_leaderboard_uses_persisted_counted_ratings(self):
        # S-064-069
        self.start()
        criterion = self.event.criteria.order_by("pk").first()
        services.open_beer(self.event.pk, self.host, self.beer1.pk)
        services.open_beer(self.event.pk, self.member, self.beer1.pk)
        services.set_rating(self.event.pk, self.host, self.beer1.pk, criterion.pk, 8)
        result = services.leaderboard(self.event)
        beer_result = next(beer for beer in result.beers if beer.beer_id == self.beer1.pk)
        self.assertTrue(beer_result.qualified)
        self.assertEqual(beer_result.criteria[criterion.pk].average, Fraction(65, 2))
        self.assertEqual(result.overall_winners, (self.beer1.pk,))
        services.set_beer_declined(self.event.pk, self.member, self.beer1.pk, True)
        self.assertEqual(services.leaderboard(self.event).overall_winners, ())

    def test_rename_copies_ratings_without_changing_saved_default(self):
        # S-047 and R-048
        self.start()
        original = self.event.criteria.get(name="Aroma")
        visit = services.open_beer(self.event.pk, self.member, self.beer1.pk)
        services.set_rating(self.event.pk, self.member, self.beer1.pk, original.pk, 9)
        renamed = services.rename_criterion(self.event.pk, self.host, original.pk, "Smell")
        original.refresh_from_db()
        self.assertIsNotNone(original.removed_at)
        self.assertEqual(visit.ratings.get(criterion=renamed).score, 9)
        self.assertTrue(models.DefaultCriterion.objects.filter(name="Aroma").exists())
        services.restore_criterion(self.event.pk, self.host, original.pk)
        self.assertEqual(visit.ratings.get(criterion=original).score, 9)

    def test_archival_preserves_scores_and_enforces_permissions(self):
        # S-080-082 and R-083
        with self.assertRaises(ValidationError):
            services.delete_beer(
                self.event.pk, self.host, self.beer1.pk,
                first_confirmation=True, second_confirmation=True,
            )
        self.start()
        services.open_beer(self.event.pk, self.host, self.beer1.pk)
        services.open_beer(self.event.pk, self.member, self.beer1.pk)
        with self.assertRaises(PermissionDenied):
            services.delete_beer(
                self.event.pk, self.member, self.beer1.pk,
                first_confirmation=True, second_confirmation=True,
            )
        with self.assertRaises(ValidationError):
            services.delete_beer(
                self.event.pk, self.host, self.beer1.pk,
                first_confirmation=True, second_confirmation=False,
            )
        services.delete_beer(
            self.event.pk, self.host, self.beer1.pk,
            first_confirmation=True, second_confirmation=True,
        )
        self.assertEqual(services.leaderboard(self.event).overall_winners, ())
        services.close_event(self.event.pk, self.host)
        with self.assertRaises(ValidationError):
            services.restore_beer(self.event.pk, self.host, self.beer1.pk)
        services.reopen_event(self.event.pk, self.host)
        services.restore_beer(self.event.pk, self.host, self.beer1.pk)
        self.assertEqual(services.leaderboard(self.event).overall_winners, (self.beer1.pk,))
        services.delete_event(
            self.event.pk, self.host, first_confirmation=True, second_confirmation=True,
        )
        with self.assertRaises(models.Event.DoesNotExist):
            services.join_event(self.event.pk, self.other)
        services.restore_event(self.event.pk, self.host)
        self.assertEqual(services.leaderboard(self.event).overall_winners, (self.beer1.pk,))

    def test_saved_defaults_only_affect_future_events(self):
        # S-045
        services.add_criterion(self.event.pk, self.host, name="Finish", save_default=True)
        another = services.create_event(
            self.other, title="Another", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        self.assertTrue(another.criteria.filter(name="Finish").exists())

    def test_stale_offline_ratings_are_rejected_after_changes_or_closure(self):
        # S-092: do not replay values against a changed beer or criterion or a closed event.
        self.start()
        criterion = self.event.criteria.order_by("pk").first()
        visit = services.open_beer(self.event.pk, self.member, self.beer1.pk)
        expected = {"event": 0, "beer": 0, "criterion": 0}
        services.edit_beer(self.event.pk, self.host, self.beer1.pk, name="Changed")
        with self.assertRaises(services.StaleRating):
            services.set_rating(
                self.event.pk, self.member, self.beer1.pk, criterion.pk, 9, expected=expected
            )
        self.assertEqual(visit.ratings.get(criterion=criterion).score, 5)
        expected["beer"] = 1
        services.set_criterion_weight(self.event.pk, self.host, criterion.pk, 6)
        with self.assertRaises(services.StaleRating):
            services.set_rating(
                self.event.pk, self.member, self.beer1.pk, criterion.pk, 9, expected=expected
            )
        expected["criterion"] = 1
        services.close_event(self.event.pk, self.host)
        services.reopen_event(self.event.pk, self.host)
        with self.assertRaises(services.StaleRating):
            services.set_rating(
                self.event.pk, self.member, self.beer1.pk, criterion.pk, 9, expected=expected
            )
        expected["event"] = 1
        services.set_rating(
            self.event.pk, self.member, self.beer1.pk, criterion.pk, 9, expected=expected
        )
        self.assertEqual(visit.ratings.get(criterion=criterion).score, 9)
