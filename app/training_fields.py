"""Поля заявки, которые сотрудник заполняет после прослушки звонка.

Список дал владелец 24.11.2026 (позже добавлены «Этап» и «Причина поражения»). Каждое поле
привязано к полю заявки в CRM Synergy (ключи проверены по справочнику `custom-fields` и по
живой заявке №110291). Модуль переводит значение формы в то, что принимает CRM, и обратно,
ничего не зная о сети, поэтому он целиком покрывается тестами.

Виды полей:
- text / number / date / select — обычные поля заявки (`custom-…`);
- relation — связь заявки со справочником (тип транспорта, этап, причина поражения):
  значение — название, id берётся из `data/training/crm_refs.json` (`scripts/training_refs.py`);
- tree — «Допродажа»: многозначное дерево CRM (396 узлов: «Доп. продажа», типы техники и их
  навесное). В форме это список id узлов через запятую, показываем и пишем узлы целиком.

Правила записи в CRM:
- пустое значение не отправляем: стереть чужое пустотой нельзя;
- список принимает только значения из справочника поля, иначе CRM молча сохранит мусор;
- «0» в справочниках CRM означает «не выбрано» — в форме это пустая строка.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

TZ = "+03:00"
REFS_FILE = Path(__file__).resolve().parents[1] / "data" / "training" / "crm_refs.json"
# связь заявки → тип ресурса в JSON:API (проверено по ответам CRM)
UPSELL_ZERO = 6881      # узел «0» верхнего уровня дерева «Допродажа»
REL_TYPES = {"transport-type": "transport-types", "stage": "order-stages", "loss-reason": "order-loss-reasons"}


@dataclass(frozen=True)
class Field:
    key: str            # ключ в форме и в нашей базе
    label: str          # подпись
    crm: str            # custom-… или имя связи (для relation)
    kind: str           # text | number | date | select | tree | relation
    options: tuple[str, ...] = ()
    hint: str = ""
    wide: bool = False  # поле на всю ширину
    extra: dict[str, Any] = field(default_factory=dict, hash=False, compare=False)


FIELDS: tuple[Field, ...] = (
    Field("stage", "Этап", "stage", "relation",
          hint="Этап заявки в воронке. Смена этапа запускает автоматизации CRM"),
    Field("loss_reason", "Причина поражения", "loss-reason", "relation",
          hint="Заполняется, когда заявка провалена"),
    Field("start_date", "Дата начала работ", "custom-812", "date", hint="Когда нужна техника"),
    Field("closing", "Закрытие", "custom-27787", "select", ("не требуется", "не успешно", "попытка", "успешно"),
          hint="Дошёл ли разговор до закрытия на заказ и чем кончился"),
    Field("transport_type", "Тип транспорта", "transport-type", "relation", hint="Какую технику просит клиент"),
    Field("schedule", "График работы", "custom-261", "select",
          ("Пол смены", "Смена", "Круглосутка", "м3", "Рейс", "Круглосуточный", "1-5", "2/2", "График", "график 2",
           "сутки", "Завтра", "12 часов", "20 часов", "10 часов", "1/2 смены", "8 часов", "24 часа")),
    Field("qty", "Кол-во (смен, кубов, рейсов)", "custom-258", "number", hint="Число; например 2 или 1.5"),
    Field("upsell", "Допродажа", "custom-235", "tree",
          hint="Что менеджер предложил сверх заявки: «Доп. продажа» или тип техники. Можно несколько"),
    Field("presentation", "Презентация", "custom-282", "select", ("да", "нет"),
          hint="Рассказал ли менеджер про компанию"),
    Field("address", "Адрес объекта", "custom-255", "text", wide=True),
    Field("payment", "Форма оплаты", "custom-262", "select", ("с НДС", "Наличка", "без НДС"),
          hint="В CRM поле называется «НДС»"),
    Field("other_objects", "Другие объекты", "custom-14950", "select", ("Да", "Нет", "Планируются", "Спросил"),
          hint="Есть ли у клиента другие объекты, где нужна техника"),
    Field("periodicity", "Периодичность", "custom-14926", "select",
          ("Разово ", "Постоянно", "Неделя", "Месяц", "Квартал", "Год", "Спросил")),
    Field("work_kind", "Виды работ", "custom-279", "select",
          ("Благоустройство", "Строительство зданий/сооружений", "Перевозки", "Монтажные работы",
           "Дорожное строительство", "Инженерные сети", "Демонтаж", "Нулевой цикл", "Клининг/уборка",
           "Погрузо-разгрузочные работы", "Свой дом/участок (частник)", "Производство / завод", "Карьер")),
    Field("comment", "Комментарий", "custom-269", "text", wide=True),
    Field("explanation", "Пояснение к заявке", "custom-26656", "text", wide=True,
          hint="Поле CRM «коммент к заявке»: пояснение сотрудника по заявке"),
    Field("inn", "ИНН З", "custom-12391", "text", hint="ИНН заказчика: 10 или 12 цифр"),
    Field("turnover", "Оборот млн руб", "custom-29676", "number", hint="Оборот компании клиента, млн ₽"),
    Field("ok_comment", "ОК комментарий", "custom-26455", "text", wide=True),
)
BY_KEY = {f.key: f for f in FIELDS}


# ───────────── справочники ─────────────

def _refs() -> dict[str, Any]:
    try:
        return json.loads(REFS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def relation_map(rel: str) -> dict[str, str]:
    """Название → id для связи заявки (тип транспорта, этап, причина поражения)."""
    return dict((_refs().get(rel) or {}).get("map") or {})


def upsell_nodes() -> dict[int, str]:
    """id узла дерева «Допродажа» → подпись (путь). Узел верхнего уровня «0» (6881) выбирается сотрудником
    как значение «0»; «0» внутри веток техники («Бульдозер › 0») служебные: в подписи пусты, не показываются."""
    out: dict[int, str] = {}
    for n in (_refs().get("upsell") or {}).get("nodes") or []:
        path = n["path"]
        out[int(n["id"])] = "" if (path.split(" › ")[-1] == "0" and int(n["id"]) != UPSELL_ZERO) else path
    return out


def options_for(f: Field) -> list[Any]:
    if f.kind == "relation":
        names = list(relation_map(f.crm))
        return names if f.crm == "stage" else sorted(names)
    if f.kind == "tree":
        return [{"id": i, "label": lab} for i, lab in upsell_nodes().items() if lab]
    return list(f.options)


# ───────────── CRM → форма ─────────────

def _int(x: Any) -> int | None:
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def _num_text(x: Any) -> str:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return str(x)
    return str(int(v)) if v == int(v) else str(v)


def _tree_text(raw: Any) -> str:
    ids = raw if isinstance(raw, list) else ([raw] if raw not in (None, "") else [])
    nums = [n for n in (_int(x) for x in ids) if n is not None]
    return ",".join(str(n) for n in nums)


def from_crm(customs: dict[str, Any] | None, rels: dict[str, str] | str = "") -> dict[str, str]:
    """Текущие значения заявки в виде строк для формы. `rels` — названия связей по имени связи."""
    customs = customs or {}
    if isinstance(rels, str):       # прежний вызов: только название типа транспорта
        rels = {"transport-type": rels}
    out: dict[str, str] = {}
    for f in FIELDS:
        if f.kind == "relation":
            name = (rels.get(f.crm) or "").strip()
            out[f.key] = "" if name == "-" else name
            continue
        raw = customs.get(f.crm)
        if f.kind == "select":
            if isinstance(raw, list):
                raw = raw[0] if raw else ""
            raw = "" if raw in (None, "0", 0) else str(raw)
            out[f.key] = "с НДС" if raw == "С НДС" else raw
        elif f.kind == "tree":
            out[f.key] = _tree_text(raw)
        elif f.kind == "date":
            out[f.key] = str(raw)[:10] if raw else ""
        elif f.kind == "number":
            out[f.key] = "" if raw in (None, "") else _num_text(raw)
        else:
            out[f.key] = "" if raw is None else str(raw)
    return out


# ───────────── форма → CRM ─────────────

def to_crm(values: dict[str, str]) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    """Значения формы → (customs для PATCH, связи {имя связи: id}, ошибки).

    Пустые значения пропускаются. Ошибка по одному полю не мешает остальным: такое
    поле просто не попадает в запись, а в список ошибок идёт понятная подсказка.
    """
    customs: dict[str, Any] = {}
    relations: dict[str, str] = {}
    errors: list[str] = []
    for f in FIELDS:
        v = (values.get(f.key) or "").strip()
        if not v:
            continue
        if f.kind == "relation":
            rid = relation_map(f.crm).get(v)
            if rid:
                relations[f.crm] = rid
            else:
                errors.append(f"«{f.label}»: нет такого значения в CRM — «{v}»")
        elif f.kind == "select":
            if v in f.options:
                customs[f.crm] = [v]
            else:
                errors.append(f"«{f.label}»: значение «{v}» не из списка CRM")
        elif f.kind == "tree":
            nodes = upsell_nodes()
            ids = [n for n in (_int(x) for x in v.split(",")) if n is not None]
            bad = [str(n) for n in ids if n not in nodes]
            if bad or not ids:
                errors.append(f"«{f.label}»: неизвестные значения {', '.join(bad) or v}")
            else:
                customs[f.crm] = ids
        elif f.kind == "number":
            try:
                customs[f.crm] = float(v.replace(",", ".").replace(" ", ""))
            except ValueError:
                errors.append(f"«{f.label}»: нужно число, а введено «{v}»")
        elif f.kind == "date":
            try:
                datetime.strptime(v, "%Y-%m-%d")
                customs[f.crm] = f"{v}T00:00:00.000{TZ}"
            except ValueError:
                errors.append(f"«{f.label}»: дата должна быть в виде ГГГГ-ММ-ДД")
        else:
            if f.key == "inn":
                digits = re.sub(r"\D", "", v)
                if len(digits) not in (10, 12):
                    errors.append(f"«{f.label}»: ИНН — 10 или 12 цифр, введено {len(digits)}")
                    continue
                v = digits
            customs[f.crm] = v
    return customs, relations, errors


def _same(f: Field, a: str, b: str) -> bool:
    if f.kind == "tree":     # порядок узлов значения не имеет
        return sorted(x for x in a.split(",") if x) == sorted(x for x in b.split(",") if x)
    return a == b


def changed(before: dict[str, str], after: dict[str, str]) -> dict[str, tuple[str, str]]:
    """Какие поля изменил сотрудник: ключ → (было, стало). Пустое «стало» изменением не считается."""
    out = {}
    for f in FIELDS:
        new = (after.get(f.key) or "").strip()
        old = (before.get(f.key) or "").strip()
        if new and not _same(f, old, new):
            out[f.key] = (old, new)
    return out


def describe(f: Field, value: str) -> str:
    """Значение для людей: у «Допродажи» вместо id — названия узлов."""
    if f.kind != "tree" or not value:
        return value
    nodes = upsell_nodes()
    names = [nodes.get(int(x), x) for x in value.split(",") if x.strip().isdigit()]
    return "; ".join(n for n in names if n)
