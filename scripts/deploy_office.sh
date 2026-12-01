#!/bin/bash
# Выкладка кода «финансов» на офисный сервер (/home/user/finance). БЕЗОПАСНО: синхронизирует только app/, scripts/, tests/ и requirements*.txt.
# НИКОГДА не использовать rsync с --delete на весь каталог или с --delete-excluded: на офисе рядом с кодом лежат то, чего нет в проекте
# (.venv, data/ с базой, secrets.conf с токенами, certs/, logs/) — 01.12.2026 именно так всё это было стёрто и восстановлено вручную.
#   scripts/deploy_office.sh           — выложить
#   scripts/deploy_office.sh --dry     — показать, что изменится, ничего не меняя
set -euo pipefail
cd "$(dirname "$0")/.."
DRY=""; [ "${1:-}" = "--dry" ] && DRY="--dry-run --itemize-changes"
SSH="ssh -o BatchMode=yes"
EXC=(--exclude '__pycache__' --exclude '*.pyc' --exclude '.pytest_cache' --exclude 'contacts-recovery' --exclude 'sibiryakov-import' --exclude 'mail-audit' --exclude '_tmp_*')
for d in app scripts tests; do
  rsync -a --delete "${EXC[@]}" $DRY -e "$SSH" "$d/" "office:finance/$d/"
done
rsync -a $DRY -e "$SSH" requirements.txt requirements-dev.txt "office:finance/"
echo "выложено${DRY:+ (проба, без изменений)}: app, scripts, tests, requirements"
