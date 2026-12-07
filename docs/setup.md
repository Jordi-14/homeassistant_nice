# Setup and Credential Extraction

This guide covers provisioning the BiDi-WiFi, extracting the local NHK
credentials, and adding the integration to Home Assistant.

## Configure the BiDi-WiFi

This integration expects the BiDi-WiFi to be configured with the normal
**MyNice** app and connected to the same network that Home Assistant can reach.
The installer-focused **MyNice Pro** app is useful for diagnostics and reverse
engineering, but the normal Home Assistant setup uses the local credential
stored by **MyNice**.

1. Install and power the BiDi-WiFi normally.
2. Reset or provision the BiDi-WiFi if it is not already joined to your home
   network.
3. Connect the iPhone to the Wi-Fi network you want the BiDi-WiFi to join.
   MyNice provisions the BiDi-WiFi onto the network the iPhone is currently
   using.
4. Open **MyNice** on the iPhone.
5. Add/configure the BiDi-WiFi interface in MyNice.
6. When MyNice asks, connect the iPhone to the temporary BiDi access point. It
   is usually named like:

   ```text
   NiceBIDIWIFIxxxxxx_AP
   ```

7. Follow the MyNice provisioning flow. The BiDi-WiFi should join the Wi-Fi
   network that the iPhone was using before connecting to the temporary access
   point.
8. Put the iPhone back on the normal Wi-Fi and confirm that MyNice can still
   control the gate.
9. Home Assistant can normally discover the interface automatically. If it
   does not, find its IP address in your router, DHCP server, or network
   controller for manual setup.
10. A DHCP reservation is optional. When zeroconf is available, the integration
    updates an existing entry if the interface address changes.
11. From a machine on the same network as Home Assistant, confirm TCP 443 is
    reachable:

    ```bash
    nc -vz <bidi_ip> 443
    ```

12. If Home Assistant and the BiDi-WiFi are on different VLANs, allow Home
    Assistant to initiate TCP 443 connections to the BiDi-WiFi.

Close MyNice/MyNice Pro before adding the integration to Home Assistant. The
BiDi-WiFi can be sensitive to concurrent local sessions.

### MyNice account permissions

Use a MyNice account with administrator access to the gate if you need the full
set of controller actions. In [one MC424LR10 report](https://github.com/Jordi-14/homeassistant_nice/issues/40#issuecomment-6771779359),
basic gate control worked with the original account, but Partial Open 1 and 2
became available in Home Assistant only after the user set up an administrator
account and used its credentials. This has not been confirmed for every
controller.

The integration offers actions advertised to the credentials used for setup; it
cannot grant missing Nice permissions. If a Partial Open button is unavailable
even though a physical remote can perform that action, check the MyNice account
role before assuming the BiDi-WiFi cannot send it. Obtain fresh NHK device
credentials through the administrator account for manual setup, or use that
account for the one-time MyNice import. Do not edit the `permission` field in
extracted data: it is informational, not a setting entered in Home Assistant.

## Extract Credentials

The integration needs the local NHK credential stored by the normal MyNice app.
Treat the password as a gate-control secret.

Home Assistant diagnostics redact the configured host, MAC address, username,
password, source/controller ID, serial numbers, and raw register details before
export.

## iPhone

1. Connect the iPhone to your Mac over USB and trust the Mac if prompted.
2. Use iMazing, or another iOS app-data backup tool, to make a backup of the
   **MyNice** app data.
3. Export the MyNice app-data backup. iMazing may create a `.imazingapp` or
   `.imazing` file instead of an extracted folder; that file is the app-data
   export, not the SQLite database itself.
4. Run the extractor from this repository against the iMazing export file, the
   extracted app-data folder, or the SQLite database if you have already found
   it:

   ```bash
   python3 scripts/extract_mynice_credentials.py "path/to/MyNice.imazingapp"
   ```

The extractor searches for the credential database automatically. In known iOS
exports the database is usually here:

```text
Container/Library/Application Support/CachedData.sqlite
```

You can also run the extractor against that file directly:

```bash
python3 scripts/extract_mynice_credentials.py \
  "path/to/Container/Library/Application Support/CachedData.sqlite"
```

If you have more than one BiDi-WiFi stored in MyNice, pass the BiDi MAC address
to select the right one:

```bash
python3 scripts/extract_mynice_credentials.py \
  "path/to/MyNice.imazingapp" \
  --mac "AA:BB:CC:DD:EE:FF"
```

If the exported app data only contains `nice.log`, the export does not include
the MyNice private app container needed by this integration. Open MyNice, verify
it can control the BiDi-WiFi, close MyNice completely, then create a fresh
iMazing app-data backup of the **MyNice** app rather than browsing the app's
file-sharing documents. If the fresh export still has no SQLite database, open
an issue with the iOS version, MyNice version, iMazing version, and the file
names present in the export. Do not attach the backup or database.

The extractor prints JSON similar to this:

```json
{
  "maintenance_state": 0,
  "password": "64_HEX_CHARACTERS",
  "permission": 1,
  "source_id": "ios_app_example",
  "target_mac": "AA:BB:CC:DD:EE:FF",
  "username": "example_user"
}
```

Use these values in Home Assistant:

- `target_mac` -> **BiDi MAC address**
- `username` -> **NHK username**
- `password` -> **NHK password hex**
- `source_id` -> **Source/controller ID**

The `permission` and `maintenance_state` fields are informational and are not
entered in Home Assistant.

## Android

The Android app stores the same local NHK credentials, but modern Android
phones usually do not allow direct access to app-private data. A rooted device
or rooted Android emulator is required.

The current MyNice Android package name is:

```text
com.niceforyou.welcome
```

One confirmed workaround is to use LDPlayer with root mode enabled:

1. Install **MyNice** in the rooted emulator.
2. Sign in and confirm MyNice can control the BiDi-WiFi.
3. Pull the app-private data directory with `adb`:

   ```powershell
   .\adb.exe -s emulator-5554 root
   .\adb.exe -s emulator-5554 pull /data/data/com.niceforyou.welcome/ C:\BidiNice
   ```

4. Open the extracted `databases` directory. The relevant files reported by
   Android users are:

   ```text
   my_nice_general
   my_nice_general-wal
   my_nice_general-shm
   nhk_extra
   nhk_extra-wal
   nhk_extra-shm
   nhk_web
   nhk_web-wal
   nhk_web-shm
   ```

5. Keep each SQLite database together with its `-wal` and `-shm` companion
   files. The app uses SQLite WAL mode, so the main database file alone can be
   incomplete.
6. Run the credential extractor against the pulled app-data directory:

   ```bash
   python3 scripts/extract_mynice_credentials.py "C:\BidiNice"
   ```

   You can also point it directly at the database:

   ```bash
   python3 scripts/extract_mynice_credentials.py \
     "C:\BidiNice\databases\nhk_extra"
   ```

The extractor reads the Android `nhk_credentials` table, automatically uses
the adjacent `nhk_extra-wal` and `nhk_extra-shm` files, and produces the same
normalized field names used for iPhone exports. If the pulled app data is
stored in a zip archive, keep the database and sidecars at the same relative
path inside the archive.

Use the resulting values in Home Assistant:

- `target_mac` -> **BiDi MAC address**
- `username` -> **NHK username**
- `password` -> **NHK password hex**
- `source_id` -> **Source/controller ID**

For normal MyNice credentials and the final Home Assistant integration setup,
do not leave the source/controller ID empty. Several Android extractions need
that exact value for authentication. The client does have a source fallback for
MyNice Pro simulation/research tooling, but that fallback should not be treated
as the recommended Home Assistant setup path.

The `my_nice_general` database may also contain an `accessory_table` with module
metadata such as the product type. The local extractor does not read
`nhk_web`; cloud-assisted setup uses the bounded one-time account flow instead
of importing that database.

There is currently no confirmed non-root Android local extraction path. Modern
Android app-private storage generally blocks normal ADB backup, file browsing,
and `run-as` for this app. A rooted emulator such as LDPlayer remains the known
local workaround. If extracting credentials is impractical, the integration can
optionally retrieve the same per-device NHK credentials in a one-time MyNice
session. This requires only the normal MyNice account and password. The
integration uses the MyNice client registration internally, then discards the
account password and access token as soon as the credentials have been
imported.

Do not publish the extracted app data, SQLite databases, WAL files, or extracted
NHK credentials. If the Android app schema changes, open an issue with the
Android version, MyNice version, extraction method, database file names, and
table names, but redact all secrets.

## Add the Integration in Home Assistant

1. Go to **Settings -> Devices & services**.
2. Use a discovered **Nice** card if one is shown, or select **Add integration**
   and choose **Nice**.
3. Choose one connection mode:
   - **Local + cloud fallback (recommended)** uses the LAN while healthy,
     switches to the configured relay after bounded LAN failures, and requires
     repeated successful LAN probes before returning.
   - **Fully local** never opens a cloud connection.
   - **Fully cloud** never opens a LAN connection.
4. Choose manual NHK credential entry or the optional one-time MyNice import.
   The import sends the account credentials to Nice, uses the response only to
   obtain per-device NHK credentials, and discards the account password and
   access token when the step ends. Users do not need to provide an OAuth
   client ID or secret.
5. For local or fallback setup, enter:
   - Interface IP address or hostname
   - Interface MAC address from `target_mac`
   - NHK username from `username`
   - NHK password hex from `password`
6. For cloud or fallback setup, confirm the relay hostname and TLS port. The
   default endpoint is prefilled. Relay traffic is TLS-encrypted, but
   certificate and hostname verification are disabled because the production
   Nice relay presents a self-signed, expired certificate.
7. If the extracted `source_id` differs from the username, enable **Show
   advanced settings** and enter it as **Source/controller ID**. Port, NHK
   device ID, and T4 timeout are also under Advanced.
8. Close MyNice/MyNice Pro before pressing submit when a local route is used.

The relay is a private Nice service and may change without notice. Its current
self-signed certificate expired in 2021 and does not match the configured relay
hostname, so it cannot be validated through the Home Assistant host's normal
trust store. For compatibility with the service and official client, the
integration keeps TLS encryption but disables certificate and hostname
verification for relay connections. An active network attacker could therefore
impersonate the relay. Cloud use is opt-in through the selected connection
policy; choose **Fully local** if this risk is unacceptable. A fallback entry
can be created while the LAN endpoint is temporarily unavailable if relay
authentication succeeds.

For a discovered interface, Home Assistant supplies the advertised host, port,
MAC identity, model, protocol version, and IPv4/IPv6 addresses. You only need to
confirm the name and enter the local credentials. Provisioning-only
advertisements are ignored because they cannot accept normal control commands.

The integration stores the per-device NHK and route values in Home Assistant's
normal config entry storage. They are entered manually or returned by the
one-time MyNice import. Existing entries are migrated to the explicit **Fully
local** policy without changing their entities or enabling cloud traffic.

## Troubleshooting Setup

- `cannot_connect`: Home Assistant could not validate the BiDi-WiFi local
  service. Check the IP address, VLAN/firewall rules, configured TCP port, and
  that MyNice/MyNice Pro is closed. The integration writes a sanitized warning
  to Home Assistant logs with the exact exception seen during setup.
- `invalid_auth`: One of the extracted credential fields does not match the
  BiDi-WiFi. Re-run the extractor and use `--mac` if multiple devices are
  stored in MyNice.
- Fallback entry stays on the cloud relay: the integration logs
  `Nice local connection failed (...); using the cloud relay until the local
  route recovers` with the reason, and diagnostics show `active_route: cloud`
  with a rising `local_failure_count`. Run `nc -vz <bidi_ip> 443` from the Home
  Assistant host. On a separate IoT VLAN, network isolation can override an
  individual allow rule; a firewall rule or zone policy that allows only Home
  Assistant to reach the BiDi-WiFi on TCP 443 is enough.
- TLS EOF or temporary connection errors: close MyNice/MyNice Pro, wait a few
  seconds, then retry. The integration reconnects automatically after transient
  drops once configured.
- TLS handshake failures on older local interfaces: enable **Legacy local TLS
  compatibility** under the advanced local settings only when the normal local
  connection fails. This option is off by default, applies only to the LAN
  route, and is reported in diagnostics. It never changes cloud TLS behavior.
- First movement delayed after a long idle period: the BusT4 **Standby setting**
  is a controller configuration register, not a Home Assistant connection sleep
  control. Before changing it, capture diagnostics immediately after one delayed
  command and one prompt command. Compare `last_command_latency_ms`,
  `reconnect_count`, the active route, and event-stream state; include those
  diagnostics in the issue so transport delay can be separated from controller
  wake-up or motor-start delay.

For deeper setup diagnostics, temporarily enable debug logging:

```yaml
logger:
  default: info
  logs:
    custom_components.nice_bidiwifi: debug
```

Debug logs include connection stage, request type, response type/id, response
size, and T4 payload count. They do not include extracted usernames, source IDs,
target MAC addresses, or passwords.

## Direct enrollment and access management

The setup selector also offers direct local pairing and read-only provisioning
inspection. First-user pairing and an existing administrator's approval workflow
are separate. See [Onboarding and module access](onboarding_access.md) for the
step-by-step prerequisites, saved identity lifecycle, role checks and remaining
Wi-Fi and ownership gaps. Existing entries require no re-pairing after upgrading.
