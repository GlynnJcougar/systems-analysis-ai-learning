from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET

from . import models, services


def _application(request, event_id=None):
    response = render(request, "tasting_project/home.html", {
        "browser_config": {
            "supabase_url": settings.SUPABASE_URL,
            "supabase_key": settings.SUPABASE_PUBLISHABLE_KEY,
            "event_id": event_id,
        }
    })
    response["Referrer-Policy"] = "no-referrer"
    response["Cache-Control"] = "no-store"
    return response


@require_GET
def home(request):
    return _application(request)


@require_GET
def event_entry(request, event_id):
    event = get_object_or_404(models.Event, pk=event_id, deleted_at__isnull=True)
    if event.stage == models.Event.Stage.CLOSED:
        return redirect("closed-event-results", event_id=event_id)
    return _application(request, event_id)


@require_GET
@transaction.atomic
def closed_event_results(request, event_id):
    event = get_object_or_404(
        models.Event.objects.select_for_update(),
        pk=event_id,
        stage=models.Event.Stage.CLOSED,
        deleted_at__isnull=True,
    )
    result = services.leaderboard(event)
    winners = event.beers.filter(pk__in=result.overall_winners).order_by("pk")
    return render(request, "tasting_project/closed_event.html", {"event": event, "winners": winners})
