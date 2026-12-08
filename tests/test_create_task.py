from app.crm_write import CrmWriter


class _Client:
    def __init__(self):
        self.calls = []

    def post_once(self, path, payload):
        self.calls.append((path, payload))
        return {"data": {"id": "42"}}


def _writer(client):
    return CrmWriter(client, apply=True)


def test_create_task_uses_diary_tasks_method():
    c = _Client()
    tid = _writer(c).create_task(order_id="7", name="Связаться", due_at="2026-12-05T10:00:00.000+03:00", responsible_id="18704", type_id="5305", initiator_id="8271")
    path, p = c.calls[0]
    assert tid == "42" and path == "diary-tasks"
    assert p["data"]["type"] == "diary-tasks"
    r = p["data"]["relationships"]
    assert r["diary-type"]["data"]["id"] == "5305" and r["order"]["data"]["id"] == "7" and r["initiator"]["data"]["id"] == "8271"
    assert "responsible-id" not in p["data"]["attributes"]


def test_create_task_without_initiator_omits_it():
    c = _Client()
    _writer(c).create_task(order_id="7", name="x", due_at="2026-12-05T10:00:00+03:00", responsible_id="1", type_id="5305")
    assert "initiator" not in c.calls[0][1]["data"]["relationships"]
