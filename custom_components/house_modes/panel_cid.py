"""The panel's Contact ID reports (envisalink_new 1.3.0+, Honeywell / Uno panels).

envisalink_new adds an event entity (unique ID ``<entry>_event_contact_id``, event type ``ContactID``) whose
attributes are each report: ``Contact ID`` (e.g. 401), ``Qualifier`` (1 = new event / opening, 3 = restore /
closing, 6 = still present), ``Partition``, ``Label`` and ``Zone`` or ``User``. Here each report:

* is written to Activity in words, with the zone's and the user's names ("Panel: disarmed by Aaron (user 3)");
* is fired as ``house_modes_panel_cid`` with those names, for automations;
* is remembered for a minute, so a House Mode change made at the panel keypad can say who made it, and a panel
  alarm can say which zone set it off.

Nothing here sends commands; without the entity (older envisalink_new, DSC panels) nothing changes.
"""

from __future__ import annotations

import time
import asyncio
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

if TYPE_CHECKING:
    from .panel_link import PanelLinkManager

_LOGGER = logging.getLogger(__name__)

EVENT_CID = "house_modes_panel_cid"
CID_SUFFIX = "_event_contact_id"
REMEMBER_SECONDS = 60
NOT_REPORTING = ("unavailable", "unknown")

# Contact ID event codes used for wording (envisalink_new has the full label list)
ARM_DISARM = {401, 403, 407, 408, 409, 441, 442}
CANCEL = 406


def kind(code: int) -> str:
    """Alarm / trouble / arm / bypass / other, from the code's hundreds."""
    if 100 <= code < 200:
        return "alarm"
    if 300 <= code < 400:
        return "trouble"
    if code in ARM_DISARM or code == CANCEL:
        return "arm"
    if code in (570, 574):
        return "bypass"
    return "other"


class CidWatcher:
    """Follows the Contact ID event entities of the linked panels."""

    def __init__(self, mgr: PanelLinkManager) -> None:
        """Initialize."""
        self.mgr = mgr
        self.hass = mgr.hass
        self.entities: dict[str, str] = {}  # event entity -> panel entity
        self.recent: list[dict[str, Any]] = []
        self._unsub = None
        self._waiters: list[asyncio.Future] = []

    # ------------------------------------------------------------------ setup

    def find(self, panel_entity: str) -> str | None:
        """The Contact ID event entity of the panel's integration entry, if any."""
        reg = er.async_get(self.hass)
        panel = reg.async_get(panel_entity)
        if not panel or not panel.config_entry_id:
            return None
        for e in er.async_entries_for_config_entry(reg, panel.config_entry_id):
            if e.domain == "event" and str(e.unique_id).endswith(CID_SUFFIX):
                return e.entity_id
        return None

    @callback
    def async_start(self, panels: list[str]) -> None:
        """Listen to the Contact ID entities of these panels."""
        self.async_stop()
        self.entities = {}
        for p in panels:
            if (eid := self.find(p)) is not None:
                self.entities[eid] = p
        if self.entities:
            self._unsub = async_track_state_change_event(self.hass, list(self.entities), self._on_event)

    @callback
    def async_stop(self) -> None:
        """Stop listening."""
        if self._unsub:
            self._unsub()
            self._unsub = None

    # ------------------------------------------------------------------ reports

    def user_name(self, number: int | None) -> str | None:
        """The name given to a panel user number (Physical Panel → Panel users)."""
        if number is None:
            return None
        users = self.mgr.settings.get("panel_users") or {}
        return users.get(str(int(number)))

    def zone_entity(self, panel: str, number: int | None) -> str | None:
        """The HA entity of a panel zone number."""
        if number is None:
            return None
        kp = self.mgr.keypad_for_panel(panel)
        if kp:
            if (z := self.mgr._zone_by_number(kp, int(number))) is not None:
                return z
        from .panel_config import zone_number  # noqa: PLC0415

        for z in self.mgr.panel_zones(panel):
            st = self.hass.states.get(z)
            if st is not None and zone_number(st.attributes) == int(number):
                return z
        return None

    def describe(self, report: dict[str, Any]) -> str:
        """One line of Activity, e.g. "disarmed by Aaron (user 3)" or "Burglary, zone 5 (Mudroom Door)"."""
        code, qual, label = report["code"], report["qualifier"], report["label"] or f"Contact ID {report['code']}"
        who = report.get("user_name") or (f"user {report['user']}" if report.get("user") is not None else None)
        who_full = f"{report['user_name']} (user {report['user']})" if report.get("user_name") else who
        if code in ARM_DISARM:
            what = "disarmed" if qual == 1 else "armed" if qual == 3 else label
            how = {401: "away", 408: "away (quick)", 441: "stay", 442: "stay (keyswitch)", 403: "on schedule",
                   407: "remotely", 409: "away (keyswitch)"}.get(code, "")
            text = f"{what} {how}".strip() if qual == 3 else what
            return f"{text} by {who_full}" if who_full else text
        if code == CANCEL:
            return f"alarm cancelled by {who_full}" if who_full else "alarm cancelled"
        where = ""
        if report.get("zone") is not None:
            where = f", zone {report['zone']}" + (f" ({report['zone_name']})" if report.get("zone_name") else "")
        elif who_full:
            where = f", {who_full}"
        state = {1: "", 3: " restored", 6: " still present"}.get(qual, "")
        return f"{label}{state}{where}"

    @callback
    def _on_event(self, event: Event) -> None:
        new, old = event.data.get("new_state"), event.data.get("old_state")
        if new is None or new.state in NOT_REPORTING:
            return
        if old is None or old.state in NOT_REPORTING or old.state == new.state:
            return  # restored after a restart, not a new report
        panel = self.entities.get(event.data["entity_id"])
        a = new.attributes
        try:
            code = int(a.get("Contact ID"))
        except (TypeError, ValueError):
            return
        zone = a.get("Zone")
        user = a.get("User")
        report: dict[str, Any] = {
            "at": time.time(),
            "panel": panel,
            "code": code,
            "qualifier": int(a.get("Qualifier") or 0),
            "label": a.get("Label"),
            "partition": a.get("Partition"),
            "kind": kind(code),
            "zone": int(zone) if zone is not None else None,
            "user": int(user) if user is not None else None,
        }
        report["user_name"] = self.user_name(report["user"])
        zent = self.zone_entity(panel, report["zone"]) if panel else None
        zst = self.hass.states.get(zent) if zent else None
        report["zone_entity"] = zent
        report["zone_name"] = (zst.attributes.get("friendly_name") if zst else None) or None
        report["text"] = self.describe(report)
        self.recent = [r for r in self.recent if r["at"] > time.time() - REMEMBER_SECONDS] + [report]
        level = "warning" if report["kind"] == "alarm" and report["qualifier"] == 1 else "info"
        self.mgr.add_log(None, level, f"Panel: {report['text']}")
        self.hass.bus.async_fire(EVENT_CID, {k: v for k, v in report.items() if k != "at"})
        for fut in self._waiters:
            if not fut.done():
                fut.set_result(report)
        self._waiters = []

    # ------------------------------------------------------------------ lookups for the link / House Modes

    def last(self, kinds: tuple[str, ...], within: float = REMEMBER_SECONDS) -> dict[str, Any] | None:
        """The newest report of these kinds in the last `within` seconds."""
        cutoff = time.time() - within
        return next((r for r in reversed(self.recent) if r["kind"] in kinds and r["at"] >= cutoff), None)

    async def async_wait_arm_report(self, timeout: float = 3) -> dict[str, Any] | None:
        """The arm / disarm report for a change made at the keypad: a recent one, or the next within `timeout`."""
        if not self.entities:
            return None
        if (r := self.last(("arm",), within=15)) is not None:
            return r
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            fut = self.hass.loop.create_future()
            self._waiters.append(fut)
            try:
                r = await asyncio.wait_for(fut, left)
            except TimeoutError:
                return None
            if r["kind"] == "arm":
                return r
        return None
