#!/bin/bash
# Приходы из группы «ЗАЛОГИ 2.0» → таблица zalogi_cash (ТОЛЬКО ЧТЕНИЕ группы); оттуда страница «Наличные → Привязка к сделкам» берёт новые операции.
# Читаем последние 3 дня (ответ менеджера приходит позже самого прихода). Сессия Telegram одна на всех: берём тот же замок, что и сторож чата с сисадмином.
# Запуск: таймер dashboard-zalogi-cash раз в 10 минут, под claude. Сбой — ненулевой код: его видит OnFailure-сообщение и утренняя диагностика.
set -euo pipefail
cd /home/claude/dashboard
SINCE=$(date -d '3 days ago' +%F)
FIRST=$(grep -oP '(?<=cash_since: str = Field\(default=")[0-9-]+' app/config.py || echo 2026-12-01)
[[ "$SINCE" < "$FIRST" ]] && SINCE=$FIRST        # раньше начальной даты не читаем
exec flock -w 120 /home/claude/telegram/tools/session.lock /home/claude/telegram/tools/.venv/bin/python scripts/load_zalogi_cash.py --since "$SINCE"
