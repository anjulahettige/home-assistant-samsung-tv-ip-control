"""Local Samsung TV JSON-RPC client for HTTPS port 1516."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import json
import socket
import ssl
from time import monotonic
from typing import TYPE_CHECKING, Any

from .const import (
    API_TO_SOURCE,
    APP_ALIASES,
    APP_TO_API,
    DEFAULT_PORT,
    MAX_CHANNEL,
    MAX_VOLUME,
    READ_METHODS,
    REMOTE_KEY_TO_API,
    SOURCE_DISPLAY_PORT,
    SOURCE_TO_API,
    SOURCE_TV,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

JSONRPC_VERSION = "2.0"
COMMAND_TIMEOUT = 6
# A reported QN85D answers an unaccepted pairing prompt with -32010 after about
# 60 seconds. Waiting past that window reports it as a rejection, not a timeout.
PAIR_TIMEOUT = 75
MAX_RESPONSE_BYTES = 64 * 1024
ERROR_UNAUTHORIZED = -32010
ERROR_STALE_TOKEN = -32700
# Samsung answers -32002 when a request cannot be applied in the TV's current
# state. A standby set returns it for powerOn while still acting on the request.
ERROR_NOT_APPLICABLE = -32002
ERROR_METHOD_NOT_FOUND = -32601
# The tuner needs a moment after an input change before it reports a channel.
TUNER_SETTLE_SECONDS = 2
# A set woken by the power key reports standby for about a second, and a second
# key press in that time would turn it off again.
POWER_KEY_GUARD_SECONDS = 8
# A set that something else is waking reports standby for the same moment, so
# standby has to hold across this pause before the toggle key is sent.
POWER_KEY_CONFIRM_SECONDS = 1


class SamsungIPControlError(Exception):
    """Base error for Samsung IP Control."""


class SamsungIPControlAuthError(SamsungIPControlError):
    """The TV rejected the access token."""


class SamsungIPControlTransportError(SamsungIPControlError):
    """The TV could not be reached."""


class SamsungIPControlProtocolError(SamsungIPControlError):
    """The TV returned an invalid or unsuccessful response."""

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class SamsungIPControlCertificateError(SamsungIPControlError):
    """The TV's TLS certificate does not match the pinned certificate."""


def normalize_mac(value: str) -> str:
    """Return a normalized MAC address or raise ValueError."""
    compact = "".join(character for character in value if character.isalnum())
    if len(compact) != 12 or any(
        character not in "0123456789abcdefABCDEF" for character in compact
    ):
        raise ValueError("Invalid MAC address")
    return ":".join(compact[index : index + 2] for index in range(0, 12, 2)).upper()


def source_from_api(value: Any) -> str | None:
    """Convert Samsung's source value to a Home Assistant display value."""
    if not isinstance(value, str):
        return None
    compact = value.replace(" ", "").upper()
    return API_TO_SOURCE.get(compact)


def mute_from_api(value: Any) -> bool | None:
    """Convert Samsung's mute value to a boolean."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.casefold()
        if normalized in ("muteon", "on", "true", "1"):
            return True
        if normalized in ("muteoff", "off", "false", "0"):
            return False
    return None


def channel_from_api(value: Any) -> str | None:
    """Convert Samsung's channel number to a display string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


class SamsungIPControlClient:
    """Async wrapper around Samsung's local HTTPS JSON-RPC endpoint."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        *,
        port: int = DEFAULT_PORT,
        token: str | None = None,
        mac: str | None = None,
        certificate_fingerprint: str | None = None,
        power_on_resume: bool = False,
    ) -> None:
        self._hass = hass
        self.host = host
        self.port = port
        self._token = token
        self.mac = normalize_mac(mac) if mac else None
        self.power_on_resume = power_on_resume
        self._power_key_lock = asyncio.Lock()
        self._power_key_sent_at: float | None = None
        self._certificate_fingerprint = (
            self._normalize_certificate_fingerprint(certificate_fingerprint)
            if certificate_fingerprint
            else None
        )
        self._lock = asyncio.Lock()
        self._ssl_context: ssl.SSLContext | None = None
        self._request_id = 0
        self._mute_state: bool | None = None

    @property
    def certificate_fingerprint(self) -> str | None:
        """Return the trusted SHA-256 TLS certificate fingerprint."""
        return self._certificate_fingerprint

    async def async_trust_current_certificate(self) -> str:
        """Trust the current TV certificate before any token is transmitted."""
        async with self._lock:
            fingerprint = await self._hass.async_add_executor_job(
                self._sync_get_certificate_fingerprint
            )
            self._certificate_fingerprint = fingerprint
            return fingerprint

    async def async_pair(self) -> str:
        """Ask the TV for a persistent access token."""
        result = await self._async_request(
            "createAccessToken", include_token=False, timeout=PAIR_TIMEOUT
        )
        token = result.get("AccessToken")
        if not isinstance(token, str) or not token:
            raise SamsungIPControlProtocolError(
                "The TV did not return an access token. Close Samsung Home, "
                "show an HDMI input, and retry."
            )
        self._token = token
        return token

    async def async_get_power(self) -> bool:
        """Return the TV's explicit hardware power state."""
        result = await self._async_request("powerControl")
        state = result.get("power")
        if state not in ("powerOn", "powerOff"):
            raise SamsungIPControlProtocolError(
                "The TV returned an unknown power state"
            )
        return state == "powerOn"

    async def async_power_on(self) -> None:
        """Request power-on without blocking while the panel wakes."""
        if self.power_on_resume and await self._async_press_power_from_standby():
            return
        await self._async_send_power_on()

    async def _async_press_power_from_standby(self) -> bool:
        """Wake the TV like its remote does, and report whether that was possible.

        Some sets resume their last source after the power key and open Home
        after powerOn. The key is a toggle, so it is sent only after the TV
        reports standby twice, and any failure leaves power-on to the discrete
        write.
        """
        async with self._power_key_lock:
            sent_at = self._power_key_sent_at
            if sent_at is not None and monotonic() - sent_at < POWER_KEY_GUARD_SECONDS:
                return True
            try:
                if await self._async_confirm_standby():
                    await self._async_request(
                        "remoteKeyControl", {"remoteKey": "power"}
                    )
                    self._power_key_sent_at = monotonic()
            except SamsungIPControlAuthError:
                raise
            except SamsungIPControlError:
                return False
            return True

    async def _async_confirm_standby(self) -> bool:
        """Report standby only when two readings a moment apart agree."""
        if await self.async_get_power():
            return False
        await asyncio.sleep(POWER_KEY_CONFIRM_SECONDS)
        return not await self.async_get_power()

    async def _async_send_power_on(self) -> None:
        """Send the discrete power-on write, with Wake-on-LAN as its fallback.

        The IP write has to be attempted first. Wake-on-LAN alone does not wake
        the tested set, so treating a configured MAC as a shortcut past
        powerControl left the TV off. Wake-on-LAN stays a fallback for the two
        ways a standby set refuses the write.
        """
        try:
            await self._async_request("powerControl", {"power": "powerOn"})
        except SamsungIPControlTransportError:
            if not self.mac:
                raise
            await self.async_wake_on_lan()
        except SamsungIPControlProtocolError as ex:
            if ex.code != ERROR_NOT_APPLICABLE:
                raise
            if self.mac:
                await self.async_wake_on_lan()

    async def async_power_off(self) -> None:
        """Turn the TV fully off."""
        await self._async_request("powerControl", {"power": "powerOff"})
        self._power_key_sent_at = None

    async def async_get_states(self) -> dict[str, Any]:
        """Return the local TV state snapshot."""
        states = await self._async_request("getTVStates")
        muted = mute_from_api(states.get("mute"))
        if muted is not None:
            self._mute_state = muted
        return states

    async def async_get_device_information(self) -> dict[str, str] | None:
        """Return device details, or None when the TV lacks this method."""
        try:
            result = await self._async_request("getDeviceInformation")
        except SamsungIPControlProtocolError as ex:
            if ex.code != ERROR_METHOD_NOT_FOUND:
                raise
            return None

        def string_value(key: str) -> str:
            value = result.get(key)
            return value.strip() if isinstance(value, str) else ""

        return {
            "model": string_value("modelID"),
            "firmware": string_value("FWVersion"),
            "serial": string_value("serialNumber"),
        }

    async def async_volume_up(self) -> None:
        """Increase the TV volume by one step."""
        await self._async_request("volumeUpDnControl", {"control": "volumeUp"})

    async def async_volume_down(self) -> None:
        """Decrease the TV volume by one step."""
        await self._async_request("volumeUpDnControl", {"control": "volumeDn"})

    async def async_set_volume(self, volume: int) -> None:
        """Set the TV volume to an exact level on Samsung's 0-100 scale."""
        if isinstance(volume, bool) or not isinstance(volume, int):
            raise ValueError("Volume must be a whole number")
        if not 0 <= volume <= MAX_VOLUME:
            raise ValueError(f"Volume must be between 0 and {MAX_VOLUME}")
        await self._async_request("directVolumeControl", {"volume": volume})
        # The tested TV clears mute on a volume write, so the cache is unknown.
        self._mute_state = None

    async def async_channel_up(self) -> None:
        """Select the next TV channel."""
        await self._async_request("channelUpDnControl", {"control": "channelUp"})

    async def async_channel_down(self) -> None:
        """Select the previous TV channel."""
        await self._async_request("channelUpDnControl", {"control": "channelDn"})

    async def async_get_channel(self) -> dict[str, Any] | None:
        """Return the current tuner channel, or None when the TV reports none.

        The TV answers -32002 in standby, on an input without a tuner channel,
        and on a tuner with no stored channels.
        """
        try:
            return await self._async_request("directChannelControl")
        except SamsungIPControlProtocolError as ex:
            if ex.code != ERROR_NOT_APPLICABLE:
                raise
            return None

    async def async_set_channel(self, channel: int | str) -> int:
        """Tune to one channel number on the tuner's current band and return it.

        The TV rejects a channel number sent without its analog or digital and
        air or cable selection, so both are read back from the current channel.
        """
        number = self._normalize_channel(channel)
        await self.async_ensure_powered_on()
        current = await self.async_get_channel()
        if current is None:
            # No channel is readable from another input, so move to the tuner.
            await self.async_select_source(SOURCE_TV)
            await asyncio.sleep(TUNER_SETTLE_SECONDS)
            current = await self.async_get_channel()
        if current is None:
            raise SamsungIPControlProtocolError(
                "The TV reported no tuner channel to tune from",
                code=ERROR_NOT_APPLICABLE,
            )
        band = {key: current.get(key) for key in ("atvDtv", "airCable")}
        if not all(isinstance(value, str) and value for value in band.values()):
            raise SamsungIPControlProtocolError(
                "The TV returned an unknown tuner channel state"
            )
        # The TV accepts the number as an integer or a string; keep its own type.
        channel_number: int | str = number
        if isinstance(current.get("channelNum"), str):
            channel_number = str(number)
        await self._async_request(
            "directChannelControl", {**band, "channelNum": channel_number}
        )
        return number

    @staticmethod
    def _normalize_channel(channel: int | str) -> int:
        if isinstance(channel, bool):
            raise ValueError("Unsupported channel")
        text = str(channel).strip()
        too_long = len(text) > len(str(MAX_CHANNEL))
        if not text.isascii() or not text.isdigit() or too_long:
            raise ValueError(f"Channel must be a number from 0 to {MAX_CHANNEL}")
        return int(text)

    async def async_read(self, method: str) -> dict[str, Any]:
        """Send one allowlisted read-only method and return its raw result."""
        if method not in READ_METHODS:
            raise ValueError(f"Unsupported read method: {method}")
        return await self._async_request(method)

    async def async_get_mute(self) -> bool:
        """Return the authoritative local mute state."""
        result = await self._async_request("muteControl")
        value = result.get("mute")
        if value not in ("muteOn", "muteOff"):
            raise SamsungIPControlProtocolError("The TV returned an unknown mute state")
        self._mute_state = value == "muteOn"
        return self._mute_state

    async def async_set_mute(self, muted: bool) -> None:
        """Set mute to an explicit state."""
        await self._async_request(
            "muteControl", {"mute": "muteOn" if muted else "muteOff"}
        )
        self._mute_state = muted

    async def async_toggle_mute(self) -> None:
        """Toggle mute using a fresh local state read."""
        current = (
            self._mute_state
            if self._mute_state is not None
            else await self.async_get_mute()
        )
        await self.async_set_mute(not current)

    async def async_select_source(self, source: str, *, reliable: bool = True) -> None:
        """Select an exact input and wake the display as needed."""
        if source == SOURCE_DISPLAY_PORT:
            await self._async_select_display_port()
            return

        try:
            api_source = SOURCE_TO_API[source]
        except KeyError as ex:
            raise ValueError(f"Unsupported source: {source}") from ex

        await self.async_ensure_powered_on()

        await self._async_request("inputSourceControl", {"inputSource": api_source})
        if reliable:
            await asyncio.sleep(1)
            await self._async_request("inputSourceControl", {"inputSource": api_source})

    async def _async_select_display_port(self) -> None:
        """Switch to DisplayPort and verify the monitor's input readback."""
        await self.async_ensure_powered_on(settle_seconds=6)
        await self._async_request("inputSourceControl", {"inputSource": "DISPLAY PORT"})
        for _ in range(6):
            await asyncio.sleep(1)
            result = await self.async_read("inputSourceControl")
            if source_from_api(result.get("inputSource")) != SOURCE_DISPLAY_PORT:
                continue
            # A remembered input alone cannot confirm that the panel is awake.
            if await self.async_get_power():
                return
        raise SamsungIPControlProtocolError("The monitor did not switch to DisplayPort")

    async def async_send_navigation_key(self, command: str) -> None:
        """Send one allowlisted Consumer IP remote key."""
        try:
            api_key = REMOTE_KEY_TO_API[command]
        except KeyError as ex:
            raise ValueError(f"Unsupported navigation command: {command}") from ex
        await self._async_request("remoteKeyControl", {"remoteKey": api_key})

    async def async_launch_app(self, app: str) -> None:
        """Launch one allowlisted Consumer IP direct-access application."""
        normalized = app.strip().lower().replace("-", "_").replace(" ", "_")
        normalized = APP_ALIASES.get(normalized, normalized)
        try:
            api_app = APP_TO_API[normalized]
        except KeyError as ex:
            raise ValueError(f"Unsupported application: {app}") from ex
        await self.async_ensure_powered_on()
        await self._async_request("directAccessControl", {"applicationName": api_app})

    async def async_ensure_powered_on(self, *, settle_seconds: int = 4) -> None:
        """Ensure the TV is awake before an input or application command."""
        try:
            power_on = await self.async_get_power()
        except SamsungIPControlTransportError:
            if not self.mac:
                raise
            await self.async_wake_on_lan()
            await asyncio.sleep(settle_seconds)
        else:
            if not power_on:
                # An input or application command follows, so the wake stays
                # on the discrete write whatever the power-on preference is.
                await self._async_send_power_on()
                await asyncio.sleep(settle_seconds)

    async def async_run_remote_command(self, command: str) -> None:
        """Run one allowlisted local remote command."""
        normalized = command.strip().lower().replace("-", "_").replace(" ", "_")
        if normalized in REMOTE_KEY_TO_API:
            await self.async_send_navigation_key(normalized)
            return
        if normalized == "volume_up":
            await self.async_volume_up()
            return
        if normalized == "volume_down":
            await self.async_volume_down()
            return
        if normalized == "mute":
            await self.async_toggle_mute()
            return
        if normalized == "channel_up":
            await self.async_channel_up()
            return
        if normalized == "channel_down":
            await self.async_channel_down()
            return
        if normalized == "tv":
            await self.async_select_source(SOURCE_TV)
            return
        if normalized.startswith("hdmi_") and normalized[-1:] in "1234":
            await self.async_select_source(f"HDMI {normalized[-1]}")
            return
        if normalized == "power_on":
            await self.async_power_on()
            return
        if normalized == "power_off":
            await self.async_power_off()
            return
        if normalized.startswith("app_"):
            await self.async_launch_app(normalized.removeprefix("app_"))
            return
        raise ValueError(f"Unsupported remote command: {command}")

    async def async_wake_on_lan(self) -> None:
        """Send a local broadcast Wake-on-LAN packet."""
        if not self.mac:
            raise SamsungIPControlTransportError(
                "No MAC address is configured for Wake-on-LAN"
            )
        mac_bytes = bytes.fromhex(self.mac.replace(":", ""))
        packet = b"\xff" * 6 + mac_bytes * 16
        await self._hass.async_add_executor_job(self._sync_send_wol, packet)

    @staticmethod
    def _sync_send_wol(packet: bytes) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as wol_socket:
            wol_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            wol_socket.sendto(packet, ("255.255.255.255", 9))

    async def _async_request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        include_token: bool = True,
        timeout: int = COMMAND_TIMEOUT,
    ) -> dict[str, Any]:
        async with self._lock:
            self._request_id += 1
            request_id = self._request_id
            return await self._hass.async_add_executor_job(
                self._sync_request,
                request_id,
                method,
                params,
                include_token,
                timeout,
            )

    def _sync_request(
        self,
        request_id: int,
        method: str,
        params: dict[str, Any] | None,
        include_token: bool,
        timeout: int,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "jsonrpc": JSONRPC_VERSION,
            # This TV API serializes response identifiers as JSON strings.
            # Sending a string keeps request/response correlation exact.
            "id": str(request_id),
            "method": method,
        }
        if include_token:
            if not self._token:
                raise SamsungIPControlAuthError("Pairing is required")
            if not self._certificate_fingerprint:
                raise SamsungIPControlCertificateError(
                    "A trusted TV certificate is required before using credentials"
                )
            body["params"] = {"AccessToken": self._token, **(params or {})}
        elif params:
            body["params"] = params

        payload = json.dumps(body).encode("utf-8")
        raw = self._sync_post(payload, timeout)
        try:
            response = json.loads(raw)
        except json.JSONDecodeError as ex:
            raise SamsungIPControlProtocolError(
                "The TV returned a non-JSON response"
            ) from ex
        if not isinstance(response, dict):
            raise SamsungIPControlProtocolError("The TV returned an invalid response")

        error = response.get("error")
        if error is None and "code" in response and "result" not in response:
            # Some sets answer token and pairing rejections with a bare code and
            # message and no JSON-RPC envelope. Reading the code before checking
            # the envelope keeps a stale token on the reauthentication path.
            error = {
                "code": response.get("code"),
                "message": response.get("message"),
            }
        elif response.get("jsonrpc") != JSONRPC_VERSION:
            raise SamsungIPControlProtocolError(
                "The TV returned an invalid JSON-RPC version"
            )
        elif response.get("id") != str(request_id):
            raise SamsungIPControlProtocolError(
                "The TV returned a mismatched JSON-RPC response"
            )

        if error is not None:
            code = error.get("code") if isinstance(error, dict) else None
            if code == ERROR_UNAUTHORIZED or (
                code == ERROR_STALE_TOKEN and include_token
            ):
                raise SamsungIPControlAuthError(
                    f"The TV rejected pairing credentials, code {code}"
                )
            raise SamsungIPControlProtocolError(
                f"The TV rejected {method}, code {code}",
                code=code if isinstance(code, int) else None,
            )

        result = response.get("result")
        return result if isinstance(result, dict) else {}

    def _sync_post(self, payload: bytes, timeout: int) -> str:
        connection = http.client.HTTPSConnection(
            self.host, self.port, timeout=timeout, context=self._get_ssl_context()
        )
        try:
            connection.connect()
            self._validate_peer_certificate(self._peer_certificate(connection))
            connection.putrequest("POST", "/", skip_accept_encoding=True)
            connection.putheader("Accept", "application/json")
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(len(payload)))
            connection.endheaders()
            connection.send(payload)
            response = connection.getresponse()
            if response.status < 200 or response.status >= 300:
                raise SamsungIPControlProtocolError(
                    f"The TV returned HTTP status {response.status}"
                )
            content_length = response.getheader("Content-Length")
            if content_length is not None:
                try:
                    declared_length = int(content_length)
                except ValueError as ex:
                    raise SamsungIPControlProtocolError(
                        "The TV returned an invalid Content-Length"
                    ) from ex
                if declared_length < 0 or declared_length > MAX_RESPONSE_BYTES:
                    raise SamsungIPControlProtocolError(
                        "The TV response exceeded the size limit"
                    )
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise SamsungIPControlProtocolError(
                    "The TV response exceeded the size limit"
                )
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError as ex:
                raise SamsungIPControlProtocolError(
                    "The TV returned a non-UTF-8 response"
                ) from ex
        except (TimeoutError, OSError, http.client.HTTPException) as ex:
            raise SamsungIPControlTransportError("Could not reach the TV") from ex
        finally:
            connection.close()

    def _sync_get_certificate_fingerprint(self) -> str:
        connection = http.client.HTTPSConnection(
            self.host,
            self.port,
            timeout=COMMAND_TIMEOUT,
            context=self._get_ssl_context(),
        )
        try:
            connection.connect()
            return self._fingerprint(self._peer_certificate(connection))
        except (TimeoutError, OSError, http.client.HTTPException) as ex:
            raise SamsungIPControlTransportError("Could not reach the TV") from ex
        finally:
            connection.close()

    def _get_ssl_context(self) -> ssl.SSLContext:
        if self._ssl_context is None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            self._ssl_context = context
        return self._ssl_context

    @staticmethod
    def _peer_certificate(connection: http.client.HTTPSConnection) -> bytes:
        if connection.sock is None:
            raise SamsungIPControlProtocolError(
                "The TV did not establish a TLS connection"
            )
        certificate = connection.sock.getpeercert(binary_form=True)
        if not certificate:
            raise SamsungIPControlProtocolError(
                "The TV did not provide a TLS certificate"
            )
        return certificate

    @staticmethod
    def _fingerprint(certificate: bytes) -> str:
        return hashlib.sha256(certificate).hexdigest().upper()

    @staticmethod
    def _normalize_certificate_fingerprint(value: str) -> str:
        normalized = value.replace(":", "").strip().upper()
        if len(normalized) != 64 or any(
            character not in "0123456789ABCDEF" for character in normalized
        ):
            raise ValueError("Invalid SHA-256 certificate fingerprint")
        return normalized

    def _validate_peer_certificate(self, certificate: bytes) -> None:
        actual = self._fingerprint(certificate)
        expected = self._certificate_fingerprint
        if expected is not None and not hmac.compare_digest(actual, expected):
            raise SamsungIPControlCertificateError(
                "The TV TLS certificate changed; credentials were not transmitted"
            )
