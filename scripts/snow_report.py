"""Анализ «снег»: кто за 5 лет обращался за уборкой территории, МТЗ, КДМ и вывозом снега → Excel (ТОЛЬКО ЧТЕНИЕ, CRM не меняется).

    sudo -u claude .venv/bin/python scripts/snow_report.py /tmp/uat1c/Снег.xlsx

Вход: data/snow/orders.jsonl и deals.jsonl (их делает snow_fetch.py) и локальная база звонков (только чтение).
Правила отбора записи (заявка или сделка) — в блоке RULES ниже; для каждой записи в Excel указано, ПО ЧЕМУ она отобрана и ГДЕ найдено слово.
"""
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parent.parent
SNOW = ROOT / "data" / "snow"
TODAY = date.today()
CUT = TODAY - timedelta(days=5 * 365 + 2)
HISTORY_LOAD = ("2026-10-16", "2026-10-18")      # у старых сделок «дата создания» = загрузка истории, настоящая дата в полях работ

# ───────────────────────── правила отбора ─────────────────────────
RULES = [
    ("МТЗ", re.compile(r"(?<![а-яa-z0-9])мтз(?![а-яa-z])|мтз-?\d{2,4}|беларус\w*\s*(82|92|1221|1523)|трактор\w*\s+(с\s+)?(щ[её]тк|отвал)", re.I)),
    ("КДМ", re.compile(r"(?<![а-яa-z0-9])кдм(?![а-яa-z])|комбинированн\w*\s+дорожн\w*\s+машин", re.I)),
    ("Вывоз снега", re.compile(r"вывоз\w*\s+(снег|снеж)|вывез\w*\s+снег|снегосвал|снегоотвал|полигон\w*\s+(для\s+)?снег|(самосвал|вывоз)\w*[^.]{0,40}снег", re.I)),
    ("Уборка снега", re.compile(r"снег(?!ир)|снеж(?!ан|ин|к[аи]\b)|наледь|гололед|гололёд|посыпк\w*\s+(дорог|территор|песк|соль)|пескосол|противогололед|расчистк\w*\s+(\w+\s+){0,2}(снег|наледь)|снегоуборочн|снегопогруз|снегоплав", re.I)),
    ("Уборка территории", re.compile(r"уборк\w*\s+(\w+\s+)?(территори|двор|парков|площад|дорог|улиц)|механизированн\w*\s+уборк|подметан|поливомоечн|подметально-?уборочн", re.I)),
]
TRANSPORT_FORCE = {"КДМ": "КДМ", "МТЗ с щеткой": "МТЗ"}      # тип техники из справочника CRM отбирает запись сам по себе
STRONG_KEYS = {"279", "18621", "255", "269", "274", "77", "29058", "26751", "28642"}   # поля заявки/сделки с сутью работ
WEAK_KEYS = {"30609", "30599", "30601", "30600"}                                       # выжимка и расшифровка звонка (слабее)
DONE_STAGES = ("работа завершена", "выполнена", "период закрыт", "сделка", "закрыта")
LOST_WORDS = ("провал", "отказ", "потерян", "не реализ", "проиграна", "мусор", "дубль", "спам")


def d10(s) -> str | None:
    x = re.sub(r"\D", "", str(s or ""))
    if len(x) >= 10:
        x = x[-10:]
        return x if x[0] == "9" or len(x) == 10 else None
    return None


def clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


PLACEHOLDER = {"неизвестный контакт", "неизвестный", "без имени", "клиент", "-", "—"}


def real_name(s) -> str:
    s = clean(s)
    return "" if s.lower() in PLACEHOLDER else s


def fmt_phone(p10: str) -> str:
    return f"+7{p10}"


def parse_dt(s) -> date | None:
    try:
        return datetime.fromisoformat(str(s)[:19]).date()
    except (ValueError, TypeError):
        return None


def season(d: date | None) -> str:
    if not d:
        return "дата неизвестна"
    if d.month >= 10:
        return f"{d.year}/{str(d.year + 1)[2:]}"
    if d.month <= 4:
        return f"{d.year - 1}/{str(d.year)[2:]}"
    return f"лето {d.year}"


def load(kind: str) -> dict[str, dict]:
    out = {}
    p = SNOW / f"{kind}.jsonl"
    if p.exists():
        for line in open(p, encoding="utf-8"):
            r = json.loads(line)
            out[r["id"]] = r
    return out


def flat(v) -> str:
    if isinstance(v, list):
        return "; ".join(flat(x) for x in v)
    return re.sub(r"<[^>]+>", " ", str(v or "")).replace("&nbsp;", " ")


def texts(r: dict) -> tuple[str, str]:
    strong = [r.get("name"), r.get("description"), r.get("note"), r.get("comment"), r.get("comments"), r.get("loss-comment"), r.get("transport")]
    weak = []
    for k, v in (r.get("customs") or {}).items():
        n = k.split("-")[1]
        if n in STRONG_KEYS:
            strong.append(v)
        elif n in WEAK_KEYS:
            weak.append(v)
    return " | ".join(flat(x) for x in strong if x), " | ".join(flat(x) for x in weak if x)


def classify(r: dict) -> dict | None:
    s, w = texts(r)
    cats, where, hits = [], set(), []
    tf = TRANSPORT_FORCE.get(r.get("transport") or "")
    if tf:
        cats.append(tf)
        where.add("тип техники")
    for name, rx in RULES:
        m = rx.search(s)
        if m:
            if name not in cats:
                cats.append(name)
            where.add("текст заявки/сделки")
            hits.append(s[max(0, m.start() - 40): m.end() + 60].replace("\n", " "))
        elif rx.search(w):
            if name not in cats:
                cats.append(name)
            where.add("разбор звонка")
            m2 = rx.search(w)
            hits.append(w[max(0, m2.start() - 40): m2.end() + 60].replace("\n", " "))
    if not cats:
        return None
    return {"cats": cats, "where": sorted(where), "hit": hits[0] if hits else "", "strong": bool(where & {"тип техники", "текст заявки/сделки"})}


def rec_date(r: dict) -> date | None:
    if r["kind"] == "deals":
        cu = r.get("customs") or {}
        for k in ("custom-11912", "custom-11913", "custom-812"):
            d = parse_dt(cu.get(k))
            if d:
                return d
        c = (r.get("created-at") or "")[:10]
        return None if HISTORY_LOAD[0] <= c < HISTORY_LOAD[1] else parse_dt(c)
    return parse_dt(r.get("created-at"))


def phones_of(r: dict) -> list[str]:
    ps = []
    c = r.get("contact") or {}
    for x in c.get("phones") or []:
        ps.append(d10(x))
    cu = r.get("customs") or {}
    ps.append(d10(cu.get("custom-276")))
    ps.append(d10(r.get("name")) if re.fullmatch(r"[+\d\s()\-]{10,}", str(r.get("name") or "")) else None)
    ps.append(d10(r.get("contact-phone")))
    return [p for p in dict.fromkeys(ps) if p]


# ───────────────────────── объединение записей в «человека» ─────────────────────────
class UF:
    def __init__(self):
        self.p = {}

    def f(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def u(self, a, b):
        self.p[self.f(a)] = self.f(b)


def amount_of(r: dict) -> float:
    for v in (r.get("amount"), (r.get("customs") or {}).get("custom-11983")):
        try:
            if float(v) > 0:
                return float(v)
        except (TypeError, ValueError):
            pass
    return 0.0


def stage_kind(stage: str | None) -> str:
    s = (stage or "").lower()
    if any(w in s for w in LOST_WORDS):
        return "потеряна"
    if any(w in s for w in DONE_STAGES):
        return "завершена"
    return "в работе"


def main(out_path: str):
    orders, deals = load("orders"), load("deals")
    rows_all = []
    for r in list(orders.values()) + list(deals.values()):
        d = rec_date(r)
        r["_date"] = d
        r["_phones"] = phones_of(r)
        if d is None or d >= CUT:
            rows_all.append(r)
    print(f"заявок {len(orders)}, сделок {len(deals)}, в окне 5 лет (или без даты) {len(rows_all)}")

    phone_contacts = defaultdict(set)
    for r in rows_all:
        if r.get("contact"):
            for p in r["_phones"]:
                phone_contacts[p].add(r["contact"]["id"])
    shared = {p for p, cs in phone_contacts.items() if len(cs) > 3}          # диспетчерские и общие номера: по ним людей не склеиваем
    print("общих номеров (не склеивают контакты):", len(shared))
    uf = UF()
    for r in rows_all:
        toks = []
        c = r.get("contact")
        if c:
            toks.append("c" + c["id"])
        toks += ["p" + p for p in r["_phones"] if p not in shared]
        r["_toks"] = toks
        for t in toks[1:]:
            uf.u(toks[0], t)
        if not toks and r.get("company"):
            r["_toks"] = ["k" + r["company"]["id"]]
        elif not toks:
            r["_toks"] = ["o" + r["kind"][0] + r["id"]]
    for r in rows_all:
        r["_pid"] = uf.f(r["_toks"][0])

    snow = []
    for r in rows_all:
        cl = classify(r)
        if cl:
            r["_cl"] = cl
            snow.append(r)
    print("отобрано по снегу:", len(snow), "(заявок", sum(1 for r in snow if r["kind"] == "orders"), ", сделок", sum(1 for r in snow if r["kind"] == "deals"), ")")

    snow_pids = {r["_pid"] for r in snow}
    by_pid = defaultdict(list)
    for r in rows_all:
        if r["_pid"] in snow_pids:
            by_pid[r["_pid"]].append(r)

    # звонки (локальная база, только чтение)
    calls = {}
    try:
        db = sqlite3.connect(f"file:{ROOT / 'data' / 'dashboard.db'}?mode=ro", uri=True)
        for ph, st, dr, dur in db.execute("SELECT client_phone, started_at, direction, duration_sec FROM calls"):
            p = d10(ph)
            if p:
                calls.setdefault(p, []).append((st, dr, dur or 0))
        ntype = {r[0]: r[1] for r in db.execute("SELECT phone10, category FROM numbers")}
    except Exception as e:  # noqa: BLE001
        print("звонки недоступны:", e)
        ntype = {}

    cur_season = season(TODAY)
    people = []
    for pid, rs in by_pid.items():
        sn = [r for r in rs if "_cl" in r]
        orders_all = [r for r in rs if r["kind"] == "orders"]
        deals_all = [r for r in rs if r["kind"] == "deals"]
        sn_o = [r for r in sn if r["kind"] == "orders"]
        sn_d = [r for r in sn if r["kind"] == "deals"]
        cn = Counter(); pos = Counter(); em = set(); phs = Counter(); types = Counter(); arch = []; cids = set(); comps = {}
        for r in rs:
            for p in r["_phones"]:
                phs[p] += 1
            c = r.get("contact")
            if c:
                cids.add(c["id"])
                if real_name(c.get("name")):
                    cn[real_name(c["name"])] += 1
                if clean(c.get("position")):
                    pos[clean(c["position"])] += 1
                em.update(c.get("emails") or [])
                if c.get("type"):
                    types.update(flat(c["type"]).split("; "))
                arch.append(bool(c.get("archived")))
            if r.get("company"):
                comps[r["company"]["id"]] = r["company"]
            nm = real_name(" ".join(filter(None, [r.get("contact-last-name"), r.get("contact-first-name")])))
            if nm:
                cn[nm] += 1
        dates = sorted(r["_date"] for r in sn if r["_date"])
        seas = defaultdict(lambda: [0, 0, 0.0])
        for r in sn:
            s = season(r["_date"])
            seas[s][0 if r["kind"] == "orders" else 1] += 1
            if r["kind"] == "deals" and stage_kind(r.get("stage")) == "завершена":
                seas[s][2] += amount_of(r)
        winters = sorted(s for s in seas if re.fullmatch(r"\d{4}/\d\d", s))
        cats = Counter(c for r in sn for c in r["_cl"]["cats"])
        equip = Counter(r["transport"] for r in sn if r.get("transport"))
        for r in sn:
            for k in ("custom-18621", "custom-29058"):
                for v in (r.get("customs") or {}).get(k, []) if isinstance((r.get("customs") or {}).get(k), list) else []:
                    equip[v] += 1
        works = Counter()
        for r in sn:
            v = (r.get("customs") or {}).get("custom-279")
            for x in (v if isinstance(v, list) else [v] if v else []):
                works[x] += 1
        addrs = []
        for r in sorted(sn, key=lambda x: x["_date"] or date.min, reverse=True):
            a = flat((r.get("customs") or {}).get("custom-255") or (r.get("customs") or {}).get("custom-77"))
            if a and a not in addrs:
                addrs.append(a[:120])
        won = [r for r in sn_d if stage_kind(r.get("stage")) == "завершена"]
        opened = [r for r in deals_all if stage_kind(r.get("stage")) == "в работе"]
        resp = Counter(r["responsible"] for r in rs if r.get("responsible"))
        ph_list = [p for p, _ in phs.most_common()]
        cl_ = [x for p in ph_list for x in calls.get(p, [])]
        last_call = max(cl_, key=lambda x: x[0]) if cl_ else None
        year_ago = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%d")
        talk = [x for x in cl_ if x[0] >= year_ago and x[2] >= 15]
        tl = " ".join(types).lower()
        cat = Counter(ntype.get(p) for p in ph_list if ntype.get(p))
        has_c = "заказчик" in tl.replace("заказчик/исп", "") or "заказчик/исп" in tl or "заказчик" in cat
        has_e = "исп" in tl or "исполнитель" in cat or "оба" in cat
        if "заказчик/исп" in tl or "оба" in cat or (has_c and has_e):
            role = "заказчик и исполнитель"
        elif has_e:
            role = "исполнитель"
        elif "кадры" in tl:
            role = "кадры"
        elif has_c:
            role = "заказчик"
        else:
            role = "не определён"
        ex_type = role
        is_exec = role == "исполнитель"
        last = dates[-1] if dates else None
        hit = next((r["_cl"]["hit"] for r in sorted(sn, key=lambda x: x["_date"] or date.min, reverse=True) if r["_cl"]["strong"]), "") or next((r["_cl"]["hit"] for r in sn), "")
        people.append({
            "pid": pid, "name": (cn.most_common(1)[0][0] if cn else (("(контакт не указан) " + clean(next(iter(comps.values())).get("name"))) if comps else "")), "position": (pos.most_common(1)[0][0] if pos else ""),
            "phones": ", ".join(fmt_phone(p) for p in ph_list), "emails": ", ".join(sorted(em)), "types": ex_type,
            "company": "; ".join(clean(c.get("name")) for c in comps.values() if clean(c.get("name"))), "inn": "; ".join(clean(c.get("inn")) for c in comps.values() if c.get("inn")),
            "cids": sorted(cids), "comp_ids": sorted(comps), "archived": "Да" if arch and all(arch) else ("частично" if any(arch) else "Нет"),
            "resp": ", ".join(n for n, _ in resp.most_common(2)), "n_sn_o": len(sn_o), "n_sn_d": len(sn_d), "n_won": len(won),
            "revenue": sum(amount_of(r) for r in won), "n_all_o": len(orders_all), "n_all_d": len(deals_all),
            "first": dates[0] if dates else None, "last": last, "winters": winters, "seas": {k: v for k, v in sorted(seas.items())},
            "cats": ", ".join(f"{k} ({v})" for k, v in cats.most_common()), "equip": ", ".join(f"{k} ({v})" for k, v in equip.most_common(5)),
            "works": ", ".join(f"{k} ({v})" for k, v in works.most_common(4)), "addrs": " | ".join(addrs[:5]), "hit": hit[:200],
            "open": "; ".join(f"{r.get('stage')} ({(r['_date'] or '')})" for r in opened[:3]), "last_call": last_call, "n_calls_y": len(talk),
            "is_exec": is_exec, "strong": any(r["_cl"]["strong"] for r in sn), "cur": cur_season in seas, "prev": season(date(TODAY.year - 1, 12, 1)) in seas,
        })
    people.sort(key=lambda p: (-len(p["winters"]), -p["revenue"], -(p["n_sn_o"] + p["n_sn_d"])))
    print("контактов:", len(people))
    build_excel(out_path, people, snow, rows_all, by_pid, cur_season)


# ───────────────────────── Excel ─────────────────────────
HEAD = PatternFill("solid", fgColor="1F3A5F")
SOFT = PatternFill("solid", fgColor="EEF2F8")
THIN = Side(style="thin", color="C9D2DF")


def sheet(wb, title, headers, rows, widths, money=(), dates=(), links=(), first=False):
    ws = wb.active if first else wb.create_sheet()
    ws.title = title
    ws.append(headers)
    for c in ws[1]:
        c.fill, c.font, c.alignment = HEAD, Font(bold=True, color="FFFFFF", name="Arial", size=10), Alignment(wrap_text=True, vertical="center")
    ws.row_dimensions[1].height = 36
    for r in rows:
        ws.append(r)
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
            c.font = Font(name="Arial", size=9)
            c.border = Border(bottom=THIN)
        for i in money:
            row[i].number_format = '#,##0'
        for i in dates:
            row[i].number_format = 'DD.MM.YYYY'
    for row in ws.iter_rows(min_row=2):
        for i in links:
            c = row[i]
            if c.value:
                c.hyperlink = str(c.value)
                c.value = "открыть в CRM"
                c.font = Font(name="Arial", size=9, color="1D5FD6", underline="single")
    ws.freeze_panes = "C2" if len(headers) > 8 else "A2"
    ws.auto_filter.ref = ws.dimensions
    return ws


def build_excel(path, people, snow, rows_all, by_pid, cur_season):
    wb = Workbook()
    ws = wb.active
    ws.title = "Как читать"
    lines = ([("ПРОМЕЖУТОЧНАЯ ВЕРСИЯ. Заявки загружены полностью, а сделки только частично (выгрузка сделок из CRM ещё идёт), поэтому листы «Сделки» и колонки про сделки и выручку неполные. Окончательный файл придёт после завершения выгрузки.", True), ("", False)] if "--interim" in sys.argv else []) + [
        ("Снег: кто обращался за уборкой территории, МТЗ, КДМ и вывозом снега", True),
        (f"Период: последние 5 лет (с {CUT.strftime('%d.%m.%Y')} по {TODAY.strftime('%d.%m.%Y')}). Данные выгружены из CRM Synergy только на чтение, CRM не менялась.", False),
        ("", False),
        ("Что отбиралось", True),
        ("Все заявки и сделки за 5 лет. Запись попала в список, если тип техники КДМ или «МТЗ с щеткой», либо в её тексте есть слова: МТЗ, КДМ, снег/снеж, вывоз снега, наледь, гололёд, посыпка, пескосоль, реагент, расчистка, снегоуборочная/снегопогрузчик, уборка территории/двора/дорог, подметание.", False),
        ("Тексты, где смотрели: название, описание, комментарии, причина отказа, тип техники, «Виды работ», «Тип техники», адрес объекта, «Что строим?», «Комментарий» и (слабее) выжимка и расшифровка звонка. В колонке «Где найдено» указано, откуда пришло совпадение: «тип техники», «текст заявки/сделки» или только «разбор звонка» (такие совпадения надёжнее проверить глазами).", False),
        ("", False),
        ("Листы", True),
        ("Контакты — одна строка на человека (контакты с одним телефоном объединены, дубли в CRM схлопнуты). Все колонки можно фильтровать и сортировать.", False),
        ("Компании — то же по компаниям (ИНН), со списком контактов.", False),
        ("Заявки и Сделки — каждая отобранная запись с датой, техникой, адресом, текстом и ссылкой в CRM.", False),
        ("История контактов — все заявки и сделки этих людей за 5 лет, не только про снег (чтобы видеть полную картину отношений).", False),
        ("Сезоны — сводка: сколько заявок и сделок по снегу в каждом зимнем сезоне.", False),
        ("", False),
        ("Как понимать колонки", True),
        ("Сезон — зима с октября по апрель: «2025/26» значит октябрь 2025 – апрель 2026. «лето …» — запись вне зимы (например, летняя уборка территории).", False),
        ("Выручка — сумма завершённых сделок по снегу (сумма из сделки или «Сумма З»), ₽. Если у сделки сумма не заполнена, она не учитывается.", False),
        ("«Всего заявок/сделок за 5 лет» — вообще все обращения человека, не только про снег.", False),
        ("Есть сделка в работе — открытые сделки (любой тематики), чтобы не звонить в момент, когда менеджер уже работает.", False),
        ("Последний звонок — по базе звонков дашборда; звонков с разговором за 12 мес — разговоров от 15 секунд.", False),
        ("Роль — по типу контакта в CRM и по справочнику номеров дашборда: заказчик, исполнитель, заказчик и исполнитель, кадры. «Исполнитель?» = Да только для чистых исполнителей: это, скорее всего, поставщики техники, а не заказчики снега.", False),
        ("", False),
        ("Что учесть при выборке", True),
        ("Контакт без телефона и без привязки к человеку показан отдельной строкой «нет контакта».", False),
        ("Часть записей найдена только по расшифровке звонка (колонка «Где найдено»): там слово «снег» могло прозвучать в другом контексте.", False),
        ("Даты сделок взяты из полей «Начало/Окончание работ»: у старых сделок CRM хранит дату загрузки истории (16.10.2026), настоящей даты там нет.", False),
        ("Ссылки на карточки построены по шаблону адреса CRM; если ссылка не открылась, найдите запись по номеру.", False),
    ]
    for t, b in lines:
        ws.append([t])
        ws.cell(ws.max_row, 1).font = Font(name="Arial", size=12 if b else 10, bold=b, color="1F3A5F" if b else "000000")
        ws.cell(ws.max_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
    ws.column_dimensions["A"].width = 150

    def lvl(p):
        n = len(p["winters"])
        return "A: 3+ сезонов" if n >= 3 else "B: 2 сезона" if n == 2 else "C: 1 сезон" if n == 1 else "без зимнего сезона"
    base = "https://app.synergycrm.ru"
    rows = []
    for p in people:
        link = f"{base}/contacts/{p['cids'][0]}" if p["cids"] else ""
        sezs = "; ".join(f"{k}: {v[0]} заяв., {v[1]} сдел." + (f", {int(v[2]):,} ₽".replace(",", " ") if v[2] else "") for k, v in p["seas"].items())
        lc = p["last_call"]
        rows.append([
            p["name"] or "(имя не указано)", p["position"], p["phones"], p["emails"], p["company"], p["inn"], p["types"], "Да" if p["is_exec"] else "", p["archived"],
            lvl(p), len(p["winters"]), "Да" if p["cur"] else "Нет", "Да" if p["prev"] else "Нет", p["last"], p["first"],
            p["n_sn_o"], p["n_sn_d"], p["n_won"], p["revenue"] or None, p["cats"], p["equip"], p["works"], sezs, p["addrs"], p["hit"],
            p["n_all_o"], p["n_all_d"], p["open"], (datetime.fromisoformat(lc[0][:19]).date() if lc else None), (("входящий" if lc[1] == "in" else "исходящий") if lc else ""),
            p["n_calls_y"], p["resp"], "Да" if p["strong"] else "только по звонку", link,
        ])
    sheet(wb, "Контакты", ["Контакт", "Должность", "Телефоны", "E-mail", "Компания", "ИНН", "Роль (по CRM и номеру)", "Исполнитель?", "В архиве", "Группа по сезонам",
                           "Зимних сезонов с заказами", f"Обращался в сезоне {cur_season}", "Обращался в прошлую зиму", "Последнее обращение по снегу", "Первое обращение по снегу",
                           "Заявок по снегу", "Сделок по снегу", "Завершённых сделок", "Выручка по снегу, ₽", "Что заказывал", "Техника", "Виды работ", "По сезонам", "Адреса и объекты",
                           "Фрагмент текста", "Всего заявок за 5 лет", "Всего сделок за 5 лет", "Есть сделка в работе", "Последний звонок", "Направление", "Разговоров за 12 мес",
                           "Ответственные менеджеры", "Где найдено", "Карточка в CRM"],
          rows, [26, 16, 22, 24, 30, 14, 14, 11, 9, 16, 9, 12, 12, 12, 12, 9, 9, 10, 12, 28, 28, 26, 48, 40, 44, 9, 9, 28, 12, 11, 9, 22, 14, 34], money=(18,), dates=(13, 14, 28), links=(33,))

    # компании
    comp = defaultdict(lambda: {"names": set(), "inn": "", "contacts": set(), "phones": set(), "o": 0, "d": 0, "won": 0, "rev": 0.0, "seas": set(), "last": None, "equip": Counter(), "cats": Counter()})
    for r in snow:
        c = r.get("company")
        if not c:
            continue
        x = comp[c["id"]]
        x["names"].add(c.get("name") or "")
        x["inn"] = c.get("inn") or x["inn"]
        x["phones"].update(fmt_phone(d10(p)) for p in c.get("phones", []) if d10(p))
        if r.get("contact") and r["contact"].get("name"):
            x["contacts"].add(r["contact"]["name"])
        x["o" if r["kind"] == "orders" else "d"] += 1
        if r["kind"] == "deals" and stage_kind(r.get("stage")) == "завершена":
            x["won"] += 1
            x["rev"] += amount_of(r)
        s = season(r["_date"])
        if re.fullmatch(r"\d{4}/\d\d", s):
            x["seas"].add(s)
        if r["_date"] and (x["last"] is None or r["_date"] > x["last"]):
            x["last"] = r["_date"]
        if r.get("transport"):
            x["equip"][r["transport"]] += 1
        x["cats"].update(r["_cl"]["cats"])
    crow = [[" / ".join(sorted(x["names"])), x["inn"], len(x["contacts"]), "; ".join(sorted(x["contacts"]))[:300], ", ".join(sorted(x["phones"]))[:200], len(x["seas"]), ", ".join(sorted(x["seas"])),
             x["o"], x["d"], x["won"], x["rev"] or None, x["last"], ", ".join(f"{k} ({v})" for k, v in x["cats"].most_common()), ", ".join(f"{k} ({v})" for k, v in x["equip"].most_common(4)),
             f"{base}/companies/{cid}"] for cid, x in sorted(comp.items(), key=lambda kv: (-len(kv[1]["seas"]), -kv[1]["rev"]))]
    sheet(wb, "Компании", ["Компания", "ИНН", "Контактов", "Контакты", "Телефоны компании", "Зимних сезонов", "Какие сезоны", "Заявок по снегу", "Сделок по снегу", "Завершённых",
                           "Выручка, ₽", "Последнее обращение", "Что заказывали", "Техника", "Карточка в CRM"], crow, [34, 14, 9, 40, 28, 9, 28, 9, 9, 10, 12, 12, 30, 28, 34], money=(10,), dates=(11,), links=(14,))

    def line(r, kind):
        c, k = r.get("contact") or {}, r.get("company") or {}
        cu = r.get("customs") or {}
        s, _ = texts(r)
        return [r["_date"], season(r["_date"]), f"{'заявка' if kind == 'orders' else 'сделка'} №{r.get('number', r['id'])}", c.get("name", ""), ", ".join(fmt_phone(p) for p in r["_phones"]), k.get("name", ""), k.get("inn", ""),
                r.get("transport") or "", flat(cu.get("custom-279")), flat(cu.get("custom-255") or cu.get("custom-77"))[:150], r.get("stage") or "", r.get("status") or "", amount_of(r) or None,
                ", ".join(r["_cl"]["cats"]), ", ".join(r["_cl"]["where"]), r["_cl"]["hit"][:200], s[:300], r.get("responsible") or "", f"{base}/{kind}/{r['id']}"]
    hdr = ["Дата", "Сезон", "Запись", "Контакт", "Телефон", "Компания", "ИНН", "Техника", "Виды работ", "Адрес объекта", "Этап", "Статус", "Сумма, ₽", "Что заказывали", "Где найдено", "Фрагмент", "Текст заявки", "Менеджер", "Ссылка в CRM"]
    wid = [11, 9, 16, 22, 20, 26, 12, 18, 22, 32, 16, 14, 11, 20, 16, 40, 50, 16, 34]
    srt = lambda rs: sorted(rs, key=lambda r: r["_date"] or date.min, reverse=True)
    sheet(wb, "Заявки", hdr, [line(r, "orders") for r in srt([r for r in snow if r["kind"] == "orders"])], wid, money=(12,), dates=(0,), links=(18,))
    sheet(wb, "Сделки", hdr, [line(r, "deals") for r in srt([r for r in snow if r["kind"] == "deals"])], wid, money=(12,), dates=(0,), links=(18,))

    # история
    pid_name = {p["pid"]: (p["name"] or p["phones"]) for p in people}
    hist = []
    for pid, rs in by_pid.items():
        for r in srt(rs):
            c, cu = r.get("contact") or {}, r.get("customs") or {}
            hist.append([pid_name.get(pid, ""), r["_date"], season(r["_date"]), f"{'заявка' if r['kind'] == 'orders' else 'сделка'} №{r.get('number', r['id'])}", r.get("transport") or "",
                         flat(cu.get("custom-279")), r.get("stage") or "", r.get("status") or "", amount_of(r) or None, "Да" if "_cl" in r else "", flat(cu.get("custom-255") or cu.get("custom-77"))[:120],
                         flat(r.get("name"))[:80], f"{base}/{r['kind']}/{r['id']}"])
    hist.sort(key=lambda x: (x[0], x[1] or date.min), reverse=False)
    sheet(wb, "История контактов", ["Контакт", "Дата", "Сезон", "Запись", "Техника", "Виды работ", "Этап", "Статус", "Сумма, ₽", "Про снег", "Адрес", "Название", "Ссылка в CRM"],
          hist, [26, 11, 9, 16, 20, 24, 16, 14, 11, 9, 34, 28, 16], money=(8,), dates=(1,), links=(12,))

    # сезоны
    se = defaultdict(lambda: Counter())
    for r in snow:
        s = season(r["_date"])
        k = r["kind"]
        se[s]["заявок" if k == "orders" else "сделок"] += 1
        if k == "deals" and stage_kind(r.get("stage")) == "завершена":
            se[s]["завершённых сделок"] += 1
            se[s]["выручка"] += amount_of(r)
        for c in r["_cl"]["cats"]:
            se[s][c] += 1
        se[s]["_p"] = 0
    pers = defaultdict(set)
    for p in people:
        for s in p["seas"]:
            pers[s].add(p["pid"])
    srows = [[s, len(pers[s]), v["заявок"], v["сделок"], v["завершённых сделок"], v["выручка"] or None, v["МТЗ"], v["КДМ"], v["Вывоз снега"], v["Уборка снега"], v["Уборка территории"]] for s, v in sorted(se.items())]
    sheet(wb, "Сезоны", ["Сезон", "Контактов", "Заявок", "Сделок", "Завершённых сделок", "Выручка, ₽", "МТЗ", "КДМ", "Вывоз снега", "Уборка снега", "Уборка территории"], srows, [16, 11, 10, 10, 14, 14, 9, 9, 12, 14, 16], money=(5,))
    wb.save(path)
    print("сохранено:", path)


if __name__ == "__main__":
    main([a for a in sys.argv[1:] if not a.startswith("--")][0] if len([a for a in sys.argv[1:] if not a.startswith("--")]) else "/tmp/snow.xlsx")
