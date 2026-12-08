#!/usr/bin/env python3
"""Амстердам: четыре финансовых вебхука CRM — пересылать на офис (apply) или вернуть на локальное приложение (revert) или отдавать 503 на время переноса (hold).
Запуск под root (sudo). Правит /etc/nginx/sites-enabled/default, перед правкой — копия, после — nginx -t, при ошибке откат."""
import re
import shutil
import subprocess
import sys

P = "/etc/nginx/sites-enabled/default"
BK = "/root/nginx-cutover-backups/default.before-{}-20261204"   # НЕ в sites-enabled: nginx подключает все файлы оттуда
HOOKS = {   # префикс вебхука → путь в приложении. Секретную часть пути не храним в репозитории: берём из живого конфига nginx
    "/synergy-invoice-hook/": "/api/synergy-invoice-request-hook",
    "/synergy-upd-hook/": "/api/synergy-upd-request-hook",
    "/synergy-period-hook/": "/api/synergy-period-closed-hook",
    "/synergy-deal-company-hook/": "/api/synergy-deal-company-hook",
}
FWD = """		proxy_pass https://pay.techno-res.ru{path};   # FINANCE-FWD: пересылка на офис с 04.12.2026
		proxy_set_header Host pay.techno-res.ru;
		proxy_ssl_server_name on;
		proxy_read_timeout 60s;"""
HOLD = "		return 503;   # FINANCE-FWD: перенос финансов, вебхук временно не принимается"


def main(mode: str) -> None:
    s = open(P, encoding="utf-8").read()
    shutil.copy(P, BK.format(mode))
    for prefix, app_path in HOOKS.items():
        found = re.search(r"location = (" + re.escape(prefix) + r"[A-Za-z0-9_-]+) \{", s)
        if not found:
            sys.exit(f"нет location {prefix}…")
        path = found.group(1)
        m = re.search(r"(location = " + re.escape(path) + r" \{\n)(.*?)(\n\t\})", s, re.S)
        if not m:
            sys.exit(f"нет location {path}")
        body = m.group(2)
        body = re.sub(r"\t\tproxy_pass [^\n]*\n(\t\tproxy_set_header Host pay[^\n]*\n\t\tproxy_ssl_server_name on;\n\t\tproxy_read_timeout 60s;\n?)?", "@@PASS@@\n", body, count=1) if "FINANCE-FWD" not in body else body
        # приводим тело к исходному виду: убираем наши строки
        body = re.sub(r"\t\tproxy_pass https://pay[^\n]*\n\t\tproxy_set_header Host pay[^\n]*\n\t\tproxy_ssl_server_name on;\n\t\tproxy_read_timeout 60s;", "@@PASS@@", body)
        body = re.sub(r"\t\treturn 503;[^\n]*", "@@PASS@@", body)
        if "@@PASS@@" not in body:
            sys.exit(f"не нашёл proxy_pass в {path}")
        new = {"apply": FWD.format(path=path), "hold": HOLD, "revert": f"		proxy_pass http://127.0.0.1:8081{app_path};"}[mode]
        body = body.replace("@@PASS@@", new.rstrip("\n"), 1)
        # Host задаём один раз: два заголовка Host (наш и унаследованный «$host») офис отвечает 400 (найдено 07.12.2026)
        body = body.replace("\t\tproxy_set_header Host $host;\n", "")
        if mode == "revert":
            body = body.replace(new.rstrip("\n"), new.rstrip("\n") + "\n\t\tproxy_set_header Host $host;", 1)
        s = s[:m.start(2)] + body + s[m.end(2):]
    open(P, "w", encoding="utf-8").write(s)
    r = subprocess.run(["nginx", "-t"], capture_output=True, text=True)
    print(r.stderr.strip())
    if r.returncode:
        shutil.copy(BK.format(mode), P)
        sys.exit("nginx -t не прошёл, вернул прежний файл")
    subprocess.run(["nginx", "-s", "reload"], check=True)
    print("nginx перезагружен, режим:", mode)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("apply", "revert", "hold"):
        sys.exit("использование: nginx_hooks.py apply|revert|hold")
    main(sys.argv[1])
