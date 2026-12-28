"""Intervals.icu webhook handler.

Requests are not signed: the body carries the "Webhook Secret" set on the app's management
page (``INTERVALS_ICU_WEBHOOK_SECRET``). One delivery can hold events of several athletes, so
``dispatch()`` enqueues one task per activity event, and ``process_payload()`` fetches that
activity over REST.

A delivery that does not get a 2xx is sent again for a while, then lost. Keep the provider in
``pull`` live sync mode, its default: webhooks are handled in both modes, and the periodic pull
catches what they missed.

See: https://forum.intervals.icu/t/intervals-icu-api-integration-cookbook/80090
"""

import json
from typing import Any
from uuid import uuid4

from celery import current_app as celery_app
from fastapi import Request
from pydantic import ValidationError

from app.config import settings
from app.constants.celery_tasks import CeleryQueue, CeleryTask
from app.database import DbSession
from app.repositories import EventRecordRepository
from app.schemas.providers.intervals_icu import (
    IntervalsIcuActivityNotification,
    IntervalsIcuWebhookEventType,
    IntervalsIcuWebhookPayload,
)
from app.services.providers.intervals_icu.workouts import IntervalsIcuWorkouts
from app.services.providers.templates.base_webhook_handler import BaseWebhookHandler
from app.services.raw_payload_storage import store_raw_payload
from app.utils.exceptions import InvalidInputError
from app.utils.structured_logging import get_logger
from app.utils.webhook_callback import callback_token_matches

logger = get_logger(__name__)


class IntervalsIcuWebhookHandler(BaseWebhookHandler):
    """Webhook handler for Intervals.icu activity events."""

    user_id_field = "athlete_id"

    def __init__(self, workouts: IntervalsIcuWorkouts, workout_repo: EventRecordRepository) -> None:
        super().__init__("intervals_icu")
        self.workouts = workouts
        self.workout_repo = workout_repo

    def verify_signature(self, request: Request, body: bytes) -> bool:
        """Compare the body's ``secret`` with ours. Without a configured secret, everything is rejected."""
        expected = settings.intervals_icu_webhook_secret
        if expected is None or not expected.get_secret_value():
            logger.error(
                "INTERVALS_ICU_WEBHOOK_SECRET not configured; rejecting webhook",
                provider=self.provider_name,
                action="webhook_signature_missing_secret",
            )
            return False
        try:
            data = json.loads(body)
            provided = data.get("secret") if isinstance(data, dict) else None
            return isinstance(provided, str) and callback_token_matches(expected, provided)
        except ValueError:  # not JSON, or a secret that is not valid Unicode
            return False

    def parse_payload(self, body: bytes) -> IntervalsIcuWebhookPayload:
        try:
            return IntervalsIcuWebhookPayload.model_validate_json(body)
        except ValidationError:
            # Not chained: the validation error quotes the body, secret included.
            raise InvalidInputError("Invalid Intervals.icu webhook payload") from None

    def dispatch(self, db: DbSession, payload: IntervalsIcuWebhookPayload) -> dict[str, Any]:
        """Enqueue one task per activity event. Returns immediately."""
        trace_id = str(uuid4())[:8]
        store_raw_payload(
            source="webhook", provider=self.provider_name, payload=payload.model_dump(), trace_id=trace_id
        )

        enqueued = 0
        for event in payload.events:
            if event.type not in self.supported_event_types():
                continue
            try:
                notification = IntervalsIcuActivityNotification.model_validate(
                    {
                        "athlete_id": event.athlete_id,
                        "type": event.type,
                        "activity_id": (event.activity or {}).get("id"),
                    }
                )
            except ValidationError:
                logger.warning(
                    "Intervals.icu webhook event without a usable activity id",
                    provider=self.provider_name,
                    trace_id=trace_id,
                    event_type=event.type,
                )
                continue
            celery_app.send_task(
                CeleryTask.PROCESS_WEBHOOK_PUSH,
                args=[self.provider_name, notification.model_dump(mode="json"), trace_id],
                queue=CeleryQueue.WEBHOOK_SYNC,
            )
            enqueued += 1

        logger.info(
            "Received Intervals.icu webhook",
            provider=self.provider_name,
            trace_id=trace_id,
            event_types=[event.type for event in payload.events],
            enqueued=enqueued,
        )
        return {"status": "accepted", "enqueued": enqueued}

    def supported_event_types(self) -> list[str]:
        return list(IntervalsIcuWebhookEventType)

    def process_payload(self, db: DbSession, payload: dict[str, Any], trace_id: str) -> dict[str, Any]:
        """Save, refresh or delete the activity. Called by the ``process_webhook_push`` task."""
        notification = IntervalsIcuActivityNotification.model_validate(payload)
        connection = self.find_connection(db, notification.athlete_id)
        if not connection:
            logger.warning(
                "No connection found for Intervals.icu athlete",
                provider=self.provider_name,
                trace_id=trace_id,
                athlete_id=notification.athlete_id,
            )
            return {"status": "user_not_found", "event_type": notification.type}

        user_id = connection.user_id
        # last_synced_at is where the periodic pull resumes: moving it here would make the pull
        # skip the activities whose webhooks were lost.
        if notification.type == IntervalsIcuWebhookEventType.ACTIVITY_DELETED:
            status = "deleted"
            count = self.workout_repo.delete_by_external_id(
                db, user_id, notification.activity_id, provider=self.provider_name
            )
        else:
            status = "processed"
            count = self.workouts.load_single_workout(db, user_id, notification.activity_id)
        return {
            "status": status,
            "event_type": notification.type,
            "records_saved": count,
            "user_id": str(user_id),
        }
