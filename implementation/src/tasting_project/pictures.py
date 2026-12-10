from uuid import uuid4

from PIL import Image, UnidentifiedImageError
from django.core.exceptions import ValidationError
from django.db import transaction

from . import models, services


def _save_picture(instance, uploaded):
    if uploaded is None:
        raise ValidationError("Select an image to upload.")
    try:
        with Image.open(uploaded) as image:
            content_type = Image.MIME.get(image.format, "")
            if not content_type.startswith("image/"):
                raise ValidationError("Select a supported image.")
            image.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValidationError("Select a valid image.") from exc
    uploaded.seek(0)
    instance.picture.save(f"{uuid4().hex}.img", uploaded, save=False)
    instance.picture_content_type = content_type
    instance.save(update_fields=("picture", "picture_content_type"))


@transaction.atomic
def set_profile_picture(actor, uploaded):
    person = models.Person.objects.select_for_update().get(pk=actor.pk)
    _save_picture(person, uploaded)
    services._audit(actor, "change own profile picture", person.pk)


@transaction.atomic
def set_event_picture(event_id, actor, uploaded):
    event = services._locked_event(event_id)
    services._host(event, actor)
    services._editable(event)
    _save_picture(event, uploaded)
    services._audit(actor, "change event picture", event.pk)


@transaction.atomic
def set_beer_picture(event_id, actor, beer_id, uploaded):
    event = services._locked_event(event_id)
    services._contributor(event, actor)
    beer = event.beers.get(pk=beer_id, deleted_at__isnull=True)
    _save_picture(beer, uploaded)
    beer.revision += 1
    beer.save(update_fields=("revision",))
    services._audit(actor, "change beer picture", beer.pk)
