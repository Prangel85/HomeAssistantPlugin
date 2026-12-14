"""OAuth2 implementation for Hisense AC Plugin."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, cast

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET

from .const import DOMAIN, OAUTH2_AUTHORIZE, OAUTH2_TOKEN, CLIENT_ID, CLIENT_SECRET

_LOGGER = logging.getLogger(__name__)

OAUTH2_CALLBACK_URL = "http://homeassistant.local:8123/auth/external/callback"

class OAuth2Session:
    """OAuth2 session handler."""

    def __init__(
        self,
        hass: HomeAssistant,
        oauth2_implementation: HisenseOAuth2Implementation,
        token: dict[str, Any] | None = None,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize OAuth2 session."""
        self.hass = hass
        self.oauth2_implementation = oauth2_implementation
        self.token = token or {}
        self._config_entry = config_entry
        # Serialise refreshes: with rotating refresh tokens a second concurrent
        # refresh would reuse an already-consumed token and be rejected.
        self._refresh_lock = asyncio.Lock()
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        
        _LOGGER.debug("Initialized OAuth2Session with token info: %s", {
            k: '***' if k in ('access_token', 'refresh_token') else v 
            for k, v in self.token.items()
        })

    async def async_ensure_token_valid(self, force: bool = False) -> None:
        """Ensure that the token is valid, refreshing (and persisting) if needed.

        With ``force`` the token is refreshed even if it looks valid (used when
        the server answers 401 before the local expiry time).
        """
        stale_access_token = self.token.get("access_token")
        async with self._refresh_lock:
            if not self.token:
                raise ConfigEntryAuthFailed("No token available")

            if force:
                if self.token.get("access_token") != stale_access_token:
                    return  # another task already refreshed it meanwhile
            elif not self._is_token_expired():
                return

            _LOGGER.debug("Refreshing token (force=%s)...", force)
            try:
                token_data = await self.oauth2_implementation.async_refresh_token(
                    self.token
                )
            except aiohttp.ClientResponseError as err:
                if err.status in (400, 401, 403):
                    # Refresh token rejected: only a new login can fix this.
                    raise ConfigEntryAuthFailed(
                        f"Refresh token rejected by ConnectLife ({err.status})"
                    ) from err
                raise
            except ValueError as err:
                raise ConfigEntryAuthFailed(str(err)) from err

            # Keep the old refresh_token if the server did not send a new one.
            self.token = {**self.token, **token_data}
            self._persist_token()
            _LOGGER.debug("Token refreshed successfully")

    def _persist_token(self) -> None:
        """Save the current token in the config entry so it survives restarts."""
        if self._config_entry is None:
            return
        self.hass.config_entries.async_update_entry(
            self._config_entry,
            data={**self._config_entry.data, "token": dict(self.token)},
        )

    def _is_token_expired(self) -> bool:
        """Check if token is expired."""
        expires_at = self.token.get("expires_at")
        if not expires_at:
            expires_in = self.token.get("expires_in", 0)
            if expires_in:
                self.token["expires_at"] = time.time() + expires_in
                return False
            return True
        return time.time() >= expires_at - 300  # Refresh 5 minutes before expiry

    async def async_get_access_token(self) -> str:
        """Get the access token."""
        await self.async_ensure_token_valid()
        return self.token["access_token"]

    async def close(self) -> None:
        """Close the session."""
        await self.session.close()

class HisenseOAuth2Implementation(config_entry_oauth2_flow.LocalOAuth2Implementation):
    """Hisense OAuth2 implementation."""

    def __init__(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Initialize Hisense OAuth2 implementation."""
        super().__init__(
            hass=hass,
            domain=DOMAIN,
            client_id=CLIENT_ID,
            client_secret=CLIENT_SECRET,
            authorize_url=OAUTH2_AUTHORIZE,
            token_url=OAUTH2_TOKEN,
        )
        _LOGGER.debug(
            "Initialized OAuth2 implementation with authorize_url: %s, token_url: %s",
            OAUTH2_AUTHORIZE,
            OAUTH2_TOKEN,
        )

    @property
    def redirect_uri(self) -> str:
        """Return the redirect uri."""
        return OAUTH2_CALLBACK_URL

    @property
    def name(self) -> str:
        """Name of the implementation."""
        return "Hisense AC"

    async def _token_request(self, data: dict) -> dict:
        """Make a token request."""
        _LOGGER.debug("Making token request with data: %s", {
            k: '***' if k in ('code', 'client_secret', 'refresh_token') else v 
            for k, v in data.items()
        })

        data["redirect_uri"] = self.redirect_uri
        response = await super()._token_request(data)
        
        # Add expires_at to the token response
        if "expires_in" in response and "expires_at" not in response:
            response["expires_at"] = time.time() + response["expires_in"]
        
        _LOGGER.debug("Token request successful, response: %s", {
            k: '***' if k in ('access_token', 'refresh_token') else v 
            for k, v in response.items()
        })
        
        return response

    async def async_refresh_token(self, token: dict) -> dict:
        """Refresh tokens."""
        _LOGGER.debug("Refreshing token...")
        
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise ValueError("No refresh token available")

        session = async_get_clientsession(self.hass)
        async with session.post(
            OAUTH2_TOKEN,
            data={
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": refresh_token,
                "redirect_uri": self.redirect_uri,
            },
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status in (400, 401, 403):
                # Refresh token rejected: a new login is required.
                raise ConfigEntryAuthFailed(
                    f"Refresh token rejected by ConnectLife ({resp.status})"
                )
            resp.raise_for_status()
            new_token = dict(await resp.json(content_type=None))

        # The server may answer HTTP 200 with an error body, e.g.
        # {"resultCode": 1, "error": 600906, "error_description": "Illegal app"}.
        if not new_token.get("access_token") or new_token.get("resultCode") not in (None, 0):
            _LOGGER.warning(
                "Token refresh rejected by ConnectLife: error=%s description=%s resultCode=%s",
                new_token.get("error"),
                new_token.get("error_description"),
                new_token.get("resultCode"),
            )
            raise ConfigEntryAuthFailed(
                f"Token refresh rejected by ConnectLife: {new_token.get('error_description') or new_token.get('error')}"
            )

        if "expires_in" in new_token and "expires_at" not in new_token:
            new_token["expires_at"] = time.time() + new_token["expires_in"]

        _LOGGER.debug("Token refreshed successfully")
        return new_token

    async def async_generate_authorize_url(self, flow_id: str) -> str:
        """Generate authorization url."""
        url = await super().async_generate_authorize_url(flow_id)
        _LOGGER.debug("Generated authorization URL: %s", url)
        return url

    async def async_resolve_external_data(self, external_data: Any) -> dict:
        """Resolve the authorization code to tokens."""
        _LOGGER.debug("Resolving external data: %s", {
            k: '***' if k in ('code', 'state') else v 
            for k, v in (external_data if isinstance(external_data, dict) else {}).items()
        })
        return await super().async_resolve_external_data(external_data)
