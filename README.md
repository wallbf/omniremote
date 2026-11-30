# OmniRemote

OmniRemote is a vendor-neutral, local-first remote-control engine for TVs,
projectors and streaming boxes.  It owns the Bluetooth controller directly,
exposes one small JSON API over a Unix socket or TCP HTTP, and keeps the
idempotent power state machine in the core rather than in Home Assistant.

Phase 1 ships:

- a Linux BLE HID peripheral built on Google Bumble, with the hardware
  protections required by the existing `rtl8723bs` deployment;
- a Xiaomi/Redmi Android TV driver (BLE HID wake/keys plus the local `:6095`
  probe and power endpoint);
- a serial, idempotent power state machine with a five-second admission
  deadline and a twenty-second observation-only confirmation window;
- the `omniremote` CLI, a Unix-socket/TCP JSON API, and a legacy key migration
  command;
- a Home Assistant OS add-on in `addon/` and an independent Docker image;
- a thin HACS integration in the companion `omniremote-ha` repository.

No site address, device address, account, credential or business-specific
name is compiled into the code.  Everything installation-specific comes from
configuration.

## Architecture

```text
CLI / scripts / edge services / Home Assistant
                     |
          Unix socket  or  TCP HTTP
                     |
              omniremote API
                     |
              DeviceManager
        serial queue + power state machine
             /                 \
     Xiaomi TV driver      future drivers
       /          \          (Dangbei, Google TV,
  BLE HID        LAN :6095    Apple TV, ...)
  peripheral
```

The controller owns one command queue per device.  A power request reserves
the device before its first `await`, so concurrent callers fail fast instead
of joining a half-finished transition.  If a caller is cancelled after the
power command was dispatched, only an observation task survives; it never
sends the command again.

## Quick start (standalone)

```sh
python -m venv .venv
. .venv/bin/activate
pip install ".[ble]"

cp examples/config.example.yaml data/config.yaml
omniremote serve --config data/config.yaml
```

The default API listens on `/share/omniremote/control.sock`.  Add
`http_listen: 127.0.0.1:8787` to enable TCP as well.

With Docker:

```sh
docker compose -f docker-compose.example.yaml up --build
```

The container needs host networking, access to the Bluetooth controller, and
writable `/data` and `/share` volumes.  Run it with the minimum privileges your
host requires; the provided compose file uses `privileged: true` because HCI
user-channel access differs between distributions.

## Home Assistant OS add-on

This repository is also an add-on repository.  `repository.yaml` points at the
repository root, and `addon/config.yaml` declares:

- `boot: auto` and a Supervisor watchdog against the loopback `/v1/health`;
- `host_network: true`, `host_dbus: true` and `map: [share:rw]`;
- `aarch64` and `amd64` builds;
- the HCI/BlueZ privileges and `/dev/bus/usb` device access.

The TCP API defaults to `127.0.0.1:8787`, so it is reachable only from the
host itself.  A co-located Home Assistant instance should use the Unix socket
at `/share/omniremote/control.sock`.  Change `http_listen` to a non-loopback
address only when cross-host access is explicitly required, and restrict it
with firewall rules.

Keys stay in the add-on-private `/data/ble/` directory.  Home Assistant Core
only sees the control socket under `/share/omniremote/`.

Home Assistant builds an add-on with the add-on directory as its Docker
context.  The repository therefore carries a small prebuilt wheel in
`addon/wheels/`; the test suite verifies it byte-for-byte against the source.
After changing the core source, rebuild the wheel and assemble a context:

```sh
python scripts/build_addon_wheel.py
python scripts/make_addon_context.py build/addon-context
docker build -t local/omniremote-addon build/addon-context
```

## Configuration

See `examples/config.example.yaml`.  Minimal example:

```yaml
api:
  unix_socket: /share/omniremote/control.sock
  http_listen: "127.0.0.1:8787"

ble:
  enabled: true
  adapter: hci0
  device_name: OmniRemote
  legacy_chip_compat: true
  state_dir: /data/ble
  pair_window: 0

devices:
  - id: living_room_tv
    name: Living Room TV
    driver: xiaomi_tv
    ble:
      peer_address: "AA:BB:CC:DD:EE:FF"
    lan:
      host: "10.0.0.50"
      port: 6095
```

`device_name` must fit the legacy 31-byte advertisement, so it is limited to
18 UTF-8 bytes.  `ble.peer_address` is the TV's address and must be unique per
device.  `lan` is optional; without it the driver reports power state as
unknown whenever BLE is the only link.

## API

All responses are JSON.  Errors use:

```json
{"ok": false, "error": {"code": "unknown_device", "message": "Unknown device: x"}}
```

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/v1/health` | Version, uptime, device count and BLE health |
| `GET` | `/v1/devices` | Devices, capabilities and latest state |
| `GET` | `/v1/devices/{id}` | Refresh and return one device |
| `POST` | `/v1/devices/{id}/power` | `{"target": "on"}` or `{"target": "off"}` |
| `POST` | `/v1/devices/{id}/keys` | `{"keys": ["up", "ok"], "hold_ms": 80}` |
| `POST` | `/v1/ble/pairing-window` | `{"seconds": 120}`; `0` closes it |

Canonical keys are `up`, `down`, `left`, `right`, `ok`, `home`, `back`,
`menu`, `volume_up`, `volume_down`, `mute`, `play_pause`, `power`, plus the
hardware-verified `wakeup`/`sleep`.  `volup`, `voldown`, `playpause`, `enter`
and `select` are accepted as aliases.

`power` is intentionally rejected by the keys endpoint.  Use the power
endpoint so the queue, idempotency and confirmation window always apply.

CLI examples:

```sh
omniremote devices --url http://127.0.0.1:8787
omniremote power living_room_tv on --url http://127.0.0.1:8787
omniremote press living_room_tv up ok --url http://127.0.0.1:8787
omniremote pair-window --seconds 120 --url http://127.0.0.1:8787
```

## Migrating existing Bumble keys

```sh
omniremote migrate-legacy --source /path/to/old-state --target /data
```

The command copies `bumble-keys.json`, `bumble-irk.bin`, `bumble-cccd.json`
and `static-addr` into `<target>/ble/` with `0600` permissions.  It validates
JSON, the 16-byte IRK and the random-static address before writing anything,
refuses to overwrite different files without `--force`, and never prints key
material.  Preserving `static-addr` and the bond means the TV does not need to
pair again.

## Hardware safeguards

The BLE layer keeps the mechanisms that were validated on real hardware:

- `LegacyHost` and `LegacyDevice` force legacy-only advertising and reject
  extended/periodic advertising and scanning opcodes (`0x2035`-`0x2042`);
- every HCI command has a five-second bound; a timeout fails closed;
- BlueZ management power-off is used first, with an explicitly authorized
  `HCIDEVDOWN` ioctl fallback, and the controller is restored on every exit;
- pairing is secure-only, bonded, 16-byte, no-MITM, no classic link key, and
  limited to an explicit time window and an expected peer identity;
- bonds, IRKs, CCCD state and the static address are private, atomically
  written files;
- every key press is gated on connection, encryption, verified bond, HID
  suspend state and the report's CCCD; the release is guaranteed even under
  cancellation, and a release failure disconnects the peer.

`omniremote/transports/ble/beacon.py` defines the Phase 2 beacon advertiser
interface and a minimal, injectable Bumble skeleton.  It opens no radio in
Phase 1.

## Security

- The Unix socket is created with mode `0600`.
- The HTTP API has no authentication.  Bind it to loopback or a trusted
  management network.  A non-loopback bind is an explicit operator choice.
- No secrets are written to `/share` or printed by the CLI or API.
- The pairing window is closed by default and closes immediately after a
  successful bond.

## Tests

The test suite is offline.  It uses Bumble's software controllers where a real
SMP/GATT exchange is useful, and mock HCI/BlueZ ownership for the dangerous
paths.  No test opens a real radio.

```sh
python -m pytest
```

The API end-to-end tests start a real aiohttp server on `127.0.0.1` and run on
Windows as well as Linux.  Unix-socket coverage is skipped automatically where
the platform's event loop cannot serve it.

## 中文说明

OmniRemote 是一个本地优先、厂商中立的多设备遥控引擎。核心进程直接管理
蓝牙控制器，通过 Unix Socket 或 TCP HTTP 暴露统一 JSON API，并把串行队列、
幂等电源状态机、5 秒准入时限和 20 秒确认窗口全部放在核心里，因此不依赖
Home Assistant 也能独立运行。

Phase 1 包含小米/红米 Android TV 驱动、完整的 Bumble BLE HID 硬件保护、
HAOS Add-on、独立 Docker 镜像、CLI、旧版密钥迁移，以及配套的薄 HACS 集成
`omniremote-ha`。所有办公室地址、设备地址和业务名称都必须写在配置里，代码
中不含任何实机硬编码。

安装与配置要点：

1. 复制 `examples/config.example.yaml`，填入电视的蓝牙地址和局域网地址；
2. 独立运行执行 `omniremote serve --config data/config.yaml`；
3. HAOS 用户添加本仓库为 Add-on Repository，安装 OmniRemote；
4. Home Assistant 中通过 HACS 安装 `omniremote-ha`，连接
   `/share/omniremote/control.sock` 或 `http://127.0.0.1:8787`；
5. 迁移旧密钥使用 `omniremote migrate-legacy --source <旧目录> --target /data`，
   文件会以 `0600` 权限写入 `/data/ble/`，不会打印密钥内容。

安全提示：默认关闭配对，只有显式打开限时窗口并验证目标身份后才接受
Secure Connections 绑定；TCP API 没有认证，应只绑定回环地址或可信管理网络。

## License

MIT.  See `LICENSE`.
