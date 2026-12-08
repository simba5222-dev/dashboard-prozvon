#!/bin/bash
# Переключение «финансов» (платежи, счета, УАТ-Тест, бот MAX, вебхуки CRM) с Амстердама на офис. Запускать под agent в Амстердаме.
#   OFFICE_PW=... scripts/cutover/cutover_finance.sh prep       — подготовка без остановки чего-либо: код, юниты (выключены), файлы
#   OFFICE_PW=... scripts/cutover/cutover_finance.sh check      — проверки перед окном, ничего не меняет
#   OFFICE_PW=... scripts/cutover/cutover_finance.sh switch     — ПЕРЕКЛЮЧЕНИЕ (окно ~5 минут)
#   OFFICE_PW=... scripts/cutover/cutover_finance.sh rollback   — вернуть всё в Амстердам (данные, записанные на офисе после переключения, НЕ переносятся назад)
# OFFICE_PW — пароль sudo пользователя user на офисе (в ~/.secrets/credentials.md на офисе).
set -euo pipefail
cd "$(dirname "$0")/../.."
PW="${OFFICE_PW:?нужен OFFICE_PW}"
O() { ssh -o BatchMode=yes -o ConnectTimeout=20 office "$@"; }
S() { local c="$*"; ssh -o BatchMode=yes -o ConnectTimeout=20 office "sudo -S -p '' bash -c $(printf %q "$c")" <<<"$PW"; }
TIMERS=(payments invoices deal-payments period-close balances)
SNAP=/home/claude/dashboard/data/fin_export.db
say() { echo "[$(date +%H:%M:%S)] $*"; }

prep() {
  say "выкладка кода на офис"; scripts/deploy_office.sh
  say "файлы данных (без удаления)"
  rsync -a -e "ssh -o BatchMode=yes" data/payments/ office:finance/data/payments/
  [ -d data/invoice_assets ] && rsync -a -e "ssh -o BatchMode=yes" data/invoice_assets/ office:finance/data/invoice_assets/
  say "юниты на офис (выключены)"
  scp -q -o BatchMode=yes scripts/office_local/units/finance-*.{service,timer} office:/tmp/
  S "cp /tmp/finance-payments.service /tmp/finance-payments.timer /tmp/finance-invoices.service /tmp/finance-invoices.timer /tmp/finance-deal-payments.service /tmp/finance-deal-payments.timer /tmp/finance-period-close.service /tmp/finance-period-close.timer /tmp/finance-balances.service /tmp/finance-balances.timer /etc/systemd/system/ && systemctl daemon-reload && loginctl enable-linger user"
  O 'chmod +x ~/finance/scripts/office_local/*.sh'
  S "cp /etc/nginx/sites-available/finance /etc/nginx/sites-available/finance.with-redirect-20261204.bak"
  say "prep готов"
}

check() {
  local bad=0
  say "офис: приложение"; O 'curl -s -m10 http://127.0.0.1:8096/health || curl -s -m10 -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8096/login' || bad=1
  say "офис: 1С читается"; O 'cd ~/scan_registry && /home/user/ocr_test_vlm/.venv/bin/python onec_users.py | python3 -c "import json,sys; print(len(json.load(sys.stdin)),\"сотрудников из 1С\")"' || bad=1
  say "офис: токены и сеть"; O 'cd ~/finance && set -a && . ./secrets.conf && set +a && .venv/bin/python -c "
import httpx,os
r=httpx.get(os.environ[\"DASH_SYNERGY_URL\"].rstrip(\"/\")+\"/users?per_page=1\",headers={\"Authorization\":\"Bearer \"+os.environ[\"DASH_SYNERGY_API_TOKEN\"]},timeout=30); print(\"Synergy с офиса:\",r.status_code)"' || bad=1
  say "Амстердам: финансовые службы не заняты"
  for t in "${TIMERS[@]}"; do systemctl is-active --quiet dashboard-$t.service && { echo "занят: dashboard-$t"; bad=1; } || true; done
  if [ -z "${SKIP_COMPARE:-}" ]; then say "сверка теневой копии"; .venv/bin/python scripts/shadow_compare.py || bad=1; else say "сверка теневой копии пропущена (SKIP_COMPARE): таблицы заменяются снимком"; fi
  [ $bad = 0 ] && say "ПРОВЕРКИ ПРОЙДЕНЫ" || { say "ЕСТЬ ЗАМЕЧАНИЯ — не переключать"; return 1; }
}

wait_idle() {
  for i in $(seq 1 120); do
    busy=0; for t in "${TIMERS[@]}"; do systemctl is-active --quiet dashboard-$t.service && busy=1; done
    [ $busy = 0 ] && return 0; sleep 5
  done; return 1
}

switch() {
  check || { echo "проверки не пройдены, переключение отменено"; exit 1; }
  say "1/9 Амстердам: останавливаю финансовые таймеры"
  for t in "${TIMERS[@]}"; do sudo systemctl stop dashboard-$t.timer; done
  wait_idle || { echo "службы не освободились за 10 минут"; for t in "${TIMERS[@]}"; do sudo systemctl start dashboard-$t.timer; done; exit 1; }
  say "2/9 Амстердам: вебхуки CRM — 503 на время переноса"
  sudo python3 scripts/cutover/nginx_hooks.py hold
  say "3/9 Амстердам: роль calls (бот MAX и финансовые страницы выключаются)"
  sudo -u claude cp .env /home/claude/dashboard/data/env.before-cutover-20261204
  if sudo -u claude grep -q '^DASH_ROLE=' .env; then sudo -u claude sed -i 's/^DASH_ROLE=.*/DASH_ROLE=calls/' .env; else echo 'DASH_ROLE=calls' | sudo -u claude tee -a .env >/dev/null; fi
  sudo systemctl restart dashboard; sleep 6; systemctl is-active dashboard
  say "4/9 снимок таблиц"
  sudo -u claude python3 scripts/office_local/db_copy.py export --src data/dashboard.db --tables-file scripts/office_local/finance_tables.txt --out "$SNAP" | tail -1
  rsync -a -e "ssh -o BatchMode=yes" data/payments/ office:finance/data/payments/
  [ -d data/invoice_assets ] && rsync -a -e "ssh -o BatchMode=yes" data/invoice_assets/ office:finance/data/invoice_assets/
  scp -q -o BatchMode=yes "$SNAP" office:finance/data/fin_export.db
  say "5/9 офис: остановка копии, резервная копия базы, импорт"
  S "systemctl stop finance-web"
  O 'cd ~/finance/data && cp finance.db finance.db.before-cutover-20261204 && cd .. && .venv/bin/python scripts/office_local/db_copy.py import --dst data/finance.db --src data/fin_export.db | tail -1'
  say "6/9 офис: боевые настройки"
  O 'cd ~/finance && cp secrets.conf secrets.conf.before-cutover-20261204 && python3 - <<PY
import re
p="secrets.conf"; s=open(p).read()
for k,v in {"DASH_SHADOW":"0","DASH_INVOICE_MAX_SEND":"true","DASH_INVOICE_FREIGHT_CREATE":"true","DASH_INVOICE_CLEAR_FIELDS":"true","DASH_INVOICE_AUTO":"show",
            "DASH_PERIOD_CLOSE_ENABLED":"true","DASH_PERIOD_STATUS":"true","DASH_PERIOD_UPD_AUTO":"true","DASH_PERIOD_CREATE_DEAL":"true","DASH_PERIOD_TRANSFER":"true"}.items():
    s = re.sub(r"(?m)^"+k+r"=.*$", k+"="+v, s) if re.search(r"(?m)^"+k+"=", s) else s.rstrip("\n")+"\n"+k+"="+v+"\n"
open(p,"w").write(s)
PY'
  say "7/9 офис: запуск приложения (бот MAX стартует вместе с ним)"
  S "systemctl start finance-web"; sleep 8
  O 'curl -s -m15 -o /dev/null -w "офис /login: %{http_code}\n" http://127.0.0.1:8096/login; tail -n 5 ~/finance/logs/web.log | cut -c1-200'
  say "8/9 вебхуки CRM — на офис; переадресация pay/zp снимается"
  sudo python3 scripts/cutover/nginx_hooks.py apply
  S "python3 /home/user/finance/scripts/cutover/office_nginx_unredirect.py"
  say "9/9 офис: таймеры"
  for t in "${TIMERS[@]}"; do S "systemctl enable --now finance-$t.timer" >/dev/null; done
  say "ГОТОВО. Проверить: платёж → разноска; «Запросить Счет» → MAX; закрытие периода. Откат: cutover_finance.sh rollback"
}

rollback() {
  say "ОТКАТ: офис в теневой режим, Амстердам обратно"
  for t in "${TIMERS[@]}"; do S "systemctl disable --now finance-$t.timer" >/dev/null || true; done
  O 'cd ~/finance && cp secrets.conf.before-cutover-20261204 secrets.conf'
  S "systemctl restart finance-web"
  sudo python3 scripts/cutover/nginx_hooks.py revert
  sudo -u claude cp data/env.before-cutover-20261204 .env
  sudo systemctl restart dashboard; sleep 6
  for t in "${TIMERS[@]}"; do sudo systemctl start dashboard-$t.timer; done
  S "cp /etc/nginx/sites-available/finance.with-redirect-20261204.bak /etc/nginx/sites-available/finance && nginx -t && nginx -s reload"
  say "откат выполнен: pay/zp снова переадресуют на Амстердам"
}

case "${1:-}" in prep) prep;; check) check;; switch) switch;; rollback) rollback;; *) sed -n 2,8p "$0";; esac
