"""End-to-end test of the Tiered tariff integration.

Runs inside the throwaway Home Assistant container (python3 with aiohttp):

    docker exec -i ha-tariff-test python3 - phase1 < tests/e2e/e2e.py
    docker exec -i ha-tariff-test python3 - phase2 < tests/e2e/e2e.py   # after a restart

The meters are input_number helpers, so the test sets readings directly and
never waits for time to pass. It drives the real config flow, options flow,
services and the Energy panel through the REST and WebSocket APIs on localhost.
"""
import asyncio
import datetime
import json
import sqlite3
import sys
import time
import zoneinfo

import aiohttp

BASE = "http://127.0.0.1:8123"
CLIENT_ID = BASE + "/"
USER, PASSWORD = "test", "TestPass12345"
TOKEN_FILE = "/config/e2e_token.json"
T1 = [(1100, 8.31), (1700, 11.7), (None, 17.84)]
T2 = [(1100, 9.0), (1150, 11.7), (None, 17.84)]  # the ranges after the options flow


def tier_cost(usage, tiers=T1):
    total, low = 0.0, 0.0
    for limit, price in tiers:
        if usage <= low:
            break
        high = float("inf") if limit is None else limit
        total += (min(usage, high) - low) * price
        low = high
    return total


class Fail(Exception):
    pass


def check(cond, label):
    print(("  OK   " if cond else "  FAIL ") + label, flush=True)
    if not cond:
        raise Fail(label)


class Api:
    def __init__(self, session):
        self.session = session
        self.ws = None
        self.mid = 0
        self.pending = []
        self.kinds = {}  # flow id -> "flow" or "options"

    async def connect(self):
        """Get a token: create the owner on the first start, refresh it later."""
        async with self.session.get(BASE + "/api/onboarding") as resp:
            steps = {step["step"]: step["done"] for step in await resp.json()}
        if not steps.get("user"):
            async with self.session.post(
                BASE + "/api/onboarding/users",
                json={"client_id": CLIENT_ID, "language": "ru", "name": "Test",
                      "username": USER, "password": PASSWORD},
            ) as resp:
                code = (await resp.json())["auth_code"]
            form = {"grant_type": "authorization_code", "code": code, "client_id": CLIENT_ID}
        else:
            saved = json.load(open(TOKEN_FILE))
            form = {"grant_type": "refresh_token", "refresh_token": saved["refresh_token"], "client_id": CLIENT_ID}
        async with self.session.post(BASE + "/auth/token", data=form) as resp:
            body = await resp.json()
        if "access_token" not in body:
            raise Fail(f"auth failed: {body}")
        if form["grant_type"] == "authorization_code":
            json.dump({"refresh_token": body["refresh_token"]}, open(TOKEN_FILE, "w"))
        self.ws = await self.session.ws_connect(BASE + "/api/websocket")
        first = await self.ws.receive_json()
        assert first["type"] == "auth_required", first
        self.token = body["access_token"]
        await self.ws.send_json({"type": "auth", "access_token": self.token})
        answer = await self.ws.receive_json()
        assert answer["type"] == "auth_ok", answer

    async def call(self, **payload):
        self.mid += 1
        await self.ws.send_json({"id": self.mid, **payload})
        while True:
            msg = await self.ws.receive_json()
            if msg.get("id") == self.mid:
                if msg.get("success") is False:
                    raise Fail(f"{payload.get('type')} -> {msg.get('error')}")
                return msg

    async def state(self, entity_id):
        result = await self.call(type="get_states")
        for st in result["result"]:
            if st["entity_id"] == entity_id:
                return st
        return None

    async def value(self, entity_id):
        st = await self.state(entity_id)
        if st is None or st["state"] in ("unknown", "unavailable"):
            return None
        return float(st["state"])

    async def set_meter(self, helper, value):
        await self.call(type="call_service", domain="input_number", service="set_value",
                        service_data={"value": value}, target={"entity_id": [f"input_number.{helper}"]})

    async def energy(self):
        """Energy dashboard preferences."""
        return (await self.call(type="energy/get_prefs"))["result"]

    async def registry(self, entry_id):
        result = await self.call(type="config/entity_registry/list")
        return {e["unique_id"].split("_", 1)[1]: e["entity_id"]
                for e in result["result"] if e.get("config_entry_id") == entry_id}

    async def rest(self, method, path, **kwargs):
        """Call the REST API with the token of this session."""
        async with self.session.request(method, BASE + path, headers={"Authorization": f"Bearer {self.token}"},
                                        **kwargs) as resp:
            text = await resp.text()
        try:
            body = json.loads(text)
        except ValueError:
            body = text
        if resp.status >= 400:
            raise Fail(f"{method} {path} -> {resp.status} {str(body)[:600]}")
        return body

    async def drop_flows(self):
        """Forget the flows that earlier checks left unfinished (Home Assistant does not list user flows)."""
        for flow_id in self.pending:
            # an options flow lives under its own path
            base = "/api/config/config_entries/" + ("options/" if self.kinds.get(flow_id) == "options" else "")
            await self.rest("DELETE", f"{base}flow/{flow_id}")
        print(f"dropped {len(self.pending)} unfinished flow(s)", flush=True)
        self.pending = []
        self.kinds = {}

    async def registry_entry(self, entity_id):
        result = await self.call(type="config/entity_registry/list")
        return next((e for e in result["result"] if e["entity_id"] == entity_id), None)

    async def flow(self, kind, handler, steps):
        """Run a config or options flow (REST) through the given list of user inputs."""
        path = "/api/config/config_entries/flow" if kind == "flow" else "/api/config/config_entries/options/flow"
        result = await self.rest("POST", path, json={"handler": handler})
        flow_id = result["flow_id"]
        self.pending.append(flow_id)
        self.kinds[flow_id] = kind
        seen = [result.get("step_id") or result["type"]]
        for index, user_input in enumerate(steps, 1):
            try:
                result = await self.rest("POST", f"{path}/{flow_id}", json=user_input)
            except Fail as exc:
                pending = (await self.call(type="config_entries/flow/progress"))["result"]
                raise Fail(f"{exc} | step {index} after {seen}; in progress: "
                           f"{[(f.get('handler'), f.get('step_id')) for f in pending]}") from None
            if result["type"] in ("create_entry", "abort") and flow_id in self.pending:
                self.pending.remove(flow_id)
                self.kinds.pop(flow_id, None)
            if result["type"] == "form" and result.get("errors"):
                raise Fail(f"form errors at {result.get('step_id')}: {result['errors']}")
            if result["type"] == "abort" and index < len(steps):
                raise Fail(f"flow aborted at step {index} after {seen}: {result.get('reason')}")
            seen.append(result.get("step_id") or result["type"])
        return result, seen

    async def wait_value(self, entity_id, timeout=40):
        """Wait until the entity has a numeric state; return it."""
        for _ in range(timeout // 2 + 1):
            value = await self.value(entity_id)
            if value is not None:
                return value
            await asyncio.sleep(2)
        raise Fail("timeout waiting for " + entity_id)

    async def wait_registry(self, entry_id, timeout=40):
        for _ in range(timeout // 2 + 1):
            reg = await self.registry(entry_id)
            if reg:
                return reg
            await asyncio.sleep(2)
        raise Fail("timeout waiting for entities of " + entry_id)

    async def wait_until(self, probe, timeout=30, label=None):
        """Poll the coroutine `probe` until it returns a truthy value."""
        for _ in range(timeout // 2 + 1):
            value = await probe()
            if value:
                return value
            await asyncio.sleep(2)
        raise Fail("timeout: " + (label or getattr(probe, "__name__", "condition")))


def write_midnight_statistics(statistic_ids, midnight, reading, consumed):
    """Write the hourly statistics of the meter: ``consumed`` kWh in the slot that starts at ``midnight``.

    The recorder writes a row only when an hour is over, so the test writes it itself
    and no time has to pass. The reading at the end of the slot is the current one.
    """
    now = time.time()
    start = midnight.timestamp()
    marks = ",".join("?" * len(statistic_ids))
    db = sqlite3.connect("/config/home-assistant_v2.db", timeout=30)
    try:
        row = db.execute(f"SELECT id FROM statistics_meta WHERE statistic_id IN ({marks})", statistic_ids).fetchone()
        if row is None:
            columns = [item[1] for item in db.execute("PRAGMA table_info(statistics_meta)")]
            values = {"statistic_id": statistic_ids[0], "source": "recorder", "unit_of_measurement": "kWh",
                      "unit_class": "energy", "has_mean": None, "has_sum": 1, "name": None, "mean_type": 0}
            values = {key: value for key, value in values.items() if key in columns}
            row_id = db.execute(
                f"INSERT INTO statistics_meta ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                tuple(values.values()),
            ).lastrowid
        else:
            row_id = row[0]
        db.execute("DELETE FROM statistics WHERE metadata_id = ? AND start_ts >= ?", (row_id, start))
        for slot, value in ((start - 3600, reading - consumed), (start, reading)):
            db.execute(
                "INSERT OR REPLACE INTO statistics (created_ts, metadata_id, start_ts, state, sum) VALUES (?, ?, ?, ?, ?)",
                (now, row_id, slot, value, value),
            )
        db.commit()
    finally:
        db.close()


async def wait_api(session, timeout=240):
    for _ in range(timeout // 2):
        try:
            async with session.get(BASE + "/api/") as resp:
                if resp.status in (200, 401):
                    return
        except aiohttp.ClientError:
            pass
        await asyncio.sleep(2)
    raise Fail("api did not come up")


def form_fields(schema):
    """Return (key, selector, field) of every field of a form schema.

    Home Assistant 2026.12 sends a list of dicts {"name", "selector", "required", ...};
    older versions send [key, selector] pairs.
    """
    for entry in schema:
        if isinstance(entry, dict):
            yield entry.get("name"), entry.get("selector") or {}, entry
        else:
            yield entry[0], entry[1], entry[1]


def first_option(options):
    """Return the first option of a menu or a select: a dict {value: label} or a list."""
    first = next(iter(options))
    return first["value"] if isinstance(first, dict) else first


def form_input(schema, values):
    """Input for a form of another integration: the given values, else the default / the first option / False / "".

    Optional fields that are not in `values` are left out.
    """
    data = {}
    for key, selector, field in form_fields(schema):
        if key in values:
            data[key] = values[key]
        elif field.get("default") is not None:
            data[key] = field["default"]
        elif not field.get("required"):
            continue
        elif "boolean" in selector:
            data[key] = False
        elif "options" in selector.get("select", {}):
            data[key] = first_option(selector["select"]["options"])
        else:
            data[key] = ""
    return data


async def walk(api, handler, values, choose=None):
    """Go through a config flow of another integration, filling its forms from `values` by key.

    ``choose`` is the option to take at a menu step (the first one by default).
    """
    path = "/api/config/config_entries/flow"
    result = await api.rest("POST", path, json={"handler": handler})
    flow_id = result["flow_id"]
    api.pending.append(flow_id)
    seen = [result.get("step_id") or result["type"]]
    for _ in range(8):
        if result["type"] == "menu":
            user_input = {"next_step_id": choose or first_option(result["menu_options"])}
        elif result["type"] == "form":
            if result.get("errors"):
                raise Fail(f"{handler}: form errors at {result.get('step_id')} after {seen}: {result['errors']}"
                           f" | schema {json.dumps(result.get('data_schema'), default=str)[:1500]}")
            schema = result.get("data_schema") or []
            print(f"   {handler}: step {result.get('step_id')}, fields {[key for key, _, _ in form_fields(schema)]}", flush=True)
            user_input = form_input(schema, values)
        else:
            if flow_id in api.pending:
                api.pending.remove(flow_id)
            if result["type"] == "abort":
                raise Fail(f"{handler}: aborted after {seen}: {result.get('reason')}")
            return result, seen
        result = await api.rest("POST", f"{path}/{flow_id}", json=user_input)
        seen.append(result.get("step_id") or result["type"])
    raise Fail(f"{handler}: too many steps {seen}")


async def phase1():
    async with aiohttp.ClientSession() as session:
        await wait_api(session)
        api = Api(session)
        await api.connect()
        await api.drop_flows()
        await api.set_meter("test_meter", 1000.0)   # the first reading is the base line
        await api.wait_value("sensor.test_meter")
        print("connected; meters ready", flush=True)

        grid = {"type": "grid", "stat_energy_from": "sensor.test_meter", "stat_energy_to": None, "stat_cost": None,
                "stat_compensation": None, "entity_energy_price": None, "number_energy_price": 5.0,
                "entity_energy_price_export": None, "number_energy_price_export": None,
                "cost_adjustment_day": 0.0, "name": "Тест-счётчик"}
        await api.call(type="energy/save_prefs", energy_sources=[grid])
        info = await api.energy()
        check(info["energy_sources"][0]["number_energy_price"] == 5.0, "energy panel prepared (fixed price 5.0)")

        # --- rejected inputs (before any tariff exists: the meter gets its unique id at step one)
        print("== validation", flush=True)
        try:
            await api.flow("flow", "tiered_tariff", [
                {"source_entity_id": "sensor.test_meter", "name": "x"},
                {"period_start_day": 1, "price_1": "1", "limit_1": "100", "price_2": "2", "limit_2": "50", "price_3": "3"},
            ])
            check(False, "limits must increase")
        except Fail as exc:
            check("limits_not_increasing" in str(exc), f"limits must increase (form error: {exc})")
        await api.drop_flows()
        try:
            await api.flow("flow", "tiered_tariff", [
                {"source_entity_id": "sensor.test_meter", "name": "x"},
                {"period_start_day": 1, "price_1": "abc", "limit_1": "1100"},
            ])
            check(False, "a price must be a number")
        except Fail as exc:
            check("not_a_number" in str(exc), f"a text field rejects a non-number (form error: {exc})")
        await api.drop_flows()

        # --- config flow A: progressive tariff, three ranges (the second price typed with a comma)
        print("== config flow: progressive tariff", flush=True)
        result, seen = await api.flow("flow", "tiered_tariff", [
            {"source_entity_id": "sensor.test_meter", "name": "Электроэнергия"},
            {"period_start_day": 1, "price_1": "8.31", "limit_1": "1100", "price_2": "11,7", "limit_2": "1700", "price_3": "17.84"},
            {"use_zones": False},
            {"initial_usage": "1098", "link_energy_panel": True},
        ])
        check(seen == ["user", "tiers", "zones", "finish", "create_entry"], f"steps {seen}")
        entry_a = result["result"]["entry_id"]
        ents = await api.wait_registry(entry_a)
        print("entities:", sorted(ents))
        check(set(ents) == {"period_energy", "period_cost", "rate", "average_rate", "next_tier", "forecast_energy",
                            "forecast_cost"}, "tariff without zones creates exactly 7 entities")
        usage = await api.wait_value(ents["period_energy"])
        check(usage == 1098.0, f"usage starts from the given initial value ({usage})")
        st = await api.state(ents["period_energy"])
        check(st["attributes"]["source_entity_id"] == "sensor.test_meter", "source attribute")
        rate = await api.state(ents["rate"])
        check(rate["state"] == "8.31" and rate["attributes"]["tier"] == 1 and rate["attributes"]["zone"] is None,
              f"rate in range 1, no zone ({rate['state']})")
        reg_entry = await api.registry_entry(ents["rate"])
        unit = reg_entry.get("unit_of_measurement") if reg_entry else None
        check(unit in (None, "₽/kWh"), f"price unit ({unit})")
        cost = await api.value(ents["period_cost"])
        check(abs(cost - tier_cost(usage)) < 0.01, f"cost = sum of ranges ({cost:.2f})")
        info = await api.energy()
        src = info["energy_sources"][0]
        check(src["entity_energy_price"] == ents["rate"] and src["number_energy_price"] is None,
              "energy panel uses the rate sensor as price")

        # --- Home Assistant renames our price sensor itself (a device moved to an area gets a prefix)
        print("== rename of the price sensor", flush=True)
        old_rate = ents["rate"]
        ents["rate"] = "sensor.area_price_of_the_tariff"
        await api.call(type="config/entity_registry/update", entity_id=old_rate, new_entity_id=ents["rate"])

        async def price_follows():
            prefs = await api.energy()
            return {s.get("entity_energy_price") for s in prefs["energy_sources"]} == {ents["rate"]}

        await api.wait_until(price_follows, timeout=20, label="energy panel price follows the rename")
        check(True, "energy panel follows the renamed price sensor")

        async def usage_is(target):
            value = await api.value(ents["period_energy"])
            return abs((value or 0) - target) < 1e-6

        # --- the range boundaries, driven by the meter
        print("== range boundaries", flush=True)
        base = await api.value("sensor.test_meter")
        await api.set_meter("test_meter", base + 2.0)      # usage 1100 -> range 2
        await api.wait_until(lambda: usage_is(1100.0), label="usage 1100")
        rate = await api.state(ents["rate"])
        check(rate["state"] == "11.7" and rate["attributes"]["tier"] == 2, f"usage 1100 -> range 2 ({rate['state']})")
        check(rate["attributes"]["remaining_in_tier"] == 600.0, "remaining in range 2")
        await api.set_meter("test_meter", base + 602.5)    # usage 1700.5 -> range 3
        await api.wait_until(lambda: usage_is(1700.5), label="usage 1700.5")
        rate = await api.state(ents["rate"])
        check(rate["state"] == "17.84" and rate["attributes"]["tier"] == 3, f"usage 1700.5 -> range 3 ({rate['state']})")
        cost = await api.value(ents["period_cost"])
        check(abs(cost - tier_cost(1700.5)) < 0.01, f"cost exact across two boundaries ({cost:.2f})")
        check((await api.value(ents["next_tier"])) == 0.0, "nothing left in the last range")

        # --- config flow B: time zones only
        print("== config flow: time zones", flush=True)
        # the boundary lies an hour ahead in the Home Assistant time zone
        tz = zoneinfo.ZoneInfo((await api.call(type="get_config"))["result"]["time_zone"])
        boundary = (datetime.datetime.now(tz) + datetime.timedelta(hours=1)).replace(second=0, microsecond=0)
        today = datetime.datetime.now(tz).date()
        expected_zone = "A" if boundary.date() == today else "B"
        hhmm = boundary.strftime("%H:%M") + ":00"
        result, seen = await api.flow("flow", "tiered_tariff", [
            {"source_entity_id": "sensor.test_meter_two", "name": "День-ночь"},
            {"period_start_day": 1, "price_1": "5"},
            {"use_zones": True},
            {"zone_1_name": "A", "zone_1_start": "00:00:00", "zone_1_end": hhmm, "zone_1_price_1": "3",
             "zone_2_name": "B", "zone_2_start": hhmm, "zone_2_end": "00:00:00", "zone_2_price_1": "7",
             "usage_scope": "total"},
            # no initial_usage: the field left empty means "take it from the statistics"
            {"link_energy_panel": False},
        ])
        check(seen[1:] == ["tiers", "zones", "zone_detail", "finish", "create_entry"], f"steps {seen}")
        entry_b = result["result"]["entry_id"]
        ents_b = await api.wait_registry(entry_b)
        check(set(ents_b) == {"period_energy", "period_cost", "rate", "average_rate", "next_tier", "forecast_energy",
                              "forecast_cost", "current_zone", "next_zone_change", "zone_energy_0", "zone_energy_1",
                              "zone_cost_0", "zone_cost_1"},
              f"tariff with two zones creates 13 entities ({len(ents_b)})")
        zone = await api.state(ents_b["current_zone"])
        check(zone["state"] == expected_zone, f"current zone {expected_zone} ({zone['state']})")
        expected_price = "3.0" if expected_zone == "A" else "7.0"
        check((await api.state(ents_b["rate"]))["state"] == expected_price, f"price of zone {expected_zone}")
        nxt = await api.state(ents_b["next_zone_change"])
        check(datetime.datetime.fromisoformat(nxt["state"]) == boundary, f"next zone change {nxt['state']}")
        zone_index = 0 if expected_zone == "A" else 1

        async def zone_has_energy():
            return await api.value(ents_b[f"zone_energy_{zone_index}"])

        await api.set_meter("test_meter_two", 1.0)
        ua = await api.wait_until(zone_has_energy, label="zone usage")
        check(abs(ua - 1.0) < 1e-6, f"usage counted in zone {expected_zone} ({ua})")
        zb = await api.state(ents_b[f"zone_cost_{zone_index}"])
        check(abs(float(zb["state"]) - float(expected_price)) < 0.01,
              f"zone {expected_zone} cost at {expected_price} ({zb['state']})")

        # --- a second tariff for the same meter is rejected
        print("== duplicate", flush=True)
        result, _seen = await api.flow("flow", "tiered_tariff", [{"source_entity_id": "sensor.test_meter", "name": "x"}])
        check(result["type"] == "abort" and result["reason"] == "already_configured",
              "second tariff for the same meter rejected")

        # --- rename of the meter entity
        print("== rename of the meter", flush=True)
        before = await api.value(ents["period_energy"])
        await api.call(type="config/entity_registry/update", entity_id="sensor.test_meter",
                       new_entity_id="sensor.test_meter_renamed")

        async def follows():
            st = await api.state(ents["period_energy"])
            return st["attributes"].get("source_entity_id") == "sensor.test_meter_renamed"

        await api.wait_until(follows, label="coordinator follows the rename")
        check(True, "coordinator follows the new entity id")
        base = await api.value("sensor.test_meter_renamed")
        await api.set_meter("test_meter", base + 3.0)
        await api.wait_until(lambda: usage_is(before + 3.0), label="usage after rename")
        check(True, f"usage keeps growing after the rename ({before} -> {before + 3.0})")
        entries = (await api.call(type="config_entries/get"))["result"]
        entry = [e for e in entries if e["entry_id"] == entry_a][0]
        stored = entry.get("data", {}).get("source_entity_id")
        check(stored in (None, "sensor.test_meter_renamed"), f"new entity id remembered in the entry ({stored})")
        async def panel_follows():
            prefs = await api.energy()
            return prefs["energy_sources"][0]["stat_energy_from"] == "sensor.test_meter_renamed"

        try:  # the Energy dashboard is migrated by Home Assistant itself, slightly later
            await api.wait_until(panel_follows, timeout=12, label="energy panel rename")
            check(True, "(energy panel source renamed by Home Assistant)")
        except Fail:
            print("  NOTE  the Energy panel still names the old entity id after 12 s", flush=True)

        # --- service
        print("== service", flush=True)
        await api.call(type="call_service", domain="tiered_tariff", service="set_period_usage",
                       service_data={"usage": 1200.0}, target={"entity_id": [ents["period_energy"]]})
        await api.wait_until(lambda: usage_is(1200.0), label="usage set by the service")
        cost = await api.value(ents["period_cost"])
        check(abs(cost - tier_cost(1200.0)) < 0.01, f"cost recalculated by the service ({cost:.2f})")
        check((await api.state(ents["rate"]))["state"] == "11.7", "rate back in range 2")

        # --- a meter that belongs to a device: the tariff device is shown under it
        print("== meter with a device", flush=True)
        devices = (await api.call(type="config/device_registry/list"))["result"]
        host = next(d for d in devices if ["tiered_tariff", entry_a] in d["identifiers"])  # any device serves as the host
        template_result, _ = await walk(api, "template", {
            "name": "Dev meter", "state": "{{ states('input_number.test_meter') | float(0) }}",
            "unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing",
            "device_id": host["id"],
        }, choose="sensor")
        entries = (await api.call(type="config/entity_registry/list"))["result"]
        dev_meter = next(e["entity_id"] for e in entries
                         if e["config_entry_id"] == template_result["result"]["entry_id"] and e["platform"] == "template")
        result, _ = await api.flow("flow", "tiered_tariff", [
            {"source_entity_id": dev_meter, "name": "Device tariff"},
            {"period_start_day": 1, "price_1": "5"},
            {"use_zones": False},
            {"link_energy_panel": False},
        ])
        entry_dev = result["result"]["entry_id"]
        ents_dev = await api.wait_registry(entry_dev)
        check(set(ents_dev) == {"period_energy", "period_cost", "rate", "average_rate", "next_tier", "forecast_energy",
                                "forecast_cost"}, f"tariff on a device meter creates 7 entities ({sorted(ents_dev)})")
        devices = (await api.call(type="config/device_registry/list"))["result"]
        tariff_device = next(d for d in devices if ["tiered_tariff", entry_dev] in d["identifiers"])
        check(tariff_device.get("via_device_id") == host["id"], "tariff device is shown under the meter device")

        json.dump({"entry_a": entry_a, "entry_b": entry_b, "ents": ents, "ents_b": ents_b, "usage": 1200.0,
                   "entry_dev": entry_dev, "host": host["id"]},
                  open("/config/e2e_state.json", "w"))
        print("PHASE1 PASSED", flush=True)


async def phase2():
    """After a restart of the instance: the state continues; options flow; removal."""
    async with aiohttp.ClientSession() as session:
        await wait_api(session)
        saved = json.load(open("/config/e2e_state.json"))
        entry_a, entry_b, ents, ents_b = saved["entry_a"], saved["entry_b"], saved["ents"], saved["ents_b"]
        api = Api(session)
        await api.connect()
        print("connected after restart", flush=True)
        usage = await api.wait_value(ents["period_energy"])
        check(usage >= saved["usage"], f"usage kept after the restart ({usage} >= {saved['usage']})")
        cost = await api.value(ents["period_cost"])
        check(abs(cost - tier_cost(usage)) < 0.01, f"cost kept in step with usage ({cost:.2f})")
        zone = await api.state(ents_b["current_zone"])
        check(zone["state"] == "A", f"zone restored ({zone['state']})")
        devices = (await api.call(type="config/device_registry/list"))["result"]
        tariff_device = next(d for d in devices if ["tiered_tariff", saved["entry_dev"]] in d["identifiers"])
        check(tariff_device.get("via_device_id") == saved["host"],
              "an existing tariff device without the link gets it at the next start")

        print("== options flow", flush=True)
        result, seen = await api.flow("options", entry_a, [
            {"source_entity_id": "sensor.test_meter_renamed", "name": "Электроэнергия 2", "link_energy_panel": True},
            {"period_start_day": 1, "price_1": "9", "limit_1": "1100", "price_2": "11.7", "limit_2": "1150", "price_3": "17.84"},
            {"use_zones": False},
        ])
        check(seen == ["init", "tiers", "zones", "create_entry"], f"steps {seen}")

        async def rate_is_17_84():
            st = await api.state(ents["rate"])
            if st is None or st["state"] in ("unknown", "unavailable"):
                return None
            return st if float(st["state"]) == 17.84 and st["attributes"]["tiers"][1]["limit"] == 1150.0 else None

        st = await api.wait_until(rate_is_17_84, timeout=60, label="rate after options")
        check(True, f"rate in range 3 after the new limit ({st['state']}, tiers {st['attributes']['tiers']})")

        async def cost_repriced():
            usage = await api.value(ents["period_energy"])
            cost = await api.value(ents["period_cost"])
            expected = tier_cost(usage, T2)
            return cost if cost is not None and abs(cost - expected) < 0.01 else None

        try:  # the cost counted with the old ranges is priced again with the new ones
            await api.wait_until(cost_repriced, timeout=20, label="repriced cost")
            check(True, f"cost of the period priced again with the new ranges ({await api.value(ents['period_cost']):.2f})")
        except Fail:
            check(False, f"cost of the period priced again with the new ranges (usage {await api.value(ents['period_energy'])}, cost {await api.value(ents['period_cost'])}, expected {tier_cost(await api.value(ents['period_energy']), T2)})")
        entries = (await api.call(type="config_entries/get"))["result"]
        entry = [e for e in entries if e["entry_id"] == entry_a][0]
        check(entry.get("title") == "Электроэнергия 2", f"title updated ({entry.get('title')})")
        print("options:", entry.get("options"))
        check((await api.value(ents["period_energy"])) >= saved["usage"], "usage survived the reload")

        # ----- tariff versions: new prices from a date
        print("== tariff versions", flush=True)
        tz = zoneinfo.ZoneInfo((await api.call(type="get_config"))["result"]["time_zone"])
        today = datetime.datetime.now(tz).date()
        midnight = datetime.datetime.combine(today, datetime.time(0), tzinfo=tz)
        first = today.replace(day=1).isoformat()
        far_future = (today + datetime.timedelta(days=20000)).isoformat()  # never in force during the test
        V1 = [(1100, 10.0), (1700, 12.0), (None, 20.0)]
        V2 = [(1100, 10.5), (1700, 12.5), (None, 20.5)]
        V3 = [(1100, 11.0), (1700, 13.0), (None, 21.0)]
        VFAR = [(1100, 30.0), (1700, 30.0), (None, 30.0)]

        async def add_version(day, tiers):
            """Options flow with a date: the prices of a version that comes into force that day."""
            return await api.flow("options", entry_a, [
                {"source_entity_id": "sensor.test_meter_renamed", "name": "Электроэнергия 2",
                 "link_energy_panel": True, "new_from": day},
                {"period_start_day": 1, "price_1": str(tiers[0][1]), "limit_1": str(tiers[0][0]),
                 "price_2": str(tiers[1][1]), "limit_2": str(tiers[1][0]), "price_3": str(tiers[2][1])},
                {"use_zones": False},
            ])

        async def rate_has(**expected):
            st = await api.state(ents["rate"])
            if st is None or st["state"] in ("unknown", "unavailable"):
                return None
            return st if all(st["attributes"].get(key) == value for key, value in expected.items()) else None

        async def schedule_of(entry_id):
            """The stored tariff versions, read from the diagnostics of the entry."""
            report = await api.rest("GET", f"/api/diagnostics/config_entry/{entry_id}")
            engine = report.get("data") or report["coordinator"]  # 2026.12 wraps it as {"config_entry", "data"}
            return [(version.get("from"), [(tier["limit"], tier["price"]) for tier in version["tiers"]])
                    for version in engine["engine"]["schedule"]]

        async def cost_is(expected):
            cost = await api.value(ents["period_cost"])
            return cost if cost is not None and abs(cost - expected) < 0.01 else None

        async def usage_is(target):
            value = await api.value(ents["period_energy"])
            return abs((value or 0) - target) < 1e-6

        # a version from a far future date: announced, nothing changes yet
        cost_before = await api.value(ents["period_cost"])
        result, seen = await add_version(far_future, VFAR)
        check(seen == ["init", "tiers", "zones", "create_entry"], f"steps with a date {seen}")
        st = await api.wait_until(lambda: rate_has(next_tariff_from=far_future), label="future version announced")
        check(st["state"] == "17.84" and st["attributes"]["tariff_from"] is None,  # range 3 of the old prices
              f"a version from a future date is not in force yet ({st['state']})")
        check(abs((await api.value(ents["period_cost"])) - cost_before) < 0.01,
              "a future version leaves the cost as it is")
        check(await schedule_of(entry_a) == [(None, T2), (far_future, VFAR)],
              f"schedule stored ({await schedule_of(entry_a)})")

        # the same date again: the version that has not come into force yet is changed or removed
        VFAR2 = [(1100, 31.0), (1700, 31.0), (None, 31.0)]
        result, seen = await api.flow("options", entry_a, [
            {"source_entity_id": "sensor.test_meter_renamed", "name": "Электроэнергия 2",
             "link_energy_panel": True, "new_from": far_future},
            {"next_step_id": "change"},
            {"period_start_day": 1, "price_1": "31", "limit_1": "1100", "price_2": "31", "limit_2": "1700",
             "price_3": "31"},
            {"use_zones": False},
        ])
        check(seen == ["init", "existing", "tiers", "zones", "create_entry"], f"the date entered again {seen}")
        check(await schedule_of(entry_a) == [(None, T2), (far_future, VFAR2)],
              f"a scheduled version is changed through the menu ({await schedule_of(entry_a)})")

        # a version from before this period: in force at once, the whole period follows it
        result, _seen = await add_version(first, V1)
        st = await api.wait_until(lambda: rate_has(tariff_from=first), label="dated version in force")
        check(st["state"] == "12.0", f"a version from before this period is in force at once ({st['state']})")
        check(st["attributes"]["next_tariff_from"] == far_future, "the version after it is still announced")
        usage = await api.value(ents["period_energy"])
        cost = await api.wait_until(lambda: cost_is(tier_cost(usage, V1)), label="period priced by the version in force")
        check(True, f"the whole period is priced by the version in force ({cost:.2f} for {usage} kWh)")

        # a date before the version in force is rejected, so is an impossible date
        before_first = (today.replace(day=1) - datetime.timedelta(days=1)).isoformat()
        try:
            await add_version(before_first, V2)
            check(False, "a date before the version in force is rejected")
        except Fail as exc:
            check("version_in_the_past" in str(exc), f"a date before the version in force is rejected ({exc})")
        await api.drop_flows()
        try:
            await add_version("2026-13-40", V2)
            check(False, "an impossible date is rejected")
        except Fail as exc:
            check("-> 4" in str(exc) or "version_date_invalid" in str(exc),
                  f"an impossible date is rejected ({str(exc)[:200]})")
        await api.drop_flows()

        since = 0.0  # what was consumed since the version dated today came into force
        if first != today:
            # a version from today, entered after the fact: the statistics of the meter tell
            # how much was consumed since midnight; only that part is priced again
            print("== a version from today", flush=True)
            reading = await api.value("sensor.test_meter_renamed")
            write_midnight_statistics(["sensor.test_meter_renamed", "sensor.test_meter"], midnight, reading, 5.0)
            result, _seen = await add_version(today.isoformat(), V2)
            st = await api.wait_until(lambda: rate_has(tariff_from=today.isoformat()), label="version from today in force")
            check(st["state"] == "12.5", f"a version from today is in force at once ({st['state']})")
            usage = await api.value(ents["period_energy"])
            expected = tier_cost(usage - 5.0, V1) + tier_cost(usage, V2) - tier_cost(usage - 5.0, V2)
            try:
                cost = await api.wait_until(lambda: cost_is(expected), timeout=20, label="usage since midnight priced again")
            except Fail:
                check(False, f"usage since midnight priced again: cost {await api.value(ents['period_cost'])}, "
                             f"expected {expected} (usage {usage})")
                raise
            check(True, f"only the usage since midnight gets the new prices, the rest keeps its ({cost:.2f})")
            base = await api.value("sensor.test_meter_renamed")
            await api.set_meter("test_meter", base + 2.0)
            await api.wait_until(lambda: usage_is(usage + 2.0), label="usage after the version")
            cost = await api.value(ents["period_cost"])
            check(abs(cost - (expected + tier_cost(usage + 2.0, V2) - tier_cost(usage, V2))) < 0.01,
                  f"new consumption is priced by the version in force ({cost:.2f})")
            since = 7.0

        # the version in force is changed by its own date: the usage since that date follows
        print("== the version in force is changed by its date", flush=True)
        result, _seen = await add_version(today.isoformat(), V3)
        st = await api.wait_until(lambda: rate_has(tariff_from=today.isoformat(), tiers=[
            {"limit": 1100.0, "price": 11.0}, {"limit": 1700.0, "price": 13.0}, {"limit": None, "price": 21.0}]),
            label="version in force changed")
        usage = await api.value(ents["period_energy"])
        expected = tier_cost(usage - since, V1) + tier_cost(usage, V3) - tier_cost(usage - since, V3)
        cost = await api.wait_until(lambda: cost_is(expected), label="usage since the date priced again")
        check(st["state"] == "13.0", f"new prices of the version in force ({st['state']})")
        check(True, f"the usage since the date is priced again, the rest keeps its prices ({cost:.2f})")
        stored = [(None, T2)] + ([(first, V1)] if first != today else []) + [
            (today.isoformat(), V3), (far_future, VFAR2)]
        check(await schedule_of(entry_a) == stored, f"schedule stored ({await schedule_of(entry_a)})")

        # the entry is reloaded: the versions and the counters survive
        try:  # Home Assistant 2026.12 wants the entry itself (targeting an entity is deprecated)
            await api.call(type="call_service", domain="homeassistant", service="reload_config_entry",
                           service_data={"entry_id": entry_a})
        except Fail:
            await api.call(type="call_service", domain="homeassistant", service="reload_config_entry",
                           target={"entity_id": [ents["rate"]]})

        async def reloaded():
            st = await rate_has(tariff_from=today.isoformat(), next_tariff_from=far_future)
            return st if st is not None and await cost_is(expected) else None

        st = await api.wait_until(reloaded, label="entry reloaded")
        check(True, "versions and counters survive a reload of the entry")
        base = await api.value("sensor.test_meter_renamed")
        await api.set_meter("test_meter", base + 1.0)
        await api.wait_until(lambda: usage_is(usage + 1.0), label="usage after the reload")
        cost = await api.value(ents["period_cost"])
        check(abs(cost - (expected + tier_cost(usage + 1.0, V3) - tier_cost(usage, V3))) < 0.01,
              f"consumption after the reload is priced by the version in force ({cost:.2f})")

        # a scheduled version is removed through the menu
        cost_before = await api.value(ents["period_cost"])
        result, seen = await api.flow("options", entry_a, [
            {"source_entity_id": "sensor.test_meter_renamed", "name": "Электроэнергия 2",
             "link_energy_panel": True, "new_from": far_future},
            {"next_step_id": "remove"},
        ])
        check(seen == ["init", "existing", "create_entry"], f"a scheduled version is removed {seen}")

        async def gone():
            st = await rate_has(tariff_from=today.isoformat(), next_tariff_from=None)
            return st if st is not None and await cost_is(cost_before) else None

        await api.wait_until(gone, label="scheduled version removed")
        check(await schedule_of(entry_a) == [(None, T2)] + ([(first, V1)] if first != today else [])
              + [(today.isoformat(), V3)], f"schedule after the removal ({await schedule_of(entry_a)})")
        check(True, "the cost is untouched by the removal")

        # a dated version of the tariff with time zones
        print("== a dated version with time zones", flush=True)
        hhmm = (datetime.datetime.now(tz) + datetime.timedelta(hours=1)).replace(second=0, microsecond=0)
        hhmm = hhmm.strftime("%H:%M") + ":00"
        result, seen = await api.flow("options", entry_b, [
            {"source_entity_id": "sensor.test_meter_two", "name": "День-ночь 2", "link_energy_panel": False,
             "new_from": first},
            {"period_start_day": 1, "price_1": "5"},
            {"use_zones": True},
            {"zone_1_name": "A", "zone_1_start": "00:00:00", "zone_1_end": hhmm, "zone_1_price_1": "3.5",
             "zone_2_name": "B", "zone_2_start": hhmm, "zone_2_end": "00:00:00", "zone_2_price_1": "7.5",
             "usage_scope": "total"},
        ])
        check(seen == ["init", "tiers", "zones", "zone_detail", "create_entry"], f"steps {seen}")
        kept = [await api.value(ents_b[f"zone_energy_{index}"]) for index in (0, 1)]

        async def zone_rate():
            st = await api.state(ents_b["rate"])
            if st is None or st["attributes"].get("tariff_from") != first:
                return None
            return st if float(st["state"]) in (3.5, 7.5) else None

        st = await api.wait_until(zone_rate, label="dated version with zones in force")
        zone_now = (await api.state(ents_b["current_zone"]))["state"]
        check(abs(float(st["state"]) - (3.5 if zone_now == "A" else 7.5)) < 1e-6,
              f"zone {zone_now} priced by the dated version ({st['state']})")
        check([await api.value(ents_b[f"zone_energy_{index}"]) for index in (0, 1)] == kept,
              f"zone usage kept across the versions ({kept})")
        check(len(await api.registry(entry_b)) == 13, "still 13 entities of the tariff with zones")

        print("== removal", flush=True)
        info = await api.energy()
        check(info["energy_sources"][0].get("entity_energy_price") == ents["rate"], "still linked before removal")
        await api.rest("DELETE", f"/api/config/config_entries/entry/{entry_a}")
        await asyncio.sleep(5)
        info = await api.energy()
        check(info["energy_sources"][0].get("entity_energy_price") is None, "energy panel released the price")
        check(await api.state(ents["rate"]) is None, "entities removed")
        print("PHASE2 PASSED", flush=True)


async def probe():
    """Dump the raw steps of the flows of other integrations (to write checks against them)."""
    async with aiohttp.ClientSession() as session:
        await wait_api(session)
        api = Api(session)
        await api.connect()
        await api.set_meter("test_meter", 1000.0)  # the first reading is the base line
        await api.wait_value("sensor.test_meter")
        result, _ = await api.flow("flow", "tiered_tariff", [
            {"source_entity_id": "sensor.test_meter", "name": "Probe tariff"},
            {"period_start_day": 1, "price_1": "5"},
            {"use_zones": False},
            {"link_energy_panel": False},
        ])
        entry = result["result"]["entry_id"]
        devices = (await api.call(type="config/device_registry/list"))["result"]
        device = next(d for d in devices if ["tiered_tariff", entry] in d["identifiers"])
        print("tariff device:", device["id"], device["identifiers"], flush=True)
        try:
            result, seen = await walk(api, "template", {
                "name": "Dev meter", "state": "{{ states('input_number.test_meter') | float(0) }}",
                "unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing",
                "device_id": device["id"],
            }, choose="sensor")
            print("template flow done:", seen, json.dumps(result, ensure_ascii=False, default=str)[:1500], flush=True)
            entries = (await api.call(type="config/entity_registry/list"))["result"]
            print("template entities:", [(e["entity_id"], e.get("device_id")) for e in entries if e["config_entry_id"] == result["result"]["entry_id"]], flush=True)
        except Fail as exc:
            print("TEMPLATE FLOW FAILED:", str(exc)[:3000], flush=True)


try:
    phase = sys.argv[1] if len(sys.argv) > 1 else "phase1"
    if phase == "probe":
        asyncio.run(probe())
    else:
        asyncio.run(phase1() if phase == "phase1" else phase2())
except Fail as exc:
    print("E2E FAILED:", exc)
    sys.exit(1)
