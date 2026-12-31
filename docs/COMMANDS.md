# Commands, playback, applications, and text input

The Home Assistant `remote` entity exposes 53 strictly allowlisted commands. They cover every remote-key value in Samsung's published 2023 Consumer IP Control command sheet, the legacy `ambient` key from Samsung's 2018 sheet, channel buttons, discrete power, tuner and HDMI controls, volume and mute, and the sheet's fixed direct-access applications.

Samsung documents these options in its [2023 IP Command List](https://image-us.samsung.com/SamsungUS/samsungbusiness/resources/pdfs/ip-command-list/IP-Command-List_2023.pdf) and [2018 command list](https://image-us.samsung.com/SamsungUS/tv-ci-resources/2018-contact-and-other-resources/TV_IP_CommandList_v1_2_1Pager.pdf). Availability still depends on model, firmware, region, installed applications, current input, and current TV screen.

## Home Assistant interfaces

Use `remote.send_command` for any command in this document:

```yaml
action: remote.send_command
target:
  entity_id: remote.samsung_tv_remote
data:
  command: play
```

The media player also implements Home Assistant's native play, pause, stop, absolute volume, channel, and app media actions. Launch an allowlisted application with:

```yaml
action: media_player.play_media
target:
  entity_id: media_player.samsung_tv
data:
  media_content_type: app
  media_content_id: netflix
```

The media player's `supported_apps` attribute lists the accepted application IDs. Unknown remote commands, application IDs, and media types are rejected before a TV request is sent.

## Navigation and system keys

| Home Assistant command | Samsung remote-key value | Intended control |
| --- | --- | --- |
| `up` | `cursorUp` | Navigate up |
| `down` | `cursorDn` | Navigate down |
| `left` | `cursorLeft` | Navigate left |
| `right` | `cursorRight` | Navigate right |
| `menu` | `menu` | Open the TV menu |
| `home` | `firstScreen` | Open Samsung Home |
| `enter` | `enter` | Select or confirm |
| `back` | `return` | Return to the previous screen |
| `exit` | `exit` | Exit the current screen |
| `power_toggle` | `power` | Toggle power state |
| `caption` | `caption` | Caption control where supported |
| `dash` | `dash` | Channel dash or separator |
| `ambient` | `ambient` | Legacy Ambient Mode key |
| `multiview` | `multiview` | Multi View key on supported TVs |

Prefer `power_on` and `power_off` in automations because they are deterministic. Reserve `power_toggle` for interactive remote layouts.

A set in standby often answers `power_on` with error `-32002` while still waking. The integration absorbs that code and sends Wake-on-LAN as a fallback when a MAC is configured, so an automation is not told a working command failed. The call returns without waiting for the panel; power and the `Home` surface are published locally and the next poll confirms. See [state reporting](ARCHITECTURE.md#state-reporting) for the values each command publishes ahead of the next poll, and for the `surface` attribute that reports Samsung Home and launched applications.

With **Turn on with the power key** enabled under **Configure**, `power_on` presses the `power` key when the TV reports standby and keeps the discrete command as its fallback. It stays deterministic: a TV that is already on receives nothing. Enable it for a set that resumes its last input or application after the remote's power key. See [power-key wake](ARCHITECTURE.md#power-key-wake).

## Playback keys

| Home Assistant command | Samsung remote-key value |
| --- | --- |
| `play` | `play` |
| `pause` | `pause` |
| `stop` | `stop` |
| `fast_forward` | `fastforward` |
| `rewind` | `rewind` |

The native `media_player.media_play`, `media_player.media_pause`, and `media_player.media_stop` actions send the same allowlisted remote keys. The TV can accept a key even when the active application has no matching playback action, so physical behavior must be tested in each application.

## Number and color keys

The commands `digit_0` through `digit_9` map to Samsung's `number0` through `number9` remote-key values. They use Consumer IP Control rather than the optional WebSocket text path. On the tested TV, Number pad digits entered correctly in YouTube even though WebSocket text did not. The commands `red`, `green`, `yellow`, and `blue` map to the corresponding color keys and remain available through `remote.send_command`.

## Channel, volume, input, and power

| Commands | Control path |
| --- | --- |
| `channel_up`, `channel_down` | `channelUpDnControl` |
| `volume_up`, `volume_down` | `volumeUpDnControl` |
| `mute` | Reads the current mute state, then writes the opposite explicit state |
| `tv` | `inputSourceControl` with the tuner value `TV` |
| `hdmi_1` through `hdmi_4` | `inputSourceControl` with a discrete HDMI value |
| `power_on`, `power_off` | `powerControl` with a discrete state |

Channel commands are relevant only while a TV tuner or compatible channel source is active. HDMI selection can fail when the model has no matching connected physical input.

## Odyssey G9 DisplayPort

The Odyssey G9 model `23_OSCS_GMT9_T09` exposes `DisplayPort` in the media
player's source menu. Automations can select the same input by name.

```yaml
action: media_player.select_source
target:
  entity_id: media_player.samsung_monitor
data:
  source: DisplayPort
```

When this action wakes the monitor, the integration waits six seconds before
requesting `DISPLAY PORT` through `inputSourceControl`. It checks the input up
to six times, one second apart. Once the monitor confirms both DisplayPort and
power on, the media player and remote show `on` immediately. If the monitor
doesn't confirm the switch, the action returns an error.

## Tuner, channel number, and absolute volume

Samsung's published command sheets list `TV` as an `inputSourceControl` value, `directVolumeControl` with a 0 to 100 level, and `directChannelControl` with an analog or digital selection, an air or cable selection, and a channel number from 0 to 999.

Select the tuner with the `tv` remote command or the media player's `TV` source. Channel keys are ignored while an application or Samsung Home owns the screen, so this is the way back to live TV:

```yaml
action: media_player.select_source
target:
  entity_id: media_player.samsung_tv
data:
  source: TV
```

Tune to a channel number with:

```yaml
action: media_player.play_media
target:
  entity_id: media_player.samsung_tv
data:
  media_content_type: channel
  media_content_id: "7"
```

The TV rejects a channel number sent without its analog or digital and air or cable selection. The integration reads both from the tuner's current channel and sends them with the new number, so the channel changes within the band the tuner is already on. When the TV reports no current channel, the integration selects the tuner once and reads again. The action fails when the tuner still reports none, which is what a tuner with no stored channels does, and the TV then stays on the tuner input. Only whole numbers from 0 to 999 are accepted. A major and minor pair such as `5-1` is rejected because the published sheet does not give its parameter.

On the reported 2024 QN85D, tuning by number took about two seconds and also worked while an application was open, which the TV then closed. Tuning from an HDMI input has no hardware confirmation yet.

The media player's `channel` attribute holds the tuner's current channel number and `channel_type` holds Samsung's analog or digital value. Both are read with each poll while the TV reports `TV` as its input and are empty on any other input. While an application covers the tuner, the TV keeps reporting the last tuner channel.

Set an exact volume with `media_player.volume_set`. Home Assistant's 0.0 to 1.0 level maps to Samsung's 0 to 100 scale. On the tested TV, setting a volume also cleared mute, a set in standby answered the request without applying it, and a level sent within a few seconds of an input change was applied late or not at all. The next poll always shows the level the TV holds.

## Direct application access

| Remote command | App media ID | Samsung application name |
| --- | --- | --- |
| `app_browser` | `browser` | `webBrowser` |
| `app_netflix` | `netflix` | `netflix` |
| `app_amazon` | `amazon` | `amazon` |
| `app_vudu` | `vudu` | `VUDU` |
| `app_vudu_alt` | `vudu_alt` | `vudu` |
| `app_pandora` | `pandora` | `pandora` |
| `app_youtube` | `youtube` | `youTube` |
| `app_hulu` | `hulu` | `hulu` |

App launch uses `directAccessControl` with Samsung's `applicationName` parameter. The two Vudu values are retained because Samsung publishes both case variants. `Prime Video`, `Amazon Prime`, and `Amazon Prime Video` are accepted aliases for the `amazon` media ID.

Samsung's 2023 sheet also names a newer First Screen App Control by application name for 2021-forward TVs, but the public sheet does not provide its JSON-RPC method or parameter contract. This integration does not send a guessed method or accept arbitrary application names over IP Control. A future implementation needs an official contract or a sanitized, repeatable hardware trace before it can safely expand beyond the published direct-access list.

## Additional applications

An application missing from the direct-access list can be added under **Configure > Additional applications** with a name of your choice and its Tizen application ID. Launch it by that name or ID:

```yaml
action: media_player.play_media
target:
  entity_id: media_player.samsung_tv
data:
  media_content_type: app
  media_content_id: Nebula
```

The integration wakes the TV when needed and sends `POST /api/v2/applications/<application ID>` to the TV's local application service on port `8001`. Only listed applications are sent. An entry with the same name as a built-in media ID, such as `netflix`, takes precedence over it. The remote entity's `app_*` commands are unchanged.

You can add up to 20 applications. Each name must be unique and contain at most 50 printable characters. `Home` is reserved for Samsung Home. A name cannot match another application's ID, even if the capitalization differs. Each ID must be unique and contain at most 100 characters.

### Find an application ID

1. Open Samsung's [TV application list](https://www.samsung.com/us/tvs/smart-tv/samsung-tv-apps/). For an application that is not listed there, try the same page for your country by replacing `/us/` in the address.
2. Open the application's page. Its address ends in `?appId=` followed by the numeric ID. For Nebula, that is `?appId=3202303030290`.
3. To check the ID against your TV, turn it on and open `http://<TV address>:8001/api/v2/applications/<application ID>` in a browser on the same network. The TV may ask whether to allow the device. It answers with the application's name when it is installed, and with code `404` otherwise.

Use the numeric ID. An application can also answer to a package-style ID such as `SrAoJxGQUf.ARD`. In [the contributor’s tests on a 2025 S95F](https://github.com/anjulahettige/home-assistant-samsung-tv-ip-control/issues/62), package-style IDs launched applications but always reported `visible: false`, so they were never detected.

## Detected applications

With **Detect the screen shown on the TV** enabled under **Configure**, the media player's `app_id` and `app_name` attributes and the remote's `surface` attribute report the application the TV shows, including one opened with the TV's own remote.

| `app_name` | `app_id` |
| --- | --- |
| Netflix | `3201907018807` |
| YouTube | `111299001912` |
| Prime Video | `3201910019365` |
| Apple TV | `3201807016597` |
| Disney+ | `3201901017640` |
| Spotify | `3201606009684` |

Applications added under **Additional applications** are detected as well, and a name given there replaces the built-in one for the same ID. Any other application leaves both attributes empty, and `surface` falls back to the input. Detection is separate from launching: Apple TV, Disney+, and Spotify are detected and have no built-in launch command, because Samsung's published direct-access list does not include them. Add them as additional applications to launch them.

## Read-only state action

`samsung_ip_control.read_state` sends one published read-only method without parameters and returns the TV's raw answer. It exists for exploring how a model behaves and for compatibility reports. It cannot change the TV, because it accepts only the methods below and never sends a parameter.

```yaml
action: samsung_ip_control.read_state
target:
  entity_id: remote.samsung_tv_remote
data:
  method: directChannelControl
response_variable: answer
```

| Method | Answer |
| --- | --- |
| `getTVStates` | Volume, mute, input, picture size, picture mode, sound mode, and speaker |
| `getVideoStates` | Contrast, brightness, sharpness, color, and tint |
| `powerControl` | Power state |
| `muteControl` | Mute state |
| `inputSourceControl` | Current input |
| `directVolumeControl` | Volume |
| `directChannelControl` | Current tuner channel |
| `directAccessControl` | Application name, which can lag behind the screen |

The response contains `method` and either `result` or `error_code`. A TV that cannot answer in its current state returns `error_code: -32002`, for example a channel read on an HDMI input. A TV without the method returns `-32601`. Review an answer before sharing it, because `getTVStates` can include the name of a connected speaker.

The integration has no action that sends an arbitrary method or parameter. A new write needs a published contract or repeatable hardware evidence, and then a place in the allowlist.

## Optional text input

Samsung's published Consumer IP command sheets contain no text-input method for port `1516`. Compatible Tizen TVs can advertise a separate local WebSocket IME service. This integration exposes that path only after it is independently enabled, certificate-pinned, and authorized through the integration's **Configure** flow. It remains local and uses no SmartThings or cloud API.

Activate a compatible, non-sensitive Samsung system field first, then run:

```yaml
action: samsung_ip_control.send_text
target:
  entity_id: remote.samsung_tv_remote
data:
  text: Samsung TV
  submit: false
```

Each action sets the complete field value with up to 200 printable characters. Send an empty `text` value to clear the active field. Consecutive calls reuse one paired WebSocket session for 30 idle seconds and consume `imeStart`, `imeUpdate`, and `imeEnd` without retaining the TV's text payload. `submit: true` sends Samsung's `SendInputEnd` message; application behavior varies, so test it separately. The action does not navigate to a field or guarantee that an application accepts IME input. On the tested TV, the sequence `h`, `ha`, `h`, and empty visibly performed typing, Backspace-equivalent replacement, and an exact clear in Samsung Settings. YouTube ignored both this action and SmartThings text, confirming that field as application-limited. Treat third-party application keyboards as unsupported until physically proven on the specific model and firmware.

The media player accepts the same complete-value text through `media_player.play_media` with media type `send_text`, for third-party remote cards whose Samsung keyboard sends it. Media type `send_key` with media ID `KEY_ENTER` sends `SendInputEnd` without changing the text, like Enter on those keyboards. No other key is accepted there.

Do not send passwords, access codes, personal data, or other secrets through `samsung_ip_control.send_text` or `media_player.play_media`. Home Assistant service-call events, automation YAML, blueprints, traces, backups, and debug material can retain action data.

The first-party card uses a separate authenticated `POST /api/samsung_ip_control/sensitive_text` endpoint for interactive entry. It bypasses Home Assistant services and traces, checks entity-control permission, bounds the request, returns no entered text, marks responses `Cache-Control: no-store`, retains no last-value cache, and clears the visible browser value on blur or unload. Sensitive entry through the card requires an HTTPS Home Assistant page and a trusted browser, device keyboard, Home Assistant host, network, reverse proxy, and TV. The plaintext necessarily exists transiently in those runtime components while being entered and transmitted.

Text entry uses Samsung's local `samsung.remote.control` WebSocket channel with repeated base64 `SendInputString` snapshots, TV IME lifecycle events, and optional `SendInputEnd`. Physical testing showed that the tested TV accepts ordered snapshots without `custom.remote.textReceived`; sending that compatibility broadcast caused later edits to stop following the browser field. The maintained [`samsungtvws` library](https://github.com/xchwarze/samsung-tv-ws-api/blob/master/samsungtvws/remote.py) notes that some TVs require the broadcast before their first text input, so this remains a model-specific compatibility boundary and must be reported if another TV needs that variant. Samsung's official [Keyboard/IME documentation](https://developer.samsung.com/smarttv/develop/guides/user-interaction/keyboardime.html) describes application-side IME behavior but does not define this remote WebSocket contract.

## Harmony and Emulated Roku boundary

The included Harmony automation deliberately keeps its original 13 Roku event keys and 15 Samsung outcomes. Playback and app commands are available through Home Assistant but are not routed from Roku by default.

An advanced user can add a Roku key only after confirming that Harmony emits a distinct `roku_command` event for that physical button. Add the event key and one command from this document to the automation's `tv_command_map`, retain the exact source-name and event-type conditions, and test the physical result. Some Harmony app buttons emit no Roku event, and source-device playback should normally remain assigned to the source device.

## Compatibility reporting

Record API acceptance separately from visible behavior. A successful JSON-RPC response proves that the TV accepted the command. It does not prove that the current application or screen acted on it. Report the model identifier, firmware, region, command, current screen or source, API result, and physical result after removing serial numbers and network identifiers.
