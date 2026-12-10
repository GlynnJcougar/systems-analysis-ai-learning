"""Resumable, transactional guest-to-profile merges."""

import json

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import models, services


def _guest_grant(verified, *, include_revoked=False):
    if not verified.is_anonymous:
        raise PermissionDenied("A guest session is required.")
    query = models.SessionGrant.objects.select_related("identity__person").filter(
        session_id=verified.session_id, identity__subject=verified.subject
    )
    if not include_revoked:
        query = query.filter(revoked_at__isnull=True, identity__revoked_at__isnull=True)
    return query.get()


def _visits(participation):
    if participation is None:
        return {}
    return {
        visit.beer_id: visit
        for visit in models.BeerVisit.objects.filter(participation=participation).prefetch_related("ratings")
    }


def _scores(visit):
    return {rating.criterion_id: rating for rating in visit.ratings.all()}


def _conflicts(guest_participation, profile_participation):
    guest_visits = _visits(guest_participation)
    profile_visits = _visits(profile_participation)
    conflicts = []
    for beer_id in sorted(guest_visits.keys() & profile_visits.keys()):
        guest_visit, profile_visit = guest_visits[beer_id], profile_visits[beer_id]
        guest_scores, profile_scores = _scores(guest_visit), _scores(profile_visit)
        guest_counted = not guest_visit.declined and any(r.score is not None for r in guest_scores.values())
        profile_counted = not profile_visit.declined and any(r.score is not None for r in profile_scores.values())
        if (guest_visit.declined and profile_counted) or (profile_visit.declined and guest_counted):
            conflicts.append({
                "key": f"beer:{beer_id}", "kind": "beer", "beer_id": beer_id,
                "guest_declined": guest_visit.declined, "profile_declined": profile_visit.declined,
                "guest_scores": {str(k): r.score for k, r in guest_scores.items()},
                "profile_scores": {str(k): r.score for k, r in profile_scores.items()},
            })
            continue
        for criterion_id in sorted(guest_scores.keys() & profile_scores.keys()):
            guest_score = guest_scores[criterion_id].score
            profile_score = profile_scores[criterion_id].score
            if guest_score != profile_score:
                conflicts.append({
                    "key": f"criterion:{beer_id}:{criterion_id}", "kind": "criterion",
                    "beer_id": beer_id, "criterion_id": criterion_id,
                    "guest_score": guest_score, "profile_score": profile_score,
                })
    return conflicts


def _fingerprint(conflict):
    return json.dumps(conflict, sort_keys=True, separators=(",", ":"))


@transaction.atomic
def prepare(verified, profile, decisions=None):
    if profile.is_guest:
        raise PermissionDenied("The destination must be a profile.")
    grant = _guest_grant(verified)
    guest = grant.identity.person
    if not guest.is_guest or guest.guest_event_id is None:
        raise PermissionDenied("The guest identity is no longer available.")
    event = services._locked_event(guest.guest_event_id)
    guest = models.Person.objects.select_for_update().get(pk=guest.pk, is_guest=True)
    grant = _guest_grant(verified)
    guest_participation = models.Participation.objects.get(event=event, person=guest)
    profile_participation = models.Participation.objects.filter(event=event, person=profile).first()
    draft, _ = models.MergeDraft.objects.select_for_update().get_or_create(
        guest_session=grant, profile=profile, event=event
    )
    if draft.completed_at:
        raise ValidationError("This merge is already complete.")
    conflicts = _conflicts(guest_participation, profile_participation)
    fingerprints = {item["key"]: _fingerprint(item) for item in conflicts}
    choices = {
        key: value for key, value in draft.choices.items()
        if key in fingerprints and value.get("fingerprint") == fingerprints[key]
    }
    if decisions is not None:
        if not isinstance(decisions, dict):
            raise ValidationError("Merge choices must be an object.")
        for key, choice in decisions.items():
            if key not in fingerprints or choice not in ("guest", "profile"):
                raise ValidationError("Invalid merge conflict choice.")
            choices[key] = {"choice": choice, "fingerprint": fingerprints[key]}
    draft.choices = choices
    draft.save(update_fields=("choices",))
    for conflict in conflicts:
        conflict["choice"] = choices.get(conflict["key"], {}).get("choice")
    models.Identity.objects.filter(pk=grant.identity_id).update(last_success_at=timezone.now())
    return draft, conflicts


def _delete_visit(visit):
    visit.ratings.all().delete()
    visit.delete()


def _merge_visits(guest_visit, profile_visit, choices):
    beer_key = f"beer:{guest_visit.beer_id}"
    if beer_key in choices:
        if choices[beer_key]["choice"] == "guest":
            participation = profile_visit.participation
            _delete_visit(profile_visit)
            guest_visit.participation = participation
            guest_visit.save(update_fields=("participation",))
        else:
            _delete_visit(guest_visit)
        return
    if guest_visit.declined and not profile_visit.declined:
        profile_visit.declined = True
        profile_visit.save(update_fields=("declined",))
    profile_ratings = _scores(profile_visit)
    for rating in guest_visit.ratings.all():
        existing = profile_ratings.get(rating.criterion_id)
        if existing is None:
            rating.visit = profile_visit
            rating.save(update_fields=("visit",))
        else:
            key = f"criterion:{guest_visit.beer_id}:{rating.criterion_id}"
            if key in choices and choices[key]["choice"] == "guest":
                existing.score = rating.score
                existing.save(update_fields=("score",))
            rating.delete()
    guest_visit.delete()


@transaction.atomic
def commit(verified, profile, draft_id):
    grant = _guest_grant(verified, include_revoked=True)
    draft = models.MergeDraft.objects.select_related("event").get(
        pk=draft_id, guest_session=grant, profile=profile
    )
    if draft.completed_at:
        return draft
    if grant.revoked_at is not None or grant.identity.revoked_at is not None:
        raise PermissionDenied("The guest session is no longer available.")
    event = services._locked_event(draft.event_id)
    guest = models.Person.objects.select_for_update().get(pk=grant.identity.person_id, is_guest=True)
    draft = models.MergeDraft.objects.select_for_update().get(pk=draft.pk)
    if draft.completed_at:
        return draft
    guest_participation = models.Participation.objects.get(event=event, person=guest)
    profile_participation = models.Participation.objects.filter(event=event, person=profile).first()
    conflicts = _conflicts(guest_participation, profile_participation)
    active_choices = {}
    for conflict in conflicts:
        choice = draft.choices.get(conflict["key"], {})
        if choice.get("fingerprint") != _fingerprint(conflict) or choice.get("choice") not in ("guest", "profile"):
            raise ValidationError("Resolve all current merge conflicts before completing the merge.")
        active_choices[conflict["key"]] = choice
    if profile_participation is None:
        profile_participation = models.Participation.objects.create(event=event, person=profile)
    profile_visits = _visits(profile_participation)
    for guest_visit in _visits(guest_participation).values():
        profile_visit = profile_visits.get(guest_visit.beer_id)
        if profile_visit is None:
            guest_visit.participation = profile_participation
            guest_visit.save(update_fields=("participation",))
        else:
            _merge_visits(guest_visit, profile_visit, active_choices)
    models.Beer.objects.filter(event=event, creator=guest).update(
        creator=profile, revision=F("revision") + 1
    )
    guest_participation.delete()
    now = timezone.now()
    models.SessionGrant.objects.filter(identity__person=guest, revoked_at__isnull=True).update(revoked_at=now)
    models.Identity.objects.filter(person=guest, revoked_at__isnull=True).update(revoked_at=now)
    draft.completed_at = now
    draft.save(update_fields=("completed_at",))
    return draft
