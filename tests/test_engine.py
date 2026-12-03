"""Unit tests of the tariff engine and calculator (no Home Assistant needed).

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Register the package without running its __init__ (it imports Home Assistant)
_package = types.ModuleType("tiered_tariff")
_package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "tiered_tariff")]
sys.modules["tiered_tariff"] = _package

from tiered_tariff.calculator import (  # noqa: E402
    Tier,
    TierError,
    current_tier,
    forecast_usage,
    marginal_price,
    period_bounds,
    tier_cost,
    validate_tiers,
)
from tiered_tariff.engine import (  # noqa: E402
    TariffEngine,
    TariffState,
    ZoneError,
    next_zone_change,
    split_interval,
    validate_zones,
    zone_index_at,
)

MSK = timezone(timedelta(hours=3))


def at(text: str) -> datetime:
    """Parse 'YYYY-MM-DD HH:MM[:SS]' as Moscow time (the zone has no daylight saving)."""
    return datetime.fromisoformat(text).replace(tzinfo=MSK)


# The tariff of the project owner: three ranges by volume
OWNER_TIERS = [
    {"limit": 1100, "price": 8.31},
    {"limit": 1700, "price": 11.7},
    {"limit": None, "price": 17.84},
]


class ValidateTiersTests(unittest.TestCase):
    def test_accepts_one_to_many_ranges(self) -> None:
        self.assertEqual(validate_tiers([{"limit": None, "price": 5}]), [Tier(None, 5.0)])
        tiers = validate_tiers(OWNER_TIERS)
        self.assertEqual([t.limit for t in tiers], [1100.0, 1700.0, None])
        self.assertEqual(len(validate_tiers([{"limit": i, "price": 1} for i in range(1, 8)] + [{"limit": None, "price": 1}])), 8)

    def test_rejects_invalid_lists(self) -> None:
        bad = [
            ([], "no_tiers"),
            ([{"limit": 100, "price": 1}], "last_tier_limited"),
            ([{"limit": None, "price": 1}, {"limit": None, "price": 2}], "limit_missing"),
            ([{"limit": 100, "price": 1}, {"limit": 100, "price": 2}, {"limit": None, "price": 3}], "limits_not_increasing"),
            ([{"limit": 200, "price": 1}, {"limit": 100, "price": 2}, {"limit": None, "price": 3}], "limits_not_increasing"),
            ([{"limit": 100}, {"limit": None, "price": 2}], "price_missing"),
            ([{"limit": 100, "price": -1}, {"limit": None, "price": 2}], "price_invalid"),
            ("nope", "no_tiers"),
        ]
        for raw, code in bad:
            with self.subTest(raw=raw), self.assertRaises(TierError, msg=code):
                validate_tiers(raw)


class CostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tiers = validate_tiers(OWNER_TIERS)

    def test_cost_on_range_boundaries(self) -> None:
        cases = {
            0: 0.0,
            500: 4155.0,
            1100: 1100 * 8.31,
            1341.09: 1100 * 8.31 + 241.09 * 11.7,
            1700: 1100 * 8.31 + 600 * 11.7,
            2500: 1100 * 8.31 + 600 * 11.7 + 800 * 17.84,
            3900: 1100 * 8.31 + 600 * 11.7 + 2200 * 17.84,
        }
        for usage, expected in cases.items():
            with self.subTest(usage=usage):
                self.assertAlmostEqual(tier_cost(usage, self.tiers), expected, places=6)

    def test_negative_usage_is_zero(self) -> None:
        self.assertEqual(tier_cost(-5, self.tiers), 0.0)

    def test_current_tier_boundaries(self) -> None:
        self.assertEqual(current_tier(1099.99, self.tiers)[0], 1)
        self.assertEqual(current_tier(1100, self.tiers)[0], 2)  # the next unit costs 11.7
        self.assertEqual(current_tier(1699.99, self.tiers)[0], 2)
        self.assertEqual(current_tier(1700, self.tiers)[0], 3)
        self.assertEqual(current_tier(99999, self.tiers)[0], 3)
        self.assertEqual(marginal_price(1100, self.tiers), 11.7)
        self.assertAlmostEqual(current_tier(100, self.tiers)[2], 1000.0)
        self.assertIsNone(current_tier(2000, self.tiers)[2])


class PeriodTests(unittest.TestCase):
    def test_calendar_month(self) -> None:
        start, end = period_bounds(at("2026-12-03 14:00"), 1)
        self.assertEqual((start, end), (at("2026-12-01"), at("2027-01-01")))

    def test_custom_start_day(self) -> None:
        self.assertEqual(period_bounds(at("2026-12-10 12:00"), 15), (at("2026-11-15"), at("2026-12-15")))
        self.assertEqual(period_bounds(at("2026-12-20 12:00"), 15), (at("2026-12-15"), at("2027-01-15")))
        self.assertEqual(period_bounds(at("2027-01-05 12:00"), 15), (at("2026-12-15"), at("2027-01-15")))

    def test_start_day_is_clamped_to_existing_days(self) -> None:
        # the 31st does not exist: the 28th is used, and Feb 10 lies after Jan 28 and before Feb 28
        self.assertEqual(period_bounds(at("2027-02-10"), 31), (at("2027-01-28"), at("2027-02-28")))

    def test_forecast(self) -> None:
        start, end = at("2026-12-01"), at("2027-01-01")
        self.assertAlmostEqual(forecast_usage(300, at("2026-12-16"), start, end), 300 * 31 / 15)
        self.assertEqual(forecast_usage(300, at("2026-11-20"), start, end), 300)


class ZoneTests(unittest.TestCase):
    DAY = {"name": "День", "start": "07:00:00", "end": "23:00:00", "days": list(range(7)), "prices": [8.0]}
    NIGHT = {"name": "Ночь", "start": "23:00:00", "end": "07:00:00", "prices": [5.0]}

    def test_wraps_over_midnight(self) -> None:
        zones = validate_zones([self.DAY, self.NIGHT], 1)
        self.assertEqual([(z.start, z.end) for z in zones], [(420, 1380), (1380, 420)])
        for text, expected in (("12:00", 0), ("23:30", 1), ("06:59:59", 1), ("07:00:00", 0), ("00:30", 1)):
            with self.subTest(text=text):
                self.assertEqual(zone_index_at(zones, at(f"2026-12-03 {text}")), expected)

    def test_next_change(self) -> None:
        zones = validate_zones([self.DAY, self.NIGHT], 1)
        self.assertEqual(next_zone_change(zones, at("2026-12-03 12:00")), at("2026-12-03 23:00"))
        self.assertEqual(next_zone_change(zones, at("2026-12-03 23:00")), at("2026-12-04 07:00"))
        self.assertIsNone(next_zone_change([], at("2026-12-03 12:00")))

    def test_split_across_midnight(self) -> None:
        zones = validate_zones([self.DAY, self.NIGHT], 1)
        pieces = split_interval(zones, at("2026-12-03 22:00"), at("2026-12-04 08:00"))
        self.assertEqual([(s.isoformat(), e.isoformat(), z) for s, e, z in pieces], [
            ("2026-12-03T22:00:00+03:00", "2026-12-03T23:00:00+03:00", 0),
            ("2026-12-03T23:00:00+03:00", "2026-12-04T07:00:00+03:00", 1),
            ("2026-12-04T07:00:00+03:00", "2026-12-04T08:00:00+03:00", 0),
        ])

    def test_overlap_is_rejected(self) -> None:
        with self.assertRaises(ZoneError):
            validate_zones([self.DAY, dict(self.NIGHT, end="08:00:00")], 1)
        with self.assertRaises(ZoneError):  # overlapping on Sunday only
            validate_zones(
                [
                    dict(self.DAY, days=[6]),
                    {"name": "x", "start": "10:00", "end": "12:00", "days": [6], "prices": [1]},
                ],
                1,
            )

    def test_gaps_and_weekdays(self) -> None:
        zones = validate_zones([dict(self.DAY, days=[0, 1, 2, 3, 4])], 1)  # only on weekdays
        self.assertEqual(zone_index_at(zones, at("2026-12-03 12:00")), 0)  # Thursday
        self.assertIsNone(zone_index_at(zones, at("2026-12-05 12:00")))  # Saturday: gap
        self.assertIsNone(zone_index_at(zones, at("2026-12-03 05:00")))  # night: gap

    def test_end_at_midnight_and_full_day(self) -> None:
        zones = validate_zones([{"name": "a", "start": "07:00", "end": "00:00", "prices": [1]}, {"name": "b", "start": "00:00", "end": "07:00", "prices": [2]}], 1)
        self.assertEqual([(z.start, z.end) for z in zones], [(420, 1440), (0, 420)])
        whole = validate_zones([{"name": "all", "start": "00:00", "end": "00:00", "prices": [1]}], 1)
        self.assertEqual(zone_index_at(whole, at("2026-12-03 15:00")), 0)

    def test_invalid_input(self) -> None:
        bad = [
            [{"name": "a", "start": "25:00", "end": "07:00", "prices": [1]}],
            [{"name": "a", "start": "07:00", "end": "07:00", "prices": [1]}],
            [{"name": "a", "start": "07:00", "end": "09:00", "prices": []}],
            [{"name": "a", "start": "07:00", "end": "09:00", "prices": [-1]}],
            [{"name": "a", "start": "07:00", "end": "09:00", "days": [9], "prices": [1]}],
        ]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(ZoneError):
                validate_zones(raw, 1)


class EngineTests(unittest.TestCase):
    def engine(self, tiers=None, zones=None, scope="total", start_day=1) -> TariffEngine:
        settings = {
            "tiers": tiers if tiers is not None else OWNER_TIERS,
            "zones": zones or [],
            "usage_scope": scope,
            "period_start_day": start_day,
        }
        return TariffEngine.from_settings(settings)

    def test_progressive_only_matches_closed_formula(self) -> None:
        engine = self.engine()
        state = TariffState()
        self.assertFalse(engine.apply_reading(state, 0.0, at("2026-12-01 00:00")))
        for index, reading in enumerate([100, 500, 1099, 1101, 1500, 1700, 1705], start=1):
            engine.apply_reading(state, reading, at("2026-12-01 00:00") + timedelta(hours=index))
        self.assertAlmostEqual(state.usage, 1705.0)
        self.assertAlmostEqual(state.cost, tier_cost(1705, engine.tiers), places=9)
        self.assertEqual(engine.price_at(state, at("2026-12-01 10:00")), (17.84, 3, None))
        self.assertEqual(engine.remaining_in_tier(state, at("2026-12-01 10:00")), None)

    def test_first_reading_only_sets_the_base(self) -> None:
        engine = self.engine()
        state = TariffState()
        self.assertFalse(engine.apply_reading(state, 1000.0, at("2026-12-01 00:00")))
        self.assertEqual((state.usage, state.cost), (0.0, 0.0))

    def test_large_gap_crossing_a_range_is_priced_exactly(self) -> None:
        engine = self.engine()
        state = TariffState()
        engine.apply_reading(state, 0.0, at("2026-12-01 00:00"))
        engine.apply_reading(state, 900.0, at("2026-12-02 00:00"))
        engine.apply_reading(state, 1200.0, at("2026-12-05 00:00"))  # 300 kWh while Home Assistant was down
        self.assertAlmostEqual(state.cost, tier_cost(1200, engine.tiers))
        self.assertAlmostEqual(engine.segment_cost(300, 900, None), 200 * 8.31 + 100 * 11.7)

    def test_source_meter_reset(self) -> None:
        engine = self.engine()
        state = TariffState()
        engine.apply_reading(state, 0.0, at("2026-12-01 00:00"))
        engine.apply_reading(state, 100.0, at("2026-12-01 00:30"))
        engine.apply_reading(state, 5.0, at("2026-12-01 01:00"))  # the meter went to zero and counted 5 again
        self.assertEqual(state.usage, 105.0)

    def test_time_of_use_only(self) -> None:
        zones = [
            {"name": "День", "start": "07:00", "end": "23:00", "prices": [8.0]},
            {"name": "Ночь", "start": "23:00", "end": "07:00", "prices": [5.0]},
        ]
        engine = self.engine(tiers=[{"limit": None, "price": 8.0}], zones=zones)
        state = TariffState()
        moment = at("2026-12-03 22:00")
        engine.apply_reading(state, 0.0, moment)
        for _ in range(10):  # one kWh every hour from 22:00 to 08:00
            moment += timedelta(hours=1)
            engine.apply_reading(state, state.last_reading + 1.0, moment)
        self.assertAlmostEqual(state.usage, 10.0)
        self.assertAlmostEqual(state.zone_usage[1], 8.0)  # 23:00..07:00
        self.assertAlmostEqual(state.zone_usage[0], 2.0)  # 22..23 and 07..08
        self.assertAlmostEqual(state.cost, 8 * 5.0 + 2 * 8.0)
        self.assertEqual(engine.price_at(state, at("2026-12-04 03:00")), (5.0, 1, 1))
        self.assertEqual(engine.price_at(state, at("2026-12-04 12:00")), (8.0, 1, 0))

    def test_reading_spanning_a_zone_change_is_split_by_time(self) -> None:
        zones = [{"name": "Ночь", "start": "23:00", "end": "07:00", "prices": [5.0]}]
        engine = self.engine(tiers=[{"limit": None, "price": 8.0}], zones=zones)
        state = TariffState()
        engine.apply_reading(state, 0.0, at("2026-12-03 22:00"))
        engine.apply_reading(state, 10.0, at("2026-12-04 00:00"))  # 10 kWh in two hours: 1 h day, 1 h night
        self.assertAlmostEqual(state.zone_usage[0], 5.0)
        self.assertAlmostEqual(state.base_usage, 5.0)
        self.assertAlmostEqual(state.cost, 5 * 8.0 + 5 * 5.0)

    def test_combined_ranges_and_zones(self) -> None:
        zones = [{"name": "Ночь", "start": "23:00", "end": "07:00", "prices": [5.1, 7.2, 11.5]}]
        engine = self.engine(zones=zones)
        state = TariffState()
        engine.apply_reading(state, 0.0, at("2026-12-03 20:00"))
        engine.apply_reading(state, 1000.0, at("2026-12-03 22:00"))
        engine.apply_reading(state, 1120.0, at("2026-12-04 00:00"))
        # 120 kWh in two hours: 60 by day in the first range at 8.31, then 60 at night: 40 in the first range at 5.1, 20 in the second at 7.2
        self.assertAlmostEqual(state.cost, tier_cost(1000, engine.tiers) + 60 * 8.31 + 40 * 5.1 + 20 * 7.2)
        self.assertAlmostEqual(state.zone_usage[0], 60.0)
        self.assertAlmostEqual(state.base_usage, 1000.0 + 60.0)
        self.assertEqual(engine.price_at(state, at("2026-12-04 03:00")), (7.2, 2, 0))
        self.assertEqual(engine.price_at(state, at("2026-12-04 12:00")), (11.7, 2, None))
        self.assertAlmostEqual(engine.remaining_in_tier(state, at("2026-12-04 12:00")), 580.0)

    def test_zone_scope_counts_each_zone_separately(self) -> None:
        zones = [
            {"name": "День", "start": "07:00", "end": "23:00", "prices": [8.0, 10.0]},
            {"name": "Ночь", "start": "23:00", "end": "07:00", "prices": [5.0, 6.0]},
        ]
        engine = self.engine(tiers=[{"limit": 100, "price": 8.0}, {"limit": None, "price": 10.0}], zones=zones, scope="zone")
        state = TariffState()
        moment = at("2026-12-03 12:00")
        engine.apply_reading(state, 0.0, moment)
        # 150 kWh by day: 100 at 8.0, 50 at 10.0
        moment += timedelta(hours=11)
        engine.apply_reading(state, 150.0, moment)
        # 50 kWh at night: all at 5.0 because the night zone has its own counter
        moment += timedelta(hours=4)
        engine.apply_reading(state, 200.0, moment)
        self.assertAlmostEqual(state.cost, 100 * 8.0 + 50 * 10.0 + 50 * 5.0)
        self.assertEqual(engine.price_at(state, at("2026-12-04 03:00")), (5.0, 1, 1))
        self.assertEqual(engine.price_at(state, at("2026-12-04 12:00")), (10.0, 2, 0))

    def test_period_rollover_while_running(self) -> None:
        engine = self.engine()
        state = TariffState()
        engine.apply_reading(state, 100.0, at("2026-11-30 23:00"))
        engine.apply_reading(state, 300.0, at("2026-11-30 23:59"))
        engine.rollover(state, at("2026-12-01 00:00"))  # the scheduled boundary
        self.assertEqual(state.usage, 0.0)
        self.assertEqual(state.cost, 0.0)
        self.assertEqual(state.last_reading, 300.0)
        engine.apply_reading(state, 302.0, at("2026-12-01 00:30"))
        self.assertEqual(state.usage, 2.0)
        self.assertAlmostEqual(state.cost, 2 * 8.31)

    def test_period_rollover_while_stopped(self) -> None:
        engine = self.engine()
        state = TariffState()
        engine.apply_reading(state, 100.0, at("2026-11-30 22:00"))
        engine.apply_reading(state, 108.0, at("2026-12-01 02:00"))  # 8 kWh in four hours, two of them in December
        self.assertEqual(state.period_start, at("2026-12-01"))
        self.assertEqual(state.usage, 4.0)
        self.assertAlmostEqual(state.cost, 4 * 8.31)
        self.assertAlmostEqual(engine.forecast_usage(state, at("2026-12-01 02:00")), 4 * 31 * 12)

    def test_custom_start_day(self) -> None:
        engine = self.engine(start_day=15)
        state = TariffState()
        engine.apply_reading(state, 0.0, at("2026-12-14 23:00"))
        engine.apply_reading(state, 7.0, at("2026-12-15 01:00"))
        self.assertEqual(state.period_start, at("2026-12-15"))
        self.assertEqual(state.usage, 3.5)

    def test_initial_usage_and_forecasts(self) -> None:
        engine = self.engine()
        state = TariffState()
        engine.set_initial_usage(state, 275.2, at("2026-12-03 15:00"))
        self.assertAlmostEqual(state.cost, 275.2 * 8.31)
        self.assertAlmostEqual(engine.average_price(state), 8.31)
        self.assertAlmostEqual(engine.forecast_cost(state, at("2026-12-03 15:00")), engine.forecast_usage(state, at("2026-12-03 15:00")) * 8.31)
        self.assertEqual(engine.forecast_cost(TariffState(), at("2026-12-03 15:00")), 0.0)

    def test_buckets_follow_zone_count(self) -> None:
        engine = self.engine(tiers=[{"limit": None, "price": 1}], zones=[{"name": "z", "start": "00:00", "end": "00:00", "prices": [2]}])
        state = TariffState()
        engine.apply_reading(state, 0.0, at("2026-12-03 00:00"))
        engine.apply_reading(state, 4.0, at("2026-12-03 01:00"))
        self.assertEqual(state.zone_usage, [4.0])
        self.assertEqual(state.zone_cost, [8.0])
        self.assertEqual(state.base_usage, 0.0)

    def test_reprice_follows_new_prices_without_zones(self) -> None:
        # The cost was counted with a typo in the price, the prices were corrected afterwards
        old = self.engine(tiers=[{"limit": 1100, "price": 8.266}, {"limit": None, "price": 17.84}])
        state = TariffState()
        old.set_initial_usage(state, 1200.0, at("2026-12-03 21:00"))
        self.assertAlmostEqual(state.cost, 1100 * 8.266 + 100 * 17.84)
        new = self.engine()
        self.assertNotEqual(state.priced_with, new.fingerprint)
        new.reprice(state)
        self.assertAlmostEqual(state.cost, tier_cost(1200.0, new.tiers))
        self.assertEqual(state.priced_with, new.fingerprint)
        new.reprice(state)  # repeated pricing changes nothing
        self.assertAlmostEqual(state.cost, tier_cost(1200.0, new.tiers))

    def test_reprice_with_separate_zone_counters_is_exact(self) -> None:
        zones = [{"name": "night", "start": "23:00", "end": "07:00", "prices": [4]}]
        old = self.engine(tiers=[{"limit": 10, "price": 5}, {"limit": None, "price": 8}], zones=zones, scope="zone")
        state = TariffState()
        old.apply_reading(state, 0.0, at("2026-12-03 06:00"))
        old.apply_reading(state, 6.0, at("2026-12-03 08:00"))  # one hour of the night zone, one hour outside
        self.assertEqual((state.zone_usage, state.base_usage), ([3.0], 3.0))
        new = self.engine(tiers=[{"limit": 5, "price": 6}, {"limit": None, "price": 9}], zones=zones, scope="zone")
        new.reprice(state)
        self.assertAlmostEqual(state.cost, 3 * 6 + 3 * 4)
        self.assertAlmostEqual(state.zone_cost[0], 12.0)

    def test_reprice_with_one_counter_fills_the_ranges_by_shares(self) -> None:
        zones = [{"name": "night", "start": "23:00", "end": "07:00", "prices": [4]}]
        engine = self.engine(tiers=[{"limit": 10, "price": 5}, {"limit": None, "price": 8}], zones=zones, scope="total")
        state = TariffState()
        engine.apply_reading(state, 0.0, at("2026-12-03 06:00"))
        engine.apply_reading(state, 20.0, at("2026-12-03 08:00"))  # half in the night zone, half outside
        engine.reprice(state)
        self.assertAlmostEqual(state.cost, 10 * (0.5 * 4 + 0.5 * 5) + 10 * (0.5 * 4 + 0.5 * 8))
        self.assertAlmostEqual(sum(state.zone_cost), 10 * 0.5 * 4 + 10 * 0.5 * 4)
        # Below the first range the order of consumption does not matter: the price is exact
        small = TariffState()
        engine.apply_reading(small, 0.0, at("2026-12-03 06:00"))
        engine.apply_reading(small, 6.0, at("2026-12-03 08:00"))
        self.assertAlmostEqual(small.cost, 3 * 4 + 3 * 5)


if __name__ == "__main__":
    unittest.main()
