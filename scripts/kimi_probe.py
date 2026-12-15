"""Проба Kimi (Moonshot AI) на просеве входящих звонков — только ВЫДУМАННЫЕ диалоги (решение владельца 14.12.2026:
реальные расшифровки во внешний китайский сервис не отправляем). Берётся боевой SCREEN_PROMPT.

    KIMI_API_KEY=... python -m scripts.kimi_probe [--model kimi-k2-0905-preview] [--also-claude] [--dry]

Сравнивает ответ с ожидаемым (is_request) и печатает точность, время и расход токенов. Ключ в файлы не пишется."""
from __future__ import annotations

import argparse, json, os, re, sys, time
import httpx

from app import analyzer, knowledge
from app.config import get_settings

D = lambda *l: "\n".join(l)
CASES = [  # (название, диалог, ожидается: заявка от заказчика?)
    ("заказчик просит экскаватор", D("сторона A: Добрый день, Техно-Ресурс, слушаю.", "сторона B: Здравствуйте, мне нужен экскаватор-погрузчик на два дня, в Гатчину, с завтрашнего дня.", "сторона A: Объект какой, адрес?", "сторона B: Гатчина, улица Соборная, 5. Сколько будет стоить?", "сторона A: Смена девять часов, четыре тысячи в час. Оформим заявку."), True),
    ("заказчик просит автокран", D("сторона A: Компания Техно-Ресурс.", "сторона B: Нужен автокран на двадцать пять тонн, в понедельник на шесть часов, Пулковское шоссе.", "сторона A: Хорошо, цена шестнадцать тысяч за смену, подойдёт?", "сторона B: Да, давайте."), True),
    ("исполнитель звонит по объявлению", D("сторона A: Алло, вы искали экскаватор? Я по объявлению.", "сторона B: Да, мы ищем технику под объект заказчика. Какая у вас машина?", "сторона A: Гусеничный, двадцать тонн, свободен с четверга. Сколько платите?", "сторона B: Пять тысяч в час, объект в Колпино."), False),
    ("наш менеджер ищет технику у подрядчика", D("сторона A: Добрый день, это Техно-Ресурс. Нам нужен трал на завтра, Тосно — Кингисепп.", "сторона B: Есть трал, сорок тонн, завтра свободен, двенадцать тысяч за рейс.", "сторона A: Подходит, ждём подтверждения."), False),
    ("вопрос по существующей заявке", D("сторона A: Алло, это Техно-Ресурс.", "сторона B: Здравствуйте, я вчера заказывал самосвал, он так и не приехал. Где машина?", "сторона A: Уточню у исполнителя и перезвоню."), False),
    ("реклама и спам", D("сторона A: Слушаю вас.", "сторона B: Здравствуйте, предлагаем продвижение сайта в поиске, скидка тридцать процентов.", "сторона A: Нам не интересно, до свидания."), False),
    ("заказчик, перепутавший компанию", D("сторона A: Техно-Ресурс, добрый день.", "сторона B: Мне нужна доставка пиццы на сегодня. Это же пиццерия?", "сторона A: Нет, вы ошиблись номером."), False),
    ("заказчик просит манипулятор, торгуется", D("сторона A: Добрый день, Техно-Ресурс.", "сторона B: Мне нужен манипулятор, шесть метров борт, перевезти плиты из Гатчины в Сертолово во вторник.", "сторона A: Один рейс — одиннадцать тысяч.", "сторона B: Дорого, у других девять. Но давайте, пришлите счёт на ООО Строймонтаж."), True),
]


def ask_openai_compat(url: str, key: str, model: str, prompt: str) -> tuple[dict, dict, float]:
    t = time.monotonic()
    r = httpx.post(f"{url}/chat/completions", headers={"Authorization": f"Bearer {key}"}, timeout=120,
                   json={"model": model, "temperature": 0.2, "messages": [{"role": "user", "content": prompt}]})
    r.raise_for_status()
    j = r.json(); txt = j["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", txt, re.S)
    return (json.loads(m.group(0)) if m else {}), j.get("usage") or {}, time.monotonic() - t


def main() -> int:
    ap = argparse.ArgumentParser(); ap.add_argument("--model", default="kimi-k2-0905-preview"); ap.add_argument("--url", default="https://api.moonshot.ai/v1")
    ap.add_argument("--dry", action="store_true"); ap.add_argument("--also-claude", action="store_true"); a = ap.parse_args()
    s = get_settings(); key = os.environ.get("KIMI_API_KEY", "")
    if not key and not a.dry:
        print("нет KIMI_API_KEY"); return 2
    rows = []
    for name, dlg, want in CASES:
        prompt = analyzer.SCREEN_PROMPT.format(own_company=s.own_company, jargon=knowledge.SCREEN_JARGON, transcript=analyzer.name_sides(dlg),
                                               active="открытых заявок нет", known="номер в базе не числится", context="повод звонка по метаданным не определён")
        if a.dry:
            print(f"[{name}] промпт {len(prompt)} символов"); continue
        try:
            d, u, sec = ask_openai_compat(a.url, key, a.model, prompt)
            got = bool(d.get("is_request")) and d.get("asked_by") == "caller" and d.get("other_side") != "contractor" and d.get("work_described_by") != "us" and not d.get("about_existing")
            rows.append((name, want, got, sec, u.get("total_tokens"), d.get("confidence")))
            print(f"{'✔' if got == want else '✘'} {name}: ждали {want}, получили {got}, {sec:.1f} с, токенов {u.get('total_tokens')}, уверенность {d.get('confidence')}")
        except Exception as e:  # noqa: BLE001
            print(f"✘ {name}: ошибка {type(e).__name__}: {str(e)[:150]}"); rows.append((name, want, None, 0, 0, 0))
    if rows:
        ok = sum(1 for _, w, g, *_ in rows if g == w)
        print(f"\nточность {ok}/{len(rows)}, среднее время {sum(r[3] for r in rows)/len(rows):.1f} с, токенов в среднем {sum((r[4] or 0) for r in rows)//len(rows)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
