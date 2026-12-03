"""The Tiered tariff integration: any number of price ranges by volume and by time of day.

Tariffs are added through the config flow only (no ``configuration.yaml`` keys).
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .config_flow import TieredTariffConfigFlow  # noqa: F401 - registers the config flow
from .const import CONF_LINK_ENERGY_PANEL, DOMAIN, ENTITY_RATE, LOGGER
from .coordinator import TieredTariffCoordinator
from .energy import async_link_energy_panel, async_unlink_energy_panel
from .forms import number

PLATFORMS = [Platform.SENSOR]
SERVICE_SET_PERIOD_USAGE = "set_period_usage"

# Tariffs come from config entries only: the key in configuration.yaml takes no options
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else [value]


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the services; the tariffs themselves come from config entries."""
    _async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one tariff from a config entry."""
    coordinator = TieredTariffCoordinator(hass, entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await coordinator.async_setup()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.schedule_refresh()
    if coordinator.settings.get(CONF_LINK_ENERGY_PANEL, True):
        price_entity_id = _rate_entity_id(hass, entry)
        linked = await async_link_energy_panel(hass, coordinator, price_entity_id)
        if linked:
            LOGGER.debug("Price %s linked to the Energy dashboard sources %s", price_entity_id, linked)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload one tariff."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: TieredTariffCoordinator | None = hass.data[DOMAIN].pop(entry.entry_id, None)
        if coordinator is not None:
            await coordinator.async_unload()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the tariff in the Energy dashboard when it is deleted."""
    await async_unlink_energy_panel(hass, _rate_entity_id(hass, entry))


def _rate_entity_id(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_{ENTITY_RATE}"
    )


def _async_setup_services(hass: HomeAssistant) -> None:
    """Register the services (once)."""
    if hass.services.has_service(DOMAIN, SERVICE_SET_PERIOD_USAGE):
        return

    async def async_set_period_usage(call: ServiceCall) -> None:
        usage = number(call.data.get("usage"))
        if usage is None or usage < 0:
            LOGGER.warning("%s: a non-negative number is required", SERVICE_SET_PERIOD_USAGE)
            return
        registry = er.async_get(hass)
        coordinators: dict[str, TieredTariffCoordinator] = {}
        entity_ids = _as_list(call.data.get("entity_id") or [])
        for entity_id in entity_ids:
            registry_entry = registry.async_get(entity_id)
            if registry_entry is None or registry_entry.config_entry_id is None:
                continue
            coordinator = hass.data.get(DOMAIN, {}).get(registry_entry.config_entry_id)
            if coordinator is not None:
                coordinators[coordinator.entry.entry_id] = coordinator
        if not coordinators:
            LOGGER.warning("%s: no tariff entity among the targets", SERVICE_SET_PERIOD_USAGE)
            return
        for coordinator in coordinators.values():
            await coordinator.async_set_usage(usage)

    hass.services.async_register(DOMAIN, SERVICE_SET_PERIOD_USAGE, async_set_period_usage)
