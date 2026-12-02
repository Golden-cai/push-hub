from fastapi.testclient import TestClient

from app import main

client = TestClient(main.app)
AUTH = ("admin", "pw")


def fake_id():
    return main.db.one("SELECT id FROM channels WHERE name='fake'")["id"]


def test_requires_login():
    assert client.get("/").status_code == 401
    assert client.get("/p/marathon/").status_code == 401
    assert client.get("/", auth=("admin", "bad")).status_code == 401


def test_pages_render():
    for path in ["/", "/channels", "/channel-types", "/channel-types?copy=pushplus", f"/channels/{fake_id()}/edit", "/plugins", "/logs", "/logs?failed=1",
                 "/plugins/marathon/settings", "/plugins/reminders/settings",
                 "/p/marathon/", "/p/marathon/?scope=all", "/p/reminders/", "/p/reminders/?kind=memo"]:
        r = client.get(path, auth=AUTH)
        assert r.status_code == 200, (path, r.text[:500])


def test_api_push(sent):
    assert client.post("/api/push", json={"title": "x"}).status_code == 401
    r = client.post("/api/push", json={"title": "hello", "content": "world"},
                    headers={"Authorization": "Bearer tok"})
    assert r.status_code == 200 and r.json()["ok"]
    r = client.get("/api/push", params={"token": "tok", "title": "via get"})
    assert r.json()["ok"]
    assert [s["title"] for s in sent] == ["hello", "via get"]
    assert main.db.one("SELECT source FROM push_log")["source"] == "api"


def test_cross_site_post_blocked():
    r = client.post("/send", data={"title": "x"}, auth=AUTH, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


def test_channel_crud_and_test(sent):
    r = client.post("/channels", data={"type": "webhook", "name": "wh", "cfg_endpoint": "http://127.0.0.1:9/x",
                                       "sources": ["marathon", "api"]}, auth=AUTH, follow_redirects=False)
    assert r.status_code == 303
    row = main.db.one("SELECT * FROM channels WHERE name='wh'")
    assert row["sources"] == "marathon,api"
    client.post(f"/channels/{fake_id()}/test", auth=AUTH)
    assert sent and sent[0]["title"] == "PushHub 测试消息"


def test_plugin_disable_hides_routes():
    client.post("/plugins/reminders/toggle", auth=AUTH)
    assert client.get("/p/reminders/", auth=AUTH).status_code == 404
    client.post("/plugins/reminders/toggle", auth=AUTH)
    assert client.get("/p/reminders/", auth=AUTH).status_code == 200


def test_plugin_settings_save(marathon):
    client.post("/plugins/marathon/settings", auth=AUTH,
                data={"regions": "广东，上海", "items": ["全程"], "notify_new": "1", "sync_times": "09:00"})
    assert marathon.ctx.get_list("regions") == ["广东", "上海"]
    assert marathon.ctx.get_list("items") == ["全程"]
    assert marathon.ctx.get_list("grades") == []


def test_reminder_create_via_form(reminders):
    client.post("/p/reminders/save", auth=AUTH,
                data={"title": "交水费", "kind": "todo", "remind_at": "2030-01-31T09:00", "repeat": "monthly"})
    row = main.db.one("SELECT * FROM reminders_items")
    assert row["remind_at"] == "2030-01-31 09:00" and row["repeat"] == "monthly"
