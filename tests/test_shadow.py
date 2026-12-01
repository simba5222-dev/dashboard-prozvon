"""Теневой режим: запись наружу невозможна, чтение работает."""
import httpx
import pytest

from app import shadow


@pytest.fixture()
def on(monkeypatch):
    monkeypatch.setenv("DASH_SHADOW", "1")
    monkeypatch.setattr(httpx, "_shadow_on", False, raising=False)
    sync_send, async_send = httpx.Client.send, httpx.AsyncClient.send
    shadow.activate()
    yield
    httpx.Client.send, httpx.AsyncClient.send = sync_send, async_send
    httpx._shadow_on = False


def handler(request):
    return httpx.Response(200, json={"ok": True})


def test_writes_are_blocked_reads_pass(on):
    c = httpx.Client(transport=httpx.MockTransport(handler))
    assert c.get("http://x/a").status_code == 200
    for m in ("post", "patch", "put", "delete"):
        with pytest.raises(shadow.ShadowWriteBlocked):
            getattr(c, m)("http://x/a")


def test_module_level_functions_are_covered_too(on):
    with pytest.raises(shadow.ShadowWriteBlocked):
        httpx.post("http://127.0.0.1:9/x", json={})
    with pytest.raises(shadow.ShadowWriteBlocked):
        httpx.patch("http://127.0.0.1:9/x", json={})


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("DASH_SHADOW", raising=False)
    assert shadow.enabled() is False and shadow.activate() is False
