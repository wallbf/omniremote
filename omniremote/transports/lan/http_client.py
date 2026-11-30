"""Small aiohttp JSON client with precise refusal/timeout classification."""

from __future__ import annotations

import asyncio
import errno
from typing import Any

from ...errors import OmniRemoteError


class LanError(OmniRemoteError):
    code = "lan_error"
    http_status = 503


class LanRefused(LanError):
    """The peer actively refused the TCP connection (ECONNREFUSED/RST)."""

    code = "lan_refused"


class LanUnavailable(LanError):
    """Timeout, DNS, malformed response or another non-refusal failure."""

    code = "lan_unavailable"


def _is_refused(error: BaseException) -> bool:
    if isinstance(error, (TimeoutError, ConnectionResetError)):
        return False
    if isinstance(error, ConnectionRefusedError):
        return True
    if getattr(error, "errno", None) == errno.ECONNREFUSED:
        return True
    return getattr(error, "winerror", None) in (1225, 10061)


class LanHttpClient:
    def __init__(self, timeout: float = 2.0, *, session: Any = None) -> None:
        self.timeout = timeout
        self._session = session
        self._owns_session = session is None

    def _get_session(self) -> Any:
        if self._session is None:
            import aiohttp

            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout)
            )
        return self._session

    async def get_json(self, url: str) -> Any:
        import aiohttp

        session = self._get_session()
        try:
            async with session.get(url) as response:
                response.raise_for_status()
                return await response.json(content_type=None)
        except aiohttp.ClientConnectorError as error:
            if _is_refused(error.os_error):
                raise LanRefused("LAN connection refused") from error
            raise LanUnavailable(
                f"LAN connection failed: {getattr(error.os_error, 'strerror', None) or 'unknown'}"
            ) from error
        except asyncio.TimeoutError as error:
            raise LanUnavailable("LAN request timed out") from error
        except (aiohttp.ClientError, OSError, ValueError) as error:
            if isinstance(error, OSError) and _is_refused(error):
                raise LanRefused("LAN connection refused") from error
            raise LanUnavailable(f"LAN unavailable ({type(error).__name__})") from error

    async def close(self) -> None:
        if self._session is not None and self._owns_session:
            await self._session.close()
        self._session = None
