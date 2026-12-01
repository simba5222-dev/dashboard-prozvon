#!/usr/bin/env python3
"""Пользователи страницы «УАТ-Тест»: логин и пароль в nginx (/etc/nginx/.htpasswd-uat) + роль в базе дашборда.

    scripts/uat_user.py add finance "Финансовый менеджер" finance            # пароль сгенерируется и будет напечатан один раз
    scripts/uat_user.py add petrova "Петрова Анна" finance --password '...'
    scripts/uat_user.py passwd finance                                         # новый пароль тому же логину
    scripts/uat_user.py remove petrova
    scripts/uat_user.py list

Роли: owner (владелец), finance (финансовый менеджер: ставки, доли, проверка, подтверждение), rop и viewer (только просмотр).
Запускать под agent (нужен sudo для файла паролей nginx; запись в базу — через sudo -u claude)."""
import secrets
import string
import subprocess
import sys

HT = "/etc/nginx/.htpasswd-uat"
ROLES = ("owner", "finance", "rop", "viewer")
PY = "/home/claude/dashboard/.venv/bin/python"


def sh(cmd, **kw):
    return subprocess.run(cmd, check=True, text=True, capture_output=True, **kw).stdout


def read_ht():
    try:
        return [l for l in sh(["sudo", "cat", HT]).splitlines() if ":" in l]
    except subprocess.CalledProcessError:
        return []


def write_ht(lines):
    subprocess.run(["sudo", "tee", HT], input="\n".join(lines) + "\n", text=True, check=True, capture_output=True)
    sh(["sudo", "chown", "root:www-data", HT])
    sh(["sudo", "chmod", "640", HT])


def hash_pw(pw):
    return sh(["openssl", "passwd", "-apr1", "-stdin"], input=pw).strip()


def db(sql, *args):
    code = ("import sys;from app import uat_test as u;from app.config import get_settings;c=u._db(get_settings());"
            "c.execute(sys.argv[1], sys.argv[2:]);c.commit();print(c.total_changes)")
    return sh(["sudo", "-u", "claude", "env", "PYTHONPATH=/home/claude/dashboard", PY, "-c", code, sql, *args], cwd="/home/claude/dashboard")


def main():
    a = sys.argv[1:]
    if not a or a[0] not in ("add", "passwd", "remove", "list"):
        sys.exit(__doc__)
    cmd = a[0]
    if cmd == "list":
        for l in read_ht():
            print(l.split(":")[0])
        return
    login = a[1]
    lines = [l for l in read_ht() if l.split(":")[0] != login]
    if cmd == "remove":
        write_ht(lines)
        db("DELETE FROM uat_users WHERE login=?", login)
        print("удалён", login)
        return
    pw = a[a.index("--password") + 1] if "--password" in a else "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(14))
    if cmd == "add":
        name, role = a[2], a[3]
        if role not in ROLES:
            sys.exit(f"роль должна быть одной из {ROLES}")
        db("INSERT OR REPLACE INTO uat_users (login, name, role) VALUES (?,?,?)", login, name, role)
    write_ht(lines + [f"{login}:{hash_pw(pw)}"])
    print(f"логин: {login}\nпароль: {pw}")


main()
