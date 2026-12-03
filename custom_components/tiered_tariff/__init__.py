"""The Tiered tariff integration: any number of price ranges by volume and by time of day."""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import entity_registry as er

from .config_flow import TieredTariffConfigFlow  # noqa: F401 - registers the config flow
from .const import (
    CONF_INITIAL_USAGE,
    CONF_LINK_ENERGY_PANEL,
    CONF_ENERGY_GRID_SOURCES,
    CONF_NAME,
    CONF_PERIOD_START_DAY,
    CONF_SOURCE_ENTITY,
    CONF_TIERS,
    CONF_USAGE_SCOPE,
    CONF_ZONES,
    DOMAIN,
    ENTITY_RATE,
    LOGGER,
    TIER_LIMIT,
    TIER_PRICE,
    USAGE_SCOPE_TOTAL,
    USAGE_SCOPE_ZONE,
    ZONE_DAYS,
    ZONE_END,
    ZONE_NAME,
    ZONE_PRICES,
    ZONE_START,
)
from .coordinator import TieredTariffCoordinator
from .energy import async_link_energy_panel, async_unlink_energy_panel
from .forms import number

try:  # Home Assistant 2026 and newer
    import probatio as vol
except ImportError:  # older Home Assistant
    import voluptuous as vol  # type: ignore[no-redef]

PLATFORMS = [Platform.SENSOR]
SERVICE_SET_PERIOD_USAGE = "set_period_usage"


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else [value]


def _prices(value: Any) -> list:
    """A single price or a list of prices per volume range."""
    return [value] if isinstance(value, (int, float)) else list(value)


YAML_TIER_SCHEMA = vol.Schema(
    {vol.Optional(TIER_LIMIT): vol.Coerce(float), vol.Required(TIER_PRICE): vol.Coerce(float)}
)
YAML_ZONE_SCHEMA = vol.Schema(
    {
        vol.Optional(ZONE_NAME): str,
        vol.Required(ZONE_START): str,
        vol.Required(ZONE_END): str,
        vol.Optional(ZONE_DAYS): [int],
        vol.Required(ZONE_PRICES): _prices,
    }
)
YAML_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_SOURCE_ENTITY): str,
        vol.Optional(CONF_NAME): str,
        vol.Required(CONF_TIERS): [YAML_TIER_SCHEMA],
        vol.Optional(CONF_ZONES, default=[]): [YAML_ZONE_SCHEMA],
        vol.Optional(CONF_USAGE_SCOPE, default=USAGE_SCOPE_TOTAL): vol.In(
            [USAGE_SCOPE_TOTAL, USAGE_SCOPE_ZONE]
        ),
        vol.Optional(CONF_PERIOD_START_DAY, default=1): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=28)
        ),
        vol.Optional(CONF_INITIAL_USAGE, default=0.0): vol.Coerce(float),
        vol.Optional(CONF_LINK_ENERGY_PANEL, default=True): bool,
        vol.Optional(CONF_ENERGY_GRID_SOURCES, default=[]): [str],
    }
)
# The schema sees the whole configuration.yaml, so other domains must pass through
CONFIG_SCHEMA = vol.Schema({vol.Optional(DOMAIN): vol.All(_as_list, [YAML_SCHEMA])}, extra=vol.ALLOW_EXTRA)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the services and import the tariffs defined in YAML."""
    _async_setup_services(hass)
    for tariff_config in config.get(DOMAIN, []):
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "import"}, data=dict(tariff_config)
            ),
            eager_start=True,
        )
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
