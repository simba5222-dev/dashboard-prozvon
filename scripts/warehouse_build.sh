#!/bin/bash
# Этап 3: пересборка единых компаний и итогов в складе (после загрузок этапов 1-2).
set -euo pipefail
cd "$(dirname "$0")"
KEY=${WAREHOUSE_SSH_KEY:-/home/agent/.ssh/office_ed25519}
ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes user@192.168.0.235 \
  'export PGPASSWORD=$(grep -A2 "склад данных" ~/.secrets/credentials.md | grep loader | awk "{print \$NF}"); psql -h 127.0.0.1 -U loader -d warehouse -v ON_ERROR_STOP=1 -1 -q' < warehouse_build.sql
echo "компании собраны"
