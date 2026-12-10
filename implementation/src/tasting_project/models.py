from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower


class Person(models.Model):
    name = models.TextField()
    is_guest = models.BooleanField(default=False)
    guest_event = models.ForeignKey(
        "Event", null=True, blank=True, on_delete=models.PROTECT,
        related_name="guest_identities",
    )
    email = models.EmailField(blank=True)
    phone = models.TextField(blank=True)
    location = models.TextField(blank=True)
    picture = models.FileField(upload_to="profiles/", blank=True)
    picture_content_type = models.CharField(max_length=100, blank=True)
    is_administrator = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower("name"), name="unique_person_name"),
            models.CheckConstraint(
                condition=(
                    Q(is_guest=True, guest_event__isnull=False, is_administrator=False)
                    | Q(is_guest=False, guest_event__isnull=True)
                ),
                name="guest_event_and_role_consistent",
            ),
        ]


class Identity(models.Model):
    subject = models.UUIDField(unique=True)
    person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="identities")
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)


class SessionGrant(models.Model):
    session_id = models.UUIDField(unique=True)
    identity = models.ForeignKey(Identity, on_delete=models.PROTECT, related_name="sessions")
    revoked_at = models.DateTimeField(null=True, blank=True)


class MergeDraft(models.Model):
    guest_session = models.ForeignKey(SessionGrant, on_delete=models.PROTECT, related_name="merges")
    profile = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="guest_merges")
    event = models.ForeignKey("Event", on_delete=models.PROTECT, related_name="guest_merges")
    choices = models.JSONField(default=dict)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("guest_session", "profile", "event"), name="unique_guest_merge"
            ),
        ]


class SystemConfiguration(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    timezone = models.TextField()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(id=1), name="one_system_configuration"),
        ]


class AuditEntry(models.Model):
    actor = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="audit_entries")
    action = models.TextField()
    target = models.TextField()
    recorded_at = models.DateTimeField(auto_now_add=True)


class SubmissionReceipt(models.Model):
    key = models.CharField(max_length=32, primary_key=True)
    person = models.ForeignKey(Person, on_delete=models.PROTECT)
    path = models.TextField()
    payload_hash = models.CharField(max_length=64)
    response = models.JSONField(null=True)
    status = models.PositiveSmallIntegerField(null=True)


class Event(models.Model):
    class Stage(models.TextChoices):
        PENDING = "pending", "Pending"
        STARTED = "started", "Started"
        CLOSED = "closed", "Closed"

    host = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="hosted_events")
    title = models.TextField()
    description = models.TextField(blank=True)
    location = models.TextField()
    date = models.DateField()
    suggested_start_time = models.TimeField(null=True, blank=True)
    timezone = models.TextField()
    picture = models.FileField(upload_to="events/", blank=True)
    picture_content_type = models.CharField(max_length=100, blank=True)
    stage = models.CharField(max_length=7, choices=Stage.choices, default=Stage.PENDING)
    has_been_closed = models.BooleanField(default=False)
    scoring_generation = models.PositiveBigIntegerField(default=0)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(stage__in=("pending", "started", "closed")),
                name="valid_event_stage",
            ),
        ]


class Participation(models.Model):
    event = models.ForeignKey(Event, on_delete=models.PROTECT, related_name="participants")
    person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="participations")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("event", "person"), name="unique_event_person"),
        ]


class Beer(models.Model):
    event = models.ForeignKey(Event, on_delete=models.PROTECT, related_name="beers")
    creator = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="created_beers")
    name = models.TextField()
    company = models.TextField(blank=True)
    type = models.TextField(blank=True)
    origin = models.TextField(blank=True)
    picture = models.FileField(upload_to="beers/", blank=True)
    picture_content_type = models.CharField(max_length=100, blank=True)
    revision = models.PositiveBigIntegerField(default=0)
    deleted_at = models.DateTimeField(null=True, blank=True)


class DefaultCriterion(models.Model):
    name = models.TextField()

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower("name"), name="unique_default_criterion_name"),
        ]


class Criterion(models.Model):
    event = models.ForeignKey(Event, on_delete=models.PROTECT, related_name="criteria")
    name = models.TextField()
    weight = models.PositiveSmallIntegerField(
        default=5, validators=(MinValueValidator(1), MaxValueValidator(10))
    )
    revision = models.PositiveBigIntegerField(default=0)
    removed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                "event", Lower("name"), condition=Q(removed_at__isnull=True),
                name="unique_active_event_criterion",
            ),
            models.CheckConstraint(
                condition=Q(weight__gte=1, weight__lte=10),
                name="criterion_weight_range",
            ),
        ]


class BeerVisit(models.Model):
    participation = models.ForeignKey(
        Participation, on_delete=models.PROTECT, related_name="beer_visits"
    )
    beer = models.ForeignKey(Beer, on_delete=models.PROTECT, related_name="visits")
    declined = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("participation", "beer"), name="unique_participation_beer"
            ),
        ]


class Rating(models.Model):
    visit = models.ForeignKey(BeerVisit, on_delete=models.PROTECT, related_name="ratings")
    criterion = models.ForeignKey(Criterion, on_delete=models.PROTECT, related_name="ratings")
    score = models.PositiveSmallIntegerField(
        null=True, blank=True, default=5,
        validators=(MinValueValidator(1), MaxValueValidator(10)),
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("visit", "criterion"), name="unique_visit_criterion"),
            models.CheckConstraint(
                condition=Q(score__isnull=True) | Q(score__gte=1, score__lte=10),
                name="rating_score_range",
            ),
        ]
