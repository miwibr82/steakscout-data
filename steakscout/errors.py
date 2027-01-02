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
