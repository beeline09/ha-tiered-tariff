"""Pure tariff calculations: price ranges, cost, billing period and forecast.

Nothing here depends on Home Assistant, so the module is covered by plain unit tests.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
from typing import Any

MAX_START_DAY = 28

# Signs of the currencies the tariff is likely to meet; an unknown code is shown as is
CURRENCY_SYMBOLS = {
    "RUB": "₽", "USD": "$", "EUR": "€", "GBP": "£", "UAH": "₴", "BYN": "Br", "KZT": "₸",
    "TRY": "₺", "CHF": "Fr", "CNY": "¥", "JPY": "¥", "PLN": "zł", "CZK": "Kč",
}


def currency_symbol(code: str | None) -> str:
    """Return the sign of the currency ("₽" for RUB); the code itself when unknown."""
    return CURRENCY_SYMBOLS.get(code or "", code) or ""


@dataclass(frozen=True)
class Tier:
    """One price range.

    ``limit`` is the upper bound of the range in energy units (usage below this
    value belongs to the range); ``None`` means "no upper bound" and is only
    allowed for the last range.
    """

    limit: float | None
    price: float


class TierError(ValueError):
    """Raised when a list of price ranges is not valid."""


def clamp_start_day(value: Any) -> int:
    """Return a billing-period start day guaranteed to exist in every month."""
    try:
        day = int(value)
    except (TypeError, ValueError):
        return 1
    return min(max(day, 1), MAX_START_DAY)


def validate_tiers(raw: Any) -> list[Tier]:
    """Check and normalise a list of price ranges.

    Accepts a list of dicts (``{"limit": ..., "price": ...}``) or ``Tier`` objects.
    Rules: at least one range; every price is a non-negative number; limits are
    strictly increasing and positive; only the last range may be unlimited.
    """
    if not isinstance(raw, (list, tuple)) or not raw:
        raise TierError("no_tiers")
    tiers: list[Tier] = []
    previous = 0.0
    for index, item in enumerate(raw):
        if isinstance(item, Tier):
            limit_raw, price_raw = item.limit, item.price
        elif isinstance(item, dict):
            limit_raw, price_raw = item.get("limit"), item.get("price")
        else:
            raise TierError("tier_shape")
        if price_raw is None:
            raise TierError("price_missing")
        price = float(price_raw)
        if not math.isfinite(price) or price < 0:
            raise TierError("price_invalid")
        is_last = index == len(raw) - 1
        if limit_raw is None:
            if not is_last:
                raise TierError("limit_missing")
            limit = None
        else:
            limit = float(limit_raw)
            if not math.isfinite(limit) or limit <= previous:
                raise TierError("limits_not_increasing")
            if is_last:
                raise TierError("last_tier_limited")
        tiers.append(Tier(limit=limit, price=price))
        if limit is not None:
            previous = limit
    return tiers


def tier_cost(usage: float, tiers: list[Tier]) -> float:
    """Return the cost of ``usage`` energy units: the sum over the price ranges."""
    usage = max(0.0, float(usage))
    total = 0.0
    lower = 0.0
    for tier in tiers:
        if usage <= lower:
            break
        upper = math.inf if tier.limit is None else tier.limit
        total += (min(usage, upper) - lower) * tier.price
        lower = upper
    return total


def current_tier(usage: float, tiers: list[Tier]) -> tuple[int, Tier, float | None]:
    """Return (1-based range number, range, units left in it).

    Units left is ``None`` for an unlimited range. Usage exactly at a limit
    already belongs to the next range: the next unit is priced there.
    """
    usage = max(0.0, float(usage))
    for number, tier in enumerate(tiers, start=1):
        if tier.limit is None or usage < tier.limit:
            return number, tier, (None if tier.limit is None else tier.limit - usage)
    return len(tiers), tiers[-1], None


def marginal_price(usage: float, tiers: list[Tier]) -> float:
    """Return the price of the next energy unit at the given usage."""
    return current_tier(usage, tiers)[1].price


def average_price(usage: float, tiers: list[Tier]) -> float | None:
    """Return cost per unit, or None when there is no usage yet."""
    if usage <= 0:
        return None
    return tier_cost(usage, tiers) / usage


def period_bounds(now: datetime, start_day: int) -> tuple[datetime, datetime]:
    """Return [start, end) of the billing period containing ``now``.

    ``now`` must be timezone-aware; the result has the same time zone. Periods
    start at midnight of ``start_day`` and last until the same day next month.
    """
    start_day = clamp_start_day(start_day)
    tzinfo = now.tzinfo

    def _midnight(year: int, month: int) -> datetime:
        return datetime(year, month, start_day, tzinfo=tzinfo)

    if now.day >= start_day:
        start = _midnight(now.year, now.month)
    elif now.month == 1:
        start = _midnight(now.year - 1, 12)
    else:
        start = _midnight(now.year, now.month - 1)
    if start.month == 12:
        end = datetime(start.year + 1, 1, start_day, tzinfo=tzinfo)
    else:
        end = datetime(start.year, start.month + 1, start_day, tzinfo=tzinfo)
    return start, end


def forecast_usage(usage: float, now: datetime, start: datetime, end: datetime) -> float:
    """Return the usage expected by the end of the period at the current pace."""
    usage = max(0.0, float(usage))
    total = (end - start).total_seconds()
    elapsed = (now - start).total_seconds()
    if total <= 0 or elapsed <= 0:
        return usage
    if elapsed >= total:
        return usage
    return usage * total / elapsed
