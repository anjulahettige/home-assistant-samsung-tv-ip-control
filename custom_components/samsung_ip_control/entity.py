"""Shared entity base for Samsung TV IP Control."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import SamsungIPControlConfigEntry
from .const import CONF_ENTITY_IDENTITY, DOMAIN
from .coordinator import SamsungIPControlCoordinator
from .text_client import (
    SamsungTextInputAuthError,
    SamsungTextInputCertificateError,
    SamsungTextInputClient,
    SamsungTextInputError,
)


@contextmanager
def entity_text_client(
    text_client: SamsungTextInputClient | None,
) -> Iterator[SamsungTextInputClient]:
    """Provide the text client to an entity action and translate its failures."""
    if text_client is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="text_input_not_configured",
        )
    try:
        yield text_client
    except SamsungTextInputAuthError:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="text_input_authentication_failed",
        ) from None
    except SamsungTextInputCertificateError:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="text_input_certificate_mismatch",
        ) from None
    except SamsungTextInputError:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="text_input_failed",
        ) from None


class SamsungIPControlEntity(CoordinatorEntity[SamsungIPControlCoordinator]):
    """Shared device metadata."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry: SamsungIPControlConfigEntry,
        coordinator: SamsungIPControlCoordinator,
        entity_suffix: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        identity = (
            entry.data.get(CONF_ENTITY_IDENTITY)
            or entry.data.get(CONF_MAC)
            or entry.data[CONF_HOST]
        )
        self._attr_unique_id = f"{identity}_{entity_suffix}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return the shared TV device."""
        details = self.coordinator.device_information or {}
        return DeviceInfo(
            identifiers={
                (
                    DOMAIN,
                    self._entry.data.get(CONF_ENTITY_IDENTITY)
                    or self._entry.data.get(CONF_MAC)
                    or self._entry.data[CONF_HOST],
                )
            },
            name=self._entry.data.get(CONF_NAME, self._entry.title),
            manufacturer="Samsung",
            model=details.get("model") or None,
            sw_version=details.get("firmware") or None,
            serial_number=details.get("serial") or None,
        )
