"""The status rule for a unit that wraps one HTTP request.

Rationale: ADR-0008.
"""

from __future__ import annotations

from typing import Any

__all__ = ["note_status"]


def note_status(w: Any, code: int | None) -> None:
    """Record a request's response status on its unit, failing the unit on a server error.

    A handler that raised is already recorded by the unit itself; this covers an error turned into
    a response with nothing raised. A 4xx is a refused request, not a failure of the service, so
    it only lands as `http.status`.

    Args:
        w: The unit (`Work`).
        code: The response status, or None when no response started.
    """
    w.note(**{"http.status": code})
    if code is not None and code >= 500:
        w.fail(f"HTTP {code}")
