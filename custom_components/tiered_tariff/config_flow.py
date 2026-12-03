"""Config and options flows of the Tiered tariff integration.

Steps: ``user`` (meter and name) -> ``tiers`` (volume ranges and base prices)
-> ``zones`` (whether prices depend on time) -> ``zone_detail`` (time zones)
-> ``finish``. The options flow starts at ``init`` and reuses ``tiers`` onwards;
with a date on ``init`` the ranges of the next steps are a new tariff version
that comes into force that day.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from homeassistant import config_entries
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.config_entries import ConfigEntry, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import entity_registry as er, selector
from homeassistant.util import dt as dt_util

from .calculator import CURRENCY_SYMBOLS, TierError, period_bounds
from .const import (
    CONF_ENERGY_UNIT,
    CONF_INITIAL_USAGE,
    CONF_LINK_ENERGY_PANEL,
    CONF_NAME,
    CONF_PERIOD_START_DAY,
    CONF_SCHEDULE,
    CONF_SOURCE_ENTITY,
    CONF_SOURCE_UNIQUE_ID,
    CONF_TIERS,
    CONF_USAGE_SCOPE,
    CONF_VERSION_FROM,
    CONF_ZONES,
    DEFAULT_ENERGY_UNIT,
    DOMAIN,
    LOGGER,
    MAX_TIERS,
    USAGE_SCOPE_TOTAL,
    VERSION_FROM,
)
from .engine import TariffEngine, TariffVersion, ZoneError, parse_date, validate_schedule
from .forms import (
    not_a_number,
    number,
    numeric_text,
    parse_tiers_form,
    parse_zones_form,
    text_number,
    tiers_fields,
    tiers_suggested,
    zones_fields,
    zones_suggested,
)
from .statistics import async_statistics_since, usage_with_tail

try:  # Home Assistant 2026 and newer
    import probatio as vol
except ImportError:  # older Home Assistant
    import voluptuous as vol  # type: ignore[no-redef]

OPTION_KEYS = (
    CONF_SOURCE_ENTITY,
    CONF_PERIOD_START_DAY,
    CONF_TIERS,
    CONF_ZONES,
    CONF_USAGE_SCOPE,
    CONF_LINK_ENERGY_PANEL,
    CONF_SCHEDULE,
)


def _currency_symbol(hass: HomeAssistant) -> str:
    return CURRENCY_SYMBOLS.get(hass.config.currency, hass.config.currency)


def _tier_count(data: dict[str, Any]) -> int:
    return len(data.get(CONF_TIERS) or []) or 1


def _version_dict(start: date | None, tiers: list[dict], zones: list[dict]) -> dict[str, Any]:
    """Return one tariff version in the storage format."""
    return {VERSION_FROM: None if start is None else start.isoformat(), CONF_TIERS: tiers, CONF_ZONES: zones}


def _in_force_data(version: TariffVersion) -> dict[str, Any]:
    """Return a tariff version as plain data (the keys of versions before 1.1.0 are kept in step)."""
    return {
        CONF_TIERS: [{"limit": tier.limit, "price": tier.price} for tier in version.tiers],
        CONF_ZONES: [zone.as_dict() for zone in version.zones],
    }


class TariffFlowBase:
    """Steps shared by the config flow and the options flow."""

    _data: dict[str, Any]
    _in_force_note: str | None = None  # shown on the tiers step: since when these prices are in force

    def _price_unit(self) -> str:
        unit = self._data.get(CONF_ENERGY_UNIT) or DEFAULT_ENERGY_UNIT  # type: ignore[attr-defined]
        return f"{_currency_symbol(self.hass)}/{unit}"  # type: ignore[attr-defined]

    def _show_form(
        self,
        *,
        step_id: str,
        data_schema: Any,
        suggested_values: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
        description_placeholders: dict[str, str] | None = None,
    ) -> FlowResult:
        """Show a form with suggested values.

        Home Assistant 2026.11 and newer carry the suggested values inside the
        schema (``add_suggested_values_to_schema``) instead of a separate argument.
        """
        if suggested_values is not None and hasattr(self, "add_suggested_values_to_schema"):
            return self.async_show_form(  # type: ignore[attr-defined]
                step_id=step_id,
                data_schema=self.add_suggested_values_to_schema(data_schema, suggested_values),
                errors=errors,
                description_placeholders=description_placeholders,
            )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id=step_id,
            data_schema=data_schema,
            suggested_values=suggested_values,
            errors=errors,
            description_placeholders=description_placeholders,
        )

    async def async_step_tiers(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Price ranges by volume and the day the billing period starts."""
        errors: dict[str, str] = {}
        if user_input is not None:
            tiers, error = parse_tiers_form(user_input, MAX_TIERS)
            day = number(user_input.get(CONF_PERIOD_START_DAY))
            if error:
                errors["base"] = error
            elif day is None or not 1 <= day <= 28:
                errors["base"] = "day_invalid"
            else:
                self._data[CONF_TIERS] = tiers
                self._data[CONF_PERIOD_START_DAY] = int(day)
                return await self.async_step_zones()
        unit = self._data.get(CONF_ENERGY_UNIT) or DEFAULT_ENERGY_UNIT
        schema = vol.Schema(
            {
                vol.Optional(CONF_PERIOD_START_DAY): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=28, step=1, mode=selector.NumberSelectorMode.BOX)
                ),
                **tiers_fields(unit, self._price_unit()),
            }
        )
        return self._show_form(
            step_id="tiers",
            data_schema=schema,
            suggested_values={
                CONF_PERIOD_START_DAY: self._data.get(CONF_PERIOD_START_DAY, 1),
                **tiers_suggested(self._data.get(CONF_TIERS)),
            },
            errors=errors,
            description_placeholders={"in_force_since": self._in_force_note or ""},
        )

    async def async_step_zones(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Ask whether the price depends on the time of day."""
        if user_input is not None:
            if not user_input.get("use_zones"):
                self._data[CONF_ZONES] = []
                return await self.async_step_finish()
            return await self.async_step_zone_detail()
        return self._show_form(
            step_id="zones",
            data_schema=vol.Schema({vol.Optional("use_zones"): selector.BooleanSelector()}),
            suggested_values={"use_zones": bool(self._data.get(CONF_ZONES))},
        )

    async def async_step_zone_detail(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Time zones with their own price for every volume range."""
        errors: dict[str, str] = {}
        tier_count = _tier_count(self._data)
        if user_input is not None:
            zones, error = parse_zones_form(user_input, tier_count)
            if error:
                errors["base"] = error
            else:
                self._data[CONF_ZONES] = zones
                self._data[CONF_USAGE_SCOPE] = user_input.get(CONF_USAGE_SCOPE) or USAGE_SCOPE_TOTAL
                return await self.async_step_finish()
        return self._show_form(
            step_id="zone_detail",
            data_schema=vol.Schema(zones_fields(tier_count, self._price_unit())),
            suggested_values=zones_suggested(
                self._data.get(CONF_ZONES), self._data.get(CONF_USAGE_SCOPE), tier_count
            ),
            errors=errors,
        )

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Create or apply the settings (implemented by the concrete flow)."""
        raise NotImplementedError


class TieredTariffConfigFlow(config_entries.ConfigFlow, TariffFlowBase, domain=DOMAIN):
    """Handle adding a tariff."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    @staticmethod
    def _source_name(hass: HomeAssistant, entity_id: str) -> str:
        state = hass.states.get(entity_id)
        if state is not None and state.name:
            return state.name
        registry_entry = er.async_get(hass).async_get(entity_id)
        if registry_entry is not None and registry_entry.original_name:
            return registry_entry.original_name
        return entity_id

    def _remember_source(self, entity_id: str) -> str:
        """Store the meter identity; returns the registry unique id (or the entity id)."""
        registry_entry = er.async_get(self.hass).async_get(entity_id)
        state = self.hass.states.get(entity_id)
        self._data[CONF_SOURCE_ENTITY] = entity_id
        self._data[CONF_SOURCE_UNIQUE_ID] = registry_entry.unique_id if registry_entry else None
        unit = None
        if state is not None:
            unit = state.attributes.get("unit_of_measurement")
        self._data[CONF_ENERGY_UNIT] = unit if isinstance(unit, str) and unit else DEFAULT_ENERGY_UNIT
        return registry_entry.unique_id if registry_entry and registry_entry.unique_id else entity_id

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Pick the meter and name the tariff."""
        errors: dict[str, str] = {}
        if user_input is not None:
            entity_id = user_input[CONF_SOURCE_ENTITY]
            if self.hass.states.get(entity_id) is None:
                errors[CONF_SOURCE_ENTITY] = "source_not_found"
            else:
                await self.async_set_unique_id(f"{DOMAIN}_{self._remember_source(entity_id)}")
                self._abort_if_unique_id_configured()
                self._data[CONF_NAME] = (user_input.get(CONF_NAME) or "").strip()
                if not self._data[CONF_NAME]:
                    self._data[CONF_NAME] = self._source_name(self.hass, entity_id)
                return await self.async_step_tiers()
        schema = vol.Schema(
            {
                vol.Required(CONF_SOURCE_ENTITY): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=SENSOR_DOMAIN, device_class="energy")
                ),
                vol.Optional(CONF_NAME): selector.TextSelector(),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Start values: consumption since the period start and the Energy dashboard link."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if not_a_number(user_input, [CONF_INITIAL_USAGE]):
                errors["base"] = "not_a_number"
            else:
                # An empty field means "take it from the statistics" (the coordinator does that)
                self._data[CONF_INITIAL_USAGE] = number(user_input.get(CONF_INITIAL_USAGE))
                self._data[CONF_LINK_ENERGY_PANEL] = bool(user_input.get(CONF_LINK_ENERGY_PANEL, True))
                # The first tariff version covers the time before any dated one
                self._data[CONF_SCHEDULE] = [
                    _version_dict(None, self._data[CONF_TIERS], self._data.get(CONF_ZONES) or [])
                ]
                return self.async_create_entry(title=self._data[CONF_NAME], data=dict(self._data))

        suggested_usage = 0.0
        entity_id = self._data[CONF_SOURCE_ENTITY]
        period_start, _period_end = period_bounds(dt_util.now(), self._data[CONF_PERIOD_START_DAY])
        state = self.hass.states.get(entity_id)
        current = number(state.state) if state is not None else None
        snapshot = await async_statistics_since(self.hass, entity_id, dt_util.as_utc(period_start))
        if snapshot is not None:
            suggested_usage = round(usage_with_tail(snapshot, current), 3)
            LOGGER.debug("Initial usage of %s from statistics: %s", entity_id, suggested_usage)
        schema = vol.Schema(
            {
                vol.Optional(CONF_INITIAL_USAGE): numeric_text(
                    self._data.get(CONF_ENERGY_UNIT) or DEFAULT_ENERGY_UNIT
                ),
                vol.Optional(CONF_LINK_ENERGY_PANEL): selector.BooleanSelector(),
            }
        )
        return self._show_form(
            step_id="finish",
            data_schema=schema,
            suggested_values={CONF_INITIAL_USAGE: text_number(suggested_usage), CONF_LINK_ENERGY_PANEL: True},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow of an existing tariff."""
        return TieredTariffOptionsFlow()


class TieredTariffOptionsFlow(config_entries.OptionsFlowWithReload, TariffFlowBase):
    """Change an existing tariff; the entry is reloaded automatically.

    Without a date the prices in force are changed and the usage counted since
    they came into force follows them. With a date the ranges of the next steps
    are a new tariff version that comes into force at midnight of that day; what
    was counted before keeps its prices.
    """

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._new_from: date | None = None  # the day new prices come into force (None = the version in force)

    def _engine(self) -> TariffEngine | None:
        """Return the engine of the tariff as it is stored now."""
        entry = self.config_entry
        try:
            return TariffEngine.from_settings({**entry.data, **entry.options})
        except (TierError, ZoneError, KeyError, TypeError):
            return None

    def _scheduled_version(self, key: str, now: datetime) -> TariffVersion | None:
        """Return the version with this date that has not come into force yet."""
        engine = self._engine()
        if engine is None or not key:
            return None
        version = engine.version_by_key(key)
        if version is None:
            return None
        moment = engine.start_moment(version, now.tzinfo)
        return version if moment is not None and moment > now else None

    async def async_step_existing(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """A version that has not come into force yet has this date: change it or remove it.

        The items of the menu are the names of the steps they lead to.
        """
        return self.async_show_menu(step_id="existing", menu_options=["change", "remove"])

    async def async_step_change(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Change the scheduled version: its ranges and zones are the starting point."""
        scheduled = self._scheduled_version(
            self._new_from.isoformat() if self._new_from is not None else "", dt_util.now()
        )
        if scheduled is not None:
            self._data.update(_in_force_data(scheduled))
        return await self.async_step_tiers()

    async def async_step_remove(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Take the scheduled version out of the tariff; the entry reloads itself."""
        return await self._async_remove_version()

    async def _async_remove_version(self) -> FlowResult:
        """Take the version of the chosen date out of the tariff; the entry reloads itself."""
        entry = self.config_entry
        engine = self._engine()
        removed = self._new_from.isoformat() if self._new_from is not None else ""
        versions = [version for version in engine.versions if version.key != removed] if engine else []
        try:
            validate_schedule([version.as_dict() for version in versions])
        except TierError as exc:
            return self.async_abort(reason=str(exc))
        self._data = {**entry.data, **entry.options}
        self._data[CONF_SCHEDULE] = [version.as_dict() for version in versions]
        return self.async_create_entry(
            title="", data={key: self._data.get(key) for key in OPTION_KEYS if key in self._data}
        )

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Meter, name, the Energy dashboard link and the day of new prices."""
        entry = self.config_entry
        errors: dict[str, str] = {}
        engine = self._engine()
        in_force = engine.version_at(dt_util.now()) if engine is not None else None
        since = "—" if in_force is None or in_force.start is None else in_force.start.isoformat()
        if user_input is not None:
            entity_id = user_input[CONF_SOURCE_ENTITY]
            new_from: date | None = None
            try:
                new_from = parse_date(user_input.get(CONF_VERSION_FROM))
            except TierError:
                errors["base"] = "version_date_invalid"
            if self.hass.states.get(entity_id) is None:
                errors[CONF_SOURCE_ENTITY] = "source_not_found"
            if "base" not in errors and new_from is not None and in_force is not None:
                if in_force.start is not None and new_from < in_force.start:
                    errors["base"] = "version_in_the_past"
                elif in_force.start == new_from:
                    new_from = None  # the version in force itself is what is being changed
            if not errors:
                self._async_abort_entries_match({CONF_SOURCE_ENTITY: entity_id})
                registry_entry = er.async_get(self.hass).async_get(entity_id)
                state = self.hass.states.get(entity_id)
                unit = state.attributes.get("unit_of_measurement") if state is not None else None
                self._data = {**entry.data, **entry.options}
                self._data[CONF_SOURCE_UNIQUE_ID] = registry_entry.unique_id if registry_entry else None
                self._data[CONF_ENERGY_UNIT] = unit if isinstance(unit, str) and unit else DEFAULT_ENERGY_UNIT
                self._data[CONF_SOURCE_ENTITY] = entity_id
                self._data[CONF_NAME] = (user_input.get(CONF_NAME) or "").strip() or entry.title
                self._data[CONF_LINK_ENERGY_PANEL] = bool(user_input.get(CONF_LINK_ENERGY_PANEL, True))
                if in_force is not None:  # the ranges of the version in force are the starting point
                    self._data.update(_in_force_data(in_force))
                self._new_from = new_from
                self._in_force_note = new_from.isoformat() if new_from is not None else since
                if new_from is not None and self._scheduled_version(new_from.isoformat(), dt_util.now()) is not None:
                    return await self.async_step_existing()
                return await self.async_step_tiers()
        self._data = {**entry.data, **entry.options}
        schema = vol.Schema(
            {
                vol.Required(CONF_SOURCE_ENTITY): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=SENSOR_DOMAIN, device_class="energy")
                ),
                vol.Optional(CONF_NAME): selector.TextSelector(),
                vol.Optional(CONF_LINK_ENERGY_PANEL): selector.BooleanSelector(),
                vol.Optional(CONF_VERSION_FROM): selector.DateSelector(),
            }
        )
        return self._show_form(
            step_id="init",
            data_schema=schema,
            suggested_values={
                CONF_SOURCE_ENTITY: self._data.get(CONF_SOURCE_ENTITY),
                CONF_NAME: entry.title,
                CONF_LINK_ENERGY_PANEL: self._data.get(CONF_LINK_ENERGY_PANEL, True),
            },
            errors=errors,
            description_placeholders={"version_since": since},
        )

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Store the meter identity in the entry data and the tariff versions in the options."""
        entry = self.config_entry
        now = dt_util.now()
        engine = self._engine()
        in_force = engine.version_at(now) if engine is not None else None
        target = self._new_from if self._new_from is not None else (in_force.start if in_force is not None else None)
        schedule = [version.as_dict() for version in engine.versions] if engine is not None else []
        schedule = [item for item in schedule if (item.get(VERSION_FROM) or "") != ("" if target is None else target.isoformat())]
        schedule.append(_version_dict(target, self._data[CONF_TIERS], self._data.get(CONF_ZONES) or []))
        try:
            versions = validate_schedule(schedule)
            after = TariffEngine(versions, self._data.get(CONF_USAGE_SCOPE) or USAGE_SCOPE_TOTAL, self._data.get(CONF_PERIOD_START_DAY, 1))
        except (TierError, ZoneError) as exc:
            return self.async_abort(reason=str(exc))
        # The keys of the versions before 1.1.0 are kept in step with the version in force
        self._data.update(_in_force_data(after.version_at(now)))
        self._data[CONF_SCHEDULE] = [version.as_dict() for version in versions]
        self.hass.config_entries.async_update_entry(
            entry,
            title=self._data[CONF_NAME],
            data={
                **entry.data,
                CONF_SOURCE_ENTITY: self._data[CONF_SOURCE_ENTITY],
                CONF_SOURCE_UNIQUE_ID: self._data.get(CONF_SOURCE_UNIQUE_ID),
                CONF_ENERGY_UNIT: self._data.get(CONF_ENERGY_UNIT) or DEFAULT_ENERGY_UNIT,
            },
        )
        return self.async_create_entry(
            title="", data={key: self._data.get(key) for key in OPTION_KEYS if key in self._data}
        )
