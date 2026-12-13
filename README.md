# Nice for Home Assistant

[![HACS Validation](https://github.com/Jordi-14/homeassistant_nice/actions/workflows/hacs.yml/badge.svg)](https://github.com/Jordi-14/homeassistant_nice/actions/workflows/hacs.yml)
[![Hassfest](https://github.com/Jordi-14/homeassistant_nice/actions/workflows/hassfest.yml/badge.svg)](https://github.com/Jordi-14/homeassistant_nice/actions/workflows/hassfest.yml)
[![GitHub Release](https://img.shields.io/github/v/release/Jordi-14/homeassistant_nice)](https://github.com/Jordi-14/homeassistant_nice/releases/latest)

Custom Home Assistant integration for local and optional Nice-relay control of
compatible Nice gates and garage doors.

The integration uses the shared Nice NHK/T4 protocol over either a local
TLS/TCP connection, the Nice Internet relay, or the recommended local
connection with cloud fallback. It creates a primary `cover` plus
capability-driven control and diagnostic entities. Both the tested BiDi-WiFi
LAN endpoint and the Nice relay use certificates that cannot be validated
against Home Assistant's normal trust store. TLS still encrypts traffic, but
certificate and hostname verification are disabled for those NHK connections.
Local mode also relies on LAN isolation; both routes require the per-device NHK
credentials.

Latest stable release: `v0.9.0`

Current beta: **[v0.9.1b4](docs/motor_covers.md)**.
It adds optional M1/M2 motor covers on controllers with confirmed two-motor
capabilities and discovers optional parameter entities from actual device metadata.
It includes the earlier [parameter-parity improvements](docs/controller_parameter_parity.md)
and permission-refresh fixes. Individual motor controls are disabled by default
and intended for attended maintenance testing.
Enable prereleases deliberately; stable 0.9.0 and rc5 remain available.

## Updating from 0.8.0

**[Read the 0.9.0 upgrade guide](docs/release_0_9_0.md)** before updating. It
explains the smoother position display, new optional settings and diagnostics,
stricter permission checks, and changes that may affect dashboards or automations.

Update through HACS and restart Home Assistant. Keep your existing Nice entry,
credentials, connection mode and calibration. Existing cover and retained entity
IDs are preserved; the old **Photocell** and **Last stop reason** entities are
retired because their interpretation was unreliable. Review any dashboard or
automation that used them. Upgrading does not require re-pairing, controller
relearning or changes to force/safety settings.

## Documentation

| Need | Document |
| --- | --- |
| Install, provision, extract credentials, and add the integration | [Setup and Credential Extraction](docs/setup.md) |
| Run capability or CU_WIFI diagnostic probes | [Diagnostic Probes](docs/probes.md) |
| Understand diagnostic screens, incident evidence and history uncertainty | [Diagnostic parity](docs/diagnostic_parity.md) |
| Compare controller parameters and optional named/scaled controls | [Controller configuration](docs/controller_configuration.md) |
| Follow app parity, runtime contracts and unresolved protocol evidence | [App parity](docs/app_parity.md), [runtime contracts](docs/runtime_core.md), [gaps](docs/protocol_gaps.md) |
| Understand position, state, calibration, and the cover slider | [Position, State, and Calibration](docs/position_calibration.md) |
| Choose which entities to show or enable | [Entity Reference](entity_reference.md) |
| Install and report a prerelease | [Beta Testing](docs/beta_testing.md) |
| Understand optional CORE, specialist, installer, or firmware work | [Optional Future Additions](docs/future_additions.md) |
| Contribute new protocol findings or entities | [Contributing](CONTRIBUTING.md) |

## Features

- Open, stop, and close using the NHK `DoorAction` service.
- Automatic discovery of compatible operational Nice interfaces over zeroconf,
  including in-place address updates without duplicate devices.
- Three connection policies: recommended local + cloud fallback, fully local,
  and fully cloud. Relay traffic is TLS-encrypted without certificate or
  hostname verification because the production Nice relay presents a
  self-signed, expired certificate.
- Optional one-time MyNice account import retrieves the same per-device NHK
  credentials used by manual setup through the built-in MyNice client
  registration. The account password and temporary access token are discarded
  after import; users do not need to supply an OAuth client ID or secret.
- Bounded LAN failover and hysteretic recovery avoid route flapping. Commands
  with an ambiguous outcome are never replayed on a second route.
- Native Home Assistant cover position support when the controller reports a
  numeric position source.
- Live position percentage while the gate moves when the controller exposes a
  real position source.
- On position-capable controllers, display animation starts after reported
  movement and learns opening/closing speed across different parts of travel.
  Real readings advance it, while a confirmed stop or reversal can correct it.
  State-only controllers never expose a synthetic position.
- Additional action buttons for partial open 1/2/3, step-step, courtesy light,
  courtesy light timer, lock, and unlock.
- Coarse set-position support by moving in the required direction and sending
  stop once the best available real or calibrated approximate target is reached.
- Optional standardized position calibration. Encoder, live-percent, and
  live-scalar position sources learn direction-specific stop correction.
  Endpoint-only devices fall back to time-based full-travel measurement, but
  this does not enable position display or set-position support.
- Real state from DMP register `04/01` when the controller exposes that path.
- Real position from DMP registers `04/11`, `04/18`, and `04/19` when encoder
  bounds are available.
- Persistent local NHK change and diagnostic event handling through a single
  connection reader. State, obstruction, live T4 position, maintenance,
  BlueBUS, battery, motor-current, and reset observations are normalized when
  the controller supplies them.
- Alternate status support from live NHK `STATUS` / `CHANGE` plus live T4
  `04/40` and `04/02` events, including CU_WIFI percentage frames and
  RBA4R10-style raw scalar position frames.
- Faster polling while the gate is moving, slower polling while idle.
- Adaptive polling remains active as a fallback if the unsolicited event stream
  is interrupted.
- Automatic reconnect after BiDi reboot, HA restart, and transient TLS EOFs.
- Diagnostic sensors for connection state, last update/error, reconnect count,
  command latency, encoder calibration values, and device firmware/serial data.
- Diagnostic buttons to refresh status immediately or force a local reconnect.
- A Home Assistant event entity plus capability-adaptive event diagnostics.
  Raw frames and device MAC addresses are not exposed as entity attributes.
- Optional shared Wi-Fi administration entities for bounded event-log retrieval,
  count-only access-group inspection, interface naming, clock synchronization,
  and interface reboot. They are capability-gated and disabled by default.

## BusT4 Diagnostics

The `0.7.0` release adds diagnostic and configuration entities based on the
broader BusT4/OXI register map seen in
[ngem1/esphome-nice-bidiwifi](https://github.com/ngem1/esphome-nice-bidiwifi)
and community testing.

The integration can expose controller configuration/status sensors for partial
open positions, speed, force, pause time, maintenance counters,
raw diagnostics, OXI/radio metadata, and several BusT4 settings. Writable
BusT4 entities are advanced controls: only change values while the gate is
visible and you can recover the original settings.

The broader diagnostic scan runs at startup and then at most every 5 minutes
while the gate is idle. Core cover state still uses the normal status path every
refresh. Normal refresh does not write controller configuration registers.
Changing a configuration entity can write to the controller, including when
the change is requested by an HA automation.

See [Entity Reference](entity_reference.md) for the full entity list, visibility
defaults, and safety notes.

## Shared Wi-Fi administration

BiDi-WiFi, IT4-WiFi, and CU_WIFI interfaces can expose the same administration
requests used by the official app. The optional entities are all disabled by
default:

- Log retrieval requests at most 32 interface and 32 automation events. Only
  reviewed event type, time, action, status, and obstruction fields are kept.
  Raw XML, names, locations, source identifiers, device identifiers, and
  arbitrary values are discarded.
- Access groups are read-only. Home Assistant exposes only the number of groups,
  devices, and rules; it does not retain group IDs, device IDs, permission IDs,
  or permission values. Group and rule editing is intentionally not implemented.
- Interface-name changes accept 1–64 printable characters and are confirmed by
  reading INFO back from the interface.
- Clock synchronization writes UTC time, the standard timezone offset, and the
  current DST offset separately, then confirms all three through INFO.
- Interface reboot is sent once. If its acknowledgement is lost, the command is
  not retried because the interface may already be rebooting.

Name, clock, and reboot changes are rejected while the gate is moving. Home
Assistant diagnostics include the inferred capability basis, safety policy,
bounded log/group snapshots, and the last 16 administration outcomes with
route, latency, verification method, safe failure class, and protocol error
code. Operation values and raw protocol data are never placed in that history.

## Compatibility

Known working setup:

- BiDi-WiFi firmware: `2.6.4`
- BiDi-WiFi hardware: `SB725A1-R0-R01`
- Tested control unit family: Nice Robus sliding gate controller family
- Tested control unit firmware: `FG01h`
- Home Assistant: `2024.11.0` or newer

This integration was originally tested with BiDi-WiFi devices and depends on the
local NHK/T4/DMP protocol surface, which is not publicly documented by Nice.
Some devices reporting `interface_product: CU_WIFI` expose enough of the same
local NHK/T4 command surface for open, stop, and close. Version `0.8.0` also
includes CU_WIFI status support from live NHK and T4 events, but
CU_WIFI position may be coarser and less frequent than the encoder-derived DMP
position available on the originally tested BiDi-WiFi setup.

If you rely on this integration, we recommend not updating the BiDi-WiFi
firmware beyond `2.6.4` unless you are prepared to retest local control and
recover using the official Nice app or remote. A firmware update could change
authentication, command framing, register layout, or local TCP 443 behavior and
break the integration.

## Requirements

- Fully local and local-with-cloud-fallback entries need LAN reachability to the
  Nice interface on TCP 443.
- Fully cloud and fallback entries need outbound reachability to the configured
  Nice relay on its configured TLS port.
- The Nice interface should keep its normal network/cloud configuration.
- MyNice/MyNice Pro should be closed while Home Assistant is using local
  control.
- Network ACLs must allow only the routes selected for the entry.
- No local IP address, MAC address, username, source/controller ID, or password
  should be shared on GitHub.

Cloud transport is explicitly opt-in through the selected connection policy.
The current Nice relay presents a self-signed certificate that expired in
2021, and its certificate identity does not match the configured relay
hostname. For compatibility, the integration follows the official client
behavior: the relay connection remains TLS-encrypted, but certificate and
hostname verification are disabled. This means an active network attacker
could impersonate the relay. Use fully local mode if that risk is unacceptable,
and restrict outbound access from Home Assistant to the configured relay and
port where practical.

If Home Assistant and the BiDi-WiFi are on different VLANs, the firewall must
allow Home Assistant to initiate TCP 443 connections to the BiDi-WiFi.

## Installation

### Marketplace / HACS

Home Assistant 2026.11 and later include the **Marketplace** under **Settings > Marketplace**. It replaces HACS and carries over existing installations automatically. On older supported Home Assistant versions, continue using HACS. See the [Marketplace documentation](https://www.home-assistant.io/integrations/marketplace/).

Nice is included in the shared catalog. On HA 2026.11+, open
**Settings > Marketplace**, search for **Nice** and select **Install**.
On older supported HA versions, open **HACS > Integrations**, search for
**Nice** and select **Download**. No custom repository is needed.

Restart Home Assistant, then add **Nice** from **Settings > Devices & services**.
Stable releases are offered by default. See [Beta Testing](docs/beta_testing.md)
before enabling prerelease updates.

### Manual

Copy this folder into your Home Assistant config directory:

```text
custom_components/nice_bidiwifi
```

Then restart Home Assistant.

## Final parity report and compatibility

The [parity closure report](docs/parity_closure.md) reconciles the supplied app
inventory to implemented subsets, native HA equivalents, manufacturer-app
workflows and explicit gaps. It distinguishes source/fixture evidence from live
hardware validation and links the completion contract for each remaining gap.

B11 also handles explicitly successful empty cloud replies, reports unavailable
collections as a failed inspection, and retains only safe response-shape evidence.
A separate count-only CORE table reader is available for an explicitly identified
CORE endpoint; it does not activate generic CORE control or verify execution.
The phase beta does not authorize a stable release or unknown device operations.

## HA stays in charge

Use native HA areas, dashboards, groups, scenes/scripts, schedules, automations,
notifications and users. Nice exposes device capabilities and events without
creating a second organization system or automation engine.

Configure > HA and existing Nice automations can review already observed controller
closing modes and optionally inspect existing Nice cloud scene/rule/timer records.
Inspection is explicit and read-only. It does not import, edit or execute resources,
and a cloud record does not prove current CORE execution or a conflict with HA.
Manage vendor sharing, ownership and original Nice resources in the manufacturer
app. See [HA-native integration and Nice automation visibility](docs/ha_native_ecosystem.md).

## Installer and device lifecycle

The Configure menu includes advertised-device inspection, read-only BOOT_1
inspection, configuration observation snapshots and explicit installer workflows.
The existing module restart uses a durable procedure journal and never replays an
uncertain request. Optional installer-state/device-count sensors start disabled.

Controller learning, receiver-memory changes, backup restoration, factory resets
and firmware installation stay blocked wherever required model, image or recovery
contracts are missing. See [Installer workflows and device lifecycle](docs/installer_lifecycle.md)
for the supported surface, prerequisites and exact gaps. HA animation calibration
remains separate from programming the controller.

## Direct pairing and module permissions

New entries can pair directly with a local module, either as its first user or as
an access request approved by an existing administrator. Existing manual setup and
MyNice import remain available. The Configure menu adds user inspection, approval,
permission changes and Identify. Administrator verification is required for
configuration writes. See [Onboarding and module access](docs/onboarding_access.md)
for prerequisites, interrupted setup recovery and explicit Wi-Fi/ownership gaps.

## Quick Setup

1. Configure the BiDi-WiFi with the normal **MyNice** app.
2. Let Home Assistant discover the interface, or find its address for manual
   setup. A DHCP reservation is optional when zeroconf works across the network.
3. Confirm Home Assistant can reach the interface on TCP 443.
4. Enter NHK device credentials manually, or use the optional one-time MyNice
   account import.
5. Select the discovered **Nice** card, or add **Nice** manually from
   **Settings -> Devices & services**.
6. Close MyNice/MyNice Pro before submitting the config flow.

For the full set of controller actions, use a MyNice account with administrator
access to the gate when obtaining credentials. A limited account may allow basic
control while leaving actions such as Partial Open unavailable. See the
[account permissions note](docs/setup.md#mynice-account-permissions).

The recommended mode uses the LAN while it is healthy, fails over to the Nice
relay after bounded connection failures, and returns only after repeated
successful LAN probes. Fully local never opens a cloud connection. Fully cloud
never opens a LAN connection. The account password and access token used by the
optional import are not stored; the imported NHK device credentials are stored
because both local and relay sessions require them.

Detailed setup and credential extraction instructions are in
[Setup and Credential Extraction](docs/setup.md).

## Position and Calibration Summary

Real position can come from encoder registers or validated live controller
frames. Endpoint-only devices can safely report open, closed, opening, closing,
or stopped. They expose no Home Assistant position until the controller
supplies a real numeric position source; endpoint states are not converted to
`0%` or `100%`.

The cover attributes separate real source data from dashboard display values:

- `real_position`: latest real percentage from the device, if available.
- `display_position`: value shown by the cover and `Gate position` sensor.
- `display_position_estimated`: `true` when the display value is simulated or
  held from the last known value.
- `position_simulation_action`: simulated display direction while active.

Calibration is optional. Encoder, live-percent, and live-scalar sources can
learn stop correction for intermediate targets. Endpoint-only devices can
measure full-travel timing for diagnostics, but the integration does not turn
that timing into Home Assistant position data or set-position support.

See [Position, State, and Calibration](docs/position_calibration.md) for the
full behavior, calibration sequence, known registers, and dashboard slider
example.

## Which Entities Should I Use?

For a normal dashboard, start with the `cover` entity. It is the primary Home
Assistant entity for open, close, stop, current position, and set-position when
position data is available.

Good dashboard candidates:

| Entity | Use it for |
| --- | --- |
| Gate cover | Daily open, stop, close, and position control. |
| Gate position | Same displayed position used by the cover card; real only when fresh controller position data is available. |
| Step-step | Normal remote-control style action. |
| Partial open 1/2/3 | Pedestrian, delivery, or vehicle-width openings. |
| Courtesy light / timer | Only when the control unit has a courtesy light output wired and configured. |
| Connection and route state | Overall health, active local/cloud route, per-route reachability, and last successful update. |

`Hidden` in Home Assistant does not mean broken or unavailable. In this
integration it usually means the entity is diagnostic, advanced, or not normally
needed on dashboards.

Advanced BusT4 settings can change controller behavior such as speed, force,
auto close, pause time, and partial-open positions. Check the original values
before changing them and only change settings while the gate is visible.

See [Entity Reference](entity_reference.md) for the complete entity table.

## Diagnostics and Support

For setup diagnostics, see [Setup and Credential Extraction](docs/setup.md).

For compatibility reports and CU_WIFI status investigations, use the read-only
scripts in [Diagnostic Probes](docs/probes.md). Public reports should use the
default redacted output and must not include credentials, local IPs, MAC
addresses, serial numbers, app backups, SQLite databases, or packet captures.
For shared Wi-Fi administration issues, include Home Assistant diagnostics
after reproducing the problem. The administration section identifies the route,
capability decision, safety block, latency, verification result, and bounded
device observations without exposing raw payloads or local access-group data.

## Contributing

The BiDi-WiFi can do more than this integration currently exposes. Additional
MyNice Pro controls, read-only sensors, and configuration settings can be added
after their local command names or T4/DMP frames are confirmed and tested
safely.

To map a new MyNice Pro control or diagnostic value, follow the discovery and
capability-capture workflow in [CONTRIBUTING.md](CONTRIBUTING.md).

Larger optional additions for CORE controllers, specialist platforms,
installer workflows, and firmware are documented in
[Optional Future Additions](docs/future_additions.md). They are feasible future
work, not scheduled commitments, and require a feature request plus sanitized
real-device evidence.

## Safety

This controls a physical gate. Test while the gate is visible and keep the
original Nice remote/app available.

Do not publish app-data backups, SQLite databases, packet captures, extracted
passwords, source IDs, MAC addresses, serial numbers, or local IP addresses.
