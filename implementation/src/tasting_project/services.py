"""Transactional event operations. Callers must supply a verified identity's person."""

from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from . import models, scoring


class StaleRating(Exception):
    pass


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{label} is required.")
    return value.strip()


def _optional_text(value, label):
    if not isinstance(value, str):
        raise ValidationError(f"{label} must be text.")
    return value


def _timezone(value):
    value = _text(value, "Time zone")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationError("Enter a valid time zone.")
    return value


def _locked_event(event_id):
    event = models.Event.objects.select_for_update().get(pk=event_id)
    if event.deleted_at is not None:
        raise models.Event.DoesNotExist("This event is not available.")
    return event


def _host(event, actor):
    if event.host_id != actor.pk and not _administrator(actor):
        raise PermissionDenied("Only the host or an administrator can do this.")


def _member(event, actor):
    participation = models.Participation.objects.filter(event=event, person=actor).first()
    if participation is None:
        raise PermissionDenied("Only event participants can do this.")
    return participation


def _editable(event):
    if event.stage == models.Event.Stage.CLOSED:
        raise ValidationError("Reopen the event before making this change.")


def _contributor(event, actor):
    _editable(event)
    if event.stage == models.Event.Stage.STARTED:
        _host(event, actor)
    elif not _administrator(actor):
        _member(event, actor)


def _administrator(actor):
    return models.Person.objects.select_for_update().filter(
        pk=actor.pk, is_administrator=True
    ).exists()


def _audit(actor, action, target):
    if _administrator(actor):
        models.AuditEntry.objects.create(actor=actor, action=action, target=str(target))


@transaction.atomic
def initialize_administrator(actor, timezone_name):
    if actor.is_guest:
        raise PermissionDenied("A guest cannot be an administrator.")
    _, created = models.SystemConfiguration.objects.get_or_create(
        pk=1, defaults={"timezone": _timezone(timezone_name)}
    )
    if not created:
        raise ValidationError("Initial administrator setup is already complete.")
    actor.is_administrator = True
    actor.save(update_fields=("is_administrator",))
    _audit(actor, "initialize administrator", actor.pk)


@transaction.atomic
def set_administrator(actor, person_id, enabled):
    if type(enabled) is not bool:
        raise ValidationError("Administrator status must be true or false.")
    administrators = list(
        models.Person.objects.select_for_update().filter(is_administrator=True).order_by("pk")
    )
    if not any(person.pk == actor.pk for person in administrators):
        raise PermissionDenied("The administrator is no longer active.")
    person = models.Person.objects.select_for_update().get(pk=person_id)
    if person.is_guest:
        raise ValidationError("A guest cannot be an administrator.")
    if person.is_administrator and not enabled and len(administrators) == 1:
        raise ValidationError("At least one administrator must remain.")
    if person.is_administrator != enabled:
        models.AuditEntry.objects.create(
            actor=actor,
            action="appoint administrator" if enabled else "remove administrator",
            target=str(person.pk),
        )
        person.is_administrator = enabled
        person.save(update_fields=("is_administrator",))


@transaction.atomic
def set_system_timezone(actor, timezone_name):
    if not _administrator(actor):
        raise PermissionDenied("Only administrators can change the system time zone.")
    configuration = models.SystemConfiguration.objects.select_for_update().get(pk=1)
    configuration.timezone = _timezone(timezone_name)
    configuration.save(update_fields=("timezone",))
    _audit(actor, "change system time zone", configuration.pk)


@transaction.atomic
def edit_profile(actor, *, name, location="", phone=""):
    person = models.Person.objects.select_for_update().get(pk=actor.pk)
    person.name = _text(name, "Name")
    person.location = _optional_text(location, "Location")
    person.phone = _optional_text(phone, "Phone")
    person.full_clean()
    person.save(update_fields=("name", "location", "phone"))
    _audit(actor, "edit own profile", person.pk)
    return person


@transaction.atomic
def administrator_edit_profile(actor, person_id, *, name, location="", phone=""):
    if not _administrator(actor):
        raise PermissionDenied("Only administrators can manage other profiles.")
    person = models.Person.objects.select_for_update().get(pk=person_id, is_guest=False)
    person.name = _text(name, "Name")
    person.location = _optional_text(location, "Location")
    person.phone = _optional_text(phone, "Phone")
    person.full_clean()
    person.save(update_fields=("name", "location", "phone"))
    _audit(actor, "edit profile", person.pk)
    return person


@transaction.atomic
def join_as_guest(event_id, verified, name=None):
    if not verified.is_anonymous:
        raise PermissionDenied("An anonymous Supabase session is required.")
    event = _locked_event(event_id)
    if event.stage == models.Event.Stage.CLOSED:
        raise ValidationError("A closed event cannot be joined.")
    if models.Identity.objects.filter(subject=verified.subject).exists():
        raise ValidationError("This anonymous identity is already associated with a guest.")
    supplied_name = name is not None
    if supplied_name:
        name = _text(name, "Name")
    index = 1
    while True:
        candidate = name if supplied_name else f"Guest{index:02}"
        if not supplied_name and models.Person.objects.filter(name__iexact=candidate).exists():
            index += 1
            continue
        try:
            with transaction.atomic():
                person = models.Person(name=candidate, is_guest=True, guest_event=event)
                person.full_clean()
                person.save()
            break
        except ValidationError:
            if supplied_name or not models.Person.objects.filter(name__iexact=candidate).exists():
                raise
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
            if constraint != "unique_person_name":
                raise
            if supplied_name:
                raise ValidationError("That name is already in use.") from exc
        index += 1
    link = models.Identity.objects.create(
        subject=verified.subject, person=person, last_success_at=timezone.now()
    )
    models.SessionGrant.objects.create(session_id=verified.session_id, identity=link)
    models.Participation.objects.create(event=event, person=person)
    return person


@transaction.atomic
def inactive_guests(event_id, verified):
    if not verified.is_anonymous:
        raise PermissionDenied("An anonymous Supabase session is required.")
    event = _locked_event(event_id)
    if event.stage != models.Event.Stage.STARTED:
        raise ValidationError("Guest claims are available only during a started event.")
    cutoff = timezone.now() - timedelta(minutes=1)
    return list(
        event.guest_identities.filter(
            identities__revoked_at__isnull=True, participations__event=event
        )
        .annotate(last_seen=Max("identities__last_success_at"))
        .filter(last_seen__lte=cutoff).order_by("name").values("id", "name")
    )


@transaction.atomic
def claim_guest(event_id, verified, person_id):
    if not verified.is_anonymous:
        raise PermissionDenied("An anonymous Supabase session is required.")
    event = _locked_event(event_id)
    if event.stage != models.Event.Stage.STARTED:
        raise ValidationError("Guest claims are available only during a started event.")
    if models.Identity.objects.filter(subject=verified.subject).exists():
        raise ValidationError("This anonymous identity is already associated with a guest.")
    person = event.guest_identities.select_for_update().get(pk=person_id, is_guest=True)
    last_seen = person.identities.filter(revoked_at__isnull=True).aggregate(
        latest=Max("last_success_at")
    )["latest"]
    if last_seen is None or last_seen > timezone.now() - timedelta(minutes=1):
        raise ValidationError("That guest is not inactive.")
    link = models.Identity.objects.create(
        subject=verified.subject, person=person, last_success_at=timezone.now()
    )
    models.SessionGrant.objects.create(session_id=verified.session_id, identity=link)
    return person


@transaction.atomic
def finish_guest_conversion(verified):
    if verified.is_anonymous:
        raise PermissionDenied("The Supabase identity must first be converted to a profile.")
    initial = models.Identity.objects.select_related("person").get(
        subject=verified.subject, revoked_at__isnull=True
    )
    if initial.person.guest_event_id is not None:
        models.Event.objects.select_for_update().get(pk=initial.person.guest_event_id)
    person = models.Person.objects.select_for_update().get(pk=initial.person_id)
    link = models.Identity.objects.select_for_update().get(
        pk=initial.pk, revoked_at__isnull=True
    )
    grant = models.SessionGrant.objects.select_for_update().get(
        session_id=verified.session_id, identity=link, revoked_at__isnull=True
    )
    if not person.is_guest:
        return person
    now = timezone.now()
    models.SessionGrant.objects.filter(identity__person=person, revoked_at__isnull=True).exclude(
        pk=grant.pk
    ).update(revoked_at=now)
    models.Identity.objects.filter(person=person, revoked_at__isnull=True).exclude(
        pk=link.pk
    ).update(revoked_at=now)
    person.is_guest = False
    person.guest_event = None
    person.save(update_fields=("is_guest", "guest_event"))
    return person


@transaction.atomic
def create_event(
    actor, *, title, date, location, timezone_name, description="", suggested_start_time=None
):
    if actor.is_guest:
        raise PermissionDenied("Only profile users can host events.")
    event = models.Event(
        host=actor, title=_text(title, "Title"), date=date,
        location=_text(location, "Location"), timezone=_timezone(timezone_name),
        description=_optional_text(description, "Description"), suggested_start_time=suggested_start_time,
    )
    event.full_clean()
    event.save()
    models.Participation.objects.create(event=event, person=actor)
    defaults = list(models.DefaultCriterion.objects.order_by("pk"))
    if not defaults:
        raise ValidationError("At least one default criterion must be configured.")
    models.Criterion.objects.bulk_create(
        [models.Criterion(event=event, name=default.name) for default in defaults]
    )
    _audit(actor, "create event", event.pk)
    return event


@transaction.atomic
def join_event(event_id, actor):
    event = _locked_event(event_id)
    if event.stage == models.Event.Stage.CLOSED:
        raise ValidationError("A closed event cannot be joined.")
    if actor.is_guest and actor.guest_event_id != event.pk:
        raise PermissionDenied("Guests can participate in only their own event.")
    participation, _ = models.Participation.objects.get_or_create(event=event, person=actor)
    return participation


@transaction.atomic
def edit_event(
    event_id, actor, *, title, date, location, timezone_name, description="", suggested_start_time=None
):
    event = _locked_event(event_id)
    _host(event, actor)
    _editable(event)
    event.title = _text(title, "Title")
    event.date = date
    event.location = _text(location, "Location")
    event.timezone = _timezone(timezone_name)
    event.description = _optional_text(description, "Description")
    event.suggested_start_time = suggested_start_time
    event.full_clean()
    event.save()
    _audit(actor, "edit event", event.pk)
    return event


@transaction.atomic
def start_event(event_id, actor):
    event = _locked_event(event_id)
    _host(event, actor)
    if event.stage != models.Event.Stage.PENDING:
        raise ValidationError("Only a pending event can be started.")
    if not event.participants.exclude(person_id=event.host_id).exists():
        raise ValidationError("At least one other participant must join.")
    if event.beers.filter(deleted_at__isnull=True).count() < 2:
        raise ValidationError("At least two beers are required.")
    if not event.criteria.filter(removed_at__isnull=True).exists():
        raise ValidationError("At least one criterion is required.")
    event.stage = models.Event.Stage.STARTED
    event.save(update_fields=("stage",))
    _audit(actor, "start event", event.pk)
    return event


@transaction.atomic
def close_event(event_id, actor):
    event = _locked_event(event_id)
    _host(event, actor)
    if event.stage != models.Event.Stage.STARTED:
        raise ValidationError("Only a started event can be closed.")
    event.stage = models.Event.Stage.CLOSED
    event.has_been_closed = True
    event.scoring_generation += 1
    event.save(update_fields=("stage", "has_been_closed", "scoring_generation"))
    _audit(actor, "close event", event.pk)
    return event


@transaction.atomic
def reopen_event(event_id, actor):
    event = _locked_event(event_id)
    _host(event, actor)
    if event.stage != models.Event.Stage.CLOSED:
        raise ValidationError("Only a closed event can be reopened.")
    event.stage = models.Event.Stage.STARTED
    event.save(update_fields=("stage",))
    _audit(actor, "reopen event", event.pk)
    return event


@transaction.atomic
def add_beer(event_id, actor, *, name, company="", type="", origin=""):
    event = _locked_event(event_id)
    _contributor(event, actor)
    beer = models.Beer(
        event=event, creator=actor, name=_text(name, "Beer name"),
        company=_optional_text(company, "Company"),
        type=_optional_text(type, "Type"), origin=_optional_text(origin, "Origin"),
    )
    beer.full_clean()
    beer.save()
    _audit(actor, "add beer", beer.pk)
    return beer


@transaction.atomic
def edit_beer(event_id, actor, beer_id, *, name, company="", type="", origin=""):
    event = _locked_event(event_id)
    _contributor(event, actor)
    beer = event.beers.get(pk=beer_id, deleted_at__isnull=True)
    previous = (beer.name, beer.company, beer.type, beer.origin)
    beer.name = _text(name, "Beer name")
    beer.company = _optional_text(company, "Company")
    beer.type = _optional_text(type, "Type")
    beer.origin = _optional_text(origin, "Origin")
    if previous != (beer.name, beer.company, beer.type, beer.origin):
        beer.revision += 1
    beer.full_clean()
    beer.save()
    _audit(actor, "edit beer", beer.pk)
    return beer


def _confirm_deletion(first_confirmation, second_confirmation):
    if first_confirmation is not True or second_confirmation is not True:
        raise ValidationError("Both deletion warnings must be confirmed.")


@transaction.atomic
def delete_event(event_id, actor, *, first_confirmation, second_confirmation):
    event = _locked_event(event_id)
    _host(event, actor)
    _confirm_deletion(first_confirmation, second_confirmation)
    event.deleted_at = timezone.now()
    event.scoring_generation += 1
    event.save(update_fields=("deleted_at", "scoring_generation"))
    _audit(actor, "delete event", event.pk)


@transaction.atomic
def restore_event(event_id, actor):
    event = models.Event.objects.select_for_update().get(pk=event_id)
    _host(event, actor)
    if event.deleted_at is None:
        raise ValidationError("This event is not deleted.")
    event.deleted_at = None
    event.save(update_fields=("deleted_at",))
    _audit(actor, "restore event", event.pk)


@transaction.atomic
def delete_beer(event_id, actor, beer_id, *, first_confirmation, second_confirmation):
    event = _locked_event(event_id)
    if event.stage != models.Event.Stage.STARTED:
        raise ValidationError("Beer deletion is allowed only during an event.")
    beer = event.beers.get(pk=beer_id, deleted_at__isnull=True)
    if actor.pk not in (event.host_id, beer.creator_id) and not _administrator(actor):
        raise PermissionDenied("Only the host or beer creator can delete this beer.")
    _confirm_deletion(first_confirmation, second_confirmation)
    beer.deleted_at = timezone.now()
    beer.revision += 1
    beer.save(update_fields=("deleted_at", "revision"))
    _audit(actor, "delete beer", beer.pk)


@transaction.atomic
def restore_beer(event_id, actor, beer_id):
    event = _locked_event(event_id)
    _editable(event)
    _host(event, actor)
    beer = event.beers.get(pk=beer_id, deleted_at__isnull=False)
    beer.deleted_at = None
    beer.revision += 1
    beer.save(update_fields=("deleted_at", "revision"))
    for visit in beer.visits.filter(declined=False):
        _ensure_default_ratings(event, visit)
    _audit(actor, "restore beer", beer.pk)


@transaction.atomic
def add_criterion(event_id, actor, *, name, weight=5, save_default=False):
    event = _locked_event(event_id)
    _contributor(event, actor)
    if type(weight) is not int or not 1 <= weight <= 10:
        raise ValidationError("Criterion weight must be a whole number from 1 to 10.")
    if weight != 5:
        _host(event, actor)
    name = _text(name, "Criterion name")
    criterion = models.Criterion(event=event, name=name, weight=weight)
    criterion.full_clean()
    criterion.save()
    if save_default and not models.DefaultCriterion.objects.filter(name__iexact=name).exists():
        try:
            with transaction.atomic():
                models.DefaultCriterion.objects.create(name=name)
        except IntegrityError:
            if not models.DefaultCriterion.objects.filter(name__iexact=name).exists():
                raise
    visits = models.BeerVisit.objects.filter(
        beer__event=event, beer__deleted_at__isnull=True, declined=False
    )
    models.Rating.objects.bulk_create(
        [models.Rating(visit=visit, criterion=criterion) for visit in visits]
    )
    _audit(actor, "add criterion", criterion.pk)
    return criterion


@transaction.atomic
def remove_criterion(event_id, actor, criterion_id):
    event = _locked_event(event_id)
    _contributor(event, actor)
    criterion = event.criteria.get(pk=criterion_id, removed_at__isnull=True)
    if event.criteria.filter(removed_at__isnull=True).count() <= 1:
        raise ValidationError("The last criterion cannot be removed.")
    criterion.removed_at = timezone.now()
    criterion.revision += 1
    criterion.save(update_fields=("removed_at", "revision"))
    _audit(actor, "remove criterion", criterion.pk)


@transaction.atomic
def restore_criterion(event_id, actor, criterion_id):
    event = _locked_event(event_id)
    _editable(event)
    _host(event, actor)
    criterion = event.criteria.get(pk=criterion_id, removed_at__isnull=False)
    criterion.removed_at = None
    criterion.revision += 1
    criterion.full_clean()
    criterion.save(update_fields=("removed_at", "revision"))
    for visit in models.BeerVisit.objects.filter(
        beer__event=event, beer__deleted_at__isnull=True, declined=False
    ):
        models.Rating.objects.get_or_create(visit=visit, criterion=criterion)
    _audit(actor, "restore criterion", criterion.pk)
    return criterion


@transaction.atomic
def rename_criterion(event_id, actor, criterion_id, name):
    event = _locked_event(event_id)
    _contributor(event, actor)
    old = event.criteria.get(pk=criterion_id, removed_at__isnull=True)
    name = _text(name, "Criterion name")
    if name == old.name:
        return old
    old.removed_at = timezone.now()
    old.revision += 1
    old.save(update_fields=("removed_at", "revision"))
    renamed = models.Criterion(event=event, name=name, weight=old.weight)
    renamed.full_clean()
    renamed.save()
    models.Rating.objects.bulk_create(
        [
            models.Rating(visit_id=rating.visit_id, criterion=renamed, score=rating.score)
            for rating in old.ratings.all()
        ]
    )
    for visit in models.BeerVisit.objects.filter(
        beer__event=event, beer__deleted_at__isnull=True, declined=False
    ):
        models.Rating.objects.get_or_create(visit=visit, criterion=renamed)
    _audit(actor, "rename criterion", renamed.pk)
    return renamed


@transaction.atomic
def set_criterion_weight(event_id, actor, criterion_id, weight):
    event = _locked_event(event_id)
    _editable(event)
    _host(event, actor)
    if type(weight) is not int or not 1 <= weight <= 10:
        raise ValidationError("Criterion weight must be a whole number from 1 to 10.")
    criterion = event.criteria.get(pk=criterion_id, removed_at__isnull=True)
    if criterion.weight != weight:
        criterion.revision += 1
    criterion.weight = weight
    criterion.full_clean()
    criterion.save(update_fields=("weight", "revision"))
    _audit(actor, "change criterion weight", criterion.pk)


@transaction.atomic
def open_beer(event_id, actor, beer_id):
    event = _locked_event(event_id)
    if event.stage != models.Event.Stage.STARTED:
        raise ValidationError("Ratings are available only in a started event.")
    participation = _member(event, actor)
    beer = event.beers.get(pk=beer_id, deleted_at__isnull=True)
    visit, _ = models.BeerVisit.objects.get_or_create(participation=participation, beer=beer)
    if not visit.declined:
        _ensure_default_ratings(event, visit)
    return visit


def _ensure_default_ratings(event, visit):
    existing = set(visit.ratings.values_list("criterion_id", flat=True))
    missing = event.criteria.filter(removed_at__isnull=True).exclude(pk__in=existing)
    models.Rating.objects.bulk_create(
        [models.Rating(visit=visit, criterion=criterion) for criterion in missing]
    )


@transaction.atomic
def set_beer_declined(event_id, actor, beer_id, declined, *, expected=None):
    if type(declined) is not bool:
        raise ValidationError("The decline choice must be true or false.")
    if expected is not None:
        if (
            not isinstance(expected, dict) or set(expected) != {"event", "beer", "criteria"}
            or any(type(expected[key]) is not int or expected[key] < 0 for key in ("event", "beer"))
            or not isinstance(expected["criteria"], dict)
            or any(
                not isinstance(key, str) or not key.isascii() or not key.isdecimal()
                or type(value) is not int or value < 0
                for key, value in expected["criteria"].items()
            )
        ):
            raise ValidationError("Invalid decline revision information.")
        event = _locked_event(event_id)
        _member(event, actor)
        beer = event.beers.filter(pk=beer_id, deleted_at__isnull=True).first()
        criteria = {
            str(item.pk): item.revision
            for item in event.criteria.filter(removed_at__isnull=True)
        }
        if (
            beer is None or event.scoring_generation != expected["event"]
            or beer.revision != expected["beer"] or criteria != expected["criteria"]
        ):
            raise StaleRating
    visit = open_beer(event_id, actor, beer_id)
    visit.declined = declined
    visit.save(update_fields=("declined",))
    if not declined:
        _ensure_default_ratings(visit.beer.event, visit)


@transaction.atomic
def set_rating(event_id, actor, beer_id, criterion_id, score, *, expected=None):
    if score is not None and (type(score) is not int or not 1 <= score <= 10):
        raise ValidationError("Rating score must be a whole number from 1 to 10.")
    if expected is not None:
        if (
            not isinstance(expected, dict)
            or set(expected) != {"event", "beer", "criterion"}
            or any(type(value) is not int or value < 0 for value in expected.values())
        ):
            raise ValidationError("Invalid rating revision information.")
        event = _locked_event(event_id)
        _member(event, actor)
        beer = event.beers.filter(pk=beer_id, deleted_at__isnull=True).first()
        criterion = event.criteria.filter(pk=criterion_id, removed_at__isnull=True).first()
        if (
            beer is None or criterion is None or event.scoring_generation != expected["event"]
            or beer.revision != expected["beer"] or criterion.revision != expected["criterion"]
        ):
            raise StaleRating
    visit = open_beer(event_id, actor, beer_id)
    if visit.declined:
        raise ValidationError("Change the whole-beer decline before rating a criterion.")
    rating = visit.ratings.get(criterion_id=criterion_id, criterion__removed_at__isnull=True)
    rating.score = score
    rating.save(update_fields=("score",))


@transaction.atomic
def leaderboard(event):
    event = _locked_event(event.pk)
    criteria = tuple(
        scoring.Criterion(item.pk, item.weight)
        for item in event.criteria.filter(removed_at__isnull=True).order_by("pk")
    )
    beers = []
    for beer in event.beers.filter(deleted_at__isnull=True).order_by("pk"):
        ratings = models.Rating.objects.filter(
            visit__beer=beer, visit__declined=False, criterion__removed_at__isnull=True,
            score__isnull=False,
        ).values_list("visit__participation__person_id", "criterion_id", "score")
        beers.append(
            scoring.BeerRatings(
                beer.pk, tuple(scoring.Rating(person, criterion, score) for person, criterion, score in ratings)
            )
        )
    return scoring.calculate_leaderboard(criteria, tuple(beers))
