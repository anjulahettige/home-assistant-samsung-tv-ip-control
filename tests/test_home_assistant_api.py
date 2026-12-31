"""Focused tests that run when the pinned Home Assistant package is installed."""

from __future__ import annotations

import asyncio
import base64
import json
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

try:
    from aiohttp import Fingerprint, WSMsgType
    from homeassistant.components.http import KEY_HASS, KEY_HASS_USER
    from homeassistant.components.media_player import (
        MediaPlayerEntityFeature,
        MediaType,
    )
    from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PORT
    from homeassistant.core import SupportsResponse
    from homeassistant.exceptions import (
        ConfigEntryAuthFailed,
        HomeAssistantError,
        ServiceValidationError,
    )
    from homeassistant.helpers.update_coordinator import UpdateFailed
except ModuleNotFoundError as ex:
    raise unittest.SkipTest(
        "Home Assistant API tests require the pinned package"
    ) from ex

from custom_components.samsung_ip_control import (
    app_client as app_client_module,
)
from custom_components.samsung_ip_control import async_setup, async_setup_entry
from custom_components.samsung_ip_control import (
    coordinator as coordinator_module,
)
from custom_components.samsung_ip_control.app_client import (
    MAX_RESPONSE_BYTES as MAX_APP_RESPONSE_BYTES,
)
from custom_components.samsung_ip_control.app_client import (
    MISSING_RECHECK_SECONDS,
    SamsungAppLaunchError,
    SamsungAppNotInstalledError,
    SamsungAppStateClient,
    SamsungAppStateError,
)
from custom_components.samsung_ip_control.client import (
    SamsungIPControlAuthError,
    SamsungIPControlClient,
    SamsungIPControlProtocolError,
    SamsungIPControlTransportError,
)
from custom_components.samsung_ip_control.config_flow import (
    SamsungIPControlConfigFlow,
    SamsungIPControlOptionsFlow,
    _certificate_id,
    _serial_hash,
)
from custom_components.samsung_ip_control.const import (
    APP_STATE_IDS,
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
    DOMAIN,
    HOME_PICTURE_MODE,
)
from custom_components.samsung_ip_control.coordinator import (
    SamsungIPControlCoordinator,
)
from custom_components.samsung_ip_control.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.samsung_ip_control.media_player import (
    SamsungIPControlMediaPlayer,
)
from custom_components.samsung_ip_control.remote import SamsungIPControlRemote
from custom_components.samsung_ip_control.sensitive_text import (
    MAX_REQUEST_BYTES,
    SENSITIVE_TEXT_API_URL,
    SamsungSensitiveTextView,
)
from custom_components.samsung_ip_control.text_client import (
    MAX_TEXT_LENGTH,
    SamsungTextInputClient,
    SamsungTextInputProtocolError,
)


class FakeTextWebSocket:
    """Record text-input WebSocket messages."""

    def __init__(self, responses: list[types.SimpleNamespace] | None = None) -> None:
        self.sent: list[dict[str, object]] = []
        self.closed = False
        self.responses = responses or []
        self._closed_event = asyncio.Event()

    async def send_json(self, payload: dict[str, object]) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.closed = True
        self._closed_event.set()

    async def receive(self) -> types.SimpleNamespace:
        if self.responses:
            return self.responses.pop(0)
        await self._closed_event.wait()
        return types.SimpleNamespace(type=WSMsgType.CLOSED, data=None)


class FakeTextSession:
    """Record certificate-pinned WebSocket connections."""

    def __init__(self, websocket: FakeTextWebSocket) -> None:
        self.ws_connect = AsyncMock(return_value=websocket)


class FakeAppResponse:
    """Serve one application status answer."""

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.content = types.SimpleNamespace(iter_chunked=self._chunks)
        self._body = body

    async def _chunks(self, size: int):
        for start in range(0, len(self._body), size):
            yield self._body[start : start + size]

    async def __aenter__(self) -> FakeAppResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeAppSession:
    """Answer application status requests from a table keyed by application ID."""

    def __init__(self, answers: dict[str, object]) -> None:
        self.answers = answers
        self.requests: list[dict[str, object]] = []

    def post(self, url: object, **kwargs: object) -> FakeAppResponse:
        return self.get(url, method="POST", **kwargs)

    def get(self, url: object, **kwargs: object) -> FakeAppResponse:
        self.requests.append({"url": url, **kwargs})
        answer = self.answers.get(str(url).rsplit("/", 1)[-1], 404)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return FakeAppResponse(answer, b"{}")
        if isinstance(answer, bytes):
            return FakeAppResponse(200, answer)
        return FakeAppResponse(200, json.dumps(answer).encode())

    def requested_ids(self) -> list[str]:
        return [str(request["url"]).rsplit("/", 1)[-1] for request in self.requests]


class FakeConfigEntries:
    """Provide the config-entry methods used for identity checks."""

    def __init__(self, entries: list[types.SimpleNamespace]) -> None:
        self.entries = entries

    def async_entries(self, domain: str) -> list[types.SimpleNamespace]:
        if domain != DOMAIN:
            raise AssertionError("Unexpected integration domain")
        return self.entries

    def async_entry_for_domain_unique_id(
        self, domain: str, unique_id: str
    ) -> types.SimpleNamespace | None:
        return next(
            (
                entry
                for entry in self.async_entries(domain)
                if entry.unique_id == unique_id
            ),
            None,
        )


class FakeSensitiveTextRequest:
    """Provide only the authenticated request data used by the private view."""

    def __init__(
        self,
        hass: object,
        user: object,
        payload: object,
        *,
        content_length: int = 128,
    ) -> None:
        self.app = {KEY_HASS: hass}
        self.content_length = content_length
        self._user = user
        self.json = AsyncMock(return_value=payload)

    def __getitem__(self, key: object) -> object:
        if key != KEY_HASS_USER:
            raise KeyError(key)
        return self._user


class HomeAssistantApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_integration_registers_text_action_under_its_domain(self) -> None:
        http = types.SimpleNamespace(
            async_register_static_paths=AsyncMock(),
            register_view=Mock(),
        )
        with patch(
            "custom_components.samsung_ip_control.services.service.async_register_platform_entity_service"
        ) as register:
            result = await async_setup(types.SimpleNamespace(http=http), {})

        self.assertTrue(result)
        http.async_register_static_paths.assert_awaited_once()
        static_path = http.async_register_static_paths.await_args.args[0][0]
        self.assertEqual(
            static_path.url_path,
            "/samsung_ip_control_static/samsung-ip-remote-card.js",
        )
        self.assertFalse(static_path.cache_headers)
        send_text, read_state = register.call_args_list
        self.assertEqual(send_text.args[1:3], (DOMAIN, "send_text"))
        self.assertEqual(send_text.kwargs["entity_domain"], "remote")
        self.assertEqual(send_text.kwargs["func"], "async_send_text")
        self.assertEqual(read_state.args[1:3], (DOMAIN, "read_state"))
        self.assertEqual(read_state.kwargs["entity_domain"], "remote")
        self.assertEqual(read_state.kwargs["func"], "async_read_state")
        self.assertEqual(read_state.kwargs["supports_response"], SupportsResponse.ONLY)
        http.register_view.assert_called_once()
        view = http.register_view.call_args.args[0]
        self.assertIsInstance(view, SamsungSensitiveTextView)
        self.assertEqual(view.url, SENSITIVE_TEXT_API_URL)
        self.assertTrue(view.requires_auth)

    async def test_sensitive_text_api_is_permission_checked_and_non_persistent(
        self,
    ) -> None:
        text_client = types.SimpleNamespace(async_send_text=AsyncMock())
        config_entry = types.SimpleNamespace(
            domain=DOMAIN,
            runtime_data=types.SimpleNamespace(text_client=text_client),
        )
        hass = types.SimpleNamespace(
            config_entries=types.SimpleNamespace(
                async_get_entry=Mock(return_value=config_entry)
            )
        )
        registry = types.SimpleNamespace(
            async_get=Mock(
                return_value=types.SimpleNamespace(
                    platform=DOMAIN,
                    config_entry_id="test-entry",
                )
            )
        )
        user = types.SimpleNamespace(
            permissions=types.SimpleNamespace(check_entity=Mock(return_value=True))
        )
        request = FakeSensitiveTextRequest(
            hass,
            user,
            {
                "entity_id": "remote.samsung_tv_remote",
                "password": "transient value",
            },
        )

        with patch(
            "custom_components.samsung_ip_control.sensitive_text.er.async_get",
            return_value=registry,
        ):
            response = await SamsungSensitiveTextView().post(request)

        text_client.async_send_text.assert_awaited_once_with(
            "transient value", submit=False
        )
        user.permissions.check_entity.assert_called_once()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Pragma"], "no-cache")
        self.assertEqual(json.loads(response.body), {"success": True})
        self.assertNotIn(b"transient value", response.body)

    async def test_sensitive_text_api_rejects_oversized_body_before_parsing(
        self,
    ) -> None:
        request = FakeSensitiveTextRequest(
            types.SimpleNamespace(),
            types.SimpleNamespace(),
            {},
            content_length=MAX_REQUEST_BYTES + 1,
        )

        response = await SamsungSensitiveTextView().post(request)

        self.assertEqual(response.status, 413)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        request.json.assert_not_awaited()

    def test_options_flow_uses_current_config_entry_api(self) -> None:
        options_flow = SamsungIPControlConfigFlow.async_get_options_flow(
            types.SimpleNamespace()
        )
        self.assertIsNone(options_flow._pending_text_port)

    @staticmethod
    def _identity_flow(*entries: types.SimpleNamespace) -> SamsungIPControlConfigFlow:
        """Exercise the real flow with an in-memory entry registry."""
        flow = SamsungIPControlConfigFlow()
        flow.hass = types.SimpleNamespace(
            config_entries=FakeConfigEntries(list(entries))
        )
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
        flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}
        flow.async_abort = lambda **kwargs: {"type": "abort", **kwargs}
        flow.async_update_reload_and_abort = Mock(return_value={"type": "abort"})
        if entries:
            flow._get_reauth_entry = Mock(return_value=entries[0])
            flow._get_reconfigure_entry = Mock(return_value=entries[0])
        return flow

    async def test_pairing_and_polling_without_device_information(self) -> None:
        flow = self._identity_flow()
        flow.hass.loop = asyncio.get_running_loop()
        flow.hass.async_add_executor_job = AsyncMock(
            side_effect=lambda target, *args: target(*args)
        )
        pin = "A" * 64
        calls = []

        def respond(body, timeout):
            request = json.loads(body)
            method = request["method"]
            calls.append(method)
            response = {
                "createAccessToken": {"result": {"AccessToken": "test-token"}},
                "powerControl": {"result": {"power": "powerOn"}},
                "getTVStates": {"result": {"volume": 12, "inputSource": "HDMI1"}},
                "getDeviceInformation": {"error": {"code": -32601}},
            }[method]
            return json.dumps({"jsonrpc": "2.0", "id": request["id"], **response})

        with (
            patch.object(
                SamsungIPControlClient,
                "_sync_get_certificate_fingerprint",
                return_value=pin,
            ),
            patch.object(SamsungIPControlClient, "_sync_post", side_effect=respond),
            patch("homeassistant.helpers.frame.report_usage"),
        ):
            result = await flow.async_step_user(
                {"name": "TV", CONF_HOST: "192.0.2.1", CONF_PORT: 1516}
            )
            self.assertEqual(result["type"], "create_entry")
            identity = result["data"][CONF_ENTITY_IDENTITY]
            self.assertEqual(identity, _certificate_id(pin))
            self.assertNotIn(pin, identity)
            self.assertNotIn(CONF_SERIAL_HASH, result["data"])
            flow.async_set_unique_id.assert_awaited_once_with(identity)
            flow._abort_if_unique_id_configured.assert_called_once()
            client = SamsungIPControlClient(
                flow.hass,
                result["data"][CONF_HOST],
                token=result["data"][CONF_TOKEN],
                certificate_fingerprint=result["data"][CONF_CERTIFICATE_FINGERPRINT],
            )
            coordinator = SamsungIPControlCoordinator(flow.hass, client)
            for _ in range(2):
                coordinator.data = await coordinator._async_update_data()
                self.assertTrue(coordinator.data["power"])
                self.assertEqual(coordinator.data["volume_level"], 0.12)
            self.assertEqual(calls.count("getDeviceInformation"), 2)
            runtime = types.SimpleNamespace(
                client=client, coordinator=coordinator, text_client=None
            )
            entry = types.SimpleNamespace(
                data=result["data"], title="TV", options={}, runtime_data=runtime
            )
            remote = SamsungIPControlRemote(entry, runtime)
            details = remote.device_info
            # Home Assistant 2026.8 returns DeviceInfo as a dictionary.
            if isinstance(details, dict):
                details = types.SimpleNamespace(**details)
            self.assertIsNone(details.serial_number)
            self.assertIsNone(details.model)
            self.assertIsNone(details.sw_version)
            diagnostics = await async_get_config_entry_diagnostics(flow.hass, entry)
            self.assertNotIn(identity, json.dumps(diagnostics))
            self.assertNotIn(pin, json.dumps(diagnostics))

    async def test_setup_preserves_serial_requirements_and_rejects_shared_pins(
        self,
    ) -> None:
        pin = "A" * 64
        user_input = {"name": "TV", CONF_HOST: "192.0.2.1", CONF_PORT: 1516}
        with (
            patch.object(
                SamsungIPControlClient,
                "async_trust_current_certificate",
                return_value=pin,
            ),
            patch.object(
                SamsungIPControlClient, "async_pair", return_value="test-token"
            ) as pair,
            patch.object(SamsungIPControlClient, "async_get_power", return_value=True),
            patch.object(
                SamsungIPControlClient, "async_get_device_information"
            ) as info,
        ):
            flow = self._identity_flow()
            info.return_value = {"serial": ""}
            result = await flow.async_step_user(user_input)
            self.assertEqual(result["errors"], {"base": "missing_unique_id"})
            info.return_value = {"serial": "verified-serial"}
            result = await flow.async_step_user(user_input)
            self.assertEqual(
                result["data"][CONF_SERIAL_HASH], _serial_hash("verified-serial")
            )
            flow.async_set_unique_id.assert_awaited_once_with("verified-serial")

            entry = types.SimpleNamespace(
                unique_id="verified-serial", data=result["data"]
            )
            info.return_value = None
            result = await self._identity_flow(entry).async_step_user(user_input)
            self.assertEqual(result["reason"], "already_configured")
            entry.unique_id = _certificate_id(pin)
            pair.reset_mock()
            result = await self._identity_flow(entry).async_step_user(user_input)
            self.assertEqual(result["reason"], "already_configured")
            pair.assert_not_awaited()
            self.assertNotEqual(_certificate_id(pin), _certificate_id("A" * 63 + "B"))

    async def test_certificate_identity_survives_reauth_and_reconfiguration(
        self,
    ) -> None:
        entry, flow = self._reconfigure_flow()
        entry.unique_id = _certificate_id(entry.data[CONF_CERTIFICATE_FINGERPRINT])
        entry.data[CONF_ENTITY_IDENTITY] = entry.unique_id
        del entry.data[CONF_SERIAL_HASH]
        connection = {CONF_HOST: "192.0.2.2", CONF_PORT: 1516, CONF_MAC: ""}
        with (
            patch.object(
                SamsungIPControlClient, "async_pair", return_value="new-token"
            ),
            patch.object(SamsungIPControlClient, "async_get_power", return_value=True),
            patch.object(
                SamsungIPControlClient,
                "async_get_device_information",
                return_value=None,
            ) as info,
        ):
            await flow.async_step_reauth_confirm({})
            await flow.async_step_reconfigure(connection)
            flow._reconfigure_connection = connection
            await flow.async_step_reconfigure_pair({})
            self.assertEqual(flow.async_update_reload_and_abort.call_count, 3)
            for call in flow.async_update_reload_and_abort.call_args_list:
                self.assertEqual(call.kwargs["unique_id"], entry.unique_id)
                self.assertNotIn(CONF_SERIAL_HASH, call.kwargs["data_updates"])

            info.return_value = {"serial": "new-serial"}
            await flow.async_step_reconfigure(connection)
            updated = flow.async_update_reload_and_abort.call_args.kwargs
            self.assertEqual(updated["unique_id"], "new-serial")
            self.assertEqual(
                updated["data_updates"][CONF_ENTITY_IDENTITY], entry.unique_id
            )
            self.assertEqual(
                updated["data_updates"][CONF_SERIAL_HASH], _serial_hash("new-serial")
            )

    async def test_missing_method_cannot_replace_an_existing_identity(self) -> None:
        entry, flow = self._reconfigure_flow()
        with (
            patch.object(
                SamsungIPControlClient, "async_pair", return_value="new-token"
            ),
            patch.object(SamsungIPControlClient, "async_get_power", return_value=True),
            patch.object(
                SamsungIPControlClient,
                "async_get_device_information",
                return_value=None,
            ),
        ):
            result = await flow.async_step_reauth_confirm({})
            self.assertEqual(result["errors"], {"base": "device_mismatch"})
            entry.unique_id = _certificate_id("B" * 64)
            del entry.data[CONF_SERIAL_HASH]
            result = await flow.async_step_reconfigure(
                {CONF_HOST: "192.0.2.2", CONF_PORT: 1516}
            )
            self.assertEqual(result["errors"], {"base": "device_mismatch"})
            flow.async_update_reload_and_abort.assert_not_called()

    async def test_reauthentication_replaces_token_after_identity_check(self) -> None:
        entry = types.SimpleNamespace(
            entry_id="entry-one",
            unique_id="verified-serial",
            data={
                CONF_HOST: "192.0.2.1",
                CONF_PORT: 1516,
                CONF_MAC: "",
                CONF_TOKEN: "rejected-token",
                CONF_CERTIFICATE_FINGERPRINT: "A" * 64,
                CONF_ENTITY_IDENTITY: "stable-entity-identity",
                CONF_SERIAL_HASH: _serial_hash("verified-serial"),
            },
        )
        flow = self._identity_flow(entry)
        update_reload_and_abort = flow.async_update_reload_and_abort
        client = types.SimpleNamespace(
            certificate_fingerprint="A" * 64,
            async_trust_current_certificate=AsyncMock(),
            async_pair=AsyncMock(return_value="replacement-token"),
            async_get_power=AsyncMock(return_value=True),
            async_get_device_information=AsyncMock(
                return_value={"serial": "verified-serial"}
            ),
        )

        with patch(
            "custom_components.samsung_ip_control.config_flow.SamsungIPControlClient",
            return_value=client,
        ):
            result = await SamsungIPControlConfigFlow.async_step_reauth_confirm(
                flow, {}
            )

        self.assertEqual(result, {"type": "abort"})
        client.async_trust_current_certificate.assert_not_awaited()
        flow.async_set_unique_id.assert_awaited_once_with("verified-serial")
        update_reload_and_abort.assert_called_once_with(
            entry,
            unique_id="verified-serial",
            data_updates={
                CONF_TOKEN: "replacement-token",
                CONF_CERTIFICATE_FINGERPRINT: "A" * 64,
                CONF_ENTITY_IDENTITY: "stable-entity-identity",
                CONF_SERIAL_HASH: _serial_hash("verified-serial"),
            },
        )

    async def test_legacy_reauthentication_establishes_missing_pin(self) -> None:
        entry = types.SimpleNamespace(
            entry_id="entry-one",
            unique_id="192.0.2.1",
            data={
                CONF_HOST: "192.0.2.1",
                CONF_PORT: 1516,
                CONF_MAC: "",
                CONF_TOKEN: "rejected-token",
            },
        )
        flow = self._identity_flow(entry)
        update_reload_and_abort = flow.async_update_reload_and_abort
        client = types.SimpleNamespace(
            certificate_fingerprint=None,
            async_pair=AsyncMock(return_value="replacement-token"),
            async_get_power=AsyncMock(return_value=True),
            async_get_device_information=AsyncMock(
                return_value={"serial": "verified-serial"}
            ),
        )

        async def trust_current_certificate() -> str:
            client.certificate_fingerprint = "B" * 64
            return client.certificate_fingerprint

        client.async_trust_current_certificate = AsyncMock(
            side_effect=trust_current_certificate
        )

        with patch(
            "custom_components.samsung_ip_control.config_flow.SamsungIPControlClient",
            return_value=client,
        ):
            result = await SamsungIPControlConfigFlow.async_step_reauth_confirm(
                flow, {}
            )

        self.assertEqual(result, {"type": "abort"})
        client.async_trust_current_certificate.assert_awaited_once()
        update_reload_and_abort.assert_called_once_with(
            entry,
            unique_id="verified-serial",
            data_updates={
                CONF_TOKEN: "replacement-token",
                CONF_CERTIFICATE_FINGERPRINT: "B" * 64,
                CONF_ENTITY_IDENTITY: "192.0.2.1",
                CONF_SERIAL_HASH: _serial_hash("verified-serial"),
            },
        )

    def _reconfigure_flow(
        self,
    ) -> tuple[types.SimpleNamespace, SamsungIPControlConfigFlow]:
        """Return a paired entry and a reconfigure flow stub for it."""
        entry = types.SimpleNamespace(
            entry_id="entry-one",
            unique_id="verified-serial",
            data={
                CONF_HOST: "192.0.2.1",
                CONF_PORT: 1516,
                CONF_MAC: "",
                CONF_TOKEN: "rejected-token",
                CONF_CERTIFICATE_FINGERPRINT: "A" * 64,
                CONF_ENTITY_IDENTITY: "stable-entity-identity",
                CONF_SERIAL_HASH: _serial_hash("verified-serial"),
            },
            async_get_active_flows=Mock(return_value=[]),
        )
        return entry, self._identity_flow(entry)

    async def test_reconfigure_pairs_again_when_the_token_is_rejected(self) -> None:
        entry, flow = self._reconfigure_flow()
        rejecting_client = types.SimpleNamespace(
            async_get_power=AsyncMock(side_effect=SamsungIPControlAuthError("stale"))
        )
        pairing_client = types.SimpleNamespace(
            async_pair=AsyncMock(return_value="replacement-token"),
            async_get_power=AsyncMock(return_value=True),
            async_get_device_information=AsyncMock(
                return_value={"serial": "verified-serial"}
            ),
        )

        with patch(
            "custom_components.samsung_ip_control.config_flow.SamsungIPControlClient",
            side_effect=[rejecting_client, pairing_client],
        ) as client_class:
            form = await SamsungIPControlConfigFlow.async_step_reconfigure(
                flow, {CONF_HOST: "192.0.2.2", CONF_PORT: 1516, CONF_MAC: ""}
            )
            result = await SamsungIPControlConfigFlow.async_step_reconfigure_pair(
                flow, {}
            )

        self.assertEqual(form["step_id"], "reconfigure_pair")
        self.assertEqual(result, {"type": "abort"})
        self.assertEqual(client_class.call_args.args[1], "192.0.2.2")
        self.assertEqual(
            client_class.call_args.kwargs["certificate_fingerprint"], "A" * 64
        )
        flow.async_update_reload_and_abort.assert_called_once_with(
            entry,
            unique_id="verified-serial",
            data_updates={
                CONF_HOST: "192.0.2.2",
                CONF_PORT: 1516,
                CONF_MAC: "",
                CONF_TOKEN: "replacement-token",
                CONF_ENTITY_IDENTITY: "stable-entity-identity",
                CONF_SERIAL_HASH: _serial_hash("verified-serial"),
            },
        )

    async def test_reconfigure_defers_to_an_open_reauthentication(self) -> None:
        entry, flow = self._reconfigure_flow()
        entry.async_get_active_flows.return_value = [{"flow_id": "reauth-flow"}]
        rejecting_client = types.SimpleNamespace(
            async_get_power=AsyncMock(side_effect=SamsungIPControlAuthError("stale"))
        )

        with patch(
            "custom_components.samsung_ip_control.config_flow.SamsungIPControlClient",
            return_value=rejecting_client,
        ) as client_class:
            result = await SamsungIPControlConfigFlow.async_step_reconfigure(
                flow, {CONF_HOST: "192.0.2.2", CONF_PORT: 1516, CONF_MAC: ""}
            )

        self.assertEqual(result["step_id"], "reconfigure")
        self.assertEqual(result["errors"], {"base": "authentication_failed"})
        entry.async_get_active_flows.assert_called_once_with(flow.hass, {"reauth"})
        client_class.assert_called_once()
        flow.async_update_reload_and_abort.assert_not_called()

    async def test_reconfigure_pairing_rejects_a_different_tv(self) -> None:
        _, flow = self._reconfigure_flow()
        flow._reconfigure_connection = {
            CONF_HOST: "192.0.2.2",
            CONF_PORT: 1516,
            CONF_MAC: "",
        }
        pairing_client = types.SimpleNamespace(
            async_pair=AsyncMock(return_value="other-tv-token"),
            async_get_power=AsyncMock(return_value=True),
            async_get_device_information=AsyncMock(
                return_value={"serial": "other-serial"}
            ),
        )

        with patch(
            "custom_components.samsung_ip_control.config_flow.SamsungIPControlClient",
            return_value=pairing_client,
        ):
            result = await SamsungIPControlConfigFlow.async_step_reconfigure_pair(
                flow, {}
            )

        self.assertEqual(result["errors"], {"base": "device_mismatch"})
        flow.async_update_reload_and_abort.assert_not_called()

    async def test_disabling_text_input_removes_only_pairing_secrets(self) -> None:
        current_options = {
            CONF_TEXT_INPUT_ENABLED: True,
            CONF_TEXT_INPUT_PORT: 8002,
            CONF_TEXT_INPUT_TOKEN: "separate-text-token",
            CONF_TEXT_INPUT_CERTIFICATE_FINGERPRINT: "C" * 64,
            "unrelated_option": "retained",
        }
        create_entry = Mock(side_effect=lambda *, title, data: data)
        flow = types.SimpleNamespace(
            config_entry=types.SimpleNamespace(options=current_options),
            _pending_text_port=None,
            async_create_entry=create_entry,
        )

        result = await SamsungIPControlOptionsFlow.async_step_init(
            flow,
            {
                CONF_TEXT_INPUT_ENABLED: False,
                CONF_TEXT_INPUT_PORT: 8002,
            },
        )

        self.assertEqual(
            result,
            {
                CONF_TEXT_INPUT_ENABLED: False,
                CONF_TEXT_INPUT_PORT: 8002,
                CONF_POWER_ON_RESUME: False,
                CONF_SCREEN_DETECTION: False,
                CONF_APPS: [],
                "unrelated_option": "retained",
            },
        )
        self.assertNotIn(CONF_TEXT_INPUT_TOKEN, result)
        self.assertNotIn(CONF_TEXT_INPUT_CERTIFICATE_FINGERPRINT, result)

    async def test_text_input_pairing_uses_pinned_secure_websocket(self) -> None:
        response = {
            "event": "ms.channel.connect",
            "data": {"token": "separate-pairing-token"},
        }
        websocket = FakeTextWebSocket(
            [types.SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(response))]
        )
        session = FakeTextSession(websocket)
        client = SamsungTextInputClient(
            types.SimpleNamespace(),
            "192.0.2.1",
            port=8002,
            certificate_fingerprint="A" * 64,
        )

        with patch(
            "custom_components.samsung_ip_control.text_client.async_get_clientsession",
            return_value=session,
        ):
            token = await client.async_pair()

        self.assertEqual(token, "separate-pairing-token")
        self.assertTrue(websocket.closed)
        session.ws_connect.assert_awaited_once()
        url = session.ws_connect.await_args.args[0]
        options = session.ws_connect.await_args.kwargs
        self.assertEqual(url.scheme, "wss")
        self.assertEqual(url.host, "192.0.2.1")
        self.assertEqual(url.port, 8002)
        self.assertEqual(
            url.path,
            "/api/v2/channels/samsung.remote.control",
        )
        self.assertNotIn("token", url.query)
        self.assertIsInstance(options["ssl"], Fingerprint)
        self.assertEqual(options["max_msg_size"], 64 * 1024)

    async def test_optional_text_input_reuses_one_bounded_session(self) -> None:
        client = SamsungTextInputClient(
            types.SimpleNamespace(),
            "192.0.2.1",
            token="separate-text-token",
            certificate_fingerprint="A" * 64,
        )
        websocket = FakeTextWebSocket()
        client._async_open = AsyncMock(  # type: ignore[method-assign]
            return_value=(websocket, {"event": "ms.channel.connect"})
        )

        await client.async_send_text("Y", submit=False)
        await client.async_send_text("You", submit=False)
        await client.async_send_text("Y", submit=False)
        await client.async_send_text("", submit=True)

        self.assertEqual(
            websocket.sent,
            [
                {
                    "method": "ms.remote.control",
                    "params": {
                        "Cmd": base64.b64encode(b"Y").decode("ascii"),
                        "DataOfCmd": "base64",
                        "TypeOfRemote": "SendInputString",
                    },
                },
                {
                    "method": "ms.remote.control",
                    "params": {
                        "Cmd": base64.b64encode(b"You").decode("ascii"),
                        "DataOfCmd": "base64",
                        "TypeOfRemote": "SendInputString",
                    },
                },
                {
                    "method": "ms.remote.control",
                    "params": {
                        "Cmd": base64.b64encode(b"Y").decode("ascii"),
                        "DataOfCmd": "base64",
                        "TypeOfRemote": "SendInputString",
                    },
                },
                {
                    "method": "ms.remote.control",
                    "params": {
                        "Cmd": "",
                        "DataOfCmd": "base64",
                        "TypeOfRemote": "SendInputString",
                    },
                },
                {
                    "method": "ms.remote.control",
                    "params": {"TypeOfRemote": "SendInputEnd"},
                },
            ],
        )
        client._async_open.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertFalse(websocket.closed)
        await client.async_close()
        self.assertTrue(websocket.closed)

        with self.assertRaises(ValueError):
            await client.async_send_text("contains\nnewline")
        with self.assertRaises(ValueError):
            await client.async_send_text("x" * (MAX_TEXT_LENGTH + 1))

    def test_text_input_rejects_unbounded_or_invalid_responses(self) -> None:
        with self.assertRaises(SamsungTextInputProtocolError):
            SamsungTextInputClient._parse_response("[]")
        with self.assertRaises(SamsungTextInputProtocolError):
            SamsungTextInputClient._parse_response("not-json")

    async def test_media_player_exposes_native_playback_and_app_launch(self) -> None:
        supported = object.__new__(SamsungIPControlMediaPlayer).supported_features
        for feature in (
            MediaPlayerEntityFeature.PLAY,
            MediaPlayerEntityFeature.PAUSE,
            MediaPlayerEntityFeature.STOP,
            MediaPlayerEntityFeature.PLAY_MEDIA,
        ):
            self.assertTrue(supported & feature)

        client = types.SimpleNamespace(
            async_send_navigation_key=AsyncMock(),
            async_launch_app=AsyncMock(),
        )
        coordinator, _ = self._coordinator()
        coordinator.async_apply_command_effect = Mock()
        coordinator.async_request_refresh = AsyncMock()
        player = types.SimpleNamespace(
            _client=client,
            _app_client=SamsungAppStateClient(types.SimpleNamespace(), "192.0.2.1"),
            coordinator=coordinator,
        )
        await SamsungIPControlMediaPlayer.async_media_play(player)
        await SamsungIPControlMediaPlayer.async_media_pause(player)
        await SamsungIPControlMediaPlayer.async_media_stop(player)
        await SamsungIPControlMediaPlayer.async_play_media(
            player, MediaType.APP, "netflix"
        )
        self.assertEqual(
            client.async_send_navigation_key.await_args_list,
            [
                unittest.mock.call("play"),
                unittest.mock.call("pause"),
                unittest.mock.call("stop"),
            ],
        )
        client.async_launch_app.assert_awaited_once_with("netflix")
        coordinator.async_request_refresh.assert_not_awaited()

        with self.assertRaises(ValueError):
            await SamsungIPControlMediaPlayer.async_play_media(
                player, MediaType.VIDEO, "https://example.invalid/video"
            )

    async def test_play_media_sets_text_in_the_active_field(self) -> None:
        text_client = types.SimpleNamespace(async_send_text=AsyncMock())
        player = types.SimpleNamespace(_text_client=text_client)
        # An empty value clears the field, as in the send_text action.
        for text in ("h", "ha", ""):
            await SamsungIPControlMediaPlayer.async_play_media(
                player, "send_text", text
            )
        self.assertEqual(
            text_client.async_send_text.await_args_list,
            [unittest.mock.call(text) for text in ("h", "ha", "")],
        )

    async def test_play_media_enter_finishes_the_input(self) -> None:
        text_client = types.SimpleNamespace(async_finish_input=AsyncMock())
        player = types.SimpleNamespace(_text_client=text_client)
        await SamsungIPControlMediaPlayer.async_play_media(
            player, "send_key", "KEY_ENTER"
        )
        text_client.async_finish_input.assert_awaited_once_with()

        # Other keys belong to the remote entity's allowlist.
        with self.assertRaises(ValueError):
            await SamsungIPControlMediaPlayer.async_play_media(
                player, "send_key", "KEY_POWER"
            )

    async def test_finishing_input_sends_no_text(self) -> None:
        client = SamsungTextInputClient(
            types.SimpleNamespace(),
            "192.0.2.1",
            token="token",
            certificate_fingerprint="A" * 64,
        )
        websocket = FakeTextWebSocket()
        client._async_open = AsyncMock(  # type: ignore[method-assign]
            return_value=(websocket, {"event": "ms.channel.connect"})
        )
        await client.async_finish_input()
        self.assertEqual(
            websocket.sent,
            [
                {
                    "method": "ms.remote.control",
                    "params": {"TypeOfRemote": "SendInputEnd"},
                }
            ],
        )
        await client.async_close()

    async def test_play_media_rejects_unusable_text_without_echoing_it(self) -> None:
        text_client = types.SimpleNamespace(async_send_text=AsyncMock())
        player = types.SimpleNamespace(_text_client=text_client)
        for text in ("two\nlines", "x" * (MAX_TEXT_LENGTH + 1)):
            with self.assertRaises(ServiceValidationError) as raised:
                await SamsungIPControlMediaPlayer.async_play_media(
                    player, "send_text", text
                )
            self.assertNotIn(text, str(raised.exception.translation_placeholders))
        text_client.async_send_text.assert_not_awaited()

    async def test_text_failures_are_translated_on_both_entities(self) -> None:
        failing = types.SimpleNamespace(
            async_send_text=AsyncMock(side_effect=SamsungTextInputProtocolError("no"))
        )
        for text_client, key in (
            (None, "text_input_not_configured"),
            (failing, "text_input_failed"),
        ):
            entity = types.SimpleNamespace(_text_client=text_client)
            for send in (
                SamsungIPControlMediaPlayer.async_play_media(entity, "send_text", "h"),
                SamsungIPControlRemote.async_send_text(entity, "h"),
            ):
                with self.assertRaises(HomeAssistantError) as raised:
                    await send
                self.assertEqual(raised.exception.translation_key, key)

    async def test_remote_commands_publish_without_blocking_on_a_refresh(self) -> None:
        client = types.SimpleNamespace(
            async_power_on=AsyncMock(),
            async_run_remote_command=AsyncMock(),
        )
        coordinator, _ = self._coordinator()
        coordinator.async_apply_command_effect = Mock()
        coordinator.async_request_refresh = AsyncMock()
        remote = types.SimpleNamespace(_client=client, coordinator=coordinator)

        await SamsungIPControlRemote.async_turn_on(remote)
        await SamsungIPControlRemote.async_send_command(remote, ["volume_up"])

        client.async_power_on.assert_awaited_once()
        client.async_run_remote_command.assert_awaited_once_with("volume_up")
        self.assertEqual(
            coordinator.async_apply_command_effect.call_args_list,
            [unittest.mock.call("power_on"), unittest.mock.call("volume_up")],
        )
        coordinator.async_request_refresh.assert_not_awaited()

    @staticmethod
    def _coordinator(**data: object) -> tuple[types.SimpleNamespace, list[dict]]:
        """Build a coordinator stand-in that records everything it publishes."""
        published: list[dict] = []
        stub = types.SimpleNamespace(
            data={
                "power": True,
                "source": "HDMI 1",
                "surface": None,
                "muted": False,
                "volume_level": 0.50,
                **data,
            },
            client=types.SimpleNamespace(power_on_resume=False),
            _wake_deadline=None,
            _surface=None,
            _surface_source=None,
            _surface_seen=False,
            _surface_commanded_at=None,
        )

        def publish(payload: dict) -> None:
            # The real coordinator makes each published snapshot the new
            # baseline, so consecutive commands have to compound.
            published.append(payload)
            stub.data = payload

        stub._async_publish = publish
        # Publishing must never go through async_set_updated_data, which resets
        # the refresh timer and would postpone the reconciling poll for as long
        # as someone keeps pressing buttons.
        stub.async_set_updated_data = Mock(
            side_effect=AssertionError("optimistic publish must not reset the poll")
        )
        return stub, published

    def test_publishing_notifies_listeners_without_rescheduling_the_poll(
        self,
    ) -> None:
        """A press every few seconds must not postpone the reconciling poll."""
        stub = types.SimpleNamespace(
            data={"power": False},
            async_update_listeners=Mock(),
            async_set_updated_data=Mock(),
        )
        SamsungIPControlCoordinator._async_publish(stub, {"power": True})

        self.assertEqual(stub.data, {"power": True})
        stub.async_update_listeners.assert_called_once()
        stub.async_set_updated_data.assert_not_called()

    def test_power_on_reports_the_home_surface_without_waiting_for_a_poll(
        self,
    ) -> None:
        """The set always wakes to Home and Samsung never reports it."""
        stub, published = self._coordinator(power=False)
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "power_on")
        self.assertEqual(published[-1]["power"], True)
        self.assertEqual(published[-1]["surface"], "Home")

    def _wake_coordinator(
        self, *readings: bool | Exception
    ) -> SamsungIPControlCoordinator:
        """Exercise command publication and polling on one coordinator."""
        hass = types.SimpleNamespace(loop=asyncio.get_running_loop())
        client = types.SimpleNamespace(
            power_on_resume=True,
            async_get_power=AsyncMock(side_effect=readings),
            async_get_states=AsyncMock(return_value={"inputSource": "HDMI1"}),
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = SamsungIPControlCoordinator(hass, client)
        coordinator.data = {"power": False, "surface": None}
        coordinator.device_information = {"model": "known"}
        return coordinator

    async def test_standby_during_wake_is_rechecked_before_publishing(self) -> None:
        for resume in (True, False):
            with self.subTest(resume=resume):
                coordinator = self._wake_coordinator(False, True)
                coordinator.client.power_on_resume = resume
                published = []
                coordinator.async_update_listeners = lambda: published.append(
                    coordinator.data["power"]
                )
                with (
                    patch.object(
                        coordinator_module, "monotonic", return_value=100
                    ) as clock,
                    patch.object(coordinator_module, "sleep") as wait,
                ):
                    coordinator.async_apply_command_effect("power_on")
                    clock.return_value = 103
                    coordinator.async_apply_command_effect("power_on")
                    await coordinator.async_refresh()
                data = coordinator.data
                self.assertEqual(published, [True, True, True])
                self.assertEqual(data["source"], "HDMI 1")
                self.assertEqual(data["surface"], None if resume else "Home")
                wait.assert_awaited_once_with(2)
                coordinator.client.async_get_states.assert_awaited_once()

    async def test_failed_wake_returns_to_standby_after_one_retry(self) -> None:
        coordinator = self._wake_coordinator(False, False)
        coordinator.client.power_on_resume = False
        coordinator.async_apply_command_effect("power_on")
        with patch.object(coordinator_module, "sleep") as wait:
            data = await coordinator._async_update_data()
        wait.assert_awaited_once()
        self.assertFalse(data["power"])
        self.assertIsNone(data["surface"])
        coordinator.client.async_get_states.assert_not_awaited()

    async def test_confirmed_wake_does_not_hide_a_real_shutdown(self) -> None:
        coordinator = self._wake_coordinator(True, False)
        coordinator.async_apply_command_effect("power_on")
        with patch.object(coordinator_module, "sleep") as wait:
            coordinator.data = await coordinator._async_update_data()
            self.assertTrue(coordinator.data["power"])
            data = await coordinator._async_update_data()
        self.assertFalse(data["power"])
        wait.assert_not_awaited()

    async def test_late_standby_read_needs_no_wake_retry(self) -> None:
        coordinator = self._wake_coordinator(False)
        with patch.object(coordinator_module, "monotonic", return_value=100) as clock:
            coordinator.async_apply_command_effect("power_on")
            clock.return_value = 106
            data = await coordinator._async_update_data()
        self.assertFalse(data["power"])
        coordinator.client.async_get_power.assert_awaited_once()

    async def test_turn_off_during_wake_cancels_the_retry(self) -> None:
        coordinator = self._wake_coordinator(False)
        coordinator.async_apply_command_effect("power_on")

        async def turn_off(delay: float) -> None:
            coordinator.async_apply_command_effect("power_off")

        with patch.object(coordinator_module, "sleep", side_effect=turn_off) as wait:
            data = await coordinator._async_update_data()
        wait.assert_awaited_once()
        self.assertFalse(data["power"])
        coordinator.client.async_get_power.assert_awaited_once()

    async def test_turn_off_wins_over_an_in_flight_wake_response(self) -> None:
        coordinator = self._wake_coordinator(False, True)
        coordinator.async_apply_command_effect("power_on")

        async def read_states() -> dict:
            coordinator.async_apply_command_effect("power_off")
            return {"inputSource": "HDMI1"}

        coordinator.client.async_get_states.side_effect = read_states
        with patch.object(coordinator_module, "sleep"):
            await coordinator.async_refresh()
        self.assertFalse(coordinator.data["power"])
        self.assertIsNone(coordinator.data["surface"])

    async def test_wake_confirmation_propagates_poll_errors(self) -> None:
        for error, expected in (
            (SamsungIPControlAuthError("rejected"), ConfigEntryAuthFailed),
            (SamsungIPControlTransportError("timeout"), UpdateFailed),
        ):
            with self.subTest(error=error):
                coordinator = self._wake_coordinator(False, error)
                coordinator.async_apply_command_effect("power_on")
                with (
                    patch.object(coordinator_module, "sleep"),
                    self.assertRaises(expected),
                ):
                    await coordinator._async_update_data()
                coordinator.client.async_get_states.assert_not_awaited()

    def test_input_selection_publishes_the_new_input_immediately(self) -> None:
        stub, published = self._coordinator()
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "hdmi_2")
        self.assertEqual(published[-1]["source"], "HDMI 2")
        self.assertIsNone(published[-1]["surface"])

    def test_application_launch_reports_its_surface_over_the_stale_input(self) -> None:
        stub, published = self._coordinator()
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "app_youtube")
        self.assertEqual(published[-1]["surface"], "YouTube")
        # Samsung keeps reporting the underlying input, so it must not change.
        self.assertEqual(published[-1]["source"], "HDMI 1")

    def test_application_aliases_resolve_to_one_surface_name(self) -> None:
        stub, published = self._coordinator()
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "app_prime_video")
        self.assertEqual(published[-1]["surface"], "Prime Video")

    def test_back_and_exit_fall_back_to_the_polled_input(self) -> None:
        for command in ("back", "exit"):
            stub, published = self._coordinator(surface="Home")
            stub._surface = "Home"
            SamsungIPControlCoordinator.async_apply_command_effect(stub, command)
            self.assertIsNone(published[-1]["surface"], command)

    def test_power_off_clears_the_tracked_surface(self) -> None:
        stub, published = self._coordinator(surface="Netflix")
        stub._surface = "Netflix"
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "power_off")
        self.assertEqual(published[-1]["power"], False)
        self.assertIsNone(published[-1]["surface"])

    def test_volume_and_mute_move_before_the_poll_confirms_them(self) -> None:
        stub, published = self._coordinator()
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "volume_up")
        self.assertAlmostEqual(published[-1]["volume_level"], 0.51)
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "volume_down")
        self.assertAlmostEqual(published[-1]["volume_level"], 0.50)
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "mute")
        self.assertTrue(published[-1]["muted"])

    def test_optimistic_volume_stays_inside_the_reported_range(self) -> None:
        stub, published = self._coordinator(volume_level=1.0)
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "volume_up")
        self.assertEqual(published[-1]["volume_level"], 1.0)

    def test_unknown_state_is_never_invented(self) -> None:
        """A missing reading stays missing rather than becoming a guess."""
        stub, published = self._coordinator(volume_level=None, muted=None)
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "volume_up")
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "mute")
        self.assertIsNone(published[-1]["volume_level"])
        self.assertIsNone(published[-1]["muted"])

    async def test_a_polled_input_change_clears_a_stale_surface(self) -> None:
        """Picking up the remote moves the input without telling the integration."""
        stub = types.SimpleNamespace(
            client=types.SimpleNamespace(
                async_get_power=AsyncMock(return_value=True),
                async_get_states=AsyncMock(
                    return_value={"inputSource": "HDMI2", "volume": 20}
                ),
                async_get_device_information=AsyncMock(return_value={}),
            ),
            _wake_deadline=None,
            device_information={"model": "known"},
            app_client=None,
            _async_get_channel=AsyncMock(return_value={}),
            _surface="Netflix",
            _surface_source="HDMI 1",
        )
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(data["source"], "HDMI 2")
        self.assertIsNone(data["surface"])

    async def test_a_surface_survives_while_the_polled_input_holds(self) -> None:
        stub = types.SimpleNamespace(
            client=types.SimpleNamespace(
                async_get_power=AsyncMock(return_value=True),
                async_get_states=AsyncMock(
                    return_value={"inputSource": "HDMI1", "volume": 20}
                ),
                async_get_device_information=AsyncMock(return_value={}),
            ),
            _wake_deadline=None,
            device_information={"model": "known"},
            app_client=None,
            _async_get_channel=AsyncMock(return_value={}),
            _surface="Netflix",
            _surface_source="HDMI 1",
        )
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(data["surface"], "Netflix")

    async def test_home_after_wake_binds_to_the_first_polled_input(self) -> None:
        """The pre-wake state has no source, but the TV still wakes to Home."""
        stub = types.SimpleNamespace(
            client=types.SimpleNamespace(
                async_get_power=AsyncMock(return_value=True),
                async_get_states=AsyncMock(
                    return_value={"inputSource": "HDMI3", "volume": 20}
                ),
                async_get_device_information=AsyncMock(return_value={}),
            ),
            _wake_deadline=None,
            device_information={"model": "known"},
            app_client=None,
            _async_get_channel=AsyncMock(return_value={}),
            _surface="Home",
            _surface_source=None,
        )
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(data["surface"], "Home")
        self.assertEqual(stub._surface_source, "HDMI 3")

    async def test_media_player_sets_absolute_volume_and_tunes_channels(
        self,
    ) -> None:
        entity = self._source_player()
        self.assertTrue(entity.supported_features & MediaPlayerEntityFeature.VOLUME_SET)
        self.assertIn("TV", entity.source_list)

        client = types.SimpleNamespace(
            async_set_volume=AsyncMock(),
            async_set_channel=AsyncMock(return_value=7),
        )
        coordinator, published = self._coordinator(surface="Netflix", muted=True)
        coordinator._surface = "Netflix"
        coordinator.async_apply_local_state = lambda **changes: (
            SamsungIPControlCoordinator.async_apply_local_state(coordinator, **changes)
        )
        player = types.SimpleNamespace(_client=client, coordinator=coordinator)

        await SamsungIPControlMediaPlayer.async_set_volume_level(player, 0.37)
        client.async_set_volume.assert_awaited_once_with(37)
        self.assertAlmostEqual(published[-1]["volume_level"], 0.37)
        # The tested TV clears mute when it applies a volume level.
        self.assertFalse(published[-1]["muted"])

        await SamsungIPControlMediaPlayer.async_play_media(
            player, MediaType.CHANNEL, "07"
        )
        client.async_set_channel.assert_awaited_once_with("07")
        self.assertEqual(published[-1]["channel"], "7")
        # A tuned channel replaces whatever application owned the screen.
        self.assertEqual(published[-1]["source"], "TV")
        self.assertIsNone(published[-1]["surface"])

    async def test_channel_failures_reach_home_assistant_as_action_errors(
        self,
    ) -> None:
        coordinator, published = self._coordinator()
        player = types.SimpleNamespace(
            _client=types.SimpleNamespace(
                async_set_channel=AsyncMock(side_effect=ValueError("5-1"))
            ),
            coordinator=coordinator,
        )
        with self.assertRaises(ServiceValidationError):
            await SamsungIPControlMediaPlayer.async_play_media(
                player, MediaType.CHANNEL, "5-1"
            )
        for failure in (
            SamsungIPControlProtocolError("rejected", code=-32601),
            SamsungIPControlTransportError("Could not reach the TV"),
        ):
            player._client.async_set_channel = AsyncMock(side_effect=failure)
            with self.assertRaises(HomeAssistantError) as raised:
                await SamsungIPControlMediaPlayer.async_play_media(
                    player, MediaType.CHANNEL, "7"
                )
            self.assertNotIsInstance(raised.exception, ServiceValidationError)
        self.assertEqual(published, [])

    async def test_leaving_the_tuner_clears_the_published_channel(self) -> None:
        for command in ("hdmi_2", "power_off"):
            stub, published = self._coordinator(
                source="TV", channel="7", channel_type="dtv"
            )
            SamsungIPControlCoordinator.async_apply_command_effect(stub, command)
            self.assertIsNone(published[-1]["channel"], command)
            self.assertIsNone(published[-1]["channel_type"], command)

        player = self._source_player()
        player.coordinator.data.update(
            power=True, source="TV", channel="7", channel_type="dtv"
        )
        await player.async_select_source("HDMI 1")
        self.assertEqual(player.source, "HDMI 1")
        self.assertIsNone(player.coordinator.data["channel"])
        await player.async_select_source("TV")
        self.assertEqual(player.source, "TV")

    def test_media_player_reports_the_polled_channel(self) -> None:
        coordinator = types.SimpleNamespace(
            data={
                "channel": "7",
                "channel_type": "dtv",
                "picture_mode": None,
                "sound_mode": None,
                "speaker": None,
            }
        )
        player = types.SimpleNamespace(
            _app_client=types.SimpleNamespace(custom_apps={self.NEBULA_ID: "Nebula"}),
            coordinator=coordinator,
        )
        attributes = SamsungIPControlMediaPlayer.extra_state_attributes.fget(player)
        self.assertIn("netflix", attributes["supported_apps"])
        self.assertIn("Nebula", attributes["supported_apps"])
        self.assertEqual(attributes["channel"], "7")
        self.assertEqual(attributes["channel_type"], "dtv")

    def _source_player(self, *readings: bool) -> SamsungIPControlMediaPlayer:
        """Exercise source actions and polling on the same coordinator."""
        coordinator = self._wake_coordinator(*readings)
        coordinator.client.async_select_source = AsyncMock()
        entry = types.SimpleNamespace(data={CONF_HOST: "192.0.2.1"})
        runtime = types.SimpleNamespace(
            coordinator=coordinator,
            client=coordinator.client,
            text_client=None,
            app_client=types.SimpleNamespace(custom_apps={}),
        )
        return SamsungIPControlMediaPlayer(entry, runtime)

    async def test_display_port_is_listed_only_for_the_odyssey_g9_model(self) -> None:
        player = self._source_player()
        base_sources = ["TV", "HDMI 1", "HDMI 2", "HDMI 3", "HDMI 4"]
        for details in (
            None,
            {},
            {"model": "25_RSM_QD"},
            {"model": "23_OSCS_GMT9_T10"},
        ):
            player.coordinator.device_information = details
            self.assertEqual(player.source_list, base_sources)
        player.coordinator.device_information = {"model": "23_OSCS_GMT9_T09"}
        self.assertEqual(player.source_list, [*base_sources, "DisplayPort"])

    async def test_poll_only_reports_display_port_when_a_scene_can_restore_it(
        self,
    ) -> None:
        for details, expected in (
            (None, None),
            ({}, None),
            ({"model": "25_RSM_QD"}, None),
            ({"model": "23_OSCS_GMT9_T09"}, "DisplayPort"),
        ):
            with self.subTest(details=details):
                player = self._source_player(True, True)
                coordinator = player.coordinator
                coordinator.device_information = None
                coordinator.client.async_get_device_information = AsyncMock(
                    return_value=details
                )
                coordinator.client.async_get_states.return_value = {
                    "inputSource": "Display Port"
                }
                for _ in range(2):
                    await coordinator.async_refresh()
                    self.assertEqual(coordinator.data["source"], expected)
                    self.assertEqual(player.state_attributes.get("source"), expected)
                coordinator.client.async_get_device_information.assert_awaited_once()

    async def test_unrelated_tv_rejects_display_port_before_device_request(
        self,
    ) -> None:
        player = self._source_player()
        for source in ("DisplayPort", "DISPLAY PORT", "HDMI 5"):
            with self.subTest(source=source):
                with self.assertRaises(ServiceValidationError) as raised:
                    await player.async_select_source(source)
                self.assertEqual(raised.exception.translation_key, "unsupported_source")
        player.coordinator.client.async_select_source.assert_not_awaited()

    async def test_confirmed_display_port_publishes_power_and_input_together(
        self,
    ) -> None:
        player = self._source_player()
        coordinator = player.coordinator
        coordinator.device_information = {"model": "23_OSCS_GMT9_T09"}
        coordinator.data.update(
            source="TV",
            channel="7",
            channel_type="dtv",
            surface="Home",
            app_id="1",
            app_name="Test",
        )
        remote = object.__new__(SamsungIPControlRemote)
        remote.coordinator = coordinator
        published = []
        coordinator.async_update_listeners = lambda: published.append(
            (player.state, player.source, remote.is_on)
        )
        await player.async_select_source("DisplayPort")
        self.assertEqual(published, [("on", "DisplayPort", True)])
        for key in ("channel", "channel_type", "surface", "app_id", "app_name"):
            self.assertIsNone(coordinator.data[key])
        coordinator.client.async_get_states.assert_not_awaited()

    async def test_older_poll_cannot_replace_a_confirmed_display_port_switch(
        self,
    ) -> None:
        player = self._source_player(True, True)
        coordinator = player.coordinator
        coordinator.device_information = {"model": "23_OSCS_GMT9_T09"}

        async def switch_during_app_read() -> None:
            await player.async_select_source("DisplayPort")

        coordinator.app_client = types.SimpleNamespace(
            async_get_visible_app=switch_during_app_read
        )
        await coordinator.async_refresh()
        self.assertEqual(player.source, "DisplayPort")
        coordinator.app_client = None
        await coordinator.async_refresh()
        self.assertEqual(player.source, "HDMI 1")

    async def test_display_port_failures_leave_both_power_and_source_unchanged(
        self,
    ) -> None:
        player = self._source_player()
        coordinator = player.coordinator
        coordinator.device_information = {"model": "23_OSCS_GMT9_T09"}
        coordinator.data["source"] = "HDMI 2"
        coordinator.async_update_listeners = Mock()
        for error in (
            SamsungIPControlProtocolError("unconfirmed"),
            SamsungIPControlTransportError("unreachable"),
            SamsungIPControlAuthError("rejected"),
        ):
            with self.subTest(error=error):
                coordinator.client.async_select_source.side_effect = error
                with self.assertRaises(HomeAssistantError) as raised:
                    await player.async_select_source("DisplayPort")
                self.assertNotIsInstance(raised.exception, ServiceValidationError)
                self.assertEqual(raised.exception.translation_key, "source_failed")
                self.assertEqual(
                    raised.exception.translation_placeholders, {"source": "DisplayPort"}
                )
                self.assertEqual(player.state, "off")
                self.assertEqual(player.source, "HDMI 2")
        coordinator.async_update_listeners.assert_not_called()

    def test_tuner_selection_publishes_the_tv_source_immediately(self) -> None:
        stub, published = self._coordinator(surface="Netflix")
        stub._surface = "Netflix"
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "tv")
        self.assertEqual(published[-1]["source"], "TV")
        self.assertIsNone(published[-1]["surface"])

    @staticmethod
    def _poll_stub(states: dict, channel: object) -> types.SimpleNamespace:
        """Build a coordinator stand-in that polls through the real channel reader."""
        stub = types.SimpleNamespace(
            client=types.SimpleNamespace(
                async_get_power=AsyncMock(return_value=True),
                async_get_states=AsyncMock(return_value=states),
                async_get_device_information=AsyncMock(return_value={}),
                async_get_channel=AsyncMock(side_effect=channel)
                if isinstance(channel, Exception)
                else AsyncMock(return_value=channel),
            ),
            _wake_deadline=None,
            device_information={"model": "known"},
            app_client=None,
            _surface=None,
            _surface_source=None,
            _channel_supported=True,
        )
        stub._async_get_channel = lambda source: (
            SamsungIPControlCoordinator._async_get_channel(stub, source)
        )
        return stub

    async def test_poll_reads_the_channel_only_on_the_tuner_input(self) -> None:
        current = {"atvDtv": "dtv", "airCable": "air", "channelNum": 7}
        tuner = self._poll_stub({"inputSource": "TV"}, current)
        data = await SamsungIPControlCoordinator._async_update_data(tuner)
        self.assertEqual(data["source"], "TV")
        self.assertEqual(data["channel"], "7")
        self.assertEqual(data["channel_type"], "dtv")

        # An unreported input right after a wake is not the tuner either.
        for states in ({"inputSource": "HDMI1"}, {"inputSource": "AV1"}, {}):
            other = self._poll_stub(states, current)
            data = await SamsungIPControlCoordinator._async_update_data(other)
            other.client.async_get_channel.assert_not_awaited()
            self.assertIsNone(data["channel"])
            self.assertIsNone(data["channel_type"])

    async def test_poll_reports_a_lost_tv_during_the_channel_read(self) -> None:
        stub = self._poll_stub(
            {"inputSource": "TV"}, SamsungIPControlTransportError("unreachable")
        )
        with self.assertRaises(UpdateFailed):
            await SamsungIPControlCoordinator._async_update_data(stub)
        stub = self._poll_stub({"inputSource": "TV"}, SamsungIPControlAuthError("no"))
        with self.assertRaises(ConfigEntryAuthFailed):
            await SamsungIPControlCoordinator._async_update_data(stub)

    async def test_poll_survives_a_tv_that_reports_no_channel(self) -> None:
        stub = self._poll_stub({"inputSource": "TV", "volume": 20}, None)
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertIsNone(data["channel"])
        self.assertAlmostEqual(data["volume_level"], 0.20)
        self.assertTrue(stub._channel_supported)

    async def test_poll_stops_asking_a_tv_without_the_channel_method(self) -> None:
        unsupported = SamsungIPControlProtocolError("rejected", code=-32601)
        stub = self._poll_stub({"inputSource": "TV", "volume": 20}, unsupported)
        for _ in range(2):
            data = await SamsungIPControlCoordinator._async_update_data(stub)
            self.assertIsNone(data["channel"])
            self.assertAlmostEqual(data["volume_level"], 0.20)
        stub.client.async_get_channel.assert_awaited_once()

    NETFLIX_ID = "3201907018807"
    YOUTUBE_ID = "111299001912"

    @staticmethod
    def _app_client(answers: dict[str, object]):
        session = FakeAppSession(answers)
        client = SamsungAppStateClient(types.SimpleNamespace(), "192.0.2.1")
        patcher = patch.object(
            app_client_module, "async_get_clientsession", return_value=session
        )
        return client, session, patcher

    async def test_app_state_reads_the_visible_application_without_a_token(
        self,
    ) -> None:
        hidden = {"name": "YouTube", "running": True, "visible": False}
        shown = {"name": "Netflix", "running": True, "visible": True}
        client, session, patcher = self._app_client(
            {self.YOUTUBE_ID: hidden, self.NETFLIX_ID: shown}
        )
        with patcher:
            self.assertEqual(await client.async_get_visible_app(), self.NETFLIX_ID)

        request = session.requests[0]
        self.assertEqual(str(request["url"]).split("/api/")[0], "http://192.0.2.1:8001")
        self.assertFalse(request["allow_redirects"])
        self.assertNotIn("headers", request)

    async def test_app_state_asks_the_last_visible_application_first(self) -> None:
        shown = {"visible": True}
        answers: dict[str, object] = {self.YOUTUBE_ID: shown, self.NETFLIX_ID: 200}
        client, session, patcher = self._app_client(answers)
        with patcher:
            await client.async_get_visible_app()
            session.requests.clear()
            self.assertEqual(await client.async_get_visible_app(), self.YOUTUBE_ID)
            self.assertEqual(session.requested_ids(), [self.YOUTUBE_ID])

            answers[self.YOUTUBE_ID] = {"visible": False}
            self.assertIsNone(await client.async_get_visible_app())

    async def test_app_state_stops_asking_for_applications_not_installed(
        self,
    ) -> None:
        client, session, patcher = self._app_client({self.NETFLIX_ID: 200})
        with patcher:
            self.assertIsNone(await client.async_get_visible_app())
            self.assertEqual(len(session.requests), len(APP_STATE_IDS))
            session.requests.clear()
            self.assertIsNone(await client.async_get_visible_app())
        self.assertEqual(session.requested_ids(), [self.NETFLIX_ID])

    async def test_app_state_asks_again_for_a_missing_application_later(
        self,
    ) -> None:
        client, session, patcher = self._app_client({})
        clock = Mock(return_value=100.0)
        with patcher, patch.object(app_client_module, "monotonic", new=clock):
            await client.async_get_visible_app()
            session.requests.clear()
            clock.return_value = 100.0 + MISSING_RECHECK_SECONDS - 1
            await client.async_get_visible_app()
            self.assertEqual(session.requests, [])
            clock.return_value = 100.0 + MISSING_RECHECK_SECONDS
            await client.async_get_visible_app()
            self.assertEqual(len(session.requests), len(APP_STATE_IDS))

    async def test_app_state_rejects_unusable_answers(self) -> None:
        oversized = b" " * (MAX_APP_RESPONSE_BYTES + 1)
        for answer in (500, 301, b"not-json", oversized, TimeoutError(), OSError()):
            with self.subTest(answer=str(answer)[:20]):
                client, _, patcher = self._app_client(
                    dict.fromkeys(APP_STATE_IDS, answer)
                )
                with patcher, self.assertRaises(SamsungAppStateError):
                    await client.async_get_visible_app()

    async def test_app_state_ignores_answers_that_are_not_a_visible_flag(
        self,
    ) -> None:
        for answer in ({"visible": "true"}, {"running": True}, [True], {"visible": 1}):
            with self.subTest(answer=answer):
                client, _, patcher = self._app_client(
                    dict.fromkeys(APP_STATE_IDS, answer)
                )
                with patcher:
                    self.assertIsNone(await client.async_get_visible_app())

    @staticmethod
    def _detecting_stub(
        states: dict, app: object, **tracked: object
    ) -> types.SimpleNamespace:
        """Build a coordinator stand-in that polls with screen detection on."""
        stub = types.SimpleNamespace(
            client=types.SimpleNamespace(
                async_get_power=AsyncMock(return_value=True),
                async_get_states=AsyncMock(return_value=states),
                async_get_device_information=AsyncMock(return_value={}),
            ),
            app_client=types.SimpleNamespace(
                app_names={**APP_STATE_IDS, "3202303030290": "Nebula"},
                async_get_visible_app=AsyncMock(side_effect=app)
                if isinstance(app, Exception)
                else AsyncMock(return_value=app),
            ),
            _wake_deadline=None,
            device_information={"model": "known"},
            _async_get_channel=AsyncMock(return_value={}),
            _surface=None,
            _surface_source=None,
            _surface_seen=False,
            _surface_commanded_at=None,
            _home_mode_seen=False,
            _app_read_failed=False,
        )
        for name, value in tracked.items():
            setattr(stub, name, value)
        stub._detect_surface = lambda *args, **kwargs: (
            SamsungIPControlCoordinator._detect_surface(stub, *args, **kwargs)
        )
        stub._log_app_read = lambda failure: SamsungIPControlCoordinator._log_app_read(
            stub, failure
        )
        return stub

    async def test_poll_reports_an_application_opened_with_the_tv_remote(
        self,
    ) -> None:
        states = {"inputSource": "HDMI1", "pictureMode": "Movie"}
        stub = self._detecting_stub(states, self.NETFLIX_ID)
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(data["surface"], "Netflix")
        self.assertEqual(data["app_id"], self.NETFLIX_ID)
        self.assertEqual(data["app_name"], "Netflix")

        # Leaving the application with the TV's remote returns to the input.
        stub.app_client.async_get_visible_app.return_value = None
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertIsNone(data["surface"])
        self.assertIsNone(data["app_name"])

    async def test_poll_reports_home_from_its_picture_mode(self) -> None:
        states = {"inputSource": "HDMI1", "pictureMode": HOME_PICTURE_MODE}
        stub = self._detecting_stub(states, None)
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(data["surface"], "Home")
        self.assertIsNone(data["app_name"])

        stub.client.async_get_states.return_value = {
            "inputSource": "HDMI1",
            "pictureMode": "Movie",
        }
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertIsNone(data["surface"])

    async def test_a_commanded_home_survives_on_a_tv_without_the_home_mode(
        self,
    ) -> None:
        """Only a TV that has reported the Home mode can rule Home out with it."""
        states = {"inputSource": "HDMI1", "pictureMode": "Movie"}
        stub = self._detecting_stub(
            states, None, _surface="Home", _surface_source="HDMI 1"
        )
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(data["surface"], "Home")

    async def test_a_launched_application_is_kept_until_the_tv_has_shown_it(
        self,
    ) -> None:
        states = {"inputSource": "HDMI1", "pictureMode": "Movie"}
        stub = self._detecting_stub(
            states, None, _surface="Netflix", _surface_source="HDMI 1"
        )
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(data["surface"], "Netflix")

        stub.app_client.async_get_visible_app.return_value = self.NETFLIX_ID
        await SamsungIPControlCoordinator._async_update_data(stub)
        stub.app_client.async_get_visible_app.return_value = None
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertIsNone(data["surface"])

    async def test_a_refused_application_read_keeps_the_rest_of_the_poll(
        self,
    ) -> None:
        states = {"inputSource": "HDMI1", "pictureMode": "Movie", "volume": 20}
        stub = self._detecting_stub(
            states,
            SamsungAppStateError("refused"),
            _surface="Netflix",
            _surface_source="HDMI 1",
            _surface_seen=True,
        )
        with self.assertLogs(coordinator_module._LOGGER, "WARNING") as logged:
            data = await SamsungIPControlCoordinator._async_update_data(stub)
            # A TV that keeps refusing is reported once, not every ten seconds.
            await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(len(logged.records), 1)
        self.assertEqual(data["volume_level"], 0.2)
        self.assertEqual(data["surface"], "Netflix")
        self.assertIsNone(data["app_id"])

        stub.app_client.async_get_visible_app.side_effect = None
        stub.app_client.async_get_visible_app.return_value = self.NETFLIX_ID
        with self.assertLogs(coordinator_module._LOGGER, "INFO") as logged:
            await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(len(logged.records), 1)

    async def test_home_is_ignored_while_a_launched_application_opens(self) -> None:
        """Home stays on screen for a moment after a launch from Home."""
        home = {"inputSource": "HDMI1", "pictureMode": HOME_PICTURE_MODE}
        viewer = {"inputSource": "HDMI1", "pictureMode": "Movie"}
        clock = Mock(return_value=105.0)
        # Hulu is launchable and has no application status to detect.
        for launched in ("Netflix", "Hulu"):
            with (
                self.subTest(launched=launched),
                patch.object(coordinator_module, "monotonic", new=clock),
            ):
                stub = self._detecting_stub(
                    home,
                    None,
                    _surface=launched,
                    _surface_source="HDMI 1",
                    _surface_commanded_at=100.0,
                )
                data = await SamsungIPControlCoordinator._async_update_data(stub)
                self.assertEqual(data["surface"], launched)

                stub.client.async_get_states.return_value = viewer
                data = await SamsungIPControlCoordinator._async_update_data(stub)
                self.assertEqual(data["surface"], launched)

    async def test_home_replaces_a_launch_that_never_opened(self) -> None:
        home = {"inputSource": "HDMI1", "pictureMode": HOME_PICTURE_MODE}
        stub = self._detecting_stub(
            home,
            None,
            _surface="Hulu",
            _surface_source="HDMI 1",
            _surface_commanded_at=100.0,
        )
        with patch.object(
            coordinator_module, "monotonic", new=Mock(return_value=120.0)
        ):
            data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(data["surface"], "Home")

    async def test_poll_skips_the_application_read_in_standby(self) -> None:
        stub = self._detecting_stub({}, self.NETFLIX_ID)
        stub.client.async_get_power.return_value = False
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        stub.app_client.async_get_visible_app.assert_not_awaited()
        self.assertIsNone(data["app_id"])
        self.assertIsNone(data["surface"])

    def test_power_key_wake_does_not_assume_the_home_surface(self) -> None:
        stub, published = self._coordinator(power=False)
        stub.client.power_on_resume = True
        SamsungIPControlCoordinator.async_apply_command_effect(stub, "power_on")
        self.assertEqual(published[-1]["power"], True)
        self.assertIsNone(published[-1]["surface"])

    def test_commands_clear_the_application_they_leave(self) -> None:
        for command in (
            "home",
            "hdmi_2",
            "tv",
            "power_off",
            "app_youtube",
            "back",
            "exit",
        ):
            with self.subTest(command=command):
                stub, published = self._coordinator(
                    app_id=self.NETFLIX_ID, app_name="Netflix"
                )
                SamsungIPControlCoordinator.async_apply_command_effect(stub, command)
                self.assertIsNone(published[-1]["app_id"])
                self.assertIsNone(published[-1]["app_name"])

    def test_media_player_reports_the_detected_application(self) -> None:
        player = types.SimpleNamespace(
            coordinator=types.SimpleNamespace(
                data={"app_id": self.NETFLIX_ID, "app_name": "Netflix"}
            )
        )
        self.assertEqual(
            SamsungIPControlMediaPlayer.app_id.fget(player), self.NETFLIX_ID
        )
        self.assertEqual(SamsungIPControlMediaPlayer.app_name.fget(player), "Netflix")

    async def test_optional_features_are_off_until_enabled(self) -> None:
        for options, resume, detection in (
            ({}, False, False),
            ({CONF_POWER_ON_RESUME: True, CONF_SCREEN_DETECTION: True}, True, True),
        ):
            with self.subTest(options=options):
                entry = types.SimpleNamespace(
                    data={
                        CONF_HOST: "192.0.2.1",
                        CONF_PORT: 1516,
                        CONF_TOKEN: "token-value",
                        CONF_CERTIFICATE_FINGERPRINT: "A" * 64,
                    },
                    options=options,
                )
                hass = types.SimpleNamespace(
                    config_entries=types.SimpleNamespace(
                        async_forward_entry_setups=AsyncMock()
                    )
                )
                coordinator = types.SimpleNamespace(
                    async_config_entry_first_refresh=AsyncMock()
                )
                with patch(
                    "custom_components.samsung_ip_control.SamsungIPControlCoordinator",
                    return_value=coordinator,
                ) as build:
                    await async_setup_entry(hass, entry)
                _, client, app_client = build.call_args.args
                self.assertEqual(client.power_on_resume, resume)
                self.assertEqual(app_client is not None, detection)
                # Launching a configured application needs no screen detection.
                self.assertIsNotNone(entry.runtime_data.app_client)

    async def test_options_keep_the_optional_features_through_every_branch(
        self,
    ) -> None:
        features = {CONF_POWER_ON_RESUME: True, CONF_SCREEN_DETECTION: True}
        paired = {
            CONF_TEXT_INPUT_ENABLED: True,
            CONF_TEXT_INPUT_PORT: 8002,
            CONF_TEXT_INPUT_TOKEN: "separate-text-token",
            CONF_TEXT_INPUT_CERTIFICATE_FINGERPRINT: "C" * 64,
        }
        for current, submitted in (
            # Text input stays off while both features are switched on.
            ({}, {CONF_TEXT_INPUT_ENABLED: False, **features}),
            # A paired text input is kept while both features are switched on.
            (paired, {CONF_TEXT_INPUT_ENABLED: True, **features}),
            # A form that omits the features leaves the stored choices alone.
            ({**paired, **features}, {CONF_TEXT_INPUT_ENABLED: True}),
        ):
            with self.subTest(current=sorted(current), submitted=sorted(submitted)):
                flow = types.SimpleNamespace(
                    config_entry=types.SimpleNamespace(options=current),
                    _pending_text_port=None,
                    _pending_features=None,
                    async_create_entry=Mock(side_effect=lambda *, title, data: data),
                )
                result = await SamsungIPControlOptionsFlow.async_step_init(
                    flow, {CONF_TEXT_INPUT_PORT: 8002, **submitted}
                )
                self.assertEqual(
                    {key: result[key] for key in features}, features, result
                )

    async def test_options_can_switch_the_optional_features_off(self) -> None:
        flow = types.SimpleNamespace(
            config_entry=types.SimpleNamespace(
                options={CONF_POWER_ON_RESUME: True, CONF_SCREEN_DETECTION: True}
            ),
            _pending_text_port=None,
            _pending_features=None,
            async_create_entry=Mock(side_effect=lambda *, title, data: data),
        )
        result = await SamsungIPControlOptionsFlow.async_step_init(
            flow,
            {
                CONF_TEXT_INPUT_ENABLED: False,
                CONF_TEXT_INPUT_PORT: 8002,
                CONF_POWER_ON_RESUME: False,
                CONF_SCREEN_DETECTION: False,
            },
        )
        self.assertFalse(result[CONF_POWER_ON_RESUME])
        self.assertFalse(result[CONF_SCREEN_DETECTION])

    async def test_options_keep_feature_choices_through_text_pairing(self) -> None:
        """Enabling text input adds a pairing step before anything is saved."""
        flow = types.SimpleNamespace(
            hass=types.SimpleNamespace(),
            config_entry=types.SimpleNamespace(
                data={CONF_HOST: "192.0.2.1"},
                options={CONF_POWER_ON_RESUME: True},
            ),
            _pending_text_port=None,
            _pending_features=None,
            async_create_entry=Mock(side_effect=lambda *, title, data: data),
        )
        flow.async_step_text_pair = lambda user_input=None: (
            SamsungIPControlOptionsFlow.async_step_text_pair(flow, user_input)
        )
        flow.async_show_form = Mock(return_value="pairing form")
        shown = await SamsungIPControlOptionsFlow.async_step_init(
            flow,
            {
                CONF_TEXT_INPUT_ENABLED: True,
                CONF_TEXT_INPUT_PORT: 8002,
                CONF_POWER_ON_RESUME: False,
                CONF_SCREEN_DETECTION: True,
            },
        )
        self.assertEqual(shown, "pairing form")
        flow.async_create_entry.assert_not_called()

        text_client = types.SimpleNamespace(
            async_trust_current_certificate=AsyncMock(return_value="C" * 64),
            async_pair=AsyncMock(return_value="separate-text-token"),
        )
        with patch(
            "custom_components.samsung_ip_control.config_flow.SamsungTextInputClient",
            return_value=text_client,
        ):
            result = await SamsungIPControlOptionsFlow.async_step_text_pair(flow, {})
        self.assertFalse(result[CONF_POWER_ON_RESUME])
        self.assertTrue(result[CONF_SCREEN_DETECTION])
        self.assertEqual(result[CONF_TEXT_INPUT_TOKEN], "separate-text-token")

    NEBULA_ID = "3202303030290"

    def _custom_app_client(self, answers: dict[str, object]):
        session = FakeAppSession(answers)
        client = SamsungAppStateClient(
            types.SimpleNamespace(),
            "192.0.2.1",
            custom_apps={self.NEBULA_ID: "Nebula"},
        )
        patcher = patch.object(
            app_client_module, "async_get_clientsession", return_value=session
        )
        return client, session, patcher

    async def test_a_configured_application_is_detected_with_the_built_in_ones(
        self,
    ) -> None:
        client, session, patcher = self._custom_app_client(
            {self.NEBULA_ID: {"visible": True}}
        )
        with patcher:
            self.assertEqual(await client.async_get_visible_app(), self.NEBULA_ID)
        self.assertEqual(len(client.app_names), len(APP_STATE_IDS) + 1)

        states = {"inputSource": "HDMI1", "pictureMode": "Movie"}
        stub = self._detecting_stub(states, self.NEBULA_ID)
        data = await SamsungIPControlCoordinator._async_update_data(stub)
        self.assertEqual(data["surface"], "Nebula")
        self.assertEqual(data["app_name"], "Nebula")

    async def test_a_configured_name_replaces_the_built_in_one(self) -> None:
        client = SamsungAppStateClient(
            types.SimpleNamespace(),
            "192.0.2.1",
            custom_apps={self.NETFLIX_ID: "Movies"},
        )
        self.assertEqual(client.app_names[self.NETFLIX_ID], "Movies")
        self.assertEqual(len(client.app_names), len(APP_STATE_IDS))

    async def test_a_configured_application_is_launched_without_a_token(self) -> None:
        client, session, patcher = self._custom_app_client({self.NEBULA_ID: b"HTTP/"})
        with patcher:
            await client.async_launch(self.NEBULA_ID)
        (request,) = session.requests
        self.assertEqual(request["method"], "POST")
        self.assertEqual(
            str(request["url"]),
            f"http://192.0.2.1:8001/api/v2/applications/{self.NEBULA_ID}",
        )
        self.assertFalse(request["allow_redirects"])
        self.assertNotIn("headers", request)

    async def test_only_configured_applications_can_be_launched(self) -> None:
        client, session, patcher = self._custom_app_client({})
        with patcher, self.assertRaises(ValueError):
            await client.async_launch(self.NETFLIX_ID)
        self.assertEqual(session.requests, [])

    async def test_a_failed_application_launch_is_reported(self) -> None:
        for answer, error in (
            (404, SamsungAppNotInstalledError),
            (401, SamsungAppLaunchError),
            (500, SamsungAppLaunchError),
            (TimeoutError(), SamsungAppLaunchError),
        ):
            with self.subTest(answer=str(answer)):
                client, _, patcher = self._custom_app_client({self.NEBULA_ID: answer})
                with patcher, self.assertRaises(error):
                    await client.async_launch(self.NEBULA_ID)

    async def test_play_media_launches_a_configured_application(self) -> None:
        for media_id in ("Nebula", "nebula", self.NEBULA_ID):
            with self.subTest(media_id=media_id):
                app_client, session, patcher = self._custom_app_client(
                    {self.NEBULA_ID: {"ok": True}}
                )
                client = types.SimpleNamespace(
                    async_ensure_powered_on=AsyncMock(), async_launch_app=AsyncMock()
                )
                coordinator = types.SimpleNamespace(async_apply_local_state=Mock())
                player = types.SimpleNamespace(
                    _client=client, _app_client=app_client, coordinator=coordinator
                )
                player._async_launch_custom_app = lambda app_id, player=player: (
                    SamsungIPControlMediaPlayer._async_launch_custom_app(player, app_id)
                )
                with patcher:
                    await SamsungIPControlMediaPlayer.async_play_media(
                        player, MediaType.APP, media_id
                    )
                client.async_ensure_powered_on.assert_awaited_once()
                client.async_launch_app.assert_not_awaited()
                self.assertEqual(session.requested_ids(), [self.NEBULA_ID])
                coordinator.async_apply_local_state.assert_called_once_with(
                    surface="Nebula", app_id=None, app_name=None
                )

    async def test_play_media_translates_launch_failures(self) -> None:
        for answer, error in ((404, ServiceValidationError), (500, HomeAssistantError)):
            with self.subTest(answer=answer):
                app_client, _, patcher = self._custom_app_client(
                    {self.NEBULA_ID: answer}
                )
                coordinator = types.SimpleNamespace(async_apply_local_state=Mock())
                player = types.SimpleNamespace(
                    _client=types.SimpleNamespace(async_ensure_powered_on=AsyncMock()),
                    _app_client=app_client,
                    coordinator=coordinator,
                )
                with patcher, self.assertRaises(error) as raised:
                    await SamsungIPControlMediaPlayer._async_launch_custom_app(
                        player, self.NEBULA_ID
                    )
                self.assertEqual(
                    raised.exception.translation_placeholders, {"app": "Nebula"}
                )
                coordinator.async_apply_local_state.assert_not_called()

    def _options_flow(self, options: dict[str, object]) -> SamsungIPControlOptionsFlow:
        flow = object.__new__(SamsungIPControlOptionsFlow)
        patcher = patch.object(
            SamsungIPControlOptionsFlow,
            "config_entry",
            types.SimpleNamespace(options=options),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        flow.async_create_entry = Mock(side_effect=lambda *, title, data: data)
        flow.async_show_form = Mock(side_effect=lambda **kwargs: kwargs)
        return flow

    async def test_options_store_clear_and_keep_applications(self) -> None:
        form = {CONF_TEXT_INPUT_ENABLED: False, CONF_TEXT_INPUT_PORT: 8002}
        stored = [{CONF_NAME: "Nebula", CONF_APP_ID: self.NEBULA_ID}]
        entered = [{CONF_NAME: " Nebula ", CONF_APP_ID: f" {self.NEBULA_ID} "}]
        longest = [{CONF_NAME: "Netflix", CONF_APP_ID: "1" * 100}]
        for current, submitted, expected in (
            ({}, {CONF_APPS: entered}, stored),
            ({}, {CONF_APPS: longest}, longest),
            (
                {},
                {CONF_APPS: [{CONF_NAME: "ARD", CONF_APP_ID: "SrAoJxGQUf.ARD"}]},
                [{CONF_NAME: "ARD", CONF_APP_ID: "SrAoJxGQUf.ARD"}],
            ),
            ({CONF_APPS: stored}, {CONF_APPS: []}, []),
            ({CONF_APPS: stored}, {}, stored),
        ):
            with self.subTest(expected=expected, submitted=submitted):
                flow = self._options_flow(current)
                result = await flow.async_step_init({**form, **submitted})
                self.assertEqual(result[CONF_APPS], expected)

    async def test_options_reject_unusable_applications(self) -> None:
        form = {CONF_TEXT_INPUT_ENABLED: False, CONF_TEXT_INPUT_PORT: 8002}
        nebula = {CONF_NAME: "Nebula", CONF_APP_ID: self.NEBULA_ID}
        by_id = {CONF_NAME: "Other", CONF_APP_ID: "NeBuLa"}
        for apps in (
            [{CONF_NAME: "", CONF_APP_ID: "123"}],
            [{CONF_NAME: "Nebula", CONF_APP_ID: ""}],
            [{CONF_NAME: "Nebula", CONF_APP_ID: "../../ms/art"}],
            [{CONF_NAME: "Nebula", CONF_APP_ID: ".."}],
            [{CONF_NAME: "Nebula", CONF_APP_ID: "123?x=1"}],
            [{CONF_NAME: "Nebula", CONF_APP_ID: "1" * 101}],
            [{CONF_NAME: " Home ", CONF_APP_ID: "123"}],
            [{CONF_NAME: "hOmE", CONF_APP_ID: "123"}],
            [nebula, {CONF_NAME: self.NEBULA_ID, CONF_APP_ID: "123"}],
            [nebula, by_id],
            [by_id, nebula],
            [nebula, {**nebula, CONF_NAME: "Other"}],
            [nebula, {CONF_NAME: "nebula", CONF_APP_ID: "123"}],
            [{CONF_NAME: f"App {i}", CONF_APP_ID: str(i)} for i in range(21)],
        ):
            with self.subTest(apps=apps[:2]):
                flow = self._options_flow({})
                result = await flow.async_step_init({**form, CONF_APPS: apps})
                self.assertEqual(result["errors"], {CONF_APPS: "invalid_apps"})
                flow.async_create_entry.assert_not_called()

    async def test_read_state_returns_raw_answers_and_rejection_codes(self) -> None:
        client = types.SimpleNamespace(
            async_read=AsyncMock(return_value={"volume": 15})
        )
        remote = types.SimpleNamespace(_client=client)
        self.assertEqual(
            await SamsungIPControlRemote.async_read_state(
                remote, "directVolumeControl"
            ),
            {"method": "directVolumeControl", "result": {"volume": 15}},
        )
        client.async_read.assert_awaited_once_with("directVolumeControl")

        client.async_read = AsyncMock(
            side_effect=SamsungIPControlProtocolError("rejected", code=-32002)
        )
        self.assertEqual(
            await SamsungIPControlRemote.async_read_state(
                remote, "directChannelControl"
            ),
            {"method": "directChannelControl", "error_code": -32002},
        )

        for failure in (
            SamsungIPControlTransportError("Could not reach the TV"),
            SamsungIPControlAuthError("rejected"),
            SamsungIPControlProtocolError("The TV returned a non-JSON response"),
        ):
            client.async_read = AsyncMock(side_effect=failure)
            with self.assertRaises(HomeAssistantError):
                await SamsungIPControlRemote.async_read_state(remote, "getTVStates")

    async def test_setup_without_certificate_pin_starts_reauthentication(self) -> None:
        entry = types.SimpleNamespace(data={})
        with self.assertRaises(ConfigEntryAuthFailed):
            await async_setup_entry(types.SimpleNamespace(), entry)

    async def test_bare_stale_token_error_starts_reauthentication(self) -> None:
        hass = types.SimpleNamespace(
            async_add_executor_job=AsyncMock(
                side_effect=lambda target, *args: target(*args)
            )
        )
        client = SamsungIPControlClient(
            hass,
            "192.0.2.1",
            token="stale-token",
            certificate_fingerprint="A" * 64,
        )
        client._sync_post = Mock(
            return_value=json.dumps({"code": -32700, "message": "Parse error"})
        )
        stub = types.SimpleNamespace(
            client=client, device_information={}, _wake_deadline=None
        )

        with self.assertRaises(ConfigEntryAuthFailed):
            await SamsungIPControlCoordinator._async_update_data(stub)

    async def test_diagnostics_redact_private_connection_data(self) -> None:
        private_values = {
            "name": "Private TV Name",
            CONF_HOST: "192.0.2.1",
            CONF_MAC: "00:00:5E:00:53:01",
            CONF_TOKEN: "token-value",
            CONF_CERTIFICATE_FINGERPRINT: "A" * 64,
            CONF_ENTITY_IDENTITY: "private-entity-identity",
            CONF_SERIAL_HASH: "private-serial-hash",
        }
        coordinator = types.SimpleNamespace(
            data={"power": True, "speaker": "Private Bluetooth Speaker"},
            device_information={
                "model": "model",
                "firmware": "firmware",
                "serial": "private-serial",
            },
        )
        entry = types.SimpleNamespace(
            data=private_values,
            options={
                CONF_TEXT_INPUT_TOKEN: "separate-private-text-token",
                CONF_TEXT_INPUT_CERTIFICATE_FINGERPRINT: "B" * 64,
            },
            runtime_data=types.SimpleNamespace(coordinator=coordinator),
        )

        diagnostics = await async_get_config_entry_diagnostics(
            types.SimpleNamespace(), entry
        )
        serialized = json.dumps(diagnostics)
        for private_value in (
            *private_values.values(),
            "separate-private-text-token",
            "B" * 64,
            "private-serial",
            "Private Bluetooth Speaker",
        ):
            self.assertNotIn(private_value, serialized)
        self.assertIn("model", serialized)
        self.assertIn("firmware", serialized)

    async def test_verified_legacy_unique_id_migrates_to_serial(self) -> None:
        entry = types.SimpleNamespace(
            entry_id="entry-one",
            unique_id="192.0.2.1",
            data={CONF_HOST: "192.0.2.1", CONF_MAC: ""},
        )
        config_entries = FakeConfigEntries([entry])
        flow = types.SimpleNamespace(
            hass=types.SimpleNamespace(config_entries=config_entries)
        )

        identity_updates = SamsungIPControlConfigFlow._verified_identity_updates(
            flow, entry, "verified-serial"
        )
        self.assertEqual(
            identity_updates,
            {
                CONF_ENTITY_IDENTITY: "192.0.2.1",
                CONF_SERIAL_HASH: _serial_hash("verified-serial"),
            },
        )
        self.assertEqual(entry.unique_id, "192.0.2.1")

    async def test_unrelated_unique_id_is_rejected(self) -> None:
        entry = types.SimpleNamespace(
            entry_id="entry-one",
            unique_id="different-device",
            data={CONF_HOST: "192.0.2.1", CONF_MAC: ""},
        )
        config_entries = FakeConfigEntries([entry])
        flow = types.SimpleNamespace(
            hass=types.SimpleNamespace(config_entries=config_entries)
        )

        identity_updates = SamsungIPControlConfigFlow._verified_identity_updates(
            flow, entry, "verified-serial"
        )
        self.assertIsNone(identity_updates)

    async def test_serial_hash_mismatch_is_rejected(self) -> None:
        entry = types.SimpleNamespace(
            entry_id="entry-one",
            unique_id="verified-serial",
            data={
                CONF_HOST: "192.0.2.1",
                CONF_MAC: "",
                CONF_SERIAL_HASH: _serial_hash("different-serial"),
            },
        )
        config_entries = FakeConfigEntries([entry])
        flow = types.SimpleNamespace(
            hass=types.SimpleNamespace(config_entries=config_entries)
        )

        identity_updates = SamsungIPControlConfigFlow._verified_identity_updates(
            flow, entry, "verified-serial"
        )
        self.assertIsNone(identity_updates)

    async def test_serial_already_owned_by_another_entry_is_rejected(self) -> None:
        entry = types.SimpleNamespace(
            entry_id="entry-one",
            unique_id="192.0.2.1",
            data={CONF_HOST: "192.0.2.1", CONF_MAC: ""},
        )
        other_entry = types.SimpleNamespace(
            entry_id="entry-two",
            unique_id="verified-serial",
            data={CONF_HOST: "192.0.2.2", CONF_MAC: ""},
        )
        config_entries = FakeConfigEntries([entry, other_entry])
        flow = types.SimpleNamespace(
            hass=types.SimpleNamespace(config_entries=config_entries)
        )

        identity_updates = SamsungIPControlConfigFlow._verified_identity_updates(
            flow, entry, "verified-serial"
        )
        self.assertIsNone(identity_updates)


if __name__ == "__main__":
    unittest.main()
