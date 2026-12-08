#!/bin/bash
# То же, что scripts/pull_1c_invoices.sh, но на офисном сервере (1С напрямую, без ssh). Юнит finance-invoices.service, раз в 10 минут.
set -euo pipefail
cd /home/user/finance
set -a; . ./secrets.conf; set +a
D=data/payments
SINCE=$(date -d '3 days ago' +%F)
PY=/home/user/finance/.venv/bin/python
OPY=/home/user/ocr_test_vlm/.venv/bin/python
( cd ~/scan_registry && $OPY onec_invoices.py --since $SINCE ) > "$D/invoices.auto.tmp"
python3 -c "import json; json.load(open('$D/invoices.auto.tmp'))"
mv "$D/invoices.auto.tmp" "$D/invoices_auto.json"
$PY scripts/store_1c_invoices.py --file "$D/invoices_auto.json" 2>&1 | grep -E "сохранено|Error|Traceback" || true
out=$($PY scripts/load_1c_invoices.py --file "$D/invoices_auto.json" --apply 2>&1 | grep -v "HTTP Request") || { echo "$out"; exit 1; }
echo "$out" | grep -E "создан|ВНИМАНИЕ|ОШИБКА|итого" || true
( cd ~/scan_registry && $OPY onec_users.py ) > "$D/roster.auto.tmp"
python3 -c "import json; assert len(json.load(open('$D/roster.auto.tmp'))) > 20"
mv "$D/roster.auto.tmp" "$D/roster_1c.json"
$PY scripts/invoice_managers.py --file "$D/invoices_auto.json" --apply 2>&1 | grep -E "^счетов|записано" || true
if echo "$out" | grep -q "ОШИБКА"; then echo "ошибка при загрузке счетов"; exit 1; fi
echo "готово $(date -Is)"
