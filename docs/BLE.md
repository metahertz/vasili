# BLE Control Interface

An out-of-band **Bluetooth Low Energy** control channel for Vasili, plus a
companion iPhone app (`ios/`).

## Why

On the Raspberry Pi 5 the built-in HostAP WiFi network frequently fails to come
up at boot. When that happens and there's no Ethernet cable, the device is
headless and the web UI on `:5000` is unreachable — there's no way to recover
without a keyboard and monitor.

The Pi 5 has built-in Bluetooth. This GATT peripheral runs **independently of,
and starts before, the WiFi stack** (in its own thread from `main()`), so a
phone can still reach the device and:

- read basic **device status** (init state, current bridge, cards, HostAP),
- list the WiFi **networks in range**,
- turn **HostAP on/off**,
- **directly choose a network** to bridge — provisioning a password for a new
  encrypted network if needed (reuses the "Bridge Override" feature).

## Design

- **Implementation:** `ble_peripheral.py` — a BlueZ GATT server registered on the
  system D-Bus, with a GLib main loop on a daemon thread. This mirrors the
  existing `ConnectionMonitor` D-Bus pattern; `dbus-python` + `PyGObject` are
  already project dependencies.
- **Graceful degradation:** if the BlueZ/D-Bus stack or a Bluetooth adapter is
  absent (dev box, CI), `start()` logs and no-ops — it never crashes the daemon.
- **Survives a stalled init:** every call into the WiFi stack goes through a
  getter that may return `None`; until the daemon is ready, commands answer
  `{"error":"initializing"}`.
- **Security:** with `ble.require_pairing: true` (default), control reads/writes
  use BlueZ `encrypt-read`/`encrypt-write` flags, so an encrypted (paired) link
  is required. Pairing is "Just Works" (a `NoInputNoOutput` agent) — the phone
  pairs with no PIN. Because Just Works encrypts but does **not** authenticate
  the peer, pairing alone does not stop someone in range from pairing and
  sending commands. For real access control, pin the phones you trust in
  `ble.allowed_devices` (a list of MAC addresses); when it is non-empty, only
  those devices may issue control writes (`select`, `hostap_start/stop`,
  `unbridge`) — unlisted devices get `{"error":"unauthorized"}`, while status
  and scan reads stay open. Leave it empty to allow any connected device. Set
  `require_pairing: false` only on a trusted bench.

## GATT layout

One vendor service, UUID `56415349-4c49-0000-0000-000000000001`, with three
characteristics (UUIDs differ in the last byte):

| Char | UUID suffix | Props | Purpose |
|------|-------------|-------|---------|
| Status   | `…02` | read, notify | Compact JSON status summary, pushed on change. |
| Command  | `…03` | write        | Phone writes a small JSON command. |
| Response | `…04` | read, notify | Reply to the last command, streamed as frames. |

### Command protocol

Write JSON to **Command**; the reply is streamed back over **Response**:

| Command | Effect |
|---------|--------|
| `{"cmd":"status"}` | Full status summary. |
| `{"cmd":"scan"}` | `{"networks":[{ssid,bssid,signal,channel,security,is_open}, …]}`. |
| `{"cmd":"hostap_status"}` | `WifiManager.get_hostap_status()`. |
| `{"cmd":"hostap_start"}` | Confirm + start HostAP (also persists enabled, so it survives reboot). |
| `{"cmd":"hostap_stop"}` | Disable auto-start and stop HostAP. |
| `{"cmd":"select","bssid":"…","ssid":"…","password":"…"}` | Bridge a chosen network; `password` optional (provisions a new encrypted network). |
| `{"cmd":"unbridge"}` | Tear down the operator-chosen bridge. |

### Response framing

Replies can exceed the BLE ATT MTU (scan lists, full status), so **Response**
streams length-prefixed frames:

- First frame: `0x01` + 4-byte big-endian total length + first data bytes.
- Subsequent frames: `0x00` + data bytes.

The client resets its buffer on a `0x01` frame, learns the total length, and
appends `0x00` frames until it has the whole payload, then JSON-decodes. See
`frame_payload` / `Reassembler` in `ble_peripheral.py` (the iOS app
re-implements the same logic in Swift).

## Configuration

`config.yaml`:

```yaml
ble:
  enabled: true            # set false to disable the peripheral
  adapter: "hci0"          # Pi's built-in controller
  device_name: "Vasili"    # advertised name
  require_pairing: true    # require a paired/encrypted link for control
```

## Deployment

### Host dependencies

The BLE peripheral needs, on the Ubuntu Pi host:

- **`bluez`** — the BlueZ daemon (`bluetoothd`) that exposes the `org.bluez`
  GATT/advertising D-Bus services. Enable it: `systemctl enable --now bluetooth`
  and `rfkill unblock bluetooth`. Verify with `bluetoothctl show`.
- The **`dbus` + `gi` (GLib) Python bindings** — these are *already* required by
  `ConnectionMonitor`, so BLE adds no new pip packages.

`deploy.sh` installs `bluez` plus the distro-provided bindings
(`python3-dbus`, `python3-gi`, `gir1.2-glib-2.0`) and creates the venv with
`--system-site-packages`, so pip imports the prebuilt bindings instead of
compiling `dbus-python` / `PyGObject` from source on the Pi. It also copies
`ble_peripheral.py`, enables `bluetooth.service`, and `vasili.service` orders
after it.

To install by hand on the host:

```bash
sudo apt install -y bluez python3-dbus python3-gi gir1.2-glib-2.0
sudo systemctl enable --now bluetooth
# if running vasili from a venv, create it with: python3 -m venv --system-site-packages venv
```

## Verify on the Pi

```bash
sudo systemctl restart vasili
journalctl -u vasili | grep -i ble        # "BLE GATT application registered" / advertisement
bluetoothctl                              # from another machine: scan on; should see "Vasili"
```

Then drive it from the iOS app (`ios/README.md`) or the desktop Web Bluetooth
client (`web/README.md`, works in Chrome/Edge/Opera — no app install needed).
Core failure-mode check: with
no Ethernet and HostAP intentionally broken, confirm the device still advertises
over BLE and the app can connect, read status, and toggle HostAP back on.
