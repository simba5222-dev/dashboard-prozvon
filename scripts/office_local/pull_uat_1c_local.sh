синтаксис-ок
17:$PY scripts/load_uat_1c.py --inreq > "$D/inreq.json"
18:( cd $SR && $PY onec_realizations_by_inn.py < "$D/inreq.json" > "$D/realinn.json" )
39:$PY scripts/load_uat_1c.py --inn "$D/realinn.json"
#!/bin/bash
# То же, что scripts/pull_uat_1c.sh, но на самом офисном сервере: 1С читается напрямую (без ssh), запись только в локальную базу.
# Запуск из cron раз в 30 минут (теневой режим и далее). Только чтение 1С.
set -euo pipefail
cd /home/user/finance
set -a; . ./secrets.conf; set +a
PY=/home/user/finance/.venv/bin/python
SR=/home/user/scan_registry
D=$(mktemp -d /tmp/fin_1c.XXXXXX); trap 'rm -rf "$D"' EXIT
TODAY=$(date +%F)
UNTIL_PREV=$($PY scripts/load_uat_1c.py --state | python3 -c "import json,sys;print(json.load(sys.stdin)['rcpt_until'])")
if [ -n "$UNTIL_PREV" ]; then SINCE=$(date -d "$UNTIL_PREV - 3 days" +%F); else SINCE=$(date -d '100 days ago' +%F); fi
$PY scripts/load_uat_1c.py --numbers > "$D/nums.json"
$PY scripts/load_uat_1c.py --exreq > "$D/exreq.json"
( cd $SR && $PY onec_realizations.py < "$D/nums.json" > "$D/real.json" )
( cd $SR && $PY onec_executors.py < "$D/exreq.json" > "$D/ex.json" )
$PY scripts/load_uat_1c.py --inreq > "$D/inreq.json"
( cd $SR && $PY onec_realizations_by_inn.py < "$D/inreq.json" > "$D/realinn.json" )
cur=$SINCE; i=0
while [[ ! "$cur" > "$TODAY" ]]; do
  nxt=$(date -d "$cur + 6 days" +%F); [[ "$nxt" > "$TODAY" ]] && nxt=$TODAY
  ( cd $SR && $PY onec_incoming.py --since $cur --until $nxt ) > "$D/inc_$i.json"
  n=$($PY -c "import json;print(len(json.load(open('$D/inc_$i.json'))))")
  if [ "$n" -ge 950 ]; then echo "ОШИБКА: за $cur..$nxt 1С вернула $n документов — близко к лимиту 1000"; exit 1; fi
  cur=$(date -d "$nxt + 1 day" +%F); i=$((i+1))
done
$PY - "$D" <<'PY'
import glob, json, sys
d = sys.argv[1]
rows = {}
for f in sorted(glob.glob(d + "/inc_*.json")):
    for x in json.load(open(f)):
        rows[x["ref"]] = x
json.dump(list(rows.values()), open(d + "/inc.json", "w"), ensure_ascii=False)
json.load(open(d + "/real.json")); json.load(open(d + "/ex.json"))
PY
$PY scripts/load_uat_1c.py --real "$D/real.json" --inc "$D/inc.json" --until "$TODAY"
$PY scripts/load_uat_1c.py --ex "$D/ex.json"
$PY scripts/load_uat_1c.py --inn "$D/realinn.json"
echo "готово $(date -Is): поступления $SINCE..$TODAY"
