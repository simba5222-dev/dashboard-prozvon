import sys, json
from playwright.sync_api import sync_playwright
OUT='/home/claude/dashboard/docs/instructions/sources/crmimg/upd/'
BLUR = r"""(()=>{const re=/(\+?\d[\d\s\-()]{8,}\d)|ООО|ИП |АО |ЗАО|ПАО|@|^\d{10}$|^\d{12}$|Дарья|Усман/;
 const w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);const hit=[];
 while(w.nextNode()){const n=w.currentNode;if(re.test(n.textContent.trim())&&n.parentElement)hit.push(n.parentElement)}
 hit.forEach(e=>e.style.filter='blur(5px)');})()"""
MARK = r"""([text,num,dx,dy,nth,absx])=>{
 const w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);let k=0,el=null;
 while(w.nextNode()){const n=w.currentNode;if(n.textContent.trim()===text&&n.parentElement){const r=n.parentElement.getBoundingClientRect();if(r.width>0&&r.height>0){if(k++==nth){el=n.parentElement;break}}}}
 if(!el)return 'нет: '+text;
 const r=el.getBoundingClientRect();const d=document.createElement('div');
 d.textContent=num;d.style.cssText=`position:fixed;z-index:99999;left:${absx!==null?absx:r.left+dx}px;top:${r.top+r.height/2-13+dy}px;width:26px;height:26px;border-radius:13px;background:#e11d2e;color:#fff;font:700 15px Arial;display:flex;align-items:center;justify-content:center;box-shadow:0 0 0 2px #fff`;
 document.body.appendChild(d);return 'ok';}"""
def mk(pg, text, num, dx=-34, dy=0, nth=0, absx=None):
    r = pg.evaluate(MARK, [text, str(num), dx, dy, nth, absx])
    if r != 'ok': print(r)
with sync_playwright() as p:
    b=p.chromium.launch(); ctx=b.new_context(viewport={'width':1440,'height':1100},locale='ru-RU',storage_state='/tmp/claude-1001/s/626521537189/scratchpad/crm/state.json'); pg=ctx.new_page()
    # 1. карточка сделки (в работе)
    pg.goto('https://app.synergycrm.ru/deals/3644289'); pg.wait_for_timeout(7000)
    pg.evaluate(BLUR)
    mk(pg,'Этап',1,dx=-30,dy=-8)
    mk(pg,'Сделка',2,dx=4,dy=-30)  # вкладка слева (если найдётся)
    pg.screenshot(path=OUT+'u1_deal.png', clip={'x':0,'y':0,'width':1160,'height':420})
    # 2. вкладка «Сделка»: поля
    pg.goto('https://app.synergycrm.ru/deals/3644289'); pg.wait_for_timeout(6000)
    pg.mouse.click(300,125); pg.wait_for_timeout(2000); pg.evaluate(BLUR)
    for t,n in (('Юр лицо З',1),('Форма оплаты З',2),('Клиент',3),('ИНН З',4),('Ставка З',5),('Начало работ',6),('Окончание работ',7),('Исполнитель',8),('ИНН И',9),('Ставка И',10),('Транспорт',11),('Адрес объекта',12),('Часы З',13),('Сумма З',14)):
        mk(pg,t,n,absx=146)
    pg.screenshot(path=OUT+'u2_fields.png', clip={'x':0,'y':100,'width':405,'height':960})
    # 3. Файлы: загрузка
    pg.goto('https://app.synergycrm.ru/deals/3644478'); pg.wait_for_timeout(7000)
    pg.mouse.click(879,125); pg.wait_for_timeout(2500); pg.evaluate(BLUR)
    mk(pg,'Файлы',1,dx=18,dy=30); mk(pg,'Загрузить',2,dx=-34); mk(pg,'i.webp',3,dx=-34)
    pg.screenshot(path=OUT+'u3_files.png', clip={'x':406,'y':100,'width':754,'height':470})
    # 4. панель этапов
    pg.goto('https://app.synergycrm.ru/deals/3644289'); pg.wait_for_timeout(7000)
    pg.mouse.click(870,75); pg.wait_for_timeout(2500)
    mk(pg,'Период закрыт',1,dx=-34,dy=-22); mk(pg,'Работа завершена',2,dx=-34,dy=-22)
    pg.screenshot(path=OUT+'u4_stage.png', clip={'x':0,'y':0,'width':1380,'height':160})
    # 5. мониторинг с заполненной строкой
    pg.goto('https://app.synergycrm.ru/deals/3644192'); pg.wait_for_timeout(7000)
    pg.screenshot(path=OUT+'u5_monitor.png', clip={'x':0,'y':100,'width':405,'height':260})
    b.close()

# 6. Мониторинг: форма записи дня (ничего не сохраняем)
with sync_playwright() as p:
    b=p.chromium.launch(); ctx=b.new_context(viewport={'width':1440,'height':900},locale='ru-RU',storage_state='/tmp/claude-1001/s/626521537189/scratchpad/crm/state.json'); pg=ctx.new_page()
    pg.goto('https://app.synergycrm.ru/deals/3644289'); pg.wait_for_timeout(7000)
    pg.mouse.move(250,180); pg.wait_for_timeout(500)
    pg.screenshot(path=OUT+'u6_pencil.png', clip={'x':0,'y':100,'width':405,'height':140})
    pg.mouse.click(361,178); pg.wait_for_timeout(2500)
    pg.evaluate("([x,y,n])=>{const d=document.createElement('div');d.textContent=n;d.style.cssText=`position:fixed;z-index:99999;left:${x}px;top:${y}px;width:26px;height:26px;border-radius:13px;background:#e11d2e;color:#fff;font:700 15px Arial;display:flex;align-items:center;justify-content:center;box-shadow:0 0 0 2px #fff`;document.body.appendChild(d)}",[385,258,'1']); mk(pg,'Кол-во часов заказчика:',2,dx=-34); mk(pg,'Кол-во часов исполнителя:',3,dx=-34); pg.evaluate("([x,y,n])=>{const d=document.createElement('div');d.textContent=n;d.style.cssText=`position:fixed;z-index:99999;left:${x}px;top:${y}px;width:26px;height:26px;border-radius:13px;background:#e11d2e;color:#fff;font:700 15px Arial;display:flex;align-items:center;justify-content:center;box-shadow:0 0 0 2px #fff`;document.body.appendChild(d)}",[640,396,'4'])
    pg.screenshot(path=OUT+'u6_form.png', clip={'x':380,'y':48,'width':680,'height':390})
    b.close()
