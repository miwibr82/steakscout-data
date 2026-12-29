from __future__ import annotations


class SteakScoutError(Exception):
    """Base error for expected pipeline failures."""


class OfflineNetworkError(SteakScoutError):
    """Raised when network access is attempted while offline."""
