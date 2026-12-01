#!/bin/bash
# Реализации, поступления и документы исполнителей из 1С для «УАТ-Тест» — один проход (таймер dashboard-uat-1c, раз в 30 минут).
# Только чтение 1С. Нужен туннель WireGuard `pfsense` и ключ ssh `office` — поэтому юнит работает под agent.
# Поступления грузим кусками по 7 дней, начиная за 3 дня до прошлой загрузки (платёж могут провести задним числом):
# 1С отдаёт не больше 1000 документов за запрос, на этом первая ручная выгрузка и обрезалась (дошла только до 22.10).
# Любая ошибка — ненулевой код выхода: сработает OnFailure (сообщение владельцу) и утренняя диагностика.
set -euo pipefail
cd /home/claude/dashboard
D=$(mktemp -d /tmp/uat_1c.XXXXXX); trap 'rm -rf "$D"' EXIT
chmod a+rx "$D"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=15 office)
PY=/home/user/ocr_test_vlm/.venv/bin/python
TODAY=$(date +%F)
UNTIL_PREV=$(sudo -n -u claude .venv/bin/python scripts/load_uat_1c.py --state | python3 -c "import json,sys;print(json.load(sys.stdin)['rcpt_until'])")
if [ -n "$UNTIL_PREV" ]; then SINCE=$(date -d "$UNTIL_PREV - 3 days" +%F); else SINCE=${1:-$(date -d '100 days ago' +%F)}; fi

# 1. реализации — по номерам из загруженных сделок; исполнители — по их ИНН
sudo -n -u claude .venv/bin/python scripts/load_uat_1c.py --numbers > "$D/nums.json"
sudo -n -u claude .venv/bin/python scripts/load_uat_1c.py --exreq > "$D/exreq.json"
"${SSH[@]}" "cd ~/scan_registry && $PY onec_realizations.py" < "$D/nums.json" > "$D/real.json"
"${SSH[@]}" "cd ~/scan_registry && $PY onec_executors.py" < "$D/exreq.json" > "$D/ex.json"

# 2. поступления — недельными кусками
cur=$SINCE; i=0
while [[ ! "$cur" > "$TODAY" ]]; do
  nxt=$(date -d "$cur + 6 days" +%F); [[ "$nxt" > "$TODAY" ]] && nxt=$TODAY
  "${SSH[@]}" "cd ~/scan_registry && $PY onec_incoming.py --since $cur --until $nxt" > "$D/inc_$i.json"
  n=$(python3 -c "import json;print(len(json.load(open('$D/inc_$i.json'))))")
  if [ "$n" -ge 950 ]; then echo "ОШИБКА: за $cur..$nxt 1С вернула $n документов — близко к лимиту 1000, часть могла обрезаться. Нужны куски покороче."; exit 1; fi
  cur=$(date -d "$nxt + 1 day" +%F); i=$((i+1))
done
python3 - "$D" <<'PY'
import glob, json, sys
d = sys.argv[1]
rows = {}
for f in sorted(glob.glob(d + "/inc_*.json")):
    for x in json.load(open(f)):
        rows[x["ref"]] = x
json.dump(list(rows.values()), open(d + "/inc.json", "w"), ensure_ascii=False)
json.load(open(d + "/real.json")); json.load(open(d + "/ex.json"))      # не принимаем оборванный ответ
PY
chmod a+r "$D"/*.json

# 3. запись в базу дашборда (под claude)
sudo -n -u claude .venv/bin/python scripts/load_uat_1c.py --real "$D/real.json" --inc "$D/inc.json" --until "$TODAY"
sudo -n -u claude .venv/bin/python scripts/load_uat_1c.py --ex "$D/ex.json"
echo "готово $(date -Is): поступления $SINCE..$TODAY"
