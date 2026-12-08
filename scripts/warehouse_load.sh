#!/bin/bash
# Загрузка этапа 1 в склад данных на офисе: SQL-поток по ssh, одна транзакция.
set -euo pipefail
cd "$(dirname "$0")/.."
KEY=${WAREHOUSE_SSH_KEY:-/home/agent/.ssh/office_ed25519}
sudo -u claude .venv/bin/python scripts/warehouse_load.py | ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes user@192.168.0.235 \
  'export PGPASSWORD=$(grep -A2 "склад данных" ~/.secrets/credentials.md | grep loader | awk "{print \$NF}"); psql -h 127.0.0.1 -U loader -d warehouse -v ON_ERROR_STOP=1 -1 -q'
echo "загружено"
