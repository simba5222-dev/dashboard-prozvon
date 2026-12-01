#!/usr/bin/env python
"""Шаг 2 плана звонков: пул контактов «работали, но не звонили 3+ месяца» и ABC по компаниям. Только чтение.

    .venv/bin/python -I scripts/call_plan_build.py --out /home/agent/mac/Documents/Пул-прозвона.xlsx

Вход: data/call_plan/deals.jsonl, company_contacts.json (скрипты call_plan_fetch*.py) и звонки из базы дашборда.
Правила (согласованы с владельцем 19.11.2026, пороги можно менять ключами):
- «работали» = у компании есть сделка на стадии «Работа завершена»;
- ABC по сумме завершённых сделок компании: A — первые 80% выручки, B — следующие 15%, C — остальное;
- в пул идут контакты компаний, у которых нет ни одного звонка (входящего или исходящего) на номера
  компании и её контактов за последние --quiet-days дней и нет сделок за этот срок;
- не берём контакты типа «исполнитель»/«кадры» и с пометкой «Не звонить».
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "call_plan"
DONE = {"Работа завершена", "Выполнена", "Период закрыт"}   # в CRM у «Период закрыт» ведущий пробел
LIVE = {"Работаем", "Запланирована", "Открыта", "Заявка создана", "Новый"}


def d10(p: str | None) -> str | None:
    d = re.sub(r"\D", "", str(p or ""))
    return d[-10:] if len(d) >= 10 else None


OWN = re.compile(r"тех(но)?[-\s]?ресурс", re.I)   # наша собственная компания — не клиент


def parse(s) -> datetime | None:
    if not s:
        return None
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return t if 2010 <= t.year <= datetime.now().year + 0 and t <= datetime.now(timezone.utc) + timedelta(days=1) else None   # «3201-12-31» и прочий мусор


def cz_inns() -> set[str]:
    """ИНН централизованных заказчиков (файл владельца «Список ЦЗ», data/cz_list.xlsx): им менеджер прозвона не звонит."""
    f = ROOT / "data" / "cz_list.xlsx"
    if not f.exists():
        return set()
    from openpyxl import load_workbook
    ws = load_workbook(f, data_only=True)["Список ЦЗ"]
    return {re.sub(r"\D", "", str(r[3])) for r in ws.iter_rows(min_row=2, values_only=True) if r[1] and re.sub(r"\D", "", str(r[3] or ""))}


def manual_excludes():
    """Ручной список «не звонить» (data/call_plan/exclude.json, правится скриптом call_plan_exclude.py)."""
    f = DATA / "exclude.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else []


def excluded_by_list(ci: dict, entries: list[dict]) -> str | None:
    inn = re.sub(r"\D", "", str(ci.get("inn") or ""))
    names = " | ".join(str(x or "") for x in (ci.get("name"), ci.get("full")))
    for e in entries:
        if inn and inn in {re.sub(r"\D", "", x) for x in e.get("inn") or []}:
            return e["label"]
        if any(re.search(rx, names, re.I) for rx in e.get("name_regex") or []):
            return e["label"]
    return None


def load(quiet_days: int):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=quiet_days)
    # 1. сделки по компаниям
    comp: dict[str, dict] = {}
    lines = [ln for f in sorted(DATA.glob("deals*.jsonl")) for ln in f.read_text(encoding="utf-8").splitlines()]
    seen_ids: set[str] = set()
    for line in lines:
        d = json.loads(line)
        if d["id"] in seen_ids:
            continue
        seen_ids.add(d["id"])
        cid = d.get("company_id")
        if not cid:
            continue
        c = comp.setdefault(cid, {"revenue": 0.0, "n": 0, "last": None, "first": None, "equip": Counter(),
                                  "addr": [], "recent": False, "active": False, "direct_contacts": set()})
        if d.get("contact_id"):
            c["direct_contacts"].add(d["contact_id"])
        stage = (d["stage"] or "").strip()
        made = parse(d.get("created"))
        # в работе — только живая стадия и свежая: сделки «Новый» 2023–2025 годов — зависшие, не в счёт
        if stage in LIVE and (stage != "Новый" or (made and made >= cutoff)):
            c["active"] = True
        if stage not in DONE:
            continue
        try:
            money = float(d.get("amount") or 0)
        except ValueError:
            money = 0.0
        when = parse(d.get("end")) or parse(d.get("start")) or parse(d.get("created"))
        c["revenue"] += money
        c["n"] += 1
        if when:
            c["last"] = max(c["last"], when) if c["last"] else when
            c["first"] = min(c["first"], when) if c["first"] else when
            if when >= cutoff:
                c["recent"] = True
        if d.get("equipment"):
            c["equip"][d["equipment"]] += 1
        if d.get("address") and d["address"] not in c["addr"]:
            c["addr"].append(d["address"])
    comp = {k: v for k, v in comp.items() if v["n"] > 0}
    # 2. ABC по выручке
    total = sum(v["revenue"] for v in comp.values()) or 1.0
    cum = 0.0
    for k, v in sorted(comp.items(), key=lambda kv: -kv[1]["revenue"]):
        cum += v["revenue"]
        v["abc"] = "A" if cum / total <= 0.80 else "B" if cum / total <= 0.95 else "C"
        v["share"] = v["revenue"] / total
    # 3. звонки: последний звонок на номер
    conn = sqlite3.connect(str(ROOT / "data" / "dashboard.db"))
    last_call: dict[str, datetime] = {}
    for ph, st in conn.execute("SELECT client_phone, started_at FROM calls WHERE client_phone IS NOT NULL"):
        k, t = d10(ph), parse(st)
        if k and t and (k not in last_call or t > last_call[k]):
            last_call[k] = t
    return now, cutoff, comp, last_call


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quiet-days", type=int, default=90)
    ap.add_argument("--out")
    ap.add_argument("--json", default=str(DATA / "pool.json"))
    ap.add_argument("--quota", default="30,20,10", help="сколько контактов A,B,C взять в список звонков")
    ap.add_argument("--validate", action="store_true", help="проверять каждого кандидата в Synergy (архив, статус «мусор», тип, «не звонить»); нужен запуск под claude")
    ap.add_argument("--reuse-top", action="store_true", help="не выбирать заново, взять data/call_plan/top.json (для сборки Excel)")
    ap.add_argument("--per-company", type=int, default=2, help="не больше контактов от одной компании")
    a = ap.parse_args()
    now, cutoff, comp, last_call = load(a.quiet_days)
    cc = json.loads((DATA / "company_contacts.json").read_text(encoding="utf-8"))
    print("типы контактов:", cc["types"])
    info = cc["companies"]
    stats = Counter()
    cz = cz_inns()
    manual = manual_excludes()
    pool, companies, email_only = [], [], []
    for cid, v in comp.items():
        ci = info.get(cid)
        if not ci:
            stats["компаний без карточки"] += 1
            continue
        if OWN.search(ci["name"] or "") or OWN.search(ci.get("full") or ""):
            stats["исключена своя компания"] += 1
            continue
        if re.sub(r"\D", "", str(ci["inn"] or "")) in cz:
            row_cz = True
        else:
            row_cz = False
        contacts = [c for c in ci["contacts"]]
        if not contacts and any(d10(p) for p in ci["phones"]):   # у компании нет карточек контактов, но есть общий телефон
            contacts = [{"id": "", "first": "", "last": "", "position": "", "phones": ci["phones"], "type": None, "freq": None, "next": None, "created": ""}]
        if not contacts:
            stats["компаний без контактов и без телефона"] += 1
        phones = {d10(p) for p in ci["phones"]} | {d10(p) for c in contacts for p in c["phones"]}
        phones.discard(None)
        calls = [last_call[p] for p in phones if p in last_call]
        lc = max(calls) if calls else None
        row = {"company_id": cid, "company": ci["name"] or ci.get("full") or f"(без названия, ИНН {ci['inn']})", "inn": ci["inn"], "abc": v["abc"], "revenue": round(v["revenue"]),
               "share": round(v["share"] * 100, 2), "deals": v["n"], "first": v["first"].date().isoformat() if v["first"] else "",
               "last_work": v["last"].date().isoformat() if v["last"] else "", "last_call": lc.date().isoformat() if lc else "",
               "equipment": ", ".join(f"{k} ({n})" for k, n in v["equip"].most_common(3)), "addresses": " | ".join(v["addr"][:3]),
               "contacts_n": len(contacts)}
        row["cz"] = "ЦЗ" if row_cz else ""
        companies.append(row)
        why_manual = excluded_by_list(ci, manual)
        if why_manual:
            row["cz"] = "не звонить"
            stats["исключено: ручной список «не звонить»"] += 1
            continue
        if row_cz:
            stats["исключено: централизованный заказчик (ЦЗ)"] += 1
            continue
        if v["active"]:
            stats["исключено: есть сделка в работе"] += 1
            continue
        if v["recent"]:
            stats[f"исключено: работали за последние {a.quiet_days} дн."] += 1
            continue
        if lc and lc >= cutoff:
            stats[f"исключено: звонок за последние {a.quiet_days} дн."] += 1
            continue
        good = []
        for c in contacts:
            t = (c["type"] or "").lower()
            if "исполн" in t or "кадр" in t:
                stats["контактов отброшено: исполнитель/кадры"] += 1
                continue
            if (c["freq"] and "не звонить" in str(c["freq"]).lower()):
                stats["контактов отброшено: не звонить"] += 1
                continue
            ph = [p for p in c["phones"] if d10(p)]
            if not ph:   # бывает, что номер вписан в имя или фамилию
                ph = [x for x in (c["first"], c["last"]) if x and d10(x) and len(re.sub(r"\D", "", x)) >= 10 and not re.search(r"[A-Za-zА-Яа-я]{2}", x)]
            if not ph:
                if c.get("emails"):
                    stats["контактов только с e-mail (звонить нельзя)"] += 1
                    email_only.append(dict(row, contact=" ".join(x for x in (c["first"], c["last"]) if x and "@" not in x) or "(без имени)",
                                           email=c["emails"][0], contact_id=c["id"]))
                else:
                    stats["контактов отброшено: нет ни телефона, ни e-mail"] += 1
                continue
            good.append((c, ph))
        if not good:
            stats["компаний в пуле нет: нет подходящих контактов"] += 1
            continue
        stats["компаний в пуле"] += 1
        for c, ph in good:
            pool.append(dict(row, contact_id=c["id"], contact=" ".join(x for x in (c["first"], c["last"]) if x and "неизвестн" not in x.lower() and not (d10(x) and not re.search(r"[A-Za-zА-Яа-я]{2}", x)) and "@" not in x) or "(без имени)",
                             position=c["position"] or "", phone=ph[0], contact_type=c["type"] or "", created=(c["created"] or "")[:10]))
    stats["контактов в пуле"] = len(pool)
    stats["компаний с завершёнными сделками"] = len(comp)
    print(json.dumps(dict(stats), ensure_ascii=False, indent=1))
    print("ABC по компаниям:", Counter(r["abc"] for r in companies))
    print("ABC в пуле (компаний):", Counter(r["abc"] for r in {x["company_id"]: x for x in pool}.values()))
    Path(a.json).write_text(json.dumps({"pool": pool, "companies": companies, "email_only": email_only, "stats": dict(stats)}, ensure_ascii=False), encoding="utf-8")
    if a.reuse_top:
        top = json.loads((DATA / "top.json").read_text(encoding="utf-8"))
    else:
        top = select_top(pool, [int(x) for x in a.quota.split(",")], a.per_company, make_validator() if a.validate else None)
    print("в списке на звонки:", len(top), "контактов,", len({r["company_id"] for r in top}), "компаний")
    Path(a.json).with_name("top.json").write_text(json.dumps(top, ensure_ascii=False), encoding="utf-8")
    if a.out:
        write_excel(a.out, pool, companies, stats, top, email_only)
        print("записан", a.out)
    return 0


def make_validator():
    """Проверка кандидата по живой карточке Synergy. Результат кэшируется на диск (повторные запуски дёшевы)."""
    sys.path.insert(0, str(ROOT))
    from app import collector as co
    from app.config import get_settings
    st = get_settings()
    cl = co.SynergyClient(base_url=st.synergy_url, token=st.synergy_api_token)
    cache_f = DATA / "valid_cache.json"
    cache: dict[str, str] = json.loads(cache_f.read_text(encoding="utf-8")) if cache_f.exists() else {}
    bad_status = ("удален", "мусор")

    def check(cid: str) -> str:
        d = cl.get(f"contacts/{cid}", include="status,contact-type")
        a = d["data"]["attributes"]
        inc = {(i["type"], i["id"]): i["attributes"] for i in d.get("included", [])}
        def nm(rel):
            x = (d["data"]["relationships"].get(rel, {}).get("data") or None)
            at = inc.get((x["type"], x["id"]), {}) if x else {}
            return str(at.get("name") or "").lower()
        if a.get("archived-at") or a.get("discarded-at"):
            return "архивный"
        if any(w in nm("status") for w in bad_status):
            return "статус: удаление/мусор"
        t = nm("contact-type")
        if "исполн" in t and "заказчик" not in t or "кадр" in t:
            return "тип: " + t
        f = (a.get("customs") or {}).get("custom-30781")
        if "не звонить" in str(f).lower():
            return "звонить реже: не звонить"
        return "ok"

    def is_valid(r: dict) -> bool:
        cid = str(r["contact_id"])
        if not cid:
            return False
        if cid not in cache:
            try:
                cache[cid] = check(cid)
            except Exception as exc:  # noqa: BLE001 — не смогли проверить: не берём
                return False
            cache_f.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        return cache[cid] == "ok"
    return is_valid


def select_top(pool: list[dict], quota: list[int], per_company: int, is_valid=None) -> list[dict]:
    """quota — число КОНТАКТОВ в категориях A,B,C. Компании по убыванию выручки; от компании до per_company контактов,
    сначала с именем и должностью. Один телефон — один раз (в CRM бывают дубли компаний). Чего не хватило в категории,
    переходит в следующую: сделано, чтобы список не получился короче 60."""
    by_company: dict[str, list[dict]] = defaultdict(list)
    for r in pool:
        by_company[r["company_id"]].append(r)
    out: list[dict] = []
    seen_phones: set[str] = set()
    carry = 0
    for cat, n in zip("ABC", quota):
        n += carry
        comps = sorted((v for v in by_company.values() if v[0]["abc"] == cat), key=lambda v: -v[0]["revenue"])
        got = 0
        for v in comps:
            if got >= n:
                break
            v = sorted(v, key=lambda r: (r["contact"] == "(без имени)", not r["position"]))
            take = 0
            for r in v:
                k = d10(r["phone"])
                if k in seen_phones or take >= per_company or got >= n:
                    continue
                if is_valid and not is_valid(r):   # архивный, «мусор», исполнитель, «не звонить» — берём следующего
                    continue
                seen_phones.add(k)
                out.append(r)
                take += 1
                got += 1
        carry = n - got
    return out


def write_excel(path: str, pool: list[dict], companies: list[dict], stats: Counter, top: list[dict] | None = None, email_only: list[dict] | None = None) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    F, FB = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True)

    def sheet(ws, headers, rows, widths):
        ws.append([h for h, _ in headers])
        for r in rows:
            ws.append([r.get(k, "") for _, k in headers])
        for c in ws[1]:
            c.font, c.fill = FB, PatternFill("solid", fgColor="DDE6F0")
        for row in ws.iter_rows(min_row=2):
            for c in row:
                c.font, c.alignment = F, Alignment(vertical="top", wrap_text=True)
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

    ws = wb.active
    ws.title = "Сводка"
    for k, v in stats.items():
        ws.append([k, v])
    ws.append([])
    ws.append(["ABC по компаниям (все с завершёнными сделками)", ""])
    cnt, rev = Counter(r["abc"] for r in companies), defaultdict(float)
    for r in companies:
        rev[r["abc"]] += r["revenue"]
    for k in "ABC":
        ws.append([f"  категория {k}: компаний / выручка, ₽", f"{cnt[k]} / {round(rev[k]):,}".replace(",", " ")])
    for row in ws.iter_rows():
        for c in row:
            c.font = F
    ws.column_dimensions["A"].width = 62
    ws.column_dimensions["B"].width = 26
    h = [("ABC", "abc"), ("ЦЗ", "cz"), ("Компания", "company"), ("ИНН", "inn"), ("Выручка, ₽", "revenue"), ("Доля выручки, %", "share"),
         ("Сделок", "deals"), ("Первая работа", "first"), ("Последняя работа", "last_work"), ("Последний звонок", "last_call"),
         ("Техника", "equipment"), ("Объекты (адреса)", "addresses")]
    sheet(wb.create_sheet("Пул контактов"),
          [("Контакт", "contact"), ("Должность", "position"), ("Телефон", "phone"), ("ID контакта", "contact_id")] + h,
          sorted(pool, key=lambda r: ("ABC".index(r["abc"]), -r["revenue"])), [22, 18, 16, 11, 5, 6, 28, 14, 14, 9, 8, 12, 12, 12, 30, 40])
    if top:
        sheet(wb.create_sheet("Список на звонки"),
              [("№", "n"), ("Контакт", "contact"), ("Должность", "position"), ("Телефон", "phone")] + h,
              [dict(r, n=i) for i, r in enumerate(top, 1)], [4, 22, 18, 16, 5, 6, 28, 14, 14, 9, 8, 12, 12, 12, 30, 40])
    sf = DATA / "sheets.json"
    if top and sf.exists():
        sh = json.loads(sf.read_text(encoding="utf-8"))
        rows = []
        for i, r in enumerate(top, 1):
            x = sh.get(f"{r['company_id']}:{r['contact_id']}:{r['phone']}")
            if not x:
                continue
            rows.append({"n": i, "abc": r["abc"], "company": r["company"], "contact": r["contact"], "phone": r["phone"],
                         "why": x.get("why", ""), "history": x.get("history", ""), "opener": x.get("opener", ""),
                         "questions": "\n".join(f"{j}. {q}" for j, q in enumerate(x.get("questions") or [], 1)),
                         "offer": x.get("offer", ""), "if_no": x.get("if_no", ""), "goal": x.get("goal", ""), "caution": x.get("caution", "")})
        sheet(wb.create_sheet("Шпаргалки"),
              [("№", "n"), ("ABC", "abc"), ("Компания", "company"), ("Контакт", "contact"), ("Телефон", "phone"),
               ("Почему важен", "why"), ("История", "history"), ("Как начать", "opener"), ("Вопросы", "questions"),
               ("Что предложить", "offer"), ("Если «не нужно»", "if_no"), ("Цель звонка", "goal"), ("Учесть", "caution")],
              rows, [4, 5, 26, 18, 15, 34, 48, 42, 48, 34, 40, 34, 40])
    if email_only:
        sheet(wb.create_sheet("Только e-mail"),
              [("Контакт", "contact"), ("E-mail", "email")] + h,
              sorted(email_only, key=lambda r: ("ABC".index(r["abc"]), -r["revenue"])), [22, 32, 5, 6, 28, 14, 14, 9, 8, 12, 12, 12, 30, 40])
    sheet(wb.create_sheet("ABC компаний"), h + [("Контактов", "contacts_n")],
          sorted(companies, key=lambda r: -r["revenue"]), [5, 6, 28, 14, 14, 9, 8, 12, 12, 12, 30, 40, 9])
    wb.save(path)


if __name__ == "__main__":
    raise SystemExit(main())
