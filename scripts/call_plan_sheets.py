#!/usr/bin/env python
"""Шпаргалки к звонкам: по каждому контакту из data/call_plan/top.json — что говорить Михаилу.

    sudo -u claude .venv/bin/python scripts/call_plan_sheets.py            все (кроме уже готовых)
    sudo -u claude .venv/bin/python scripts/call_plan_sheets.py --redo --limit 3

Данные — только история сделок компании из CRM (deals*.jsonl) и последний звонок; модель ничего не добавляет от себя.
Результат — data/call_plan/sheets.json (ключ — id контакта и компании). Платно: один вызов Claude на контакт.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.analyzer import спросить_claude_с_кэшем  # noqa: E402
from app.config import get_settings  # noqa: E402

DATA = ROOT / "data" / "call_plan"
DONE = {"Работа завершена", "Выполнена", "Период закрыт"}

STATIC = """Ты — помощник руководителя отдела продаж компании «Техно-Ресурс» (аренда спецтехники, Санкт-Петербург и область).
Менеджер Михаил звонит НЕ в холодную: это бывшие клиенты, и сам человек, которому он звонит, раньше лично заказывал у нас
технику. Они уже знают компанию и его самого. Задача звонка: поддержать связь, узнать, какие у клиента есть или
планируются объекты и какая техника понадобится, договориться о конкретном дне следующего контакта, а при крупном
объекте или нестандартной просьбе подключить руководителя. Подготовь шпаргалку ТОЛЬКО по данным ниже.

Тон: как со знакомым клиентом, уважительно и по-деловому, без «рекламной» презентации. НЕ представляй компанию как незнакомую
(«компания Техно-Ресурс, аренда спецтехники» не нужно), НЕ спрашивай «с кем я говорю» и «кто у вас решает вопрос аренды»:
человек сам заказывал, он и есть клиент. Можно уточнить, нет ли у него коллег, которым тоже нужна техника.

Жёсткие правила:
- ничего не выдумывай: ни проектов, ни фамилий, ни выводов о клиенте, которых нет в данных;
- не называй цены и не обещай наличие техники;
- обращайся к человеку по имени (имя в данных); если имени нет — без имени, просто «здравствуйте»;
- опирайся на технику и объекты из истории: что брали, когда, где; если данных нет, так и скажи;
- не говори «вы заказывали ЛИЧНО такую-то технику в такую-то дату», если этого нет в данных: говори «мы работали», «мы вам привозили»;
- писать коротко, по-русски, без канцелярита, фразы для разговора — живые, от лица Михаила.

ОБЪЁМ — ГЛАВНОЕ. Менеджер читает это за 10 секунд перед звонком, поэтому жёсткие лимиты на длину (в знаках, считая пробелы):
why — до 70; history — до 130; opener — до 170; каждый вопрос — до 80; offer — до 90; if_no — до 130; goal — до 80; caution — до 120
или пусто. Без вводных слов и вежливых оборотов в справочных полях, без повторов одного факта в разных полях, без пересказа очевидного.

Верни только JSON:
{
 "why": "почему звонок нужен, 1 строка (сколько лет работали и как давно)",
 "history": "2-3 строки: что брали, на каких объектах, когда последний раз — строго по данным",
 "opener": "первая фраза Михаила: по-свойски, по имени, с напоминанием о последней работе и вопросом, как дела; без представления компании",
 "questions": ["вопрос про текущие/планируемые объекты и технику", "вопрос про прошлую работу: всё ли было хорошо, что можно улучшить", "вопрос, нет ли у него коллег или других объектов, где тоже нужна техника"],
 "offer": "что можно предложить по истории (какую технику и зачем), без цен",
 "if_no": "как мягко ответить на «сейчас не нужно» и договориться о конкретном дне следующего звонка (спроси, когда у него обычно начинается сезон или следующий объект)",
 "goal": "цель звонка одной строкой, измеримая: что должно быть записано после разговора",
 "caution": "что учесть (давно не работали, контакт без имени, дубль компании, при крупном объекте подключить руководителя); пусто, если нечего"
}"""


STATIC_MGR = STATIC.replace(
    "- не говори «вы заказывали ЛИЧНО такую-то технику в такую-то дату», если этого нет в данных: говори «мы работали», «мы вам привозили»;\n",
    "- не говори «вы заказывали ЛИЧНО такую-то технику в такую-то дату», если этого нет в данных: говори «мы работали», «мы вам привозили»;\n"
    "- в данных нет денег и объёма сделок, и ты их не знаешь: не называй и не оценивай суммы, не пиши «крупный клиент», «категория» и подобное;\n")


def history_by_company() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    seen: set[str] = set()
    for f in sorted(DATA.glob("deals*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            d = json.loads(line)
            if d["id"] in seen or not d.get("company_id") or (d["stage"] or "").strip() not in DONE:
                continue
            seen.add(d["id"])
            out[d["company_id"]].append(d)
    return out


def digest(row: dict, deals: list[dict]) -> str:
    def when(d):
        for k in ("end", "start", "created"):
            if d.get(k):
                try:
                    t = datetime.fromisoformat(str(d[k]).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if 2010 <= t.year <= 2026:
                    return t
        return None
    dated = sorted(((when(d), d) for d in deals if when(d)), key=lambda x: x[0])
    equip = Counter(d["equipment"] for d in deals if d.get("equipment"))
    years = Counter(t.year for t, _ in dated)
    addrs = Counter(d["address"].strip() for d in deals if d.get("address"))
    lines = [
        f"Компания: {row['company']} (ИНН {row['inn'] or 'нет'}); категория {row['abc']} по выручке; доля выручки компании в общей {row['share']}%.",
        f"Контакт: {row['contact']}; должность: {row['position'] or 'не указана'}; телефон {row['phone']}"
        + ("; это общий номер компании, личного контакта в CRM нет" if row["contact"] == "(без имени)" else ""),
        f"Завершённых сделок за всё время: {len(deals)}, сумма {row['revenue']:,} ₽".replace(",", " "),
        f"Первая работа: {row['first'] or '—'}; последняя: {row['last_work'] or '—'}; последний звонок нашей базы: {row['last_call'] or 'нет с 10.08.2026'}",
        "Сделок по годам: " + (", ".join(f"{y}: {n}" for y, n in sorted(years.items())) or "дат нет"),
        "Техника в сделках: " + (", ".join(f"{k} ({n})" for k, n in equip.most_common(5)) or "в CRM не указана"),
        "Частые адреса объектов: " + (" | ".join(f"{a} ({n})" for a, n in addrs.most_common(4)) or "не указаны"),
        "Последние 3 сделки: " + "; ".join(
            f"{t:%d.%m.%Y} — {d.get('equipment') or 'техника не указана'}, {d.get('address') or 'адрес не указан'}, {float(d.get('amount') or 0):,.0f} ₽".replace(",", " ")
            for t, d in dated[-3:]) if dated else "Последние сделки: дат нет",
    ]
    return "\n".join(lines)


def digest_mgr(row: dict, deals: list[dict]) -> str:
    """То же, что digest, но без денег, категории ABC, доли выручки и числа сделок: это видит менеджер."""
    def when(d):
        for k in ("end", "start", "created"):
            if d.get(k):
                try:
                    t = datetime.fromisoformat(str(d[k]).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if 2010 <= t.year <= 2026:
                    return t
        return None
    dated = sorted(((when(d), d) for d in deals if when(d)), key=lambda x: x[0])
    equip = Counter(d["equipment"] for d in deals if d.get("equipment"))
    addrs = Counter(d["address"].strip() for d in deals if d.get("address"))
    years = sorted({t.year for t, _ in dated})
    return "\n".join([
        f"Компания: {row['company']}.",
        f"Контакт: {row['contact']}; должность: {row['position'] or 'не указана'}; телефон {row['phone']}"
        + ("; это общий номер компании, личного контакта в CRM нет" if row["contact"] == "(без имени)" else ""),
        f"Работали с {row['first'] or '—'} по {row['last_work'] or '—'}; по годам: {', '.join(map(str, years)) or 'дат нет'}",
        "Чаще всего брали (от частого к редкому): " + (", ".join(k for k, _ in equip.most_common(5)) or "в CRM техника не указана"),
        "Адреса объектов: " + (" | ".join(a for a, _ in addrs.most_common(4)) or "не указаны"),
        "Последние сделки: " + ("; ".join(f"{t:%d.%m.%Y} — {d.get('equipment') or 'техника не указана'}, {d.get('address') or 'адрес не указан'}"
                                          for t, d in dated[-3:]) if dated else "дат нет"),
    ])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manager", action="store_true", help="версия для менеджера: без денег и категорий → sheets_mgr.json")
    ap.add_argument("--redo", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--top", help="другой список контактов (по умолчанию data/call_plan/top.json), например для Кудрина")
    ap.add_argument("--out", help="куда писать шпаргалки (по умолчанию sheets.json / sheets_mgr.json)")
    ap.add_argument("--name", default="Михаил", help="имя менеджера в текстах шпаргалки (в падеже именительном), по умолчанию Михаил")
    args = ap.parse_args()
    s = get_settings()
    top = json.loads((Path(args.top) if args.top else DATA / "top.json").read_text(encoding="utf-8"))
    if args.limit:
        top = top[: args.limit]
    out_f = Path(args.out) if args.out else DATA / ("sheets_mgr.json" if args.manager else "sheets.json")
    sheets = json.loads(out_f.read_text(encoding="utf-8")) if out_f.exists() else {}
    hist = history_by_company()

    def one(row: dict):
        key = f"{row['company_id']}:{row['contact_id']}:{row['phone']}"
        if key in sheets and not args.redo:
            return key, sheets[key]
        static = STATIC_MGR if args.manager else STATIC
        if args.name != "Михаил":      # тексты написаны от лица Михаила; для другого менеджера меняем имя (с падежом)
            stem = {"Иван": ("Ивана", "Ивану", "Иваном")}.get(args.name)
            for old, new in (("Михаила", stem[0] if stem else args.name), ("Михаилу", stem[1] if stem else args.name), ("Михаилом", stem[2] if stem else args.name), ("Михаил", args.name)):
                static = static.replace(old, new)
        res = спросить_claude_с_кэшем(static,
                                      (digest_mgr if args.manager else digest)(row, hist.get(row["company_id"], [])), api_key=s.anthropic_api_key,
                                      model=s.anthropic_model, kind="план-шпаргалка", max_tokens=1500)
        return key, res

    with ThreadPoolExecutor(max_workers=4) as ex:
        for key, res in ex.map(one, top):
            if isinstance(res, dict):
                sheets[key] = res
            else:
                print("нет ответа:", key)
            out_f.write_text(json.dumps(sheets, ensure_ascii=False), encoding="utf-8")
    print("готово шпаргалок:", len(sheets), "из", len(top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
