#!/bin/bash
# То же, что scripts/pull_1c_payments.sh, но на офисном сервере: 1С читается напрямую (без ssh), запись — в локальную базу и в Synergy.
# Запускает юнит finance-payments.service раз в 30 минут (после переключения 04.12.2026). В теневом режиме запись в CRM заблокирована.
set -euo pipefail
cd /home/user/finance
set -a; . ./secrets.conf; set +a
D=data/payments
SINCE=$(date -d '3 days ago' +%F)
PY=/home/user/finance/.venv/bin/python
OPY=/home/user/ocr_test_vlm/.venv/bin/python
for what in incoming requisites; do
    ( cd ~/scan_registry && $OPY onec_$what.py --since $SINCE ) > "$D/$what.auto.tmp"
    python3 -c "import json,sys; json.load(open('$D/$what.auto.tmp'))"   # не принимаем оборванный ответ
done
mv "$D/incoming.auto.tmp" "$D/incoming_auto.json"
mv "$D/requisites.auto.tmp" "$D/requisites_auto.json"
run() {   # шаги пишут «ОШИБКА» в вывод, но возвращают 0 — ловим сами
    local out
    out=$(env PAY_TAG=auto $PY "$@" 2>&1 | grep -v "HTTP Request") || { echo "$out"; exit 1; }
    echo "$out" | grep -E "создан|создано|ОШИБКА|итого|обработано" || true
    if echo "$out" | grep -q "ОШИБКА"; then echo "ошибка на шаге: $*"; exit 1; fi
}
run scripts/sync_requisites.py orgs --apply
run scripts/sync_requisites.py accounts --apply
run scripts/sync_requisites.py payers --apply
run scripts/load_1c_payments.py --file "$D/incoming_auto.json" --apply
run scripts/link_payment_requisites.py --apply
echo "готово $(date -Is)"
