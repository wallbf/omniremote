"""aiohttp server exposing the same JSON API over TCP and a Unix socket."""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path
import socket
import stat

from aiohttp import web

from ..errors import ConfigError, OmniRemoteError, ValidationError
from ..manager import DeviceManager
from .protocol import error_payload, parse_keys_body, parse_pairing_body, parse_power_body


def _json(value: object, status: int = 200) -> web.Response:
    return web.json_response(value, status=status)


class ApiServer:
    def __init__(
        self,
        manager: DeviceManager,
        *,
        unix_socket: str | None = None,
        http_listen: str | None = None,
    ) -> None:
        self.manager = manager
        self.unix_socket = unix_socket or None
        self.http_listen = http_listen or None
        self.runner: web.AppRunner | None = None
        self.sites: list[web.BaseSite] = []
        self.bound_http: tuple[str, int] | None = None

    def _app(self) -> web.Application:
        @web.middleware
        async def errors(request: web.Request, handler):
            return await self._handle_error(request, handler)

        app = web.Application(middlewares=[errors])
        app.router.add_get("/v1/health", self._health)
        app.router.add_get("/v1/devices", self._devices)
        app.router.add_get("/v1/devices/{device_id}", self._device)
        app.router.add_post("/v1/devices/{device_id}/power", self._power)
        app.router.add_post("/v1/devices/{device_id}/keys", self._keys)
        app.router.add_post("/v1/ble/pairing-window", self._pairing_window)
        return app

    async def _handle_error(self, request: web.Request, handler):
        try:
            return await handler(request)
        except OmniRemoteError as error:
            return _json(error_payload(error), error.http_status)
        except (ValueError, TypeError) as error:
            wrapped = ValidationError(str(error))
            return _json(error_payload(wrapped), wrapped.http_status)
        except web.HTTPException as error:
            if request.path.startswith("/v1/"):
                wrapped = OmniRemoteError(error.reason or "HTTP error")
                wrapped.http_status = error.status
                wrapped.code = "http_error"
                return _json(error_payload(wrapped), error.status)
            raise
        except Exception:  # noqa: BLE001 - never expose vendor internals
            wrapped = OmniRemoteError("Internal server error")
            return _json(error_payload(wrapped), 500)

    async def _json_body(self, request: web.Request) -> object:
        try:
            return await request.json()
        except ValueError:
            raise ValidationError("Request body must be valid JSON") from None

    async def _health(self, request: web.Request) -> web.Response:
        return _json(self.manager.health())

    async def _devices(self, request: web.Request) -> web.Response:
        devices = await self.manager.list_devices(refresh=True)
        return _json({"ok": True, "devices": devices})

    async def _device(self, request: web.Request) -> web.Response:
        device = await self.manager.refresh(request.match_info["device_id"])
        return _json({"ok": True, "device": device})

    async def _power(self, request: web.Request) -> web.Response:
        target = parse_power_body(await self._json_body(request))
        device = await self.manager.power(request.match_info["device_id"], target)
        return _json({"ok": True, "device": device})

    async def _keys(self, request: web.Request) -> web.Response:
        parsed = parse_keys_body(await self._json_body(request))
        result = await self.manager.send_keys(
            request.match_info["device_id"],
            parsed["keys"],
            hold_ms=parsed["hold_ms"],
            repeats=parsed["repeats"],
            delay_ms=parsed["delay_ms"],
        )
        return _json({"ok": True, **result})

    async def _pairing_window(self, request: web.Request) -> web.Response:
        seconds = parse_pairing_body(await self._json_body(request))
        return _json(self.manager.pairing_window(seconds))

    async def start(self) -> dict[str, object]:
        if not self.unix_socket and not self.http_listen:
            raise ConfigError("At least one of api.unix_socket or api.http_listen is required")
        app = self._app()
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        try:
            if self.http_listen:
                from ..config import parse_listen

                host, port = parse_listen(self.http_listen)
                site = web.TCPSite(self.runner, host, port)
                await site.start()
                server = getattr(site, "_server", None)
                actual_port = port
                if server is not None and server.sockets:
                    actual_port = server.sockets[0].getsockname()[1]
                self.bound_http = (host, actual_port)
                self.sites.append(site)
            if self.unix_socket:
                await self._start_unix(self.runner)
        except BaseException:
            await self.stop()
            raise
        return {
            "unix_socket": self.unix_socket,
            "http": (
                {"host": self.bound_http[0], "port": self.bound_http[1]}
                if self.bound_http
                else None
            ),
        }

    async def _start_unix(self, runner: web.AppRunner) -> None:
        path = Path(self.unix_socket)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() or path.is_symlink():
            mode = path.lstat().st_mode
            if not stat.S_ISSOCK(mode):
                raise ConfigError("Control socket path contains a non-socket file")
            path.unlink()
        site = web.UnixSite(runner, str(path))
        await site.start()
        if os.name == "posix":
            os.chmod(path, 0o600)
        self.sites.append(site)

    async def stop(self) -> None:
        for site in self.sites:
            with contextlib.suppress(Exception):
                await site.stop()
        self.sites.clear()
        if self.runner is not None:
            with contextlib.suppress(Exception):
                await self.runner.cleanup()
            self.runner = None
        if self.unix_socket:
            with contextlib.suppress(OSError):
                Path(self.unix_socket).unlink()
        self.bound_http = None

    async def serve_forever(self, stop_event: asyncio.Event) -> None:
        await self.start()
        try:
            await stop_event.wait()
        finally:
            await self.stop()
