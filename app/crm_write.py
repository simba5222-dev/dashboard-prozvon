"""Запись в Synergy: завести заявку по пойманному звонку и описать её.

Единственное место во всём дашборде, которое **меняет** данные в CRM. Всё
остальное только читает, и это сделано нарочно: ошибка чтения даёт неверную
строку на экране, ошибка записи — мусор в рабочей базе отдела продаж.

Поэтому здесь три правила:

1. **Ничего не создаётся без явного `apply=True`.** По умолчанию — сухой
   прогон: показываем, что завели бы, и ничего не пишем.
2. **Повтор не создаёт дубль.** Заведённая заявка запоминается у нас
   (`screens.created_order_id`), а перед созданием проверяется, не появилась
   ли заявка по этому контакту после звонка — в том числе руками менеджера.
3. **Заявка честно помечена.** Название говорит, откуда она взялась, а в
   комментарии стоят цитата из разговора и время звонка — чтобы любой человек
   мог проверить, не выдумал ли её робот.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Поля заявки, те же, что заполняет разбор звонков с общих номеров: так
# пойманная заявка выглядит в CRM ровно как заведённая обычным путём.
FIELD_TRANSPORT = "custom-18621"
FIELD_ADDRESS = "custom-255"
FIELD_TRANSCRIPT = "custom-30599"
FIELD_ROP_RECOMMENDATIONS = "custom-30600"
FIELD_MANAGER_RECOMMENDATIONS = "custom-30601"
FIELD_CALL_SCORE = "custom-30602"
# «Выжимка» — короткий человеческий вывод по звонку: что просил клиент и что с
# этим делать. Владелец завёл поле специально под разбор, и заполнять его надо
# по каждому звонку, который мы отработали.
FIELD_SUMMARY = "custom-30609"

# «Пойманная с прослушки» — метка нашей работы. Нужна с 22.09.2026, когда мы
# перестали заводить свою заявку рядом с той, что Synergy создаёт на входящий
# звонок сама, и начали дописывать существующую. Без метки такую заявку не
# отличить от заведённой человеком: имя у неё чужое, стадию ставил не робот.
FIELD_CAUGHT = "custom-30614"

# «Признак» заявки. Владелец завёл в нём три значения и объяснил, что каждое
# означает (02.10.2026):
#   «Реклама»    — заявку создала автоматизация CRM по звонку на общий номер;
#   пусто        — менеджер завёл её сам;
#   «Создано ИИ» — заявку завёл разбор звонка, то есть мы.
# Без этого признака наши заявки неотличимы от заведённых руками, и ни
# посчитать их, ни проверить выборочно нельзя.
FIELD_MARK = "custom-26243"
MARK_AI = "Создано ИИ"

# «Заявка по этому звонку» — метка **на самом звонке**, в его карточке.
# Заведена 22.09.2026 по просьбе РОПов: открывая заявку, они видят в активности
# несколько звонков и не понимают, какой из них породил заявку. Теперь нужный
# помечен, и слушать можно сразу его, а не все подряд.
FIELD_CALL_ORDER = "custom-30615"

# «Заявки» на звонке (custom-11360, тип «связь», relation_class Order) — родная
# привязка звонка к заявке в Synergy: по ней вкладка «Звонки» заявки показывает и
# считает звонки. Вручную её проставляет помощник по исходящим менеджеров, значение
# при чтении — номер заявки (целое). Поиск техники менеджерами продаж, 15.11.2026.
FIELD_CALL_ORDERS = "custom-11360"

# Карточка транспорта исполнителя: телефон в виде «+7XXXXXXXXXX» (так у живых
# карточек, снято 15.11.2026) и статус-список; значение «Добавлено ИИ» завёл
# владелец в списке 15.11.2026.
FIELD_TRANSPORT_PHONE = "custom-29545"
FIELD_TRANSPORT_STATUS = "custom-26967"
STATUS_AI_ADDED = "Добавлено ИИ"

# «Транскрибация» — полный текст распознанного разговора на карточке звонка
# (отдельное поле, не «Результат__» — то короткий вердикт). Решение владельца
# 22.10.2026: раньше текст уходил только комментарием в активность заявки,
# что неудобно — здесь он виден сразу на карточке звонка и годится для
# дальнейшей работы (поиска, сверки). Пишем по каждому разобранному звонку
# потока 1: короткий отрывок (75с) на просеве, полный текст — если стала
# заявкой (полного текста для остальных пока не считаем, дороже).
FIELD_TRANSCRIPT_CALL = "custom-30604"

# «Результат__» — основное поле на карточке звонка, решение владельца
# 05.10.2026: заполнять после каждого разобранного разговора потока 2,
# независимо от того, стала заявка или нет. Найдено среди семи полей со
# словом «результат» в Synergy — остальные шесть либо на другой сущности
# (orders, contacts, diaries), либо вовсе чужие (одно из полей на звонках
# оказалось отдела кадров: варианты вроде «Нет ВУ», «Патента нет»).
# Владелец подтвердил именно это, custom-17265, resource-name telephony-calls.
FIELD_RESULT = "custom-17265"


class CrmWriter:
    """Тонкая надстройка над клиентом Synergy: только то, что пишет."""

    def __init__(self, client: Any, *, apply: bool = False) -> None:
        self._client = client
        self._apply = apply

    @property
    def dry_run(self) -> bool:
        return not self._apply

    def create_order(
        self, *, contact_id: str, name: str, stage_id: str | None,
        responsible_id: str | None, customs: dict[str, Any] | None = None,
        comment: str = "",
    ) -> str | None:
        """Завести заявку и вернуть её идентификатор. В сухом прогоне — None."""
        attributes: dict[str, Any] = {"name": name}
        if comment:
            attributes["comment"] = comment
        if customs:
            attributes["customs"] = customs

        relationships: dict[str, Any] = {
            "contact": {"data": {"type": "contacts", "id": str(contact_id)}},
        }
        if stage_id:
            relationships["stage"] = {"data": {"type": "order-stages", "id": str(stage_id)}}
        if responsible_id:
            relationships["responsible"] = {"data": {"type": "users", "id": str(responsible_id)}}

        payload = {"data": {"type": "orders", "attributes": attributes,
                            "relationships": relationships}}
        if self.dry_run:
            logger.info("сухой прогон: завели бы заявку «%s» по контакту %s", name, contact_id)
            return None

        # Защита от дублей: живой случай 09.10.2026 — Synergy отдала 429,
        # общий post() с повтором отправил запрос второй раз, а первая
        # попытка, похоже, заявку всё-таки завела — получили две на одну
        # находку (три пары за один прогон). create_order не идемпотентен,
        # поэтому здесь свой, короткий повтор — не больше одного — и перед
        # каждой попыткой (в том числе перед повтором) проверяем, не
        # появилась ли заявка с тем же названием у контакта только что.
        for попытка in (1, 2):
            existing = self._recent_duplicate(contact_id, name)
            if existing:
                logger.warning(
                    "заявка «%s» по контакту %s уже есть (%s, создана только что) — "
                    "вторую не завожу", name, contact_id, existing,
                )
                return existing
            try:
                data = self._client.post_once("orders", payload)
                order_id = str(((data or {}).get("data") or {}).get("id") or "")
                logger.info("заявка %s заведена по контакту %s", order_id or "?", contact_id)
                return order_id or None
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 429 or попытка == 2:
                    raise
                pause = float(exc.response.headers.get("Retry-After") or 3)
                logger.info("Synergy ответила 429 на создание заявки, жду %.1f с, "
                           "перед повтором проверю на дубль", pause)
                time.sleep(min(pause, 20.0))
        return None  # недостижимо

    def _recent_duplicate(self, contact_id: str, name: str,
                          within_minutes: int = 3) -> str | None:
        """Самая свежая заявка контакта с тем же названием, если её завели
        только что. Не настоящая проверка на дубль по смыслу — узкий щит
        именно от повторной отправки одного и того же create_order (ретраи
        на 429 и подобное), поэтому окно короткое и сверяем точное название."""
        try:
            data = self._client.get(f"contacts/{contact_id}/orders",
                                    sort="-created-at", per_page=5)
        except (httpx.HTTPError, ValueError):
            return None
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=within_minutes)
        for row in (data or {}).get("data") or []:
            attrs = row.get("attributes") or {}
            if str(attrs.get("name") or "") != name:
                continue
            try:
                created = datetime.fromisoformat(
                    str(attrs.get("created-at") or "").replace("Z", "+00:00"))
            except ValueError:
                continue
            if created >= cutoff:
                return str(row["id"])
        return None

    def add_performer(self, order_id: str, user_id: str) -> bool:
        """Добавить соисполнителя — менеджера, который говорил с клиентом.

        Заменить список целиком Synergy не даёт («Complete replacement
        forbidden»), поэтому добавляем участника, а не переписываем связь.
        """
        if self.dry_run or not user_id:
            return False
        try:
            # Уже добавленного участника Synergy добавить второй раз не даёт —
            # отвечает 400. Поэтому сначала смотрим, кто там есть.
            data = self._client.get(f"orders/{order_id}", include="performers")
            present = {str(item.get("id")) for item in data.get("included") or []
                       if item.get("type") == "users"}
            if str(user_id) in present:
                return True
            self._client.post(f"orders/{order_id}/relationships/performers",
                              {"data": [{"type": "users", "id": str(user_id)}]})
            return True
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("соисполнитель у заявки %s не поставлен: %s", order_id, exc)
            return False

    def set_responsible(self, order_id: str, user_id: str) -> bool:
        """Поставить ответственного и убедиться, что он там и остался.

        При создании Synergy назначает ответственным владельца контакта и нашу
        связь игнорирует молча, а правка полей иногда возвращает его обратно.
        Поэтому ставим последним шагом и проверяем результат: иначе пойманная
        заявка достаётся ровно тому менеджеру, который её не завёл.
        """
        if self.dry_run or not user_id:
            return False
        for attempt in (1, 2):
            try:
                self._client.patch(f"orders/{order_id}/relationships/responsible",
                                   {"data": {"type": "users", "id": str(user_id)}})
                data = self._client.get(f"orders/{order_id}", include="responsible")
                actual = [str(item.get("id")) for item in data.get("included") or []
                          if item.get("type") == "users"]
                if str(user_id) in actual:
                    return True
                logger.info("ответственный у %s сбросился, ставлю заново (попытка %s)",
                            order_id, attempt)
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("ответственный у заявки %s не поставлен: %s", order_id, exc)
                return False
        return False

    def set_summary(self, order_id: str, text: str) -> bool:
        """Записать «Выжимку» — наш вывод по звонку."""
        if self.dry_run or not text.strip():
            return False
        try:
            self._client.patch(f"orders/{order_id}", {"data": {
                "type": "orders", "id": str(order_id),
                "attributes": {"customs": {FIELD_SUMMARY: text}},
            }})
            return True
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("выжимка у заявки %s не записана: %s", order_id, exc)
            return False

    def find_call(self, call_uid: str) -> str | None:
        """Идентификатор звонка в Synergy по идентификатору ВАТС.

        Звонки приезжают к нам двумя путями и с разными идентификаторами:
        вебхуком ВАТС — её собственный (`M38MAJFPJG00004B`), опросом CRM —
        уже синерджевский числовой. Во втором случае искать нечего.
        """
        uid = str(call_uid or "").strip()
        if not uid:
            return None
        if uid.isdigit():
            return uid
        try:
            rows = self._client.get("telephony-calls",
                                    **{"filter[call-id]": uid}).get("data") or []
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("звонок %s в Synergy не нашёлся: %s", uid, exc)
            return None
        return str(rows[0]["id"]) if rows else None

    def mark_call(self, call_uid: str, text: str) -> str | None:
        """Пометить звонок, по которому заведена заявка. Возвращает её id в Synergy.

        Без этой пометки РОП открывает заявку, видит в активности несколько
        звонков и слушает их подряд, чтобы понять, из какого она выросла.
        """
        if self.dry_run or not text.strip():
            return None
        call_id = self.find_call(call_uid)
        if not call_id:
            return None
        try:
            self._client.patch(f"telephony-calls/{call_id}", {"data": {
                "type": "telephony-calls", "id": call_id,
                "attributes": {"customs": {FIELD_CALL_ORDER: text}},
            }})
            logger.info("звонок %s помечен: %s", call_id, text)
            return call_id
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("звонок %s пометить не вышло: %s", call_id, exc)
            return None

    def set_call_result(self, call_uid: str, text: str) -> str | None:
        """«Результат__» — основное поле карточки звонка. Решение владельца
        05.10.2026: заполнять по каждому разобранному разговору потока 2,
        независимо от того, заведена заявка или нет. Тот же поиск id, что
        у `mark_call` — поле живёт на той же сущности `telephony-calls`.
        """
        if self.dry_run or not text.strip():
            return None
        call_id = self.find_call(call_uid)
        if not call_id:
            return None
        try:
            self._client.patch(f"telephony-calls/{call_id}", {"data": {
                "type": "telephony-calls", "id": call_id,
                "attributes": {"customs": {FIELD_RESULT: text[:1000]}},
            }})
            logger.info("звонок %s: результат записан — %s", call_id, text[:60])
            return call_id
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("звонок %s: результат не записан: %s", call_id, exc)
            return None

    def set_call_order_link(self, call_uid: str, order_id: str) -> str | None:
        """Привязать звонок к заявке — родное поле «Заявки» (`custom-11360`).

        Формат записи связи ни разу не проверялся: при чтении значение — целое
        число (номер заявки), пишем так же. Первую запись делают на одном звонке
        под контролем владельца, прежде чем включать режим create.
        """
        if self.dry_run or not str(order_id).strip():
            return None
        call_id = self.find_call(call_uid)
        if not call_id:
            return None
        try:
            self._client.patch(f"telephony-calls/{call_id}", {"data": {
                "type": "telephony-calls", "id": call_id,
                "attributes": {"customs": {FIELD_CALL_ORDERS: int(order_id)}},
            }})
            logger.info("звонок %s привязан к заявке %s", call_id, order_id)
            return call_id
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("звонок %s к заявке %s не привязан: %s", call_id, order_id, exc)
            return None

    def create_transport(self, phone10: str, type_id: str) -> str | None:
        """Карточка транспорта исполнителя со статусом «Добавлено ИИ».

        Создание не идемпотентно, поэтому **без повтора вообще** (`post_once`):
        429 не всегда значит «не записалось» — на заявках уже получили три дубля
        на один повтор (09.10.2026). Защита от дубля — на вызывающей стороне:
        уникальная пара номер+тип в `ai_transport_adds` ставится ДО отправки и не
        снимается при ошибке, повторить можно только руками. Контакт не
        привязываем (решение владельца 15.11.2026): у части карточек его и так нет.
        """
        payload = {"data": {
            "type": "transports",
            "attributes": {"customs": {
                FIELD_TRANSPORT_PHONE: f"+7{phone10[-10:]}",
                FIELD_TRANSPORT_STATUS: STATUS_AI_ADDED,
            }},
            "relationships": {
                "transport-type": {"data": {"type": "transport-types", "id": str(type_id)}},
            },
        }}
        if self.dry_run:
            logger.info("сухой прогон: завели бы карточку транспорта %s, тип %s", phone10, type_id)
            return None
        data = self._client.post_once("transports", payload)
        new_id = str(((data or {}).get("data") or {}).get("id") or "")
        logger.info("карточка транспорта %s создана: номер %s, тип %s", new_id or "?", phone10, type_id)
        return new_id or None

    def set_call_transcript(self, call_uid: str, text: str) -> str | None:
        """«Транскрибация» — полный текст разговора на карточке звонка.

        Отдельно от `set_call_result`: то поле — короткий вердикт («заявка» /
        «не заявка» и почему), это — сам текст, чтобы не держать его только
        в комментарии к заявке (там неудобно искать и сверять).
        """
        if self.dry_run or not text.strip():
            return None
        call_id = self.find_call(call_uid)
        if not call_id:
            return None
        try:
            self._client.patch(f"telephony-calls/{call_id}", {"data": {
                "type": "telephony-calls", "id": call_id,
                "attributes": {"customs": {FIELD_TRANSCRIPT_CALL: text}},
            }})
            logger.info("звонок %s: транскрибация записана, %s символов", call_id, len(text))
            return call_id
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("звонок %s: транскрибация не записана: %s", call_id, exc)
            return None

    def update_customs(self, order_id: str, customs: dict[str, Any]) -> bool:
        """Дописать поля существующей заявки, не трогая ничего остального.

        Заявку завёл не робот: её создала телефонная интеграция Synergy в
        первую секунду звонка, а ведёт её менеджер. Поэтому здесь только
        `customs` — ни стадию, ни ответственного, ни название не трогаем.
        Пустые значения отбрасываем: затирать чужое пустотой нельзя.
        """
        payload = {k: v for k, v in (customs or {}).items() if v not in (None, "", [])}
        if self.dry_run or not payload:
            return False
        try:
            self._client.patch(f"orders/{order_id}", {"data": {
                "type": "orders", "id": str(order_id),
                "attributes": {"customs": payload},
            }})
            logger.info("заявка %s дописана: поля %s", order_id, ", ".join(sorted(payload)))
            return True
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("заявку %s дописать не вышло: %s", order_id, exc)
            return False

    def order_snapshot(self, order_id: str) -> dict[str, Any]:
        """Заявка как она сейчас в CRM: поля, связи (тип транспорта, этап, причина поражения), название, номер.
        Только чтение."""
        data = self._client.get(f"orders/{order_id}", include="transport-type,stage,loss-reason")
        item = data["data"]
        attrs = item.get("attributes") or {}
        by_type = {"transport-types": "transport-type", "order-stages": "stage", "order-loss-reasons": "loss-reason"}
        rels: dict[str, str] = {}
        for inc in data.get("included") or []:
            rel = by_type.get(inc.get("type"))
            if rel:
                rels[rel] = ((inc.get("attributes") or {}).get("name") or "").strip()
        return {"id": str(item["id"]), "number": attrs.get("number"), "name": attrs.get("name") or "",
                "customs": attrs.get("customs") or {}, "rels": rels, "transport": rels.get("transport-type", ""),
                "created_at": attrs.get("created-at") or ""}

    def set_order_fields(self, order_id: str, customs: dict[str, Any],
                         relations: dict[str, str] | None = None) -> tuple[bool, str]:
        """Записать в заявку поля со страницы обучения. Возвращает (записано, причина отказа).

        Пишем только то, что передали (пустое отброшено ещё в `training_fields.to_crm`).
        Связи (тип транспорта, этап, причина поражения) ставятся отдельными запросами к
        `orders/{id}/relationships/<имя>`: через атрибуты их не поставить.
        """
        from app.training_fields import REL_TYPES
        relations = relations or {}
        if self.dry_run:
            return False, "запись в CRM выключена"
        if not customs and not relations:
            return False, "нечего записывать"
        try:
            if customs:
                self._client.patch(f"orders/{order_id}", {"data": {
                    "type": "orders", "id": str(order_id), "attributes": {"customs": customs}}})
            for rel, rid in relations.items():
                self._client.patch(f"orders/{order_id}/relationships/{rel}",
                                   {"data": {"type": REL_TYPES[rel], "id": str(rid)}})
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("заявка %s: поля со страницы обучения не записались: %s", order_id, exc)
            return False, f"CRM отклонила запись: {exc}"
        logger.info("заявка %s: записаны поля %s%s", order_id, ", ".join(sorted(customs)),
                    (" + связи " + ", ".join(sorted(relations))) if relations else "")
        return True, ""

    def update_contact_customs(self, contact_id: str, customs: dict[str, Any]) -> bool:
        """Дописать кастомные поля контакта (не заявки) — например, ABC-разметку.

        Та же защита, что в `update_customs`: пустые значения отбрасываем,
        чтобы не затирать то, что уже стоит (в том числе ручные поля
        менеджера, которые мы сюда не передаём вовсе).
        """
        payload = {k: v for k, v in (customs or {}).items() if v not in (None, "", [])}
        if self.dry_run or not payload:
            return False
        try:
            self._client.patch(f"contacts/{contact_id}", {"data": {
                "type": "contacts", "id": str(contact_id),
                "attributes": {"customs": payload},
            }})
            logger.info("контакт %s дописан: поля %s", contact_id, ", ".join(sorted(payload)))
            return True
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("контакт %s дописать не вышло: %s", contact_id, exc)
            return False

    def set_contact_hint(self, contact_id: str, field: str, text: str) -> bool:
        """Положить подсказку в карточку контакта.

        Её видит менеджер во всплывающей карточке в момент звонка — и это
        единственное место, куда он смотрит, пока здоровается.
        """
        if self.dry_run or not text.strip() or not field:
            return False
        try:
            self._client.patch(f"contacts/{contact_id}", {"data": {
                "type": "contacts", "id": str(contact_id),
                "attributes": {"customs": {field: text}},
            }})
            return True
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("подсказка контакту %s не записана: %s", contact_id, exc)
            return False

    def post_comment(self, commentable_id: str, text: str, *, kind: str = "Order") -> bool:
        """Комментарий к заявке или контакту. Переводы строк — в <br>."""
        if self.dry_run:
            logger.info("сухой прогон: комментарий к %s %s не отправлен", kind, commentable_id)
            return False
        payload = {"data": {"type": "comments", "attributes": {
            "commentable-id": int(commentable_id),
            "commentable-type": kind,
            "body": text.replace("\n", "<br>"),
        }}}
        try:
            self._client.post("comments", payload)
            return True
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("комментарий к %s %s не ушёл: %s", kind, commentable_id, exc)
            return False


    def order_responsible(self, order_id: str) -> str | None:
        """Идентификатор ответственного за заявку.

        В нашей базе от ответственного лежит только имя, а задачу надо ставить
        на конкретного человека. Спрашиваем CRM: задач в день единицы, лишним
        обращением это не станет.
        """
        # `include` обязателен: без него связи приходят с пустым `data`.
        try:
            data = self._client.get(f"orders/{order_id}", include="responsible")
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("заявка %s не прочиталась: %s", order_id, exc)
            return None
        rels = ((data or {}).get("data") or {}).get("relationships") or {}
        ref = (rels.get("responsible") or {}).get("data")
        return str(ref["id"]) if ref else None

    def create_task(
        self, *, order_id: str, name: str, due_at: str, responsible_id: str,
        type_id: str, description: str = "", initiator_id: str = "",
    ) -> str | None:
        """Задача менеджеру по заявке. Возвращает её идентификатор.

        Метод `POST /diary-tasks` (не `/diaries`: тот отвечал 500 на любое тело). Подсказал разработчик Synergy 02.12.2026,
        проверено вживую 04.12.2026: тип задачи (5305 «Тёплые») и связь с заявкой ложатся, срок сохраняется как есть.
        `initiator_id` — автор задачи: без него Synergy ставит пустого, и задача не попадает в счёт «поставлено» личного дашборда
        (он считает по `initiator-id`).

        `due_at` — срок в ISO с часовым поясом, как его отдаёт CRM
        («2026-10-01T13:19:00.000+03:00»). Без пояса Synergy считает время по
        Гринвичу, и задача на утро встаёт на ночь.
        """
        attributes: dict[str, Any] = {"name": name[:250], "due-date": due_at}
        if description:
            attributes["description"] = description
        rels: dict[str, Any] = {
            "order": {"data": {"type": "orders", "id": str(order_id)}},
            "responsible": {"data": {"type": "users", "id": str(responsible_id)}},
            "diary-type": {"data": {"type": "diary-types", "id": str(type_id)}},
        }
        if initiator_id:
            rels["initiator"] = {"data": {"type": "users", "id": str(initiator_id)}}
        payload = {"data": {"type": "diary-tasks", "attributes": attributes, "relationships": rels}}
        if self.dry_run:
            logger.info("сухой прогон: задача «%s» по заявке %s на %s, ответственный %s",
                        name, order_id, due_at[:16], responsible_id)
            return None
        try:
            data = self._client.post_once("diary-tasks", payload)     # создание строки: без автоповтора на 429/таймауте
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("задача по заявке %s не завелась: %s", order_id, exc)
            return None
        task_id = str(((data or {}).get("data") or {}).get("id") or "")
        logger.info("задача %s заведена по заявке %s", task_id or "?", order_id)
        return task_id or None


def order_customs(analysis: dict[str, Any], transcript: str, summary: str = "",
                  caught: str = "", наша: bool = False) -> dict[str, Any]:
    """Поля заявки из разбора — те же, что у звонков с общих номеров.

    `caught` — метка «Пойманная с прослушки». Ставится и на свою заявку, и на
    чужую, которую мы дописали: по ней владелец находит нашу работу в CRM.

    `наша` — заявку **завели мы**, а не дописали чужую. Только в этом случае
    ставится признак «Создано ИИ»: пометить им заявку, которую менеджер завёл
    сам, значит приписать себе чужую работу и испортить счёт.
    """
    customs: dict[str, Any] = {FIELD_MARK: [MARK_AI]} if наша else {}
    if caught.strip():
        customs[FIELD_CAUGHT] = caught
    if summary.strip():
        customs[FIELD_SUMMARY] = summary
    if analysis.get("transport_type"):
        customs[FIELD_TRANSPORT] = [analysis["transport_type"]]
    if analysis.get("object_address"):
        customs[FIELD_ADDRESS] = analysis["object_address"]
    if transcript.strip():
        customs[FIELD_TRANSCRIPT] = transcript
    if analysis.get("rop_recommendations"):
        customs[FIELD_ROP_RECOMMENDATIONS] = analysis["rop_recommendations"]
    if analysis.get("manager_recommendations"):
        customs[FIELD_MANAGER_RECOMMENDATIONS] = analysis["manager_recommendations"]
    if analysis.get("call_score") is not None:
        customs[FIELD_CALL_SCORE] = analysis["call_score"]
    return customs


def lead_summary(call: dict[str, Any], screen: dict[str, Any], analysis: dict[str, Any]) -> str:
    """«Выжимка»: что просил клиент и что с этим делать — в несколько строк.

    Комментарий объясняет происхождение заявки, а выжимка отвечает на вопрос
    «что тут по делу»: её читают, когда разбирают очередь заявок.
    """
    lines = []
    request = screen.get("request") or analysis.get("summary") or ""
    if request:
        lines.append(f"Запрос: {request}")
    if analysis.get("transport_type"):
        lines.append(f"Техника: {analysis['transport_type']}")
    if analysis.get("object_address"):
        lines.append(f"Объект: {analysis['object_address']}")
    if analysis.get("client_price") is not None:
        lines.append(f"Цена клиента: {analysis['client_price']}")
    if analysis.get("our_price") is not None:
        lines.append(f"Назвали клиенту: {analysis['our_price']}")
    if screen.get("direction") == "out":
        lines.append(
            f"Источник: исходящий звонок {(call.get('started_at') or '')[:16].replace('T', ' ')}, "
            f"звонил {call.get('display_name') or call.get('vats_login') or 'неизвестно'}; "
            "заявка в CRM не была заведена."
        )
    else:
        lines.append(
            f"Источник: входящий звонок {(call.get('started_at') or '')[:16].replace('T', ' ')}, "
            f"принял {call.get('display_name') or call.get('vats_login') or 'неизвестно'}; "
            "заявка в CRM не была заведена."
        )
    if analysis.get("manager_recommendations"):
        lines.append(f"Что сделать: {analysis['manager_recommendations']}")
    return "\n".join(lines)


def lead_comment(call: dict[str, Any], screen: dict[str, Any], analysis: dict[str, Any]) -> str:
    """Комментарий к заявке: откуда она взялась и на чём основана.

    Человек, открывший заявку, должен за пять секунд понять: кто звонил, когда,
    кому, что просил — и увидеть цитату, по которой это решено.
    """
    when = (call.get("started_at") or "")[:16].replace("T", " ")
    исходящий = screen.get("direction") == "out"
    lines = [
        ("Заявка заведена разбором записи исходящего звонка — клиент попросил технику, "
         "менеджер заявку не оформил.") if исходящий else
        "Заявка заведена разбором записи входящего звонка — менеджер её не оформил.",
        f"Звонок: {when}, {call.get('duration_sec', 0)} с, "
        f"{'звонил' if исходящий else 'принял'} "
        f"{call.get('display_name') or call.get('vats_login') or 'неизвестно'}.",
        f"Клиент: {call.get('client_phone') or ''}.",
    ]
    if screen.get("request"):
        lines.append(f"Просьба клиента: {screen['request']}")
    if screen.get("quote"):
        lines.append(f"Цитата из записи: «{screen['quote']}»")
    if analysis.get("summary"):
        lines.append("")
        lines.append(analysis["summary"])
    return "\n".join(lines)


def call_result_text(verdict: dict[str, Any], is_lead: bool, *,
                     order_id: str = "", note: str = "") -> str:
    """Короткая строка для «Результат__» — что выяснилось по звонку.

    Не оценка разговора и не полный разбор — факт: заявка или нет, и почему.
    `is_lead` — уже посчитанное решение (`is_request and not about_existing`),
    не пересчитываем его здесь заново, чтобы текст не разошёлся с тем, что
    реально произошло со звонком.

    `note` — готовая причина отказа (блокировка по открытой заявке, контакт
    не нашёлся) — если она есть, остальная логика не нужна, пишем её как есть.
    """
    if note.strip():
        return note.strip()[:500]

    request = str(verdict.get("request") or "").strip()
    if not is_lead:
        if verdict.get("about_existing"):
            return "Не заявка — звонок по действующей аренде или заявке" + (
                f": {request}" if request else "")
        role = str(verdict.get("verify_role") or verdict.get("other_side") or "")
        if role in ("contractor", "ad_responder", "supplier", "our_search"):
            return "Не заявка — звонил исполнитель/подрядчик, не заказчик"
        if verdict.get("work_described_by") == "us" or verdict.get("asked_by") == "our_manager":
            return "Не заявка — наш менеджер искал технику у подрядчика"
        return ("Не заявка на технику" + (f": {request}" if request else "")
                if request or verdict.get("equipment")
                else "Не заявка на технику — запроса в разговоре не было")

    if order_id:
        return f"Заявка {order_id}" + (f": {request}" if request else "")
    return f"Запрос на технику: {request}" if request else "Запрос на технику, заявка не заведена"
