# Changelog

All notable changes to Samsung TV IP Control are documented here.

## [1.5.0] - 2027-01-01

### Integration

- Added `DisplayPort` as a media player source for the Samsung Odyssey G9 model
  `23_OSCS_GMT9_T09` ([#67](https://github.com/anjulahettige/home-assistant-samsung-tv-ip-control/pull/67)).
  The integration checks that the monitor is on and the input is active before
  reporting a successful switch.

## [1.4.0] - 2026-12-29

### Integration

- `media_player.play_media` accepts media type `send_text`, which sets the complete value of the active text field like the `samsung_ip_control.send_text` action. Third-party remote cards whose Samsung keyboard uses this media type can target the media player directly. Their Enter key, sent as media type `send_key` with `KEY_ENTER`, finishes the input.
- Added **Additional applications** under **Configure**. Each entry is a name and a Tizen application ID. `media_player.play_media` with media type `app` launches a listed application by its name or ID through the TV's local application service on port `8001`, and screen detection recognizes it alongside the six built-in applications. The list is empty by default, and an application that is not listed is still rejected.

## [1.3.2] - 2026-12-27

### Integration

- Fixed pairing and state updates on TVs that report `getDeviceInformation` as unsupported, including the [UN40F6000FFXZA report](https://github.com/anjulahettige/home-assistant-samsung-tv-ip-control/issues/57). On these TVs, the integration identifies the TV by its pinned certificate and leaves the model, firmware, and serial blank.
- Supplied a 256×256 integration icon and kept the original 512×512 image for high-resolution displays.

## [1.3.1] - 2026-12-13

### Integration

- Fixed a brief switch back to `off` while the TV wakes. If an early poll still sees standby, the remote and media player keep showing `on` until a second power reading five seconds after the wake command ([#43](https://github.com/anjulahettige/home-assistant-samsung-tv-ip-control/issues/43#issuecomment-7669863530)).

## [1.3.0] - 2026-12-11

### Integration

- Added an optional power-key wake. With **Turn on with the power key** enabled under **Configure**, `power_on` presses the remote's power key when the TV reports standby, so a set that resumes its last input or application after that key does so from Home Assistant ([#43](https://github.com/anjulahettige/home-assistant-samsung-tv-ip-control/issues/43)). The key is a toggle, so it is sent only after two standby readings one second apart and never twice within eight seconds. The discrete `powerOn` write stays the fallback when the reading or the key fails, and stays the wake used before an input, application, or channel command.
- Added optional screen detection. With **Detect the screen shown on the TV** enabled, each poll reads Samsung Home from the TV's picture mode and the visible application from the TV's local application status service on port `8001`, so the `surface` attribute follows changes made with the TV's own remote. Netflix, YouTube, Prime Video, Apple TV, Disney+, and Spotify are recognized.
- Added the standard `app_id` and `app_name` attributes to the media player. They are filled while screen detection is enabled and a recognized application is visible.
- Both options are off by default, so an update changes nothing until one is enabled.
- Declared the Home Assistant Marketplace category and connectivity in the manifest.

### Documentation

- Added installation steps for the Home Assistant Marketplace in Home Assistant `2026.11` and newer. The HACS steps remain for older releases.
- Recorded that the power key wakes the tested TV from standby, which earlier releases listed as unconfirmed.

## [1.2.0] - 2026-12-11

### Integration

- Added the TV tuner as a source. `TV` is in the media player's source list and `tv` is a remote command, so live TV is reachable again after an application or Samsung Home takes the screen ([#43](https://github.com/anjulahettige/home-assistant-samsung-tv-ip-control/issues/43)).
- Added absolute volume. The media player supports `media_player.volume_set` through Samsung's `directVolumeControl`.
- Added tuning by channel number through `media_player.play_media` with media type `channel`. The TV rejects a channel number sent alone, so the integration reads the tuner's current analog or digital and air or cable selection and sends it with the new number.
- Added `channel` and `channel_type` attributes to the media player, read with each poll while the TV reports the tuner as its input.
- Added the `samsung_ip_control.read_state` action. It sends one of eight published read-only methods without parameters and returns the TV's raw answer, which helps when reporting how another model behaves.
- The remote now exposes 53 commands.

### Maintenance

- Updated the Home Assistant test pin to `2026.12.0` and Ruff to `0.17.6`.
- Updated the CodeQL actions to `4.39.3`, `actions/setup-python` to `7.1.0`, and the pinned Hassfest action.
- Python CI jobs now run on Ubuntu 24.04, which still provides Python `3.14.2`.

## [1.1.1] - 2026-10-21

### Integration

- Fixed token and pairing rejections that some TVs send as a bare `code` and `message` without the JSON-RPC envelope. They were reported as an invalid JSON-RPC version and left the entry retrying setup; a rejected token now starts reauthentication ([#13](https://github.com/anjulahettige/home-assistant-samsung-tv-ip-control/issues/13)).
- Reconfiguration now pairs again when the TV rejects the saved token and no reauthentication request is open. It previously always directed the user to a reauthentication request, which Home Assistant does not create while a reconfigure flow is open.
- Extended the pairing timeout from 40 to 75 seconds so a TV that answers an unaccepted prompt after about 60 seconds reports a pairing failure rather than a connection failure.

### Maintenance

- Updated the Home Assistant test pin to `2026.10.1` and Ruff to `0.17.1`.
- Updated the CodeQL `init` and `analyze` actions together to `4.39.0`, and grouped their Dependabot updates because CodeQL fails when the two run different versions.
- Updated the pinned Hassfest action.

## [1.1.0] - 2026-08-22

### Integration

- Added local Samsung HTTPS JSON-RPC control on port `1516` with UI-based pairing, stable device identity, reconfiguration, and access-token reauthentication.
- Added media-player and remote entities with power, volume, mute, HDMI source, playback, and application controls.
- Added a fixed 52-command allowlist covering Samsung Consumer IP navigation, playback, number, color, channel, application, power, HDMI, volume, and mute controls.
- Added exact HDMI 1 through HDMI 4 selection with wake and retry behavior.
- Added immediate state publication after successful commands while retaining scheduled polling for reconciliation.
- Added application and Samsung Home surface tracking when the TV continues reporting the underlying HDMI source.
- Added optional Wake-on-LAN fallback for TVs that require it.

### Optional text input and dashboard

- Added independently paired local text input through the TV's secure WebSocket IME service, with a separate certificate pin and token.
- Added the bounded `samsung_ip_control.send_text` action for complete field snapshots and optional IME completion.
- Added an authenticated no-store endpoint for interactive card text that bypasses Home Assistant service events and traces.
- Added a responsive first-party remote card with 39 daily controls, four applications, playback, live state, Number pad, and ordered text synchronization.
- Added a native Home Assistant dashboard fallback.

### Harmony and documentation

- Added the optional Logitech Harmony and Emulated Roku bridge with an independent 15-command boundary.
- Added dashboard examples, Harmony automation examples, a button map, compatibility evidence, troubleshooting guidance, and AI-assisted setup documentation.
- Added bug, compatibility, and feature-request issue forms.

### Security and maintenance

- Added TLS 1.2 minimum enforcement and SHA-256 certificate pinning before token transmission.
- Added bounded protocol responses, exact JSON-RPC response correlation, controlled error messages, and privacy-redacted diagnostics.
- Added pinned development tooling, commit-pinned GitHub Actions, Dependabot, CodeQL, Hassfest, and HACS validation workflows.
- Adopted the MIT License.

### Known compatibility limits

- Consumer IP Control on port `1516` has confirmed hardware coverage for one Samsung model and firmware combination.
- Application, playback, channel, feature-key, and text-input behavior varies by model, firmware, region, installed application, and active TV screen.
- Toggle wake from standby and Wake-on-LAN-only wake remain unconfirmed on the tested TV. Automations should use the discrete power commands.
