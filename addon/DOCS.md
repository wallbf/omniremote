# OmniRemote add-on

OmniRemote runs the BLE HID peripheral and the LAN probe/control loop inside a
Home Assistant OS add-on.  It owns `hci0` directly through the Linux HCI user
channel, so stop any other process that is using the same controller.

## Before you start

1. Confirm the host exposes a Bluetooth controller (`hci0`) to the add-on.
2. Back up the legacy key directory.  Never paste key material into a support
   request or a log.
3. Fill in at least one device.  `ble_peer` is the TV's Bluetooth address and
   `lan_host` is its local address.  Addresses are configuration, not code.

## Pairing

Pairing is closed unless a time-limited window is open.  Open one from the
`omniremote pair-window --url http://127.0.0.1:8787 --seconds 120` command or
`POST /v1/ble/pairing-window`.  Only Secure Connections + bonding with a
16-byte key and no classic link key are accepted.

## Migrating existing keys

Copy the four legacy files to a directory the add-on can read, then run:

```sh
omniremote migrate-legacy --source /share/legacy-bt --target /data
```

Files land in `/data/ble/` with owner-only permissions.  The command validates
every file before writing and never prints key contents.  The existing static
address and IRK are preserved, so no re-pairing is required.

## Security and privacy

- `bumble-keys.json`, `bumble-irk.bin`, `bumble-cccd.json` and `static-addr`
  live under `/data/ble/`, not `/share`.
- The Unix socket is created with mode `0600`.
- The TCP API has no authentication and defaults to `127.0.0.1:8787`, so it is
  reachable only from this host's loopback.  The Supervisor watchdog uses that
  same loopback address.  Same-host Home Assistant should use the Unix socket
  at `/share/omniremote/control.sock`.
- Change `http_listen` to a non-loopback address only when cross-host access
  is explicitly required, and restrict it with host firewall rules.

## Building locally

Home Assistant builds an add-on with the add-on directory as Docker context.
The add-on directory contains a prebuilt `wheels/omniremote-0.1.0-py3-none-any.whl`
so the Supervisor can build it with the add-on directory as context.  After
changing the core source, rebuild the wheel and assemble a context:

```sh
python scripts/build_addon_wheel.py
python scripts/make_addon_context.py build/addon-context
docker build -t local/omniremote-addon build/addon-context
```

The test suite fails if the checked-in wheel differs from the source.

## Hardware notes

The implementation deliberately forces legacy advertising and blocks HCI
opcodes `0x2035`-`0x2042`.  This protects controllers such as `rtl8723bs` that
advertise extended support but can hang when it is used.  Controller power is
restored to BlueZ on every clean shutdown; if the controller does not return,
the add-on records a sanitized failure and the Supervisor restarts it.
