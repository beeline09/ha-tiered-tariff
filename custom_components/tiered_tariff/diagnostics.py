"""Diagnostics of a tariff entry: settings and the current bookkeeping."""
from __future__ import annotations

from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import TieredTariffCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry
) -> dict:
    """Return the settings and the state of the tariff."""
    coordinator: TieredTariffCoordinator = hass.data[DOMAIN][entry.entry_id]
    return {"entry_id": entry.entry_id, "title": entry.title, **coordinator.diagnostics()}
