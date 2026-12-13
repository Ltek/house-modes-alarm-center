"""Entities the House Modes configuration uses: follow renames, report missing ones (2026-12-13).

A zone still pointing at `binary_sensor.front_entry_motion_sensor_occupancy` after the user renamed it to
`binary_sensor.front_entry_motion_occupancy` counted as "not ready", so Away could not arm for an hour.

* Renames: Home Assistant fires ``entity_registry_updated`` (action ``update``) with ``old_entity_id`` when an entity
  ID changes. The old ID is replaced by the new one everywhere in the configuration (zones, sensor groups, Alarm
  events, House Modes, the panel link, lock links, ...): one backup, then the same write + reload as an import.
  Renames that come in a burst (a rename script) are applied together; while an alarm is armed they wait.
* Missing: every entity ID in the configuration that is neither in the entity registry nor has a state, with a
  likely replacement by name (``missing()``; shown on the status strip by house_checks.py).
"""

from __future__ import annotations

import re
import difflib
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later

from . import yaml_io

if TYPE_CHECKING:
    from .ext_websockets import ExtManager

_LOGGER = logging.getLogger(__name__)

LABEL_RENAME = "entity-renamed"
DEBOUNCE_SECONDS = 5
RETRY_SECONDS = 60
# entity IDs as they appear in the configuration; services (notify.x, script.turn_on) are told apart below
ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
SERVICE_KEYS = ("service", "action", "notify_service", "services")


def _replace(obj: Any, old: str, new: str) -> tuple[Any, int]:
    """A copy of obj with every string equal to `old` (values and dict keys) replaced by `new`; and how many."""
    if isinstance(obj, str):
        return (new, 1) if obj == old else (obj, 0)
    if isinstance(obj, list):
        out, n = [], 0
        for v in obj:
            v2, k = _replace(v, old, new)
            out.append(v2)
            n += k
        return out, n
    if isinstance(obj, dict):
        out, n = {}, 0
        for key, v in obj.items():
            key2, k1 = _replace(key, old, new) if isinstance(key, str) else (key, 0)
            v2, k2 = _replace(v, old, new)
            out[key2] = v2
            n += k1 + k2
        return out, n
    return obj, 0


def entity_ids(obj: Any, skip_services: bool = True) -> set[str]:
    """Every string in obj that looks like an entity ID, except action / notify service names."""
    found: set[str] = set()

    def walk(x: Any, key: str | None = None) -> None:
        if isinstance(x, str):
            if ENTITY_RE.match(x) and not (skip_services and key in SERVICE_KEYS):
                found.add(x)
        elif isinstance(x, list):
            for v in x:
                walk(v, key)
        elif isinstance(x, dict):
            for k, v in x.items():
                if isinstance(k, str) and ENTITY_RE.match(k):
                    found.add(k)
                walk(v, k)

    walk(obj)
    return found


class EntityRefs:
    """Follows entity renames into the configuration."""

    def __init__(self, hass: HomeAssistant, ext: ExtManager) -> None:
        """Initialize (call async_start once)."""
        self.hass = hass
        self.ext = ext
        self._pending: dict[str, str] = {}
        self._timer = None
        self._unsub = None
        self.log: list[dict[str, Any]] = []

    @callback
    def async_start(self) -> None:
        """Listen for entity ID changes."""
        self._unsub = self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._on_registry)

    @callback
    def async_stop(self) -> None:
        """Stop listening."""
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._timer:
            self._timer()
            self._timer = None

    @callback
    def _on_registry(self, event: Event) -> None:
        d = event.data
        old, new = d.get("old_entity_id"), d.get("entity_id")
        if d.get("action") != "update" or not old or not new or old == new:
            return
        if old not in self.used():
            return
        # a chain (a → b, then b → c) ends at c
        for k, v in list(self._pending.items()):
            if v == old:
                self._pending[k] = new
        self._pending.setdefault(old, new)
        self._schedule(DEBOUNCE_SECONDS)

    @callback
    def _schedule(self, delay: float) -> None:
        if self._timer:
            self._timer()

        @callback
        def _run(_now) -> None:
            self._timer = None
            self.hass.async_create_task(self.async_apply(), "house_modes_entity_renames")

        self._timer = async_call_later(self.hass, delay, _run)

    def used(self) -> set[str]:
        """Entity IDs the configuration uses (store + ext settings)."""
        return entity_ids(yaml_io.current_data(self.ext.store)) | entity_ids(dict(self.ext.extras.data))

    async def async_apply(self) -> dict[str, Any] | None:
        """Replace the pending renames everywhere: backup, write, reload (like an import). Waits while armed."""
        if not self._pending:
            return None
        blocked = yaml_io.blocking_alarm_entities(self.hass)
        if blocked:
            _LOGGER.info("Entity renames wait until the alarm is disarmed: %s", self._pending)
            self._schedule(RETRY_SECONDS)
            return None
        pairs, self._pending = dict(self._pending), {}
        ext = self.ext
        data = yaml_io.current_data(ext.store)
        extras = dict(ext.extras.data)
        total = 0
        for old, new in pairs.items():
            data, n1 = _replace(data, old, new)
            extras, n2 = _replace(extras, old, new)
            total += n1 + n2
        if not total:
            return None
        backup = await ext.backups.async_create(LABEL_RENAME)
        await yaml_io.write_data(ext.store, data)
        ext.extras.data = extras
        await ext.extras.async_update()
        what = ", ".join(f"{o} → {n}" for o, n in pairs.items())
        _LOGGER.warning("Entity renamed: %s; updated %d place(s) in the configuration (backup %s)",
                        what, total, backup["name"])
        self.log = [{"pairs": pairs, "places": total, "backup": backup["name"]}, *self.log][:20]
        self.hass.bus.async_fire("house_modes_entities_renamed", {"pairs": pairs, "places": total})
        await self.hass.config_entries.async_reload(ext.coordinator.entry.entry_id)
        ext.panel.async_restart()
        ext.house.async_restart()
        ext.locks.async_restart()
        ext.rules.schedule_refresh(0)
        return {"pairs": pairs, "places": total, "backup": backup}

    def missing(self) -> list[dict[str, Any]]:
        """Entities the configuration uses that no longer exist, each with a likely replacement (or None)."""
        reg = er.async_get(self.hass)
        used = self.used()
        own = {e.entity_id for e in er.async_entries_for_config_entry(reg, self.ext.coordinator.entry.entry_id)}
        gone = sorted(
            e for e in used
            if self.hass.states.get(e) is None and reg.async_get(e) is None and e not in own
            and e.split(".")[0] not in ("notify", "service")
        )
        out = []
        for eid in gone:
            domain = eid.split(".")[0]
            candidates = [s for s in self.hass.states.async_entity_ids(domain) if s not in used]
            best = difflib.get_close_matches(eid, candidates, n=1, cutoff=0.75)
            out.append({"entity_id": eid, "suggestion": best[0] if best else None})
        return out
