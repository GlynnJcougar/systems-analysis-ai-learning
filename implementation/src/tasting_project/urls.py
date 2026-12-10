from django.urls import path

from . import api
from .views import closed_event_results, event_entry, home


urlpatterns = [
    path("", home, name="foundation"),
    path("events/<int:event_id>/", event_entry, name="event-entry"),
    path("events/<int:event_id>/results/", closed_event_results, name="closed-event-results"),
    path("api/profiles/", api.create_profile, name="api-profile"),
    path("api/profiles/finish-guest-conversion/", api.finish_guest_conversion, name="api-finish-guest-conversion"),
    path("api/guest-merge/prepare/", api.prepare_merge, name="api-prepare-merge"),
    path("api/guest-merge/commit/", api.commit_merge, name="api-commit-merge"),
    path("api/me/", api.profile, name="api-me"),
    path("api/initial-administrator/", api.initial_administrator, name="api-initial-administrator"),
    path("api/me/picture/", api.profile_picture_upload, name="api-profile-picture-upload"),
    path("api/people/<int:person_id>/picture/", api.profile_picture, name="api-profile-picture"),
    path("api/admin/", api.administration, name="api-administration"),
    path("api/admin/timezone/", api.administrator_timezone, name="api-administrator-timezone"),
    path("api/admin/profiles/<int:person_id>/<str:action>/", api.administrator_profile, name="api-administrator-profile"),
    path("api/events/", api.events, name="api-events"),
    path("api/events/deleted/", api.deleted_events, name="api-deleted-events"),
    path("api/events/<int:event_id>/", api.event_detail, name="api-event-detail"),
    path("api/events/<int:event_id>/qr/", api.event_qr, name="api-event-qr"),
    path("api/events/<int:event_id>/picture/", api.event_picture, name="api-event-picture"),
    path("api/events/<int:event_id>/guests/", api.create_guest, name="api-create-guest"),
    path("api/events/<int:event_id>/guests/claimable/", api.claimable_guests, name="api-claimable-guests"),
    path("api/events/<int:event_id>/guests/claim/", api.claim_guest, name="api-claim-guest"),
    path("api/events/<int:event_id>/edit/", api.edit_event, name="api-edit-event"),
    path("api/events/<int:event_id>/actions/<str:action>/", api.event_action, name="api-event-action"),
    path("api/events/<int:event_id>/beers/", api.add_beer, name="api-add-beer"),
    path("api/events/<int:event_id>/criteria/", api.add_criterion, name="api-add-criterion"),
    path("api/events/<int:event_id>/criteria/<int:criterion_id>/<str:action>/", api.criterion_action, name="api-criterion-action"),
    path("api/events/<int:event_id>/beers/<int:beer_id>/actions/<str:action>/", api.beer_action, name="api-beer-action"),
    path("api/events/<int:event_id>/beers/<int:beer_id>/open/", api.open_beer, name="api-open-beer"),
    path("api/events/<int:event_id>/beers/<int:beer_id>/picture/", api.beer_picture, name="api-beer-picture"),
    path("api/events/<int:event_id>/beers/<int:beer_id>/rate/", api.rate_beer, name="api-rate-beer"),
    path("api/events/<int:event_id>/beers/<int:beer_id>/decline/", api.decline_beer, name="api-decline-beer"),
    path("api/events/<int:event_id>/leaderboard/", api.leaderboard, name="api-leaderboard"),
]
