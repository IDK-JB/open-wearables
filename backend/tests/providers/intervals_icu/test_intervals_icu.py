"""Intervals.icu: OAuth without expiry, activity mapping, stream ingestion."""

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
import respx
from sqlalchemy.orm import Session

from app.config import settings
from app.models import EventRecord, SeriesSample, UserConnection, WorkoutDetails
from app.schemas.enums import ProviderName
from app.schemas.model_crud.credentials import OAuthState
from app.schemas.providers.intervals_icu import IntervalsIcuActivityJSON
from app.services.providers.factory import ProviderFactory
from app.services.providers.intervals_icu.strategy import IntervalsIcuStrategy
from tests.factories import UserConnectionFactory, UserFactory

BASE = "https://intervals.icu"
ACTIVITIES_URL = f"{BASE}/api/v1/athlete/0/activities"
STREAMS_URL = f"{BASE}/api/v1/activity/i123/streams.json"

RUN: dict[str, Any] = {
    "id": "i123",
    "type": "Run",
    "name": "Tempo",
    "source": "GARMIN_CONNECT",
    "device_name": "Forerunner 265",
    "start_date": "2026-12-20T08:00:00Z",
    "start_date_local": "2026-12-20T09:00:00",
    "elapsed_time": 1800,
    "moving_time": 1790,
    "distance": 5000.5,
    "average_speed": 2.79,
    "average_heartrate": 151,
    "max_heartrate": 172,
    "total_elevation_gain": 42.0,
    "calories": 390,
}
STRAVA_STUB = {"id": "999", "start_date_local": "2026-12-19T09:00:00", "source": "STRAVA", "_note": "not available"}
STREAMS = [
    {"type": "time", "data": [0, 1, 3]},
    {"type": "heartrate", "data": [120, None, 125]},
    {"type": "altitude", "data": [30.2, 30.4, 30.6]},
    {"type": "latlng", "data": [48.85, 48.86, None], "data2": [2.35, 2.36, None]},
]


@pytest.fixture
def strategy() -> IntervalsIcuStrategy:
    provider = ProviderFactory().get_provider("intervals_icu")
    assert isinstance(provider, IntervalsIcuStrategy)
    return provider


def _connect(db: Session, strategy: IntervalsIcuStrategy, user_id: Any) -> UserConnection:
    token = strategy.oauth._exchange_token("code", "verifier")
    info = strategy.oauth._get_provider_user_info(token, str(user_id))
    strategy.oauth._save_connection(
        db, user_id, token, info, OAuthState(user_id=user_id, provider=ProviderName.INTERVALS_ICU.value)
    )
    return db.query(UserConnection).filter_by(user_id=user_id, provider="intervals_icu").one()


class TestOAuth:
    def test_token_without_expiry_is_kept_as_never_expiring(
        self, db: Session, strategy: IntervalsIcuStrategy, respx_mock: respx.MockRouter
    ) -> None:
        route = respx_mock.post(f"{BASE}/api/oauth/token").respond(
            json={
                "token_type": "Bearer",
                "access_token": "at",
                "scope": "ACTIVITY:READ",
                "athlete": {"id": "i42", "name": "Acme Runner"},
            }
        )
        user = UserFactory()

        connection = _connect(db, strategy, user.id)
        # Connecting again goes through the update path.
        connection = _connect(db, strategy, user.id)

        assert connection.token_expires_at is None
        assert connection.refresh_token is None
        assert (connection.provider_user_id, connection.provider_username) == ("i42", "Acme Runner")
        payload = httpx.QueryParams(route.calls.last.request.content.decode())
        assert payload["code_verifier"] == "verifier"
        assert "client_secret" in payload

    def test_disconnect_removes_the_app_from_the_athlete_account(
        self, strategy: IntervalsIcuStrategy, respx_mock: respx.MockRouter
    ) -> None:
        route = respx_mock.delete(f"{BASE}/api/v1/disconnect-app").respond(200)
        strategy.oauth.deregister_user("at")
        assert route.calls.last.request.headers["Authorization"] == "Bearer at"


class TestNormalize:
    def test_run(self, strategy: IntervalsIcuStrategy) -> None:
        record, detail = strategy.workouts._normalize_workout(IntervalsIcuActivityJSON(**RUN), uuid4())

        assert record.type == "running"
        assert record.start_datetime == datetime(2026, 12, 20, 8, tzinfo=timezone.utc)
        assert record.zone_offset == "+01:00"
        assert record.external_id == "i123"
        assert record.source == "intervals_icu"
        assert float(detail.distance or 0) == 5000.5
        assert detail.label == "Tempo"

    @pytest.mark.parametrize(
        ("source", "device", "expected"),
        [
            ("GARMIN_CONNECT", "Forerunner 265", "Garmin Forerunner 265"),
            ("GARMIN_CONNECT", "Garmin Fenix 7", "Garmin Fenix 7"),
            ("GARMIN_CONNECT", None, "Garmin"),
            ("COROS", "COROS PACE 3", "COROS PACE 3"),
            ("UPLOAD", None, None),
        ],
    )
    def test_device_names_garmin(
        self, strategy: IntervalsIcuStrategy, source: str, device: str | None, expected: str | None
    ) -> None:
        activity = IntervalsIcuActivityJSON(**{**RUN, "source": source, "device_name": device})
        assert strategy.workouts._normalize_workout(activity, uuid4())[0].device_model == expected

    def test_run_on_a_trainer_is_a_treadmill_run(self, strategy: IntervalsIcuStrategy) -> None:
        activity = IntervalsIcuActivityJSON(**RUN, trainer=True)
        assert strategy.workouts._normalize_workout(activity, uuid4())[0].type == "treadmill"


class TestLoadData:
    @pytest.fixture(autouse=True)
    def _ingest_samples(self) -> Any:
        with patch.object(settings, "ingest_workout_samples", True):
            yield

    def _sync(self, db: Session, strategy: IntervalsIcuStrategy, user_id: Any) -> int:
        end = datetime(2026, 12, 21, tzinfo=timezone.utc)
        return strategy.workouts.load_data(db, user_id, start=end - timedelta(days=7), end=end)

    @pytest.fixture
    def user(self, db: Session) -> Any:
        user = UserFactory()
        UserConnectionFactory(user=user, provider="intervals_icu", refresh_token=None, token_expires_at=None)
        return user

    def test_stores_the_session_and_its_streams_once(
        self, db: Session, strategy: IntervalsIcuStrategy, user: Any, respx_mock: respx.MockRouter
    ) -> None:
        activities = respx_mock.get(ACTIVITIES_URL).respond(json=[RUN, STRAVA_STUB])
        streams = respx_mock.get(STREAMS_URL).respond(json=STREAMS)

        assert self._sync(db, strategy, user.id) == 1
        # What the sync did not commit is gone once its session closes.
        db.rollback()
        assert self._sync(db, strategy, user.id) == 1

        params = activities.calls.last.request.url.params
        assert (params["oldest"], params["newest"]) == ("2026-12-13", "2026-12-22")
        assert streams.call_count == 1
        record = db.query(EventRecord).one()
        assert db.query(WorkoutDetails).filter_by(record_id=record.id).one().heart_rate_max == 172
        # 2 heart rates + 3 altitudes + 2 latitudes + 2 longitudes: gaps are skipped
        assert db.query(SeriesSample).count() == 9

    def test_a_failing_stream_call_keeps_the_session(
        self, db: Session, strategy: IntervalsIcuStrategy, user: Any, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.get(ACTIVITIES_URL).respond(json=[RUN])
        respx_mock.get(STREAMS_URL).respond(404)

        assert self._sync(db, strategy, user.id) == 1
        assert db.query(EventRecord).count() == 1
        assert db.query(SeriesSample).count() == 0
