"""Constants of the Tiered tariff integration."""
from __future__ import annotations

import logging

DOMAIN = "tiered_tariff"
LOGGER = logging.getLogger(__package__)

# Entry data and options
CONF_NAME = "name"
CONF_SOURCE_ENTITY = "source_entity_id"
CONF_SOURCE_UNIQUE_ID = "source_unique_id"
CONF_ENERGY_UNIT = "energy_unit"
CONF_PERIOD_START_DAY = "period_start_day"
CONF_TIERS = "tiers"  # base price ranges by volume
CONF_ZONES = "zones"  # optional price ranges by time of day
CONF_USAGE_SCOPE = "usage_scope"
CONF_INITIAL_USAGE = "initial_usage"
CONF_LINK_ENERGY_PANEL = "link_energy_panel"
CONF_ENERGY_GRID_SOURCES = "energy_grid_sources"
CONF_SCHEDULE = "schedule"  # tariff versions: the ranges and zones with the day they came into force
CONF_VERSION_FROM = "new_from"  # options flow: the day the new prices come into force (empty = the version in force)
VERSION_FROM = "from"  # the day of a version inside the schedule (None for the first one)

# Tier fields
TIER_LIMIT = "limit"
TIER_PRICE = "price"

# Zone fields
ZONE_NAME = "name"
ZONE_START = "start"
ZONE_END = "end"
ZONE_DAYS = "days"
ZONE_PRICES = "prices"

# Which counter drives the volume ranges: the total of the source or each zone's own usage
USAGE_SCOPE_TOTAL = "total"
USAGE_SCOPE_ZONE = "zone"

MAX_TIERS = 6
MAX_ZONES = 4
DEFAULT_ENERGY_UNIT = "kWh"
DEFAULT_ZONE_NAME = "Зона {}"

# Entity unique-id suffixes
ENTITY_PERIOD_ENERGY = "period_energy"
ENTITY_PERIOD_COST = "period_cost"
ENTITY_RATE = "rate"
ENTITY_AVERAGE_RATE = "average_rate"
ENTITY_NEXT_TIER = "next_tier"
ENTITY_FORECAST_ENERGY = "forecast_energy"
ENTITY_FORECAST_COST = "forecast_cost"
ENTITY_CURRENT_ZONE = "current_zone"
ENTITY_NEXT_ZONE_CHANGE = "next_zone_change"
ENTITY_ZONE_ENERGY = "zone_energy_{}"
ENTITY_ZONE_COST = "zone_cost_{}"
