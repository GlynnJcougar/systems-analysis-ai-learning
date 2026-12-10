from fractions import Fraction

from django.test import SimpleTestCase

from tasting_project.scoring import (
    BeerRatings,
    Criterion,
    Rating,
    calculate_leaderboard,
    round_for_display,
)


class ScoringTests(SimpleTestCase):
    def test_weighted_statistics_and_distinct_participant_threshold(self):
        # S-064, S-065, S-066: one person rating two criteria is not enough.
        criteria = (Criterion(1, 3), Criterion(2, 5))
        leaderboard = calculate_leaderboard(
            criteria,
            (
                BeerRatings(1, (Rating(1, 1, 2), Rating(1, 2, 10))),
                BeerRatings(2, (Rating(1, 1, 2), Rating(2, 1, 5))),
            ),
        )
        first, second = leaderboard.beers
        self.assertFalse(first.qualified)
        self.assertEqual(first.total, 56)
        self.assertTrue(second.qualified)
        self.assertEqual(second.criteria[1].minimum, 6)
        self.assertEqual(second.criteria[1].maximum, 15)
        self.assertEqual(second.criteria[1].average, Fraction(21, 2))
        self.assertNotIn(2, second.criteria)
        self.assertEqual(leaderboard.criterion_winners, {1: (2,), 2: ()})
        self.assertEqual(leaderboard.overall_winners, (2,))

    def test_ties_use_exact_scores_not_rounded_display(self):
        # S-067, S-069: equal displayed values do not necessarily tie.
        leaderboard = calculate_leaderboard(
            (Criterion(1, 1),),
            (
                BeerRatings(1, (Rating(1, 1, 5), Rating(2, 1, 6))),
                BeerRatings(2, (Rating(1, 1, 5), Rating(2, 1, 5), Rating(3, 1, 6))),
                BeerRatings(3, (Rating(1, 1, 6), Rating(2, 1, 5))),
            ),
        )
        self.assertEqual(round_for_display(leaderboard.beers[0].total), 6)
        self.assertEqual(round_for_display(leaderboard.beers[1].total), 5)
        self.assertEqual(leaderboard.criterion_winners[1], (1, 3))
        self.assertEqual(leaderboard.overall_winners, (1, 3))

    def test_same_displayed_scores_do_not_create_a_tie(self):
        leaderboard = calculate_leaderboard(
            (Criterion(1, 1),),
            (
                BeerRatings(1, (Rating(1, 1, 5), Rating(2, 1, 6))),
                BeerRatings(2, (Rating(1, 1, 5), Rating(2, 1, 6), Rating(3, 1, 6))),
            ),
        )
        self.assertEqual([round_for_display(b.total) for b in leaderboard.beers], [6, 6])
        self.assertEqual(leaderboard.overall_winners, (2,))

    def test_no_qualifying_beer_has_no_winner(self):
        # R-068: statistics can exist without a winner.
        result = calculate_leaderboard(
            (Criterion(1, 5),),
            (BeerRatings(1, (Rating(1, 1, 5),)), BeerRatings(2, ())),
        )
        self.assertEqual(result.criterion_winners[1], ())
        self.assertEqual(result.overall_winners, ())
        self.assertEqual(result.beers[0].criteria[1].average, 25)
        self.assertEqual(result.beers[1].criteria, {})

    def test_participants_can_qualify_with_different_criteria(self):
        # S-065: each person needs a counted rating, not the same criterion.
        result = calculate_leaderboard(
            (Criterion(1, 2), Criterion(2, 3)),
            (BeerRatings(1, (Rating(1, 1, 4), Rating(2, 2, 5))),),
        )
        self.assertTrue(result.beers[0].qualified)
        self.assertEqual(result.beers[0].total, 23)
        self.assertEqual(result.criterion_winners, {1: (1,), 2: (1,)})

    def test_weight_changes_can_change_the_overall_winner(self):
        # S-047 and S-067: totals are calculated from current weights.
        beers = (
            BeerRatings(1, (Rating(1, 1, 8), Rating(2, 1, 8))),
            BeerRatings(2, (Rating(1, 2, 7), Rating(2, 2, 7))),
        )
        self.assertEqual(
            calculate_leaderboard((Criterion(1, 1), Criterion(2, 1)), beers)
            .overall_winners,
            (1,),
        )
        self.assertEqual(
            calculate_leaderboard((Criterion(1, 1), Criterion(2, 2)), beers)
            .overall_winners,
            (2,),
        )

    def test_rounding_half_up(self):
        # S-069
        self.assertEqual(round_for_display(Fraction(9, 2)), 5)
        self.assertEqual(round_for_display(Fraction(449, 100)), 4)
        with self.assertRaises(ValueError):
            round_for_display(Fraction(-1, 2))

    def test_invalid_ratings_and_weights_are_rejected(self):
        # S-046 and S-061
        for invalid in (0, 11, 5.5, True):
            with self.subTest(value=invalid):
                with self.assertRaises(ValueError):
                    Criterion(1, invalid)
                with self.assertRaises(ValueError):
                    Rating(1, 1, invalid)

    def test_duplicate_and_unknown_inputs_are_rejected(self):
        with self.assertRaises(ValueError):
            calculate_leaderboard((Criterion(1, 5), Criterion(1, 3)), ())
        with self.assertRaises(ValueError):
            calculate_leaderboard((), (BeerRatings(1, ()), BeerRatings(1, ())))
        with self.assertRaises(ValueError):
            calculate_leaderboard((Criterion(1, 5),), (BeerRatings(1, (Rating(1, 2, 5),)),))
        with self.assertRaises(ValueError):
            calculate_leaderboard(
                (Criterion(1, 5),),
                (BeerRatings(1, (Rating(1, 1, 5), Rating(1, 1, 6))),),
            )
