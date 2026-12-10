import json
import hashlib
import re
import secrets
from io import BytesIO
from functools import wraps
from urllib.parse import urlsplit

import qrcode
import qrcode.image.svg
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import FileResponse, HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import identity, merge, models, pictures, scoring, services


def _verified(request):
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        raise identity.InvalidIdentity("A bearer token is required.")
    return identity.verify_access_token(
        settings.SUPABASE_URL, settings.SUPABASE_PUBLISHABLE_KEY, authorization[7:]
    )


def _actor(verified):
    link = models.Identity.objects.select_related("person").filter(
        subject=verified.subject, revoked_at__isnull=True
    ).first()
    if link is None or link.person.is_guest != verified.is_anonymous:
        raise PermissionDenied("An active profile or guest identity is required.")
    grant = models.SessionGrant.objects.filter(session_id=verified.session_id).first()
    if grant is None and not verified.is_anonymous:
        grant, _ = models.SessionGrant.objects.get_or_create(
            session_id=verified.session_id, defaults={"identity": link}
        )
    if grant is None or grant.identity_id != link.pk or grant.revoked_at is not None:
        raise PermissionDenied("This session does not have access to the identity.")
    return link.person


def _payload(request):
    if request.content_type != "application/json":
        raise ValidationError("Content-Type must be application/json.")
    if len(request.body) > 65536:
        raise ValidationError("The request is too large.")
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValidationError("Invalid JSON.") from exc
    if not isinstance(data, dict):
        raise ValidationError("A JSON object is required.")
    return data


def _check_offline_precondition(request, actor, kwargs):
    raw = request.headers.get("X-Offline-Precondition")
    if not raw:
        return
    try:
        expected = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValidationError("Invalid offline revision information.") from exc
    if not isinstance(expected, dict) or set(expected) - {
        "event_id", "event", "beer_id", "beer", "criterion_id", "criterion"
    }:
        raise ValidationError("Invalid offline revision information.")
    if any(type(value) is not int or value < 0 for value in expected.values()):
        raise ValidationError("Invalid offline revision information.")
    if expected.get("event_id") != kwargs.get("event_id") or "event" not in expected:
        raise ValidationError("Invalid offline event.")
    if actor.is_guest and actor.guest_event_id != expected["event_id"]:
        raise PermissionDenied("Guests can access only their own event.")
    event = services._locked_event(expected["event_id"])
    if event.stage == models.Event.Stage.CLOSED or event.scoring_generation != expected["event"]:
        raise services.StaleRating
    for kind, relation in (("beer", event.beers), ("criterion", event.criteria)):
        identifier = f"{kind}_id"
        if identifier in kwargs:
            if expected.get(identifier) != kwargs[identifier] or kind not in expected:
                raise ValidationError("Invalid offline revision information.")
            filters = {"pk": expected[identifier]}
            filters["deleted_at__isnull" if kind == "beer" else "removed_at__isnull"] = True
            item = relation.filter(**filters).first()
            if item is None or item.revision != expected[kind]:
                raise services.StaleRating


def _idempotent_submission(request, actor, data, view, args, kwargs):
    key = request.headers.get("Idempotency-Key", "")
    if not re.fullmatch(r"[0-9a-f]{32}", key):
        raise ValidationError("Invalid submission identifier.")
    payload_hash = hashlib.sha256(request.body).hexdigest()
    with transaction.atomic():
        receipt, created = models.SubmissionReceipt.objects.get_or_create(
            key=key, defaults={"person": actor, "path": request.path, "payload_hash": payload_hash},
        )
        if not created:
            if (
                receipt.person_id != actor.pk or receipt.path != request.path
                or receipt.payload_hash != payload_hash
            ):
                raise ValidationError("Submission identifier was already used.")
            if receipt.response is None or receipt.status is None:
                raise ValidationError("The previous submission has not completed.")
            return JsonResponse(receipt.response, status=receipt.status)
        _check_offline_precondition(request, actor, kwargs)
        response = view(request, actor, data, *args, **kwargs)
        if not isinstance(response, JsonResponse) or not 200 <= response.status_code < 300:
            raise ValidationError("The submission could not be recorded.")
        receipt.response = json.loads(response.content)
        receipt.status = response.status_code
        receipt.save(update_fields=("response", "status"))
        return response


def endpoint(*, methods, profile=True, multipart=False):
    def decorate(view):
        @csrf_exempt
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not request.is_secure():
                host = urlsplit(f"//{request.get_host()}").hostname
                local_debug = (
                    settings.DEBUG and host in ("localhost", "127.0.0.1", "::1")
                    and request.META.get("REMOTE_ADDR") in ("127.0.0.1", "::1")
                )
                if not local_debug:
                    return JsonResponse({"error": "HTTPS is required."}, status=400)
            if request.method not in methods:
                response = JsonResponse({"error": "Method not allowed."}, status=405)
                response["Allow"] = ", ".join(methods)
                return response
            try:
                verified = _verified(request)
                actor = _actor(verified) if profile else verified
                expected_person = request.headers.get("X-Expected-Person")
                if profile and expected_person is not None:
                    if not re.fullmatch(r"[1-9][0-9]{0,18}", expected_person) or int(expected_person) != actor.pk:
                        raise PermissionDenied("The signed-in profile changed; retry with the original profile.")
                if request.method == "POST" and multipart:
                    if request.content_type != "multipart/form-data":
                        raise ValidationError("A multipart image upload is required.")
                    data = {}
                else:
                    data = _payload(request) if request.method == "POST" else {}
                if profile and not multipart and request.method == "POST" and request.headers.get("Idempotency-Key"):
                    response = _idempotent_submission(request, actor, data, view, args, kwargs)
                else:
                    response = view(request, actor, data, *args, **kwargs)
                if profile and actor.is_guest and response.status_code < 400:
                    models.Identity.objects.filter(
                        subject=verified.subject, revoked_at__isnull=True, person=actor
                    ).update(last_success_at=timezone.now())
                return response
            except identity.InvalidIdentity:
                return JsonResponse({"error": "Authentication required."}, status=401)
            except (identity.IdentityProviderUnavailable, ImproperlyConfigured):
                return JsonResponse({"error": "Identity service unavailable or not configured."}, status=503)
            except PermissionDenied as exc:
                return JsonResponse({"error": str(exc) or "Permission denied."}, status=403)
            except ValidationError as exc:
                return JsonResponse({"errors": exc.messages}, status=400)
            except services.StaleRating:
                return JsonResponse({"discard": True}, status=409)
            except ObjectDoesNotExist:
                return JsonResponse({"error": "Not found."}, status=404)
        return wrapped
    return decorate


@endpoint(methods=("POST",), profile=False)
def create_profile(request, verified, data):
    if verified.is_anonymous:
        raise PermissionDenied("Anonymous identities cannot create profiles this way.")
    name = services._text(data.get("name"), "Name")
    try:
        with transaction.atomic():
            if models.Identity.objects.filter(subject=verified.subject).exists():
                raise ValidationError("This identity already has a profile.")
            person = models.Person(name=name)
            person.full_clean()
            person.save()
            link = models.Identity.objects.create(subject=verified.subject, person=person)
            models.SessionGrant.objects.create(session_id=verified.session_id, identity=link)
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
        if constraint in {"unique_person_name", "tasting_project_identity_subject_key"}:
            raise ValidationError("The name or identity is already in use.") from exc
        raise
    return JsonResponse({"id": person.pk, "name": person.name}, status=201)


@endpoint(methods=("GET", "POST"))
def profile(request, actor, data):
    if request.method == "POST":
        actor = services.edit_profile(
            actor, name=data.get("name"), location=data.get("location", ""),
            phone=data.get("phone", ""),
        )
    return JsonResponse({
        "id": actor.pk, "name": actor.name, "location": actor.location,
        "phone": actor.phone, "is_administrator": actor.is_administrator, "is_guest": actor.is_guest,
        "has_picture": bool(actor.picture),
        "initial_setup_required": (
            not actor.is_guest and not models.SystemConfiguration.objects.filter(pk=1).exists()
        ),
    })


@endpoint(methods=("POST",))
def initial_administrator(request, actor, data):
    configured = settings.INITIAL_ADMIN_TOKEN
    supplied = data.get("setup_token")
    if (
        len(configured) < 32 or not configured.isascii() or not isinstance(supplied, str)
        or not supplied.isascii() or not secrets.compare_digest(configured, supplied)
    ):
        raise PermissionDenied("Initial administrator setup is not authorized.")
    services.initialize_administrator(actor, data.get("timezone"))
    return JsonResponse({"ok": True})


@endpoint(methods=("GET",))
def administration(request, actor, data):
    with transaction.atomic():
        if not services._administrator(actor):
            raise PermissionDenied("Administrator access is required.")
        configuration = models.SystemConfiguration.objects.get(pk=1)
        profiles = list(models.Person.objects.filter(is_guest=False).order_by("name").values(
            "id", "name", "location", "phone", "is_administrator"
        ))
        return JsonResponse({"timezone": configuration.timezone, "profiles": profiles})


@endpoint(methods=("POST",))
def administrator_timezone(request, actor, data):
    services.set_system_timezone(actor, data.get("timezone"))
    return JsonResponse({"ok": True})


@endpoint(methods=("POST",))
def administrator_profile(request, actor, data, person_id, action):
    if action == "edit":
        services.administrator_edit_profile(
            actor, person_id, name=data.get("name"), location=data.get("location", ""),
            phone=data.get("phone", ""),
        )
    elif action == "role":
        services.set_administrator(actor, person_id, data.get("is_administrator"))
    else:
        raise ObjectDoesNotExist
    return JsonResponse({"ok": True})


@endpoint(methods=("GET", "POST"))
def events(request, actor, data):
    if request.method == "GET":
        entries = models.Event.objects.filter(deleted_at__isnull=True).order_by("pk")
        if actor.is_guest:
            entries = entries.filter(pk=actor.guest_event_id)
        return JsonResponse({"events": [
            {"id": event.pk, "title": event.title, "date": event.date.isoformat(),
             "location": event.location, "stage": event.stage, "has_picture": bool(event.picture)}
            for event in entries
        ]})
    configuration = models.SystemConfiguration.objects.filter(pk=1).first()
    timezone_name = data.get("timezone") or (configuration.timezone if configuration else None)
    event = services.create_event(
        actor, title=data.get("title"), date=data.get("date"), location=data.get("location"),
        timezone_name=timezone_name, description=data.get("description", ""),
        suggested_start_time=data.get("suggested_start_time"),
    )
    return JsonResponse({"id": event.pk}, status=201)


@endpoint(methods=("GET",))
def event_detail(request, actor, data, event_id):
    with transaction.atomic():
        event = services._locked_event(event_id)
        if actor.is_guest and actor.guest_event_id != event.pk:
            raise PermissionDenied("Guests can access only their own event.")
        member = event.participants.filter(person=actor).exists()
        administrator = services._administrator(actor)
        result = {
            "id": event.pk, "title": event.title, "description": event.description,
            "host_id": event.host_id,
            "date": event.date.isoformat(), "location": event.location, "timezone": event.timezone,
            "suggested_start_time": (
                event.suggested_start_time.isoformat() if event.suggested_start_time else None
            ),
            "stage": event.stage, "is_participant": member,
            "scoring_generation": event.scoring_generation,
            "has_picture": bool(event.picture),
        }
        if member or administrator:
            participants = list(event.participants.order_by("pk").values(
                "person_id", "person__name", "person__location", "person__picture"
            ))
            for participant in participants:
                participant["has_picture"] = bool(participant.pop("person__picture"))
            result["participants"] = participants
            beers = list(
                event.beers.filter(deleted_at__isnull=True).order_by("pk").values(
                    "id", "name", "company", "type", "origin", "creator_id", "revision", "picture"
                )
            )
            for beer in beers:
                beer["has_picture"] = bool(beer.pop("picture"))
            result["beers"] = beers
            result["criteria"] = list(
                event.criteria.filter(removed_at__isnull=True).order_by("pk").values("id", "name", "weight", "revision")
            )
            visits = models.BeerVisit.objects.filter(
                beer__event=event, beer__deleted_at__isnull=True,
            ).select_related("beer", "participation__person").order_by("pk")
            ratings = models.Rating.objects.filter(
                visit__in=visits, criterion__removed_at__isnull=True
            ).select_related("criterion").order_by("pk")
            by_visit = {}
            for rating in ratings:
                by_visit.setdefault(rating.visit_id, []).append({
                    "criterion": rating.criterion.name, "score": rating.score,
                })
            result["participant_ratings"] = [{
                "person": visit.participation.person.name, "beer": visit.beer.name,
                "declined": visit.declined,
                "ratings": [] if visit.declined else by_visit.get(visit.pk, []),
            } for visit in visits]
        if event.host_id == actor.pk or administrator:
            result["deleted_beers"] = list(
                event.beers.filter(deleted_at__isnull=False).order_by("pk").values("id", "name")
            )
            result["removed_criteria"] = list(
                event.criteria.filter(removed_at__isnull=False).order_by("pk").values("id", "name")
            )
        return JsonResponse(result)


def _picture_response(instance):
    if not instance.picture or not instance.picture_content_type:
        raise ObjectDoesNotExist
    response = FileResponse(instance.picture.open("rb"), content_type=instance.picture_content_type)
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response["Cache-Control"] = "private, no-store"
    return response


@endpoint(methods=("GET", "POST"), multipart=True)
def event_picture(request, actor, data, event_id):
    if request.method == "POST":
        pictures.set_event_picture(event_id, actor, request.FILES.get("picture"))
        return JsonResponse({"ok": True})
    with transaction.atomic():
        event = services._locked_event(event_id)
        if actor.is_guest and actor.guest_event_id != event.pk:
            raise PermissionDenied("Guests can access only their own event.")
        return _picture_response(event)


@endpoint(methods=("GET", "POST"), multipart=True)
def beer_picture(request, actor, data, event_id, beer_id):
    if request.method == "POST":
        pictures.set_beer_picture(event_id, actor, beer_id, request.FILES.get("picture"))
        return JsonResponse({"ok": True})
    with transaction.atomic():
        event = services._locked_event(event_id)
        if not services._administrator(actor):
            services._member(event, actor)
        beer = event.beers.get(pk=beer_id, deleted_at__isnull=True)
        return _picture_response(beer)


@endpoint(methods=("POST",), multipart=True)
def profile_picture_upload(request, actor, data):
    pictures.set_profile_picture(actor, request.FILES.get("picture"))
    return JsonResponse({"ok": True})


@endpoint(methods=("GET",))
def profile_picture(request, actor, data, person_id):
    with transaction.atomic():
        person = models.Person.objects.get(pk=person_id)
        if actor.pk != person.pk and not services._administrator(actor):
            shared = models.Participation.objects.filter(
                person=person, event__deleted_at__isnull=True,
                event_id__in=models.Participation.objects.filter(person=actor).values("event_id"),
            ).exists()
            if not shared:
                raise PermissionDenied("Only event members can view this profile picture.")
        return _picture_response(person)


@endpoint(methods=("GET",))
def event_qr(request, actor, data, event_id):
    with transaction.atomic():
        event = services._locked_event(event_id)
        services._host(event, actor)
        event_url = request.build_absolute_uri(reverse("event-entry", args=(event_id,)))
        image = qrcode.make(event_url, image_factory=qrcode.image.svg.SvgPathFillImage)
        stream = BytesIO()
        image.save(stream)
        response = HttpResponse(stream.getvalue(), content_type="image/svg+xml")
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
        response["Cache-Control"] = "no-store"
        return response


@endpoint(methods=("GET",))
def deleted_events(request, actor, data):
    with transaction.atomic():
        entries = models.Event.objects.filter(deleted_at__isnull=False)
        if not services._administrator(actor):
            entries = entries.filter(host=actor)
        return JsonResponse({"events": list(entries.order_by("pk").values("id", "title", "stage"))})


@endpoint(methods=("POST",), profile=False)
def create_guest(request, verified, data, event_id):
    person = services.join_as_guest(event_id, verified, data.get("name"))
    return JsonResponse({"id": person.pk, "name": person.name}, status=201)


@endpoint(methods=("GET",), profile=False)
def claimable_guests(request, verified, data, event_id):
    return JsonResponse({"guests": services.inactive_guests(event_id, verified)})


@endpoint(methods=("POST",), profile=False)
def claim_guest(request, verified, data, event_id):
    if type(data.get("person_id")) is not int:
        raise ValidationError("A guest ID is required.")
    person = services.claim_guest(event_id, verified, data["person_id"])
    return JsonResponse({"id": person.pk, "name": person.name})


@endpoint(methods=("POST",), profile=False)
def finish_guest_conversion(request, verified, data):
    person = services.finish_guest_conversion(verified)
    return JsonResponse({"id": person.pk, "name": person.name})


def _merge_profile(data):
    profile_token = data.get("profile_access_token")
    verified = identity.verify_access_token(
        settings.SUPABASE_URL, settings.SUPABASE_PUBLISHABLE_KEY, profile_token
    )
    if verified.is_anonymous:
        raise PermissionDenied("Sign in to the destination profile.")
    return _actor(verified)


@endpoint(methods=("POST",), profile=False)
def prepare_merge(request, verified, data):
    profile = _merge_profile(data)
    draft, conflicts = merge.prepare(verified, profile, data.get("choices"))
    return JsonResponse({"id": draft.pk, "profile_name": profile.name, "conflicts": conflicts})


@endpoint(methods=("POST",), profile=False)
def commit_merge(request, verified, data):
    if type(data.get("draft_id")) is not int:
        raise ValidationError("A merge draft ID is required.")
    profile = _merge_profile(data)
    merge.commit(verified, profile, data["draft_id"])
    return JsonResponse({"ok": True})


@endpoint(methods=("POST",))
def edit_event(request, actor, data, event_id):
    services.edit_event(
        event_id, actor, title=data.get("title"), date=data.get("date"),
        location=data.get("location"), timezone_name=data.get("timezone"),
        description=data.get("description", ""),
        suggested_start_time=data.get("suggested_start_time"),
    )
    return JsonResponse({"ok": True})


@endpoint(methods=("POST",))
def event_action(request, actor, data, event_id, action):
    actions = {
        "join": services.join_event,
        "start": services.start_event,
        "close": services.close_event,
        "reopen": services.reopen_event,
        "restore": services.restore_event,
    }
    if action == "delete":
        services.delete_event(
            event_id, actor, first_confirmation=data.get("first_confirmation"),
            second_confirmation=data.get("second_confirmation"),
        )
        return JsonResponse({"ok": True})
    if action not in actions:
        raise ObjectDoesNotExist
    actions[action](event_id, actor)
    return JsonResponse({"ok": True})


@endpoint(methods=("POST",))
def add_beer(request, actor, data, event_id):
    beer = services.add_beer(
        event_id, actor, name=data.get("name"), company=data.get("company", ""),
        type=data.get("type", ""), origin=data.get("origin", ""),
    )
    return JsonResponse({"id": beer.pk}, status=201)


@endpoint(methods=("POST",))
def beer_action(request, actor, data, event_id, beer_id, action):
    if action == "edit":
        services.edit_beer(
            event_id, actor, beer_id, name=data.get("name"), company=data.get("company", ""),
            type=data.get("type", ""), origin=data.get("origin", ""),
        )
    elif action == "delete":
        services.delete_beer(
            event_id, actor, beer_id, first_confirmation=data.get("first_confirmation"),
            second_confirmation=data.get("second_confirmation"),
        )
    elif action == "restore":
        services.restore_beer(event_id, actor, beer_id)
    else:
        raise ObjectDoesNotExist
    return JsonResponse({"ok": True})


@endpoint(methods=("POST",))
def add_criterion(request, actor, data, event_id):
    save_default = data.get("save_default", False)
    if type(save_default) is not bool:
        raise ValidationError("save_default must be true or false.")
    criterion = services.add_criterion(
        event_id, actor, name=data.get("name"), weight=data.get("weight", 5),
        save_default=save_default,
    )
    return JsonResponse({"id": criterion.pk}, status=201)


@endpoint(methods=("POST",))
def criterion_action(request, actor, data, event_id, criterion_id, action):
    if action == "rename":
        criterion = services.rename_criterion(event_id, actor, criterion_id, data.get("name"))
        return JsonResponse({"id": criterion.pk})
    if action == "remove":
        services.remove_criterion(event_id, actor, criterion_id)
    elif action == "restore":
        services.restore_criterion(event_id, actor, criterion_id)
    elif action == "weight":
        services.set_criterion_weight(event_id, actor, criterion_id, data.get("weight"))
    else:
        raise ObjectDoesNotExist
    return JsonResponse({"ok": True})


@endpoint(methods=("POST",))
def rate_beer(request, actor, data, event_id, beer_id):
    if "criterion_id" not in data or "score" not in data or type(data["criterion_id"]) is not int:
        raise ValidationError("A criterion ID and score are required.")
    services.set_rating(
        event_id, actor, beer_id, data["criterion_id"], data["score"], expected=data.get("expected")
    )
    return JsonResponse({"ok": True})


@endpoint(methods=("POST",))
def open_beer(request, actor, data, event_id, beer_id):
    visit = services.open_beer(event_id, actor, beer_id)
    return JsonResponse({"declined": visit.declined, "ratings": [
        {"criterion_id": item.criterion_id, "score": item.score}
        for item in visit.ratings.filter(criterion__removed_at__isnull=True).order_by("criterion_id")
    ]})


@endpoint(methods=("POST",))
def decline_beer(request, actor, data, event_id, beer_id):
    services.set_beer_declined(
        event_id, actor, beer_id, data.get("declined"), expected=data.get("expected")
    )
    return JsonResponse({"ok": True})


@endpoint(methods=("GET",))
def leaderboard(request, actor, data, event_id):
    with transaction.atomic():
        event = services._locked_event(event_id)
        if not services._administrator(actor):
            services._member(event, actor)
        results = services.leaderboard(event)
        return JsonResponse({
            "beers": [
                {"id": beer.beer_id, "qualified": beer.qualified,
                 "total": scoring.round_for_display(beer.total),
                 "criteria": {
                     str(key): {
                         "minimum": item.minimum, "maximum": item.maximum,
                         "average": scoring.round_for_display(item.average),
                     } for key, item in beer.criteria.items()
                 }}
                for beer in results.beers
            ],
            "criterion_winners": results.criterion_winners,
            "overall_winners": results.overall_winners,
        })
