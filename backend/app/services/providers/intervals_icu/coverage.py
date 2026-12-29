from app.schemas.enums import SeriesType
from app.schemas.enums.health_score_category import HealthScoreCategory

# (/api/v1/activity/{id}/streams.json)
STREAM_SERIES_TYPE: dict[str, SeriesType] = {
    "heartrate": SeriesType.heart_rate,
    "velocity_smooth": SeriesType.speed,
    "cadence": SeriesType.cadence,
    "watts": SeriesType.power,
    "altitude": SeriesType.elevation,
}

# `types` query param: the time axis, the track (latitudes and longitudes in one stream), then every metric.
STREAM_TYPES_PARAM: str = ",".join(["time", "latlng", *STREAM_SERIES_TYPE])

# Workout-context only, gated by settings.ingest_workout_samples.
TIMESERIES: frozenset[SeriesType] = frozenset({*STREAM_SERIES_TYPE.values(), SeriesType.latitude, SeriesType.longitude})

# EventRecordDetail fields populated by workouts.py (activities; segments: /activity/{id}/file).
WORKOUT_FIELDS: frozenset[str] = frozenset(
    {
        "heart_rate_avg",
        "heart_rate_max",
        "distance",
        "average_speed",
        "max_speed",
        "average_watts",
        "total_elevation_gain",
        "elev_high",
        "elev_low",
        "energy_burned",
        "moving_time_seconds",
        "entry_source",
        "label",
        "segments",
    }
)

SLEEP_FIELDS: frozenset[str] = frozenset()

HEALTH_SCORES: frozenset[HealthScoreCategory] = frozenset()
