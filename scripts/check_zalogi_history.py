#!/usr/bin/env python
"""Проверка разбора группы «ЗАЛОГИ 2.0» за период: что распознано, что нет. ТОЛЬКО ЧТЕНИЕ группы, в базу ничего не пишет.

    sudo -u claude flock -w 120 /home/claude/telegram/tools/session.lock /home/claude/telegram/tools/.venv/bin/python scripts/check_zalogi_history.py --since 2026-06-08
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import load_zalogi_cash as L  # noqa: E402
from app.cash_out import is_confirm, parse_request, ref_msg_id  # noqa: E402

MONEY = re.compile(r"\d[\d\s]{2,}\s*(?:р\b|₽|руб|тыс)?", re.I)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-06-08")
    ap.add_argument("--dump", help="сохранить сообщения в json")
    a = ap.parse_args()
    since = datetime.fromisoformat(a.since).replace(tzinfo=L.MSK)
    msgs, senders = asyncio.run(L.fetch(since))
    if a.dump:
        Path(a.dump).write_text(json.dumps(msgs, ensure_ascii=False), encoding="utf-8")
    byid = {m["id"]: m for m in msgs}
    cash = lambda m: m["from"].lower().startswith(L.CASHIER)  # noqa: E731
    replies = defaultdict(list)
    for m in msgs:
        if m["reply_to"]:
            replies[m["reply_to"]].append(m)
    print(f"сообщений {len(msgs)} с {msgs[0]['date'][:10]} по {msgs[-1]['date'][:10]}; авторы: {Counter(m['from'] for m in msgs).most_common(8)}")
    by_month = Counter(m["date"][:7] for m in msgs)
    rec = [m for m in msgs if cash(m) and L.amount_of(m["text"]) is not None]
    print("\nПо месяцам (сообщений / приходов кассира):")
    for mo in sorted(by_month):
        print(f"  {mo}: {by_month[mo]} / {sum(1 for m in rec if m['date'][:7] == mo)}")
    # приходы и пояснения менеджеров
    no_reply, op_cnt, unknown_op, multi = [], Counter(), [], []
    for m in rec:
        reps = [r for r in replies.get(m["id"], []) if not cash(r)]
        if not reps:
            no_reply.append(m)
            continue
        if len(reps) > 1:
            multi.append((m, reps))
        p = L.parse_purpose(re.sub(r"\s+", " ", reps[0]["text"]))
        op_cnt[p["op"] or "—"] += 1
        if not p["op"]:
            unknown_op.append((m, reps[0]))
    print(f"\nПриходов {len(rec)} на {sum(L.amount_of(m['text']) for m in rec):,.0f} ₽".replace(",", " "))
    print("Признак по ответу менеджера:", dict(op_cnt))
    print(f"Приходов БЕЗ ответа менеджера: {len(no_reply)}")
    for m in no_reply[:15]:
        print("   ", m["id"], m["date"][:16], repr(m["text"][:60]))
    print(f"Приходов, где ответ есть, но признак не определён: {len(unknown_op)}")
    for m, r in unknown_op[:25]:
        print("   ", m["id"], m["date"][:10], f"{L.amount_of(m['text']):,.0f}".replace(",", " "), "|", r["from"][:14], "|", re.sub(r"\s+", " ", r["text"])[:130])
    print(f"Приходов с несколькими ответами менеджеров: {len(multi)}")
    for m, reps in multi[:8]:
        print("   ", m["id"], m["date"][:10], [r["from"][:10] + ": " + r["text"][:40].replace("\n", " ") for r in reps])
    # сообщения кассира, похожие на деньги, но не принятые как приход
    miss = [m for m in msgs if cash(m) and L.amount_of(m["text"]) is None and MONEY.search(m["text"]) and not m["reply_to"]]
    print(f"\nСообщения кассира с суммой, НЕ принятые как приход: {len(miss)}")
    for m in miss[:30]:
        print("   ", m["id"], m["date"][:16], repr(m["text"][:110]))
    # просьбы выплатить, подтверждения, возвраты
    reqs = [(m, parse_request(m["text"])) for m in msgs if not cash(m)]
    reqs = [(m, r) for m, r in reqs if r]
    conf = {m["reply_to"] for m in msgs if m["reply_to"] and is_confirm(m["text"])}
    print(f"\nПросьб выплатить: {len(reqs)}; подтверждено кассой: {sum(1 for m, _ in reqs if m['id'] in conf)}; без суммы: {sum(1 for _, r in reqs if not r['amount'])}")
    for m, r in reqs:
        print("   ", m["id"], m["date"][:10], r["kind"], r["amount"], r["executor"][:20], "| подтв." if m["id"] in conf else "| НЕ подтверждено")
    # слова про залог/возврат, которые не попали ни в просьбы, ни в признаки
    rets = [m for m in msgs if not cash(m) and re.search(r"возврат", m["text"], re.I)]
    linked = [m for m in rets if ref_msg_id(m["text"])]
    print(f"\nСообщений менеджеров со словом «возврат»: {len(rets)}; со ссылкой на просьбу: {len(linked)}")
    for m in rets:
        print("   ", m["id"], m["date"][:10], "ссылка" if ref_msg_id(m["text"]) else "без ссылки", "|", re.sub(r"\s+", " ", m["text"])[:120])
    req_ids = {m["id"] for m, _ in reqs}
    bad_ref = [m for m in linked if ref_msg_id(m["text"]) not in req_ids]
    print(f"Возвратов со ссылкой НЕ на известную просьбу: {len(bad_ref)}")
    for m in bad_ref:
        tgt = byid.get(ref_msg_id(m["text"]))
        print("   ", m["id"], m["date"][:10], "→", ref_msg_id(m["text"]), "|", (tgt["from"][:10] + ": " + tgt["text"][:70].replace("\n", " ")) if tgt else "сообщения нет в выборке")
    open_dep = [(m, r) for m, r in reqs if r["kind"].startswith("Залог") and m["id"] in conf and not any(ref_msg_id(x["text"]) == m["id"] for x in linked)]
    print(f"\nПодтверждённые залоги без возврата по ссылке: {len(open_dep)} на {sum(r['amount'] or 0 for _, r in open_dep):,.0f} ₽".replace(",", " "))
    for m, r in open_dep:
        print("   ", m["id"], m["date"][:10], r["amount"], r["executor"][:25], "|", r["recipient"][:25])
    dang = [m for m in msgs if not cash(m) and re.search(r"залог", m["text"], re.I) and not parse_request(m["text"]) and not re.search(r"возврат", m["text"], re.I)]
    print(f"\nСообщений менеджеров про залог (не просьба, не возврат): {len(dang)}")
    for m in dang[:20]:
        print("   ", m["id"], m["date"][:10], re.sub(r"\s+", " ", m["text"])[:120])
    return 0


if __name__ == "__main__":
    sys.exit(main())
