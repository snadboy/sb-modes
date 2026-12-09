"""The running state of SB Modes: the saved table, the active mode, the behaviour each
zone runs, and the table's problems.

One Runtime per (single) config entry. The table lives in a Store, not in the entry's
options, because it is a structured document edited as a whole and saved only when it
validates. Entities subscribe with add_listener() and re-render on any change.

Behaviours start once Home Assistant has started plus a settle period (sensor states
are still loading before that), and are restarted, for every zone, on each mode change.
A table change reloads the entry, which stops and starts them too.
"""

from __future__ import annotations

import copy

import json
import logging
import re
from collections import deque
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CALLBACK_TYPE, Context, CoreState, HassJob, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_call_later, async_track_point_in_time, async_track_state_change_event, async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from . import activity, driver
from .behaviours import KINDS, Behaviour, Disabled, HandsOff, Held, Overlaid
from .bookkeeping import Keeper, describe_hold, hand_max_minutes, release_delay
from .follow import Follower
from .autooff import AutoOff
from .exhaust import Exhaust
from .addons import LightsAddon
from .replay import ReplayAddon
from .buttons import Buttons
from .overlay import Overlay
from . import presence
from .const import (
    ALERT_GRACE_SECONDS, CHECK_SECONDS, DOMAIN, EVENT_MODE_CHANGED, ISSUE_ID, STARTUP_SETTLE_SECONDS, STORE_KEY,
    STORE_VERSION,
)
from .model import (
    default_config, find, migrate_rooms, mode_ids, next_change, resolve, rule_day_sets, scheduled_mode, when_matches,
    zone_addons,
)
from .validate import check_config
from .zones import area_entities, watched_lights, zone_entities

_LOGGER = logging.getLogger(__name__)
HOLDS = ("next", "timed", "paused")


def state_lookup(hass: HomeAssistant) -> Callable[[str], str | None]:
    """state_of() for validation: a registered entity with no state yet (its integration
    still loading) reads 'unavailable', not missing; one disabled in Home Assistant reads
    'disabled' — out of service: skipped, and neither an error nor a warning (2026-11-01)."""
    reg = er.async_get(hass)

    def state_of(eid: str) -> str | None:
        if (st := hass.states.get(eid)) is not None:
            return st.state
        if (e := reg.async_get(eid)) is not None:
            return "disabled" if e.disabled_by else "unavailable"
        return None

    return state_of


def area_lookup(hass: HomeAssistant) -> Callable[[str], bool]:
    reg = ar.async_get(hass)
    return lambda area_id: isinstance(area_id, str) and reg.async_get_area(area_id) is not None


class Runtime:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.store: Store = Store(hass, STORE_VERSION, STORE_KEY)
        self.config: dict[str, Any] = default_config()
        self.mode: str | None = None
        self.mode_since: str | None = None                 # ISO time the mode last changed
        self.manual: dict | None = None                    # {"hold": next|timed|paused, "since", "until"}
        self.prev_mode: str | None = None                  # the mode before this one (wake sequences)
        self._day_sets: dict[str, set[date]] = {}         # day set → dates in it, within _day_window
        self._day_window: tuple[date, date] | None = None
        self._calendar_wait = False                        # catch-up held until the day sets load
        self._sched_unsub: CALLBACK_TYPE | None = None
        self._hold_unsub: CALLBACK_TYPE | None = None
        self._occ_unsub: CALLBACK_TYPE | None = None
        self.errors: list[str] = []
        self.out_of_service: list[dict] = []           # [{entity_id, name}] disabled in HA, named in the table
        self.warnings: list[str] = []
        self.ready = False                                # behaviours may run
        self.own_contexts: deque[str] = deque(maxlen=500)  # ids of the contexts of our own calls
        self._ctx_targets: dict[str, frozenset[str]] = {}  # our context id → the entities it set
        self._followers: dict[str, Follower] = {}
        self._overlays: dict[str, Overlay] = {}
        self._buttons: dict[str, Buttons] = {}
        self._autooff: dict[str, AutoOff] = {}
        self._exhaust: dict[str, list[Exhaust]] = {}
        self._lights_addons: dict[str, list[LightsAddon]] = {}   # zone → its "lights" add-ons
        self.media_left: dict[str, datetime] = {}          # media player → when it stopped being watched
        self.daylight: dict[str, tuple] = {}              # zone → (last reading with its lights off, when)
        self._behaviours: dict[str, Behaviour] = {}
        self.keeper = Keeper(self)
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._started_unsub: CALLBACK_TYPE | None = None
        self._grace: CALLBACK_TYPE | None = None
        # a reload (every save) makes a new Runtime: pick up the issue the old one raised, or no
        # later check would ever remove it (2026-11-19, a fixed table left its Repairs issue up)
        self._issue_raised = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is not None

    # ── lifecycle ────────────────────────────────────────────────────────────
    async def async_load(self) -> None:
        stored = await self.store.async_load()
        if stored is None:
            await self.store.async_save(self.config)     # seed: four hands_off modes, no zones
        else:
            self.config = stored
            await self._migrate_rooms()
        await self.keeper.async_load()

    async def _migrate_rooms(self) -> None:
        """Rooms' own light / sensor lists to {"exclude", "add"} (0.46.1), the table and any editor
        draft, keeping the table as it was in `sb_modes.backup_0_46` first."""
        found = lambda areas: area_entities(self.hass, areas)  # noqa: E731
        before = copy.deepcopy(self.config)
        if migrate_rooms(self.config, found):
            backup = Store(self.hass, 1, f"{DOMAIN}.backup_0_46")
            if await backup.async_load() is None:
                await backup.async_save(before)
            await self.store.async_save(self.config)
            _LOGGER.info("SB Modes: rooms' light and sensor lists converted (backup in .storage/%s.backup_0_46)", DOMAIN)
        draft_store = Store(self.hass, 1, f"{DOMAIN}.draft")
        draft = await draft_store.async_load()
        if isinstance(draft, dict) and isinstance(draft.get("config"), dict) and migrate_rooms(draft["config"], found):
            await draft_store.async_save(draft)

    @callback
    def start(self) -> None:
        self.check()
        self._unsubs.append(async_track_time_interval(
            self.hass, self._tick, timedelta(seconds=CHECK_SECONDS), cancel_on_shutdown=True))
        if self.hass.state is CoreState.running:
            self._set_ready()
        else:
            # kept apart from _unsubs: once fired, a listen_once must not be removed again
            # (HA logs "Unable to remove unknown job listener" when the entry later unloads)
            self._started_unsub = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self._started)

    @callback
    def _started(self, _event) -> None:
        self._started_unsub = None
        self._unsubs.append(async_call_later(
            self.hass, STARTUP_SETTLE_SECONDS, HassJob(self._settled, cancel_on_shutdown=True)))

    @callback
    def _settled(self, _now) -> None:
        self._set_ready()

    @callback
    def _set_ready(self) -> None:
        self.ready = True
        self._restart_behaviours()
        self.hass.async_create_task(self.async_refresh_day_sets(), "sb_modes day sets")
        self._unsubs.append(async_track_time_interval(
            self.hass, self._refresh_tick, timedelta(hours=1), cancel_on_shutdown=True))

    @callback
    def _refresh_tick(self, _now) -> None:
        self.hass.async_create_task(self.async_refresh_day_sets(), "sb_modes day sets")

    # ── resolvers for the schedule: sun times, day sets (SB Scheduler calendars) ──
    def sun(self, event: str, day: date):
        return get_astral_event_date(self.hass, event, day)

    def in_set(self, day_set: str, day: date) -> bool | None:
        dates = self._day_sets.get(day_set)
        if dates is None or self._day_window is None or not self._day_window[0] <= day <= self._day_window[1]:
            return None
        return day in dates

    def _day_set_entity(self, day_set: str) -> str | None:
        """The calendar SB Scheduler publishes for a day set (attribute day_set_id)."""
        for st in self.hass.states.async_all("calendar"):
            if st.attributes.get("day_set_id") == day_set:
                return st.entity_id
        return None

    async def async_refresh_day_sets(self) -> None:
        """Read which dates each day set the schedule uses holds, from its calendar."""
        wanted = rule_day_sets(self.config)
        today = dt_util.now().date()
        lo, hi = today - timedelta(days=9), today + timedelta(days=10)
        found = await self.async_read_day_sets(wanted, lo, hi)
        self._day_sets, self._day_window = found, (lo, hi)
        if wanted and not wanted <= set(found):
            # not all calendars there yet (SB Scheduler still starting): try again in a minute
            self._unsubs.append(async_call_later(self.hass, 60, HassJob(self._refresh_tick, cancel_on_shutdown=True)))
            return
        self._after_day_sets()

    def day_set_choices(self) -> list[dict]:
        """The day sets SB Scheduler publishes (its calendars' day_set_id), for the editor."""
        return sorted(({"id": st.attributes["day_set_id"], "name": st.name} for st in self.hass.states.async_all("calendar")
                       if st.attributes.get("day_set_id")), key=lambda x: x["name"])

    async def async_read_day_sets(self, wanted, lo: date, hi: date) -> dict[str, set[date]]:
        """{day set: its dates within [lo, hi]} read from SB Scheduler's calendars; day sets
        whose calendar is missing or not answering are left out."""
        found: dict[str, set[date]] = {}
        for ds in wanted:
            eid = self._day_set_entity(ds)
            if eid is None:
                continue
            try:
                res = await self.hass.services.async_call(
                    "calendar", "get_events", {"entity_id": eid,
                                               "start_date_time": dt_util.start_of_local_day(lo).isoformat(),
                                               "end_date_time": dt_util.start_of_local_day(hi + timedelta(days=1)).isoformat()},
                    blocking=True, return_response=True)
            except Exception:  # noqa: BLE001 — a calendar not ready yet; the next refresh retries
                _LOGGER.debug("SB Modes: could not read %s", eid, exc_info=True)
                continue
            dates: set[date] = set()
            for ev in (res or {}).get(eid, {}).get("events", []):
                start, end = dt_util.parse_date(str(ev["start"])[:10]), dt_util.parse_date(str(ev["end"])[:10])
                if start is None or end is None:
                    continue
                d = start
                while d < end or d == start:
                    dates.add(d)
                    d += timedelta(days=1)
            found[ds] = dates
        return found

    @callback
    def _after_day_sets(self) -> None:
        if self._calendar_wait:
            self._calendar_wait = False
            self._catch_up(source="startup")
        self._arm_schedule()
        for lst in self._lights_addons.values():         # their When's days are known now: next runs
            for a in lst:
                a.start()
        for ov in self._overlays.values():
            ov.regate()
        self.notify()

    @callback
    def _tick(self, _now) -> None:
        self.check()
        for ov in list(self._overlays.values()):         # an overlay's When window may open or close
            ov.regate()

    @callback
    def stop(self) -> None:
        if self._started_unsub is not None:
            self._started_unsub()
            self._started_unsub = None
        for unsub in self._unsubs:
            try:
                unsub()
            except ValueError:                           # a listen_once that already fired
                pass
        self._unsubs.clear()
        for name in ("_sched_unsub", "_hold_unsub", "_occ_unsub"):
            if getattr(self, name):
                getattr(self, name)()
                setattr(self, name, None)
        self._cancel_grace()
        self._stop_behaviours()
        for f in [*self._followers.values(), *self._overlays.values(), *self._buttons.values(), *self._autooff.values(),
                  *(a for lst in self._lights_addons.values() for a in lst),
                  *(a for lst in self._exhaust.values() for a in lst)]:
            f.stop()
        self._followers.clear()
        self._overlays.clear()
        self._buttons.clear()
        self._autooff.clear()
        self._lights_addons.clear()
        self._exhaust.clear()                            # (left out until 0.48.10: a save left them running)
        self.keeper.stop()

    # ── the table ────────────────────────────────────────────────────────────
    def validate(self, config: Any) -> tuple[list[str], list[str]]:
        return check_config(config, state_lookup(self.hass), area_lookup(self.hass),
                            lambda areas: zone_entities(self.hass, areas),
                            lambda ds: self._day_set_entity(ds) is not None)

    async def async_save(self, config: dict[str, Any]) -> list[str]:
        """Save a table that has no errors (the caller checked); returns its warnings.
        The entry reloads afterwards, so zones added or removed become entities."""
        errors, warnings = self.validate(config)
        if errors:
            raise ValueError(" ".join(errors))
        await self.store.async_save(config)
        self.config = config
        return warnings

    @property
    def mode_ids(self) -> list[str]:
        return mode_ids(self.config)

    @property
    def fallback(self) -> str | None:
        fb = self.config.get("fallback_mode")
        if fb in self.mode_ids:
            return fb
        return self.mode_ids[0] if self.mode_ids else None

    def mode_name(self, mode_id: str | None) -> str | None:
        m = find(self.config.get("modes"), mode_id) if mode_id else None
        return (m.get("name") or mode_id) if m else None

    def zones(self) -> list[dict]:
        return [z for z in self.config.get("zones") or [] if isinstance(z, dict) and z.get("id")]

    def takes_over(self) -> dict[str, list[dict]]:
        """Per mode, the zones it controls (behaviour other than hands_off), for the panel's
        "switch to …?" confirmation."""
        out: dict[str, list[dict]] = {}
        for m in self.mode_ids:
            out[m] = [{"zone": z.get("name") or z["id"], "behaviour": picked["behaviour"]}
                      for z in self.zones()
                      if (picked := resolve(self.config, m, z["id"])) and picked["behaviour"] != "hands_off"]
        return out

    @property
    def schedule_state(self) -> str:
        """on_schedule | held_until_next | held_timed | paused | no_schedule."""
        if self.manual:
            return {"next": "held_until_next", "timed": "held_timed", "paused": "paused"}[self.manual["hold"]]
        return "on_schedule" if self.config.get("schedule") else "no_schedule"

    def deviations(self) -> list[dict]:
        """Everything that is not as the table and schedule would have it, each with its type:
        mode_hold (the mode set by hand), zone_hold (a zone held), changed_by_hand (a light)."""
        out: list[dict] = []
        if self.manual:
            out.append({"type": "mode_hold", "mode": self.mode, "hold": self.manual["hold"],
                        "since": self.manual.get("since"), "until": self.manual.get("until")})
        names = {z["id"]: z.get("name") or z["id"] for z in self.zones()}
        for zid, h in self.keeper.holds.items():
            out.append({"type": "zone_hold", "zone": zid, "zone_name": names.get(zid, zid), "hold": h["hold"],
                        "since": h.get("since"), "until": h.get("until")})
        for zid, lights in self.keeper.overrides.items():
            for light, o in lights.items():
                out.append({"type": "changed_by_hand", "zone": zid, "zone_name": names.get(zid, zid), "entity": light,
                            "by": o.get("by"), "since": o.get("since")})
        return out

    def zone_control(self, zone_id: str) -> str:
        if self.keeper.held(zone_id):
            return "held"
        return "by_hand" if self.keeper.overridden(zone_id) else "auto"

    def occupied(self, sources: list[str]) -> bool:
        return presence.occupied(self.hass, sources)

    def vacant_since(self, sources: list[str]):
        return presence.vacant_since(self.hass, sources, self.media_left)

    def _occupancy(self, sensors: list[str]) -> tuple[str | None, str | None]:
        """("occupied" | "vacant" | "unknown", since when) from the zone's occupancy sensors.
        Occupied since the earliest sensor still on; vacant since the last one went off."""
        states = [self.hass.states.get(s) for s in sensors]
        if not states:
            return None, None
        here = [st for st in states if presence.present(st) is True]
        if here:
            return "occupied", min(st.last_changed for st in here).isoformat()
        if (since := self.vacant_since(sensors)) is not None:
            return "vacant", since.isoformat()
        return "unknown", None

    def zone_by_mode(self, zone_id: str) -> dict[str, dict]:
        """{mode id: {behaviour, params, source}} for one zone, every mode."""
        return {m: picked for m in self.mode_ids if (picked := resolve(self.config, m, zone_id))}

    def zone_state(self, zone_id: str) -> dict | None:
        """What the zone runs now, for its sensor: the resolved choice plus live status."""
        picked = resolve(self.config, self.mode, zone_id) if self.mode else None
        if picked is None:
            return None
        b = self._behaviours.get(zone_id)
        picked["status"] = b.status if b else "waiting for start-up"
        picked["entities"] = b.entities if b else {}
        picked["occupancy"], picked["occupancy_since"] = self._occupancy(b.entities.get("occupancy", []) if b else [])
        ov = self._overlays.get(zone_id)
        picked["overlay"] = {"entity": ov.entity, "entities": ov.entities, "state": ov.state, "holding": ov.holding} if ov else None
        picked["hold"] = self.keeper.held(zone_id)
        # lights turned off by hand that stay off until someone comes back (bookkeeping.py)
        lit = self.lit_when_empty(zone_id)
        picked["overrides"] = {e: {**o, "until_back": bool(o.get("off")) and e in lit}
                               for e, o in self.keeper.overridden(zone_id).items()}
        return picked

    # ── the active mode ──────────────────────────────────────────────────────
    @callback
    def restore_mode(self, last: str | None, since: str | None = None, manual: dict | None = None,
                     previous: str | None = None) -> None:
        """At startup (and after a table reload): the last mode, when it began and any manual hold,
        then catch up with the schedule — HA may have been down across a scheduled change."""
        if last in self.mode_ids:
            self.mode, self.mode_since = last, since or dt_util.utcnow().isoformat()
        else:
            self.mode, self.mode_since = self.fallback, dt_util.utcnow().isoformat()
        self.manual = manual if isinstance(manual, dict) and manual.get("hold") in HOLDS else None
        self.prev_mode = previous if previous in self.mode_ids else None
        self.keeper.restored(self.mode)
        if rule_day_sets(self.config) and not self._day_sets:
            self._calendar_wait = True                   # catch up once the calendars are read
        else:
            self._catch_up(source="startup", restart=False)
        self._arm_hold()
        self._arm_schedule()
        self._restart_behaviours()

    @callback
    def set_mode(self, mode_id: str, hold: str | int = "next") -> None:
        """A MANUAL mode change (the select, the panel, voice, an automation). `hold` says how long
        it beats the schedule: "next" until the next scheduled change, minutes (int) for that long
        then back to the scheduled mode, or "paused" until resume_schedule()."""
        if mode_id not in self.mode_ids:
            raise ValueError(f"“{mode_id}” is not a defined mode.")
        now = dt_util.utcnow()
        if isinstance(hold, int) and not isinstance(hold, bool):
            self.manual = {"hold": "timed", "since": now.isoformat(), "until": (now + timedelta(minutes=hold)).isoformat()}
        elif hold in ("next", "paused"):
            self.manual = {"hold": hold, "since": now.isoformat(), "until": None}
        else:
            raise ValueError(f"Unknown hold {hold!r}: next, paused or a number of minutes.")
        self._arm_hold()
        if not self._switch(mode_id, "manual"):
            self.notify()

    @callback
    def resume_schedule(self) -> None:
        """End any manual hold and go to the mode the schedule says now."""
        self.manual = None
        self._arm_hold()
        if not self._catch_up(source="resume"):
            self.notify()

    @property
    def scheduled(self) -> tuple[str | None, Any]:
        return scheduled_mode(self.config, dt_util.now(), self.in_set, self.sun)

    @property
    def upcoming(self) -> tuple[str | None, Any]:
        return next_change(self.config, dt_util.now(), self.in_set, self.sun)

    @callback
    def _switch(self, mode_id: str, source: str, restart: bool = True) -> bool:
        """Make mode_id the active mode; False when it already is."""
        if mode_id == self.mode:
            return False
        old, self.mode = self.mode, mode_id
        self.prev_mode = old
        self.mode_since = dt_util.utcnow().isoformat()
        ended = self.keeper.mode_changed()
        self.hass.bus.async_fire(EVENT_MODE_CHANGED, {"from": old, "to": mode_id, "source": source})
        how = {"manual": "by hand", "schedule": "on schedule", "startup": "catching up at start-up",
               "resume": "back on schedule", "hold_ended": "the hand-set mode's time is up"}.get(source, source)
        self.log("mode", None, f"{self.mode_name(old) or old or '—'} → {self.mode_name(mode_id)} ({how})"
                 + (f"; {ended}" if ended else ""))
        if restart:
            self._restart_behaviours()
        for lst in list(self._lights_addons.values()):  # add-ons triggered by a mode beginning / ending
            for a in lst:
                a.mode_changed(old, mode_id)
        if self.ready:
            for zone in self.zones():                    # each room's Mode starts column
                targets = (zone.get("mode_starts") or {}).get(mode_id)
                if targets and zone.get("enabled") is not False:
                    self.apply(targets, f"{zone['id']}: {self.mode_name(mode_id)} begins", zone["id"])
        self.notify()
        return True

    @callback
    def _catch_up(self, source: str = "schedule", restart: bool = True) -> bool:
        """Follow the schedule unless a manual hold still stands. True when the mode changed."""
        if self._calendar_wait:
            return False
        sched, at = self.scheduled
        if sched is None or sched not in self.mode_ids:
            return False
        m, now = self.manual, dt_util.utcnow()
        if m:
            if m["hold"] == "paused":
                return False
            if m["hold"] == "timed" and m.get("until") and dt_util.parse_datetime(m["until"]) > now:
                return False
            if m["hold"] == "next" and at is not None and at <= dt_util.parse_datetime(m["since"]):
                return False                         # no scheduled change since the manual one
            self.manual = None
        return self._switch(sched, source, restart)

    @callback
    def _arm_schedule(self) -> None:
        if self._sched_unsub:
            self._sched_unsub()
            self._sched_unsub = None
        _mode, when = self.upcoming
        if when is not None:
            self._sched_unsub = async_track_point_in_time(self.hass, self._schedule_due, when)

    @callback
    def _schedule_due(self, _now) -> None:
        self._sched_unsub = None
        if not self._catch_up():
            self.notify()                            # a held change still moves "next change"
        self._arm_schedule()

    @callback
    def _arm_hold(self) -> None:
        if self._hold_unsub:
            self._hold_unsub()
            self._hold_unsub = None
        m = self.manual
        if m and m["hold"] == "timed" and m.get("until"):
            self._hold_unsub = async_track_point_in_time(self.hass, self._hold_over, dt_util.parse_datetime(m["until"]))

    @callback
    def _hold_over(self, _now) -> None:
        self._hold_unsub = None
        self.manual = None
        if not self._catch_up(source="hold_ended"):
            self.notify()

    # ── behaviours ───────────────────────────────────────────────────────────
    @callback
    def _restart_behaviours(self) -> None:
        self._stop_behaviours()
        if self.ready and not (self._followers or self._overlays or self._buttons or self._autooff or self._lights_addons
                               or self._exhaust):
            self._restart_followers()
        for ov in self._overlays.values():               # a When that names modes: before the zones start
            ov.regate(restart=False)
        if self.ready and self.mode:
            for zone in self.zones():
                self._start_zone(zone)
        for a in self._autooff.values():                 # after the zones: they know their presence sensors
            a.stop()
            a.start()
        for lst in self._lights_addons.values():         # (re)armed: times, and sequences under way
            for a in lst:
                a.start()
        self._rewatch()
        self.notify()

    @callback
    def _start_zone(self, zone: dict) -> None:
        picked = resolve(self.config, self.mode, zone["id"]) or {}
        ov = self._overlays.get(zone["id"])
        if zone.get("enabled") is False:
            kind = Disabled
        elif self.keeper.held(zone["id"]):
            kind = Held
        elif ov is not None and ov.holding:
            kind = Overlaid
        else:
            kind = KINDS.get(picked.get("behaviour") or "", HandsOff)
        entities = zone_entities(self.hass, zone.get("areas") or [], zone.get("lights"),
                                 zone.get("occupancy"), zone.get("illuminance"))
        if ov is not None and ov.presence and ov.entities:
            entities["occupancy"] = [*entities["occupancy"], *ov.entities]   # the TV on = someone watching
        b = kind(self, zone, picked.get("params") or {}, entities)
        self._behaviours[zone["id"]] = b
        b.start()

    @callback
    def restart_zone(self, zone_id: str) -> None:
        """One zone's behaviour again, for the current mode (after a hold or a release)."""
        if (b := self._behaviours.pop(zone_id, None)) is not None:
            b.stop()
        zone = next((z for z in self.zones() if z["id"] == zone_id), None)
        if zone and self.ready and self.mode:
            self._start_zone(zone)
        self._rewatch()
        self.notify()

    @callback
    def _rewatch(self) -> None:
        """Watch the lights of every zone whose behaviour acts, for changes made by hand; and
        every zone's occupancy sensors, so 'vacant since' / 'occupied since' stay current."""
        if self._occ_unsub:
            self._occ_unsub()
            self._occ_unsub = None
        occ = sorted({s for b in self._behaviours.values() for s in b.entities.get("occupancy", [])})
        if occ:
            self._occ_unsub = async_track_state_change_event(self.hass, occ, self._occupancy_changed)
        watch = {}
        for zid, b in self._behaviours.items():
            if b.name in ("hands_off", "held", "timed_off"):
                continue                                 # (an overlay-held zone IS watched; timed_off expects hands)
            picked = resolve(self.config, self.mode, zid) or {}
            watch[zid] = {"lights": watched_lights(self.hass, b.entities.get("lights", [])), "occupancy": b.entities.get("occupancy", []),
                          "delay": release_delay(picked.get("behaviour"), picked.get("params") or {}),
                          "max": hand_max_minutes(b.zone)}
        self.keeper.watch(watch)

    def targets_of(self, ctx_id: str | None) -> frozenset[str]:
        """The entities one of our own commands set (empty for anyone else's context)."""
        return self._ctx_targets.get(ctx_id or "", frozenset())

    def overlay_of(self, zone_id: str) -> Overlay | None:
        return self._overlays.get(zone_id)

    @callback
    def _restart_followers(self) -> None:
        """Followers and overlays: zone-level, independent of the mode's behaviour."""
        for f in self._followers.values():
            f.stop()
        self._followers.clear()
        for o in [*self._overlays.values(), *self._buttons.values(), *self._autooff.values(),
                  *(a for lst in self._lights_addons.values() for a in lst),
                  *(a for lst in self._exhaust.values() for a in lst)]:
            o.stop()
        self._exhaust.clear()
        self._overlays.clear()
        self._buttons.clear()
        self._autooff.clear()
        self._lights_addons.clear()
        if not self.ready:
            return
        for zone in self.zones():
            if zone.get("enabled") is False:
                continue                                 # a room switched off runs no add-ons
            addons = [a for a in zone_addons(zone) if a.get("enabled", True)]
            of = lambda t: [a for a in addons if a.get("type") == t]   # noqa: E731
            zid = zone["id"]
            if rules := of("auto_off"):
                self._autooff[zid] = AutoOff(self, zone, rules)          # started with the behaviours
            if presses := of("button"):
                b = Buttons(self, zone, {a["entity"]: a.get("presses") or {} for a in presses if a.get("entity")},
                            {a["entity"]: a.get("when") for a in presses if a.get("entity")})
                self._buttons[zid] = b
                b.start()
            if whiles := of("while"):
                o = Overlay(self, zone, whiles[0])                       # one per room (validation)
                self._overlays[zid] = o
                o.start()
            if follows := of("follow"):
                f = Follower(self, zone, follows[0])
                self._followers[zid] = f
                f.start()
            runners = [LightsAddon(self, zone, a) for a in of("lights")] + [ReplayAddon(self, zone, a) for a in of("replay")]
            if runners:
                self._lights_addons[zid] = runners
            if fans := [Exhaust(self, zone, a) for a in of("exhaust")]:
                self._exhaust[zid] = fans
                for x in fans:
                    x.start()

    @callback
    def _occupancy_changed(self, _event) -> None:
        self.notify()

    @callback
    def _stop_behaviours(self) -> None:
        for b in self._behaviours.values():
            b.stop()
        self._behaviours.clear()

    @callback
    def apply(self, targets: dict[str, dict], why: str, zone_id: str | None = None) -> None:
        """Send targets through the driver, under a context remembered as our own. Lights
        changed by hand in the zone are left out."""
        left: dict[str, dict] = {}
        if zone_id is not None:
            if self.keeper.held(zone_id):
                if changing := self._changing(targets):
                    self.log("skipped", zone_id, f"{activity.strip_zone(why, zone_id)} — held, nothing sent "
                             f"({activity.summary(self.hass, changing, self._zone_name(zone_id))})", changing)
                return
            skip = self.keeper.overridden(zone_id)
            # a group counts as changed by hand when any of its members is (the Basement Bath's
            # rule turns off its light group: that must not undo the vanity a person turned on)
            left = {e: t for e, t in targets.items() if e in skip or self._members(e) & skip.keys()}
            targets = {e: t for e, t in targets.items() if e not in left}
        note = None
        if left_changing := self._changing(left):
            note = "left alone, changed by hand: " + ", ".join(
                activity.short_name(self.hass, e, self._zone_name(zone_id)) for e in left_changing)
        self.send(targets, why, zone_id, note)

    def _members(self, entity_id: str) -> set[str]:
        """A group's members (its `entity_id` attribute); empty for anything else."""
        st = self.hass.states.get(entity_id)
        members = st.attributes.get("entity_id") if st is not None else None
        return set(members) if isinstance(members, (list, tuple)) else set()

    def _changing(self, targets: dict[str, dict]) -> dict[str, dict]:
        """The targets that would actually change something (the driver's plan)."""
        return {e: t for e, t in targets.items() if driver.needs(self.hass, e, t or {})}

    @callback
    def send(self, targets: dict[str, dict], why: str, zone_id: str | None = None, note: str | None = None,
             cascade: bool = True) -> Context | None:
        """apply() without the held / by-hand filter — for a person's own button press."""
        changing = self._changing(targets)
        if not changing:
            if note:
                self.log("skipped", zone_id, f"{activity.strip_zone(why, zone_id)} — {note}")
            return None
        self.keeper.commanded(targets)
        ctx = Context()
        self.own_contexts.append(ctx.id)
        # the whole command, not just what changes: following stands aside when our command set
        # its followers, even ones already there (Overnight's dark)
        self._ctx_targets[ctx.id] = frozenset(targets)
        if len(self._ctx_targets) > 500:                 # keep it as bounded as own_contexts
            for old in list(self._ctx_targets)[:-500]:
                self._ctx_targets.pop(old, None)
        text = f"{activity.strip_zone(why, zone_id)} → {activity.summary(self.hass, changing, self._zone_name(zone_id))}"
        self.log("command", zone_id, text + (f" ({note})" if note else ""), changing, ctx)
        _LOGGER.debug("SB Modes: %s → %s", why, targets)
        self.hass.async_create_task(driver.apply(self.hass, changing, ctx), f"sb_modes apply {why}")
        if cascade and zone_id in self._autooff and any((t or {}).get("state") == "off" for t in changing.values()):
            sources = self.zone_presence(zone_id)
            if sources and self.vacant_since(sources) is not None:
                self._autooff[zone_id].empty_setting_applied()   # the lamp goes with the others
        return ctx

    def when_ok(self, when: dict | None) -> bool:
        """Does an add-on's When hold now?"""
        return when_matches(self.config, when, self.mode, dt_util.now(), self.in_set)

    def addon_status(self, zone_id: str) -> dict[str, str]:
        """Add-on id → a few words for the card: next run, running, active…"""
        out = {a.id: a.status() for a in [*self._lights_addons.get(zone_id, []), *self._exhaust.get(zone_id, [])]}
        if (ov := self._overlays.get(zone_id)) is not None:
            out[ov.id] = ("active: " + (ov.state or "")) if ov.holding else ("" if ov.active else "not now")
        return out

    @callback
    def hold_or_release(self, zone_id: str, action: dict, by: str) -> None:
        """An add-on's hold / release step: as a button press does it (flash, then targets)."""
        b = self._buttons.get(zone_id) or Buttons(self, {"id": zone_id}, {})
        b._act(action, by=by)

    @callback
    def set_level(self, zone_id: str, pct: int, hold: str | int = "next", by: str = "card") -> None:
        """A room's dimmable lights to one level, and the room held (the card's room slider; 0 = off).
        On/off lights and switches are left alone: they have switch_lights."""
        targets = {eid: {"state": "off"} if pct <= 0 else {"brightness_pct": pct}
                   for eid in self.zone_dimmable(zone_id)}
        if not targets:
            raise ValueError(f"{zone_id} has no dimmable lights")
        self._hold_for_lights(zone_id, hold, by)         # first: the rule sends nothing meanwhile
        self.send(targets, f"dimmable lights to {pct}% by {by}" if pct > 0 else f"dimmable lights off by {by}", zone_id)

    @callback
    def switch_lights(self, zone_id: str, on: bool, hold: str | int = "next", by: str = "card") -> None:
        """A room's on/off lights (those that cannot dim, and switches) on or off, and the room held."""
        dims = set(self.zone_dimmable(zone_id))
        targets = {eid: {"state": "on" if on else "off"} for eid in self.zone_lights(zone_id) if eid not in dims}
        if not targets:
            raise ValueError(f"{zone_id} has no on/off lights")
        self._hold_for_lights(zone_id, hold, by)
        self.send(targets, f"on/off lights {'on' if on else 'off'} by {by}", zone_id)

    @callback
    def set_lights(self, zone_id: str, lights: dict[str, dict], hold: str | int = "next", by: str = "card") -> None:
        """Given lights of a room to given targets, and the room held (the card's Cancel puts lights back)."""
        own = set(self.zone_lights(zone_id))
        if stray := sorted(set(lights) - own):
            raise ValueError(f"not lights of {zone_id}: {', '.join(stray)}")
        self._hold_for_lights(zone_id, hold, by)
        self.send({e: dict(t) for e, t in lights.items()}, f"lights put back by {by}", zone_id)

    def _hold_for_lights(self, zone_id: str, hold: str | int, by: str) -> None:
        """Hold the room before a light change; "keep" leaves a hold in place (else until the next mode)."""
        if hold == "keep" and self.keeper.held(zone_id):
            return
        self.keeper.hold(zone_id, "next" if hold == "keep" else hold, by=by)

    def zone_dimmable(self, zone_id: str) -> list[str]:
        """The room's lights that take a brightness: from the state, or (while unavailable) the registry."""
        reg = er.async_get(self.hass)
        out = []
        for eid in self.zone_lights(zone_id):
            if not eid.startswith("light."):
                continue
            st = self.hass.states.get(eid)
            modes = st.attributes.get("supported_color_modes") if st is not None else None
            if not modes:
                entry = reg.async_get(eid)
                modes = (entry.capabilities or {}).get("supported_color_modes") if entry else None
            if any(m != "onoff" for m in modes or []):
                out.append(eid)
        return out

    def lit_when_empty(self, zone_id: str) -> set[str]:
        b = self._behaviours.get(zone_id)
        return b.lit_when_empty() if b else set()

    def zone_presence(self, zone_id: str) -> list[str]:
        b = self._behaviours.get(zone_id)
        return list(b.entities.get("occupancy", [])) if b else []

    def zone_empty_delay(self, zone_id: str) -> float:
        """Minutes this zone counts as 'empty' after (its behaviour's own delay)."""
        picked = (resolve(self.config, self.mode, zone_id) if self.mode else None) or {}
        return release_delay(picked.get("behaviour"), picked.get("params") or {})

    # ── activity ─────────────────────────────────────────────────────────────
    @callback
    def log(self, kind: str, zone_id: str | None, text: str, entities=(), context: Context | None = None) -> None:
        """One line of activity (activity.py): to the Logbook and the card's Activity section."""
        activity.fire(self, kind, zone_id, text, entities, context)

    def _zone_name(self, zone_id: str | None) -> str | None:
        z = next((z for z in self.zones() if z["id"] == zone_id), None) if zone_id else None
        return (z.get("name") or zone_id) if z else None

    def zone_entity_id(self, zone_id: str) -> str | None:
        return er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, f"{self.entry.entry_id}_zone_{zone_id}")

    def mode_entity_id(self) -> str | None:
        return er.async_get(self.hass).async_get_entity_id("select", DOMAIN, f"{self.entry.entry_id}_mode")

    def zone_lights(self, zone_id: str) -> list[str]:
        b = self._behaviours.get(zone_id)
        return list(b.entities.get("lights", [])) if b else []

    # ── problems ─────────────────────────────────────────────────────────────
    @callback
    def check(self) -> None:
        errors, warnings = self.validate(self.config)
        oos = self._out_of_service()
        changed = (errors, warnings, oos) != (self.errors, self.warnings, self.out_of_service)
        self.errors, self.warnings, self.out_of_service = errors, warnings, oos
        if errors:
            if self._issue_raised:
                self._raise_issue()                 # keep the text current
            elif self._grace is None:
                self._grace = async_call_later(
                    self.hass, ALERT_GRACE_SECONDS, HassJob(self._grace_over, cancel_on_shutdown=True))
        else:
            self._cancel_grace()
            if self._issue_raised:
                ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ID)
                self._issue_raised = False
        if changed:
            self.notify()

    def _out_of_service(self) -> list[dict]:
        """Entities the table names that are disabled in Home Assistant, A to Z by name."""
        reg, devs = er.async_get(self.hass), dr.async_get(self.hass)
        out = []
        for eid in sorted(set(re.findall(r'"([a-z_]+\.[a-z0-9_]+)"', json.dumps(self.config)))):
            e = reg.async_get(eid)
            if e is None or not e.disabled_by:
                continue
            name = e.name or e.original_name
            dev = devs.async_get(e.device_id) if e.device_id else None
            dname = dev and (dev.name_by_user or dev.name)
            if dname and (not name or e.has_entity_name):
                name = f"{dname} {name}" if name else dname
            out.append({"entity_id": eid, "name": name or eid})
        return sorted(out, key=lambda x: x["name"].lower())

    @callback
    def _grace_over(self, _now=None) -> None:
        self._grace = None
        if self.errors:
            self._raise_issue()

    @callback
    def _raise_issue(self) -> None:
        self._issue_raised = True
        ir.async_create_issue(
            self.hass, DOMAIN, ISSUE_ID, is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING, translation_key=ISSUE_ID,
            translation_placeholders={"errors": "\n".join(f"- {e}" for e in self.errors)},
        )

    @callback
    def _cancel_grace(self) -> None:
        if self._grace is not None:
            self._grace()
            self._grace = None

    # ── listeners ────────────────────────────────────────────────────────────
    @callback
    def add_listener(self, fn: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(fn)
        return lambda: self._listeners.remove(fn)

    @callback
    def notify(self) -> None:
        for fn in list(self._listeners):
            fn()
