"""Binary and event vibration input regression tests."""

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from custom_components.adaptive_alarm.engine.vibration_events import (
    DEFAULT_EVENT_TYPES, VibrationEventTracker, event_types_for_link, parse_event_types,
)

BASE = datetime(2026, 12, 5, 16, 2, 23, 875000, tzinfo=timezone.utc)
SOURCE = "event.vibrazione_bagno_action"


def state(value, action="movement"):
    return SimpleNamespace(state=value, attributes={"event_type": action})


def occurrence(seconds=0, action="movement"):
    return state((BASE + timedelta(seconds=seconds)).isoformat(), action)


class VibrationEventTests(unittest.TestCase):
    def setUp(self):
        self.tracker = VibrationEventTracker()

    def hit(self, old, new, seconds=0, **kwargs):
        return self.tracker.accepts(
            SOURCE, old, new, fired_at=BASE + timedelta(seconds=seconds, milliseconds=20),
            **kwargs,
        )

    def test_binary_rising_edge_only(self):
        source = "binary_sensor.vibration"
        self.assertTrue(self.tracker.accepts(source, state("off"), state("on")))
        for old, new in (("on", "on"), ("on", "off"), ("unavailable", "on")):
            self.assertFalse(self.tracker.accepts(source, state(old), state(new)))

    def test_same_action_with_new_timestamp_counts_twice(self):
        self.assertTrue(self.hit(state("unknown"), occurrence()))
        self.assertTrue(self.hit(occurrence(), occurrence(5), 5))

    def test_all_t1_actions_count_once_each(self):
        self.assertTrue(self.hit(state("unknown"), occurrence(0, "shake")))
        self.assertTrue(self.hit(occurrence(0, "shake"), occurrence(5, "triple_strike"), 5))
        self.assertTrue(self.hit(occurrence(5, "triple_strike"), occurrence(10), 10))

    def test_attribute_update_does_not_count(self):
        self.assertFalse(self.hit(occurrence(), occurrence(0, "shake")))

    def test_reconnect_cannot_replay_seen_timestamp(self):
        self.assertTrue(self.hit(state("unknown"), occurrence()))
        self.assertFalse(self.hit(state("unavailable"), occurrence()))
        self.assertTrue(self.hit(state("unavailable"), occurrence(5), 5))

    def test_restore_and_stale_or_future_timestamp_ignored(self):
        self.assertFalse(self.hit(None, occurrence()))
        self.assertFalse(self.hit(state("unavailable"), occurrence(5), 20))
        self.assertFalse(self.hit(state("unknown"), occurrence(30), 25))

    def test_seeded_timestamp_is_not_new(self):
        self.tracker.remember(SOURCE, occurrence())
        self.assertFalse(self.hit(state("unknown"), occurrence()))

    def test_filter_and_custom_type(self):
        allowed = frozenset({"shake"})
        self.assertFalse(self.hit(state("unknown"), occurrence(), allowed_types=allowed))
        self.assertTrue(self.hit(occurrence(), occurrence(5, "shake"), 5, allowed_types=allowed))
        self.assertFalse(self.hit(occurrence(5), occurrence(10, "other"), 10))
        self.assertTrue(self.hit(occurrence(10), occurrence(15, "custom"), 15,
                                 allowed_types=frozenset({"custom"})))

    def test_invalid_states(self):
        for value in ("unknown", "unavailable", "on", "invalid", "2026-12-05T16:02:23"):
            self.assertFalse(self.hit(state("unknown"), state(value)))

    def test_filters_parse_and_read(self):
        self.assertEqual(parse_event_types(""), list(DEFAULT_EVENT_TYPES))
        self.assertEqual(parse_event_types("shake, movement, shake"), ["shake", "movement"])
        self.assertEqual(event_types_for_link({}), frozenset(DEFAULT_EVENT_TYPES))
        self.assertEqual(event_types_for_link({"event_types": ["shake"]}), frozenset({"shake"}))
        for bad in ([], "shake", [None]):
            with self.assertRaises(ValueError):
                event_types_for_link({"event_types": bad})
