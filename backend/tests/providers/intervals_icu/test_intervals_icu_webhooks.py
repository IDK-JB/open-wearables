"""Intervals.icu webhooks: sender check, one task per event, fetch / delete, periodic pull untouched."""

import json
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session

import app.integrations.celery.tasks.webhook_push_task as task
from app.config import settings
from app.models import EventRecord, SeriesSample, UserConnection
from app.schemas.auth import LiveSyncMode
from app.schemas.sync_status import SyncStatus
from app.services.provider_settings_service import provider_settings_service
from app.services.providers.factory import ProviderFactory
from tests.factories import UserConnectionFactory
from tests.providers.intervals_icu.test_intervals_icu import BASE, RUN, STRAVA_STUB, STREAMS, STREAMS_URL

URL = "/api/v1/providers/intervals_icu/webhooks"
SECRET = "test-webhook-secret"
ACTIVITY_URL = f"{BASE}/api/v1/activity/i123"
HANDLER = "app.services.providers.intervals_icu.webhook_handler"


def _event(event_type: str = "ACTIVITY_UPLOADED", athlete: str = "i42", **activity: Any) -> dict[str, Any]:
    return {
        "athlete_id": athlete,
        "type": event_type,
        "timestamp": "2026-12-20T08:31:00.000+00:00",
        "activity": {"id": "i123", **activity},
    }


class TestReception:
    @pytest.fixture(autouse=True)
    def _secret(self) -> Iterator[None]:
        with patch.object(settings, "intervals_icu_webhook_secret", SecretStr(SECRET)):
            yield

    @pytest.fixture
    def send_task(self) -> Iterator[MagicMock]:
        with patch(f"{HANDLER}.celery_app") as celery_app:
            yield celery_app.send_task

    @pytest.mark.parametrize(
        "body",
        [
            {"events": [_event()]},
            {"secret": "wrong", "events": [_event()]},
            {"secret": "é", "events": [_event()]},
            {"secret": "\ud800", "events": [_event()]},
            {"secret": None, "events": [_event()]},
            [SECRET],
        ],
    )
    def test_rejects_a_wrong_or_missing_secret(self, client: TestClient, send_task: MagicMock, body: Any) -> None:
        # dumps escapes the lone surrogate, which httpx cannot encode
        assert client.post(URL, content=json.dumps(body)).status_code == 401
        send_task.assert_not_called()

    @pytest.mark.parametrize("configured", [None, SecretStr("")])
    def test_rejects_everything_without_a_configured_secret(
        self, client: TestClient, send_task: MagicMock, configured: SecretStr | None
    ) -> None:
        with patch.object(settings, "intervals_icu_webhook_secret", configured):
            assert client.post(URL, json={"secret": "", "events": [_event()]}).status_code == 401
        send_task.assert_not_called()

    def test_rejects_a_body_that_is_not_json(self, client: TestClient, send_task: MagicMock) -> None:
        assert client.post(URL, content=b"\xff{").status_code == 401

    def test_an_invalid_payload_does_not_echo_the_secret(self, client: TestClient, send_task: MagicMock) -> None:
        response = client.post(URL, json={"secret": SECRET, "events": "nope"})
        assert response.status_code == 400
        assert SECRET not in response.text

    def test_one_task_per_activity_event_and_no_secret_further_on(
        self, client: TestClient, send_task: MagicMock
    ) -> None:
        events = [
            _event(name="Tempo"),
            _event("ACTIVITY_DELETED", athlete="i43"),
            {"athlete_id": "i42", "type": "WELLNESS_UPDATED", "records": []},
            _event(id="../athlete/0"),
        ]
        with patch(f"{HANDLER}.store_raw_payload", autospec=True) as store:
            response = client.post(URL, json={"secret": SECRET, "events": events})

        assert response.status_code == 200
        assert response.json() == {"status": "accepted", "enqueued": 2}
        assert [call.kwargs["args"][:2] for call in send_task.call_args_list] == [
            ["intervals_icu", {"athlete_id": "i42", "type": "ACTIVITY_UPLOADED", "activity_id": "i123"}],
            ["intervals_icu", {"athlete_id": "i43", "type": "ACTIVITY_DELETED", "activity_id": "i123"}],
        ]
        assert SECRET not in str(store.call_args)


class TestProcessing:
    @pytest.fixture(autouse=True)
    def _ingest_samples(self) -> Iterator[None]:
        with patch.object(settings, "ingest_workout_samples", True):
            yield

    @pytest.fixture
    def connection(self, db: Session) -> UserConnection:
        return UserConnectionFactory(
            provider="intervals_icu",
            provider_user_id="i42",
            refresh_token=None,
            token_expires_at=None,
            last_synced_at=datetime.now(timezone.utc) - timedelta(days=3),
        )

    @staticmethod
    def _run(db: Session, event_type: str = "ACTIVITY_UPLOADED", athlete: str = "i42") -> tuple[dict, list[dict]]:
        payload = {"athlete_id": athlete, "type": event_type, "activity_id": "i123"}
        emitted: list[dict] = []
        with (
            patch.object(task, "SessionLocal", autospec=True) as session_local,
            patch.object(
                task.sync_status_service,
                "emit_webhook_delivered",
                autospec=True,
                side_effect=lambda *a, **kw: emitted.append(kw),
            ),
        ):
            session_local.return_value.__enter__.return_value = db
            return task.process_webhook_push.run("intervals_icu", payload, "trace"), emitted

    def test_uploaded_then_analyzed_stores_the_session_once(
        self, db: Session, connection: UserConnection, respx_mock: respx.MockRouter
    ) -> None:
        before = connection.last_synced_at
        respx_mock.get(ACTIVITY_URL).respond(json=RUN)
        # The streams may not be ready yet when the upload is announced.
        streams = respx_mock.get(STREAMS_URL)
        streams.respond(json=[])
        _, emitted = self._run(db)
        assert emitted[0]["status"] == SyncStatus.SUCCESS
        assert db.query(SeriesSample).count() == 0

        streams.respond(json=STREAMS)
        self._run(db, "ACTIVITY_ANALYZED")
        db.rollback()

        assert db.query(EventRecord).one().external_id == "i123"
        assert db.query(SeriesSample).count() == 9
        # The periodic pull resumes from here: moving it would hide the activities of lost webhooks.
        db.refresh(connection)
        assert connection.last_synced_at == before

    def test_deleted_removes_only_the_intervals_icu_session(
        self, db: Session, connection: UserConnection, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.get(ACTIVITY_URL).respond(json=RUN)
        respx_mock.get(STREAMS_URL).respond(json=[])
        self._run(db)
        result, _ = self._run(db, "ACTIVITY_DELETED")

        assert (result["status"], result["records_saved"]) == ("deleted", 1)
        assert db.query(EventRecord).count() == 0
        assert self._run(db, "ACTIVITY_DELETED")[0]["records_saved"] == 0

    @pytest.mark.parametrize("activity", [STRAVA_STUB, {}])
    def test_a_stub_is_skipped(
        self, db: Session, connection: UserConnection, respx_mock: respx.MockRouter, activity: dict[str, Any]
    ) -> None:
        respx_mock.get(ACTIVITY_URL).respond(json=activity)
        _, emitted = self._run(db)
        assert emitted[0]["status"] == SyncStatus.SKIPPED
        assert db.query(EventRecord).count() == 0

    def test_an_unknown_athlete_fetches_nothing(self, db: Session, connection: UserConnection) -> None:
        assert self._run(db, athlete="i999")[0]["status"] == "user_not_found"


def test_the_periodic_pull_stays_on_by_default(db: Session) -> None:
    strategy = ProviderFactory().get_provider("intervals_icu")
    assert strategy.capabilities.webhook_ping
    assert strategy.default_live_sync_mode == LiveSyncMode.PULL
    assert "intervals_icu" in provider_settings_service.get_pull_eligible_providers(db)
