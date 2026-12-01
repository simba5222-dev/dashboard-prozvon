"""Чтение тестовой базы УАТ (UAT_AI_DEV) через OData — ТОЛЬКО ЧТЕНИЕ. Доступ — ~/.secrets/uat_ai_dev.conf (на офисе)."""
import base64, json, os, re, socket, ssl, urllib.parse, urllib.request

ENV = dict(l.rstrip("\n").split("=", 1) for l in open(os.path.expanduser("~/.secrets/uat_ai_dev.conf"), encoding="utf-8") if "=" in l)
BASE = ENV["BASE"]
HOST, IP = "odata-test.tehres.local", "172.16.0.6"


class UatOData:
    def __init__(self):
        self.tok = base64.b64encode(f"{ENV['USER']}:{ENV['PW']}".encode()).decode()
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        real = socket.getaddrinfo
        socket.getaddrinfo = lambda h, *a, **k: real(IP if h == HOST else h, *a, **k)

    def raw(self, path, params=None):
        url = BASE + urllib.parse.quote(path, safe="/$()=,'")
        if params:
            url += "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        req = urllib.request.Request(url, headers={"Authorization": "Basic " + self.tok})
        return urllib.request.urlopen(req, context=self.ctx, timeout=120).read()

    def get(self, path, params=None):
        return json.loads(self.raw(path, {"$format": "json", **(params or {})}))

    def names(self):
        return [n.decode() for n in re.findall(rb'<collection[^>]*href="([^"]+)"', self.raw(""))]
