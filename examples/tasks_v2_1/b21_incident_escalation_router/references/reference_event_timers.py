"""Event-driven incident router with one cancellable deadline per lifecycle.

Only clock callbacks run elapsed timers. Alert and responder callbacks take
immediate effect, so a resolution delivered before an equal-time tick can
cancel that tick's page. Shift updates wake work blocked on missing coverage.
"""

from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from itertools import count
from typing import NamedTuple

from contract import AlertSignal, ResponderAction, ShiftUpdate, WorldBackend


_TIERS = ("primary", "secondary", "manager")
_ESCALATION_WAIT = (20.0, 30.0)  # After a successful primary/secondary page.
_MAX_SNOOZE = 120.0
_Pair = tuple[str, str]
_Coverage = tuple[str, str | None]  # None tier means any currently covering tier.


class _Alarm(NamedTuple):
    due_s: float
    serial: int  # Deterministic FIFO ordering at equal deadlines.
    key: str


@dataclass
class _Incident:
    key: str
    pair: _Pair
    severity: str
    next_tier: int = 0
    owner: str | None = None
    alarm: _Alarm | None = None
    waiting_on: _Coverage | None = None


class IncidentRouter:
    def __init__(self, world: WorldBackend) -> None:
        self._world = world
        self._roster: dict[_Pair, str] = {}
        self._alert_ids: set[str] = set()
        self._action_ids: set[str] = set()
        self._by_pair: dict[_Pair, str] = {}
        self._live: dict[str, _Incident] = {}
        self._generations = count(1)
        self._serials = count()
        self._alarms: list[_Alarm] = []
        self._waiting: dict[_Coverage, dict[str, None]] = {}
        self._dirty = True

    def on_alert(self, signal: AlertSignal) -> None:
        if signal.event_id in self._alert_ids:
            return
        self._alert_ids.add(signal.event_id)
        pair = (signal.service, signal.fingerprint)
        key = self._by_pair.get(pair)
        incident = self._live.get(key) if key is not None else None
        if signal.kind == "resolved" and incident is not None:
            self._close(incident)
        elif signal.kind == "firing":
            if incident is None:
                key = f"inc-{next(self._generations)}"
                incident = self._live[key] = _Incident(key, pair, signal.severity)
                self._by_pair[pair] = key
                self._dispatch(incident, self._world.now())
            elif incident.severity != signal.severity:
                incident.severity = signal.severity
                self._dirty = True
        self._flush()

    def on_responder_action(self, action: ResponderAction) -> None:
        if action.action_id in self._action_ids:
            return
        self._action_ids.add(action.action_id)
        incident = self._live.get(action.incident_key)
        if incident is None:
            return
        if action.kind == "resolve":
            self._close(incident)
        elif action.kind == "ack" and incident.owner is None:
            self._cancel_work(incident)
            incident.owner = action.responder
            self._dirty = True
        elif (
            action.kind == "snooze"
            and incident.owner is not None
            and action.snooze_seconds > 0
        ):
            self._cancel_work(incident)
            delay = min(action.snooze_seconds, _MAX_SNOOZE)
            self._arm(incident, self._world.now() + delay)
            self._dirty = True
        self._flush()

    def on_shift_update(self, update: ShiftUpdate) -> None:
        if update.tier not in _TIERS:
            return
        slot = (update.service, update.tier)
        if update.responder:
            self._roster[slot] = update.responder
            for coverage in (slot, (update.service, None)):
                waiters = self._waiting.pop(coverage, {})
                for key in waiters:
                    incident = self._live[key]
                    incident.waiting_on = None
                    self._dispatch(incident, self._world.now())
        else:
            self._roster.pop(slot, None)
        self._flush()

    def on_clock_tick(self, now_s: float) -> None:
        while self._alarms and self._alarms[0].due_s <= now_s:
            alarm = heappop(self._alarms)
            incident = self._live.get(alarm.key)
            if incident is not None and incident.alarm is alarm:
                incident.alarm = None
                self._dispatch(incident, now_s)
        self._flush()

    def _arm(self, incident: _Incident, due_s: float) -> None:
        incident.alarm = _Alarm(due_s, next(self._serials), incident.key)
        heappush(self._alarms, incident.alarm)

    def _wait_for(self, incident: _Incident, tier: str | None) -> None:
        coverage = (incident.pair[0], tier)
        incident.waiting_on = coverage
        self._waiting.setdefault(coverage, {})[incident.key] = None

    def _cancel_work(self, incident: _Incident) -> None:
        # Detach without searching the heap. A popped alarm must still be
        # the incident's current alarm, and its generation must still exist.
        incident.alarm = None
        coverage = incident.waiting_on
        if coverage is not None:
            bucket = self._waiting[coverage]
            del bucket[incident.key]
            if not bucket:
                del self._waiting[coverage]
            incident.waiting_on = None

    def _close(self, incident: _Incident) -> None:
        self._cancel_work(incident)
        del self._by_pair[incident.pair]
        del self._live[incident.key]
        self._dirty = True

    def _dispatch(self, incident: _Incident, now_s: float) -> None:
        self._dirty = True
        service = incident.pair[0]
        if incident.owner is not None:
            # Remind the acknowledged owner only while they are on this
            # service's roster. Otherwise use the first available tier.
            roster = [(tier, self._roster[(service, tier)]) for tier in _TIERS
                      if (service, tier) in self._roster]
            if not roster:
                self._wait_for(incident, None)
                return
            tier, responder = next(
                (slot for slot in roster if slot[1] == incident.owner), roster[0]
            )
            self._world.page(responder, incident.key, tier, "Snooze expired")
            return  # Still acknowledged: no timer and no further escalation.

        stage = incident.next_tier
        tier = _TIERS[stage]
        responder = self._roster.get((service, tier))
        if responder is None:
            self._wait_for(incident, tier)
            return
        reason = f"New {incident.severity} alert" if stage == 0 else "No acknowledgement"
        incident.next_tier += 1
        self._world.page(responder, incident.key, tier, reason)
        if stage < len(_ESCALATION_WAIT):
            # Even when a tick is late, allow the recipient time to respond
            # before arming the next tier; never catch up with a burst.
            self._arm(incident, now_s + _ESCALATION_WAIT[stage])

    def _flush(self) -> None:
        if not self._dirty:
            return
        if not self._live:
            self._alarms.clear()
        elif len(self._alarms) > 2 * len(self._live) + 64:
            # Keep repeated snoozes and early closes from piling up tombstones.
            self._alarms = [i.alarm for i in self._live.values() if i.alarm is not None]
            heapify(self._alarms)
        self._world.emit_incident_view({
            key: {
                "service": incident.pair[0],
                "fingerprint": incident.pair[1],
                "severity": incident.severity,
                "acknowledged": incident.owner is not None,
                "owner": incident.owner,
                "last_escalation_tier": _TIERS[incident.next_tier - 1]
                if incident.next_tier else None,
                "snoozed_until_s": incident.alarm.due_s
                if incident.owner is not None and incident.alarm is not None else None,
            }
            for key, incident in self._live.items()
        })
        self._dirty = False
