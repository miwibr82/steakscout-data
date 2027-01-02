from __future__ import annotations


class SteakScoutError(Exception):
    """Base error for expected pipeline failures."""


class OfflineNetworkError(SteakScoutError):
    """Raised when network access is attempted while offline."""


class DnsFailure(SteakScoutError):
    """The host name could not be resolved."""


class TlsFailure(SteakScoutError):
    """A TLS/SSL handshake or certificate failure occurred."""


class RequestTimeout(SteakScoutError):
    """A request exceeded its time budget."""


def exception_for_fixture_error(error: str) -> Exception:
    """Build a deterministic transport/render exception from an offline fixture."""
    lowered = error.strip().lower()
    if "dns" in lowered or "resolve" in lowered or "host" in lowered:
        return DnsFailure(error)
    if "tls" in lowered or "ssl" in lowered or "cert" in lowered:
        return TlsFailure(error)
    if "timeout" in lowered or "timed out" in lowered:
        return RequestTimeout(error)
    if "reset" in lowered or "connection" in lowered:
        return ConnectionResetError(error)
    return SteakScoutError(error)
