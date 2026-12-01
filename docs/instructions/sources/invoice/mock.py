import html
from playwright.sync_api import sync_playwright

def b(who, text, side="l", time="10:42", bot=False, file=None, kb=None):
    t = html.escape(text).replace("\n", "<br>")
    f = f'<div class="file"><span class="fi">PDF</span><span>{html.escape(file)}</span></div>' if file else ""
    k = f'<div class="kb">{html.escape(kb)}</div>' if kb else ""
    return f'<div class="row {side}"><div class="bub {side}"><div class="who">{html.escape(who)}</div>{t}{f}<div class="tm">{time}</div></div>{k}</div>'

def shot(title, sub, body):
    return f'<div class="shot"><div class="ribbon">ПРИМЕР</div><div class="head"><div class="av">{html.escape(title[0])}</div><div><b>{html.escape(title)}</b><div class="sub">{html.escape(sub)}</div></div></div><div class="chat">{body}</div></div>'

REQ = ("🧾 Запрос счёта по сделке №12345\nКлиент: ООО «Строй-Пример» ИНН : 7800000000\nТранспорт: Экскаватор погрузчик\nНачало работ: 02.12.2026\n"
       "Адрес объекта: г Санкт-Петербург, пр-кт Славы, 10\nЦ наша: 3375.0\nКол-во ед: 8\nЕд: Час\nСумма за услугу: 27 000 ₽\n"
       "https://app.synergycrm.ru/deals/1234567\nМенеджер(ы): Иванов Иван\n\n💰 ИТОГО к счёту: 27 000 ₽")
REQ2 = ("🧾 Запрос счёта по сделке №12345\nКлиент: ООО «Строй-Пример» ИНН : 7800000000\nТранспорт: Экскаватор погрузчик\nНачало работ: 02.12.2026\n"
        "Адрес объекта: г Санкт-Петербург, пр-кт Славы, 10\nЦ наша: 3375.0\nКол-во ед: 8\nЕд: Час\nСумма за услугу: 27 000 ₽\n"
        "https://app.synergycrm.ru/deals/1234567\nМенеджер(ы): Иванов Иван\n\n🚚 Доставка (отдельно от основной услуги)\nЧем везем: Трал\n"
        "Кол-во рейсов: 2\nЦена рейса: 8000\nСделки на перевозку: №12346, №12347\n\n💰 ИТОГО к счёту: 43 000 ₽\n   услуга 27 000 ₽ + доставка 16 000 ₽ (рейсов 2 × 8 000 ₽)")
shots = {
 "m1_group_request": shot("Счета менеджеров", "группа MAX", b("Techno-res", REQ, bot=True)),
 "m2_group_request_delivery": shot("Счета менеджеров", "группа MAX", b("Techno-res", REQ2, bot=True)),
 "m3_manager_confirm": shot("Techno-res", "личный чат с ботом", b("Techno-res", "Заявка на оформление счёта для «ООО «Строй-Пример»» за «Экскаватор погрузчик» на сумму 27 000 ₽ отправлена.", bot=True)),
 "m4_group_reply": shot("Счета менеджеров", "группа MAX",
    b("Techno-res", "🧾 Запрос счёта по сделке №12345\nКлиент: ООО «Строй-Пример» ИНН : 7800000000\n… (запрос, как выше) …", bot=True, time="10:42") +
    b("Помощник", "", side="r", time="10:51", file="СКБП-001234.pdf") +
    b("Techno-res", "🔗 Счёт СКБП-001234 привязан к сделке №12345 в CRM (покупатель — ООО «Строй-Пример»).\nСтатус сделки «Счет выставлен» поставлен", bot=True, time="10:51") +
    b("Techno-res", "✅ Счёт отправлен менеджеру: Иванов И.", bot=True, time="10:51")),
 "m5_manager_file": shot("Techno-res", "личный чат с ботом", b("Techno-res", "🧾 Счёт по сделке https://app.synergycrm.ru/deals/1234567\nСКБП-001234.pdf", bot=True, time="10:51", file="СКБП-001234.pdf")),
 "m6_register": shot("Techno-res", "личный чат с ботом",
    b("Techno-res", "Здравствуйте! Чтобы получать счета по своим сделкам, нажмите кнопку и отправьте свой номер телефона: я сверю его со списком сотрудников.", bot=True, time="09:15", kb="📱  Отправить мой номер") +
    b("Вы", "(контакт с вашим номером)", side="r", time="09:15") +
    b("Techno-res", "✅ Вы подключены как Иванов И. Счета по вашим сделкам будут приходить сюда.", bot=True, time="09:15")),
 "m7_warnings": shot("Счета менеджеров", "группа MAX",
    b("Techno-res", "⚠️ Запрос счёта по сделке №12345 НЕ отправлен: не заполнено «Кол-во ед» (и нет доставки). Менеджер: Иванов Иван. Заполните поля и нажмите кнопку ещё раз.", bot=True) +
    b("Techno-res", "❌ Счёт не привязан и менеджеру не отправлен (сделка №12345):\n- покупатель в счёте — ООО «Другая» (ИНН 7800000001), а в сделке ИНН 7800000000\nПришлите правильный счёт ответом на запрос.", bot=True, time="10:53") +
    b("Techno-res", "⏳ Иванов И. ещё не подключил бота: пусть откроет личный чат с «Techno-res», нажмёт «Старт» и отправит свой номер телефона. Счёт отправится сам.", bot=True, time="10:54")),
}
CSS = """
body{margin:0;background:#e9edf3;font:15px/1.4 -apple-system,'Segoe UI',Arial,'Noto Color Emoji',sans-serif;padding:20px}
.shot{width:560px;background:#fff;border-radius:14px;overflow:hidden;position:relative;margin:0 0 24px;box-shadow:0 2px 10px rgba(0,0,0,.12)}
.ribbon{position:absolute;right:10px;top:10px;background:#fff1dc;color:#a04a00;font-size:11px;font-weight:700;padding:2px 8px;border-radius:99px;z-index:2}
.head{display:flex;gap:10px;align-items:center;padding:10px 14px;border-bottom:1px solid #e3e7ee;background:#f7f9fc}
.av{width:38px;height:38px;border-radius:50%;background:#1d5fd6;color:#fff;display:grid;place-items:center;font-weight:700}
.sub{font-size:12px;color:#6b7686}
.chat{padding:14px;background:#eef2f8}
.row{margin:0 0 10px}.row.r{text-align:right}
.bub{display:inline-block;max-width:92%;text-align:left;padding:8px 12px;border-radius:14px;background:#fff;box-shadow:0 1px 1px rgba(0,0,0,.08)}
.bub.r{background:#d9e8ff}
.who{font-size:12px;font-weight:700;color:#1d5fd6;margin-bottom:3px}
.tm{font-size:11px;color:#8a97a8;text-align:right;margin-top:3px}
.file{display:flex;gap:8px;align-items:center;margin-top:6px;padding:6px 8px;background:#f2f5fa;border-radius:8px;font-size:13px}
.fi{background:#d23c3c;color:#fff;font-size:10px;font-weight:700;padding:3px 5px;border-radius:4px}
.kb{margin-top:6px;display:inline-block;background:#1d5fd6;color:#fff;padding:8px 18px;border-radius:10px;font-size:14px}
"""
with sync_playwright() as p:
    br = p.chromium.launch()
    pg = br.new_page(viewport={"width": 640, "height": 900}, device_scale_factor=2)
    pg.set_content("<html><head><meta charset='utf-8'><style>" + CSS + "</style></head><body>" + "".join(f'<div id="{k}">{v}</div>' for k, v in shots.items()) + "</body></html>")
    pg.wait_for_timeout(500)
    for k in shots:
        pg.locator(f"#{k} .shot").screenshot(path=f"{k}.png")
    br.close()
print("ok")
