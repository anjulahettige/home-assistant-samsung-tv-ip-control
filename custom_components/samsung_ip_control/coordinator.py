"""State coordinator for Samsung TV IP Control."""

from __future__ import annotations

import logging
from asyncio import sleep
from datetime import timedelta
from time import monotonic
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .app_client import SamsungAppStateClient, SamsungAppStateError
from .client import (
    ERROR_METHOD_NOT_FOUND,
    SamsungIPControlAuthError,
    SamsungIPControlClient,
    SamsungIPControlError,
    SamsungIPControlProtocolError,
    channel_from_api,
    mute_from_api,
    source_from_api,
)
from .const import (
    APP_ALIASES,
    APP_SURFACES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    HOME_PICTURE_MODE,
    ODYSSEY_G9_MODEL,
    SOURCE_DISPLAY_PORT,
    SOURCE_TV,
    SURFACE_HOME,
    VOLUME_STEP,
)

_LOGGER = logging.getLogger(__name__)

NO_CHANNEL: dict[str, Any] = {"channel": None, "channel_type": None}
NO_APP: dict[str, Any] = {"app_id": None, "app_name": None}
# A launched application needs a moment to replace Home on the screen.
LAUNCH_GRACE_SECONDS = 15
# A QN85D can still report standby about three seconds after a wake.
WAKE_GRACE_SECONDS = 5


class SamsungIPControlCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll local state without performing I/O in entity properties."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: SamsungIPControlClient,
        app_client: SamsungAppStateClient | None = None,
    ) -> None:
        super().__init__(
            hass,
            logger=_LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
            always_update=False,
        )
        self.client = client
        self.app_client = app_client
        self.device_information: dict[str, str] | None = None
        self._surface: str | None = None
        self._surface_source: str | None = None
        # True once the TV itself has reported the tracked surface on screen.
        self._surface_seen = False
        self._surface_commanded_at: float | None = None
        self._home_mode_seen = False
        self._app_read_failed = False
        self._channel_supported = True
        self._wake_deadline: float | None = None

    @property
    def supports_display_port(self) -> bool:
        """Return whether this model supports DisplayPort selection."""
        return (self.device_information or {}).get("model") == ODYSSEY_G9_MODEL

    async def _async_update_data(self) -> dict[str, Any]:
        wake_deadline = self._wake_deadline
        read_started = monotonic()
        try:
            powered_on = await self.client.async_get_power()
            if (
                not powered_on
                and wake_deadline is not None
                and read_started < wake_deadline
            ):
                # Leave the client lock free while the panel starts.
                await sleep(max(0, wake_deadline - monotonic()))
                if self._wake_deadline != wake_deadline:
                    return self.data
                powered_on = await self.client.async_get_power()
            states: dict[str, Any] = {}
            source: str | None = None
            channel: dict[str, Any] = {}
            app_id: str | None = None
            app_known = False
            if powered_on:
                states = await self.client.async_get_states()
                source = source_from_api(states.get("inputSource"))
                channel = await self._async_get_channel(source)
                if self.app_client is not None:
                    try:
                        app_id = await self.app_client.async_get_visible_app()
                        app_known = True
                    except SamsungAppStateError as ex:
                        # The reading is supplementary and can be refused.
                        self._log_app_read(str(ex))
                    else:
                        self._log_app_read(None)
            # Cache an unsupported method as empty metadata until the next reload.
            if self.device_information is None:
                self.device_information = (
                    await self.client.async_get_device_information() or {}
                )
        except SamsungIPControlAuthError as ex:
            raise ConfigEntryAuthFailed(
                "The Samsung TV access token was rejected"
            ) from ex
        except SamsungIPControlError as ex:
            raise UpdateFailed(str(ex)) from ex

        # Discard a poll that overlaps the start or cancellation of a wake.
        if self._wake_deadline != wake_deadline:
            return self.data
        self._wake_deadline = None

        # A slow app read can leave a poll holding the input from before the switch.
        if (
            self._surface_source == SOURCE_DISPLAY_PORT
            and self._surface_commanded_at is not None
            and self._surface_commanded_at > read_started
        ):
            return self.data

        volume = states.get("volume")
        try:
            volume_level = max(0.0, min(1.0, float(volume) / 100.0))
        except TypeError, ValueError:
            volume_level = None

        # Scenes restore the reported input even when it is missing from the menu.
        if source == SOURCE_DISPLAY_PORT and not self.supports_display_port:
            source = None

        # A wake starts on Home before Samsung reports the underlying input.
        # Bind that surface to the first source reading, then clear it only if
        # the physical input genuinely changes later.
        if not powered_on:
            self._surface = None
            self._surface_source = None
        elif self._surface is not None and self._surface_source is None:
            self._surface_source = source
        elif self._surface is not None and source != self._surface_source:
            self._surface = None
            self._surface_source = None
        if powered_on and self.app_client is not None:
            self._detect_surface(
                source, states.get("pictureMode"), app_id, app_known=app_known
            )

        channel_type = channel.get("atvDtv")
        return {
            "power": powered_on,
            "volume_level": volume_level,
            "muted": mute_from_api(states.get("mute")),
            "source": source,
            "surface": self._surface,
            "app_id": app_id,
            "app_name": (
                self.app_client.app_names.get(app_id)
                if self.app_client is not None and app_id
                else None
            ),
            "channel": channel_from_api(channel.get("channelNum")),
            "channel_type": channel_type if isinstance(channel_type, str) else None,
            "picture_mode": states.get("pictureMode"),
            "sound_mode": states.get("soundMode"),
            "speaker": states.get("speakerSelect"),
        }

    def _log_app_read(self, failure: str | None) -> None:
        """Log a refused application read once, and its recovery once."""
        if failure is not None and not self._app_read_failed:
            _LOGGER.warning(
                "Application detection is paused because the TV's application "
                "status service on port 8001 did not answer: %s",
                failure,
            )
        elif failure is None and self._app_read_failed:
            _LOGGER.info("The TV's application status service answers again")
        self._app_read_failed = failure is not None

    def _detect_surface(
        self,
        source: str | None,
        picture_mode: Any,
        app_id: str | None,
        *,
        app_known: bool,
    ) -> None:
        """Replace the commanded surface with what the TV reports on screen.

        A commanded surface is kept until the TV has shown it once, because an
        application takes a moment to appear after its launch command. From
        then on its disappearance clears it. The Home picture mode is trusted
        to rule Home out only after this TV has reported it at least once.
        """
        if picture_mode == HOME_PICTURE_MODE:
            self._home_mode_seen = True
        # Home stays on screen for a moment while a launched application opens.
        launching = (
            self._surface not in (None, SURFACE_HOME)
            and not self._surface_seen
            and self._surface_commanded_at is not None
            and monotonic() - self._surface_commanded_at < LAUNCH_GRACE_SECONDS
        )
        detected: str | None = None
        if app_id is not None and self.app_client is not None:
            detected = self.app_client.app_names[app_id]
        elif picture_mode == HOME_PICTURE_MODE and not launching:
            detected = SURFACE_HOME

        if detected is not None:
            self._surface = detected
            self._surface_source = source
            self._surface_seen = True
            return
        if self._surface is None:
            return
        if self._surface == SURFACE_HOME:
            gone = self._home_mode_seen and isinstance(picture_mode, str)
        else:
            gone = self._surface_seen and app_known
        if gone:
            self._surface = None
            self._surface_source = None

    async def _async_get_channel(self, source: str | None) -> dict[str, Any]:
        """Read the tuner channel while the tuner is the input.

        The channel is a supplementary reading, so a TV that rejects the read
        still reports its other state, and a TV without the method is asked once.
        """
        if not self._channel_supported or source != SOURCE_TV:
            return {}
        try:
            return await self.client.async_get_channel() or {}
        except SamsungIPControlProtocolError as ex:
            if ex.code == ERROR_METHOD_NOT_FOUND:
                self._channel_supported = False
            return {}

    @callback
    def _async_publish(self, data: dict[str, Any]) -> None:
        """Publish locally-known data without disturbing the poll schedule.

        `async_set_updated_data` resets the refresh timer, so a button press
        every few seconds would postpone the reconciling poll indefinitely and
        let optimistic values drift uncorrected. Availability is deliberately
        left to the poll: a command cannot vouch for a reading it never took.
        """
        self.data = data
        self.async_update_listeners()

    @callback
    def async_apply_local_state(self, **changes: Any) -> None:
        """Publish locally-known values before the next poll confirms them."""
        if self.data is None:
            return
        if "surface" in changes:
            self._surface = changes["surface"]
            self._surface_source = changes.get("source", self.data.get("source"))
            self._surface_seen = False
            self._surface_commanded_at = monotonic()
        self._async_publish({**self.data, **changes})

    @callback
    def async_apply_command_effect(self, command: str) -> None:
        """Publish a command's known result without waiting for the next poll.

        The TV acts on a button in well under the polling interval, so holding
        the dashboard at the last polled values made working buttons look stuck.
        The following poll confirms the result after any wake delay.
        """
        if self.data is None:
            return

        changes: dict[str, Any] = {}
        surface = self._surface

        if command == "power_on":
            if not self.data["power"]:
                self._wake_deadline = monotonic() + WAKE_GRACE_SECONDS
            changes["power"] = True
            if not self.client.power_on_resume:
                # The discrete power-on write opens Home on the tested TV.
                surface = SURFACE_HOME
        elif command == "power_off":
            self._wake_deadline = None
            changes["power"] = False
            changes.update(NO_CHANNEL)
            changes.update(NO_APP)
            surface = None
        elif command == "home":
            changes.update(NO_APP)
            surface = SURFACE_HOME
        elif command.startswith("app_"):
            app = command.removeprefix("app_")
            changes.update(NO_APP)
            surface = APP_SURFACES.get(f"app_{APP_ALIASES.get(app, app)}")
        elif command == "tv":
            changes["source"] = SOURCE_TV
            changes.update(NO_APP)
            surface = None
        elif command.startswith("hdmi_") and command[-1:] in "1234":
            changes["source"] = f"HDMI {command[-1]}"
            changes.update(NO_CHANNEL)
            changes.update(NO_APP)
            surface = None
        elif command in ("back", "exit"):
            # Neither key has a knowable destination, so fall back to the input.
            changes.update(NO_APP)
            surface = None
        elif command == "mute":
            muted = self.data.get("muted")
            if muted is not None:
                changes["muted"] = not muted
        elif command in ("volume_up", "volume_down"):
            level = self.data.get("volume_level")
            if level is not None:
                step = VOLUME_STEP if command == "volume_up" else -VOLUME_STEP
                changes["volume_level"] = max(0.0, min(1.0, level + step))

        if surface != self._surface:
            self._surface = surface
            self._surface_source = changes.get("source", self.data.get("source"))
            self._surface_seen = False
            self._surface_commanded_at = monotonic()
        changes["surface"] = self._surface

        self._async_publish({**self.data, **changes})
