"""Media player platform for Samsung TV IP Control."""

from __future__ import annotations

from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SamsungIPControlConfigEntry, SamsungIPControlRuntimeData
from .app_client import SamsungAppLaunchError, SamsungAppNotInstalledError
from .client import SamsungIPControlError
from .const import (
    APP_TO_API,
    DOMAIN,
    KEY_ENTER,
    MAX_CHANNEL,
    MAX_VOLUME,
    MEDIA_TYPE_SEND_KEY,
    MEDIA_TYPE_SEND_TEXT,
    SOURCE_DISPLAY_PORT,
    SOURCE_TO_API,
    SOURCE_TV,
)
from .coordinator import NO_APP, NO_CHANNEL
from .entity import SamsungIPControlEntity, entity_text_client
from .text_client import MAX_TEXT_LENGTH

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SamsungIPControlConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the local media player entity."""
    runtime = entry.runtime_data
    async_add_entities([SamsungIPControlMediaPlayer(entry, runtime)])


class SamsungIPControlMediaPlayer(SamsungIPControlEntity, MediaPlayerEntity):
    """Local Samsung TV media player."""

    _attr_name = None
    _attr_device_class = MediaPlayerDeviceClass.TV
    _attr_supported_features = (
        MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.TURN_OFF
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.SELECT_SOURCE
        | MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.PLAY_MEDIA
    )

    def __init__(
        self,
        entry: SamsungIPControlConfigEntry,
        runtime: SamsungIPControlRuntimeData,
    ) -> None:
        super().__init__(entry, runtime.coordinator, "media_player")
        self._client = runtime.client
        self._text_client = runtime.text_client
        self._app_client = runtime.app_client

    @property
    def state(self) -> MediaPlayerState:
        return (
            MediaPlayerState.ON
            if self.coordinator.data["power"]
            else MediaPlayerState.OFF
        )

    @property
    def volume_level(self) -> float | None:
        return self.coordinator.data["volume_level"]

    @property
    def is_volume_muted(self) -> bool | None:
        return self.coordinator.data["muted"]

    @property
    def source(self) -> str | None:
        return self.coordinator.data["source"]

    @property
    def source_list(self) -> list[str]:
        sources = list(SOURCE_TO_API)
        if self.coordinator.supports_display_port:
            sources.append(SOURCE_DISPLAY_PORT)
        return sources

    @property
    def app_id(self) -> str | None:
        return self.coordinator.data["app_id"]

    @property
    def app_name(self) -> str | None:
        return self.coordinator.data["app_name"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "channel": self.coordinator.data["channel"],
            "channel_type": self.coordinator.data["channel_type"],
            "picture_mode": self.coordinator.data["picture_mode"],
            "sound_mode": self.coordinator.data["sound_mode"],
            "speaker": self.coordinator.data["speaker"],
            "supported_apps": [
                *APP_TO_API,
                *self._app_client.custom_apps.values(),
            ],
            "control_path": "Local Samsung IP Control HTTPS 1516",
        }

    async def async_turn_on(self) -> None:
        await self._client.async_power_on()
        self.coordinator.async_apply_command_effect("power_on")

    async def async_turn_off(self) -> None:
        await self._client.async_power_off()
        self.coordinator.async_apply_command_effect("power_off")

    async def async_set_volume_level(self, volume: float) -> None:
        level = round(volume * MAX_VOLUME)
        await self._client.async_set_volume(level)
        changes: dict[str, Any] = {"volume_level": level / MAX_VOLUME}
        if self.coordinator.data["muted"]:
            # The tested TV clears mute when it applies a volume level.
            changes["muted"] = False
        self.coordinator.async_apply_local_state(**changes)

    async def async_volume_up(self) -> None:
        await self._client.async_volume_up()
        self.coordinator.async_apply_command_effect("volume_up")

    async def async_volume_down(self) -> None:
        await self._client.async_volume_down()
        self.coordinator.async_apply_command_effect("volume_down")

    async def async_mute_volume(self, mute: bool) -> None:
        await self._client.async_set_mute(mute)
        self.coordinator.async_apply_local_state(muted=mute)

    async def async_select_source(self, source: str) -> None:
        if source not in self.source_list:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsupported_source",
            )
        try:
            await self._client.async_select_source(source)
        except SamsungIPControlError:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="source_failed",
                translation_placeholders={"source": source},
            ) from None
        changes: dict[str, Any] = {"source": source, "surface": None, **NO_APP}
        if source == SOURCE_DISPLAY_PORT:
            changes["power"] = True
        if source != SOURCE_TV:
            changes.update(NO_CHANNEL)
        self.coordinator.async_apply_local_state(**changes)

    async def async_media_play(self) -> None:
        await self._client.async_send_navigation_key("play")

    async def async_media_pause(self) -> None:
        await self._client.async_send_navigation_key("pause")

    async def async_media_stop(self) -> None:
        await self._client.async_send_navigation_key("stop")

    async def async_play_media(
        self, media_type: str, media_id: str, **kwargs: Any
    ) -> None:
        if media_type == MediaType.CHANNEL:
            try:
                channel = await self._client.async_set_channel(media_id)
            except ValueError:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_channel",
                    translation_placeholders={"maximum": str(MAX_CHANNEL)},
                ) from None
            except SamsungIPControlError:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="channel_failed",
                ) from None
            # A tuned channel is on screen, so the tuner owns the input.
            self.coordinator.async_apply_local_state(
                source=SOURCE_TV, surface=None, channel=str(channel), **NO_APP
            )
            return
        if media_type == MEDIA_TYPE_SEND_TEXT:
            if len(media_id) > MAX_TEXT_LENGTH or (
                media_id and not media_id.isprintable()
            ):
                # The value is left out, because it may be private.
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_text",
                    translation_placeholders={"maximum": str(MAX_TEXT_LENGTH)},
                )
            with entity_text_client(self._text_client) as text_client:
                await text_client.async_send_text(media_id)
            return
        if media_type == MEDIA_TYPE_SEND_KEY and media_id == KEY_ENTER:
            with entity_text_client(self._text_client) as text_client:
                await text_client.async_finish_input()
            return
        if media_type not in (MediaType.APP, MediaType.APPS):
            raise ValueError(f"Unsupported media type: {media_type}")
        if (app_id := self._app_client.find_custom_app(media_id)) is not None:
            await self._async_launch_custom_app(app_id)
            return
        await self._client.async_launch_app(media_id)
        self.coordinator.async_apply_command_effect(f"app_{media_id}")

    async def _async_launch_custom_app(self, app_id: str) -> None:
        """Launch a configured application through the application endpoint."""
        name = self._app_client.custom_apps[app_id]
        await self._client.async_ensure_powered_on()
        try:
            await self._app_client.async_launch(app_id)
        except SamsungAppNotInstalledError:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="app_not_installed",
                translation_placeholders={"app": name},
            ) from None
        except SamsungAppLaunchError:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="app_launch_failed",
                translation_placeholders={"app": name},
            ) from None
        self.coordinator.async_apply_local_state(surface=name, **NO_APP)
