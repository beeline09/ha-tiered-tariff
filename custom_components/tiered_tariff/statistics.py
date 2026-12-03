"""Initial usage taken from the long-term statistics of the recorder.

The recorder keeps hourly consumption of every energy sensor regardless of
restarts, so it is the most reliable place to learn how much was consumed since
the start of the billing period when the integration is added or when Home
Assistant was stopped across a period boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import LOGGER


@dataclass(frozen=True)
class StatisticsSnapshot:
    """Consumption known from statistics at the moment of the query."""

    #: Consumption over the complete statistics slots since the period start
    usage: float
    #: Meter reading at the end of the last statistics slot (None if unknown)
    last_state: float | None


async def async_statistics_since(
    hass: HomeAssistant, entity_id: str, start_utc: datetime, end_utc: datetime | None = None
) -> StatisticsSnapshot | None:
    """Return the recorded consumption of ``entity_id`` since ``start_utc`` (until ``end_utc``).

    Returns None when the recorder is not available or has no statistics for
    the sensor; the caller then falls back to its own bookkeeping.
    """
    try:
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )
    except ImportError:
        return None
    try:
        instance = get_instance(hass)
    except KeyError:
        return None

    def _query() -> StatisticsSnapshot | None:
        data = statistics_during_period(
            hass,
            dt_util.as_utc(start_utc),
            None if end_utc is None else dt_util.as_utc(end_utc),
            {entity_id},
            "hour",
            None,
            {"change", "state"},
        )
        rows = data.get(entity_id) or []
        if not rows:
            return None
        usage = 0.0
        for row in rows:
            change = row.get("change")
            if change is not None:
                usage += float(change)
        last_state = rows[-1].get("state")
        return StatisticsSnapshot(
            usage=usage,
            last_state=None if last_state is None else float(last_state),
        )

    try:
        return await instance.async_add_executor_job(_query)
    except Exception:  # noqa: BLE001 - any recorder problem means "no data"
        LOGGER.exception("Could not read statistics of %s", entity_id)
        return None


def usage_with_tail(
    snapshot: StatisticsSnapshot, current_reading: float | None
) -> float:
    """Add the not-yet-recorded tail (after the last statistics slot) to a snapshot."""
    usage = snapshot.usage
    if current_reading is not None and snapshot.last_state is not None:
        tail = current_reading - snapshot.last_state
        if tail > 0:
            usage += tail
    return usage
