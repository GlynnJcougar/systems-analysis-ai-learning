"""Pure scoring calculations for a snapshot of an event's active ratings."""

from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class Criterion:
    id: int
    weight: int

    def __post_init__(self):
        if type(self.weight) is not int or not 1 <= self.weight <= 10:
            raise ValueError("Criterion weight must be a whole number from 1 to 10.")


@dataclass(frozen=True)
class Rating:
    participant_id: int
    criterion_id: int
    score: int

    def __post_init__(self):
        if type(self.score) is not int or not 1 <= self.score <= 10:
            raise ValueError("Rating score must be a whole number from 1 to 10.")


@dataclass(frozen=True)
class BeerRatings:
    beer_id: int
    ratings: tuple[Rating, ...]


@dataclass(frozen=True)
class CriterionStatistics:
    minimum: int
    maximum: int
    average: Fraction


@dataclass(frozen=True)
class BeerResult:
    beer_id: int
    qualified: bool
    criteria: dict[int, CriterionStatistics]
    total: Fraction


@dataclass(frozen=True)
class Leaderboard:
    beers: tuple[BeerResult, ...]
    criterion_winners: dict[int, tuple[int, ...]]
    overall_winners: tuple[int, ...]


def round_for_display(value: Fraction) -> int:
    """Round a nonnegative score to an integer, with halves rounded up."""
    if value < 0:
        raise ValueError("A score cannot be negative.")
    return (2 * value.numerator + value.denominator) // (2 * value.denominator)


def calculate_leaderboard(
    criteria: tuple[Criterion, ...], beers: tuple[BeerRatings, ...]
) -> Leaderboard:
    """Calculate results from counted ratings for active beers and criteria.

    Callers must exclude declined ratings and archived beers and criteria.
    """
    weights = {criterion.id: criterion.weight for criterion in criteria}
    if len(weights) != len(criteria):
        raise ValueError("Criterion IDs must be unique.")
    if len({beer.beer_id for beer in beers}) != len(beers):
        raise ValueError("Beer IDs must be unique.")

    results = []
    for beer in beers:
        scores: dict[int, list[int]] = {criterion_id: [] for criterion_id in weights}
        seen: set[tuple[int, int]] = set()
        participants: set[int] = set()
        for rating in beer.ratings:
            if rating.criterion_id not in weights:
                raise ValueError("Rating refers to an unknown criterion.")
            key = (rating.participant_id, rating.criterion_id)
            if key in seen:
                raise ValueError("A participant can have only one rating per criterion.")
            seen.add(key)
            participants.add(rating.participant_id)
            scores[rating.criterion_id].append(rating.score)

        statistics = {}
        for criterion_id, values in scores.items():
            if values:
                weight = weights[criterion_id]
                statistics[criterion_id] = CriterionStatistics(
                    minimum=min(values) * weight,
                    maximum=max(values) * weight,
                    average=Fraction(sum(values) * weight, len(values)),
                )
        results.append(
            BeerResult(
                beer_id=beer.beer_id,
                qualified=len(participants) >= 2,
                criteria=statistics,
                total=sum((item.average for item in statistics.values()), Fraction()),
            )
        )

    qualified = [result for result in results if result.qualified]
    criterion_winners = {}
    for criterion_id in weights:
        eligible = [
            result for result in qualified if criterion_id in result.criteria
        ]
        if eligible:
            best = max(result.criteria[criterion_id].average for result in eligible)
            criterion_winners[criterion_id] = tuple(
                result.beer_id
                for result in eligible
                if result.criteria[criterion_id].average == best
            )
        else:
            criterion_winners[criterion_id] = ()

    if qualified:
        best_total = max(result.total for result in qualified)
        overall_winners = tuple(
            result.beer_id for result in qualified if result.total == best_total
        )
    else:
        overall_winners = ()
    return Leaderboard(tuple(results), criterion_winners, overall_winners)
