#!/bin/bash
# Рекламные звонки: звонки с офиса -> контакты/заявки в CRM (инкрементально) -> склад -> mart -> выгрузка для страницы «Каналы».
set -euo pipefail
cd "$(dirname "$0")/.."
KEY=${WAREHOUSE_SSH_KEY:-/home/agent/.ssh/office_ed25519}
SSH="ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes user@192.168.0.235"
PGL='export PGPASSWORD=$(grep -A2 "склад данных" ~/.secrets/credentials.md | grep loader | awk "{print \$NF}"); psql -h 127.0.0.1 -U loader -d warehouse -v ON_ERROR_STOP=1 -1 -q'
PGR='export PGPASSWORD=$(grep -A2 "склад данных" ~/.secrets/credentials.md | grep reader | awk "{print \$NF}"); psql -h 127.0.0.1 -U reader -d warehouse -At'
D=data/warehouse
# 1) разобранные рекламные входящие с офиса
$SSH 'cd ~/asr-webhook/data/transcripts; python3 -c "
import json,glob
out=[]
for f in sorted(glob.glob(\"*.json\")):
    try: d=json.load(open(f))
    except Exception: continue
    out.append({k:d.get(k) for k in (\"callid\",\"type\",\"status\",\"phone\",\"telnum\",\"diversion\",\"group\",\"user\",\"start\",\"duration\")})
print(json.dumps(out,ensure_ascii=False))"' > $D/ad_calls_office.tmp && mv $D/ad_calls_office.tmp $D/ad_calls_office.json
# 2) контакты и заявки в CRM (только новые телефоны; заявки у известных контактов обновляет скрипт раз в сутки по --refresh)
sudo -u claude .venv/bin/python scripts/ad_funnel.py "$@" >> $D/ad_funnel.log 2>&1
# 3) склад
sudo -u claude .venv/bin/python scripts/warehouse_load_ads.py | $SSH "$PGL"
$SSH "$PGL" < scripts/warehouse_ads.sql
# 4) выгрузка для страницы (атомарно)
$SSH "$PGR -c \"select coalesce(json_agg(t order by started_at desc),'[]') from mart.ad_call_funnel t\"" > $D/channels.tmp
python3 -c "import json;json.load(open('$D/channels.tmp'))" && mv $D/channels.tmp $D/channels.json
$SSH "$PGR -c \"select json_build_object('items',(select coalesce(json_agg(c order by spend desc),'[]') from mart.avito_item_cost c),
  'account',(select coalesce(json_agg(a order by month,kind),'[]') from core.avito_account_spend a),
  'calls_month',(select coalesce(json_agg(m order by month),'[]') from (select to_char(call_time at time zone 'Europe/Moscow','YYYY-MM') as month, count(*) as calls, count(*) filter (where talk_sec>0) as talked from core.avito_call group by 1) m))\"" > $D/avito_cost.tmp
python3 -c "import json;json.load(open('$D/avito_cost.tmp'))" && mv $D/avito_cost.tmp $D/avito_cost.json
echo "каналы обновлены"
