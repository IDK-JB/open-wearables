from app.schemas.enums import WorkoutType

from .strava import SPORT_TYPE_TO_UNIFIED as STRAVA_SPORT_TYPES

# Intervals.icu reuses Strava's sport names and adds a few of its own.
# Source: https://intervals.icu/api/v1/docs (activity `type` enum)
SPORT_TYPE_TO_UNIFIED: dict[str, WorkoutType] = {
    **STRAVA_SPORT_TYPES,
    "TrackRide": WorkoutType.CYCLING,
    "Cyclocross": WorkoutType.CYCLING,
    "OpenWaterSwim": WorkoutType.OPEN_WATER_SWIMMING,
}


def get_unified_workout_type(activity_type: str, trainer: bool | None = None) -> WorkoutType:
    """Convert an Intervals.icu activity type; a run flagged `trainer` is a treadmill run."""
    if activity_type == "Run" and trainer:
        return WorkoutType.TREADMILL
    return SPORT_TYPE_TO_UNIFIED.get(activity_type, WorkoutType.OTHER)
