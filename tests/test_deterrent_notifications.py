"""Behavioural regression for automatic deterrent-light notifications.

Compile the real controller method without importing Home Assistant, matching
the pattern used for real siren service tests in this repository.
"""
import ast
import asyncio
import logging
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from custom_components.adaptive_alarm.engine.light_expiry import (
    LIGHT_ACK_TIMEOUT, LightLease, PendingLight, confirm_transition, may_turn_off,
)
from custom_components.adaptive_alarm.engine.runtime import Phase

UPDATED = datetime(2026, 11, 1, tzinfo=timezone.utc)


class FakeServices:
    def __init__(self, fail=()):
        self.calls = []
        self.fail = set(fail)

    async def async_call(self, domain, service, data, *, blocking):
        entity = data["entity_id"]
        self.calls.append((domain, service, entity))
        if entity in self.fail:
            raise RuntimeError("Simulated device error")


class FakeStore:
    def __init__(self):
        self.saved = []

    async def async_save(self, value):
        self.saved.append(value)


class FakeController:
    def __init__(self, lights, *, fail=()):
        self._guard = asyncio.Lock()
        self._light_pending = {}
        self._light_leases = {
            light: LightLease(light, UPDATED.isoformat(), 0, "episode-1")
            for light in lights
        }
        self.machine = SimpleNamespace(
            phase=Phase.ARMED_AWAY,
            deterrent_hold_after_trigger=False,
            session=SimpleNamespace(identifier="episode-1"),
        )
        self.deterrent_off_delay = 60
        self._light_store = FakeStore()
        self.states = {
            light: SimpleNamespace(state="on", last_updated=UPDATED)
            for light in lights
        }
        self.hass = SimpleNamespace(
            states=SimpleNamespace(get=lambda light: self.states.get(light)),
            services=FakeServices(fail),
        )
        self.events = []
        self.messages = []

    def _events(self, events):
        self.events.extend(events)

    async def _notify_text(self, message):
        self.messages.append(message)


def load_expiry_method():
    return load_light_method("_expire_deterrent_lights")


def load_light_method(name, clock=time):
    source = (Path(__file__).resolve().parents[1] /
              "custom_components/adaptive_alarm/controller.py").read_text()
    controller = next(
        node for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef) and node.name == "AdaptiveAlarmController"
    )
    method = next(
        node for node in controller.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == name
    )
    module = ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[]))
    namespace = {
        "asyncio": asyncio,
        "Phase": Phase,
        "time": clock,
        "may_turn_off": may_turn_off,
        "PendingLight": PendingLight,
        "LIGHT_ACK_TIMEOUT": LIGHT_ACK_TIMEOUT,
        "confirm_transition": confirm_transition,
        "Any": object,
        "_LOGGER": logging.getLogger(__name__),
    }
    exec(compile(module, "<real-light-expiry-method>", "exec"), namespace)
    return namespace[name]


class DeterrentNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.expire = load_expiry_method()

    async def test_successfully_switching_off_multiple_lights_is_silent(self):
        lights = ["light.portico", "light.ingresso", "light.giardino"]
        controller = FakeController(lights)
        await self.expire(controller)
        self.assertCountEqual(
            controller.hass.services.calls,
            [("light", "turn_off", light) for light in lights],
        )
        self.assertEqual(controller.messages, [])
        self.assertCountEqual(
            controller.events,
            [{"type": "deterrent_light_off_requested", "light": light}
             for light in lights],
        )
        self.assertEqual(controller._light_leases, {})
        self.assertEqual(controller._light_store.saved[-1], {"leases": []})

    async def test_failed_off_warns_but_successful_off_does_not(self):
        controller = FakeController(
            ["light.portico", "light.ingresso"], fail=["light.ingresso"],
        )
        await self.expire(controller)
        self.assertEqual(len(controller.messages), 1)
        self.assertIn("FALLITA", controller.messages[0])
        self.assertIn("light.ingresso", controller.messages[0])
        self.assertIn(
            {"type": "deterrent_light_off_requested", "light": "light.portico"},
            controller.events,
        )
        self.assertIn(
            {"type": "deterrent_light_off_failed", "light": "light.ingresso"},
            controller.events,
        )

    async def test_trigger_waiting_for_lock_prevents_next_light_off(self):
        controller = FakeController(["light.portico", "light.ingresso"])
        original = controller.hass.services.async_call
        tasks = []
        async def trigger():
            async with controller._guard:
                controller.machine.phase = Phase.TRIGGERED
        async def service(*args, **kwargs):
            await original(*args, **kwargs)
            tasks.append(asyncio.create_task(trigger()))
            # Put the state transition in the lock queue before returning.
            await asyncio.sleep(0)
        controller.hass.services.async_call = service
        await self.expire(controller)
        await asyncio.gather(*tasks)
        self.assertEqual(len(controller.hass.services.calls), 1)
        self.assertIn("light.ingresso", controller._light_leases)

    async def test_modified_light_skips_off_and_warns(self):
        controller = FakeController(["light.portico"])
        controller.states["light.portico"].last_updated = UPDATED + timedelta(seconds=5)
        await self.expire(controller)
        self.assertEqual(controller.hass.services.calls, [])
        self.assertEqual(len(controller.messages), 1)
        self.assertIn("NON eseguito", controller.messages[0])
        self.assertEqual(controller.events[0]["type"], "deterrent_light_off_skipped")

    async def test_unconfirmed_activation_keeps_critical_warning(self):
        controller = FakeController([])
        controller._light_pending["light.portico"] = PendingLight(
            entity_id="light.portico",
            baseline_updated=UPDATED.isoformat(),
            ack_deadline=0,
            off_deadline=0,
            episode="episode-1",
        )
        await self.expire(controller)
        self.assertEqual(len(controller.messages), 1)
        self.assertIn("nessuna conferma", controller.messages[0])
        self.assertEqual(
            controller.events[0]["type"], "deterrent_light_tracking_unconfirmed",
        )

    async def test_does_not_switch_off_while_alarm_holds_lights(self):
        controller = FakeController(["light.portico"])
        controller.machine.deterrent_hold_after_trigger = True
        await self.expire(controller)
        self.assertEqual(controller.hass.services.calls, [])
        self.assertEqual(controller.messages, [])



class RepeatedDeterrentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 100.0
        clock = SimpleNamespace(time=lambda: self.now)
        self.request = load_light_method("_request_deterrent_lights", clock)
        self.expire = load_light_method("_expire_deterrent_lights", clock)
        self.light = "light.portico"
        self.contact = "binary_sensor.window"
        self.source = "event.vibration"
        self.prealert = [{
            "type": "vibration_prealert", "zone": self.source,
            "protected_contact": self.contact,
        }]
        self.ctrl = FakeController([])
        c = self.ctrl
        c.deterrent_enabled = True
        c.deterrent_auto_off = True
        c.deterrent_lights = [self.light]
        c.vibration_zone_map = {self.source: self.contact}
        c.machine.deterrent_requested = False
        c.machine.session.protected_zones = {self.contact}
        c.machine.snapshot = lambda: {"deterrent_requested": c.machine.deterrent_requested}
        c._store = FakeStore()
        c.states[self.light] = SimpleNamespace(state="off", last_updated=UPDATED)
        c.hass.states.is_state = lambda entity, value: (
            entity in c.states and c.states[entity].state == value
        )
        self.ack = True
        original = c.hass.services.async_call

        async def service(domain, action, data, *, blocking):
            await original(domain, action, data, blocking=blocking)
            if self.ack:
                c.states[data["entity_id"]] = SimpleNamespace(
                    state="on" if action == "turn_on" else "off",
                    last_updated=UPDATED + timedelta(seconds=self.now),
                )
        c.hass.services.async_call = service

    async def test_prealert_auto_off_then_new_prealert_in_same_session(self):
        c = self.ctrl
        await self.request(c, self.prealert)
        self.assertTrue(c.machine.deterrent_requested)
        self.assertEqual(c._light_leases[self.light].deadline, 160)
        self.now = 161
        await self.expire(c)
        self.assertEqual(c.states[self.light].state, "off")
        self.assertEqual(c._light_leases, {})
        self.now = 180
        await self.request(c, self.prealert)
        self.assertEqual(c._light_leases[self.light].deadline, 240)
        self.assertEqual(c.machine.session.identifier, "episode-1")
        self.now = 220
        await self.expire(c)
        self.assertEqual(c.states[self.light].state, "on")
        self.now = 241
        await self.expire(c)
        self.assertEqual(c.hass.services.calls, [
            ("light", "turn_on", self.light), ("light", "turn_off", self.light),
            ("light", "turn_on", self.light), ("light", "turn_off", self.light),
        ])
        self.assertEqual(c.messages, [])

    async def test_already_on_does_not_extend_deadline_or_send_on_again(self):
        c = self.ctrl
        await self.request(c, self.prealert)
        lease = c._light_leases[self.light]
        self.now = 130
        await self.request(c, self.prealert)
        self.assertIs(c._light_leases[self.light], lease)
        self.assertEqual(len(c.hass.services.calls), 1)

    async def test_pending_confirmation_deduplicates_new_prealert(self):
        c = self.ctrl
        self.ack = False
        await asyncio.gather(self.request(c, self.prealert), self.request(c, self.prealert))
        self.assertEqual(len(c.hass.services.calls), 1)
        self.assertIn(self.light, c._light_pending)

    async def test_legacy_marker_does_not_block_genuine_prealert(self):
        c = self.ctrl
        c.machine.deterrent_requested = True
        await self.request(c, self.prealert)
        self.assertEqual(c.states[self.light].state, "on")

    async def test_manually_switched_off_light_gets_new_deadline(self):
        c = self.ctrl
        await self.request(c, self.prealert)
        self.now = 120
        c.states[self.light] = SimpleNamespace(
            state="off", last_updated=UPDATED + timedelta(seconds=115),
        )
        await self.request(c, self.prealert)
        self.assertEqual(c._light_leases[self.light].deadline, 180)
        self.now = 161
        await self.expire(c)
        self.assertEqual(c.states[self.light].state, "on")

    async def test_preexisting_on_light_is_not_claimed_or_switched_off(self):
        c = self.ctrl
        c.states[self.light].state = "on"
        await self.request(c, self.prealert)
        self.now = 200
        await self.expire(c)
        self.assertEqual(c.hass.services.calls, [])
        self.assertEqual(c._light_leases, {})

    async def test_trigger_hold_prevents_auto_off_in_second_cycle(self):
        c = self.ctrl
        await self.request(c, self.prealert)
        self.now = 161
        await self.expire(c)
        self.now = 180
        await self.request(c, self.prealert)
        c.machine.deterrent_hold_after_trigger = True
        self.now = 250
        await self.expire(c)
        self.assertEqual(c.states[self.light].state, "on")
        self.assertEqual(len(c.hass.services.calls), 3)

    async def test_no_auto_off_still_allows_later_prealert(self):
        c = self.ctrl
        c.deterrent_auto_off = False
        await self.request(c, self.prealert)
        c.states[self.light].state = "off"
        self.now = 200
        await self.request(c, self.prealert)
        self.assertEqual(len(c.hass.services.calls), 2)
        self.assertEqual(c._light_leases, {})

    async def test_unprotected_or_disarmed_prealerts_do_not_turn_on(self):
        c = self.ctrl
        c.machine.session.protected_zones = set()
        await self.request(c, self.prealert)
        c.machine.session.protected_zones = {self.contact}
        c.machine.phase = Phase.DISARMED
        await self.request(c, self.prealert)
        self.assertEqual(c.hass.services.calls, [])


if __name__ == "__main__":
    unittest.main()
