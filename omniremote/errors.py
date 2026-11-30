"""Domain errors shared by the engine, API and CLI."""

from __future__ import annotations


class OmniRemoteError(Exception):
    """Base class for expected, user-facing failures."""

    code = "omniremote_error"
    http_status = 500

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


class ConfigError(OmniRemoteError):
    code = "invalid_config"
    http_status = 400


class ValidationError(OmniRemoteError):
    code = "invalid_request"
    http_status = 400


class UnknownDevice(OmniRemoteError):
    code = "unknown_device"
    http_status = 404


class UnknownKey(OmniRemoteError):
    code = "unknown_key"
    http_status = 422


class PowerBusy(OmniRemoteError):
    code = "power_busy"
    http_status = 409


class UnknownPowerState(OmniRemoteError):
    code = "unknown_power_state"
    http_status = 409


class StandbyRejected(OmniRemoteError):
    code = "device_in_standby"
    http_status = 409


class PowerEndpointRequired(OmniRemoteError):
    code = "use_power_endpoint"
    http_status = 409


class TransportUnavailable(OmniRemoteError):
    code = "transport_unavailable"
    http_status = 503


class PairingWindowUnsupported(OmniRemoteError):
    code = "pairing_window_unsupported"
    http_status = 400


class PowerTransitionFailed(OmniRemoteError):
    code = "power_transition_failed"
    http_status = 504
