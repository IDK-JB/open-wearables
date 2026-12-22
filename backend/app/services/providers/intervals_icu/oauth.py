import httpx

from app.config import settings
from app.schemas.auth import AuthenticationMethod
from app.schemas.enums import ProviderName
from app.schemas.model_crud.credentials import (
    OAuthTokenResponse,
    ProviderCredentials,
    ProviderEndpoints,
)
from app.services.providers.templates.base_oauth import BaseOAuthTemplate


class IntervalsIcuOAuth(BaseOAuthTemplate):
    """Intervals.icu OAuth 2.0. Its access tokens never expire and come without a refresh token."""

    use_pkce: bool = True
    auth_method: AuthenticationMethod = AuthenticationMethod.BODY

    @property
    def endpoints(self) -> ProviderEndpoints:
        return ProviderEndpoints(
            authorize_url=f"{self.api_base_url}/oauth/authorize",
            token_url=f"{self.api_base_url}/api/oauth/token",
        )

    @property
    def credentials(self) -> ProviderCredentials:
        secret = settings.intervals_icu_client_secret
        return ProviderCredentials(
            client_id=settings.intervals_icu_client_id or "",
            client_secret=secret.get_secret_value() if secret else "",
            redirect_uri=settings.oauth_redirect_uri(ProviderName.INTERVALS_ICU),
            default_scope=settings.intervals_icu_default_scope,
        )

    def _get_provider_user_info(self, token_response: OAuthTokenResponse, user_id: str) -> dict[str, str | None]:
        """The athlete comes with the token, no extra call needed."""
        athlete = (token_response.model_extra or {}).get("athlete") or {}
        athlete_id = athlete.get("id")
        return {"user_id": str(athlete_id) if athlete_id is not None else None, "username": athlete.get("name")}

    def deregister_user(self, access_token: str, provider_user_id: str | None = None) -> None:
        """Remove the app from the athlete's connected apps."""
        response = httpx.delete(
            f"{self.api_base_url}/api/v1/disconnect-app",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=30.0,
        )
        response.raise_for_status()
