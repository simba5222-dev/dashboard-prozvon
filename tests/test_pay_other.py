"""«Прочие» вручную (15.12.2026): перенос платежа, правило по плательщику, возврат, отмена правила."""
import sqlite3

import pytest

from app import payments_ui as pu


@pytest.fixture()
def env(tmp_path):
    c = sqlite3.connect(tmp_path / "t.db"); c.row_factory = sqlite3.Row
    c.executescript(pu.SCHEMA)
    c.create_function("ulower", 1, lambda v: v.lower() if isinstance(v, str) else v)
    cols = [r[1] for r in c.execute("PRAGMA table_info(pay_cache)")]
    def add(pid, inn, name, deal=None, direction="income"):
        vals = {k: None for k in cols}; vals.update(id=pid, direction=direction, deal_id=deal, payer_inn=inn, payer_name=name, amount=1000.0, op_at="2026-12-14T10:00:00", status="not_executed", doc1c="1C")
        c.execute(f"INSERT INTO pay_cache ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})", tuple(vals.values()))
    c.execute("CREATE TABLE IF NOT EXISTS cz_companies (inn TEXT, active INTEGER)")
    return c, add


def ids(c, tab):
    w, p = pu._where(tab, "", "", "", "", "")
    return {r["id"] for r in c.execute(f"SELECT id FROM pay_cache WHERE {w}", p)}


def test_manual_other_leaves_wait_and_goes_to_other(env):
    conn, add = env
    add("1", "7800000001", "ИТР ООО"); add("2", "7800000002", "Клиент ООО"); conn.commit()
    assert ids(conn, "wait") == {"1", "2"}
    conn.execute("INSERT INTO pay_other VALUES ('1','other',NULL,'Аня','t')"); conn.commit()
    assert ids(conn, "wait") == {"2"} and "1" in ids(conn, "other")


def test_rule_moves_existing_and_new_and_restored_is_not_retaken(env):
    conn, add = env
    add("1", "7800000001", "ИТР ООО"); add("2", "7800000001", "ИТР ООО"); add("3", "7800000002", "Другой"); conn.commit()
    conn.execute("INSERT INTO pay_other_rules (inn, name, active, user, ts) VALUES ('7800000001','',1,'Аня','t')"); conn.commit()
    assert pu.apply_other_rules(conn) == 2 and ids(conn, "wait") == {"3"}
    conn.execute("UPDATE pay_other SET state='restored' WHERE payment_id='2'"); conn.commit()   # помощник вернул
    add("4", "7800000001", "ИТР ООО"); conn.commit()
    assert pu.apply_other_rules(conn) == 1 and ids(conn, "wait") == {"2", "3"}


def test_rule_by_name_when_no_inn_and_deal_payments_untouched(env):
    conn, add = env
    add("1", None, "Частное лицо"); add("2", None, "частное лицо", deal="55"); conn.commit()
    conn.execute("INSERT INTO pay_other_rules (inn, name, active, user, ts) VALUES ('','Частное лицо',1,'Аня','t')"); conn.commit()
    assert pu.apply_other_rules(conn) == 1
    assert conn.execute("SELECT COUNT(*) FROM pay_other WHERE payment_id='2'").fetchone()[0] == 0


def test_cancelled_rule_no_longer_applies(env):
    conn, add = env
    add("1", "7800000001", "ИТР ООО"); conn.commit()
    conn.execute("INSERT INTO pay_other_rules (inn, name, active, user, ts) VALUES ('7800000001','',0,'Аня','t')"); conn.commit()
    assert pu.apply_other_rules(conn) == 0 and ids(conn, "wait") == {"1"}


def test_endpoints_mark_rule_restore_cancel(tmp_path):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    path = tmp_path / "e.db"
    c = sqlite3.connect(path); c.row_factory = sqlite3.Row; c.executescript(pu.SCHEMA)
    cols = [r[1] for r in c.execute("PRAGMA table_info(pay_cache)")]
    for pid, inn in (("1", "7800000001"), ("2", "7800000001"), ("3", "7800000009")):
        vals = {k: None for k in cols}; vals.update(id=pid, direction="income", payer_inn=inn, payer_name="ИТР" if inn.endswith("1") else "Иной", amount=1.0, op_at="2026-12-14T10:00:00", status="not_executed")
        c.execute(f"INSERT INTO pay_cache ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})", tuple(vals.values()))
    c.commit(); c.close()
    app = FastAPI(); app.include_router(pu.router); app.state.settings = SimpleNamespace(db_path=str(path))
    cl = TestClient(app)
    r = cl.post("/payments/api/1/other", json={"user": "Аня", "rule": True}).json()
    assert r["ok"] and r["moved"] == 2 and r["rule_id"]
    rules = cl.get("/payments/api/other-rules").json()["rules"]
    assert len(rules) == 1 and rules[0]["moved"] == 2 and rules[0]["inn"] == "7800000001"
    assert cl.post("/payments/api/2/other/clear", json={"user": "Аня"}).json()["ok"]
    assert cl.get("/payments/api/other-rules").json()["rules"][0]["moved"] == 1
    back = cl.post(f"/payments/api/other-rules/{r['rule_id']}/cancel", json={"restore": True}).json()
    assert back["returned"] == 1 and cl.get("/payments/api/other-rules").json()["rules"] == []
    assert cl.post("/payments/api/404/other", json={}).status_code == 404
