"""House Modes runtime.

Applies modes to partitions, with permissions, readiness, external-change
tracking, an input_select mirror, lock keypads and timers.
"""

from __future__ import annotations

import time
import uuid
import asyncio
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, Context, HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.helpers import label_registry as lr  # noqa: F401
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .house_config import (
    HISTORY_SIZE,
    slug,
    find_mode,
    normalize,
    steps_for,
    timer_due,
    permission,
    timers_for,
    derive_mode,
    open_entities,
)
from .house_notify import EVENT_TIMER, duration_text
from .house_shadow import HouseShadow

if TYPE_CHECKING:
    from .ext_websockets import ExtManager

_LOGGER = logging.getLogger(__name__)

SIGNAL_HOUSE = "house_modes_ext_house_updated"
EVENT_CHANGED = "house_modes_house_mode_changed"
EVENT_FAILED = "house_modes_house_mode_failed"
EVENT_BLOCKED = "house_modes_house_mode_blocked"
ARM_TIMEOUT = 180
# requests that aren't a person at a keypad or a screen: not repeated while a failed arm's sensors are still open
AUTO_SOURCES = ("automation", "schedule", "presence_away", "presence_home", "timer")
RETRY_AFTER_FAILURE = 15 * 60
OPEN_STATES = ("on", "open", "opening", "unlocked", "unavailable", "unknown")



SOURCE_TEXT = {
    "manual": "by hand",
    "automation": "by an automation",
    "schedule": "on schedule",
    "presence_away": "everyone left",
    "presence_home": "someone came home",
    "lock": "lock code",
    "panel_keypad": "panel keypad",
    "timer": "timer",
    "external": "the partitions were changed outside House Modes",
}


def change_message(prev: dict | None, mode: dict | None, source: str) -> tuple[str, str]:
    """Title and message of the "every change" notification, e.g. ("House Mode: Stay", "from Disarmed · timer")."""
    title = f"House Mode: {mode['name'] if mode else 'unknown'}"
    parts = [f"from {prev['name']}"] if prev else []
    parts.append(SOURCE_TEXT.get(source, source))
    return title, " · ".join(parts)

class HouseModeError(Exception):
    """Invalid request."""


class HouseModeManager:
    """Owns House Mode state; one per HA run."""

    def __init__(self, hass: HomeAssistant, ext: ExtManager) -> None:
        """Initialize."""
        self.hass = hass
        self.ext = ext
        self._lock = asyncio.Lock()
        self._applying = False
        self._unsubs: list = []
        self._timer_unsubs: dict[str, Any] = {}
        self._own_select_write: str | None = None
        # partition targets on top of the current mode (keypad actions); cleared on a mode change
        self.overrides: dict[str, str] = {}
        self.shadow_log = HouseShadow(self)
        self.last_result: dict[str, Any] | None = None
        self._changing: str | None = None  # mode id while a change is being applied
        self._last_failure: dict[str, Any] | None = None  # {"mode", "at", "open"}: the last House Mode that failed

    @property
    def shadow(self) -> bool:
        """House Modes run in shadow: evaluate and compare, change nothing."""
        s = self.settings
        return s["enabled"] and s.get("run_mode") == "shadow"

    # ------------------------------------------------------------ settings/state

    @property
    def settings(self) -> dict[str, Any]:
        """Validated settings + runtime state."""
        return normalize(self.ext.extras.data.get("house"))

    async def _store(self, data: dict) -> None:
        await self.ext.extras.async_update(house=data)
        async_dispatcher_send(self.hass, SIGNAL_HOUSE)

    async def async_save_settings(self, raw: dict) -> dict[str, Any]:
        """Validate editable settings; keep runtime state."""
        raw = dict(raw)
        for m in raw.get("modes", []):
            if not m.get("id") and m.get("name"):
                m["id"] = slug(m["name"])
        current = self.settings
        for k in ("current", "previous", "history", "pending", "source", "changed_at"):
            raw[k] = current[k]
        # the notifications are saved from the Notifications tab: a House Modes save leaves them as they are
        legacy = any(k in raw for k in ("notify_services", "notify_changes", "notify_skip_sources"))
        if "notifications" not in raw and not legacy:
            raw["notifications"] = current.get("notifications")
        clean = normalize(raw)
        if clean["current"] and not find_mode(clean, clean["current"]):
            clean["current"] = None
        await self._store(clean)
        self.async_restart()
        self.hass.async_create_task(self._sync_actions(clean), "house_modes_house_action_sync")
        return clean

    async def _sync_actions(self, settings: dict) -> None:
        """Mirror the House Mode actions onto their scripts (labels, descriptions)."""
        from .house_action_sync import async_sync_actions  # noqa: PLC0415

        res = await async_sync_actions(self.hass, settings)
        rec = getattr(self.ext, "recorder", None)
        if rec is not None:
            for err in res["errors"]:
                rec.add("house", f"House Mode action labels/descriptions not updated: {err}", level="error")

    def current(self) -> dict | None:
        """The active House Mode."""
        s = self.settings
        return find_mode(s, s["current"])

    # ------------------------------------------------------------ alarm entities

    def _entity(self, key: str):
        from .panel_config import MASTER_KEY  # noqa: PLC0415

        data = self.hass.data.get("house_modes") or {}
        if key == MASTER_KEY:
            return data.get("master")
        return (data.get("areas") or {}).get(key)

    def _target_states(self, settings: dict, extra: dict | None = None) -> dict[str, str]:
        out = {}
        keys = {k for m in settings["modes"] for k in m["targets"]} | set(extra or {})
        for k in keys:
            ent = self._entity(k)
            st = self.hass.states.get(ent.entity_id) if ent and ent.entity_id else None
            if st:
                out[k] = st.state
        return out

    def _live_states(self, settings: dict, extra: dict | None = None) -> dict[str, str]:
        """The entities' own states now (state events can arrive late)."""
        out = {}
        keys = {k for m in settings["modes"] for k in m["targets"]} | set(extra or {})
        for k in keys:
            ent = self._entity(k)
            if ent is not None and ent.entity_id and ent.alarm_state:
                out[k] = ent.alarm_state
        return out

    def _label_members(self, labels: list[str]) -> dict[str, list[str]]:
        reg = er.async_get(self.hass)
        return {
            lab: [e.entity_id for e in er.async_entries_for_label(reg, lab)]
            for lab in labels
        }

    # ------------------------------------------------------------ public API

    async def async_set_mode(
        self,
        ref: str,
        source: str = "manual",
        force: bool = False,
        replay_delay: bool = False,
        bypass: bool = False,
    ) -> dict[str, Any]:
        """Change the House Mode. Returns {"result": ...}; also kept as ``last_result`` for cards.

        ``bypass``: arm even with open zones (bypasses them; the Force arm button).
        """
        try:
            res = await self._set_mode(ref, source, force, replay_delay, bypass)
        except HouseModeError as err:
            self._last({"result": "error", "reason": str(err)}, ref, source)
            raise
        self._last(res, ref, source)
        return res

    def _last(self, res: dict, ref: str, source: str) -> None:
        mode = find_mode(self.settings, ref)
        self.last_result = {
            **res,
            "requested": mode["name"] if mode else ref,
            "source": source,
            "at": dt_util.utcnow().isoformat(),
        }
        async_dispatcher_send(self.hass, SIGNAL_HOUSE)

    async def _set_mode(  # noqa: PLR0911, PLR0912
        self,
        ref: str,
        source: str = "manual",
        force: bool = False,
        replay_delay: bool = False,
        bypass: bool = False,
    ) -> dict[str, Any]:
        """Change the House Mode (see async_set_mode)."""
        settings = self.settings
        if not settings["enabled"]:
            raise HouseModeError("House Modes are turned off")
        target = find_mode(settings, ref)
        if target is None:
            raise HouseModeError(f"unknown House Mode '{ref}'")
        if settings["current"] == target["id"]:
            return {"result": "same", "mode": target["id"]}
        if not force and (why := self._still_failing(target, source)):
            _LOGGER.info("House Mode %s not tried again (%s): %s", target["name"], source, why)
            return {"result": "skipped", "reason": why}
        if self.shadow:
            return await self.shadow_log.request(target, source, force=force, replay_delay=replay_delay)

        if not force:
            verdict, detail = permission(settings, target, source)
            if verdict == "delay" and replay_delay:
                verdict = "allow"
            if verdict == "block":
                self._event(EVENT_BLOCKED, target, source, reason=detail, what="not set")
                await self._send("blocked", target, source, reason=detail, what="not set", args={"force": target["id"]})
                return {"result": "blocked", "reason": detail}
            if verdict == "delay":
                await self._schedule(
                    {
                        "kind": "delayed",
                        "target": target["id"],
                        "source": source,
                        "context": settings["current"],
                    },
                    detail,
                )
                return {"result": "delayed", "minutes": detail}
            states = {s.entity_id: s.state for s in self.hass.states.async_all()}
            labels = target["readiness"].get("labels", [])
            opened = open_entities(
                states, target["readiness"], self._label_members(labels)
            )
            if opened:
                names = ", ".join(self._name(e) for e in opened)
                if target["readiness"]["action"] == "block":
                    self._event(EVENT_BLOCKED, target, source, reason=f"Open: {names}", what="not set")
                    await self._send("blocked", target, source, reason=f"Open: {names}", what="not set",
                                     args={"force": target["id"]})
                    return {"result": "not_ready", "open": opened}
                await self._send("blocked", target, source, reason=f"Open: {names}", what="not ready")

        async with self._lock:
            if self.settings["current"] == target["id"]:
                # asked again while a change to it was still under way (e.g. tapped twice during the exit delay)
                return {"result": "same", "mode": target["id"]}
            self._changing = target["id"]
            async_dispatcher_send(self.hass, SIGNAL_HOUSE)
            try:
                prev = find_mode(settings, settings["current"])
                await self._run_steps(prev, target, "before", source)
                return await self._apply(target, source, bypass)
            finally:
                self._changing = None
                async_dispatcher_send(self.hass, SIGNAL_HOUSE)

    @property
    def changing_to(self) -> str | None:
        """Name of the House Mode a change is under way to, else None.

        Under way = being applied, waiting (delayed request), or, in Shadow, the request being watched.
        """
        s = self.settings
        ref = self._changing
        if ref is None and self.shadow and self.shadow_log.watching:
            ref = self.shadow_log._watch["target"]["id"]
        if ref is None and not self.shadow:
            now = time.time()
            ref = next(
                (p.get("target") for p in s["pending"] if p.get("kind") == "delayed" and p.get("due", 0) > now), None
            )
        mode = find_mode(s, ref)
        return mode["name"] if mode else None

    async def _keypad_user(self) -> str | None:
        """Who armed / disarmed at the panel keypad, from its Contact ID report (envisalink_new 1.3.0+)."""
        cid = getattr(getattr(self.ext, "panel", None), "cid", None)
        if cid is None or self.shadow:
            return None
        try:
            rep = await cid.async_wait_arm_report(3)
        except Exception:
            return None
        if not rep or rep.get("user") is None:
            return None
        return f"{rep['user_name']} (user {rep['user']})" if rep.get("user_name") else f"user {rep['user']}"

    def _still_failing(self, target: dict, source: str) -> str | None:
        """An automatic request for a House Mode that just failed to arm, while what blocked it is still open.

        2026-12-13: a phone hopping between zones made the "everyone away" automation ask for Away five times in an
        hour; each try failed on the same motion sensor and sent three notifications. Manual, lock and keypad
        requests always try.
        """
        last = self._last_failure
        if source not in AUTO_SOURCES or not last or last["mode"] != target["id"]:
            return None
        if time.time() - last["at"] > RETRY_AFTER_FAILURE:
            return None
        still = [e for e in last["open"] if (st := self.hass.states.get(e)) is not None and st.state in OPEN_STATES]
        if not still:
            return None
        return "still open: " + ", ".join(self._name(e) for e in still)

    def _by_entity_id(self, entity_id: str):
        data = self.hass.data.get("house_modes") or {}
        ents = [*(data.get("areas") or {}).values(), data.get("master")]
        return next((e for e in ents if e is not None and e.entity_id == entity_id), None)

    def _alarm_name(self, entity_id: str) -> str:
        st = self.hass.states.get(entity_id)
        return (st.attributes.get("friendly_name") if st else None) or entity_id

    def _open_sensors(self, entity_ids: list[str]) -> list[str]:
        """The sensors that kept these alarm entities (from _drive) from arming: their open_sensors."""
        out: list[str] = []
        for eid in entity_ids:
            ent = self._by_entity_id(eid)
            for e in getattr(ent, "open_sensors", None) or {}:
                if e not in out:
                    out.append(e)
        return out

    def _name(self, entity_id: str) -> str:
        st = self.hass.states.get(entity_id)
        name = st.attributes.get("friendly_name") if st else None
        if not name and (ent := er.async_get(self.hass).async_get(entity_id)) is not None:
            name = ent.name or ent.original_name
        name = name or entity_id
        if st is None or st.state in ("unavailable", "unknown"):
            reg = er.async_get(self.hass).async_get(entity_id)
            if reg is None and st is None:
                name += " (no longer exists)"
            else:
                name += " (disabled)" if reg is not None and reg.disabled_by else " (unavailable)"
        return name

    async def _apply(self, target: dict, source: str, bypass: bool = False) -> dict[str, Any]:
        settings = self.settings
        before = self._target_states(settings)
        self._applying = True
        try:
            failed = await self._drive(target["targets"], bypass)
            if failed:
                opened = self._open_sensors(failed)  # before an undo clears them
                policy = target["on_failure"]
                prev = find_mode(settings, settings["current"])
                if policy == "undo":
                    await self._drive(
                        {k: v for k, v in before.items() if k in target["targets"]}
                    )
                elif policy == "previous" and prev:
                    await self._drive(prev["targets"])
                self._last_failure = {"mode": target["id"], "at": time.time(), "open": opened}
                names = ", ".join(self._name(e) for e in opened)
                what = ", ".join(self._alarm_name(k) for k in failed)
                reason = f"Did not arm {what}" + (f". Open: {names}" if names else "") + f" (on failure: {policy})"
                self._event(EVENT_FAILED, target, source, failed=failed, policy=policy, reason=reason)
                await self._send("failed", target, source, reason=reason,
                                 args={"retry": target["id"], "force_arm": target["id"]})
                if policy == "keep":
                    await self._record(None, source, result="failed")
                return {"result": "failed", "failed": failed, "policy": policy}
            self._last_failure = None
            await self._record(target["id"], source)
            return {"result": "changed", "mode": target["id"]}
        finally:
            self._applying = False

    async def async_apply_overrides(self, targets: dict[str, str]) -> list[str]:
        """Set partitions on top of the current House Mode (kept until the mode changes)."""
        self._applying = True
        try:
            failed = await self._drive(targets)
        finally:
            self._applying = False
        self.overrides.update({k: v for k, v in targets.items() if k not in failed})
        return failed

    async def _drive(self, targets: dict[str, str], bypass: bool = False) -> list[str]:
        """Bring each alarm entity to its target state. Returns keys that failed."""
        failed: list[str] = []
        waiting: dict[str, tuple[Any, str]] = {}
        for key, want in targets.items():
            ent = self._entity(key)
            if ent is None or not ent.entity_id:
                failed.append(key)
                continue
            have = ent.alarm_state
            if have == want:
                continue
            if want == "disarmed":
                await ent.async_alarm_disarm(code=None, skip_code=True)
            else:
                if have not in ("disarmed", None):
                    await ent.async_alarm_disarm(code=None, skip_code=True)
                if bypass:
                    await ent.async_handle_arm_request(want, skip_code=True, bypass_open_sensors=True)
                else:
                    await ent.async_handle_arm_request(want, skip_code=True)
            waiting[ent.entity_id] = (ent, want)
        if waiting:
            results = await self._wait(waiting)
            failed += [eid for eid, ok in results.items() if not ok]
        return failed

    async def _wait(self, waiting: dict[str, tuple[Any, str]]) -> dict[str, bool]:
        """Wait until every entity reaches its target, or fails back to disarmed."""
        results: dict[str, bool] = {}
        fut: asyncio.Future = self.hass.loop.create_future()

        def check(eid: str) -> None:
            ent, want = waiting[eid]
            state = ent.alarm_state  # the entity's own state (written to HA later)
            # "arming" counts: The alarm's exit delay runs on its own; if it is aborted,
            # external-change tracking moves the House Mode to whatever now matches.
            if state == want or (want != "disarmed" and state == "arming"):
                results[eid] = True
            elif want != "disarmed" and state == "disarmed":
                results[eid] = False
            if len(results) == len(waiting) and not fut.done():
                fut.set_result(True)

        @callback
        def changed(event: Event) -> None:
            eid = event.data["entity_id"]
            if eid not in results:
                check(eid)

        unsub = async_track_state_change_event(self.hass, list(waiting), changed)
        try:
            for eid in waiting:
                check(eid)
            if not fut.done():
                await asyncio.wait_for(fut, ARM_TIMEOUT)
        except TimeoutError:
            pass
        finally:
            unsub()
        return {eid: results.get(eid, False) for eid in waiting}

    async def _record(
        self, mode_id: str | None, source: str, result: str = "changed", arm_failed: dict | None = None
    ) -> None:
        """Record the current House Mode.

        arm_failed: {"mode": <House Mode that did not arm>, "open": [entities]} when the alarm refused to arm at
        the end of the exit delay. Then no timer goes back to that mode (it would fail the same way, again and
        again) and a "failed" notification is sent instead of "changed".
        """
        data = self.settings
        prev = data["current"]
        started = dt_util.parse_datetime(data["changed_at"]) if data.get("changed_at") else None
        lasted = (dt_util.utcnow() - started).total_seconds() if started else None
        if mode_id != prev:
            self.overrides = {}
        data["previous"] = prev
        data["current"] = mode_id
        data["source"] = source
        data["changed_at"] = dt_util.utcnow().isoformat()
        data["history"] = (
            data["history"]
            + [
                {
                    "at": data["changed_at"],
                    "from": prev,
                    "to": mode_id,
                    "source": source,
                    "result": result,
                }
            ]
        )[-HISTORY_SIZE:]
        # any change cancels timers/delayed requests that belonged to the old mode
        data["pending"] = []
        self._cancel_timers()
        mode = find_mode(data, mode_id)
        new_pending = []
        if mode:
            now = dt_util.now()
            for t in timers_for(mode, prev, now.time()):
                target = t["then"] if t["then"] != "previous" else (prev or "")
                if arm_failed and target == arm_failed["mode"]["id"]:
                    _LOGGER.info("House Mode %s did not arm: no timer back to it", arm_failed["mode"]["name"])
                    continue
                new_pending.append(
                    {
                        "id": uuid.uuid4().hex[:12],
                        "kind": "timer",
                        "due": timer_due(t, now),
                        "context": mode_id,
                        "target": t["then"]
                        if t["then"] != "previous"
                        else (prev or ""),
                        "source": "timer",
                        "notify": t["notify"],
                        "minutes": t.get("after_minutes"),
                        "at": t.get("at"),
                    }
                )
        data["pending"] = new_pending
        await self._store(data)
        for p in new_pending:
            self._arm_timer(p)
            if p["target"]:
                await self._timer_set(p, mode, notify=p["notify"])
        prev_mode = find_mode(data, prev)
        _title, change = change_message(prev_mode, mode, source)
        if source == "external" and (who := await self._keypad_user()):
            change = change.replace(SOURCE_TEXT["external"], f"at the panel keypad by {who}")
        self._event(
            EVENT_CHANGED, mode, source, previous=prev, result=result,
            previous_name=prev_mode["name"] if prev_mode else None,
            duration=round(lasted) if lasted is not None else None, change=change,
        )
        if arm_failed:
            failed = arm_failed["mode"]
            names = ", ".join(self._name(e) for e in arm_failed["open"]) or "a sensor"
            reason = f"Did not arm, open: {names}. It is not tried again on a timer."
            self._event(EVENT_FAILED, failed, source, failed=[], policy="exit_delay",
                        reason=reason)
            await self._send("failed", failed, source, reason=reason,
                             args={"retry": failed["id"], "force_arm": failed["id"]})
        elif mode_id != prev and result in ("changed", "external"):
            await self._send("changed", mode, source, previous=prev_mode, duration=lasted, change=change,
                             args={"undo": prev or ""})
        self._mirror_to_select(mode)
        self._write_mode_entities(mode, find_mode(data, prev) if mode_id != prev else None)
        if mode_id != prev and result in ("changed", "external"):
            self.hass.async_create_task(
                self._run_steps(find_mode(data, prev), mode, "after", source), "house_modes_house_steps"
            )

    async def _run_steps(self, leaving: dict | None, entering: dict | None, phase: str, source: str) -> None:
        """Run the House Mode actions (scripts; scenes from older configs) for this change and phase. Never raises."""
        steps = steps_for(leaving, entering, phase)
        if not steps:
            return
        variables = {
            "from_mode": leaving["name"] if leaving else None,
            "to_mode": entering["name"] if entering else None,
            "source": source,
        }
        rec = getattr(self.ext, "recorder", None)
        for mode, st in steps:
            eid = st["entity_id"]
            what = f"{mode['name']} · {'leaving' if st['when'] == 'leave' else 'entering'} · {phase}: {eid}"
            try:
                if eid.startswith("scene."):
                    await self.hass.services.async_call("scene", "turn_on", {"entity_id": eid}, blocking=True)
                elif st["wait"]:
                    await asyncio.wait_for(
                        self.hass.services.async_call(
                            "script", eid.split(".", 1)[1], variables, blocking=True
                        ),
                        300,
                    )
                else:
                    await self.hass.services.async_call(
                        "script", "turn_on", {"entity_id": eid, "variables": variables}, blocking=False
                    )
                if rec is not None:
                    rec.add("house", f"House Mode action ran: {what}")
            except Exception as err:  # a failing action must not stop the change or the other actions
                _LOGGER.warning("House Mode action %s failed: %s", what, err)
                if rec is not None:
                    rec.add("house", f"House Mode action failed: {what}: {err}", level="error")
                await self._send("failed", entering, source, reason=f"Script Action failed: {what}: {err}")

    def _event(
        self, event_type: str, mode: dict | None, source: str, **extra: Any
    ) -> None:
        self.hass.bus.async_fire(
            event_type,
            {
                "mode": mode["id"] if mode else None,
                "name": mode["name"] if mode else None,
                "source": source,
                **extra,
            },
        )

    async def _send(
        self,
        event: str,
        mode: dict | None,
        source: str,
        previous: dict | None = None,
        duration: float | None = None,
        args: dict[str, str] | None = None,
        **values: Any,
    ) -> None:
        """A Simple notification (house_notify.py). Never raises."""
        notifier = getattr(self.ext, "notifier", None)
        if notifier is None:
            return
        cur = find_mode(self.settings, self.settings["current"])
        await notifier.async_send(
            event,
            {
                "mode": mode["name"] if mode else "unknown",
                "mode_id": mode["id"] if mode else None,
                "previous": previous["name"] if previous else "",
                "current": cur["name"] if cur else "unknown",
                "source": SOURCE_TEXT.get(source, source),
                "source_id": source,
                "duration": duration_text(duration),
                **values,
            },
            args,
        )

    async def _timer_set(self, entry: dict, current: dict | None, notify: bool = True) -> None:
        """A timer or a delayed request was set: event (always) and notification (when the timer asks for one)."""
        tgt = find_mode(self.settings, entry["target"])
        when = f"at {entry['at']}" if entry.get("at") else f"in {entry.get('minutes')} min"
        self.hass.bus.async_fire(
            EVENT_TIMER,
            {
                "mode": entry["target"], "name": tgt["name"] if tgt else entry["target"],
                "current": current["id"] if current else None, "current_name": current["name"] if current else None,
                "when": when, "minutes": entry.get("minutes"), "at": entry.get("at"),
                "kind": entry.get("kind"), "id": entry["id"], "source": entry.get("source"),
            },
        )
        if notify:
            await self._send("timer", tgt or {"id": entry["target"], "name": entry["target"]}, entry.get("source") or
                             "timer", when=when, minutes=entry.get("minutes"),
                             args={"cancel": entry["id"], "now": entry["id"]})

    async def async_cancel_pending(self, entry_id: str) -> bool:
        """Cancel one timer or delayed request (the Cancel timer button)."""
        data = self.settings
        if not any(p["id"] == entry_id for p in data["pending"]):
            return False
        data["pending"] = [p for p in data["pending"] if p["id"] != entry_id]
        await self._store(data)
        unsub = self._timer_unsubs.pop(entry_id, None)
        if unsub:
            unsub()
        async_dispatcher_send(self.hass, SIGNAL_HOUSE)
        return True

    async def async_run_pending_now(self, entry_id: str) -> None:
        """Run one timer or delayed request now (the Do it now button)."""
        unsub = self._timer_unsubs.pop(entry_id, None)
        if unsub:
            unsub()
        await self._run_timer(entry_id)

    # ------------------------------------------------------------ timers (Phase 6)

    async def _schedule(self, entry: dict, minutes: int) -> None:
        data = self.settings
        entry = {
            "id": uuid.uuid4().hex[:12],
            "due": time.time() + minutes * 60,
            "minutes": minutes,
            "notify": True,
            **entry,
        }
        data["pending"] = [p for p in data["pending"] if p.get("kind") != "delayed"] + [
            entry
        ]
        await self._store(data)
        self._arm_timer(entry)
        await self._timer_set(entry, find_mode(data, data["current"]))

    def _arm_timer(self, entry: dict) -> None:
        when = dt_util.utc_from_timestamp(max(entry["due"], time.time() + 1))

        @callback
        def _fire(_now) -> None:
            self._timer_unsubs.pop(entry["id"], None)
            self.hass.async_create_task(
                self._run_timer(entry["id"]), "house_modes_house_timer"
            )

        self._timer_unsubs[entry["id"]] = async_track_point_in_utc_time(
            self.hass, _fire, when
        )

    def _cancel_timers(self) -> None:
        for unsub in self._timer_unsubs.values():
            unsub()
        self._timer_unsubs = {}

    async def _run_timer(self, entry_id: str) -> None:
        data = self.settings
        entry = next((p for p in data["pending"] if p["id"] == entry_id), None)
        if entry is None:
            return
        data["pending"] = [p for p in data["pending"] if p["id"] != entry_id]
        await self._store(data)
        if data["current"] != entry.get("context") or not entry.get("target"):
            return  # the mode changed meanwhile
        try:
            await self.async_set_mode(
                entry["target"],
                entry.get("source", "timer"),
                replay_delay=entry["kind"] == "delayed",
            )
        except HouseModeError as err:
            _LOGGER.warning("House Mode timer: %s", err)

    # ------------------------------------------------------------ listeners

    @callback
    def async_restart(self) -> None:
        """(Re)start listeners and timers from the stored settings."""
        self.async_stop()
        s = self.settings
        if not s["enabled"]:
            return
        shadow = s.get("run_mode") == "shadow"
        keys = {k for m in s["modes"] for k in m["targets"]}
        ents = [
            e.entity_id
            for k in keys
            if (e := self._entity(k)) is not None and e.entity_id
        ]
        if ents:
            self._unsubs.append(
                async_track_state_change_event(self.hass, ents, self._on_alarm_change)
            )
        if s.get("input_select"):
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, [s["input_select"]], self._on_input_select
                )
            )
        if s["lock_keypads"]:
            self._unsubs.append(
                self.hass.bus.async_listen("zwave_js_notification", self._on_lock)
            )
        self._unsubs.append(self.hass.bus.async_listen("house_modes_stuck_sensor", self._on_stuck))
        if shadow:
            self.shadow_log.start()
            return
        for p in s["pending"]:
            self._arm_timer(p)

    @callback
    def async_stop(self) -> None:
        """Remove listeners and timers."""
        while self._unsubs:
            self._unsubs.pop()()
        self._cancel_timers()
        self.shadow_log.stop()

    @callback
    def _on_alarm_change(self, _event: Event) -> None:
        """Keypad / card / automation changed a partition directly."""
        if self._applying or self._lock.locked():
            return
        new = _event.data.get("new_state")
        if new is None or new.state in ("arming", "pending", "triggered"):
            return
        if self.shadow:
            self.shadow_log.on_alarm_change()
            return
        s = self.settings
        live = self._live_states(s, self.overrides)
        if any(v in ("arming", "pending", "triggered") for v in live.values()):
            return  # still on its way; the final state change comes later
        derived = derive_mode(s, live, self.overrides)
        if derived != s["current"]:
            old = _event.data.get("old_state")
            open_sensors = list(new.attributes.get("open_sensors") or [])
            arm_failed = None
            if old is not None and old.state == "arming" and open_sensors and (cur := self.current()):
                # the alarm refused to arm at the end of the exit delay
                arm_failed = {"mode": cur, "open": open_sensors}
            self.hass.async_create_task(
                self._record(derived, "external", result="external", arm_failed=arm_failed)
            )

    @callback
    def _on_stuck(self, event: Event) -> None:
        """The alarm armed without a motion sensor that seems stuck: tell the House Mode notification phones."""
        if self.shadow:
            return
        d = event.data
        parts = [f"{n}: on without a change for {m} min" for n, m in zip(d.get("names") or [], d.get("minutes") or [])]
        mode = (d.get("arm_mode") or "").replace("armed_", "").replace("_", " ")
        msg = "; ".join(parts) + ". Probably stuck; it is watched again from its next change."
        notifier = getattr(self.ext, "notifier", None)
        if notifier is not None:
            self.hass.async_create_task(
                notifier.async_send_text(f"Armed {mode} without a stuck sensor", msg), "house_modes_stuck_notify"
            )

    @callback
    def _on_input_select(self, event: Event) -> None:
        new = event.data.get("new_state")
        if new is None:
            return
        if self._own_select_write == new.state:
            self._own_select_write = None
            return
        cur = self.current()
        if cur and cur["name"].lower() == new.state.lower():
            return
        ctx: Context = new.context
        source = "manual" if ctx and ctx.user_id else "automation"
        self.hass.async_create_task(self._from_select(new.state, source))

    async def _from_select(self, option: str, source: str) -> None:
        try:
            res = await self.async_set_mode(option, source)
        except HouseModeError as err:
            _LOGGER.info("input_select option %s is not a House Mode: %s", option, err)
            if self.shadow:
                self.shadow_log.not_a_mode(option)
            return
        if self.shadow:
            return
        if res["result"] in ("blocked", "failed", "not_ready"):
            self._mirror_to_select(self.current())

    def _mirror_to_select(self, mode: dict | None) -> None:
        ent = self.settings.get("input_select")
        if not ent or mode is None or self.shadow:
            return
        st = self.hass.states.get(ent)
        if st is None or st.state == mode["name"]:
            return
        if mode["name"] not in (st.attributes.get("options") or []):
            _LOGGER.warning("%s has no option '%s'", ent, mode["name"])
            return
        self._own_select_write = mode["name"]
        self.hass.async_create_task(
            self.hass.services.async_call(
                "input_select",
                "select_option",
                {"entity_id": ent, "option": mode["name"]},
            )
        )

    def _write_mode_entities(self, mode: dict | None, prev: dict | None) -> None:
        """Live: keep the user's own current / previous House Mode entities up to date."""
        if self.shadow:
            return
        s = self.settings
        for key, m in (("previous_entity", prev), ("current_entity", mode)):
            ent = s.get(key)
            if not ent or m is None:
                continue
            st = self.hass.states.get(ent)
            if st is None or st.state == m["name"]:
                continue
            if ent.startswith("input_select."):
                if m["name"] not in (st.attributes.get("options") or []):
                    _LOGGER.warning("%s has no option '%s'", ent, m["name"])
                    continue
                call = ("input_select", "select_option", {"entity_id": ent, "option": m["name"]})
            else:
                call = ("input_text", "set_value", {"entity_id": ent, "value": m["name"]})
            self.hass.async_create_task(self.hass.services.async_call(*call))

    @callback
    def _on_lock(self, event: Event) -> None:
        data = event.data
        if data.get("event_label") != "Keypad unlock operation":
            return
        user = (data.get("parameters") or {}).get("userId")
        for kp in self.settings["lock_keypads"]:
            if not kp["enabled"] or user is None:
                continue
            if kp["node_id"] == data.get("node_id"):
                locks = getattr(self.ext, "locks", None)
                if locks is not None and locks.handles(kp["node_id"], user):
                    continue  # linked User with its own keypad actions
                mode = kp["slots"].get(str(user))
                if mode:
                    self.hass.async_create_task(self._from_lock(mode))

    async def _from_lock(self, mode: str) -> None:
        try:
            await self.async_set_mode(mode, "lock")
        except HouseModeError as err:
            _LOGGER.warning("Lock keypad: %s", err)
