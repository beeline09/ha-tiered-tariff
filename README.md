# Tiered tariff for Home Assistant

[Русская версия](README.ru.md)

Price any energy meter by **volume ranges** (progressive or tiered tariffs), by **time zones** (day and night, peak hours, weekdays and weekends), or by both — and feed the current price to the Energy dashboard, so the cost shown there becomes exact.

- Integration domain: `tiered_tariff`, listed as "Tiered tariff".
- Home Assistant 2026.11 and newer (tested on 2026.11.3 and 2026.12.0). Configured in the UI only; there is nothing to add to `configuration.yaml`.

<p align="center"><img src="brand/icon.png" width="128" alt="Tiered tariff"></p>

## What it does

1. You pick an energy sensor (a meter) and describe the tariff in a form. The meter is remembered by its internal id, so renaming its entity breaks nothing: the tariff follows the new name and updates the Energy dashboard.
2. Up to 6 volume ranges ("up to this many units the price is…"; the last range has no upper bound) and up to 4 time zones, each with its own price for every volume range and, optionally, its own weekdays.
3. The billing period is a calendar month or a month starting on another day (1st to 28th).
4. The integration creates sensors for the consumption and cost of the period, the current and average price, and forecasts for the end of the period.
5. The current price is selected as the price of the meter in the Energy dashboard, so the dashboard prices every portion of energy by ranges and zones instead of one fixed price.
6. The state survives a Home Assistant restart. On first start the consumption since the beginning of the period is taken from the statistics of the meter (and can be corrected in the form).
7. New prices can be given a date: consumption before that day keeps the old prices, from midnight on the new version of the tariff applies.

## Installation

Through the Marketplace (built into Home Assistant since 2026.11):

1. Open **Settings → Marketplace** and accept the notice about community projects (first time only).
2. Open the menu (⋮, top right) → **Add from link**, enter `https://github.com/beeline09/ha-tiered-tariff`, category *Integration*.
3. Open "Tiered tariff" and select **Install** (the Marketplace asks for a GitHub sign-in the first time; it only reads public information).
4. Restart Home Assistant.

Manually: copy `custom_components/tiered_tariff` into `config/custom_components/` and restart Home Assistant.

## Setup

**Settings → Devices & services → Add integration**, search for "Tiered tariff", then:

- pick the energy sensor and a name (for example "Electricity");
- volume ranges: the upper bound and the price of each one, leave the bound of the last one empty; choose the day the billing period starts;
- enable time zones if the price depends on time and fill them in. A zone is active from its start time (inclusive) to its end time (exclusive); time not covered by any zone is priced with the base prices;
- check the consumption since the start of the current period (taken from the statistics) and keep "Use the price in the Energy dashboard" on.

A progressive tariff "up to 1100 kWh — 8.31; up to 1700 — 11.7; above — 17.84" is three ranges: `1100 / 8.31`, `1700 / 11.7`, `— / 17.84`.

The settings of a tariff are changed through **Configure** on the integration page. When the integration is removed, it releases the price in the Energy dashboard.

## New prices from a date

Operators change tariffs on a specific day, so **Configure** has the field **"New prices from"**:

- leave it empty to change the prices in force; the consumption counted since they came into force is priced again with the new ones;
- with a date, the ranges and zones of the next steps become a new version of the tariff. It comes into force at midnight of that day: consumption before it keeps the old prices, from then on the new ones apply. The date may lie in the future — the price in the Energy dashboard then changes by itself at midnight. The consumption counted since the start of the month is not reset;
- a date in the past works as well: when the tariff really changed earlier but was entered into Home Assistant later, the consumption since that day is taken from the statistics of the meter and priced again.

The date must not be earlier than the day the prices in force came into force. To correct the version in force itself, enter its own date; a version that has not come into force yet can have its prices changed or be removed — enter its date again. The "Current price" sensor has the attributes `tariff_from` (the day the prices apply from) and `next_tariff_from` (the day the next version comes into force).

## Sensors

| Sensor | Meaning |
|---|---|
| Consumption this period | Consumption since the start of the billing period |
| Cost this period | What that consumption costs by ranges and zones |
| Current price | Price of the next unit: the range and zone in effect now. The Energy dashboard uses it |
| Average price this period | Cost of the period divided by its consumption |
| Left in current range | Units left before the next range (0 in the last one) |
| Forecast consumption this period | Consumption by the end of the period at the current pace |
| Forecast cost this period | Cost by the end of the period |
| Current zone | With zones only: the zone in effect ("Base price" when none) |
| Next zone change | With zones only |
| Consumption: ⟨zone⟩, Cost: ⟨zone⟩ | With zones only: per zone |

Service `tiered_tariff.set_period_usage` sets the consumption since the start of the period (after a meter replacement or from a bill). Target the entities of the tariff, field `usage`; the cost is recalculated.

## How it is calculated

- Every meter reading adds a portion of energy. A portion is split by time between the readings when the zone or the version of the tariff changes in between. A portion that crosses a volume boundary is split between the ranges exactly.
- When a reading goes down (the meter was replaced or wrapped), the new value counts as the consumption since the reset.
- When Home Assistant was not running at a period boundary, the energy of the pause is split between the periods in proportion to time.
- Volume ranges are counted either over the whole meter (one counter decides the range for all zones) or separately in every zone — chosen in the form.

## Notes

- This is a custom integration: Home Assistant writes its standard warning "has not been tested by Home Assistant" to the log.
- The cost of earlier months in the Energy dashboard keeps the price that was set before; the tariff applies from the moment it is linked.
- After major Home Assistant updates run the end-to-end test described below: the internals of the core change from version to version.

## Development and tests

The calculation core (`calculator.py`, `engine.py`) does not depend on Home Assistant and is covered by unit tests:

    python3 -B -m unittest discover -s tests

The end-to-end test drives the real config flow, sensors, service and Energy dashboard on a throwaway Home Assistant instance in a container. The meters there are `input_number` helpers whose readings the test sets itself, so nothing has to be waited for. Files: `tests/e2e/e2e.py` (the test, two phases), `tests/e2e/run_e2e.sh`, `tests/e2e/configuration.yaml` (configuration of the test instance). It passes on Home Assistant 2026.12.0 and 2026.11.3 — 71 checks, tariff versions with dates included.

In Docker — on the Home Assistant host (the test lives in `/tmp` on tmpfs and does not touch the production instance) or on any other machine:

```sh
mkdir -p /tmp/ha-test/config
docker run -d --name ha-tariff-test -v /tmp/ha-test/config:/config -p 127.0.0.1:8124:8123 \
  --entrypoint python3 ghcr.io/home-assistant/odroid-n2-homeassistant:2026.11.3 -m homeassistant -c /config
# configuration.yaml and custom_components/ go to /tmp/ha-test/config/, e2e.py and run_e2e.sh to /tmp/ha-test/
sh /tmp/ha-test/run_e2e.sh      # import check, phase 1, container restart, phase 2
# clean up
docker rm -f ha-tariff-test; rm -rf /tmp/ha-test
```

To start over from scratch, stop the container and delete in `/tmp/ha-test/config` the `.storage` directory, the `home-assistant_v2.db*` files, the `home-assistant.log*` files and `e2e_state.json`, `e2e_token.json`.
