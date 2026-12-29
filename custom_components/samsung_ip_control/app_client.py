"""Optional client for the TV's local application endpoint."""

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
LAUNCH_TIMEOUT = 10
MAX_RESPONSE_BYTES = 16 * 1024
# An application can be installed later, so a missing one is asked for again.
MISSING_RECHECK_SECONDS = 600


class SamsungAppStateError(Exception):
    """The TV did not answer the application status request."""


class SamsungAppLaunchError(Exception):
    """The TV did not accept the application launch request."""


class SamsungAppNotInstalledError(SamsungAppLaunchError):
    """The TV does not have the requested application."""


class SamsungAppStateClient:
    """Read which allowlisted application the TV reports as visible.

    The endpoint is plain HTTP and takes no credential, so nothing secret is
    sent and the answer is treated as a display hint only. Applications the
    user configured join the built-in ones and can also be launched.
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

    def find_custom_app(self, media_id: str) -> str | None:
        """Return the ID of a configured application by its ID or name."""
        if media_id in self.custom_apps:
            return media_id
        wanted = media_id.strip().casefold()
        for app_id, name in self.custom_apps.items():
            if name.casefold() == wanted:
                return app_id
        return None

    async def async_launch(self, app_id: str) -> None:
        """Launch one configured application."""
        if app_id not in self.custom_apps:
            raise ValueError("The application is not configured")
        session = async_get_clientsession(self._hass)
        try:
            async with session.post(
                self._url(app_id),
                timeout=ClientTimeout(total=LAUNCH_TIMEOUT),
                allow_redirects=False,
            ) as response:
                # Some models send a malformed body, so only the status counts.
                status = response.status
        except (TimeoutError, ClientError, OSError) as ex:
            raise SamsungAppLaunchError("Could not reach the TV") from ex
        if status == 404:
            raise SamsungAppNotInstalledError("The application is not installed")
        if status != 200:
            raise SamsungAppLaunchError(f"The TV returned HTTP status {status}")
        # A launched application is installed, whatever an earlier poll found.
        self._missing_since.pop(app_id, None)

    def _url(self, app_id: str) -> URL:
        return URL.build(
            scheme="http",
            host=self._host,
            port=self._port,
            path=f"/api/v2/applications/{app_id}",
        )

    def _is_known_missing(self, app_id: str) -> bool:
        missing_since = self._missing_since.get(app_id)
        return (
            missing_since is not None
            and monotonic() - missing_since < MISSING_RECHECK_SECONDS
        )

    async def _async_is_visible(self, app_id: str) -> bool:
        session = async_get_clientsession(self._hass)
        try:
            async with session.get(
                self._url(app_id),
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
