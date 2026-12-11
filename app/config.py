"""Настройки дашборда. Все значения переопределяются переменными окружения."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DASH_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Что считаем ---
    plan_calls_per_day: int = Field(
        default=120, description="План исходящих звонков на менеджера в день."
    )
    talk_threshold_sec: int = Field(
        default=15,
        description="Граница между «не дозвонился» и «поговорил». Звонки короче "
        "в план не засчитываются, но из статистики не выбрасываются: по ним видно, "
        "сколько сил уходит вхолостую.",
    )
    card_window_min: int = Field(
        default=30,
        description="Сколько минут после звонка правка карточки считается "
        "сделанной по этому звонку. Значение нужно согласовать с владельцем.",
    )
    order_window_hours: int = Field(
        default=24,
        description="Сколько часов после звонка заявка считается заведённой по "
        "этому звонку. Шире, чем окно карточки: менеджер сперва звонит, а заявку "
        "оформляет, когда договорится об условиях.",
    )
    workday_start_hour: int = Field(default=9, description="Начало рабочего дня, час.")
    workday_end_hour: int = Field(default=18, description="Конец рабочего дня, час.")
    timezone_offset_hours: int = Field(
        default=3,
        description="Сдвиг местного времени от UTC. ВАТС отдаёт время в UTC, "
        "а смотреть на дашборд будут по московскому.",
    )

    # --- Источник: ВАТС МегаФон ---
    vats_url: str = Field(
        default="https://vats247306.megapbx.ru/crmapi/v1",
        description="База REST API ВАТС. Ключ уходит заголовком X-API-KEY.",
    )
    vats_api_token: str | None = Field(
        default=None, description="Ключ ВАТС из кабинета. Пусто — сбор звонков выключен."
    )
    poll_interval_sec: int = Field(
        default=300, description="Как часто опрашивать ВАТС, секунд."
    )

    # --- Источник: Synergy CRM ---
    synergy_url: str = Field(default="https://app.synergycrm.ru/api/v1")
    # Ссылка на карточку контакта в веб-интерфейсе Synergy — не угадываем
    # формат, владелец даёт его сам. {id} заменяется на contact_id из нашей
    # базы. Пусто — имя поставщика на экране остаётся просто текстом.
    synergy_contact_url: str = Field(default="")
    synergy_api_token: str | None = Field(
        default=None, description="Токен Synergy. Пусто — проверка карточек выключена."
    )
    synergy_group: str = Field(
        default="Теплый прозвон",
        description="Группа пользователей Synergy, чьи звонки контролируем.",
    )
    group_dept: str = Field(
        default="прозвон",
        description="Как отдел прозвона помечен в таблице сотрудников. Звонок "
        "считается звонком прозвона (`in_group = 1`) только у этих людей. "
        "С 18.09.2026 в той же таблице живёт и отдел продаж — их собирают "
        "ради поиска потерянных заявок, и в счётчики прозвона им нельзя.",
    )
    # Идентификаторы кастомных полей карточки контакта. Их номера берутся из
    # кабинета Synergy и у каждой установки свои — по памяти не угадать.
    field_need: str | None = Field(
        default="custom-30493",
        description="«Какую технику привлекаете?» — им и проверяем потребность.",
    )
    field_objects: str | None = Field(
        default="custom-30375", description="«Есть объект»."
    )
    field_objects_extra: str | None = Field(
        default="custom-30492",
        description="«Сколько ведете объектов?» — засчитываем, если заполнено любое из двух.",
    )
    field_inn: str | None = Field(
        default="custom-29901", description="«инн-комп» в карточке контакта."
    )

    synergy_min_interval_sec: float = Field(
        default=0.35,
        description="Минимальный промежуток между запросами к Synergy. Лимит там "
        "общий на аккаунт и делится с сервисом распознавания, который ходит туда же.",
    )
    synergy_retries: int = Field(default=5, description="Повторов при ответе 429.")

    # --- Входящие звонки менеджерам: поиск потерянных заявок ---
    sales_group: str = Field(
        default="Отдел продаж",
        description="Группа Synergy, чьи входящие проверяем. Клиент звонит "
        "менеджеру продаж напрямую, и если тот не завёл заявку, о просьбе "
        "не знает никто.",
    )
    sales_dept: str = Field(
        default="продажи",
        description="Как этот отдел помечен в таблице сотрудников.",
    )
    # --- Поиск техники: менеджер ищет технику у поставщиков под заявку ---
    search_group: str = Field(
        default="Поиск техники",
        description="Группа Synergy отдела поиска техники. Заведена владельцем "
        "22–23.09.2026 вместе с зонтичной группой «Фермеры». В самих "
        "«Фермерах» людей нет — это название отдела, а не рабочая группа, и "
        "правила по ней не найдут никого.",
    )
    search_dept: str = Field(
        default="поиск",
        description="Как этот отдел помечен в таблице сотрудников.",
    )
    search_sales_dept: str = Field(
        default="продажи",
        description="Отдел менеджеров, чьи исходящие исполнителям разбираются как "
        "поиск техники под заявку (15.11.2026). Фермеры (ключевые клиенты, "
        "прозвон, поиск) сюда не входят.",
    )
    transport_ai_mode: str = Field(
        default="propose",
        description="Что делать с техникой, которую исполнитель назвал, а в базе "
        "«Транспорт» её нет: off — ничего; propose — только записать предложение у "
        "себя (первая неделя, решение владельца 15.11.2026); create — создать "
        "карточку в Synergy со статусом «Добавлено ИИ».",
    )
    transport_ai_min_sure: int = Field(
        default=70,
        description="Ниже этой уверенности разбора (0-100) предложения по "
        "карточкам не делаем.",
    )
    link_ai_mode: str = Field(
        default="propose",
        description="Что делать со связью «звонок — заявка» (поле звонка "
        "custom-11360 в Synergy): off — ничего; propose — только запись у себя "
        "(неделя сверки с тем, что проставляет помощник); create — писать в "
        "Synergy.",
    )
    office_asr_url: str = Field(
        default="http://192.168.0.235:8088/transcribe",
        description="Офисный сервер распознавания (видеокарта, ~20x реального времени), доступен из Амстердама по "
        "WireGuard-туннелю pfsense. Страница обучения берёт отсюда черновик расшифровки с метками времени.",
    )
    office_asr_token: str = Field(default="", description="Токен офисного распознавания (заголовок X-Analysis-Token).")
    training_since: str = Field(
        default="2026-11-24",
        description="Страница обучения показывает только звонки с этой даты (ГГГГ-ММ-ДД, по Москве) "
        "и позже: решение владельца 24.11.2026 «берём только новые заявки с сегодняшнего дня».",
    )
    training_poll_sec: int = Field(
        default=60,
        description="Как часто (секунды) дашборд ищет в CRM новые заявки по звонкам для страницы обучения. 0 — не искать "
        "(тогда заявки приходят только вебхуком).",
    )
    training_hook_token: str = Field(
        default="",
        description="Секрет в адресе вебхука Synergy «заявка создана» (POST /training/hook/order?token=…). Пусто — вебхук отключён.",
    )
    training_crm_write: bool = Field(
        default=True,
        description="Страница обучения (24.11.2026): записывать поля, которые сотрудник "
        "заполнил после прослушки звонка, сразу в заявку в Synergy. False — только "
        "показывать, что было бы записано (аварийный выключатель).",
    )
    invoice_hook_token: str = Field(
        default="",
        description="Секрет в адресе вебхука кнопки «Запросить Счет» (25.11.2026). Пусто — вебхук отключён.",
    )
    invoice_auto: str = Field(default="off", description="Автосчёт после привязки счёта к сделке: off — выключен, show — PDF по данным 1С только владельцу (без отправки менеджеру); live — боевой: PDF менеджеру, если все проверки прошли.")
    auth_secret: str = Field(default="", description="Секрет подписи cookie входа (страница /login). Пусто — вход выключен.")
    auth_users_dir: str = Field(default="data/auth", description="Каталог с htpasswd-payments и htpasswd-uat (логины страницы входа).")
    auth_session_days: int = Field(default=180, description="Сколько суток действует вход на устройстве (продлевается при каждом открытии страницы).")
    cash_bind_mode: str = Field(default="live", description="Наличные: привязка приходов из группы к сделкам (платежи создаются в Synergy). off — привязка отключена, список остаётся.")
    cash_bank_id: str = Field(default="", description="Наличные: id счёта получателя («На счёт», account-bank-details) для платежей payment-type=cash; Synergy без него отвечает 422 «Выберите счет».")
    cash_since: str = Field(default="2026-11-16", description="С какой даты приходы из группы «Залоги» попадают в список «Наличные» (более ранние не показываем).")
    invoice_max_send: bool = Field(
        default=False,
        description="Отправлять запрос счёта в группу MAX. False — только записать в базу (сухой режим).",
    )
    invoice_fix_client: bool = Field(
        default=False,
        description="Запрос счёта: менять в сделке контакт на компанию контакта (по ИНН). False — только писать в журнал, что сделали бы.",
    )
    invoice_freight_create: bool = Field(
        default=False,
        description="Запрос счёта: создавать сделки на перевозку (трал) по полям «Нужна доставка?», «Кол-во рейсов», «Цена рейса». "
        "False — только писать в сообщении, что было бы создано.",
    )
    role: str = Field(
        default="all",
        description="Роль запуска: all (всё, как до переноса), finance (платежи, счета, УАТ-Тест, вебхуки по счетам — офисный сервер) "
        "или calls (звонки и заявки). См. app/roles.py.",
    )
    pay_post_async: bool = Field(
        default=True,
        description="Разнос платежа: пересчёт сумм сделок и счетов делать в фоне, чтобы помощник не ждал (запись в Synergy идёт секундами). "
        "False — всё в самом запросе, как было до 30.11.2026.",
    )
    invoice_clear_fields: bool = Field(
        default=False,
        description="После успешного запроса счёта очищать в сделке «Кол-во ед», «Ед», «Чем везем», «Кол-во рейсов», «Цена рейса» "
        "(по одной сделке бывает несколько счетов, 26.11.2026). False — поля не трогаем.",
    )
    period_close_enabled: bool = Field(
        default=False,
        description="Вебхук «сделка переведена на Период закрыт / Работа завершена»: считать и сообщать владельцу (режим показа, 26.11.2026).",
    )
    period_upd_auto: bool = Field(default=False, description="При закрытии периода сам отправлять помощнику запрос УПД с рапортом.")
    period_create_deal: bool = Field(default=False, description="При закрытии периода создавать новую сделку (не для «Работа завершена»).")
    period_transfer: bool = Field(default=False, description="Переносить остаток в новую сделку: переплату разбиением платежей, долг поправкой.")
    period_status: bool = Field(default=False, description="Ставить статусы сделок: «ДОЛГ !!!», «Оплачено» при закрытии периода, «Счет выставлен» при привязке счёта.")
    period_notify_manager: bool = Field(default=True, description="Присылать итог закрытия периода ответственному менеджеру в личку MAX (если подключил бота).")
    period_return_stage: str = Field(default="15770", description="Этап, на который возвращается сделка, если рапорта нет или помощник сообщил, что рапорт не тот (по умолчанию «Работаем»).")
    pay_new_to_work: bool = Field(default=True, description="После разноски платежа (и привязки наличных) сделку на этапе «Новый» переводить на «Работаем» (решение владельца 08.12.2026).")
    pay_set_paid_status: bool = Field(default=True, description="После разноски платежа (и привязки наличных) ставить сделке статус «Оплачено» (решение владельца 09.12.2026). «ДОЛГ !!!» ставит scripts/debt_status.py.")
    period_unlock_field: str = Field(default="", description="Поле сделки (например custom-12345), которым в CRM включается «запрет редактирования»: перед возвратом этапа в него пишется period_unlock_value. Пусто — снимать нечем.")
    period_unlock_value: str = Field(default="", description="Что записать в period_unlock_field, чтобы снять запрет (пусто — очистить поле).")
    invoice_autobind: str = Field(default="off", description="Автопривязка счёта 1С к сделке по запросу менеджера (ИНН, сумма, адрес, дата работ): off — выключена, show — только план владельцу в MAX, on — привязывает сама.")
    payment_auto: str = Field(default="off", description="Автопривязка платежа к сделкам по номеру счёта в назначении: off — выключена, show — только план владельцу в MAX, ничего не пишет, on — разносит сама.")
    period_notify_user: str = Field(default="15348652", description="Кому в личку MAX слать отчёт о закрытии периода (user_id).")
    invoice_chat_id: str = Field(default="", description="Номер группы MAX «Счета менеджеров».")
    max_token: str = Field(default="", description="Токен бота MAX (тот же, что у /home/claude/max).")
    max_api: str = Field(default="https://platform-api2.max.ru", description="База API MAX.")
    link_max_age_days: int = Field(
        default=14,
        description="Заявка старше этого к моменту звонка под него не подбирается.",
    )
    search_voice_model: str = Field(
        default="",
        description="Запасной путь для разговоров поиска техники: `whisper-1` "
        "отправит их в OpenAI отдельной дорогой. Пусто — общий сервис "
        "распознавания, как у всех остальных веток.\n\n"
        "Стояло `whisper-1`, потому что местная модель на коротком телефонном "
        "звуке давала «На сколько семена?» вместо «На сколько смена?», и сверка "
        "техники по такому тексту была бессмысленна. 29.09.2026 общий сервис "
        "переведён на Яндекс, который на названиях техники точнее обоих, и "
        "отдельный путь стал не нужен. Заодно это было единственное место, где "
        "звук уходил за пределы наших серверов.",
    )
    search_min_duration_sec: int = Field(
        default=8,
        description="Короче этого разговоры поисковика не разбираем. Порог "
        "намеренно ниже общего: у поиска техники средний состоявшийся звонок "
        "23.09.2026 длился 17 секунд, и при общем пороге в минуту разбор не "
        "взял бы ни одного разговора. «Самосвал есть, экскаватора нет» "
        "укладывается в восемь секунд.",
    )

    openai_topup_usd: float = Field(
        default=0.0,
        description="Сколько денег положено на счёт OpenAI в последний раз, "
        "долларов. Баланс через API не узнать: его отдают только админскому "
        "ключу, а рабочий не видит. Поэтому остаток считаем сами — по своему "
        "учёту расхода. Ноль — счётчик остатка не показывается.",
    )
    openai_topup_at: str | None = Field(
        default=None,
        description="Дата последнего пополнения, ГГГГ-ММ-ДД. С неё считается "
        "потраченное.",
    )
    field_contact_hint: str | None = Field(
        default=None,
        description="Поле «Подсказка» в карточке контакта, например custom-30700. "
        "Туда кладётся короткая выжимка для менеджера: о чём клиент говорил "
        "в прошлый раз, что брал, что спросить. Пусто — подсказки не пишутся.",
    )
    inbound_hook_token: str | None = Field(
        default=None,
        description="Ключ приёмника звонков из ВАТС. Российский сервер стучится "
        "с ним в /api/inbound-call сразу после разговора. Пусто — приёмник "
        "выключен, и звонки берутся только опросом CRM.",
    )
    inbound_min_duration_sec: int = Field(
        default=10,
        description="Входящие короче не смотрим.\n\n"
        "Было 40 секунд — порог выбрал владелец 17.09.2026 по таблице «сколько "
        "останется и сколько это часов счёта», когда распознавание считала "
        "местная модель и упиралась в процессор. 29.09.2026 снижено до 10 по "
        "его же решению: распознаёт Яндекс, и цена вопроса другая.\n\n"
        "Считали на живой неделе: при 40 секундах разговоров 485, при 10 — 809. "
        "Вдвое больше звонков, но звука всего на четверть — короткие и есть "
        "короткие. Лишние 160 ₽ и 10 долларов в месяц.",
    )
    inbound_wait_hours: int = Field(
        default=0,
        description="Сколько ждать после звонка, прежде чем считать заявку "
        "незаведённой. Было 3 часа — давали менеджеру время дойти до CRM. "
        "18.09.2026 решением владельца сведено к нулю: за три часа заказчик "
        "находит технику в другом месте, и заявка нужна в момент разговора. "
        "Дубля это не создаёт — перед записью заявки CRM спрашивается заново, "
        "не оформил ли менеджер её сам, пока мы считали.",
    )
    outbound_mode: str = Field(
        default="show",
        description="Поток 5 (09.12.2026): просев исходящих звонков менеджеров — "
        "не попросил ли собеседник технику. off — выключен; show — только "
        "считает и показывает на странице «Заявки из исходящих»; live — ещё и "
        "заводит заявки в CRM.",
    )
    outbound_depts: str = Field(
        default="продажи,прозвон",
        description="Отделы, чьи исходящие просеиваются потоком 5. Поиск не "
        "входит (звонит исполнителям), ключевые клиенты — по решению владельца пока нет.",
    )
    outbound_min_sec: int = Field(default=30, description="Короче этого исходящие не просеиваем.")
    outbound_min_confidence: int = Field(
        default=60, description="Ниже этой уверенности находка не считается заявкой.")
    order_recent_days: int = Field(
        default=3,
        description="Правило «продолжение существующей заявки» (09.12.2026): "
        "заявка клиента на ту же технику, заведённая за столько последних дней, "
        "считается продолжающейся, даже если её уже закрыли. Новую по такому "
        "звонку не заводим. 0 — отключить.",
    )
    order_active_days: int = Field(
        default=30,
        description="Сколько дней заявка считается живой. Открытая заявка "
        "клиента останавливает создание новой — но только пока её трогают. "
        "Стадию закрывают лишь «Сделка» и «Сделка провалена», поэтому "
        "заброшенный «Новый» висит открытым годами: в базе нашлись такие "
        "возрастом 139, 169 и 836 дней. Без срока они молча съедали бы новые "
        "запросы от старых клиентов — а это ровно те заказы, про которые "
        "менеджер и забывает. Считаем по «когда последний раз трогали».",
    )
    inbound_order_window_hours: int = Field(
        default=24,
        description="В каком окне после звонка заявка считается заведённой по нему.",
    )

    # --- Разбор разговоров ---
    asr_url: str = Field(
        default="http://127.0.0.1:8080",
        description="Сервис распознавания на этом же сервере.",
    )
    prod_lookup_url: str | None = Field(
        default=None,
        description="Ручка /lookup-records на боевом сервере (91-220-109-49.nip.io) — "
        "ссылки на запись из истории ВАТС напрямую, для звонков, которые до нас "
        "дошли только через опрос Synergy. 08.10.2026.",
    )
    prod_lookup_token: str | None = Field(
        default=None,
        description="Секрет к /lookup-records — тот же, что ASR_LOOKUP_RECORDS_TOKEN "
        "в .env боевого сервера.",
    )
    transcribe_min_duration_sec: int = Field(
        default=60,
        description="Не распознавать звонки короче. Короткие почти не несут "
        "содержания, а процессорное время съедают. 0 — распознавать все.",
    )
    transcribe_enabled: bool = Field(
        default=False,
        description="Разбор разговоров выключен по умолчанию: на 4 ядрах он "
        "не помещается в сутки при плане 120 звонков. Расчёт в PLAN.md.",
    )
    asr_timeout_sec: float = Field(
        default=900.0,
        description="Сколько ждать распознавание одной записи. Двухминутный "
        "разговор на модели small считается около полутора минут.",
    )
    records_dir: str = Field(
        default="data/records",
        description="Куда складывать скачанные записи разговоров.",
    )
    record_ssh_host: str | None = Field(
        default="user@192.168.0.235",
        description="Российский сервер, с которого доступен ВАТС — из Амстердама "
        "напрямую недоступен, МегаФон пускает только российские адреса, поэтому "
        "запрос уходит оттуда. Питерский 91.220.109.49 выключен владельцем "
        "27.10.2026; с 09.11.2026 здесь сервер «офис» (туннель WireGuard pfsense "
        "должен быть подняты — `sudo wg-quick up pfsense`).",
    )
    record_ssh_key: str | None = Field(
        default="/home/agent/.ssh/office_ed25519",
        description="Ключ к этому серверу. Читается только пользователем agent, "
        "поэтому скачивание записей запускается под ним, а разбор — под claude. "
        "Публичная часть добавлена в ~user/.ssh/authorized_keys на офисном "
        "сервере 09.11.2026 (до этого там была только парольная авторизация).",
    )
    openai_api_key: str | None = Field(
        default=None, description="Ключ OpenAI. Пусто — разбор расшифровок выключен."
    )
    analysis_model: str = Field(
        default="gpt-4o",
        description="Модель для разбора расшифровки. На сравнении gpt-4o-mini "
        "не вытаскивала из разговора ничего: возвращала «потребность не "
        "прозвучала» там, где клиент называл и технику, и объект.",
    )
    anthropic_api_key: str | None = Field(
        default=None,
        description="Ключ Claude (Anthropic). Нужен для вовлечённости менеджера "
        "(custom-30756/30757) — владелец явно попросил 27.10.2026, чтобы эту "
        "оценку давала та же модель, что уже разбирала заявки Ткачевина "
        "лично, а не более узкий/дешёвый движок.",
    )
    anthropic_model: str = Field(
        default="claude-sonnet-5-5",
        description="Модель Claude для вовлечённости менеджера.",
    )
    # --- Авито (интеграция с API, с 17.11.2026; описание — docs/avito-api.md) ---
    avito_client_id: str | None = Field(
        default=None,
        description="client_id приложения Авито («Для профессионалов → API»). Профиль «СК Техноресурс».",
    )
    avito_client_secret: str | None = Field(
        default=None,
        description="client_secret приложения Авито. Если выпустить новый в кабинете, старый перестаёт работать.",
    )
    avito_user_id: str | None = Field(
        default=None,
        description="Номер профиля Авито (GET /core/v1/accounts/self); нужен в путях мессенджера.",
    )
    asr_analysis_token: str | None = Field(
        default=None,
        description="Ключ к ручке /analyze сервиса распознавания. Разбор для "
        "CRM идёт через неё — той же схемой, что и звонки с общих номеров, "
        "чтобы поля заявки заполнялись одинаково.",
    )
    crm_lead_order_name: str = Field(
        default="Пойманная с прослушки",
        description="Название заявки, которую заводит разбор входящего звонка.",
    )
    crm_lead_responsible: str | None = Field(
        default=None, description="Пользователь Synergy, ответственный за такие заявки."
    )
    crm_lead_stage: str = Field(
        default="Новый", description="Стадия, в которую кладём пойманную заявку."
    )

    # --- Разбор почты info@ (аренда техники, нерудные материалы), 15.10.2026 ---
    mail_intake_host: str = Field(
        default="mail.techno-res.ru", description="Почтовый сервер (mailcow), IMAP/993."
    )
    mail_intake_user: str | None = Field(
        default=None, description="Ящик, который слушаем — info@techno-res.ru."
    )
    mail_intake_password: str | None = Field(
        default=None,
        description="Отдельный app-password (только imap_access), не веб-пароль ящика.",
    )
    mail_intake_responsible_id: str | None = Field(
        default=None, description="Кого ставить ответственным по заявкам с почты."
    )
    mail_intake_order_name: str = Field(
        default="Заявка с почты info@",
        description="Название заявки, которую заводит разбор письма.",
    )
    mail_intake_engine: str = Field(
        default="yandex",
        description="Чем разбирать письма: yandex или openai. По умолчанию — "
        "yandex, как и у остальных живых потоков проекта (дешевле, и у "
        "рабочего ключа OpenAI 15.10.2026 кончились кредиты).",
    )
    mail_intake_model: str = Field(
        default="yandexgpt-lite",
        description="Модель для разбора письма. Текст письма чище расшифровки "
        "звонка, поэтому мини-модели должно хватать.",
    )
    screen_engine: str = Field(
        default="openai",
        description="Чем просеивать входящие: openai или yandex. Переключается "
        "настройкой, а не правкой кода — чтобы можно было вернуться, если "
        "вторая голова окажется хуже на живом потоке.",
    )
    prozvon_engine: str = Field(
        default="openai",
        description="Чем разбирать содержание звонков прозвона: openai или yandex. "
        "Отдельно от screen_engine — у потоков разные задачи и разная история "
        "точности, переключаются порознь.",
    )
    search_engine: str = Field(
        default="openai",
        description="Чем разбирать содержание звонков поиска техники (какую технику "
        "назвал поставщик): openai или yandex. Расшифровка этого потока уже на "
        "Яндексе с 29.09.2026 через общий сервис — эта настройка касается только "
        "последнего шага, сверки услышанного со справочником.",
    )
    search_sales_engine: str = Field(
        default="claude",
        description="Чем разбирать звонки менеджеров продаж исполнителям (канал «поиск "
        "техники по заявке»): claude или та же голова, что search_engine. Claude — потому что "
        "слабая голова путает заказчика с исполнителем (проба 15.11.2026). Нужен "
        "ANTHROPIC_API_KEY; без ключа канал падает обратно на search_engine.",
    )
    order_analysis_engine: str = Field(
        default="openai",
        description="Чем разбирать судьбу заявки (проваленные/живые, "
        "dashboard-order-analysis.timer, 06:30 МСК): openai или yandex. "
        "Отдельная настройка — у этого разбора свой промпт и своя цена ошибки.",
    )
    engagement_engine: str = Field(
        default="yandex",
        description="Чем ставить балл вовлечённости менеджера и совет ИИ "
        "(custom-30756/custom-30757, dashboard-engagement.timer, каждые 30 "
        "мин, все заявки всех потоков). Владелец 27.10.2026 сначала выбрал "
        "Claude, затем в тот же день вернул обратно на yandex — ключ "
        "Anthropic не заводили. Поддержка engine=\"claude\" в "
        "_спросить_голову() осталась в коде (app/analyzer.py), не вырезана: "
        "можно включить в любой момент, когда понадобится, без правок кода.",
    )
    engagement_since: str = Field(
        default="2026-10-19",
        description="С какой даты создания заявки включать её в оценку "
        "вовлечённости — решение владельца от 27.10.2026, более старые "
        "заявки не трогаем.",
    )
    manager_digest_engine: str = Field(
        default="claude",
        description="Чем писать текст сводного отчёта владельцу по "
        "менеджерам (dashboard-manager-digest-daily/weekly.timer). Это "
        "синтез уже посчитанных чисел (звонки, заявки, вовлечённость), не "
        "разбор сырых разговоров — дёшево в любом случае, но Claude лучше "
        "сравнивает менеджеров между собой в одном связном тексте.",
    )

    crm_task_type: str = Field(
        default="5305",
        description="Тип задачи в CRM для поручений по заявке. Владелец выбрал "
        "5305 «Теплые» 30.09.2026 — тем же типом менеджеры пользуются сами. "
        "Второй существующий тип — 5304 «Текущая заявка»; новый через API "
        "не завести, только руками в кабинете.",
    )
    crm_task_hour: int = Field(
        default=10,
        description="На какой час ставить срок задачи, если в разговоре назвали "
        "только день.",
    )

    yandex_api_key: str | None = Field(
        default=None,
        description="Ключ SpeechKit. Российское распознавание: записи "
        "разговоров не покидают страну, и это главный довод за него.",
    )
    yandex_geocoder_key: str | None = Field(
        default=None,
        description="Ключ API Геокодера Яндекс Карт -- отдельный продукт, "
        "ключ SpeechKit для него не подходит. Получен 21.10.2026 для потока "
        "«подбор техники» (фильтр предложений по расстоянию от объекта).",
    )
    yandex_folder: str | None = Field(
        default=None, description="Каталог Yandex Cloud, в котором живёт сервисный аккаунт."
    )
    yandex_model: str = Field(
        default="yandexgpt-lite",
        description="Какой головой разбирать разговоры. Замер 29.09.2026 на "
        "двенадцати разговорах: Pro, Lite и gpt-4o назвали технику одинаково "
        "все двенадцать раз и ни разу не разошлись в том, просил ли клиент "
        "технику. Pro при этом вшестеро дороже Lite и даёт более куцые "
        "выжимки. Поэтому Lite.",
    )
    yandex_assistant_id: str | None = Field(
        default=None,
        description="Ассистент Яндекса с доступом к нашей базе знаний. Им идёт "
        "разбор разговоров: модель российская, память российская, за границу "
        "не уходит ничего.",
    )
    yandex_sa_id: str | None = Field(
        default=None, description="Сервисный аккаунт `speechkit`. Нужен для ключей к хранилищу."
    )

    own_company: str = Field(
        default="Техно-Ресурс",
        description="Как называется наша компания. Нужно разбору: без этого "
        "модель принимает наше же название в речи клиента за конкурента.",
    )

    # --- Прочее ---
    db_path: str = Field(default="data/dashboard.db")

    watchdog_bot_token: str | None = Field(
        default=None,
        description="Токен отдельного бота @technores_storozh_bot — только для "
        "алертов сторожа потоков, в один канал с владельцем. Не путать с ботами "
        "в telegram/ispolniteli — у сторожа своя задача и свой токен.",
    )
    watchdog_chat_id: int | None = Field(
        default=None, description="Канал «Сторож звонков», куда уходят алерты."
    )
    transport_report_chat_id: int | None = Field(
        default=None,
        description="Группа «Транспорт СРМ» (бот сторожа добавлен туда "
        "03.11.2026) — сюда уходит ежедневный отчёт по добавленной технике.",
    )

    demo_mode: bool = Field(
        default=True,
        description="Наполнять базу показательными данными, если настоящих "
        "источников нет. Демо-строки помечены и на дашборде видны как демо.",
    )
    log_level: str = "INFO"

    # Пустая строка в .env означает «не задано», иначе /health врёт о настройках.
    @field_validator(
        "vats_api_token", "synergy_api_token", "openai_api_key", "anthropic_api_key",
        "avito_client_id", "avito_client_secret", "avito_user_id",
        "asr_analysis_token", "crm_lead_responsible", "watchdog_bot_token",
        "prod_lookup_url", "prod_lookup_token",
        "yandex_api_key", "yandex_folder", "yandex_sa_id", "yandex_assistant_id",
        "yandex_geocoder_key",
        "record_ssh_host", "record_ssh_key",
        "field_need", "field_objects", "field_objects_extra", "field_inn",
        "mail_intake_user", "mail_intake_password", "mail_intake_responsible_id",
        mode="before",
    )
    @classmethod
    def _empty_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def vats_configured(self) -> bool:
        return bool(self.vats_api_token)

    @property
    def synergy_configured(self) -> bool:
        return bool(self.synergy_api_token)

    @property
    def analysis_configured(self) -> bool:
        return bool(self.openai_api_key)

    @property
    def mail_intake_configured(self) -> bool:
        return bool(self.mail_intake_user and self.mail_intake_password)

    @property
    def yandex_stt_configured(self) -> bool:
        return bool(self.yandex_api_key and self.yandex_folder)

    @property
    def card_fields_configured(self) -> bool:
        return all((self.field_need, self.field_objects, self.field_inn))


@lru_cache
def get_settings() -> Settings:
    return Settings()
