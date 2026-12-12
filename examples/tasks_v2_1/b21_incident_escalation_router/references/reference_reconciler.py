"""Desired-notification reconciliation over live incidents and the current roster.

Inputs change intent or the roster. A tick compares that intent with actual
page receipts; no queued page can outlive its incident or its recipient's shift.
"""

from dataclasses import dataclass, field
from itertools import count


_TIERS = ("primary", "secondary", "manager")
# Give the secondary a longer response window before paging the manager.
_ESCALATION_DELAY = (0.0, 6.0, 11.0)
_MAX_SNOOZE_SECONDS = 90.0


@dataclass(frozen=True)
class _Page:
    tier: str
    responder: str
    reason: str
    reminder: bool = False


@dataclass(frozen=True)
class _Delivery:
    page: _Page
    time_s: float


@dataclass
class _Incident:
    key: str
    service: str
    fingerprint: str
    severity: str
    acknowledged_by: str | None = None
    snooze_until: float | None = None
    escalation_receipts: list[_Delivery] = field(default_factory=list)
    last_delivery: _Delivery | None = None


class IncidentRouter:
    def __init__(self, world):
        self._world = world
        self._keys = count(1)
        self._seen_alerts: set[str] = set()
        self._seen_actions: set[str] = set()
        self._roster: dict[str, dict[str, str]] = {}
        self._by_pair: dict[tuple[str, str], _Incident] = {}
        self._live: dict[str, _Incident] = {}
        self._view_dirty = True

    def on_alert(self, signal):
        if signal.event_id in self._seen_alerts:
            return
        self._seen_alerts.add(signal.event_id)
        pair = signal.service, signal.fingerprint
        incident = self._by_pair.get(pair)
        if signal.kind == "resolved":
            if incident is not None:
                self._close(incident)
        elif signal.kind == "firing":
            if incident is None:
                incident = _Incident(f"incident-{next(self._keys)}", *pair, signal.severity)
                self._by_pair[pair] = self._live[incident.key] = incident
                self._view_dirty = True
            elif incident.severity != signal.severity:
                incident.severity = signal.severity
                self._view_dirty = True

    def on_responder_action(self, action):
        if action.action_id in self._seen_actions:
            return
        # Even a delivery referring to a closed or unknown key is consumed.
        self._seen_actions.add(action.action_id)
        incident = self._live.get(action.incident_key)
        if incident is None:
            return
        if action.kind == "resolve":
            self._close(incident)
        elif action.kind == "ack":
            incident.acknowledged_by = action.responder
            self._view_dirty = True
        elif action.kind == "snooze" and incident.acknowledged_by is not None:
            if action.snooze_seconds > 0:
                duration = min(action.snooze_seconds, _MAX_SNOOZE_SECONDS)
                incident.snooze_until = self._world.now() + duration
                self._view_dirty = True

    def on_shift_update(self, update):
        if update.tier not in _TIERS:
            return
        roster = self._roster.setdefault(update.service, {})
        if update.responder:
            roster[update.tier] = update.responder
        else:
            roster.pop(update.tier, None)

    def on_clock_tick(self, now_s):
        for incident in self._live.values():
            page = self._desired_page(incident, now_s)
            if page is None:
                continue
            self._world.page(page.responder, incident.key, page.tier, page.reason)
            receipt = incident.last_delivery = _Delivery(page, now_s)
            if page.reminder:
                incident.snooze_until = None
            else:
                incident.escalation_receipts.append(receipt)
            self._view_dirty = True

        if self._view_dirty:
            self._world.emit_incident_view(self._view())
            self._view_dirty = False

    def _desired_page(self, incident, now_s):
        roster = self._roster.get(incident.service, {})
        if incident.acknowledged_by is not None:
            if incident.snooze_until is None or now_s < incident.snooze_until:
                return None
            # Keep the acknowledged owner if they still cover this service.
            # Otherwise fall back to the first available current on-call tier.
            available = [(tier, roster[tier]) for tier in _TIERS if tier in roster]
            if not available:
                return None
            tier, responder = next(
                (entry for entry in available if entry[1] == incident.acknowledged_by),
                available[0],
            )
            return _Page(tier, responder, "Snooze expired", reminder=True)

        receipts = incident.escalation_receipts
        next_index = len(receipts)
        if next_index == len(_TIERS):
            return None
        if receipts and now_s < receipts[-1].time_s + _ESCALATION_DELAY[next_index]:
            return None
        tier = _TIERS[next_index]
        responder = roster.get(tier)
        if responder is None:
            # Recheck on the next tick; an unstaffed tier has not been delivered.
            return None
        reason = "New firing incident" if next_index == 0 else "Incident still unacknowledged"
        return _Page(tier, responder, reason)

    def _close(self, incident):
        del self._live[incident.key]
        del self._by_pair[incident.service, incident.fingerprint]
        self._view_dirty = True

    def _view(self):
        snapshot = {}
        for key, incident in self._live.items():
            row = {
                "service": incident.service,
                "fingerprint": incident.fingerprint,
                "severity": incident.severity,
                "acknowledged": incident.acknowledged_by is not None,
            }
            if incident.snooze_until is not None:
                row["snooze_until_s"] = incident.snooze_until
            if incident.last_delivery is not None:
                row["last_paged_tier"] = incident.last_delivery.page.tier
            snapshot[key] = row
        return snapshot
