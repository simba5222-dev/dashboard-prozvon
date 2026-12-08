#!/usr/bin/env python3
"""Перенос финансовых таблиц базы между серверами при переключении (04.12.2026).

  export  --src dashboard.db --tables-file list.txt --out fin_export.db    (Амстердам: снимок таблиц со схемой и индексами)
  import  --dst finance.db --src fin_export.db                             (офис: таблицы из снимка заменяют одноимённые)
Только эти таблицы; остальные таблицы приёмника не трогаются. Импорт — одной транзакцией: при сбое база остаётся прежней."""
import argparse
import os
import sqlite3
import sys


def export(src, tables, out):
    if os.path.exists(out):
        os.remove(out)
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=60)
    o = sqlite3.connect(out)
    s.execute("BEGIN")                       # единый снимок
    have = {r[0] for r in s.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    n = 0
    for t in tables:
        if t not in have:
            print("нет в источнике:", t)
            continue
        for (sql,) in s.execute("SELECT sql FROM sqlite_master WHERE tbl_name=? AND sql IS NOT NULL ORDER BY type DESC", (t,)):
            o.execute(sql)                   # table раньше index (type DESC: 'table' > 'index')
        cols = [r[1] for r in s.execute(f'PRAGMA table_info("{t}")')]
        q = ",".join("?" * len(cols))
        rows = s.execute(f'SELECT * FROM "{t}"').fetchall()
        o.executemany(f'INSERT INTO "{t}" VALUES ({q})', rows)
        n += 1
        print(f"{t}: {len(rows)}")
    o.commit()
    print("таблиц выгружено:", n)


def do_import(dst, src):
    d = sqlite3.connect(dst, timeout=60, isolation_level=None)
    d.execute("ATTACH ? AS snap", (src,))
    tabs = [r[0] for r in d.execute("SELECT name FROM snap.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    d.execute("BEGIN IMMEDIATE")
    try:
        for t in tabs:
            d.execute(f'DROP TABLE IF EXISTS main."{t}"')
            for (sql,) in d.execute("SELECT sql FROM snap.sqlite_master WHERE tbl_name=? AND sql IS NOT NULL ORDER BY type DESC", (t,)).fetchall():
                d.execute(sql)
            d.execute(f'INSERT INTO main."{t}" SELECT * FROM snap."{t}"')
            print(t, d.execute(f'SELECT COUNT(*) FROM main."{t}"').fetchone()[0])
        d.execute("COMMIT")
    except Exception:
        d.execute("ROLLBACK")
        raise
    print("таблиц загружено:", len(tabs))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["export", "import"])
    ap.add_argument("--src")
    ap.add_argument("--dst")
    ap.add_argument("--tables-file")
    ap.add_argument("--out")
    a = ap.parse_args()
    if a.mode == "export":
        export(a.src, [x.strip() for x in open(a.tables_file) if x.strip()], a.out)
    else:
        do_import(a.dst, a.src)
