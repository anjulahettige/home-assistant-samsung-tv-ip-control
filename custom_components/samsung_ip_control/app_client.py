"""Optional reader for the TV's local application status endpoint."""

from __future__ import annotations

import json
from time import monotonic
from typing import TYPE_CHECKING

from aiohttp import ClientError, ClientTimeout
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL

from .const import APP_STATE_IDS, DEFAULT_APP_STATE_PORT

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

REQUEST_TIMEOUT = 3
MAX_RESPONSE_BYTES = 16 * 1024
# An application can be installed later, so a missing one is asked for again.
MISSING_RECHECK_SECONDS = 600


class SamsungAppStateError(Exception):
    """The TV did not answer the application status request."""


class SamsungAppStateClient:
    """Read which allowlisted application the TV reports as visible.

    The endpoint is plain HTTP and takes no credential, so nothing secret is
    sent and the answer is treated as a display hint only. Applications the
    user configured join the built-in ones.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        *,
        port: int = DEFAULT_APP_STATE_PORT,
        custom_apps: dict[str, str] | None = None,
    ) -> None:
        self._hass = hass
        self._host = host
        self._port = port
        self.custom_apps = custom_apps or {}
        # A configured name replaces the built-in one for the same ID.
        self.app_names = {**APP_STATE_IDS, **self.custom_apps}
        self._last_visible: str | None = None
        self._missing_since: dict[str, float] = {}

    async def async_get_visible_app(self) -> str | None:
        """Return the ID of the visible allowlisted application, if any."""
        # The application seen last is the likeliest answer, so it goes first.
        app_ids = sorted(
            self.app_names, key=lambda app_id: app_id != self._last_visible
        )
        self._last_visible = None
        for app_id in app_ids:
            if self._is_known_missing(app_id):
                continue
            if await self._async_is_visible(app_id):
                self._last_visible = app_id
                return app_id
        return None

    def _is_known_missing(self, app_id: str) -> bool:
        missing_since = self._missing_since.get(app_id)
        return (
            missing_since is not None
            and monotonic() - missing_since < MISSING_RECHECK_SECONDS
        )

    async def _async_is_visible(self, app_id: str) -> bool:
        session = async_get_clientsession(self._hass)
        url = URL.build(
            scheme="http",
            host=self._host,
            port=self._port,
            path=f"/api/v2/applications/{app_id}",
        )
        try:
            async with session.get(
                url,
                timeout=ClientTimeout(total=REQUEST_TIMEOUT),
                allow_redirects=False,
            ) as response:
                if response.status == 404:
                    # The TV does not have this application installed.
                    self._missing_since[app_id] = monotonic()
                    return False
                if response.status != 200:
                    raise SamsungAppStateError(
                        f"The TV returned HTTP status {response.status}"
                    )
                raw = b""
                async for chunk in response.content.iter_chunked(4096):
                    raw += chunk
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise SamsungAppStateError(
                            "The TV response exceeded the size limit"
                        )
        except (TimeoutError, ClientError, OSError) as ex:
            raise SamsungAppStateError("Could not reach the TV") from ex
        try:
            state = json.loads(raw)
        except ValueError as ex:
            raise SamsungAppStateError("The TV returned a non-JSON response") from ex
        # A background application reports running, so only visible counts.
        return isinstance(state, dict) and state.get("visible") is True
