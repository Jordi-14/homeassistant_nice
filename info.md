# Nice for Home Assistant

Control compatible Nice gates and garage doors through BiDi-WiFi, IT4WIFI or
CU_WIFI. Available functions depend on the controller and module firmware.

Use the **cover entity** for everyday opening, stopping and closing. Choose a
local connection, the Nice relay, or local control with cloud fallback. Existing
connections keep their selected mode when updating.

## Updating from 0.8.0 to 0.9.0

**[Full upgrade guide and important entity changes](https://github.com/Jordi-14/homeassistant_nice/blob/v0.9.0/docs/release_0_9_0.md)**

Update in HACS, then restart Home Assistant. Keep your existing Nice entry,
credentials and calibration. You do not need to remove/re-add the integration,
pair again or run controller learning.

| What you will notice | What it means |
| --- | --- |
| Smoother position percentage | On supported gates, the display estimates movement between controller readings and learns opening/closing speed separately. The physical motor speed is unchanged. |
| More controls and diagnostics | New options depend on what your device can actually report. Many diagnostics start disabled or hidden. Enable the ones you need rather than all of them. |
| Some settings now unavailable | Settings require verified support and permissions. An old slider being present did not prove its value or write format was correct. |
| Named choices and values with units | Optional controls show controller-advertised choices, ranges and scales. Existing retained raw controls keep their IDs and raw-value API. |
| Clearer history and fault information | Live stop reasons, current obstruction and stored diagnostic history are separate observations. Unknown or all-zero history does not prove successful movements. |
| Quieter diagnostic history | Routine read timestamps and ticking age counters no longer create unnecessary entity updates. Full freshness details remain in downloaded diagnostics. |

**Check existing automations:** the old **Photocell** and **Last stop reason**
entities are retired. Replace their uses only with a supported, verified reading
appropriate to your controller. Existing cover and retained entity IDs are
preserved. See the upgrade guide for event and metadata changes too.

## Advanced controls

The integration's Configure menu adds module-access inspection, optional Pro
controls, receiver inspection and other device-dependent tools. Controller
configuration writes require module administrator access and verified controller
metadata. Enabling Pro controls does not bypass a module's rejection or make an
unknown per-motor setting writable.

Normal discovery and refreshing read information; they do not automatically
reprogram the controller. Changing a configuration entity is a real controller
write. Read the guide before changing advanced settings.

Firmware updates, factory resets, force-map learning and remote enrollment are
not unlocked by this release. Position animation is an estimate, not a physical
safety sensor. Keep the manufacturer app or original remote available.

## Support

If Nice is useful to you, you can [support its development on GitHub Sponsors](https://github.com/sponsors/Jordi-14). Thanks for helping keep the project going!

## Help and documentation

[Setup](https://github.com/Jordi-14/homeassistant_nice/blob/v0.9.0/docs/setup.md)
| [Entity reference](https://github.com/Jordi-14/homeassistant_nice/blob/v0.9.0/entity_reference.md)
| [Report a problem](https://github.com/Jordi-14/homeassistant_nice/issues)

For reports, include the integration version, controller/module firmware and a
sanitized integration diagnostic download. No deliberate obstruction or force
adjustment is needed to test an update.
