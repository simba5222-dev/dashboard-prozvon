#!/bin/bash
# То же, что scripts/pull_1c_balances.sh, но на офисном сервере. Юнит finance-balances.service, по понедельникам 07:30.
set -euo pipefail
cd /home/user/finance
set -a; . ./secrets.conf; set +a
OUT=data/call_plan; mkdir -p "$OUT"
PY=/home/user/finance/.venv/bin/python
OPY=/home/user/ocr_test_vlm/.venv/bin/python
( cd ~/scan_registry && $OPY onec_balances.py ) > "$OUT/balances_1c.auto.tmp"
python3 -c "import json; d=json.load(open('$OUT/balances_1c.auto.tmp')); assert d['orgs']['СК'] and 'own_inns' in d"
mv "$OUT/balances_1c.auto.tmp" "$OUT/balances_1c.json"
out=$($PY scripts/sync_balances.py --apply 2>&1 | grep -v "HTTP Request\|Synergy ответила") || { echo "$out"; exit 1; }
echo "$out" | tail -6
echo "$out" | grep -q "ошибок 0" || { echo "балансы записаны с ошибками"; exit 1; }
echo "готово $(date -Is)"
