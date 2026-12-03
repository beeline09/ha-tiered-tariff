"""The tariff engine: price ranges by volume, price ranges by time, tariff versions and the period bookkeeping.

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
* ``versions`` — the tariff and the day it came into force. A version is in force
                from the first midnight of its date (local time) until the next
                version begins; the first version has no date and covers the
                beginning. Every version carries its own ranges and zones.

The cost is accumulated reading by reading: every portion of energy is priced
with the prices of the version, the zone and the volume range valid at the moment
of consumption. A reading that spans the moment a version comes into force is
split in time, like a reading that spans a change of the zone.

Changing the prices of the version in force prices again the usage counted since
that version came into force (``reprice``); consumption counted by earlier
versions keeps its prices.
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


@dataclass(frozen=True)
class TariffVersion:
    """One tariff (volume ranges and time zones) and the day it came into force."""

    start: date | None  # first day in force; None for the version that covers the beginning
    tiers: tuple[Tier, ...]
    zones: tuple[Zone, ...]

    @property
    def key(self) -> str:
        """Identify the version by its start date."""
        return "" if self.start is None else self.start.isoformat()

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly description (storage, attributes, diagnostics)."""
        return {
            "from": None if self.start is None else self.start.isoformat(),
            "tiers": [{"limit": tier.limit, "price": tier.price} for tier in self.tiers],
            "zones": [zone.as_dict() for zone in self.zones],
        }


def pricing_fingerprint(tiers: list[Tier], zones: list[Zone], usage_scope: str) -> str:
    """Return a key of the prices: it changes when anything that changes a price changes."""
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


def parse_date(value: Any) -> date | None:
    """Return a date from a form value (a date, a datetime or "YYYY-MM-DD"); empty input gives None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise TierError("version_date_invalid") from exc


def validate_schedule(raw: Any) -> list[TariffVersion]:
    """Check and order the tariff versions (oldest first).

    Rules: at least one version, a date at most once, and only the first version
    may have no date (it covers the time before the first dated one).
    """
    if not isinstance(raw, (list, tuple)) or not raw:
        raise TierError("no_versions")
    versions: list[TariffVersion] = []
    for item in raw:
        if not isinstance(item, dict):
            raise TierError("version_shape")
        start = parse_date(item.get("from"))
        tiers = tuple(validate_tiers(item.get("tiers")))
        zones = tuple(validate_zones(item.get("zones"), len(tiers)))
        versions.append(TariffVersion(start=start, tiers=tiers, zones=zones))
    starts = [version.start for version in versions]
    if any(start is not None and starts.count(start) > 1 for start in starts):
        raise TierError("version_duplicate")
    if starts.count(None) > 1:
        raise TierError("version_duplicate")
    versions.sort(key=lambda version: (version.start is not None, version.start or date.min))
    return versions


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
    priced_with: str | None = None  # key of the prices the "since" part was counted with (None = before 1.1.0)
    # What was consumed since the version in force came into force (inside this period)
    version_key: str | None = None
    version_start: datetime | None = None
    since_usage: float = 0.0
    since_cost: float = 0.0
    since_base_usage: float = 0.0
    since_zone_usage: list[float] = field(default_factory=list)
    since_zone_cost: list[float] = field(default_factory=list)


@dataclass(frozen=True)
class SinceCost:
    """Cost of the usage counted since a moment: the total and its part in every zone."""

    total: float
    zones: list[float]


class TariffEngine:
    """Price meter readings and keep the billing-period totals."""

    def __init__(
        self, versions: list[TariffVersion], usage_scope: str, start_day: int
    ) -> None:
        if not versions:
            raise TierError("no_versions")
        self.versions: list[TariffVersion] = list(versions)
        self.usage_scope = usage_scope
        self.start_day = clamp_start_day(start_day)
        self.current = self.versions[0]

    @classmethod
    def from_settings(cls, settings: dict[str, Any]) -> TariffEngine:
        """Build an engine from entry data/options; raises TierError or ZoneError."""
        schedule = settings.get("schedule")
        if schedule is None:  # settings written before 1.1.0: one tariff without a date
            schedule = [{"from": None, "tiers": settings.get("tiers"), "zones": settings.get("zones")}]
        versions = validate_schedule(schedule)
        scope = settings.get("usage_scope") or "total"
        return cls(versions, scope, settings.get("period_start_day", 1))

    # ----- versions --------------------------------------------------------
    @property
    def tiers(self) -> list[Tier]:
        """Return the volume ranges of the version in force."""
        return list(self.current.tiers)

    @property
    def zones(self) -> list[Zone]:
        """Return the time zones of the version in force."""
        return list(self.current.zones)

    @property
    def tier_count(self) -> int:
        """Return the number of volume ranges."""
        return len(self.current.tiers)

    @staticmethod
    def start_moment(version: TariffVersion, tzinfo: Any) -> datetime | None:
        """Return the midnight (in ``tzinfo``) when the version comes into force."""
        if version.start is None:
            return None
        return datetime.combine(version.start, time(0), tzinfo=tzinfo)

    def version_at(self, now: datetime) -> TariffVersion:
        """Return the version in force at ``now``."""
        chosen = self.versions[0]
        for version in self.versions:
            moment = self.start_moment(version, now.tzinfo)
            if moment is not None and moment <= now:
                chosen = version
        return chosen

    def version_by_key(self, key: str | None) -> TariffVersion | None:
        """Return the version with the given start date ("" = the version without a date)."""
        return next((version for version in self.versions if version.key == (key or "")), None)

    def next_version(self, now: datetime) -> TariffVersion | None:
        """Return the first version that comes into force after ``now``."""
        for version in self.versions:
            moment = self.start_moment(version, now.tzinfo)
            if moment is not None and moment > now:
                return version
        return None

    def switch(self, state: TariffState, version: TariffVersion) -> bool:
        """Make ``version`` the current one; the counters of the zones follow the zone names.

        Returns True when the version changed.
        """
        if version is self.current:
            return False
        old_zones = self.current.zones
        usage = {zone.name: state.zone_usage[i] for i, zone in enumerate(old_zones) if i < len(state.zone_usage)}
        cost = {zone.name: state.zone_cost[i] for i, zone in enumerate(old_zones) if i < len(state.zone_cost)}
        self.current = version
        state.zone_usage = [usage.get(zone.name, 0.0) for zone in version.zones]
        state.zone_cost = [cost.get(zone.name, 0.0) for zone in version.zones]
        if state.version_key != version.key:
            # The counters still belong to the version before: they start anew at the next reading
            self._reset_since(state, state.version_start)
        return True

    # ----- pricing helpers -------------------------------------------------
    def price_for(
        self, tier_number: int, zone_index: int | None, version: TariffVersion | None = None
    ) -> float:
        """Return the price of a volume range (1-based) inside a zone (None = base)."""
        version = version or self.current
        if zone_index is None:
            return version.tiers[tier_number - 1].price
        prices = version.zones[zone_index].prices
        return prices[min(tier_number, len(prices)) - 1]

    def _scope_usage(self, state: TariffState, zone_index: int | None) -> float:
        """Return the usage that decides the volume range for a zone counter (None = outside the zones)."""
        if self.usage_scope == "total":
            return state.usage
        if zone_index is None or zone_index >= len(state.zone_usage):
            return state.base_usage
        return state.zone_usage[zone_index]

    def segment_cost(
        self,
        energy: float,
        scope_usage_before: float,
        zone_index: int | None,
        version: TariffVersion | None = None,
    ) -> float:
        """Return the cost of ``energy`` consumed after ``scope_usage_before``.

        The energy is spread over the volume ranges one after another, so a
        large portion that crosses a range boundary is priced exactly.
        """
        version = version or self.current
        cost = 0.0
        lower = 0.0
        for number, tier in enumerate(version.tiers, start=1):
            upper = math.inf if tier.limit is None else tier.limit
            overlap = min(scope_usage_before + energy, upper) - max(scope_usage_before, lower)
            if overlap > 0:
                cost += overlap * self.price_for(number, zone_index, version)
            lower = upper
        return cost

    def price_at(self, state: TariffState, now: datetime) -> tuple[float, int, int | None]:
        """Return (price, volume-range number, zone number) valid at ``now``."""
        zone_index = zone_index_at(self.current.zones, now)
        tier_number = current_tier(self._scope_usage(state, zone_index), self.current.tiers)[0]
        return self.price_for(tier_number, zone_index), tier_number, zone_index

    def remaining_in_tier(self, state: TariffState, now: datetime) -> float | None:
        """Return how much energy is left in the current volume range (None = last range)."""
        zone_index = zone_index_at(self.current.zones, now)
        return current_tier(self._scope_usage(state, zone_index), self.current.tiers)[2]

    def average_price(self, state: TariffState) -> float | None:
        """Return the cost per energy unit in this period, or None without usage."""
        if state.usage <= 0:
            return None
        return state.cost / state.usage

    # ----- bookkeeping -----------------------------------------------------
    def _ensure_buckets(self, state: TariffState) -> None:
        count = len(self.current.zones)
        for name in ("zone_usage", "zone_cost", "since_zone_usage", "since_zone_cost"):
            buckets = getattr(state, name)
            while len(buckets) < count:
                buckets.append(0.0)
            del buckets[count:]

    def _reset_since(self, state: TariffState, moment: datetime | None) -> None:
        """Start counting the usage since the version in force anew."""
        state.since_usage = 0.0
        state.since_cost = 0.0
        state.since_base_usage = 0.0
        state.since_zone_usage = [0.0] * len(self.current.zones)
        state.since_zone_cost = [0.0] * len(self.current.zones)
        state.version_start = moment

    def fingerprint_of(self, version: TariffVersion) -> str:
        """Return the key of the prices of a version."""
        return pricing_fingerprint(version.tiers, version.zones, self.usage_scope) + "|" + version.key

    @property
    def fingerprint(self) -> str:
        """Return the key of the prices in force now."""
        return self.fingerprint_of(self.current)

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
        self._reset_since(state, self.version_moment_in_period(now))

    def version_moment_in_period(self, now: datetime, period_start: datetime | None = None) -> datetime | None:
        """Return since when the version in force counts inside the current period."""
        moment = self.start_moment(self.current, now.tzinfo)
        start = period_start if period_start is not None else self._period_start(now)
        if moment is None or moment < start:
            return start
        return min(moment, now)

    def _period_start(self, now: datetime) -> datetime:
        start, _end = period_bounds(now, self.start_day)
        return start

    def _pieces(
        self, start: datetime, end: datetime
    ) -> list[tuple[datetime, datetime, int | None, TariffVersion]]:
        """Split [start, end) where the version or the zone changes."""
        pieces: list[tuple[datetime, datetime, int | None, TariffVersion]] = []
        current = start
        while current < end:
            version = self.version_at(current)
            following = [
                moment
                for moment in (self.start_moment(item, end.tzinfo) for item in self.versions)
                if moment is not None and moment > current
            ]
            stop = end if not following else min(min(following), end)
            for piece_start, piece_end, zone_index in split_interval(version.zones, current, stop):
                pieces.append((piece_start, piece_end, zone_index, version))
            current = stop
        return pieces

    def _enter_version(self, state: TariffState, version: TariffVersion, moment: datetime) -> None:
        """Count from ``moment`` on when another version is in force than the counters belong to."""
        if self._is_later(version, self.current):
            # The engine still shows the version before: the reading itself moved past the day
            self.switch(state, version)
        if state.version_key == version.key:
            return
        self._reset_since(state, moment)
        state.version_key = version.key
        state.priced_with = self.fingerprint_of(version)

    @staticmethod
    def _is_later(version: TariffVersion, current: TariffVersion) -> bool:
        """Return True when ``version`` comes into force after ``current``."""
        if version.start is None:
            return False
        return current.start is None or version.start > current.start

    def _zone_counter(self, zone_index: int | None, version: TariffVersion) -> int | None:
        """Return the zone counter of the version in force for a zone of ``version``.

        The counters belong to the version in force. Energy of the version before it
        is counted by the zone of the same name; a zone that no longer exists joins
        the usage outside the zones.
        """
        if zone_index is None or version is self.current:
            return zone_index
        name = version.zones[zone_index].name
        return next((index for index, zone in enumerate(self.current.zones) if zone.name == name), None)

    def _consume(
        self, state: TariffState, energy: float, zone_index: int | None, version: TariffVersion
    ) -> None:
        counter = self._zone_counter(zone_index, version)
        before = self._scope_usage(state, counter)
        cost = self.segment_cost(energy, before, zone_index, version)
        state.usage += energy
        state.cost += cost
        state.since_usage += energy
        state.since_cost += cost
        if counter is None:
            state.base_usage += energy
            state.since_base_usage += energy
        else:
            state.zone_usage[counter] += energy
            state.zone_cost[counter] += cost
            state.since_zone_usage[counter] += energy
            state.since_zone_cost[counter] += cost

    def apply_reading(self, state: TariffState, value: float, now: datetime) -> bool:
        """Apply a meter reading taken at ``now``; returns True when totals changed.

        * The first reading only sets the base.
        * A reading lower than the previous one means the source meter was reset
          to zero; the reading itself is then the consumption since the reset
          (the rule Home Assistant uses for ``total_increasing`` sensors).
        * Energy between two readings is spread over the time between them and
          priced by the version, the zone and the volume range of each stretch of
          time.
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
            for piece_start, piece_end, zone_index, version in self._pieces(start, now):
                share = 1.0 if total <= 0 else (piece_end - piece_start).total_seconds() / total
                energy = delta * share
                if energy > 0:
                    self._enter_version(state, version, piece_start)
                    self._consume(state, energy, zone_index, version)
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
        with the base prices and counted outside the zones; the part consumed
        since the version in force came into force is estimated by the time.
        """
        self.start_period(state, now)
        usage = max(0.0, float(usage))
        state.usage = usage
        state.cost = self.segment_cost(usage, 0.0, None, self.current)
        state.base_usage = usage
        state.zone_usage = [0.0] * len(self.current.zones)
        state.zone_cost = [0.0] * len(self.current.zones)
        state.version_key = self.current.key
        state.version_start = self.version_moment_in_period(now)
        elapsed = (now - state.period_start).total_seconds()
        share = 1.0
        if state.version_start > state.period_start and elapsed > 0:
            share = (now - state.version_start).total_seconds() / elapsed
        state.since_usage = usage * share
        state.since_cost = state.cost * share
        state.since_base_usage = usage * share
        state.since_zone_usage = [0.0] * len(self.current.zones)
        state.since_zone_cost = [0.0] * len(self.current.zones)
        state.priced_with = self.fingerprint

    # ----- pricing again ---------------------------------------------------
    def _since_parts(self, state: TariffState) -> list[tuple[float, int | None]]:
        """Return the usage counted since the version came into force: (energy, zone or None)."""
        self._ensure_buckets(state)
        counted = state.since_base_usage + sum(state.since_zone_usage)
        total = state.since_usage
        if counted > 0 and abs(counted - total) > 1e-9:
            scale = total / counted  # a zone was removed: its usage joins the rest
            state.since_base_usage *= scale
            state.since_zone_usage = [usage * scale for usage in state.since_zone_usage]
        return [(state.since_base_usage, None)] + list(zip(state.since_zone_usage, range(len(self.current.zones))))

    def _cost_of_window(
        self,
        state: TariffState,
        usage_before: dict[int | None, float],
        window: list[tuple[float, int | None]],
        version: TariffVersion,
    ) -> SinceCost:
        """Return the cost of a stretch of usage that came after ``usage_before`` in every scope.

        With a separate counter for every zone every part is priced by its own
        counter. With one counter the order of the parts is unknown: every range
        of the window is filled by the shares of the parts.
        """
        zone_cost = [0.0] * len(self.current.zones)
        if self.usage_scope == "zone" or len(window) == 1:
            total = 0.0
            for energy, zone_index in window:
                part = self.segment_cost(energy, usage_before.get(zone_index, 0.0), zone_index, version)
                total += part
                if zone_index is not None:
                    zone_cost[zone_index] += part
            return SinceCost(total, zone_cost)
        energy_total = sum(energy for energy, _ in window)
        start = min(usage_before.values())
        end = start + energy_total
        total = 0.0
        lower = 0.0
        for number, tier in enumerate(version.tiers, start=1):
            upper = math.inf if tier.limit is None else tier.limit
            width = min(end, upper) - max(start, lower)
            if width > 0:
                for energy, zone_index in window:
                    part = width * energy / energy_total * self.price_for(number, zone_index, version)
                    total += part
                    if zone_index is not None:
                        zone_cost[zone_index] += part
            lower = upper
            if end <= upper:
                break
        return SinceCost(total, zone_cost)

    def reprice(self, state: TariffState, now: datetime) -> None:
        """Price again the usage counted since the version in force came into force.

        The cost is counted reading by reading with the prices of that moment.
        When the prices of the version in force are changed, the usage counted
        since it came into force follows the new prices; consumption counted by
        earlier versions keeps its prices. Without zones and with a separate
        counter for every zone the result is exact, with one counter and zones
        the ranges are filled by the shares of the zones.
        """
        self._ensure_buckets(state)
        window = self._since_parts(state)
        before = {None: state.base_usage - state.since_base_usage}
        before.update({index: state.zone_usage[index] - state.since_zone_usage[index] for index in range(len(self.current.zones))})
        if self.usage_scope == "total":
            before = {None: state.usage - state.since_usage}
        new_cost = self._cost_of_window(state, before, window, self.current)
        state.cost = state.cost - state.since_cost + new_cost.total
        state.zone_cost = [
            state.zone_cost[index] - state.since_zone_cost[index] + new_cost.zones[index]
            for index in range(len(self.current.zones))
        ]
        state.since_cost = new_cost.total
        state.since_zone_cost = new_cost.zones
        state.version_key = self.current.key
        state.version_start = self.version_moment_in_period(now)
        state.priced_with = self.fingerprint

    def reprice_since(self, state: TariffState, usage_since: float | None, now: datetime) -> None:
        """Another version is in force than the one the counters belong to.

        The usage counted since the version in force came into force was priced
        by the prices of the version before it. ``usage_since`` is that usage
        (from the statistics of the meter); it is priced again by the new prices.
        Without it (None) the counted cost stays as it is and the version counts
        from now on. The zones of that usage are unknown: it is split between
        them by their share of the usage of the period. When the counters belong
        to the version in force itself, this is a change of its prices.
        """
        if state.version_key == self.current.key:
            self.reprice(state, now)
            return
        self._ensure_buckets(state)
        previous = self.version_by_key(state.version_key)
        if (
            usage_since is not None
            and usage_since > 0
            and previous is not None
            and state.usage > 0
        ):
            usage_since = min(usage_since, state.usage)
            window = self._proportional_window(state, usage_since)
            before = self._window_before(state, usage_since)
            old_cost = self._cost_of_window(state, before, window, previous)
            new_cost = self._cost_of_window(state, before, window, self.current)
            state.cost += new_cost.total - old_cost.total
            state.zone_cost = [
                state.zone_cost[index] + new_cost.zones[index] - old_cost.zones[index]
                for index in range(len(self.current.zones))
            ]
            shares = self._shares(state)
            state.since_usage = usage_since
            state.since_cost = new_cost.total
            state.since_base_usage = usage_since * shares[None]
            state.since_zone_usage = [usage_since * shares[index] for index in range(len(self.current.zones))]
            state.since_zone_cost = new_cost.zones
        else:
            self._reset_since(state, self.version_moment_in_period(now))
        state.version_key = self.current.key
        state.version_start = self.version_moment_in_period(now)
        state.priced_with = self.fingerprint

    def _shares(self, state: TariffState) -> dict[int | None, float]:
        """Return the share of every scope (None = outside the zones) in the usage of the period."""
        total = state.usage if state.usage > 0 else 1.0
        shares: dict[int | None, float] = {None: state.base_usage / total}
        shares.update({index: state.zone_usage[index] / total for index in range(len(self.current.zones))})
        return shares

    def _proportional_window(self, state: TariffState, usage: float) -> list[tuple[float, int | None]]:
        """Split ``usage`` between the scopes by their share in the usage of the period."""
        shares = self._shares(state)
        return [(usage * shares[None], None)] + [
            (usage * shares[index], index) for index in range(len(self.current.zones))
        ]

    def _window_before(self, state: TariffState, usage: float) -> dict[int | None, float]:
        """Return the usage of every scope that came before a window of ``usage`` units."""
        shares = self._shares(state)
        before = {None: state.base_usage - usage * shares[None]}
        before.update({index: state.zone_usage[index] - usage * shares[index] for index in range(len(self.current.zones))})
        if self.usage_scope == "total":
            before = {None: state.usage - usage}
        return before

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
