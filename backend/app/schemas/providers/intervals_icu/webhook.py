from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, Field


class IntervalsIcuWebhookEventType(StrEnum):
    """The events we act on. Apps can subscribe to others, which are acknowledged and ignored."""

    ACTIVITY_UPLOADED = "ACTIVITY_UPLOADED"
    ACTIVITY_ANALYZED = "ACTIVITY_ANALYZED"
    ACTIVITY_UPDATED = "ACTIVITY_UPDATED"
    ACTIVITY_DELETED = "ACTIVITY_DELETED"


class IntervalsIcuWebhookEvent(BaseModel):
    athlete_id: str
    type: str
    activity: dict[str, Any] | None = None


class IntervalsIcuWebhookPayload(BaseModel):
    """A delivery: events of any number of athletes. Its `secret` is left out, so it goes no further."""

    events: list[IntervalsIcuWebhookEvent]


class IntervalsIcuActivityNotification(BaseModel):
    """What the Celery task gets: which activity changed. The activity itself is fetched over REST."""

    athlete_id: str
    type: IntervalsIcuWebhookEventType
    # Goes into a URL path.
    activity_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]
