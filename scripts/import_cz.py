"""Загрузка списка централизованных заказчиков (ЦЗ) из Excel в «УАТ-Тест».

    scripts/import_cz.py "/путь/Список ЦЗ.xlsx" [--apply]

Без --apply только показывает, что будет записано. Записи идут через ручку страницы /uat-test/api/register: те же проверки (дата — первое
число месяца, дубль запрещён) и запись в журнал. Соответствие колонок файла группам ЦЗ из ТЗ:
    «СПБ % по сделке»  -> М-СПБ;   «РОПы % по сделке» -> РОП-СПБ и РОП-МСК;   «МСК % по сделке» -> М-МСК.
«-» и пусто — для этой группы ставки нет (запись не создаётся: расчёт по такому менеджеру заблокируется и подскажет заполнить).
«Действует с» пусто — берём 2024-01-01 (самая ранняя дата в файле): ставка действует «давно». Персональные исключения — только безусловные
и действующие, они перечислены в EXCEPTIONS ниже; остальные из комментариев надо решать отдельно."""
import json
import re
import sys
from datetime import datetime
from urllib import request as rq

from openpyxl import load_workbook

URL = "http://127.0.0.1:8081/uat-test/api/register"
DEFAULT_START = "2024-01-01"
WHO = "Claude: импорт из файла «Список ЦЗ.xlsx»"
GROUPS = (("М-СПБ", 4), ("РОП-СПБ", 5), ("РОП-МСК", 5), ("М-МСК", 6))
# ИНН -> [(id менеджера в CRM, имя, ставка %, начало, пояснение)]
EXCEPTIONS = {
    "7814406725": [("8271", "Сибиряков Александр", 25.0, DEFAULT_START, "исключение из файла: Сибиряков 25%")],
    "7705098679": [("211", "Седалин Денис", 30.0, DEFAULT_START, "исключение из файла: Седалин 30%")],
    "6330037352": [("211", "Седалин Денис", 20.0, "2026-01-01", "исключение из файла: Седалин 20% с 2026 г.")],
}


def num(v):
    try:
        return round(float(v) * 100, 2)
    except (TypeError, ValueError):
        return None


def post(body):
    r = rq.Request(URL, data=json.dumps({**body, "kind": "cz", "who": WHO}).encode(), headers={"Content-Type": "application/json"})
    try:
        return json.load(rq.urlopen(r, timeout=30))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(getattr(e, "read", lambda: e)())[:200]}


def main():
    path, apply = sys.argv[1], "--apply" in sys.argv
    ws = load_workbook(path, data_only=True)["Список ЦЗ"]
    skipped, by_inn = [], {}
    for r in ws.iter_rows(min_row=2, values_only=True):
        n, name1c, full, inn = r[0], r[1], r[2], re.sub(r"\D", "", str(r[3] or ""))
        if not inn:
            skipped.append((n, name1c, "нет ИНН"))
            continue
        rates = {g: num(r[i]) for g, i in GROUPS}
        if not any(v for v in rates.values()):
            skipped.append((n, name1c, "ставок нет ни у одной группы"))
            continue
        start = r[7].strftime("%Y-%m-%d") if isinstance(r[7], datetime) else DEFAULT_START
        end = r[8].strftime("%Y-%m-%d") if isinstance(r[8], datetime) else None
        by_inn.setdefault(inn, []).append({"n": n, "name1c": name1c, "name": re.sub(r"\s+", " ", str(full or name1c)).strip(), "rates": rates,
                                          "start": start, "end": end, "comment": re.sub(r"\s+", " ", str(r[9] or "")).strip()})
    recs, repeats = [], {}
    for inn, rows in by_inn.items():
        rows.sort(key=lambda x: x["start"])
        for i, row in enumerate(rows):
            # окончание без следующего периода: ставка уже не действует, а у реестра окончания нет — такую запись не заводим
            if row["end"] and not any(o["start"] > row["start"] for o in rows):
                skipped.append((row["n"], row["name1c"], f"ставка действовала по {row['end']}, следующего периода в файле нет"))
                continue
            note = f"Список ЦЗ №{row['n']}: {row['name1c']}" + (f". {row['comment']}" if row["comment"] else "")
            for g, v in row["rates"].items():
                if v:
                    recs.append({"inn": inn, "name": row["name"][:80], "subj_type": "group", "subject": g, "rate": v, "start": row["start"], "note": note[:200]})
        if len(rows) > 1:
            repeats[inn] = [(x["n"], x["start"], x["end"]) for x in rows]
        for mid, mname, rate, st, why in EXCEPTIONS.get(inn, []):
            recs.append({"inn": inn, "name": rows[-1]["name"][:80], "subj_type": "user", "subject": mid, "rate": rate, "start": st,
                         "note": f"{why}. Список ЦЗ №{rows[-1]['n']}"[:200]})
    print(f"заказчиков (строк) в файле: {ws.max_row - 1}, уникальных ИНН: {len(by_inn)}, к загрузке записей: {len(recs)}, пропущено: {len(skipped)}")
    for x in skipped:
        print("  пропущено:", x)
    print("ИНН с несколькими периодами (номер строки, начало, окончание):")
    for k, v in repeats.items():
        print("  ", k, v)
    by = {}
    for x in recs:
        by[(x["subj_type"], x["subject"])] = by.get((x["subj_type"], x["subject"]), 0) + 1
    print("записей по группам/менеджерам:", by)
    if not apply:
        return
    ok = bad = 0
    for x in recs:
        res = post(x)
        if res.get("ok"):
            ok += 1
        else:
            bad += 1
            print("  не принято:", x["inn"], x["subject"], x["start"], res.get("error") or res)
    print(f"записано {ok}, не принято {bad}")


main()
