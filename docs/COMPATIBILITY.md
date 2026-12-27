# Compatibility and tested hardware

## Protocol requirement

The primary integration requires an HTTPS JSON-RPC service on TCP port `1516` and the methods used in `client.py`. A Samsung TV that only supports the WebSocket remote API cannot use this integration because pairing always begins through Consumer IP Control.

The integration uses the TV's `serialNumber` as the Home Assistant config-entry unique ID. If `getDeviceInformation` returns `-32601` (method not found), it uses an ID derived from the pinned TLS certificate instead. A successful response with no serial still blocks setup.

The [UN40F6000FFXZA reporter](https://github.com/anjulahettige/home-assistant-samsung-tv-ip-control/issues/57) confirmed pairing, power, and exact volume with a certificate-based workaround. The integration's fallback has been tested with simulated responses.

The tested TV serializes JSON-RPC response identifiers as strings. The client therefore sends monotonically increasing decimal-string identifiers and requires an exact response match. This preserves response correlation without accepting loose numeric/string coercion.

The integration uses these methods:

- `createAccessToken`
- `powerControl`
- `getTVStates`
- `getDeviceInformation`
- `volumeUpDnControl`
- `directVolumeControl`
- `channelUpDnControl`
- `directChannelControl`
- `muteControl`
- `inputSourceControl`
- `remoteKeyControl`
- `directAccessControl`
- `getVideoStates`, through the read-only state action only

Optional text input has a second compatibility boundary. The TV must expose the secure `samsung.remote.control` WebSocket endpoint, normally on TCP port `8002`, advertise IME synchronization, complete its own authorization prompt, and accept these message types:

- `SendInputString`
- `SendInputEnd` when `submit` is requested
- `ms.remote.imeStart`, `ms.remote.imeUpdate`, and `ms.remote.imeEnd` lifecycle events

The integration independently pins this endpoint's TLS certificate, stores its separate token in config-entry options, reuses a session for consecutive complete-value snapshots, and closes it after 30 idle seconds. An empty snapshot clears the field. The tested TV required the snapshot flow without `custom.remote.textReceived`; the maintained `samsungtvws` library notes that some other TVs require that compatibility broadcast before first input. Text support therefore has both a TV-model lifecycle boundary and an application boundary.

## Samsung model-year boundary

Samsung's official [Consumer IP Control worksheet](https://image-us.samsung.com/SamsungUS/samsungbusiness/tv-ci-resources/Samsung-IP-Control.pdf) says the protocol is generally similar across model years and identifies a one-time port-address change in 2020. Samsung therefore describes two basic compatibility groups:

- 2019 and earlier.
- 2020 and later.

The worksheet does not map either group to this project's tested port `1516`. Port reachability, pairing, device-information output, and every command must be verified for each reported model. The current evidence covers one TV only and cannot establish support for either whole group.

## Physically tested matrix

| Component | Tested value | Result |
| --- | --- | --- |
| Home Assistant | `2026.8.2` | Pass |
| Installation | Home Assistant Container with host networking | Pass |
| Consumer IP command surface | 53 allowlisted commands | API and physical results recorded separately below |
| Samsung model identifier | `25_RSM_QD` | Pass |
| Samsung firmware | `T-RSMFDEUC-0090-1296.8` | Pass |
| Samsung endpoint | Local HTTPS JSON-RPC, port `1516` | Pass |
| Optional Samsung text endpoint | Secure local WebSocket, port `8002` | Pairing, Samsung Settings text synchronization, clearing, and mobile composition passed; idle reconnect and `submit` remain unconfirmed |
| Harmony remote | Logitech Harmony Elite | Pass |
| Harmony Hub firmware | `4.15.600` | Pass |
| Harmony carrier | Home Assistant Emulated Roku discovered as `Roku 4` | Pass |

The tested Home Assistant instance ran on Unraid. The integration has no Unraid dependency.

## Acceptance summary

The 52 commands in release `1.1.0` were invoked on the tested TV on 2026-08-22. The `tv` command, absolute volume, and channel tuning were added later and are recorded under [tuner, absolute volume, and channel evidence](#tuner-absolute-volume-and-channel-evidence). Power, volume, mute, discrete HDMI selection, navigation, playback keys, digits, feature keys, channel keys, Browser, Netflix, Prime Video, and YouTube received successful API responses. The starting power, HDMI, volume, mute, and Harmony activity were restored after the run.

API acceptance and visible TV behavior are recorded separately because screen-dependent keys and applications can accept a command without performing a visible action. Play, Pause, Fast Forward, Rewind, Number pad input, Netflix launch, and YouTube launch received physical confirmation. YouTube accepted Stop while continuing playback. Vudu, Pandora, and Hulu were unavailable on the tested setup. For automations, use `power_on` and `power_off` to request a specific state. See the [power-key wake results](#power-key-wake-and-screen-detection-evidence).

Optional text input paired separately and synchronized complete values, replacement, mobile composition, and clearing in Samsung Settings. YouTube ignored both the integration and SmartThings text. Idle reconnect and `submit` behavior remain unconfirmed.

### Per-command acceptance for the tested TV

| Commands | Classification | Evidence |
| --- | --- | --- |
| `power_on`, `power_off` | Live state pass | The media player changed off and on and reconciled after wake. |
| `power_toggle` | Live state pass | Toggle off was observed after a delay. From standby the key reported power on within about one second on 2026-12-11. |
| `volume_up`, `volume_down`, `mute` | Live state pass | Volume moved 10% → 11% → 10%; mute moved false → true → false. |
| `hdmi_1` through `hdmi_4` | Live state pass | Each discrete source reconciled to the requested input. |
| `up`, `down`, `left`, `right`, `menu`, `home`, `enter`, `back`, `exit` | API pass | Every request succeeded; `home` also reported the Home surface. |
| `play`, `pause`, `fast_forward`, `rewind` | Physical pass in YouTube | The tested app visibly performed each action. |
| `stop` | API-only pass in YouTube | Accepted twice; the video continued. |
| `digit_0` through `digit_9` | API pass; Number pad physically passed | Every digit was accepted; Number pad entry has prior physical confirmation in YouTube. |
| `caption`, `dash`, `red`, `green`, `yellow`, `blue`, `ambient`, `multiview` | API pass | Every request succeeded; visible behavior depends on the active screen and model. |
| `channel_up`, `channel_down` | API pass | Both requests succeeded; no tuner channel was active for visible confirmation. |
| `app_browser`, `app_amazon` | Live state pass | Each request succeeded and reported Browser or Prime Video as the integration surface. |
| `app_netflix`, `app_youtube` | Physical pass | Each app has visible launch confirmation; both also passed the current API run. |
| `app_vudu`, `app_vudu_alt`, `app_pandora`, `app_hulu` | Unsupported on tested setup | The installed-app or regional route was unavailable, or the TV returned `-32002`. |

### Tuner, absolute volume, and channel evidence

Two sets supplied the evidence for release `1.2.0`. The tested TV is the project's `25_RSM_QD` set, which reported model identifier `25_RSM_QD_NEW_T10` and firmware `T-RSMFDEUC-0100-2104.0` on 2026-12-11. It has no stored tuner channels. The reported TV is a 2024 QN85D with model identifier `24_PTM_QTV_T09` and firmware `T-PTMDDEUC-0090-2130.0`, described in [#43](https://github.com/anjulahettige/home-assistant-samsung-tv-ip-control/issues/43).

| Control | Tested TV | Reported QN85D |
| --- | --- | --- |
| `tv` and the `TV` source | Live state pass. The request succeeded from HDMI 1 and both `inputSourceControl` and `getTVStates` then reported `TV`. | Physical pass. The set left Netflix for the tuner. |
| `media_player.volume_set` | Live state pass. The level moved 15 to 17 to 15 and cleared mute. A level of 101 returned `-32002`. A request in standby succeeded without changing the level, and a level sent within a few seconds of an input change was applied late or not at all. | Physical pass with a dashboard slider. |
| Channel number | API only. A request with all three parameters passed validation as an integer and as a string, then returned `-32002` because no channel is stored. A channel number sent alone returned `-32602`. | Physical pass for channels 1 to 4 and from Netflix, in about two seconds. |
| `channel` attribute | The read returned `-32002` in standby, on HDMI 1, and on the empty tuner. | Pass. The read keeps the last tuner channel while an application is open. |
| `read_state` methods | All eight methods answered. | `directVolumeControl`, `directChannelControl`, and `directAccessControl` answered. |

Tuning from an HDMI input and major and minor channel pairs have no hardware confirmation.

### Power-key wake and screen detection evidence

The same two sets supplied the evidence for release `1.3.0`. Results for the tested TV were recorded on 2026-12-11 from power, input, picture-mode, and application-status readings. Its screen was not observed during these runs. The [QE65QN85D report](https://github.com/anjulahettige/home-assistant-samsung-tv-ip-control/issues/43#issuecomment-7669863530) on December 13, 2026, covers unmodified `1.3.0`.

| Control | Tested TV | Reported QN85D |
| --- | --- | --- |
| Power-key wake | Live state pass. One key press from standby reported power on within about one second. Three turn-on calls in a row sent one key press, and a turn-on call while the TV was on sent nothing. | The TV reported `powerOn` after about three seconds. In one of two runs the entity briefly returned to `off` for ten seconds during startup. |
| Screen after a power-key wake | The Home picture mode was still reported 24 to 27 seconds after the wake, with HDMI 1 and with the tuner as the last input. No resume was seen on this set. | Netflix and Disney+ resumed. The media player reported `app_name` 11 to 24 seconds after the key press. The earlier tuner resume test used a local patch. |
| Application status on port `8001` | Netflix, YouTube, Prime Video, Apple TV, and Spotify answered under their names. The Disney+ ID answered `404`, so it is unconfirmed here. `visible` followed a YouTube launch within one second and a switch to Netflix within two, and no application was visible after the Home key. | The reporter's `visible` reading matched the screen in every test, Disney+ and Apple TV included. A client set to Deny in Device Connection Manager, or on another VLAN, received `401`. |
| Home picture mode | `Gen_327705` on Home and in standby. Applications, the tuner, and HDMI 1 reported the viewer's mode. | `Gen_327705` only on Home, checked in the default picture mode. |
| Surface detection | Live state pass. Polls reported `Home` after the wake, `YouTube` and `Netflix` after each launch, `Home` after the Home key, and the plain input after selecting HDMI 1. | Changes from YouTube to Netflix, live TV, and Home appeared within one poll using the Samsung remote. Disney+ reported app ID `3201901017640` and appeared on both entities. |

## Reporting another model

Open a compatibility issue with the consumer model number, model year, sales region, firmware, Home Assistant version, installation type, reachable Consumer IP control port, and per-command results. Include whether power-on still works after the TV has been off for more than one minute and whether wired or wireless Wake-on-LAN was used. When optional text input was tested, include whether secure port `8002` was reachable, whether a separate authorization prompt appeared, which non-sensitive application field was active, and whether characters and `submit` behaved as expected.

Remove serial numbers, IP addresses, MAC addresses, tokens, certificate material, household names, entered text, and personally identifying entity or device names. A compatibility report should never include a full diagnostic archive unless the reporter has reviewed every field.
