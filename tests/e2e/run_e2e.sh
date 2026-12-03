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
    docker restart ha-tariff-test >/dev/null
    timeout 400 docker exec -i ha-tariff-test python3 - phase2 < /tmp/ha-test/e2e.py > /tmp/ha-test/phase2.log 2>&1
    echo "EXIT=$?" >> /tmp/ha-test/phase2.log
    echo "=== PHASE 2"
    cat /tmp/ha-test/phase2.log
fi

echo "=== CORE LOG"
grep -v "ban\]" /tmp/ha-test/config/home-assistant.log | grep -i "tiered_tariff\|error\|traceback\|exception" | head -40
