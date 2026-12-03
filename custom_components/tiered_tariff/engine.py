"""The tariff engine: price ranges by volume, price ranges by time, and the period bookkeeping.

The engine is independent of Home Assistant and is covered by plain unit tests.

Model
-----
* ``tiers``   — price ranges by volume inside one billing period: a sorted list of
                upper limits with a base price each (the last one unlimited).
* ``zones``   — optional price ranges by time of day. A zone is active on the
                given weekdays between ``start`` (inclusive) and ``end``
                (exclusive); ``start > end`` means the zone crosses midnight.
                A zone carries its own price for every volume range. Time not
                covered by any zone is priced with the base prices of ``tiers``.
* ``usage_scope`` — ``total``: one counter (the whole source) decides the volume
                range for every zone; ``zone``: each zone's own usage decides it.

The cost is accumulated reading by reading: every portion of energy is priced
with the price of the zone and the volume range valid at that moment.

When the ranges or the zones are changed, the usage counted in the current
period is priced again with the new prices (``reprice``): the cost of a period
always follows the settings of that period.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import json
import math
from typing import Any

from .calculator import (
    Tier,
    TierError,
    clamp_start_day,
    current_tier,
    forecast_usage,
    period_bounds,
    validate_tiers,
)

MINUTES_PER_DAY = 1440
ALL_WEEKDAYS = frozenset(range(7))  # Monday = 0 .. Sunday = 6


class ZoneError(ValueError):
    """Raised when time zones are not valid."""


def parse_minutes(value: Any) -> int:
    """Return minutes after midnight for "HH:MM:SS", "HH:MM" or a number.

    "00:00" as an end time means midnight at the end of the day (1440).
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minutes = int(value)
    else:
        text = str(value).strip()
        parts = text.split(":")
        if not 1 <= len(parts) <= 3:
            raise ZoneError("time_invalid")
        try:
            hours, minutes = int(parts[0]), int(parts[1])
        except ValueError as exc:
            raise ZoneError("time_invalid") from exc
        minutes = hours * 60 + minutes
    if not 0 <= minutes <= MINUTES_PER_DAY:
        raise ZoneError("time_invalid")
    return minutes


def parse_weekdays(value: Any) -> frozenset[int]:
    """Return a set of weekdays (Monday = 0); empty input means "every day"."""
    if value is None:
        return ALL_WEEKDAYS
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = [value]
    try:
        days = frozenset(int(day) for day in value)
    except (TypeError, ValueError) as exc:
        raise ZoneError("days_invalid") from exc
    if not days or any(day < 0 or day > 6 for day in days):
        raise ZoneError("days_invalid")
    return days


def format_minutes(minutes: int) -> str:
    """Return "HH:MM" for a minute count (1440 becomes "24:00")."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


@dataclass(frozen=True)
class Zone:
    """A price range by time of day with its own price for every volume range."""

    name: str
    start: int  # minutes after midnight, inclusive
    end: int  # minutes after midnight, exclusive; <= start means "crosses midnight"
    days: frozenset[int]
    prices: tuple[float, ...]  # one price per volume range; a shorter list repeats the last price

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly description (for attributes and diagnostics)."""
        return {
            "name": self.name,
            "start": format_minutes(self.start),
            "end": format_minutes(self.end),
            "days": sorted(self.days),
            "prices": list(self.prices),
        }

    def pieces(self, weekday: int) -> list[tuple[int, int]]:
        """Return the minute intervals this zone covers on the given weekday."""
        if self.start < self.end:
            if weekday in self.days:
                return [(self.start, self.end)]
            return []
        pieces: list[tuple[int, int]] = []
        if weekday in self.days:
            pieces.append((self.start, MINUTES_PER_DAY))
        if (weekday - 1) % 7 in self.days:
            pieces.append((0, self.end))
        return pieces


def pricing_fingerprint(tiers: list[Tier], zones: list[Zone], usage_scope: str) -> str:
    """Return a key of the prices in force: it changes when anything that changes a price changes."""
    return json.dumps(
        {
            "tiers": [[tier.limit, tier.price] for tier in tiers],
            "zones": [
                [zone.start, zone.end, sorted(zone.days), list(zone.prices)] for zone in zones
            ],
            "scope": usage_scope,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def validate_zones(raw: Any, tier_count: int) -> list[Zone]:
    """Check and normalise the list of time zones.

    Rules: valid times and weekdays, at least one price per zone, and no two
    zones active at the same moment. Gaps are allowed: they use the base prices.
    """
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ZoneError("zones_invalid")
    zones: list[Zone] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ZoneError("zone_invalid")
        start = parse_minutes(item.get("start", "00:00"))
        end = parse_minutes(item.get("end", "00:00"))
        if end == 0 and start != 0:
            end = MINUTES_PER_DAY
        if start == 0 and end == 0:
            end = MINUTES_PER_DAY
        if not 0 <= start <= MINUTES_PER_DAY or not 0 <= end <= MINUTES_PER_DAY:
            raise ZoneError("time_invalid")
        if start == end and start != 0:
            raise ZoneError("time_invalid")
        days = parse_weekdays(item.get("days"))
        prices_raw = item.get("prices")
        if isinstance(prices_raw, (int, float)) and not isinstance(prices_raw, bool):
            prices_raw = [prices_raw]
        if not prices_raw:
            raise ZoneError("price_missing")
        try:
            prices = tuple(float(price) for price in prices_raw)
        except (TypeError, ValueError) as exc:
            raise ZoneError("price_invalid") from exc
        if any(not math.isfinite(price) or price < 0 for price in prices):
            raise ZoneError("price_invalid")
        name = str(item.get("name") or f"Zone {index + 1}").strip() or f"Zone {index + 1}"
        zones.append(Zone(name=name, start=start, end=end, days=days, prices=prices))
    # No two zones may be active at the same moment
    for weekday in range(7):
        pieces = [piece for zone in zones for piece in zone.pieces(weekday)]
        pieces.sort()
        for (start_a, end_a), (start_b, _) in zip(pieces, pieces[1:]):
            if start_b < end_a:
                raise ZoneError("zone_overlap")
    return zones


def zone_index_at(zones: list[Zone], now: datetime) -> int | None:
    """Return the number of the zone active at ``now`` or None outside all zones."""
    seconds = now.hour * 3600 + now.minute * 60 + now.second
    for index, zone in enumerate(zones):
        for start, end in zone.pieces(now.weekday()):
            if start * 60 <= seconds < end * 60:
                return index
    return None


def next_zone_change(zones: list[Zone], now: datetime) -> datetime | None:
    """Return the first moment after ``now`` when the active zone changes.

    A week ahead is scanned, so zones bound to weekdays are found as well.
    Moments where the active zone stays the same (for example midnight inside a
    zone that crosses it) are not changes.
    """
    if not zones:
        return None
    current = zone_index_at(zones, now)
    midnight = time(0)
    candidates: set[datetime] = set()
    for offset in range(8):
        day: date = (now + timedelta(days=offset)).date()
        for zone in zones:
            for start, end in zone.pieces(day.weekday()):
                for minute in (start, end):
                    moment = datetime.combine(day, midnight, tzinfo=now.tzinfo) + timedelta(
                        minutes=minute
                    )
                    if moment > now:
                        candidates.add(moment)
    for moment in sorted(candidates):
        if zone_index_at(zones, moment) != current:
            return moment
    return None


def split_interval(
    zones: list[Zone], start: datetime, end: datetime
) -> list[tuple[datetime, datetime, int | None]]:
    """Split [start, end) into pieces of constant zone: (from, to, zone number or None)."""
    if not zones:
        return [(start, end, None)]
    pieces: list[tuple[datetime, datetime, int | None]] = []
    current = start
    while current < end:
        index = zone_index_at(zones, current)
        change = next_zone_change(zones, current)
        stop = end if change is None else min(change, end)
        pieces.append((current, stop, index))
        current = stop
    return pieces


@dataclass
class TariffState:
    """Everything that is remembered between restarts for one billing period."""

    period_start: datetime | None = None
    period_end: datetime | None = None
    usage: float = 0.0
    cost: float = 0.0
    zone_usage: list[float] = field(default_factory=list)
    zone_cost: list[float] = field(default_factory=list)
    base_usage: float = 0.0  # usage outside all zones (only meaningful when zones exist)
    last_reading: float | None = None
    last_reading_time: datetime | None = None
    priced_with: str | None = None  # key of the prices the cost was counted with (None = before 1.0.2)


class TariffEngine:
    """Price meter readings and keep the billing-period totals."""

    def __init__(
        self, tiers: list[Tier], zones: list[Zone], usage_scope: str, start_day: int
    ) -> None:
        self.tiers = tiers
        self.zones = zones
        self.usage_scope = usage_scope
        self.start_day = clamp_start_day(start_day)

    @classmethod
    def from_settings(cls, settings: dict[str, Any]) -> TariffEngine:
        """Build an engine from entry data/options; raises TierError or ZoneError."""
        tiers = validate_tiers(settings.get("tiers"))
        zones = validate_zones(settings.get("zones"), len(tiers))
        scope = settings.get("usage_scope") or "total"
        return cls(tiers, zones, scope, settings.get("period_start_day", 1))

    @property
    def tier_count(self) -> int:
        """Return the number of volume ranges."""
        return len(self.tiers)

    # ----- pricing helpers -------------------------------------------------
    def price_for(self, tier_number: int, zone_index: int | None) -> float:
        """Return the price of a volume range (1-based) inside a zone (None = base)."""
        if zone_index is None:
            return self.tiers[tier_number - 1].price
        prices = self.zones[zone_index].prices
        return prices[min(tier_number, len(prices)) - 1]

    def _scope_usage(self, state: TariffState, zone_index: int | None) -> float:
        if self.usage_scope == "total":
            return state.usage
        if zone_index is None:
            return state.base_usage
        return state.zone_usage[zone_index]

    def segment_cost(
        self, energy: float, scope_usage_before: float, zone_index: int | None
    ) -> float:
        """Return the cost of ``energy`` consumed after ``scope_usage_before``.

        The energy is spread over the volume ranges one after another, so a
        large portion that crosses a range boundary is priced exactly.
        """
        lower = 0.0
        cost = 0.0
        for number, tier in enumerate(self.tiers, start=1):
            upper = math.inf if tier.limit is None else tier.limit
            overlap = min(scope_usage_before + energy, upper) - max(
                scope_usage_before, lower
            )
            if overlap > 0:
                cost += overlap * self.price_for(number, zone_index)
            lower = upper
        return cost

    def price_at(self, state: TariffState, now: datetime) -> tuple[float, int, int | None]:
        """Return (price, volume-range number, zone number) valid at ``now``."""
        zone_index = zone_index_at(self.zones, now)
        tier_number = current_tier(self._scope_usage(state, zone_index), self.tiers)[0]
        return self.price_for(tier_number, zone_index), tier_number, zone_index

    def remaining_in_tier(self, state: TariffState, now: datetime) -> float | None:
        """Return how much energy is left in the current volume range (None = last range)."""
        zone_index = zone_index_at(self.zones, now)
        return current_tier(self._scope_usage(state, zone_index), self.tiers)[2]

    def average_price(self, state: TariffState) -> float | None:
        """Return the cost per energy unit in this period, or None without usage."""
        if state.usage <= 0:
            return None
        return state.cost / state.usage

    # ----- bookkeeping -----------------------------------------------------
    def _ensure_buckets(self, state: TariffState) -> None:
        count = len(self.zones)
        while len(state.zone_usage) < count:
            state.zone_usage.append(0.0)
        while len(state.zone_cost) < count:
            state.zone_cost.append(0.0)
        del state.zone_usage[count:]
        del state.zone_cost[count:]

    def start_period(self, state: TariffState, now: datetime) -> None:
        """Track the period that contains ``now`` (totals are not touched)."""
        state.period_start, state.period_end = period_bounds(now, self.start_day)
        self._ensure_buckets(state)

    def rollover(self, state: TariffState, now: datetime) -> None:
        """Start a new period with zero totals; the last reading is kept."""
        state.usage = 0.0
        state.cost = 0.0
        state.base_usage = 0.0
        state.zone_usage = []
        state.zone_cost = []
        self.start_period(state, now)

    def _consume(
        self, state: TariffState, energy: float, zone_index: int | None
    ) -> None:
        before = self._scope_usage(state, zone_index)
        cost = self.segment_cost(energy, before, zone_index)
        state.usage += energy
        state.cost += cost
        if zone_index is None:
            state.base_usage += energy
        else:
            state.zone_usage[zone_index] += energy
            state.zone_cost[zone_index] += cost

    def apply_reading(self, state: TariffState, value: float, now: datetime) -> bool:
        """Apply a meter reading taken at ``now``; returns True when totals changed.

        * The first reading only sets the base.
        * A reading lower than the previous one means the source meter was reset
          to zero; the reading itself is then the consumption since the reset
          (the rule Home Assistant uses for ``total_increasing`` sensors).
        * Energy between two readings is spread over the time between them and
          priced by the zone and volume range of each stretch of time.
        * If a period boundary lies between the readings, only the part after
          the boundary is counted, in the new period.
        """
        self._ensure_buckets(state)
        if state.period_start is None:
            self.start_period(state, now)
        if state.last_reading is None:
            state.last_reading = value
            state.last_reading_time = now
            return False
        delta = value - state.last_reading
        if delta < 0:
            delta = value
        state.last_reading = value
        start = state.last_reading_time or now
        changed = False
        if delta > 0:
            if not self.in_period(state, now):
                new_start, _new_end = period_bounds(now, self.start_day)
                gap = (now - start).total_seconds()
                if start < new_start and gap > 0:
                    # The gap straddles the boundary: keep the part after it only
                    delta *= (now - new_start).total_seconds() / gap
                # otherwise the whole gap already lies in the new period
                self.rollover(state, now)
                start = max(start, new_start)
            total = (now - start).total_seconds()
            for piece_start, piece_end, zone_index in split_interval(
                self.zones, start, now
            ):
                share = 1.0 if total <= 0 else (piece_end - piece_start).total_seconds() / total
                energy = delta * share
                if energy > 0:
                    self._consume(state, energy, zone_index)
                    changed = True
        state.last_reading_time = now
        return changed

    def in_period(self, state: TariffState, now: datetime) -> bool:
        """Return True when ``now`` lies inside the tracked billing period."""
        return (
            state.period_start is not None
            and state.period_end is not None
            and state.period_start <= now < state.period_end
        )

    def set_initial_usage(self, state: TariffState, usage: float, now: datetime) -> None:
        """Set the usage of the current period to a known value.

        The time at which that energy was consumed is unknown, so it is priced
        with the base prices and counted outside the zones.
        """
        self.start_period(state, now)
        usage = max(0.0, float(usage))
        state.usage = usage
        state.cost = self.segment_cost(usage, 0.0, None)
        state.base_usage = usage
        state.zone_usage = [0.0] * len(self.zones)
        state.zone_cost = [0.0] * len(self.zones)
        state.priced_with = self.fingerprint

    @property
    def fingerprint(self) -> str:
        """Return the key of the prices in force now."""
        return pricing_fingerprint(self.tiers, self.zones, self.usage_scope)

    def reprice(self, state: TariffState) -> None:
        """Price the usage accumulated in the current period again with the prices in force now.

        The cost is counted reading by reading with the prices of that moment, so
        the cost counted before a change of the ranges or the zones still follows
        the old prices. The moments of consumption are not stored: the usage
        counted outside the zones and in every zone is spread over the volume
        ranges in proportion to its share. That is exact without zones and with a
        separate counter for every zone, and an approximation with one counter.
        """
        self._ensure_buckets(state)
        total = state.usage
        parts: list[tuple[float, int | None]] = [(total, None)]
        if self.zones:
            counted = state.base_usage + sum(state.zone_usage)
            if counted > 0 and abs(counted - total) > 1e-9:
                scale = total / counted  # a zone was removed: its usage joins the rest
                state.base_usage *= scale
                state.zone_usage = [usage * scale for usage in state.zone_usage]
            parts = [(state.base_usage, None)] + list(zip(state.zone_usage, range(len(self.zones))))
        cost = 0.0
        zone_cost = [0.0] * len(self.zones)

        def add(part_cost: float, zone_index: int | None) -> None:
            nonlocal cost
            cost += part_cost
            if zone_index is not None:
                zone_cost[zone_index] += part_cost

        if self.usage_scope == "zone" or len(parts) == 1:
            for usage, zone_index in parts:
                add(self.segment_cost(usage, 0.0, zone_index), zone_index)
        elif total > 0:
            # One counter for everything and the order of consumption is unknown:
            # every range is filled by the shares of the parts
            lower = 0.0
            for number, tier in enumerate(self.tiers, start=1):
                upper = math.inf if tier.limit is None else tier.limit
                width = min(total, upper) - lower
                if width > 0:
                    for usage, zone_index in parts:
                        add(width * usage / total * self.price_for(number, zone_index), zone_index)
                lower = upper
                if total <= upper:
                    break
        state.cost = cost
        state.zone_cost = zone_cost
        state.priced_with = self.fingerprint

    def forecast_usage(self, state: TariffState, now: datetime) -> float:
        """Return the usage expected by the end of the period at the current pace."""
        if state.period_start is None or state.period_end is None:
            return state.usage
        return forecast_usage(state.usage, now, state.period_start, state.period_end)

    def forecast_cost(self, state: TariffState, now: datetime) -> float:
        """Return the expected cost of the whole period at the average price so far."""
        usage = self.forecast_usage(state, now)
        average = self.average_price(state)
        if average is None:
            average = self.price_at(state, now)[0]
        return usage * average
