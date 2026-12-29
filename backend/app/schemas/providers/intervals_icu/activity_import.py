from datetime import datetime
from typing import Any

from pydantic import BaseModel


class IntervalsIcuActivityJSON(BaseModel):
    """An Intervals.icu activity (GET /api/v1/athlete/{id}/activities).

    Almost everything is optional: activities that came from Strava are returned as
    stubs, because Strava forbids passing them on.
    """

    id: str
    type: str | None = None
    name: str | None = None
    source: str | None = None
    device_name: str | None = None
    file_type: str | None = None  # of the uploaded file: fit, gpx, tcx
    start_date: datetime | None = None  # UTC
    start_date_local: datetime | None = None  # wall clock, no offset
    elapsed_time: int | None = None
    moving_time: int | None = None
    trainer: bool | None = None

    distance: float | None = None
    average_speed: float | None = None
    max_speed: float | None = None
    average_heartrate: float | None = None
    max_heartrate: float | None = None
    icu_average_watts: float | None = None
    total_elevation_gain: float | None = None
    min_altitude: float | None = None
    max_altitude: float | None = None
    calories: float | None = None


class IntervalsIcuStreamJSON(BaseModel):
    """One stream (GET /api/v1/activity/{id}/streams.json). `latlng` puts longitudes in `data2`."""

    type: str
    data: list[Any] | None = None
    data2: list[Any] | None = None
