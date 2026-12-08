#!/bin/bash
# Этап 2: деньги и 1С -> склад. Загрузчик лежит на офисе в ~/warehouse (вне каталога finance), читает finance.db на месте.
set -euo pipefail
cd "$(dirname "$0")"
KEY=${WAREHOUSE_SSH_KEY:-/home/agent/.ssh/office_ed25519}
SSH="ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes user@192.168.0.235"
$SSH 'mkdir -p ~/warehouse' && scp -q -i "$KEY" -o IdentitiesOnly=yes warehouse_load_finance.py user@192.168.0.235:warehouse/
$SSH 'export PGPASSWORD=$(grep -A2 "склад данных" ~/.secrets/credentials.md | grep loader | awk "{print \$NF}"); python3 ~/warehouse/warehouse_load_finance.py | psql -h 127.0.0.1 -U loader -d warehouse -v ON_ERROR_STOP=1 -1 -q'
echo "деньги загружены"
