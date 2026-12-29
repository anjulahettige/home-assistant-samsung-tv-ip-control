# Architecture

## Integration path

```text
Home Assistant service call
  -> media_player or remote entity
  -> SamsungIPControlClient
  -> serialized executor job
  -> TLS certificate fingerprint validation
  -> authenticated HTTPS JSON-RPC request
  -> Samsung TV port 1516
```

The client serializes requests with an asynchronous lock. Each action-capable Home Assistant platform limits parallel service calls to one. Home Assistant's event loop stays free while synchronous `http.client` operations run through the executor.

Optional text input follows a separate local path:

```text
samsung_ip_control.send_text
  -> SamsungTextInputClient
  -> independently pinned TLS certificate and token
  -> secure Samsung WebSocket IME on TV port 8002
  -> active on-screen text field
```

The first-party card uses a non-persistent frontend path:

```text
authenticated Home Assistant frontend over HTTPS
  -> POST /api/samsung_ip_control/sensitive_text
  -> entity control-permission check
  -> SamsungTextInputClient
  -> independently pinned WSS connection to TV port 8002
  -> active on-screen text field
```

The text client uses Home Assistant's `aiohttp` runtime, a 40-second physical-pairing timeout, a 10-second command timeout, a 64 KiB message limit, a 20-message handshake bound, a 200-printable-character input limit, and a 30-second idle close. Consecutive updates reuse one serialized WebSocket session. A tracked receiver consumes `imeStart`, `imeUpdate`, and `imeEnd`; it records only lifecycle booleans and discards IME text payloads. It sends no Consumer IP token over the WebSocket path.

## Trust establishment

1. The config flow connects without sending a token.
2. It computes the SHA-256 fingerprint of the TV certificate.
3. It requests a persistent access token after the fingerprint is retained.
4. Every authenticated request connects, validates the peer certificate, and sends the JSON-RPC payload only after the fingerprint matches.
5. A changed certificate raises `SamsungIPControlCertificateError` before credentials leave Home Assistant.

The TV uses a self-signed certificate, so public certificate-authority validation is unavailable. Pinning makes the initial local pairing decision persistent.

Initial pairing is trust on first use. The user completes it on a trusted LAN while confirming the expected prompt on the physical TV. A later certificate mismatch blocks before token transmission.

Enabling text input creates a second trust decision. The options flow pins the secure WebSocket certificate before requesting its separate local remote token. Every later text connection supplies that token only while enforcing the pinned WebSocket fingerprint. Disabling text input removes both optional credential values from config-entry options and leaves the Consumer IP pairing unchanged.

## Device identity

After pairing, the integration uses the TV serial as the Home Assistant config-entry unique ID. Entity and device-registry identifiers use a SHA-256 digest of the serial. Diagnostics redact both values.

Only a `-32601` response to `getDeviceInformation` enables certificate-based setup. The config entry, device, and entities use a `cert-` prefix followed by the SHA-256 digest of the full uppercase certificate fingerprint. This ID stays out of the serial field and diagnostics. The coordinator caches empty metadata until reload. Setup rejects a certificate already in use when either entry depends on the certificate for identity.

Reconfiguration checks the pinned certificate, token, and original identity before accepting a new address, port, or Wake-on-LAN MAC. When the TV rejects the token, reconfiguration pairs again under the same checks unless a reauthentication flow is already open. Serial-based entries always require their original serial. A certificate-based entry can adopt a newly available serial after a duplicate check, preserving its entity and device identifiers just like a verified legacy migration.

## Protocol limits

Every response must use JSON-RPC `2.0` and match the request ID. Response bodies are limited to 64 KiB. Exceptions omit device-provided message text so a compromised endpoint cannot inject arbitrary content into normal integration errors.

## Entities

### Media player

The media player exposes power, volume steps, absolute volume, explicit mute, tuner and HDMI source selection, play, pause, stop, tuning by channel number, allowlisted app launching, and polled TV state. App launch uses the native `play_media` action with media type `app`; a built-in application goes through `directAccessControl` and one added under **Configure** through the port `8001` application service, and tuning uses media type `channel`.

With text input paired, `play_media` accepts `send_text` for a complete field value and `send_key` with `KEY_ENTER` to finish input without replacing the text. Both use the remote's paired text client on port `8002`. Home Assistant may retain the text in service events and traces.

Tuning reads the tuner's current channel first, because `directChannelControl` rejects a channel number sent without its analog or digital and air or cable selection. The request reuses both values and the number type the TV reported. When no channel is readable, the client selects the tuner once and reads again before failing.

### Remote

The remote exposes a fixed 53-command allowlist derived from Samsung's published Consumer IP command sheets. It covers all published remote-key values, the older Ambient key, channel buttons, fixed direct-access apps, and the established discrete controls. Unknown commands, arbitrary app names, and unsupported media types are rejected before any request reaches the TV.

When independently paired, the remote also accepts the integration-specific `samsung_ip_control.send_text` entity action. Text is outside the 53-command Consumer IP allowlist because Samsung publishes no text method for port `1516`. The action uses port `8002` and sets one complete field snapshot of up to 200 printable characters. An empty snapshot clears the active field. The action can optionally end the sequence. Keep secrets out of this action because Home Assistant service data and automation traces can retain full and partial values.

The remote also accepts the `samsung_ip_control.read_state` entity action. It sends one of eight published read-only methods without parameters and returns the raw result, or the TV's rejection code. The method list is fixed in the integration and the action has no parameter field, so it cannot write.

The first-party card calls `POST /api/samsung_ip_control/sensitive_text` through Home Assistant's authenticated frontend API. The handler rejects missing or oversized bodies before JSON parsing, checks entity-control permission, resolves only a `samsung_ip_control` entity and config entry, validates at most 200 printable characters, sends through the existing pinned text client, and returns only a success flag or generic error. It marks every response `Cache-Control: no-store`. It does not call `hass.services`, fire `EVENT_CALL_SERVICE`, create an automation or script trace, update entity state, echo the entered text, or log text. HTTPS is required between browser and Home Assistant for secrets; the current value still exists transiently in trusted runtime memory and on the TV.

The Harmony automation retains a narrower 15-command boundary. Expanding the Home Assistant entity does not implicitly expose new controls through Emulated Roku.

Diagnostics redact both tokens, both certificate fingerprints, the serial, TV address, MAC, user-chosen name, and derived identity fields.

## First-party remote card

The integration declares Home Assistant's built-in `http` component as a manifest dependency and serves one static JavaScript module from `/samsung_ip_control_static/samsung-ip-remote-card.js`. The file is public like other Home Assistant frontend resources and contains only fixed UI code. It contains no configuration, token, address, device identity, or entered text.

Users register the module once through Home Assistant's dashboard Resources UI. The card accepts only a media-player entity ID, a remote entity ID, and an optional display name. Its buttons are compiled from a focused 39-command subset of the fixed 53-command backend allowlist and cannot submit arbitrary command names. Advanced users can call the omitted allowlisted commands through standard Home Assistant actions. The card calls those actions through the authenticated frontend session.

The text field is transient browser state. The card does not create a helper, write local or session storage, place text in an entity state, log the value, or retain a last-synchronized plaintext property. Every browser `input` event queues the complete current value through the private no-store API endpoint; Backspace, selection replacement, paste, and clearing need no separate protocol path. A serialized promise chain preserves every edit in order. The card clears its DOM value on blur and unload and has no Send, Finish input, or synchronization toggle. It displays an HTTP warning because sensitive values require HTTPS between the browser and Home Assistant.

## State reporting

The coordinator polls the TV every ten seconds. It also publishes the expected result as soon as a command succeeds so the remote responds immediately. The next poll reconciles those values with the TV.

When `power_on` changes the reported state from off to on, the TV can still report standby for a few seconds. If a poll starts during the first five seconds and reads standby, it waits until the end of that window and reads power once more before publishing the result. The wait leaves the TV connection free for commands. A second standby reading restores `off`. A positive reading ends the check immediately. Repeated turn-on calls do not extend the window, and `power_off` cancels it. Both the discrete and power-key wake paths use this check.

Commands deliberately do not request a refresh afterwards. Every TV request is serialized behind one lock, and a poll is two round trips, or three while the tuner is the input, so forcing a refresh after each command made the next button press wait for both. Publishing the known result locally costs no I/O and needs no poll, and the scheduled interval reconciles.

Publishing also bypasses `async_set_updated_data`, which resets the refresh timer. Going through it meant a press every few seconds postponed the reconciling poll indefinitely, so optimistic values could drift with nothing ever correcting them. The coordinator sets its data and notifies listeners directly, leaving the schedule alone. Availability stays with the poll, because a command cannot vouch for a reading it never took.

Commands publish these values ahead of the poll:

| Command | Published immediately |
| --- | --- |
| `power_on` | Power on, and surface `Home` unless the power-key wake is enabled |
| `power_off` | Power off, surface, channel, and detected application cleared |
| `tv` | The tuner input, surface and detected application cleared |
| `hdmi_1` to `hdmi_4` | The selected input, surface, channel, and detected application cleared |
| `home` | Surface `Home`, detected application cleared |
| `app_*` | The application's surface name, input unchanged, detected application cleared until the next poll |
| `back`, `exit` | Surface cleared |
| `mute` | The inverted mute state |
| `volume_up`, `volume_down` | One step of Samsung's 0-100 scale |
| `media_player.volume_set` | The requested level, and mute cleared when it was set |
| `media_player.play_media` with a channel | The channel number, the tuner input, surface cleared |

### Channel polling

The poll reads `directChannelControl` after `getTVStates` only while the TV reports `TV` as its input, so an HDMI input costs no extra request. Selecting an HDMI input or powering off clears the published channel at once. The reading is supplementary: a TV that answers `-32002` reports an empty channel and keeps its other state, and a TV that answers `-32601` for a missing method is not asked again until the integration reloads.

### Surface tracking

Samsung's `getTVStates` reports only the underlying HDMI input. It keeps reporting that input while Samsung Home or an application owns the screen, so the polled value alone cannot answer what is actually displayed. The discrete power-on write also opens Home on the tested set.

The integration therefore tracks the surface it last commanded and exposes it as the `surface` attribute on the remote entity, alongside the unchanged `source` attribute on the media player. The two answer different questions: `source` is Samsung's authoritative input, `surface` is what the integration knows is on screen.

A tracked surface is recorded together with the input that was current when it was set, and is cleared when:

- The TV reports power off.
- The polled input moves, which means something outside the integration changed it.
- `back`, `exit`, an HDMI selection, or power off is commanded.

When no surface is tracked, consumers fall back to the polled input. `surface` is a convenience for display, never a control input; HDMI selection and automations continue to use `source`.

### Screen detection

Screen detection is an option, off by default. When it is enabled, each poll of a powered-on TV adds two readings that replace the commanded surface with what the TV reports:

- **Applications.** `SamsungAppStateClient` asks the TV's application status service on port `8001` whether each of six built-in applications, and each one added under **Configure**, is visible. The application seen last is asked first, so a poll costs one short request while a recognized application is visible and one request per installed application otherwise. An application the TV answers `404` for is asked again after ten minutes. These requests are plain HTTP and do not take the JSON-RPC lock.
- **Samsung Home.** `getTVStates` reports picture mode `Gen_327705` while Home is displayed, whatever mode the viewer chose for inputs and applications. The value is already part of the poll.

A visible application wins over the Home picture mode. The detected value becomes the surface and fills `app_id` and `app_name` on the media player.

A commanded surface is still published at once, and detection is careful about when to withdraw it. A launched application is kept until the TV has reported it visible once, because it takes a moment to appear; after that, a poll that finds it gone clears it. For 15 seconds after a launch, a Home reading is ignored, because Home stays on screen while the application opens. A commanded `Home` is cleared by a different picture mode only on a TV that has reported the Home mode at least once, so a model without that value keeps the earlier behavior.

A refused or failed application read leaves a tracked application alone while Home is still read from the picture mode, and the rest of the poll is unaffected. The first refusal is logged as a warning and the recovery as an informational message, so a TV that denies the request is visible in the log without a line every ten seconds.

Port `1516` also answers a `directAccessControl` read with an application name. A reported set returned a stale name from the tuner, so the integration leaves that read to the `read_state` action.

## Power on

A set in standby commonly answers `powerControl` `powerOn` with error `-32002`, or drops the connection, while still acting on the request. Treating either as a failure reported an error for a command that had worked.

`power_on` therefore does two things and then returns:

1. Send `powerControl` `powerOn`.
2. On a transport error or `-32002`, send Wake-on-LAN when a MAC is configured.

Any other error code still fails immediately, so a genuine rejection is not hidden. The call does not wait for the panel to come up; `power_on` publishes power and the `Home` surface locally, and the next poll confirms.

### Power-key wake

Some sets open Home after `powerOn` and resume their last input or application after the remote's power key. With the power-key wake option enabled, `power_on` reads the power state first and presses that key over `remoteKeyControl` when the TV reports standby.

The key is a toggle, so three rules keep it from turning a TV off:

1. It is sent only after the TV reports standby twice, one second apart. A TV that reports on receives nothing, and so does a set that its own remote or an HDMI device began waking in that second.
2. A waking set can keep reporting standby for several seconds, so a second turn-on call within eight seconds is treated as already handled. Calls are serialized, and `power_off` ends that window.
3. When the read or the key fails for any reason other than a rejected token, the discrete write above runs instead.

The option adds about one second to a wake. A set that leaves the network in standby times out on the power read before the discrete write and Wake-on-LAN run, which roughly doubles the wait before Wake-on-LAN is sent. The write is still attempted in that case because some sets act on it while failing to answer.

`power_on` then publishes power without assuming the `Home` surface. The wake that precedes an input, application, or channel command stays on the discrete write, because the command that follows decides what is shown.

The IP write is always attempted first. Wake-on-LAN does not wake the tested set on its own, so a configured MAC remains a fallback after `powerControl`.

On the tested set, `powerControl` `powerOn` wakes the TV from standby in roughly half a second and the fallback never has to fire. Wake-on-LAN has therefore never been observed to wake it, and the MAC is optional: leave it unset and power-on still works over IP. Configure it only if a TV is confirmed to need it.

Home Assistant's built-in `samsungtv` integration deprecated its own implicit Wake-on-LAN because a silent magic packet is difficult to reason about and directs users to an explicit `wake_on_lan.send_magic_packet` automation. This integration retains its optional fallback as a recovery path for models outside the current test set. Power-on always attempts the Samsung IP write first, and users can leave the MAC address unset when the fallback is unnecessary.

`power_off` sends the discrete state and propagates any rejection. A set that is already off is reachable and answers normally, so there is nothing to absorb.

## HDMI reliability

Exact HDMI selection performs:

1. Read hardware power state.
2. Power on or send Wake-on-LAN when required.
3. Wait four seconds after waking.
4. Send the exact HDMI input.
5. Wait one second.
6. Repeat the same exact input.

This sequence handles the tested TV opening Samsung Home during startup.

## Harmony path

```text
Physical Harmony button
  -> Harmony Hub
  -> Emulated Roku HTTP request
  -> Home Assistant roku_command event
  -> source, type, and key allowlist
  -> remote.send_command
  -> Samsung IP Control
```

Power uses Harmony `current_activity` transitions because the tested Roku power aliases were ambiguous. Input selection remains part of each Harmony activity.
