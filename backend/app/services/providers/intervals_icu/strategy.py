from app.services.providers.base_strategy import BaseProviderStrategy, ProviderCapabilities, ProviderCoverage
from app.services.providers.intervals_icu.coverage import HEALTH_SCORES, SLEEP_FIELDS, TIMESERIES, WORKOUT_FIELDS
from app.services.providers.intervals_icu.oauth import IntervalsIcuOAuth
from app.services.providers.intervals_icu.webhook_handler import IntervalsIcuWebhookHandler
from app.services.providers.intervals_icu.workouts import IntervalsIcuWorkouts


class IntervalsIcuStrategy(BaseProviderStrategy):
    """Intervals.icu provider implementation: workouts only, pulled over REST, periodically and on webhooks."""

    def __init__(self):
        super().__init__()

        self.oauth = IntervalsIcuOAuth(
            user_repo=self.user_repo,
            connection_repo=self.connection_repo,
            provider_name=self.name,
            api_base_url=self.api_base_url,
        )
        self.workouts = IntervalsIcuWorkouts(
            workout_repo=self.workout_repo,
            connection_repo=self.connection_repo,
            provider_name=self.name,
            api_base_url=self.api_base_url,
            oauth=self.oauth,
        )
        self.data_247 = None
        self.webhooks = IntervalsIcuWebhookHandler(workouts=self.workouts, workout_repo=self.workout_repo)

    @property
    def name(self) -> str:
        return "intervals_icu"

    @property
    def api_base_url(self) -> str:
        return "https://intervals.icu"

    @property
    def coverage(self) -> ProviderCoverage:
        return ProviderCoverage(
            timeseries=TIMESERIES,
            workout_fields=WORKOUT_FIELDS,
            sleep_fields=SLEEP_FIELDS,
            health_scores=HEALTH_SCORES,
        )

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(rest_pull=True, webhook_ping=True)
