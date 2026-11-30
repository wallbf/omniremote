"""Command line interface: serve, inspect, control and migrate."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import sys
from typing import Any

from . import __version__
from .api.server import ApiServer
from .config import AppConfig, ApiConfig, load_config, to_mapping
from .errors import ConfigError, OmniRemoteError
from .manager import DeviceManager
from .migrate import migrate_legacy

DEFAULT_SOCKET = "/share/omniremote/control.sock"


def _client_target(args: argparse.Namespace) -> tuple[str | None, str | None]:
    url = args.url or os.environ.get("OMNIREMOTE_URL")
    socket_path = args.socket or os.environ.get("OMNIREMOTE_SOCKET") or DEFAULT_SOCKET
    if url:
        return None, url.rstrip("/")
    return socket_path, None


class ApiClient:
    def __init__(self, socket_path: str | None, url: str | None) -> None:
        self.socket_path = socket_path
        self.url = url
        self._session = None

    async def __aenter__(self) -> "ApiClient":
        import aiohttp

        if self.url:
            self._session = aiohttp.ClientSession(
                base_url=self.url, timeout=aiohttp.ClientTimeout(total=30)
            )
        else:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.UnixConnector(path=self.socket_path),
                timeout=aiohttp.ClientTimeout(total=30),
            )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._session is not None:
            await self._session.close()

    async def request(self, method: str, path: str, body: object = None) -> dict[str, Any]:
        async with self._session.request(method, path, json=body) as response:
            try:
                payload = await response.json(content_type=None)
            except ValueError:
                raise OmniRemoteError(f"API returned HTTP {response.status} without JSON") from None
        if not isinstance(payload, dict):
            raise OmniRemoteError("API returned an invalid response")
        if not payload.get("ok"):
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            raise OmniRemoteError(
                str(error.get("message") or f"HTTP {response.status}"),
                code=str(error.get("code") or "api_error"),
            )
        return payload


def _load(args: argparse.Namespace) -> AppConfig:
    config = load_config(args.config)
    api = config.api
    if getattr(args, "http", None) is not None:
        api = replace(api, http_listen=args.http or None)
    if getattr(args, "unix_socket", None) is not None:
        api = replace(api, unix_socket=args.unix_socket or None)
    if getattr(args, "no_unix", False):
        api = replace(api, unix_socket=None)
    return replace(config, api=ApiConfig(unix_socket=api.unix_socket,
                                         http_listen=api.http_listen))


async def _serve(args: argparse.Namespace) -> dict[str, Any]:
    config = _load(args)
    manager = DeviceManager(config)
    await manager.start()
    server = ApiServer(
        manager,
        unix_socket=config.api.unix_socket,
        http_listen=config.api.http_listen,
    )
    try:
        listeners = await server.start()
    except BaseException:
        await manager.stop()
        raise
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    print(json.dumps({"ok": True, "listening": listeners, "config": to_mapping(config)},
                     indent=2), flush=True)
    try:
        await stop.wait()
    finally:
        await server.stop()
        await manager.stop()
    return {"ok": True, "stopped": True}


async def _request_command(args: argparse.Namespace, method: str, path: str,
                           body: object = None) -> dict[str, Any]:
    socket_path, url = _client_target(args)
    async with ApiClient(socket_path, url) as client:
        return await client.request(method, path, body)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="omniremote", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    def connection_flags(target: argparse.ArgumentParser) -> None:
        target.add_argument("--socket", default=None,
                            help=f"Unix socket (default: {DEFAULT_SOCKET})")
        target.add_argument("--url", default=None, help="HTTP base URL, e.g. http://127.0.0.1:8787")

    serve = sub.add_parser("serve", help="Run the engine and control API")
    serve.add_argument("--config", required=True)
    serve.add_argument("--http", default=None, help="Override api.http_listen")
    serve.add_argument("--unix-socket", default=None, help="Override api.unix_socket")
    serve.add_argument("--no-unix", action="store_true")

    for name in ("health", "devices"):
        command = sub.add_parser(name)
        connection_flags(command)

    device = sub.add_parser("device")
    device.add_argument("device_id")
    connection_flags(device)

    power = sub.add_parser("power")
    power.add_argument("device_id")
    power.add_argument("target", choices=("on", "off"))
    connection_flags(power)

    press = sub.add_parser("press", aliases=["keys"])
    press.add_argument("device_id")
    press.add_argument("keys", nargs="+")
    press.add_argument("--hold-ms", type=int, default=80)
    press.add_argument("--repeats", type=int, default=1)
    press.add_argument("--delay-ms", type=int, default=400)
    connection_flags(press)

    pairing = sub.add_parser("pair-window", help="Temporarily allow secure pairing")
    pairing.add_argument("--seconds", type=int, default=120)
    connection_flags(pairing)

    migrate = sub.add_parser("migrate-legacy", help="Copy legacy Bumble keys privately")
    migrate.add_argument("--source", required=True)
    migrate.add_argument("--target", required=True)
    migrate.add_argument("--force", action="store_true")
    migrate.add_argument("--dry-run", action="store_true")
    return parser


async def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "serve":
        return await _serve(args)
    if args.command == "health":
        return await _request_command(args, "GET", "/v1/health")
    if args.command == "devices":
        return await _request_command(args, "GET", "/v1/devices")
    if args.command == "device":
        return await _request_command(args, "GET", f"/v1/devices/{args.device_id}")
    if args.command == "power":
        return await _request_command(
            args, "POST", f"/v1/devices/{args.device_id}/power", {"target": args.target}
        )
    if args.command in ("press", "keys"):
        return await _request_command(
            args,
            "POST",
            f"/v1/devices/{args.device_id}/keys",
            {
                "keys": args.keys,
                "hold_ms": args.hold_ms,
                "repeats": args.repeats,
                "delay_ms": args.delay_ms,
            },
        )
    if args.command == "pair-window":
        return await _request_command(
            args, "POST", "/v1/ble/pairing-window", {"seconds": args.seconds}
        )
    if args.command == "migrate-legacy":
        return migrate_legacy(
            args.source, args.target, force=args.force, dry_run=args.dry_run
        )
    raise ConfigError(f"Unknown command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(_dispatch(args))
    except OmniRemoteError as error:
        result = {"ok": False, "error": error.as_dict()}
    except (OSError, ValueError) as error:
        result = {"ok": False, "error": {"code": "cli_error", "message": str(error)}}
    except KeyboardInterrupt:
        result = {"ok": True, "interrupted": True}
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
