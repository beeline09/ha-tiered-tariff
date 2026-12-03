"""The Tiered tariff integration: any number of price ranges by volume and by time of day.

Tariffs are added through the config flow only (no ``configuration.yaml`` keys).
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .config_flow import TieredTariffConfigFlow  # noqa: F401 - registers the config flow
from .const import CONF_LINK_ENERGY_PANEL, DOMAIN, ENTITY_RATE, LOGGER
from .coordinator import TieredTariffCoordinator
from .energy import async_link_energy_panel, async_rename_energy_entity, async_unlink_energy_panel
from .forms import number

PLATFORMS = [Platform.SENSOR]
SERVICE_SET_PERIOD_USAGE = "set_period_usage"
DATA_ENERGY_RENAME_FOLLOW = f"{DOMAIN}_energy_rename_follow"

# Tariffs come from config entries only: the key in configuration.yaml takes no options
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else [value]


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the services; the tariffs themselves come from config entries."""
    _async_setup_services(hass)
    _async_setup_energy_rename_follow(hass)
    return True


def _async_setup_energy_rename_follow(hass: HomeAssistant) -> None:
    """Keep the Energy dashboard in step when Home Assistant renames one of our sensors.

    Home Assistant renames entity ids on its own when a device changes its area, and it
    does not update the price sensor of a dashboard source then.
    """
    if hass.data.get(DATA_ENERGY_RENAME_FOLLOW):
        return

    @callback
    def _async_registry_updated(event: Event) -> None:
        data = event.data
        changes = data.get("changes") or {}
        old_entity_id = data.get("old_entity_id")
        if data["action"] != "update" or old_entity_id is None or "entity_id" not in changes:
            return
        registry_entry = er.async_get(hass).async_get(data["entity_id"])
        if registry_entry is None or registry_entry.platform != DOMAIN:
            return
        hass.async_create_task(async_rename_energy_entity(hass, old_entity_id, data["entity_id"]))

    hass.data[DATA_ENERGY_RENAME_FOLLOW] = hass.bus.async_listen(
        er.EVENT_ENTITY_REGISTRY_UPDATED, _async_registry_updated
    )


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
