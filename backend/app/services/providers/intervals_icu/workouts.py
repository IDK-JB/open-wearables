import gzip
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from app.config import settings
from app.constants.workout_types import get_unified_intervals_icu_workout_type
from app.database import DbSession
from app.models import EventRecordDetail
from app.schemas.enums import EntrySource, EventCategory, SeriesType
from app.schemas.model_crud.activities import (
    EventRecordCreate,
    EventRecordDetailCreate,
    EventRecordMetrics,
    TimeSeriesSampleCreate,
)
from app.schemas.providers.intervals_icu import IntervalsIcuActivityJSON, IntervalsIcuStreamJSON
from app.services.event_record_service import event_record_service
from app.services.fit_parser import parse_fit_file
from app.services.providers.api_client import download_binary_content
from app.services.providers.intervals_icu.coverage import STREAM_SERIES_TYPE, STREAM_TYPES_PARAM, TIMESERIES
from app.services.providers.templates.base_workouts import BaseWorkoutsTemplate
from app.services.timeseries_service import timeseries_service
from app.utils.dates import offset_to_iso
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)

GZIP_MAGIC = b"\x1f\x8b"


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _to_datetime(value: Any, default: datetime) -> datetime:
    if isinstance(value, str) and value:
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return _utc(value) if isinstance(value, datetime) else default


def _decimal(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


class IntervalsIcuWorkouts(BaseWorkoutsTemplate):
    """Intervals.icu implementation of workouts template."""

    def get_workouts(self, db: DbSession, user_id: UUID, start_date: datetime, end_date: datetime) -> list[Any]:
        """Activities of the token's athlete (id 0), one call for the whole range.

        The API filters on the athlete's local date, so the range is widened by a day on each side.
        """
        response = self._make_api_request(
            db,
            user_id,
            "/api/v1/athlete/0/activities",
            params={
                "oldest": (start_date - timedelta(days=1)).date().isoformat(),
                "newest": (end_date + timedelta(days=1)).date().isoformat(),
            },
        )
        return response if isinstance(response, list) else []

    def _build_metrics(self, activity: IntervalsIcuActivityJSON) -> EventRecordMetrics:
        metrics: dict[str, Any] = {
            "heart_rate_avg": _decimal(activity.average_heartrate),
            "heart_rate_max": int(activity.max_heartrate) if activity.max_heartrate is not None else None,
            "distance": _decimal(activity.distance),
            "average_speed": _decimal(activity.average_speed),
            "max_speed": _decimal(activity.max_speed),
            "average_watts": _decimal(activity.icu_average_watts),
            "total_elevation_gain": _decimal(activity.total_elevation_gain),
            "elev_high": _decimal(activity.max_altitude),
            "elev_low": _decimal(activity.min_altitude),
            "energy_burned": _decimal(activity.calories),
            "moving_time_seconds": activity.moving_time,
            "entry_source": EntrySource.MANUAL if activity.source == "MANUAL" else EntrySource.AUTOMATIC,
            "label": activity.name or None,
        }
        return EventRecordMetrics(**{key: value for key, value in metrics.items() if value is not None})

    @staticmethod
    def _device_model(activity: IntervalsIcuActivityJSON) -> str | None:
        """The recording device. Garmin data must be shown as Garmin's, so its brand is always in the name."""
        device = activity.device_name or None
        if activity.source != "GARMIN_CONNECT" or (device and device.lower().startswith("garmin")):
            return device
        return f"Garmin {device}" if device else "Garmin"

    @staticmethod
    def _is_usable(activity: IntervalsIcuActivityJSON) -> bool:
        """False for Strava activities (Strava forbids passing them on) and other incomplete stubs."""
        return (
            activity.source != "STRAVA"
            and activity.type is not None
            and activity.start_date is not None
            and activity.elapsed_time is not None
        )

    def _normalize_workout(
        self, raw_workout: IntervalsIcuActivityJSON, user_id: UUID
    ) -> tuple[EventRecordCreate, EventRecordDetailCreate]:
        if raw_workout.type is None or raw_workout.start_date is None or raw_workout.elapsed_time is None:
            raise ValueError(f"Incomplete Intervals.icu activity {raw_workout.id}")

        workout_id = uuid4()
        start = _utc(raw_workout.start_date)
        zone_offset = None
        if raw_workout.start_date_local is not None:
            local = raw_workout.start_date_local.replace(tzinfo=timezone.utc)
            zone_offset = offset_to_iso(int((local - start).total_seconds()))
        device_model = self._device_model(raw_workout)

        record = EventRecordCreate(
            id=workout_id,
            category=EventCategory.WORKOUT,
            type=get_unified_intervals_icu_workout_type(raw_workout.type, raw_workout.trainer).value,
            source_name=device_model or "Intervals.icu",
            device_model=device_model,
            duration_seconds=raw_workout.elapsed_time,
            start_datetime=start,
            end_datetime=start + timedelta(seconds=raw_workout.elapsed_time),
            zone_offset=zone_offset,
            external_id=raw_workout.id,
            source=self.provider_name,
            user_id=user_id,
        )
        return record, EventRecordDetailCreate(record_id=workout_id, **self._build_metrics(raw_workout))

    def _build_workout_samples(
        self, db: DbSession, user_id: UUID, activity_id: str, record: EventRecordCreate
    ) -> list[TimeSeriesSampleCreate]:
        """Fetch the activity's streams and turn them into timestamped samples."""
        raw = self._make_api_request(
            db,
            user_id,
            f"/api/v1/activity/{activity_id}/streams.json",
            params={"types": STREAM_TYPES_PARAM},
        )
        if not isinstance(raw, list):
            return []

        streams = {stream.type: stream for stream in map(IntervalsIcuStreamJSON.model_validate, raw)}
        time_stream = streams.get("time")
        if time_stream is None or not time_stream.data:
            return []

        columns: list[tuple[SeriesType, list[Any]]] = [
            (series_type, stream.data)
            for name, series_type in STREAM_SERIES_TYPE.items()
            if (stream := streams.get(name)) and stream.data
        ]
        track = streams.get("latlng")
        if track and track.data and track.data2:
            columns += [(SeriesType.latitude, track.data), (SeriesType.longitude, track.data2)]

        return [
            TimeSeriesSampleCreate(
                user_id=user_id,
                source=self.provider_name,
                device_model=record.device_model,
                recorded_at=record.start_datetime + timedelta(seconds=int(offset)),
                zone_offset=record.zone_offset,
                value=Decimal(str(value)),
                series_type=series_type,
            )
            for series_type, values in columns
            for offset, value in zip(time_stream.data, values, strict=False)
            if offset is not None and value is not None
        ]

    def _ingest_workout_streams(
        self, db: DbSession, user_id: UUID, activity: IntervalsIcuActivityJSON, record: EventRecordCreate
    ) -> None:
        """Persist the activity's streams once. A failure never costs the workout itself."""
        if not settings.ingest_workout_samples or activity.source == "MANUAL" or record.end_datetime is None:
            return
        try:
            # The periodic pull re-covers recent activities: don't download their streams again.
            with db.begin_nested():
                stored = timeseries_service.has_samples_in_range(
                    db,
                    user_id,
                    self.provider_name,
                    record.device_model,
                    TIMESERIES,
                    record.start_datetime,
                    record.end_datetime,
                )
            if stored:
                return
            samples = self._build_workout_samples(db, user_id, activity.id, record)
            if samples:
                with db.begin_nested():
                    timeseries_service.bulk_create_samples(db, samples)
                # Nothing commits after the last activity of a sync: its samples would be lost.
                db.commit()
        except Exception as exc:
            logger.error(
                "Intervals.icu stream ingestion failed; keeping the workout", exc_info=exc, activity_id=activity.id
            )

    def _ingest_laps(
        self, db: DbSession, user_id: UUID, activity: IntervalsIcuActivityJSON, detail: EventRecordDetail
    ) -> None:
        """Persist the laps of the device's own file, once. A failure never costs the workout itself.

        Intervals.icu's `icu_intervals` are not used: they can be detected from the data or edited,
        so they are not always the laps the athlete took.
        """
        if (activity.file_type or "").lower() != "fit" or getattr(detail, "segments", None) is not None:
            return
        record_id = detail.record_id
        try:
            content = download_binary_content(
                db=db,
                user_id=user_id,
                connection_repo=self.connection_repo,
                oauth=self.oauth,
                provider_name=self.provider_name,
                url=f"{self.api_base_url}/api/v1/activity/{activity.id}/file",
            )
            # The original file is served gzipped, whatever the headers say.
            if content.startswith(GZIP_MAGIC):
                content = gzip.decompress(content)
            # An empty list is stored too, so the next pull does not download the file again.
            segments = parse_fit_file(content, user_id, source=self.provider_name).segments
            with db.begin_nested():
                event_record_service.event_record_detail_repo.update_workout_fields(
                    db, record_id, {"segments": segments}
                )
            db.commit()
        except Exception as exc:
            logger.error(
                "Intervals.icu lap ingestion failed; keeping the workout", exc_info=exc, activity_id=activity.id
            )

    def _save_activity(self, db: DbSession, user_id: UUID, raw: Any) -> bool:
        """Create or refresh one activity. False when there is nothing usable in it."""
        try:
            activity = IntervalsIcuActivityJSON.model_validate(raw)
        except ValueError as exc:
            logger.warning(
                "Failed to parse Intervals.icu activity",
                provider=self.provider_name,
                action="intervals_icu_parse_error",
                user_id=str(user_id),
                error=str(exc),
            )
            return False
        if not self._is_usable(activity):
            return False
        record, detail = self._normalize_workout(activity, user_id)
        created = event_record_service.create(db, record)
        stored = event_record_service.create_detail(db, detail.model_copy(update={"record_id": created.id}))
        self._ingest_laps(db, user_id, activity, stored)
        self._ingest_workout_streams(db, user_id, activity, record)
        return True

    def load_single_workout(self, db: DbSession, user_id: UUID, activity_id: str) -> int:
        """Fetch and save one activity. Returns 1 when it was saved."""
        raw = self._make_api_request(db, user_id, f"/api/v1/activity/{activity_id}")
        return int(self._save_activity(db, user_id, raw))

    def load_data(self, db: DbSession, user_id: UUID, **kwargs: Any) -> int:
        """Pull and save the activities of a date range (last 30 days by default)."""
        now = datetime.now(timezone.utc)
        start = _to_datetime(kwargs.get("start") or kwargs.get("start_date"), now - timedelta(days=30))
        end = _to_datetime(kwargs.get("end") or kwargs.get("end_date"), now)

        return sum(self._save_activity(db, user_id, raw) for raw in self.get_workouts(db, user_id, start, end))
