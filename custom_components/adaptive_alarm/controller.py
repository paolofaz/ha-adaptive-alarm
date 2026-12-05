"""Home Assistant adapter for a serialized, dry-run alarm machine.

This module invokes only opted-in light.turn_on / safe light.turn_off and
explicitly selected Home Assistant notify actions. Sirens, locks, switches, RF
and MQTT have no actuator path.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import (
    CONF_ARMING_DELAY, CONF_ENTRY_CONTACT, CONF_ENTRY_LOCK,
    CONF_EXTRA_CONTACTS,
    CONF_SHUTTER_BATH, CONF_SHUTTER_LIVING, CONF_STORM_SENSOR,
    CONF_VIBRATION_DEBOUNCE, CONF_VIBRATION_PROFILE,
    CONF_VIBRATION_WINDOW, CONF_VIBRATION_THRESHOLD, DEFAULT_VIBRATION_THRESHOLD,
    CONF_DETERRENT_ENABLED, CONF_DETERRENT_LIGHTS,
    CONF_DETERRENT_AUTO_OFF, CONF_DETERRENT_OFF_DELAY, DEFAULT_DETERRENT_OFF_DELAY,
    CONF_NOTIFY_ENABLED, CONF_NOTIFY_ENTITIES, CONF_NOTIFY_SERVICES,
    CONF_NOTIFY_ON_ARMED, CONF_NOTIFY_ON_DISARMED, CONF_NOTIFY_ON_TRIGGERED,
    CONF_NOTIFY_ON_REJECTED, CONF_NOTIFY_ON_PREALERT, CONF_NOTIFY_ON_FAULT,
    CONF_TRIGGER_DURATION, DEFAULT_TRIGGER_DURATION,
    CONF_SIREN_OUTPUT_ENABLED,
    CONF_WINDOW_BATH, CONF_WINDOW_LIVING,
    VIBRATION_ASSIGNMENTS,
    DEFAULT_ARMING_DELAY, DEFAULT_VIBRATION_DEBOUNCE,
    DEFAULT_VIBRATION_PROFILE, DEFAULT_VIBRATION_WINDOW, DOMAIN, EVENT_ADAPTIVE_ALARM,
)
from .engine import ZoneState, evaluate_eligibility
from .engine.model import contact_state_from_raw
from .engine.configurable import rules_for_config
from .engine.runtime import AlarmMachine, Phase
from .engine.presentation import (
    prealert_text, trigger_text, fault_text, arm_rejected_text, armed_text,
)
from .engine.diagnostic_notices import DiagnosticNoticeGate
from .engine.light_expiry import (
    LIGHT_ACK_TIMEOUT, LightLease, PendingLight, confirm_transition, may_turn_off,
)
from .notifications import async_send_notification, validate_targets
from .engine.vibration_links import validated_vibration_links
from .engine.vibration_events import VibrationEventTracker, event_types_for_link
from .engine.siren_output import validate_real_siren

_LOGGER = logging.getLogger(__name__)


def _contact_state(state: Any) -> ZoneState:
    """Binary contact: off=closed, on=open; missing/unknown always unsafe."""
    return contact_state_from_raw(getattr(state, "state", None))


class AdaptiveAlarmController:
    """Single writer with a persistent session and one event subscriber."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        d = entry.data
        self.paths = rules_for_config(d, entry.options)
        self.lock_entity = self.paths.lock
        self.siren_entity = self.paths.siren
        self.siren_output_enabled = (
            entry.options.get(CONF_SIREN_OUTPUT_ENABLED) is True
        )
        if self.siren_output_enabled:
            validate_real_siren(self.siren_entity)
        self._siren_on_retry_after = 0.0
        self._siren_on_pending = False
        self._siren_off_retry_after = 0.0
        # OFF retries begin only on explicit disarm or trigger timeout.
        self._siren_off_pending = False
        self.siren_last_error: str | None = None
        self._siren_reported_failures: set[str] = set()
        self.deterrent_enabled = entry.options.get(CONF_DETERRENT_ENABLED) is True
        self.deterrent_lights = tuple(entry.options.get(CONF_DETERRENT_LIGHTS, []))
        if any(
            not isinstance(light, str) or not light.startswith("light.")
            for light in self.deterrent_lights
        ):
            raise ValueError("Deterrent output must be light entities only")

        self.deterrent_auto_off = entry.options.get(CONF_DETERRENT_AUTO_OFF) is True
        self.deterrent_off_delay = int(entry.options.get(
            CONF_DETERRENT_OFF_DELAY, DEFAULT_DETERRENT_OFF_DELAY
        ))
        if not 15 <= self.deterrent_off_delay <= 3600:
            raise ValueError("Invalid light-off delay")
        self.notify_enabled = entry.options.get(CONF_NOTIFY_ENABLED) is True
        self.notify_entities, self.notify_services = validate_targets(
            entry.options.get(CONF_NOTIFY_ENTITIES, []),
            entry.options.get(CONF_NOTIFY_SERVICES, []),
        )

        self.notify_events = {
            "armed": entry.options.get(CONF_NOTIFY_ON_ARMED, False) is True,
            "disarmed": entry.options.get(CONF_NOTIFY_ON_DISARMED, False) is True,
            "triggered": entry.options.get(CONF_NOTIFY_ON_TRIGGERED, True) is True,
            "arm_rejected": entry.options.get(CONF_NOTIFY_ON_REJECTED, True) is True,
            "vibration_prealert": entry.options.get(CONF_NOTIFY_ON_PREALERT, True) is True,
            "zone_fault": entry.options.get(CONF_NOTIFY_ON_FAULT, True) is True,
        }
        self.trigger_duration = int(entry.options.get(
            CONF_TRIGGER_DURATION, DEFAULT_TRIGGER_DURATION
        ))
        if not 30 <= self.trigger_duration <= 3600:
            raise ValueError("Invalid trigger duration")
        self.zones = self.paths.known_contacts
        if "vibration_links" in entry.options:
            links = (
                (v.get("sensor"), v.get("contact"))
                for v in entry.options["vibration_links"]
            )
        else:
            # Keep only old v0.3.1 explicit door/window link locations.
            links = (
                (entry.options[sensor_key], d[contact_key])
                for sensor_key, contact_key in VIBRATION_ASSIGNMENTS
                if entry.options.get(sensor_key) and d.get(contact_key)
            )
        self.vibration_zone_map = validated_vibration_links(links, self.zones)
        self.vibrations = frozenset(self.vibration_zone_map)
        self.vibration_event_types = {
            link["sensor"]: event_types_for_link(link)
            for link in entry.options.get("vibration_links", [])
            if link["sensor"].startswith("event.")
        }
        self._vibration_events = VibrationEventTracker()
        self.storm_entity = entry.options.get(CONF_STORM_SENSOR)
        self.machine = AlarmMachine(
            self.paths, self.zones, trigger_duration=self.trigger_duration
        )
        self._store: Store[dict[str, Any]] = Store(
            hass, 1, f"{DOMAIN}.{entry.entry_id}"
        )
        self._light_store: Store[dict[str, Any]] = Store(
            hass, 1, f"{DOMAIN}.{entry.entry_id}.deterrent_lights"
        )
        self._light_leases: dict[str, LightLease] = {}
        self._light_pending: dict[str, PendingLight] = {}
        self._guard = asyncio.Lock()
        self._tick_task: asyncio.Task | None = None
        self._remove_callbacks: list[Any] = []
        self._active_faults: set[str] = set()
        self._diagnostic_gate = DiagnosticNoticeGate(started_at=time.monotonic())
        self._startup_fault_reported = False
        self._unclaimed_lights: tuple[str, ...] = ()

    @property
    def signal(self) -> str:
        """Dispatcher update signal scoped to this config entry."""
        return f"{DOMAIN}_{self.entry.entry_id}_update"

    def _states(self) -> dict[str, ZoneState]:
        return {zone: _contact_state(self.hass.states.get(zone)) for zone in self.zones}

    def _friendly_name(self, entity_id: str) -> str:
        """Use HA's actual friendly name; keep the ID only as safe fallback."""
        if not entity_id:
            return "sconosciuto"
        state = self.hass.states.get(entity_id)
        if state is None:
            return entity_id
        friendly = state.attributes.get("friendly_name")
        return friendly if isinstance(friendly, str) and friendly.strip() else entity_id

    def _locked(self) -> bool:
        return not self.lock_entity or self.hass.states.is_state(self.lock_entity, "locked")

    @property
    def readiness(self):
        """Compute actual eligibility on every read; never trust a cached sensor."""
        return evaluate_eligibility(self.paths, self._states(), lock_locked=self._locked())

    def _events(self, events: list[dict[str, Any]]) -> None:
        for event in events:
            self.hass.bus.async_fire(
                EVENT_ADAPTIVE_ALARM, {"entry_id": self.entry.entry_id, **event}
            )
        async_dispatcher_send(self.hass, self.signal)

    async def _apply(self, change) -> list[dict[str, Any]]:
        """Commit critical state before publishing events."""
        async with self._guard:
            before = self.machine.snapshot()
            events = change()
            after = self.machine.snapshot()
            if before != after:
                await self._store.async_save(after)
            if events or before != after:
                self._events(events)
            return events

    async def _request_physical_siren(
        self, *, activate: bool = False, force: bool = False,
    ) -> None:
        """Operate siren on actual alarm events, never HA startup or unload.

        Explicit disarm or trigger expiry schedules an OFF retry. The
        Zigbee device independently limits physical sound duration.
        """
        if not self.siren_output_enabled or not self.siren_entity:
            return
        entity = self.siren_entity
        domain = entity.split(".", 1)[0]
        async with self._guard:
            phase = self.machine.phase
            if activate:
                if phase != Phase.TRIGGERED:
                    self._siren_on_pending = False
                    self._siren_on_retry_after = 0.0
                    return
                if self._siren_on_pending and time.time() < self._siren_on_retry_after:
                    return
                self._siren_off_pending = False
            else:
                if phase == Phase.TRIGGERED:
                    return
                self._siren_on_pending = False
                self._siren_on_retry_after = 0.0
                if force:
                    self._siren_off_pending = True
                if not self._siren_off_pending:
                    return
                if not force and self.hass.states.is_state(entity, "off"):
                    self._siren_off_pending = False
                    self._siren_off_retry_after = 0.0
                    self._siren_reported_failures.discard("off")
                    return
            now = time.time()
            if not activate and not force and now < self._siren_off_retry_after:
                return
            if not activate:
                self._siren_off_retry_after = now + 30
            service = "turn_on" if activate else "turn_off"
            sent = False
            try:
                state = self.hass.states.get(entity)
                if state is None or state.state in ("unknown", "unavailable"):
                    raise RuntimeError("Configured siren is unavailable")
                if not self.hass.services.has_service(domain, service):
                    raise RuntimeError("Siren service is unavailable")
                sent = True
                async with asyncio.timeout(5):
                    await self.hass.services.async_call(
                        domain, service, {},
                        target={"entity_id": entity}, blocking=True,
                    )
            except Exception as exc:
                _LOGGER.exception("Siren %s request failed: %s", service, entity)
                action = "on" if activate else "off"
                if activate:
                    # A preflight rejection cannot have actuated the siren.
                    # Do not replay a potentially delivered physical ON.
                    self._siren_on_pending = not sent
                    self._siren_on_retry_after = now + 30 if not sent else 0.0
                self.siren_last_error = f"{entity}: {action} ({type(exc).__name__})"
                self._events([{
                    "type": "siren_request_failed", "siren": entity,
                    "requested_state": action,
                }])
                if action not in self._siren_reported_failures:
                    self._siren_reported_failures.add(action)
                    if self.notify_events.get("zone_fault", True):
                        self.hass.async_create_task(self._notify_text(
                            f"Adaptive Alarm: comando sirena {action} non riuscito "
                            f"({self._friendly_name(entity)}). Controlla Zigbee2MQTT."
                        ))
            else:
                if activate:
                    self._siren_on_pending = False
                    self._siren_on_retry_after = 0.0
                self.siren_last_error = None
                self._siren_reported_failures.discard("on" if activate else "off")
                self._events([{
                    "type": "siren_requested", "siren": entity,
                    "requested_state": "on" if activate else "off",
                }])

    async def _sync_outputs(
        self, *, triggered: bool = False, force: bool = False,
    ) -> None:
        # Recheck phase under the output lock: never send late ON after disarm.
        await self._request_physical_siren(activate=triggered, force=force)

    async def async_start(self) -> None:
        """Load persisted state, attach listeners, then reconcile faults."""
        stored = await self._store.async_load()
        recovery = self.machine.restore(stored)
        old_leases = await self._light_store.async_load()
        if old_leases and old_leases.get("leases"):
            # After any restart/reload we cannot establish who controls a
            # physical light. Never issue automatic OFF from stale metadata.
            await self._light_store.async_save({"leases": []})
            # Restart invalidates OFF ownership. Do not push immediately when
            # Zigbee lights are still restoring their state. Check once after
            # stabilization, and warn only if a light is confirmed ON.
            self._unclaimed_lights = tuple(sorted({
                lease["entity_id"]
                for lease in old_leases["leases"]
                if isinstance(lease, dict)
                and isinstance(lease.get("entity_id"), str)
                and lease["entity_id"].startswith("light.")
            }))
            self._events([{"type": "deterrent_lights_restart_unclaimed"}])
        # Interrupted arming must not reappear as arming after another restart.
        if stored is not None and self.machine.snapshot() != stored:
            await self._store.async_save(self.machine.snapshot())
        if recovery:
            _LOGGER.warning("Adaptive Alarm restart: %s", recovery)
        # Publish the restored state BEFORE startup reconciliation may escalate
        # an already-OPEN protected contact to TRIGGERED.
        self._events(recovery)
        # Seed existing event timestamps; a restored event is not a new hit.
        for source in self.vibrations:
            if source.startswith("event."):
                self._vibration_events.remember(source, self.hass.states.get(source))
        # Observe contacts and optional vibrations from one shared listener.
        if self.zones or self.vibrations:
            self._remove_callbacks.append(
                async_track_state_change_event(
                    self.hass, list(self.zones | self.vibrations), self._on_state_event
                )
            )
        if self.lock_entity:
            self._remove_callbacks.append(
                async_track_state_change_event(
                    self.hass, [self.lock_entity], self._on_state_event
                )
            )
        if self.deterrent_enabled and self.deterrent_auto_off and self.deterrent_lights:
            # Register before accepting new requests; async light state updates
            # may arrive after turn_on returned successfully.
            self._remove_callbacks.append(
                async_track_state_change_event(
                    self.hass, list(self.deterrent_lights), self._on_light_state_event,
                )
            )
        self._remove_callbacks.append(
            async_track_time_interval(
                self.hass, self._on_timer, timedelta(seconds=1)
            )
        )
        if self.machine.phase == Phase.ARMED_AWAY:
            # Z2M may have finished restoring an OPEN state before listeners
            # subscribed. Never miss that alarm or a pending CLOSED contact.
            current = self._states()
            restored_events = await self._apply(
                lambda: self.machine.reconcile(current, now=time.time())
            )
            # A NEW opening discovered after restarting from ARMED_AWAY
            # must sound the siren, just like a normal contact event.
            # A session restored already TRIGGERED takes the other branch
            # below and must NOT replay the physical siren ON.
            if any(event.get("type") == "triggered" for event in restored_events):
                await self._sync_outputs(triggered=True, force=True)
            await self._notify_events(restored_events)
            await self._refresh_faults()
        if self.machine.phase == Phase.TRIGGERED:
            # An expired deadline after HA restart must never briefly turn
            # the physical siren ON before the first timer tick.
            await self.async_tick()
        # Never command the physical siren merely because HA started.

    async def async_stop(self) -> None:
        """Unsubscribe without silencing an ongoing physical siren alarm.

        On restart, the Zigbee device's own cutoff remains authoritative.
        """
        for unsubscribe in self._remove_callbacks:
            unsubscribe()
        self._remove_callbacks.clear()
        if self._tick_task is not None and not self._tick_task.done():
            await self._tick_task

    @callback
    def _on_timer(self, _now: Any) -> None:
        if self._tick_task is None or self._tick_task.done():
            self._tick_task = self.hass.async_create_task(self.async_tick())

    @callback
    def _on_state_event(self, event: Event) -> None:
        self.hass.async_create_task(self._process_state_event(event))

    @callback
    def _on_light_state_event(self, event: Event) -> None:
        self.hass.async_create_task(self._process_light_state_event(event))

    async def _process_light_state_event(self, event: Event) -> None:
        """Claim delayed OFF→ON acknowledgement, never arbitrary lights."""
        entity = event.data.get("entity_id")
        old = event.data.get("old_state")
        new = event.data.get("new_state")
        async with self._guard:
            pending = self._light_pending.get(entity)
            if pending is None:
                return
            session = self.machine.session
            episode = (
                session.identifier
                if session and self.machine.phase in (Phase.ARMED_AWAY, Phase.TRIGGERED)
                else None
            )
            lease = confirm_transition(
                pending, now=time.time(),
                old_state=getattr(old, "state", None),
                old_updated=old.last_updated.isoformat() if old else None,
                new_state=getattr(new, "state", None),
                new_updated=new.last_updated.isoformat() if new else None,
                current_episode=episode,
            )
            # Any change from the originally sampled OFF state invalidates
            # our tracking. Otherwise wait only until the short timeout.
            if lease is None:
                if (
                    old is None or new is None
                    or old.last_updated.isoformat() != pending.baseline_updated
                    or getattr(new, "state", None) != "off"
                ):
                    del self._light_pending[entity]
                    self._events([{
                        "type": "deterrent_light_tracking_cancelled", "light": entity,
                    }])
                return
            self._light_pending.pop(entity, None)
            self._light_leases[entity] = lease
            await self._light_store.async_save({
                "leases": [v.to_dict() for v in self._light_leases.values()]
            })
            self._events([{
                "type": "deterrent_light_tracking_confirmed",
                "light": entity, "timeout_seconds": self.deterrent_off_delay,
            }])

    async def _process_state_event(self, event: Event) -> None:
        data = event.data
        zone = data.get("entity_id")
        old_state = data.get("old_state")
        new_state = data.get("new_state")
        now = time.time()
        if zone in self.zones:
            previous = _contact_state(old_state)
            current = _contact_state(new_state)
            emitted = await self._apply(
                lambda: self.machine.observed(
                    zone, previous, current, now=now
                )
            )
            if any(event.get("type") == "triggered" for event in emitted):
                await self._sync_outputs(triggered=True, force=True)
            await self._notify_events(emitted)
            await self._refresh_faults()
            # Readiness is derived from actual states, even while disarmed.
            self._events([])
        elif zone in self.vibrations:
            if not self._vibration_events.accepts(
                zone, old_state, new_state,
                fired_at=event.time_fired,
                allowed_types=self.vibration_event_types.get(zone, frozenset()),
            ):
                return
            threshold = self.entry.options.get(CONF_VIBRATION_THRESHOLD)
            if threshold is None:
                # Existing cautious users keep their 3-hit threshold.
                threshold = 3 if self.entry.options.get(CONF_VIBRATION_PROFILE) in ("cautious", "cross") else 2
            events = await self._apply(
                lambda: self.machine.vibration(
                    zone, now=now,
                    protected_zone=self.vibration_zone_map[zone],
                    threshold=int(threshold),
                    debounce=float(self.entry.options.get(
                        CONF_VIBRATION_DEBOUNCE, DEFAULT_VIBRATION_DEBOUNCE
                    )),
                    window=float(self.entry.options.get(
                        CONF_VIBRATION_WINDOW, DEFAULT_VIBRATION_WINDOW
                    )),
                )
            )
            # Siren service call takes priority over notification latency.
            if any(event.get("type") == "triggered" for event in events):
                await self._sync_outputs(triggered=True, force=True)
            await asyncio.gather(
                self._notify_events(events),
                self._request_deterrent_lights(events),
            )
        elif zone == self.lock_entity:
            if self.machine.active and getattr(new_state, "state", None) != "locked":
                await self._apply(
                    lambda: [{"type": "lock_fault", "state": getattr(new_state, "state", None)}]
                )
            self._events([])

    async def _notify_text(self, message: str) -> None:
        """Never block or influence the alarm on notifier errors."""
        if not self.notify_enabled:
            return
        if not self.notify_entities and not self.notify_services:
            return
        try:
            result = await async_send_notification(
                self.hass, entities=self.notify_entities,
                services=self.notify_services, message=message,
            )
            if result["failed"]:
                self._events([{
                    "type": "notification_failed", "targets": result["failed"],
                }])
        except Exception:
            _LOGGER.exception("Could not request Adaptive Alarm notification")

    async def _notify_events(self, events: list[dict[str, Any]]) -> None:
        """Send understandable, reason-specific alerts to selected phones."""
        for event in events:
            kind = event.get("type")
            if kind in self.notify_events and not self.notify_events[kind]:
                continue
            if kind == "armed":
                await self._notify_text(armed_text(
                    event.get("protected", []), event.get("excluded", []),
                    event.get("pending", []),
                ))
            elif kind == "disarmed":
                await self._notify_text("ALLARME DISINSERITO.")
            elif kind == "arm_rejected":
                await self._notify_text(arm_rejected_text(
                    event.get("problems", []), self.paths, self._friendly_name
                ))
            elif kind == "vibration_prealert":
                await self._notify_text(prealert_text(
                    event["zone"], event["protected_contact"],
                    self._friendly_name,
                ))
            elif kind == "triggered":
                await self._notify_text(trigger_text(
                    event.get("cause", "sconosciuta"),
                    self.vibration_zone_map, self._friendly_name,
                ))
            elif kind == "zone_fault":
                # Legacy recovery policy no longer applies.
                await self._notify_text(fault_text(
                    event["zone"], event["state"], self._friendly_name,
                ))

    async def _request_deterrent_lights(
        self, events: list[dict[str, Any]],
    ) -> str:
        """Explicit opt-in: activate only currently OFF light entities.

        Each new prealert can start another cycle for lights now OFF.
        Claims require a confirmed transition to ON. Lights already ON or
        awaiting confirmation are never touched. Auto-off is separately
        opted in and fail-closed.
        """
        candidates = [e for e in events if e.get("type") == "vibration_prealert"]
        if not candidates:
            return ""
        if not self.deterrent_enabled or not self.deterrent_lights:
            return "non abilitate"
        async with self._guard:
            session = self.machine.session
            if (
                self.machine.phase != Phase.ARMED_AWAY
                or session is None
            ):
                return "non richieste"
            if not any(
                e.get("protected_contact") in session.protected_zones
                and self.vibration_zone_map.get(e.get("zone")) == e.get("protected_contact")
                for e in candidates
            ):
                return "contatto non protetto"
            # Keep the legacy snapshot marker for compatibility, but never
            # use it to block a later, genuine prealert in the same session.
            # Restoring a session alone does not invoke this method.
            if not self.machine.deterrent_requested:
                self.machine.deterrent_requested = True
                await self._store.async_save(self.machine.snapshot())
            lights_off = [
                light for light in self.deterrent_lights
                if self.hass.states.is_state(light, "off")
                and light not in self._light_pending
            ]
            if not lights_off:
                self._events([{"type": "deterrent_lights_already_on_or_unavailable"}])
                return "già accese o non disponibili"
            session_id = session.identifier
        requested: list[str] = []
        failed: list[str] = []
        for light in lights_off:
            # Release the state lock between lights; recheck the episode
            # before every physical request, including after a disarm.
            async with self._guard:
                session = self.machine.session
                if (self.machine.phase != Phase.ARMED_AWAY or session is None
                        or session.identifier != session_id):
                    break
                now = time.time()
                baseline = self.hass.states.get(light)
                if (baseline is None or baseline.state != "off"
                        or light in self._light_pending):
                    continue
                # A confirmed OFF state invalidates any previous ON lease.
                # Remove it before starting a new activation cycle so the old
                # deadline cannot turn a newly activated light off.
                if self._light_leases.pop(light, None) is not None:
                    await self._light_store.async_save({
                        "leases": [v.to_dict() for v in self._light_leases.values()]
                    })
                    # Re-sample after storage I/O: a manual change must not
                    # be claimed as part of this new ON request.
                    baseline = self.hass.states.get(light)
                    if baseline is None or baseline.state != "off":
                        continue
                now = time.time()
                try:
                    async with asyncio.timeout(5):
                        await self.hass.services.async_call(
                            "light", "turn_on", {"entity_id": light}, blocking=True,
                        )
                except Exception:
                    _LOGGER.exception("Deterrent light-on request failed: %s", light)
                    failed.append(light)
                    continue
                requested.append(light)
                if not self.deterrent_auto_off:
                    continue
                # The on request may return before the physical device
                # publishes its new state. Never assume success equals ON.
                pending = PendingLight(
                    entity_id=light,
                    baseline_updated=baseline.last_updated.isoformat(),
                    ack_deadline=now + LIGHT_ACK_TIMEOUT,
                    off_deadline=now + self.deterrent_off_delay,
                    episode=session_id,
                )
                current = self.hass.states.get(light)
                if current is None:
                    continue
                if current.state == "on":
                    # Synchronous state change; same strict confirmation as
                    # delayed OFF→ON events.
                    lease = confirm_transition(
                        pending, now=time.time(),
                        old_state=baseline.state,
                        old_updated=baseline.last_updated.isoformat(),
                        new_state=current.state,
                        new_updated=current.last_updated.isoformat(),
                        current_episode=session_id,
                    )
                    if lease is not None:
                        self._light_leases[light] = lease
                elif (
                    current.state == "off"
                    and current.last_updated == baseline.last_updated
                ):
                    # Wait for the independent light state event (max 15 s).
                    self._light_pending[light] = pending
                else:
                    self._events([{
                        "type": "deterrent_light_tracking_cancelled",
                        "light": light,
                    }])
        async with self._guard:
            if self._light_leases:
                await self._light_store.async_save({
                    "leases": [v.to_dict() for v in self._light_leases.values()]
                })
            if failed:
                self._events([{"type": "deterrent_light_request_failed", "lights": failed}])
            if requested:
                self._events([{
                    "type": "deterrent_lights_requested", "lights": requested,
                    "auto_off": self.deterrent_auto_off,
                    "timeout_seconds": self.deterrent_off_delay if self.deterrent_auto_off else None,
                }])
            return ("accensione richiesta (" + ", ".join(requested) + ")"
                    if requested else "accensione fallita")

    async def _expire_deterrent_lights(self) -> None:
        """Conservatively turn off only owned, unmodified lights at deadline.

        Do not turn off during a triggered alarm, or within another armed
        episode. After reboot no claims are restored (manual inspection).
        """
        # A successful service request is not evidence of a state change.
        # Report pending lights that never confirmed ON within 15 seconds.
        expired_pending: list[str] = []
        async with self._guard:
            now = time.time()
            for entity, pending in list(self._light_pending.items()):
                if now >= pending.ack_deadline:
                    del self._light_pending[entity]
                    expired_pending.append(entity)
            if expired_pending:
                self._events([{
                    "type": "deterrent_light_tracking_unconfirmed",
                    "lights": expired_pending,
                }])
        if expired_pending:
            await self._notify_text(
                "Luci deterrenti: nessuna conferma di accensione in tempo "
                "per " + ", ".join(expired_pending) +
                ". Spegnimento automatico non eseguito: controlla le luci."
            )
        if not self._light_leases:
            return
        notices: list[str] = []
        events: list[dict[str, Any]] = []
        async with self._guard:
            candidates = list(self._light_leases.items())
        for entity, lease in candidates:
            # A contact event or disarm can run between requests; never
            # reuse the previous iteration's phase or lease ownership.
            async with self._guard:
                if (self.machine.phase == Phase.TRIGGERED
                        or self.machine.deterrent_hold_after_trigger):
                    break
                if self._light_leases.get(entity) is not lease:
                    continue
                if time.time() < lease.deadline:
                    continue
                session = self.machine.session
                episode = session.identifier if session and self.machine.phase == Phase.ARMED_AWAY else None
                state = self.hass.states.get(entity)
                allowed = may_turn_off(
                    lease, state=state.state if state else None,
                    last_updated=state.last_updated.isoformat() if state else None,
                    alarm_triggered=False, current_episode=episode,
                )
                del self._light_leases[entity]
                if not allowed:
                    events.append({
                        "type": "deterrent_light_off_skipped", "light": entity,
                        "reason": "state_changed_or_new_session",
                    })
                    notices.append(
                        f"Luci deterrenti: spegnimento automatico NON eseguito "
                        f"per {entity} (stato cambiato o nuova sessione). Controlla la luce."
                    )
                    continue
                try:
                    async with asyncio.timeout(5):
                        await self.hass.services.async_call(
                            "light", "turn_off", {"entity_id": entity}, blocking=True,
                        )
                except Exception:
                    _LOGGER.exception("Deterrent light-off request failed: %s", entity)
                    events.append({"type": "deterrent_light_off_failed", "light": entity})
                    notices.append(
                        f"Luci deterrenti: richiesta spegnimento FALLITA per {entity}."
                    )
                else:
                    events.append({"type": "deterrent_light_off_requested", "light": entity})
                    # Routine cleanup stays on the HA event bus only.
                    # A successful automatic OFF must not notify per light.
        async with self._guard:
            if events:
                await self._light_store.async_save({
                    "leases": [v.to_dict() for v in self._light_leases.values()]
                })
                self._events(events)
        for message in notices:
            await self._notify_text(message)

    async def _refresh_faults(self) -> None:
        """Publish new non-closed protected contacts once per fault episode."""
        async with self._guard:
            if self.machine.phase not in (Phase.ARMED_AWAY, Phase.TRIGGERED) or self.machine.session is None:
                self._active_faults.clear()
                return
            snapshot = self._states()
            current = {
                zone for zone in self.machine.session.protected_zones
                if snapshot.get(zone) != ZoneState.CLOSED
            }
            newly_faulty = current - self._active_faults
            recovered = self._active_faults - current
            self._active_faults = current
            events = (
                [{"type": "protected_zone_abnormal", "zone": z, "state": snapshot[z].value}
                 for z in sorted(newly_faulty)]
                + [{"type": "protected_zone_recovered", "zone": z} for z in sorted(recovered)]
            )
            if events:
                self._events(events)


    async def _notify_persistent_diagnostics(self) -> None:
        """Report only sustained faults; never gate contact/vibration alarms."""
        now = time.monotonic()
        problems: dict[str, str] = {}
        async with self._guard:
            phase = self.machine.phase
            fault = self.machine.fault
            if phase in (Phase.ARMED_AWAY, Phase.TRIGGERED) and self.machine.session:
                # OPEN protected contacts are genuine alarm events, not
                # informational sensor-unavailable notifications.
                for zone in self.machine.session.protected_zones:
                    if _contact_state(self.hass.states.get(zone)) == ZoneState.UNAVAILABLE:
                        problems[zone] = "sensore non disponibile"
                if self.lock_entity and not self._locked():
                    state = self.hass.states.get(self.lock_entity)
                    problems[self.lock_entity] = (
                        "serratura non disponibile"
                        if state is None or state.state in ("unknown", "unavailable")
                        else "serratura non bloccata"
                    )

        if self.notify_events.get("zone_fault", True):
            due = self._diagnostic_gate.poll(now=now, problems=problems)
            if due:
                details = "; ".join(
                    f"{self._friendly_name(entity)} ({reason})"
                    for entity, reason in due.items()
                )
                await self._notify_text(
                    "AVVISO PROTEZIONE: anomalie persistenti: " + details
                    + ". Verifica i dispositivi."
                )
            if (
                phase == Phase.FAULT
                and now >= self._diagnostic_gate.startup_deadline
                and not self._startup_fault_reported
            ):
                self._startup_fault_reported = True
                await self._notify_text(
                    "ADAPTIVE ALARM NON OPERATIVO: errore di ripristino della "
                    f"sessione ({fault or 'stato non valido'}). "
                    "Controlla l'integrazione in Home Assistant."
                )
        else:
            # No backlog if this notification category is disabled.
            self._diagnostic_gate.poll(now=now, problems={})

        # Stale light ownership is never recovered after a restart. Avoid
        # sending a misleading message if all previously owned lights are OFF.
        if self._unclaimed_lights and now >= self._diagnostic_gate.startup_deadline:
            lights = self._unclaimed_lights
            self._unclaimed_lights = ()
            still_on = [
                entity for entity in lights
                if self.hass.states.is_state(entity, "on")
            ]
            if still_on:
                await self._notify_text(
                    "Luci deterrenti dopo il riavvio: spegnimento automatico "
                    "sospeso; controlla quelle ancora accese: "
                    + ", ".join(still_on) + "."
                )

    async def async_tick(self) -> None:
        """Handle countdown and prealarm expiry; session zones remain frozen."""
        states = self._states()
        now = time.time()
        events = await self._apply(
            lambda: self.machine.tick(
                states, locked=self._locked(), now=now,
                vibration_window=float(
                    self.entry.options.get(
                        CONF_VIBRATION_WINDOW, DEFAULT_VIBRATION_WINDOW
                    )
                ),
            ) + self.machine.reconcile(states, now=now)
        )
        # Reconciling OPEN protected contacts also recovers a missed state
        # event, including right after a restart. Physical siren is opt-in.
        await self._sync_outputs(
            triggered=(self.machine.phase == Phase.TRIGGERED and (
                self._siren_on_pending or any(event.get("type") == "triggered" for event in events)
            )),
            force=any(event.get("type") == "trigger_timeout_rearmed" for event in events),
        )
        await self._notify_events(events)
        await self._refresh_faults()
        await self._notify_persistent_diagnostics()
        await self._expire_deterrent_lights()

    async def async_arm(self) -> list[dict[str, Any]]:
        events = await self._apply(
            lambda: self.machine.arm(
                self._states(), locked=self._locked(), now=time.time(),
                delay=int(self.entry.options.get(CONF_ARMING_DELAY, DEFAULT_ARMING_DELAY)),
            )
        )
        # Essential for zero-delay arming; delayed arming is notified on tick.
        await self._notify_events(events)
        return events

    async def async_disarm(self) -> list[dict[str, Any]]:
        events = await self._apply(self.machine.disarm)
        self._diagnostic_gate.clear()
        await self._sync_outputs(force=True)
        await self._notify_events(events)
        return events

    async def async_trigger(self) -> list[dict[str, Any]]:
        events = await self._apply(
            lambda: self.machine.trigger("manual_test", now=time.time())
        )
        if events:
            await self._sync_outputs(triggered=True, force=True)
        await self._notify_events(events)
        return events
