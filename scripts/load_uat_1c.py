"""Загрузка реализаций и поступлений 1С в «УАТ-Тест» (локальная база, ничего не пишем в 1С и Synergy).
    load_uat_1c.py --real real.json --inc incoming.json     (файлы — вывод onec_realizations.py и onec_incoming.py)
    load_uat_1c.py --numbers                                 (напечатать номера реализаций, которые надо запросить)"""
import argparse, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import uat_test
from app.config import get_settings

ap = argparse.ArgumentParser()
ap.add_argument("--real")
ap.add_argument("--inc")
ap.add_argument("--ex")
ap.add_argument("--exreq", action="store_true")
ap.add_argument("--state", action="store_true")
ap.add_argument("--until", default="")
ap.add_argument("--numbers", action="store_true")
ap.add_argument("--inreq", action="store_true")      # ИНН заказчиков сделок без номера реализации
ap.add_argument("--inn")                            # вывод onec_realizations_by_inn.py
a = ap.parse_args()
conn = uat_test._db(get_settings())
if a.state:
    r = conn.execute("SELECT v FROM uat_meta WHERE k='onec_rcpt_until'").fetchone()
    print(json.dumps({"rcpt_until": r[0] if r else ""}))
elif a.exreq:
    print(json.dumps(uat_test.onec_executor_request(conn), ensure_ascii=False))
elif a.ex:
    print(uat_test.store_executors(conn, json.load(open(a.ex))))
elif a.inreq:
    print(json.dumps(uat_test.onec_inn_request(conn), ensure_ascii=False))
elif a.inn:
    print(uat_test.store_real_inn(conn, json.load(open(a.inn))))
elif a.numbers:
    print(json.dumps(uat_test.onec_numbers(conn), ensure_ascii=False))
else:
    real = json.load(open(a.real)); inc = json.load(open(a.inc))
    print(uat_test.store_1c(conn, real, inc, a.until))
