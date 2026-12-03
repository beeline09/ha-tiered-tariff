"""Form fields and parsers shared by the config flow and the options flow.

Field names
-----------
* Volume ranges: ``limit_<n>`` (upper bound, empty for the last range) and
  ``price_<n>`` (base price of range n).
* Time zones: ``zone_<j>_name``, ``zone_<j>_start``, ``zone_<j>_end``,
  ``zone_<j>_days`` and ``zone_<j>_price_<n>`` (price of range n in zone j).
"""
from __future__ import annotations

from typing import Any

from homeassistant.helpers import selector

from .calculator import TierError, validate_tiers
from .const import MAX_TIERS, MAX_ZONES, USAGE_SCOPE_TOTAL, USAGE_SCOPE_ZONE
from .engine import ZoneError, validate_zones

try:  # Home Assistant 2026 and newer
    import probatio as vol
except ImportError:  # older Home Assistant
    import voluptuous as vol  # type: ignore[no-redef]


def number(value: Any) -> float | None:
    """Return a float from a form value ("8.31" and "8,31" both do); empty input gives None."""
    if value is None or isinstance(value, bool) or value == "":
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", ".")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def text_number(value: float | None) -> str | None:
    """Return a number as the text of a form field ("8.31", "1100")."""
    if value is None:
        return None
    return f"{value:.10f}".rstrip("0").rstrip(".")


def numeric_text(unit: str) -> selector.TextSelector:
    """A text field for a number.

    A number field changes its value on the arrow keys and on the mouse wheel, and a
    tariff typed in carefully gets spoiled by scrolling the page; a text field does not.
    """
    return selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.NUMBER, suffix=unit))


def not_a_number(user_input: dict, keys: list[str]) -> bool:
    """Return True when one of the fields is filled but is not a number."""
    return any(user_input.get(key) not in (None, "") and number(user_input.get(key)) is None for key in keys)


def weekday_options() -> list[selector.SelectOptionDict]:
    """Return the seven weekdays as multi-select options (Monday first)."""
    return [
        selector.SelectOptionDict(value=str(day), label=f"weekday_{day}")
        for day in range(7)
    ]


def tiers_fields(unit: str, price_unit: str, count: int = MAX_TIERS) -> dict:
    """Return form fields for ``count`` volume ranges (without defaults: suggested values are used)."""
    fields: dict = {}
    for index in range(1, count + 1):
        fields[vol.Optional(f"limit_{index}")] = numeric_text(unit)
        fields[vol.Optional(f"price_{index}")] = numeric_text(price_unit)
    return fields


def tiers_suggested(tiers: list[dict] | None, count: int = MAX_TIERS) -> dict:
    """Return suggested values of the volume-range fields for the stored ranges."""
    suggested: dict = {}
    for index in range(1, count + 1):
        tier = (tiers or [])[index - 1] if tiers and index <= len(tiers) else None
        suggested[f"limit_{index}"] = None if tier is None else text_number(tier.get("limit"))
        suggested[f"price_{index}"] = None if tier is None else text_number(tier.get("price"))
    return suggested


def parse_tiers_form(user_input: dict, max_count: int = MAX_TIERS) -> tuple[list[dict] | None, str | None]:
    """Return (ranges, error key). The ranges are ``[{"limit": ..., "price": ...}]``."""
    if not_a_number(user_input, [f"{field}_{index}" for index in range(1, max_count + 1) for field in ("limit", "price")]):
        return None, "not_a_number"
    rows: list[tuple[float | None, float | None]] = []
    for index in range(1, max_count + 1):
        rows.append((number(user_input.get(f"limit_{index}")), number(user_input.get(f"price_{index}"))))
    if rows[0][1] is None:
        return None, "price_required"
    last_active = max(i for i, (limit, price) in enumerate(rows) if limit is not None or price is not None)
    if any(limit is None and price is None for limit, price in rows[:last_active]):
        return None, "tier_gap"
    raw: list[dict] = []
    for limit, price in rows[: last_active + 1]:
        if price is None:
            return None, "price_required"
        raw.append({"limit": limit, "price": price})
    try:
        tiers = validate_tiers(raw)
    except TierError as exc:
        return None, str(exc)
    return [{"limit": tier.limit, "price": tier.price} for tier in tiers], None


def zones_fields(tier_count: int, price_unit: str, max_zones: int = MAX_ZONES) -> dict:
    """Return form fields for the time zones and the usage scope."""
    fields: dict = {}
    for zone in range(1, max_zones + 1):
        fields[vol.Optional(f"zone_{zone}_name")] = selector.TextSelector()
        fields[vol.Optional(f"zone_{zone}_start")] = selector.TimeSelector()
        fields[vol.Optional(f"zone_{zone}_end")] = selector.TimeSelector()
        fields[vol.Optional(f"zone_{zone}_days")] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=weekday_options(),
                multiple=True,
                mode=selector.SelectSelectorMode.LIST,
                translation_key="weekday",
            )
        )
        for index in range(1, tier_count + 1):
            fields[vol.Optional(f"zone_{zone}_price_{index}")] = numeric_text(price_unit)
    fields[vol.Optional("usage_scope")] = selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[USAGE_SCOPE_TOTAL, USAGE_SCOPE_ZONE],
            mode=selector.SelectSelectorMode.LIST,
            translation_key="usage_scope",
            sort=False,
        )
    )
    return fields


def zones_suggested(zones: list[dict] | None, usage_scope: str | None, tier_count: int, max_zones: int = MAX_ZONES) -> dict:
    """Return suggested values of the time-zone fields for the stored zones."""
    suggested: dict = {"usage_scope": usage_scope or USAGE_SCOPE_TOTAL}
    for index in range(1, max_zones + 1):
        zone = (zones or [])[index - 1] if zones and index <= len(zones) else None
        suggested[f"zone_{index}_name"] = None if zone is None else zone.get("name")
        suggested[f"zone_{index}_start"] = None if zone is None else zone.get("start")
        suggested[f"zone_{index}_end"] = None if zone is None else zone.get("end")
        days = None if zone is None else zone.get("days")
        # Select options carry strings; the parser accepts them as well as numbers
        suggested[f"zone_{index}_days"] = None if days is None else [str(day) for day in days]
        prices = [] if zone is None else list(zone.get("prices") or [])
        for tier in range(1, tier_count + 1):
            suggested[f"zone_{index}_price_{tier}"] = text_number(
                prices[tier - 1] if tier <= len(prices) else (prices[-1] if prices else None)
            )
    return suggested


def parse_zones_form(user_input: dict, tier_count: int, max_zones: int = MAX_ZONES) -> tuple[list[dict] | None, str | None]:
    """Return (zones, error key) in the storage format of the engine."""
    if not_a_number(user_input, [f"zone_{zone}_price_{index}" for zone in range(1, max_zones + 1) for index in range(1, tier_count + 1)]):
        return None, "not_a_number"
    raw: list[dict] = []
    for zone in range(1, max_zones + 1):
        start = user_input.get(f"zone_{zone}_start")
        end = user_input.get(f"zone_{zone}_end")
        prices = [number(user_input.get(f"zone_{zone}_price_{index}")) for index in range(1, tier_count + 1)]
        prices = [price for price in prices if price is not None]
        name = (user_input.get(f"zone_{zone}_name") or "").strip()
        if start is None and end is None and not prices and not name:
            continue
        if start is None or end is None:
            return None, "zone_time_required"
        if not prices:
            return None, "zone_price_required"
        raw.append(
            {
                "name": name,
                "start": start,
                "end": end,
                "days": user_input.get(f"zone_{zone}_days"),
                "prices": prices,
            }
        )
    if not raw:
        return None, "zone_time_required"
    try:
        zones = validate_zones(raw, tier_count)
    except ZoneError as exc:
        return None, str(exc)
    return [zone.as_dict() for zone in zones], None
