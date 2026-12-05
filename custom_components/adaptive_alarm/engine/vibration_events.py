"""Normalize binary and timestamp-based vibration entities (no HA dependency)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

DEFAULT_EVENT_TYPES = ("movement", "shake", "triple_strike")
# HA timestamps the occurrence itself, not just the subsequent state write.
# Use the bus event time rather than task execution time to tolerate queueing.
MAX_EVENT_WRITE_DELAY = 2.0


def parse_event_types(value: str) -> list[str]:
    """Parse optional comma-separated action types; blank uses vibration defaults."""
    return list(dict.fromkeys(part.strip() for part in value.split(",") if part.strip())) or list(DEFAULT_EVENT_TYPES)


def event_types_for_link(link: dict[str, Any]) -> frozenset[str]:
    """Read persisted filters, falling back only when the field is absent."""
    types = link.get("event_types", DEFAULT_EVENT_TYPES)
    if not isinstance(types, (list, tuple)) or not types or any(
        not isinstance(item, str) or not item.strip() for item in types
    ):
        raise ValueError("Invalid vibration event types")
    return frozenset(types)


def _timestamp(state: Any) -> float | None:
    raw = getattr(state, "state", None)
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
        if value.tzinfo is None:
            return None
        return value.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


class VibrationEventTracker:
    """Track event timestamps across availability changes within this runtime."""

    def __init__(self) -> None:
        self._last: dict[str, float] = {}

    def remember(self, source: str, state: Any) -> None:
        timestamp = _timestamp(state)
        if timestamp is not None and timestamp > self._last.get(source, float("-inf")):
            self._last[source] = timestamp

    def accepts(
        self, source: str, old_state: Any, new_state: Any,
        *, fired_at: datetime | None = None,
        allowed_types: frozenset[str] = frozenset(DEFAULT_EVENT_TYPES),
    ) -> bool:
        if source.startswith("binary_sensor."):
            return (
                getattr(old_state, "state", None) == "off"
                and getattr(new_state, "state", None) == "on"
            )
        if not source.startswith("event."):
            return False
        self.remember(source, old_state)
        timestamp = _timestamp(new_state)
        if timestamp is None or timestamp <= self._last.get(source, float("-inf")):
            return False
        # Ignore entity creation/restoration, attribute-only updates, replays,
        # out-of-order reports and stale timestamps on reconnection.
        self.remember(source, new_state)
        if old_state is None or fired_at is None or fired_at.tzinfo is None:
            return False
        if not 0 <= fired_at.timestamp() - timestamp <= MAX_EVENT_WRITE_DELAY:
            return False
        action = getattr(new_state, "attributes", {}).get("event_type")
        return isinstance(action, str) and action in allowed_types
