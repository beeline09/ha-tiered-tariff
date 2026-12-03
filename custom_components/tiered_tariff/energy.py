"""Link the tariff's price to the Energy dashboard.

The Energy dashboard prices every portion of energy with the price entity of
its grid source at that moment. When our rate sensor is selected there, the
cost shown in the dashboard becomes exact for any combination of volume
ranges and time zones. The link is applied again at every start, so a renamed
rate sensor heals itself.
"""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import CONF_ENERGY_GRID_SOURCES, DOMAIN, LOGGER
from .coordinator import TieredTariffCoordinator


def _matching_grid_sources(
    hass: HomeAssistant, coordinator: TieredTariffCoordinator, sources: list[dict]
) -> list[str]:
    """Return the energy sensors of grid sources that belong to the same meter.

    Matches the selected sensor itself, the sensors of the same device, and the
    sensors listed explicitly in ``energy_grid_sources``.
    """
    explicit = set(coordinator.settings.get(CONF_ENERGY_GRID_SOURCES) or [])
    device_id = coordinator.device_source_id()
    registry = er.async_get(hass)
    matched: list[str] = []
    for source in sources:
        if source.get("type") != "grid":
            continue
        stat = source.get("stat_energy_from")
        if not isinstance(stat, str):
            continue
        if stat == coordinator.source_entity_id or stat in explicit:
            matched.append(stat)
            continue
        if device_id is not None:
            registry_entry = registry.async_get(stat)
            if registry_entry is not None and registry_entry.device_id == device_id:
                matched.append(stat)
    return matched


async def async_link_energy_panel(
    hass: HomeAssistant, coordinator: TieredTariffCoordinator, price_entity_id: str | None
) -> list[str]:
    """Select the rate sensor as the price of the meter's grid sources; returns them."""
    if not price_entity_id:
        return []
    try:
        from homeassistant.components.energy.data import async_get_manager

        manager = await async_get_manager(hass)
        prefs = manager.data
    except Exception as exc:  # noqa: BLE001 - the Energy dashboard is optional
        LOGGER.debug("Energy dashboard is not available: %s", exc)
        return []
    if not prefs:
        return []
    sources = prefs.get("energy_sources") or []
    targets = _matching_grid_sources(hass, coordinator, sources)
    if not targets:
        LOGGER.info(
            "The Energy dashboard has no grid source for %s; select %s as its price manually",
            coordinator.source_entity_id,
            price_entity_id,
        )
        return []
    updated = [dict(source) for source in sources]
    changed = False
    for source in updated:
        if source.get("type") == "grid" and source.get("stat_energy_from") in targets:
            if source.get("entity_energy_price") != price_entity_id or source.get("number_energy_price") is not None:
                source["entity_energy_price"] = price_entity_id
                source["number_energy_price"] = None
                changed = True
    if changed:
        await manager.async_update({"energy_sources": updated})
    return targets


#: Keys of an Energy dashboard source that name an entity
ENERGY_SOURCE_ENTITY_KEYS = (
    "stat_energy_from",
    "stat_energy_to",
    "stat_cost",
    "stat_compensation",
    "entity_energy_price",
    "entity_energy_price_export",
)


async def async_rename_energy_entity(
    hass: HomeAssistant, old_entity_id: str, new_entity_id: str
) -> bool:
    """Point the Energy dashboard to the new id of a renamed entity; tells whether it changed.

    Home Assistant renames entity ids itself when a device changes its area, and it
    does not update the dashboard for a meter or a price sensor, so we do it.
    """
    try:
        from homeassistant.components.energy.data import async_get_manager

        manager = await async_get_manager(hass)
        prefs = manager.data
    except Exception as exc:  # noqa: BLE001 - the Energy dashboard is optional
        LOGGER.debug("Energy dashboard is not available: %s", exc)
        return False
    sources = prefs.get("energy_sources") or []
    if not any(source.get(key) == old_entity_id for source in sources for key in ENERGY_SOURCE_ENTITY_KEYS):
        return False
    updated = []
    for source in sources:
        copy = dict(source)
        for key in ENERGY_SOURCE_ENTITY_KEYS:
            if copy.get(key) == old_entity_id:
                copy[key] = new_entity_id
        updated.append(copy)
    await manager.async_update({"energy_sources": updated})
    LOGGER.info("Energy dashboard: %s replaced by %s", old_entity_id, new_entity_id)
    return True


async def async_unlink_energy_panel(hass: HomeAssistant, price_entity_id: str | None) -> None:
    """Remove the rate sensor from the Energy dashboard (when the tariff is deleted)."""
    if not price_entity_id:
        return
    try:
        from homeassistant.components.energy.data import async_get_manager

        manager = await async_get_manager(hass)
        prefs = manager.data
    except Exception as exc:  # noqa: BLE001 - nothing to clean up then
        LOGGER.debug("Energy dashboard is not available: %s", exc)
        return
    if not prefs:
        return
    updated = [dict(source) for source in (prefs.get("energy_sources") or [])]
    changed = False
    for source in updated:
        if source.get("entity_energy_price") == price_entity_id:
            source["entity_energy_price"] = None
            changed = True
    if changed:
        await manager.async_update({"energy_sources": updated})
