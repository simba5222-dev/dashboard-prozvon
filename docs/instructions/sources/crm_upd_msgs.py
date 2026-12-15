import html
from playwright.sync_api import sync_playwright
OUT='/home/claude/dashboard/docs/instructions/sources/crmimg/upd/'
def bubble(text, button=None, who="Techno-res"):
    t=html.escape(text).replace("\n","<br>")
    b=f'<div class="btn">{html.escape(button)}</div>' if button else ''
    return f'<div class="row"><div class="av">T</div><div><div class="who">{who}</div><div class="bub">{t}</div>{b}</div></div>'
CSS="""body{margin:0;background:#e9eef5;font-family:Arial,sans-serif}.wrap{padding:18px 18px 22px;width:520px}.row{display:flex;gap:10px;align-items:flex-start}
.av{width:38px;height:38px;border-radius:19px;background:#2F6FED;color:#fff;font-weight:700;display:flex;align-items:center;justify-content:center;flex:none}
.who{font-size:12px;color:#52607a;margin:0 0 3px 4px}.bub{background:#fff;border-radius:4px 16px 16px 16px;padding:11px 14px;font-size:15px;line-height:1.4;color:#1c2433;box-shadow:0 1px 2px rgba(0,0,0,.12);max-width:430px}
.btn{margin-top:6px;background:#fff;border-radius:10px;padding:9px 14px;font-size:14px;color:#2F6FED;text-align:center;font-weight:600;box-shadow:0 1px 2px rgba(0,0,0,.12);max-width:430px}
a{color:#2F6FED}"""
M={
 'm1_hello':bubble("Здравствуйте! Чтобы получать счета по своим сделкам, нажмите кнопку и отправьте свой номер телефона: я сверю его со списком сотрудников.","📱 Отправить мой номер"),
 'm2_connected':bubble("✅ Вы подключены как Иванов Иван. Счета по вашим сделкам будут приходить сюда."),
 'm3_noreport':bubble("⛔ Сделка №12345 возвращена на этап «Работаем»: во вкладке «Файлы» нет файлов.\nМенеджер: Иванов Иван\nПрикрепите рапорт во вкладку «Файлы» и снова переведите сделку на «Период закрыт».\nhttps://app.synergycrm.ru/deals/…"),
 'm4_wrong':bubble("⛔ Помощник (Анна) сообщил по сделке №12345: рапорт не тот.\nМенеджер: Иванов Иван\nСделка возвращена на этап «Работаем».\nПрикрепите правильный рапорт и снова переведите сделку на «Период закрыт».\nhttps://app.synergycrm.ru/deals/…"),
}
with sync_playwright() as p:
    b=p.chromium.launch(); pg=b.new_page(viewport={'width':560,'height':300})
    for k,v in M.items():
        pg.set_content(f'<style>{CSS}</style><div class="wrap" id="w">{v}</div>'); pg.wait_for_timeout(200)
        pg.locator('#w').screenshot(path=OUT+k+'.png')
    b.close()
