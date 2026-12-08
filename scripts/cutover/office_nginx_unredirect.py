#!/usr/bin/env python3
"""Офис: снять переадресацию pay/zp на Амстердам (запускать под root при переключении)."""
import re
import subprocess
import sys

p = "/etc/nginx/sites-available/finance"
s = open(p, encoding="utf-8").read()
s2 = re.sub(r"\t# ПЕРЕАДРЕСАЦИЯ 04\.12\.2026.*?# конец переадресации\n\n", "", s, flags=re.S)
s2 = s2.replace("location = / { return 302 https://72-56-25-105.nip.io/dashboard$fin_home; }   # переадресация 04.12.2026: было return 302 $fin_home;",
                "location = / { return 302 $fin_home; }")
if s2 == s:
    sys.exit("переадресации в файле нет")
open(p, "w", encoding="utf-8").write(s2)
r = subprocess.run(["nginx", "-t"], capture_output=True, text=True)
print(r.stderr.strip())
if r.returncode:
    open(p, "w", encoding="utf-8").write(s)
    sys.exit("nginx -t не прошёл, вернул прежний файл")
subprocess.run(["nginx", "-s", "reload"], check=True)
print("переадресация снята")
