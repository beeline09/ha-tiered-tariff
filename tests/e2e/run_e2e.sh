#!/bin/sh
# Runs both phases of the end-to-end test inside the throwaway container.
docker exec -e PYTHONPATH=/config ha-tariff-test python3 -c '
import importlib
for module in ("config_flow", "sensor", "coordinator", "energy", "forms", "statistics", "diagnostics"):
    importlib.import_module("custom_components.tiered_tariff." + module)
from custom_components.tiered_tariff import forms
forms.tiers_fields("kWh", "₽/kWh")
forms.zones_fields(3, "₽/kWh")
print("IMPORTS OK")
' 2>&1 | tail -6

timeout 400 docker exec -i ha-tariff-test python3 - phase1 < /tmp/ha-test/e2e.py > /tmp/ha-test/phase1.log 2>&1
echo "EXIT=$?" >> /tmp/ha-test/phase1.log
echo "=== PHASE 1"
cat /tmp/ha-test/phase1.log

if grep -q "PHASE1 PASSED" /tmp/ha-test/phase1.log; then
    docker stop ha-tariff-test >/dev/null
    # Take the link away from an existing tariff device (as it is after the update from 1.0.1):
    # the next start must restore it
    python3 - <<'EOF' || echo "NOTE: could not clear the device link"
import json, pathlib
path = pathlib.Path("/tmp/ha-test/config/.storage/core.device_registry")
data = json.loads(path.read_text())
state = json.loads(pathlib.Path("/tmp/ha-test/config/e2e_state.json").read_text())
for device in data["data"]["devices"]:
    if ["tiered_tariff", state["entry_dev"]] in device.get("identifiers", []):
        device["via_device_id"] = None
path.write_text(json.dumps(data))
EOF
    docker start ha-tariff-test >/dev/null
    timeout 400 docker exec -i ha-tariff-test python3 - phase2 < /tmp/ha-test/e2e.py > /tmp/ha-test/phase2.log 2>&1
    echo "EXIT=$?" >> /tmp/ha-test/phase2.log
    echo "=== PHASE 2"
    cat /tmp/ha-test/phase2.log
fi

echo "=== CORE LOG"
# The lines of the integration, then every traceback with its context (the exception itself is at the end)
grep -v "ban\]" /tmp/ha-test/config/home-assistant.log | grep -i "tiered_tariff" | grep -v "has not been tested" | cut -c1-400 | head -20
grep -v "ban\]" /tmp/ha-test/config/home-assistant.log | grep -A 60 "Traceback" | grep -v "^  File \"/usr/local\|^  File \"/usr/src\|    return await\|    resp = await\|    result = await\|    \^*$\|response = await" | head -80
