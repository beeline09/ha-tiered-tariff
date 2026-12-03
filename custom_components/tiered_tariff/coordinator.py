"""Keeps the state of one tariff entry and feeds its entities.

The coordinator subscribes to the source meter, hands every reading to the
engine and tells the entities when something changed. The state survives
restarts: the period-energy sensor restores it (see sensor.py) and hands it
back with :meth:`async_restore`.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
import copy
from dataclasses import replace
from datetime import datetime
import math

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, EntityStateAttribute
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
from homeassistant.util import dt as dt_util

from .calculator import TierError
from .const import (
    CONF_ENERGY_UNIT,
    CONF_INITIAL_USAGE,
    CONF_SOURCE_ENTITY,
    CONF_SOURCE_UNIQUE_ID,
    DEFAULT_ENERGY_UNIT,
    DOMAIN,
    LOGGER,
)
from .engine import TariffEngine, TariffState, ZoneError, next_zone_change
from .statistics import async_statistics_since, usage_with_tail

REFRESH_INTERVAL = dt_util.parse_duration("00:15:00")
ISSUE_SOURCE_NOT_FOUND = "source_not_found_{}"


class TieredTariffCoordinator:
    """Runtime state of one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.settings: dict = {**entry.data, **entry.options}
        try:
            self.engine = TariffEngine.from_settings(self.settings)
        except (TierError, ZoneError, KeyError, TypeError) as exc:
            LOGGER.error(
                "Invalid tariff settings of %s, falling back to a zero price: %s",
                entry.title,
                exc,
            )
            self.engine = TariffEngine.from_settings({"schedule": [{"from": None, "tiers": [{"limit": None, "price": 0.0}]}]})
        self.state = TariffState()
        self.engine.switch(self.state, self.engine.version_at(dt_util.now()))
        self.source_entity_id: str | None = None
        self.source_available = False
        self.energy_unit = str(self.settings.get(CONF_ENERGY_UNIT) or DEFAULT_ENERGY_UNIT)
        self.statistics_used: bool | None = None
        self._listeners: list[Callable[[], None]] = []
        self._unsub: list[Callable[[], None]] = []
        self._unsub_source: list[Callable[[], None]] = []
        self._unsub_schedule: Callable[[], None] | None = None
        self._restore_pending = True
        self._pending: deque[tuple[float, datetime]] = deque()

    # ----- lifecycle -------------------------------------------------------
    async def async_setup(self) -> None:
        """Start listening to the source meter and the entity registry."""
        self._unsub.append(
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._async_registry_updated)
        )
        self._unsub.append(async_track_time_interval(self.hass, self._async_tick, REFRESH_INTERVAL))
        self._async_subscribe_source()

    async def async_unload(self) -> None:
        """Stop all subscriptions."""
        while self._unsub:
            self._unsub.pop()()
        self._async_unsubscribe_source()
        self._async_cancel_schedule()
        async_delete_issue(self.hass, DOMAIN, ISSUE_SOURCE_NOT_FOUND.format(self.entry.entry_id))

    # ----- source resolution ------------------------------------------------
    def _resolve_source_entity_id(self) -> str | None:
        """Find the meter by its registry unique id first, so renames are harmless."""
        registry = er.async_get(self.hass)
        unique_id = self.settings.get(CONF_SOURCE_UNIQUE_ID)
        stored = self.settings.get(CONF_SOURCE_ENTITY)
        if unique_id:
            stored_entry = registry.async_get(stored) if stored else None
            if stored_entry is not None:
                found = registry.async_get_entity_id(
                    stored_entry.domain, stored_entry.platform, unique_id
                )
                if found is not None:
                    return found
            for registry_entry in registry.entities.values():
                if registry_entry.unique_id == unique_id and registry_entry.domain == "sensor":
                    return registry_entry.entity_id
        if stored and (self.hass.states.get(stored) is not None or registry.async_get(stored)):
            return stored
        return None

    @callback
    def _async_subscribe_source(self) -> None:
        """(Re)subscribe to the source meter and remember its current identity."""
        self._async_unsubscribe_source()
        self.source_entity_id = self._resolve_source_entity_id()
        issue_id = ISSUE_SOURCE_NOT_FOUND.format(self.entry.entry_id)
        if self.source_entity_id is None:
            self.source_available = False
            async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=IssueSeverity.ERROR,
                translation_key="source_not_found",
                translation_placeholders={
                    "entity_id": str(self.settings.get(CONF_SOURCE_ENTITY) or "?")
                },
                config_entry_id=self.entry.entry_id,
            )
            self._async_notify()
            return
        async_delete_issue(self.hass, DOMAIN, issue_id)
        registry_entry = er.async_get(self.hass).async_get(self.source_entity_id)
        if registry_entry is not None and registry_entry.unique_id:
            self._async_remember_source(self.source_entity_id, registry_entry.unique_id)
        state = self.hass.states.get(self.source_entity_id)
        if state is not None:
            self._async_read_state(state)
        self._unsub_source.append(
            async_track_state_change_event(
                self.hass, [self.source_entity_id], self._async_source_changed
            )
        )

    @callback
    def _async_remember_source(self, entity_id: str, unique_id: str) -> None:
        """Persist the current identity of the meter for the next start."""
        data = dict(self.entry.data)
        changed = False
        if data.get(CONF_SOURCE_UNIQUE_ID) != unique_id:
            data[CONF_SOURCE_UNIQUE_ID] = unique_id
            changed = True
        if data.get(CONF_SOURCE_ENTITY) != entity_id:
            data[CONF_SOURCE_ENTITY] = entity_id
            changed = True
        if changed:
            self.hass.config_entries.async_update_entry(self.entry, data=data)
            self.settings = {**self.entry.data, **self.entry.options}

    @callback
    def _async_unsubscribe_source(self) -> None:
        while self._unsub_source:
            self._unsub_source.pop()()

    @callback
    def _async_registry_updated(self, event: Event) -> None:
        """Follow a renamed, removed or re-created meter entity."""
        data = event.data
        action = data["action"]
        stored = self.settings.get(CONF_SOURCE_ENTITY)
        ours = {self.source_entity_id, stored, data.get("old_entity_id")}
        changes = data.get("changes") or {}
        if action == "create" and self.source_entity_id is None:
            # The meter was not found at start: it may be the new entity.
            self._async_subscribe_source()
            self._async_notify()
            return
        if action == "update":
            relevant = (
                data.get("entity_id") in ours
                or data.get("old_entity_id") in ours
                or changes.get("unique_id") == self.settings.get(CONF_SOURCE_UNIQUE_ID)
            )
            if "entity_id" not in changes and "unique_id" not in changes and "device_id" not in changes:
                return
        elif action in ("remove", "restore"):
            relevant = data.get("entity_id") in ours
        else:
            return
        if not relevant:
            return
        old_id = data.get("old_entity_id") if "entity_id" in changes else None
        if old_id and (old_id == self.source_entity_id or old_id == stored):
            # Home Assistant keeps the old id of a renamed meter in the Energy dashboard
            from .energy import async_rename_energy_entity  # noqa: PLC0415 - avoids a circular import

            self.hass.async_create_task(async_rename_energy_entity(self.hass, old_id, data["entity_id"]))
        self._async_subscribe_source()
        self._async_notify()

    # ----- readings -----------------------------------------------------------
    @callback
    def _async_source_changed(self, event: Event) -> None:
        new_state: State | None = event.data.get("new_state")
        if new_state is None:
            self.source_available = False
            self._async_notify()
            return
        self._async_read_state(new_state)

    @callback
    def _async_read_state(self, state: State) -> None:
        unit = state.attributes.get(EntityStateAttribute.UNIT_OF_MEASUREMENT)
        if isinstance(unit, str) and unit:
            self.energy_unit = unit
        if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self.source_available = False
            self._async_notify()
            return
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value):
            return
        self.source_available = True
        now = dt_util.now()
        if self._restore_pending:
            # The restored state is not in yet: keep the reading for later.
            self._pending.append((value, now))
            self._async_notify()
            return
        self._follow_version(now)
        self.engine.apply_reading(self.state, value, now)
        self._async_notify()

    async def async_restore(self, last_state: State | None) -> None:
        """Adopt the state saved before the last stop (or start a new one)."""
        if not self._restore_pending:
            return
        self._restore_pending = False
        now = dt_util.now()
        restored = False
        if last_state is not None and last_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            restored = self._restore_from_attributes(last_state)
        if not restored:
            await self._async_first_start(now)
        # No reload here: the entities are being created right now (a reading that follows schedules it)
        self.engine.switch(self.state, self.engine.version_at(now))
        while self._pending:
            value, when = self._pending.popleft()
            self.engine.apply_reading(self.state, value, when)
        await self._async_sync_pricing()
        self._async_notify()

    def _restore_from_attributes(self, last_state: State) -> bool:
        try:
            attributes = last_state.attributes
            period_start = dt_util.parse_datetime(attributes["period_start"])
            period_end = dt_util.parse_datetime(attributes["period_end"])
            usage = float(last_state.state)
            cost = float(attributes["cost"])
            last_reading = attributes["last_reading"]
            last_reading = None if last_reading is None else float(last_reading)
            last_time = attributes["last_reading_time"]
            last_time = None if last_time is None else dt_util.parse_datetime(last_time)
            if period_start is None or period_end is None:
                return False
            zone_usage_attr = attributes.get("zone_usage") or {}
            zone_cost_attr = attributes.get("zone_cost") or {}
            base_usage = float(attributes.get("base_usage") or 0.0)
            priced_with = attributes.get("priced_with")
            version_key = attributes.get("version_key")
            version_start = attributes.get("version_start")
            version_start = None if version_start is None else dt_util.parse_datetime(version_start)
            since_usage = float(attributes.get("since_usage") or 0.0)
            since_cost = float(attributes.get("since_cost") or 0.0)
            since_base_usage = float(attributes.get("since_base_usage") or 0.0)
            since_zone_usage_attr = attributes.get("since_zone_usage") or {}
            since_zone_cost_attr = attributes.get("since_zone_cost") or {}
        except (KeyError, TypeError, ValueError):
            LOGGER.warning("Saved state of %s is unreadable, starting a new period state", self.entry.title)
            return False
        now = dt_util.now()
        zones = self.engine.zones
        # The saved attributes are keyed by zone name: zones may have been reordered meanwhile
        zone_usage = (
            [float(zone_usage_attr.get(zone.name, 0.0)) for zone in zones]
            if isinstance(zone_usage_attr, dict)
            else []
        )
        zone_cost = (
            [float(zone_cost_attr.get(zone.name, 0.0)) for zone in zones]
            if isinstance(zone_cost_attr, dict)
            else []
        )
        since_zone_usage = (
            [float(since_zone_usage_attr.get(zone.name, 0.0)) for zone in zones]
            if isinstance(since_zone_usage_attr, dict)
            else []
        )
        since_zone_cost = (
            [float(since_zone_cost_attr.get(zone.name, 0.0)) for zone in zones]
            if isinstance(since_zone_cost_attr, dict)
            else []
        )
        if version_key is None:
            # Counted before 1.1.0: everything belongs to the version in force
            version_key = self.engine.current.key
            version_start = period_start
            since_usage, since_cost, since_base_usage = usage, cost, base_usage
            since_zone_usage, since_zone_cost = list(zone_usage), list(zone_cost)
        self.state = TariffState(
            period_start=period_start.astimezone(now.tzinfo),
            period_end=period_end.astimezone(now.tzinfo),
            usage=usage,
            cost=cost,
            zone_usage=zone_usage,
            zone_cost=zone_cost,
            base_usage=base_usage,
            last_reading=last_reading,
            last_reading_time=None if last_time is None else last_time.astimezone(now.tzinfo),
            priced_with=None if priced_with is None else str(priced_with),
            version_key=None if version_key is None else str(version_key),
            version_start=None if version_start is None else version_start.astimezone(now.tzinfo),
            since_usage=since_usage,
            since_cost=since_cost,
            since_base_usage=since_base_usage,
            since_zone_usage=since_zone_usage,
            since_zone_cost=since_zone_cost,
        )
        self.engine._ensure_buckets(self.state)
        return True

    async def _async_sync_pricing(self) -> None:
        """Price the counted usage again when the prices changed since it was counted.

        The options flow changes the prices by reloading the entry: the counted usage
        is restored as it was, with the cost counted by the old prices. Changed prices
        of the version in force are followed by the usage counted since it came into
        force. When another version is in force (it came into force while Home Assistant
        was stopped, or it was entered after the fact), the usage since its start is
        taken from the statistics of the meter and priced again.
        """
        now = dt_util.now()
        self.engine.switch(self.state, self.engine.version_at(now))
        if self.state.priced_with == self.engine.fingerprint:
            return
        before = self.state.cost
        if self.state.version_key == self.engine.current.key:
            self.engine.reprice(self.state, now)
        else:
            usage_since = await self._async_usage_since_version(now)
            self.engine.reprice_since(self.state, usage_since, now)
        LOGGER.info(
            "Prices of %s changed since the cost was counted: the usage of the current period is priced again (%.2f -> %.2f)",
            self.entry.title,
            before,
            self.state.cost,
        )

    async def _async_usage_since_version(self, now: datetime) -> float | None:
        """Return the consumption of the meter since the version in force came into force."""
        moment = self.engine.start_moment(self.engine.current, now.tzinfo)
        period_start = self.state.period_start
        last_time = self.state.last_reading_time
        if moment is None or self.source_entity_id is None or period_start is None or last_time is None:
            return None
        if moment <= period_start:
            return self.state.usage  # in force since before this period: everything came after it
        # Only what is counted already: the readings up to the last one applied
        if last_time <= moment:
            return 0.0  # nothing was counted since the version came into force
        snapshot = await async_statistics_since(
            self.hass, self.source_entity_id, dt_util.as_utc(moment), dt_util.as_utc(last_time)
        )
        if snapshot is None:
            LOGGER.info(
                "No statistics of %s since %s: the usage counted before the new prices keeps its cost",
                self.source_entity_id,
                moment.date().isoformat(),
            )
            return None
        return usage_with_tail(snapshot, self.state.last_reading)

    @callback
    def _follow_version(self, now: datetime) -> None:
        """Switch to the tariff version that came into force; the entities follow when the zones change."""
        if self.engine.switch(self.state, self.engine.version_at(now)):
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    async def _async_first_start(self, now: datetime) -> None:
        """Start without a saved state: take the initial usage from the entry or statistics."""
        state = TariffState()
        self.engine.start_period(state, now)
        initial = self.settings.get(CONF_INITIAL_USAGE)
        try:
            usage = max(0.0, float(initial)) if initial is not None else None
        except (TypeError, ValueError):
            usage = None
        current = self._current_reading()
        if usage is None and self.source_entity_id is not None:
            snapshot = await async_statistics_since(
                self.hass, self.source_entity_id, dt_util.as_utc(state.period_start)
            )
            if snapshot is not None:
                usage = usage_with_tail(snapshot, current)
                self.statistics_used = True
        self.engine.set_initial_usage(state, usage or 0.0, now)
        state.last_reading = current
        state.last_reading_time = now if current is not None else None
        self.state = state

    def _current_reading(self) -> float | None:
        if self.source_entity_id is None:
            return None
        state = self.hass.states.get(self.source_entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    async def async_set_usage(self, usage: float) -> None:
        """Set the usage of the current period to a known value (service)."""
        self.engine.set_initial_usage(self.state, usage, dt_util.now())
        self._async_notify()

    # ----- views --------------------------------------------------------------
    def snapshot(self, now: datetime) -> TariffState:
        """Return the state to show: a new period shows zero totals at once.

        The real state is kept until the next reading arrives: the engine then
        splits the energy between the old and the new period correctly.
        """
        state = self.state
        if state.period_start is None:
            return state
        if state.period_start <= now < state.period_end:  # type: ignore[operator]
            return state
        fresh = replace(state)
        self.engine.rollover(fresh, now)
        return fresh

    @callback
    def _async_notify(self) -> None:
        for listener in list(self._listeners):
            listener()
        self.schedule_refresh()

    def async_add_listener(self, listener: Callable[[], None]) -> None:
        """Register a listener called on every change."""
        self._listeners.append(listener)

    @callback
    def async_remove_listener(self, listener: Callable[[], None]) -> None:
        """Drop a listener."""
        if listener in self._listeners:
            self._listeners.remove(listener)

    # ----- scheduled refreshes -------------------------------------------------
    def next_boundary(self, now: datetime) -> datetime | None:
        """Return the next moment when shown values change by themselves."""
        shown = self.snapshot(now)
        candidates = [shown.period_end]
        change = next_zone_change(self.engine.zones, now)
        if change is not None:
            candidates.append(change)
        upcoming = self.engine.next_version(now)
        if upcoming is not None:
            moment = self.engine.start_moment(upcoming, now.tzinfo)
            candidates.append(moment)
        moments = [moment for moment in candidates if moment is not None]
        return min(moments) if moments else None

    def schedule_refresh(self) -> None:
        """Wake up at the next period or zone boundary (the shown values change then)."""
        self._async_cancel_schedule()
        now = dt_util.now()
        moment = self.next_boundary(now)
        if moment is None:
            return
        self._unsub_schedule = async_track_point_in_time(
            self.hass, self._async_boundary_reached, dt_util.as_utc(moment)
        )

    @callback
    def _async_boundary_reached(self, now: datetime) -> None:
        """A period, zone or version boundary passed: refresh the shown values."""
        self._unsub_schedule = None
        self._follow_version(now)
        self._async_notify()

    @callback
    def _async_tick(self, now: datetime) -> None:
        """Periodic refresh (forecasts change with time)."""
        self._follow_version(now)
        self._async_notify()

    @callback
    def _async_cancel_schedule(self) -> None:
        if self._unsub_schedule is not None:
            self._unsub_schedule()
            self._unsub_schedule = None

    # ----- helpers for entities --------------------------------------------------
    def device_source_id(self) -> str | None:
        """Return the device id of the source meter (to link the device in the UI)."""
        if self.source_entity_id is None:
            return None
        registry_entry = er.async_get(self.hass).async_get(self.source_entity_id)
        return None if registry_entry is None else registry_entry.device_id

    def source_device_entry(self) -> dr.DeviceEntry | None:
        """Return the device registry entry of the source meter."""
        device_id = self.device_source_id()
        if device_id is None:
            return None
        return dr.async_get(self.hass).async_get(device_id)

    def diagnostics(self) -> dict:
        """Return the current state for config entry diagnostics."""
        state = copy.copy(self.state)
        return {
            "source_entity_id": self.source_entity_id,
            "source_available": self.source_available,
            "energy_unit": self.energy_unit,
            "engine": {
                "version_from": None
                if self.engine.current.start is None
                else self.engine.current.start.isoformat(),
                "tiers": [{"limit": tier.limit, "price": tier.price} for tier in self.engine.tiers],
                "zones": [zone.as_dict() for zone in self.engine.zones],
                "schedule": [version.as_dict() for version in self.engine.versions],
                "usage_scope": self.engine.usage_scope,
                "period_start_day": self.engine.start_day,
            },
            "state": {
                "period_start": None if state.period_start is None else state.period_start.isoformat(),
                "period_end": None if state.period_end is None else state.period_end.isoformat(),
                "usage": state.usage,
                "cost": state.cost,
                "zone_usage": state.zone_usage,
                "zone_cost": state.zone_cost,
                "base_usage": state.base_usage,
                "last_reading": state.last_reading,
                "last_reading_time": None
                if state.last_reading_time is None
                else state.last_reading_time.isoformat(),
                "priced_with": state.priced_with,
                "version_key": state.version_key,
                "version_start": None
                if state.version_start is None
                else state.version_start.isoformat(),
                "since_usage": state.since_usage,
                "since_cost": state.since_cost,
            },
        }
