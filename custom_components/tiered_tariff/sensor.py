"""Entities created by the Tiered tariff integration."""
from __future__ import annotations

from collections.abc import Callable
import dataclasses
from datetime import datetime
import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from .const import (
    CONF_SOURCE_ENTITY,
    DEFAULT_ENERGY_UNIT,
    DOMAIN,
    ENTITY_AVERAGE_RATE,
    ENTITY_CURRENT_ZONE,
    ENTITY_FORECAST_COST,
    ENTITY_FORECAST_ENERGY,
    ENTITY_NEXT_TIER,
    ENTITY_NEXT_ZONE_CHANGE,
    ENTITY_PERIOD_COST,
    ENTITY_PERIOD_ENERGY,
    ENTITY_RATE,
    ENTITY_ZONE_COST,
    ENTITY_ZONE_ENERGY,
    USAGE_SCOPE_TOTAL,
)
from .calculator import currency_symbol
from .coordinator import TieredTariffCoordinator
from .engine import TariffState, next_zone_change

_LOGGER = logging.getLogger(__name__)


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _device_info_fields() -> set[str]:
    """Return the field names of DeviceInfo (a dataclass since Home Assistant 2026.12)."""
    if dataclasses.is_dataclass(dr.DeviceInfo):
        return {field.name for field in dataclasses.fields(dr.DeviceInfo)}
    return set(getattr(dr.DeviceInfo, "__annotations__", {}))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create the entities of one tariff entry."""
    coordinator: TieredTariffCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = [
        PeriodEnergySensor(coordinator),
        PeriodCostSensor(coordinator),
        RateSensor(coordinator),
        AverageRateSensor(coordinator),
        NextTierSensor(coordinator),
        ForecastEnergySensor(coordinator),
        ForecastCostSensor(coordinator),
    ]
    if coordinator.engine.zones:
        entities.append(CurrentZoneSensor(coordinator))
        entities.append(NextZoneChangeSensor(coordinator))
        for index, zone in enumerate(coordinator.engine.zones):
            entities.append(ZoneUsageSensor(coordinator, index, zone.name))
            entities.append(ZoneCostSensor(coordinator, index, zone.name))
    async_add_entities(entities)


class TieredTariffSensor(SensorEntity):
    """Common wiring: one device per tariff entry, updated by the coordinator."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: TieredTariffCoordinator, translation_key: str, unique_suffix: str
    ) -> None:
        self.coordinator = coordinator
        self._attr_translation_key = translation_key
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{unique_suffix}"
        self._attr_device_info = self._device_info(coordinator)

    @staticmethod
    def _device_info(coordinator: TieredTariffCoordinator) -> dr.DeviceInfo:
        link: dict[str, Any] = {}
        source = coordinator.source_device_entry()
        if source is not None and "via_device_id" in _device_info_fields():
            # Show the tariff under the meter's device: since Home Assistant 2026.12 the device is
            # passed by its registry id (ESPHome devices have no identifiers, only a MAC connection)
            link["via_device_id"] = source.id
        elif source is not None and source.identifiers:
            # Older versions: via_device takes one of the meter device's identifiers
            link["via_device"] = next(iter(source.identifiers))
        return dr.DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name=coordinator.entry.title,
            manufacturer="Tiered tariff",
            model="Tiered tariff",
            **link,
        )

    @property
    def available(self) -> bool:  # type: ignore[override]
        # Values stay valid while the meter is briefly unavailable: only a missing meter hides them
        return self.coordinator.source_entity_id is not None

    @property
    def energy_unit(self) -> str:
        return self.coordinator.energy_unit or DEFAULT_ENERGY_UNIT

    @property
    def price_unit(self) -> str:
        return f"{currency_symbol(self.hass.config.currency)}/{self.energy_unit}"

    @property
    def money_unit(self) -> str:
        return currency_symbol(self.hass.config.currency)

    def shown(self) -> TariffState:
        return self.coordinator.snapshot(dt_util.now())

    @callback
    def _async_updated(self) -> None:
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.coordinator.async_add_listener(self._async_updated)

    async def async_will_remove_from_hass(self) -> None:
        self.coordinator.async_remove_listener(self._async_updated)


class PeriodEnergySensor(RestoreEntity, TieredTariffSensor):
    """Consumption since the start of the billing period; also keeps the saved state."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator: TieredTariffCoordinator) -> None:
        super().__init__(coordinator, ENTITY_PERIOD_ENERGY, ENTITY_PERIOD_ENERGY)

    @property
    def native_unit_of_measurement(self) -> str:
        return self.energy_unit

    @property
    def native_value(self) -> float | None:
        state = self.shown()
        return None if state.period_start is None else round(state.usage, 6)

    @property
    def extra_state_attributes(self) -> dict:
        # Everything needed to continue exactly where we stopped
        state = self.coordinator.state
        zones = self.coordinator.engine.zones

        def by_name(values: list[float]) -> dict[str, float]:
            return {zone.name: values[i] if i < len(values) else 0.0 for i, zone in enumerate(zones)}

        return {
            "period_start": _iso(state.period_start),
            "period_end": _iso(state.period_end),
            "cost": state.cost,
            "zone_usage": by_name(state.zone_usage),
            "zone_cost": by_name(state.zone_cost),
            "base_usage": state.base_usage,
            "last_reading": state.last_reading,
            "last_reading_time": _iso(state.last_reading_time),
            "priced_with": state.priced_with,
            "version_key": state.version_key,
            "version_start": _iso(state.version_start),
            "since_usage": state.since_usage,
            "since_cost": state.since_cost,
            "since_base_usage": state.since_base_usage,
            "since_zone_usage": by_name(state.since_zone_usage),
            "since_zone_cost": by_name(state.since_zone_cost),
            "source_entity_id": self.coordinator.source_entity_id,
            "source_available": self.coordinator.source_available,
        }

    async def async_added_to_hass(self) -> None:
        last_state = await self.async_get_last_state()
        await self.coordinator.async_restore(last_state)
        await super().async_added_to_hass()


class PeriodCostSensor(TieredTariffSensor):
    """Cost of the current billing period, by volume ranges and time zones."""

    # "total", not "total_increasing": the cost starts anew every period
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: TieredTariffCoordinator) -> None:
        super().__init__(coordinator, ENTITY_PERIOD_COST, ENTITY_PERIOD_COST)

    @property
    def native_unit_of_measurement(self) -> str:
        return self.money_unit

    @property
    def native_value(self) -> float | None:
        state = self.shown()
        return None if state.period_start is None else round(state.cost, 6)

    @property
    def extra_state_attributes(self) -> dict:
        state = self.shown()
        return {
            "usage": round(state.usage, 6),
            "average_price": self.coordinator.engine.average_price(state),
            "zone_cost": {
                zone.name: state.zone_cost[i] if i < len(state.zone_cost) else 0.0
                for i, zone in enumerate(self.coordinator.engine.zones)
            },
        }


class RateSensor(TieredTariffSensor):
    """Price of the next energy unit right now: the zone and volume range valid at the moment.

    This is the entity to select as the price of the grid source in the Energy
    dashboard: Home Assistant prices every portion of energy with it.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:tag-text-outline"

    def __init__(self, coordinator: TieredTariffCoordinator) -> None:
        super().__init__(coordinator, ENTITY_RATE, ENTITY_RATE)

    @property
    def native_unit_of_measurement(self) -> str:
        return self.price_unit

    @property
    def native_value(self) -> float | None:
        now = dt_util.now()
        return round(self.coordinator.engine.price_at(self.shown(), now)[0], 6)

    @property
    def extra_state_attributes(self) -> dict:
        now = dt_util.now()
        state = self.shown()
        engine = self.coordinator.engine
        _price, tier_number, zone_index = engine.price_at(state, now)
        tier = engine.tiers[tier_number - 1]
        zones = engine.zones
        upcoming = engine.next_version(now)
        return {
            "tier": tier_number,
            "tier_count": engine.tier_count,
            "tier_limit": tier.limit,
            "remaining_in_tier": engine.remaining_in_tier(state, now),
            "zone": None if zone_index is None else zones[zone_index].name,
            "next_zone_change": _iso(next_zone_change(zones, now)),
            "tariff_from": None if engine.current.start is None else engine.current.start.isoformat(),
            "next_tariff_from": None if upcoming is None else upcoming.start.isoformat(),  # type: ignore[union-attr]
            "usage": round(state.usage, 6),
            "usage_scope": engine.usage_scope,
            "tiers": [{"limit": t.limit, "price": t.price} for t in engine.tiers],
            "zones": [zone.as_dict() for zone in zones],
        }


class AverageRateSensor(TieredTariffSensor):
    """Cost per energy unit in the current period."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: TieredTariffCoordinator) -> None:
        super().__init__(coordinator, ENTITY_AVERAGE_RATE, ENTITY_AVERAGE_RATE)

    @property
    def native_unit_of_measurement(self) -> str:
        return self.price_unit

    @property
    def native_value(self) -> float | None:
        average = self.coordinator.engine.average_price(self.shown())
        return None if average is None else round(average, 6)


class NextTierSensor(TieredTariffSensor):
    """How much energy is left in the current volume range (0 in the last one)."""

    # No device class: a remainder is not an energy total
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator: TieredTariffCoordinator) -> None:
        super().__init__(coordinator, ENTITY_NEXT_TIER, ENTITY_NEXT_TIER)

    @property
    def native_unit_of_measurement(self) -> str:
        return self.energy_unit

    @property
    def native_value(self) -> float | None:
        remaining = self.coordinator.engine.remaining_in_tier(self.shown(), dt_util.now())
        return 0.0 if remaining is None else round(max(0.0, remaining), 6)

    @property
    def extra_state_attributes(self) -> dict:
        now = dt_util.now()
        state = self.shown()
        _price, tier_number, _zone = self.coordinator.engine.price_at(state, now)
        return {"tier": tier_number, "is_last_tier": tier_number == self.coordinator.engine.tier_count}


class ForecastEnergySensor(TieredTariffSensor):
    """Usage expected by the end of the period at the current pace."""

    # No device class: a forecast is not an energy total
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: TieredTariffCoordinator) -> None:
        super().__init__(coordinator, ENTITY_FORECAST_ENERGY, ENTITY_FORECAST_ENERGY)

    @property
    def native_unit_of_measurement(self) -> str:
        return self.energy_unit

    @property
    def native_value(self) -> float | None:
        state = self.shown()
        return None if state.period_start is None else round(self.coordinator.engine.forecast_usage(state, dt_util.now()), 6)


class ForecastCostSensor(TieredTariffSensor):
    """Cost expected for the whole period at the average price so far."""

    # No device class: a forecast is not a cost total
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: TieredTariffCoordinator) -> None:
        super().__init__(coordinator, ENTITY_FORECAST_COST, ENTITY_FORECAST_COST)

    @property
    def native_unit_of_measurement(self) -> str:
        return self.money_unit

    @property
    def native_value(self) -> float | None:
        state = self.shown()
        return None if state.period_start is None else round(self.coordinator.engine.forecast_cost(state, dt_util.now()), 6)


class CurrentZoneSensor(TieredTariffSensor):
    """Name of the time zone active right now (or "base" outside all zones)."""

    _attr_icon = "mdi:clock-outline"

    def __init__(self, coordinator: TieredTariffCoordinator) -> None:
        super().__init__(coordinator, ENTITY_CURRENT_ZONE, ENTITY_CURRENT_ZONE)
        self._base_label = "base"

    async def async_added_to_hass(self) -> None:
        translations = await async_get_translations(self.hass, self.hass.config.language, "sensor", {DOMAIN})
        label = translations.get(f"component.{DOMAIN}.entity.sensor.{ENTITY_CURRENT_ZONE}.state.base")
        if isinstance(label, str) and label:
            self._base_label = label
        await super().async_added_to_hass()

    @property
    def native_value(self) -> str:
        _price, _tier_number, zone_index = self.coordinator.engine.price_at(self.shown(), dt_util.now())
        if zone_index is None:
            return self._base_label
        return self.coordinator.engine.zones[zone_index].name

    @property
    def extra_state_attributes(self) -> dict:
        now = dt_util.now()
        return {"next_zone_change": _iso(next_zone_change(self.coordinator.engine.zones, now))}


class NextZoneChangeSensor(TieredTariffSensor):
    """When the active time zone changes next."""

    # No state class: Home Assistant expects none for a timestamp sensor
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: TieredTariffCoordinator) -> None:
        super().__init__(coordinator, ENTITY_NEXT_ZONE_CHANGE, ENTITY_NEXT_ZONE_CHANGE)

    @property
    def native_value(self) -> datetime | None:
        return next_zone_change(self.coordinator.engine.zones, dt_util.now())


class ZoneUsageSensor(TieredTariffSensor):
    """Consumption inside one time zone since the start of the period."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator: TieredTariffCoordinator, index: int, zone_name: str) -> None:
        super().__init__(coordinator, "zone_energy", ENTITY_ZONE_ENERGY.format(index))
        self._index = index
        self._attr_translation_placeholders = {"zone_name": zone_name}

    @property
    def native_unit_of_measurement(self) -> str:
        return self.energy_unit

    @property
    def native_value(self) -> float | None:
        state = self.shown()
        if state.period_start is None:
            return None
        return round(state.zone_usage[self._index] if self._index < len(state.zone_usage) else 0.0, 6)


class ZoneCostSensor(TieredTariffSensor):
    """Cost of the energy consumed inside one time zone since the start of the period."""

    # "total", not "total_increasing": the cost starts anew every period
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: TieredTariffCoordinator, index: int, zone_name: str) -> None:
        super().__init__(coordinator, "zone_cost", ENTITY_ZONE_COST.format(index))
        self._index = index
        self._attr_translation_placeholders = {"zone_name": zone_name}

    @property
    def native_unit_of_measurement(self) -> str:
        return self.money_unit

    @property
    def native_value(self) -> float | None:
        state = self.shown()
        if state.period_start is None:
            return None
        return round(state.zone_cost[self._index] if self._index < len(state.zone_cost) else 0.0, 6)
