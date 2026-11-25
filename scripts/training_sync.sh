#!/bin/bash
# Подтянуть записи для звонков страницы обучения (под agent, раз в 5 минут; ходит на офис по ssh).
#   1) история ВАТС за 2 дня -> data/vats_recent.json
#   2) под claude: длительность, запись и линия звонков в базе исправляются по этой истории
#   3) скачать записи рекламных входящих и входящих продажам (по ним заводятся заявки)
set -euo pipefail
cd /home/claude/dashboard
PY=.venv/bin/python
$PY scripts/vats_history_fetch.py --days 2 --out data/vats_recent.json
sudo -u claude $PY scripts/vats_repair_calls.py data/vats_recent.json --apply
$PY scripts/fetch_records.py --ads --days 2 --min-sec 15 | tail -1
$PY scripts/fetch_records.py --leads --days 2 --min-sec 15 | tail -1
