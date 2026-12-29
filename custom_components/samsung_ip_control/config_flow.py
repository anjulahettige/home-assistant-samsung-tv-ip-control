"""Config flow for Samsung TV IP Control."""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Any, override

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult, OptionsFlowWithReload
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector

from .client import (
    SamsungIPControlAuthError,
    SamsungIPControlCertificateError,
    SamsungIPControlClient,
    SamsungIPControlError,
    SamsungIPControlTransportError,
    normalize_mac,
)
from .const import (
    APP_ID_PATTERN,
    CONF_APP_ID,
    CONF_APPS,
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_ENTITY_IDENTITY,
    CONF_POWER_ON_RESUME,
    CONF_SCREEN_DETECTION,
    CONF_SERIAL_HASH,
    CONF_TEXT_INPUT_CERTIFICATE_FINGERPRINT,
    CONF_TEXT_INPUT_ENABLED,
    CONF_TEXT_INPUT_PORT,
    CONF_TEXT_INPUT_TOKEN,
    CONF_TOKEN,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
    MAX_APP_ID_LENGTH,
    MAX_APP_NAME_LENGTH,
    MAX_CUSTOM_APPS,
    SURFACE_HOME,
)
from .text_client import (
    DEFAULT_TEXT_INPUT_PORT,
    SamsungTextInputCertificateError,
    SamsungTextInputClient,
    SamsungTextInputError,
    SamsungTextInputTransportError,
)


def _serial_hash(serial: str) -> str:
    """Return a stable, non-plaintext identity derived from the TV serial."""
    return hashlib.sha256(serial.encode("utf-8")).hexdigest()


def _certificate_id(fingerprint: str) -> str:
    """Derive a separate identifier without publishing the certificate pin."""
    digest = hashlib.sha256(fingerprint.upper().encode("ascii")).hexdigest()
    return f"cert-{digest}"


class SamsungIPControlConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Pair a Samsung TV over local IP Control."""

    VERSION = 1

    _reconfigure_connection: dict[str, Any]

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> SamsungIPControlOptionsFlow:
        """Create the optional-feature flow."""
        return SamsungIPControlOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect connection data and pair with the TV."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            mac_value = user_input.get(CONF_MAC, "").strip()
            if not host:
                errors[CONF_HOST] = "invalid_host"
            else:
                try:
                    mac = normalize_mac(mac_value) if mac_value else ""
                except ValueError:
                    errors[CONF_MAC] = "invalid_mac"
                    mac = ""
            if not errors:
                client = SamsungIPControlClient(
                    self.hass,
                    host,
                    port=user_input[CONF_PORT],
                    mac=mac or None,
                )
                try:
                    fingerprint = await client.async_trust_current_certificate()
                    # Another pairing prompt can invalidate the saved token.
                    certificate_id = _certificate_id(fingerprint)
                    if self.hass.config_entries.async_entry_for_domain_unique_id(
                        DOMAIN, certificate_id
                    ):
                        return self.async_abort(reason="already_configured")
                    token = await client.async_pair()
                    await client.async_get_power()
                    device_information = await client.async_get_device_information()
                except SamsungIPControlCertificateError:
                    errors["base"] = "certificate_mismatch"
                except SamsungIPControlTransportError:
                    errors["base"] = "cannot_connect"
                except SamsungIPControlError:
                    errors["base"] = "pairing_failed"
                else:
                    if device_information is None:
                        if any(
                            entry.data.get(CONF_CERTIFICATE_FINGERPRINT) == fingerprint
                            for entry in self.hass.config_entries.async_entries(DOMAIN)
                        ):
                            return self.async_abort(reason="already_configured")
                        unique_id = certificate_id
                        identity = {CONF_ENTITY_IDENTITY: certificate_id}
                    else:
                        unique_id = device_information["serial"]
                        serial_hash = _serial_hash(unique_id)
                        identity = {
                            CONF_ENTITY_IDENTITY: serial_hash,
                            CONF_SERIAL_HASH: serial_hash,
                        }
                    if not unique_id:
                        errors["base"] = "missing_unique_id"
                    else:
                        await self.async_set_unique_id(unique_id)
                        self._abort_if_unique_id_configured()
                        return self.async_create_entry(
                            title=user_input[CONF_NAME],
                            data={
                                CONF_NAME: user_input[CONF_NAME],
                                CONF_HOST: host,
                                CONF_PORT: user_input[CONF_PORT],
                                CONF_MAC: mac,
                                CONF_CERTIFICATE_FINGERPRINT: fingerprint,
                                CONF_TOKEN: token,
                                **identity,
                            },
                        )

        defaults = user_input or {}
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_NAME, default=defaults.get(CONF_NAME, DEFAULT_NAME)
                ): cv.string,
                vol.Required(
                    CONF_HOST,
                    default=defaults.get(CONF_HOST, ""),
                ): cv.string,
                vol.Required(
                    CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                vol.Optional(
                    CONF_MAC,
                    default=defaults.get(CONF_MAC, ""),
                ): cv.string,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "pairing_instructions": (
                    "Turn the TV on, close Samsung Home so an HDMI picture is "
                    "visible, then submit and accept the prompt on the TV."
                )
            },
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Start access-token renewal."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pair again and replace only the rejected token."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            client = SamsungIPControlClient(
                self.hass,
                entry.data[CONF_HOST],
                port=entry.data[CONF_PORT],
                mac=entry.data.get(CONF_MAC) or None,
                certificate_fingerprint=entry.data.get(CONF_CERTIFICATE_FINGERPRINT),
            )
            try:
                if not client.certificate_fingerprint:
                    await client.async_trust_current_certificate()
                token = await client.async_pair()
                await client.async_get_power()
                device_information = await client.async_get_device_information()
            except SamsungIPControlCertificateError:
                errors["base"] = "certificate_mismatch"
            except SamsungIPControlTransportError:
                errors["base"] = "cannot_connect"
            except SamsungIPControlError:
                errors["base"] = "pairing_failed"
            else:
                fingerprint = client.certificate_fingerprint
                if fingerprint is None:
                    errors["base"] = "pairing_failed"
                else:
                    result = await self._async_update_verified_entry(
                        entry,
                        device_information,
                        {CONF_TOKEN: token, CONF_CERTIFICATE_FINGERPRINT: fingerprint},
                        errors,
                    )
                    if result is not None:
                        return result

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={
                "pairing_instructions": (
                    "Turn the TV on, close Samsung Home so an HDMI picture is "
                    "visible, then submit and accept the prompt on the TV."
                )
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Update connection details after verifying the same physical TV."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            mac_value = user_input.get(CONF_MAC, "").strip()
            if not host:
                errors[CONF_HOST] = "invalid_host"
            else:
                try:
                    mac = normalize_mac(mac_value) if mac_value else ""
                except ValueError:
                    errors[CONF_MAC] = "invalid_mac"
                    mac = ""

            if not errors:
                client = SamsungIPControlClient(
                    self.hass,
                    host,
                    port=user_input[CONF_PORT],
                    token=entry.data[CONF_TOKEN],
                    mac=mac or None,
                    certificate_fingerprint=entry.data[CONF_CERTIFICATE_FINGERPRINT],
                )
                try:
                    await client.async_get_power()
                    device_information = await client.async_get_device_information()
                except SamsungIPControlCertificateError:
                    errors["base"] = "certificate_mismatch"
                except SamsungIPControlAuthError:
                    # Home Assistant starts no reauthentication while this flow is
                    # open, so pair here unless one already exists. Pairing in both
                    # flows at once could save the older token last.
                    if any(
                        entry.async_get_active_flows(
                            self.hass, {config_entries.SOURCE_REAUTH}
                        )
                    ):
                        errors["base"] = "authentication_failed"
                    else:
                        self._reconfigure_connection = {
                            CONF_HOST: host,
                            CONF_PORT: user_input[CONF_PORT],
                            CONF_MAC: mac,
                        }
                        return await self.async_step_reconfigure_pair()
                except SamsungIPControlTransportError:
                    errors["base"] = "cannot_connect"
                except SamsungIPControlError:
                    errors["base"] = "pairing_failed"
                else:
                    result = await self._async_update_verified_entry(
                        entry,
                        device_information,
                        {
                            CONF_HOST: host,
                            CONF_PORT: user_input[CONF_PORT],
                            CONF_MAC: mac,
                        },
                        errors,
                    )
                    if result is not None:
                        return result

        defaults = user_input or entry.data
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_HOST,
                    default=defaults.get(CONF_HOST, ""),
                ): cv.string,
                vol.Required(
                    CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                vol.Optional(
                    CONF_MAC,
                    default=defaults.get(CONF_MAC, ""),
                ): cv.string,
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_reconfigure_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pair again at the new connection details after a token rejection."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            connection = self._reconfigure_connection
            client = SamsungIPControlClient(
                self.hass,
                connection[CONF_HOST],
                port=connection[CONF_PORT],
                mac=connection[CONF_MAC] or None,
                certificate_fingerprint=entry.data[CONF_CERTIFICATE_FINGERPRINT],
            )
            try:
                token = await client.async_pair()
                await client.async_get_power()
                device_information = await client.async_get_device_information()
            except SamsungIPControlCertificateError:
                errors["base"] = "certificate_mismatch"
            except SamsungIPControlTransportError:
                errors["base"] = "cannot_connect"
            except SamsungIPControlError:
                errors["base"] = "pairing_failed"
            else:
                result = await self._async_update_verified_entry(
                    entry, device_information, {**connection, CONF_TOKEN: token}, errors
                )
                if result is not None:
                    return result

        return self.async_show_form(
            step_id="reconfigure_pair",
            data_schema=vol.Schema({}),
            errors=errors,
        )

    async def _async_update_verified_entry(
        self,
        entry: config_entries.ConfigEntry,
        device_information: dict[str, str] | None,
        updates: dict[str, Any],
        errors: dict[str, str],
    ) -> ConfigFlowResult | None:
        """Save connection changes only after verifying the original TV."""
        if device_information is None:
            # Never downgrade a serial-based entry or trust a newly acquired pin.
            pin = entry.data.get(CONF_CERTIFICATE_FINGERPRINT)
            if (
                not pin
                or entry.unique_id != _certificate_id(pin)
                or CONF_SERIAL_HASH in entry.data
            ):
                errors["base"] = "device_mismatch"
                return None
            unique_id = entry.unique_id
        else:
            serial = device_information["serial"]
            if not serial:
                errors["base"] = "missing_unique_id"
                return None
            identity = self._verified_identity_updates(entry, serial)
            if identity is None:
                errors["base"] = "device_mismatch"
                return None
            unique_id = serial
            updates.update(identity)

        await self.async_set_unique_id(unique_id)
        return self.async_update_reload_and_abort(
            entry, unique_id=unique_id, data_updates=updates
        )

    def _verified_identity_updates(
        self, entry: config_entries.ConfigEntry, serial: str
    ) -> dict[str, str] | None:
        """Validate identity and return privacy-preserving migration data."""
        serial_hash = _serial_hash(serial)
        existing_serial_hash = entry.data.get(CONF_SERIAL_HASH)
        if existing_serial_hash and not hmac.compare_digest(
            existing_serial_hash, serial_hash
        ):
            return None

        legacy_unique_ids = {
            None,
            serial,
            entry.data[CONF_HOST].casefold(),
            entry.data.get(CONF_MAC) or None,
        }
        # A firmware update may make a serial available for the first time.
        if pin := entry.data.get(CONF_CERTIFICATE_FINGERPRINT):
            legacy_unique_ids.add(_certificate_id(pin))
        if entry.unique_id not in legacy_unique_ids:
            return None
        if any(
            candidate.entry_id != entry.entry_id and candidate.unique_id == serial
            for candidate in self.hass.config_entries.async_entries(DOMAIN)
        ):
            return None

        entity_identity = entry.data.get(CONF_ENTITY_IDENTITY)
        if not entity_identity:
            entity_identity = (
                entry.data.get(CONF_MAC) or entry.data[CONF_HOST].casefold()
            )
        return {
            CONF_ENTITY_IDENTITY: entity_identity,
            CONF_SERIAL_HASH: serial_hash,
        }


APPS_SELECTOR = selector.ObjectSelector(
    selector.ObjectSelectorConfig(
        fields={
            CONF_NAME: {"required": True, "selector": {"text": {}}},
            CONF_APP_ID: {"required": True, "selector": {"text": {}}},
        },
        multiple=True,
        label_field=CONF_NAME,
        description_field=CONF_APP_ID,
        translation_key="apps",
    )
)


def _normalize_apps(apps: list[dict[str, Any]]) -> list[dict[str, str]] | None:
    """Return cleaned applications, or None when an entry is unusable."""
    if len(apps) > MAX_CUSTOM_APPS:
        return None
    normalized: list[dict[str, str]] = []
    names: set[str] = set()
    ids: set[str] = set()
    folded_ids: set[str] = set()
    for app in apps:
        name = str(app.get(CONF_NAME, "")).strip()
        app_id = str(app.get(CONF_APP_ID, "")).strip()
        folded_name = name.casefold()
        if (
            not name
            or len(name) > MAX_APP_NAME_LENGTH
            or not name.isprintable()
            or folded_name == SURFACE_HOME.casefold()
            or len(app_id) > MAX_APP_ID_LENGTH
            or not re.fullmatch(APP_ID_PATTERN, app_id)
        ):
            return None
        # Launch matches IDs exactly but names without regard to case.
        if folded_name in names or app_id in ids:
            return None
        if folded_name in folded_ids or app_id.casefold() in names:
            return None
        names.add(folded_name)
        ids.add(app_id)
        folded_ids.add(app_id.casefold())
        normalized.append({CONF_NAME: name, CONF_APP_ID: app_id})
    return normalized


class SamsungIPControlOptionsFlow(OptionsFlowWithReload):
    """Configure optional local features."""

    _pending_text_port: int | None = None
    _pending_features: dict[str, Any] | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set the optional features and enable, disable, or re-pair text input."""
        current = self.config_entry.options
        if self._pending_text_port is None:
            self._pending_text_port = current.get(
                CONF_TEXT_INPUT_PORT,
                DEFAULT_TEXT_INPUT_PORT,
            )
        has_pairing = bool(
            current.get(CONF_TEXT_INPUT_TOKEN)
            and current.get(CONF_TEXT_INPUT_CERTIFICATE_FINGERPRINT)
        )

        errors: dict[str, str] = {}
        if user_input is not None:
            apps = _normalize_apps(
                user_input.get(CONF_APPS, current.get(CONF_APPS, []))
            )
            if apps is None:
                errors[CONF_APPS] = "invalid_apps"

        if user_input is not None and not errors:
            enabled = user_input[CONF_TEXT_INPUT_ENABLED]
            port = user_input[CONF_TEXT_INPUT_PORT]
            pair_again = user_input.get("pair_text_input_again", False)
            self._pending_features = {
                key: user_input.get(key, current.get(key, False))
                for key in (CONF_POWER_ON_RESUME, CONF_SCREEN_DETECTION)
            }
            self._pending_features[CONF_APPS] = apps
            if not enabled:
                data = {
                    key: value
                    for key, value in current.items()
                    if key
                    not in {
                        CONF_TEXT_INPUT_TOKEN,
                        CONF_TEXT_INPUT_CERTIFICATE_FINGERPRINT,
                    }
                }
                data.update(
                    {
                        CONF_TEXT_INPUT_ENABLED: False,
                        CONF_TEXT_INPUT_PORT: port,
                        **self._pending_features,
                    }
                )
                return self.async_create_entry(title="", data=data)

            if (
                has_pairing
                and not pair_again
                and port == current.get(CONF_TEXT_INPUT_PORT, DEFAULT_TEXT_INPUT_PORT)
            ):
                data = dict(current)
                data.update(
                    {
                        CONF_TEXT_INPUT_ENABLED: True,
                        CONF_TEXT_INPUT_PORT: port,
                        **self._pending_features,
                    }
                )
                return self.async_create_entry(title="", data=data)

            self._pending_text_port = port
            return await self.async_step_text_pair()

        schema_fields: dict[vol.Marker, Any] = {
            vol.Required(
                CONF_TEXT_INPUT_ENABLED,
                default=current.get(CONF_TEXT_INPUT_ENABLED, False),
            ): cv.boolean,
            vol.Required(
                CONF_TEXT_INPUT_PORT,
                default=current.get(
                    CONF_TEXT_INPUT_PORT,
                    DEFAULT_TEXT_INPUT_PORT,
                ),
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
        }
        if has_pairing:
            schema_fields[vol.Optional("pair_text_input_again", default=False)] = (
                cv.boolean
            )
        for key in (CONF_POWER_ON_RESUME, CONF_SCREEN_DETECTION):
            schema_fields[vol.Required(key, default=current.get(key, False))] = (
                cv.boolean
            )
        schema_fields[vol.Optional(CONF_APPS, default=current.get(CONF_APPS, []))] = (
            APPS_SELECTOR
        )
        data_schema = vol.Schema(schema_fields)
        if errors:
            # Keep what was entered, so one bad entry does not discard the rest.
            data_schema = self.add_suggested_values_to_schema(data_schema, user_input)
        return self.async_show_form(
            step_id="init", data_schema=data_schema, errors=errors
        )

    async def async_step_text_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Trust the text-input certificate and request its separate token."""
        errors: dict[str, str] = {}
        if user_input is not None:
            client = SamsungTextInputClient(
                self.hass,
                self.config_entry.data[CONF_HOST],
                port=self._pending_text_port or DEFAULT_TEXT_INPUT_PORT,
            )
            try:
                fingerprint = await client.async_trust_current_certificate()
                token = await client.async_pair()
            except SamsungTextInputCertificateError:
                errors["base"] = "text_certificate_mismatch"
            except SamsungTextInputTransportError:
                errors["base"] = "text_cannot_connect"
            except SamsungTextInputError:
                errors["base"] = "text_pairing_failed"
            else:
                data = dict(self.config_entry.options)
                data.update(
                    {
                        CONF_TEXT_INPUT_ENABLED: True,
                        CONF_TEXT_INPUT_PORT: (
                            self._pending_text_port or DEFAULT_TEXT_INPUT_PORT
                        ),
                        CONF_TEXT_INPUT_TOKEN: token,
                        CONF_TEXT_INPUT_CERTIFICATE_FINGERPRINT: fingerprint,
                        **(self._pending_features or {}),
                    }
                )
                return self.async_create_entry(title="", data=data)

        return self.async_show_form(
            step_id="text_pair",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={
                "pairing_instructions": (
                    "Turn the TV on, submit this step, and accept the separate "
                    "local remote authorization prompt on the TV."
                )
            },
        )
