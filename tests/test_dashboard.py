from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from app import config, dashboard, main

client = TestClient(main.app)
AUTH = ("admin", "pw")


def log(at, source, channel, ok, msg_id):
    main.db.execute("INSERT INTO push_log(created_at,source,title,content,channel,ok,detail,msg_id) "
                    "VALUES(?,?,?,?,?,?,?,?)", (at, source, "t", "", channel, ok, "", msg_id))


def test_kpis_count_messages_not_channel_rows():
    now = config.now()
    today = now.strftime("%Y-%m-%d")
    log(f"{today} 08:00", "marathon", "fake", 1, "m1")
    log(f"{today} 08:00", "marathon", "other", 0, "m1")      # 同一条消息，另一个通道失败
    log(f"{today} 09:00", "reminders", "fake", 0, "m2")      # 完全失败
    p = dashboard.period_for("7d", now)
    k = dashboard.kpis(main.db, p)
    assert (k["messages"], k["failed"], k["rate"]) == (2, 1, 50.0)
    t = dashboard.trend(main.db, p, [("marathon", "马拉松"), ("reminders", "待办")])
    last = t["rows"][-1]
    assert last["key"] == today and last["values"] == [1, 1] and last["failed"] == 1
    assert len(t["rows"]) == 7 and [s["total"] for s in t["series"]] == [1, 1]
    hourly = dashboard.trend(main.db, dashboard.period_for("today", now), [("marathon", "m"), ("reminders", "r")])
    assert len(hourly["rows"]) == 24 and hourly["rows"][8]["values"] == [1, 0]


def test_trend_folds_extra_sources_into_other():
    now = config.now()
    sources = [(f"s{i}", f"S{i}") for i in range(8)]
    for i in range(8):
        log(config.fmt_dt(now), f"s{i}", "fake", 1, f"x{i}")
    t = dashboard.trend(main.db, dashboard.period_for("today", now), sources)
    assert [s["id"] for s in t["series"]][-1] == "__other" and len(t["series"]) == dashboard.MAX_SERIES
    assert t["series"][-1]["total"] == 3


def test_channel_health_status():
    now = config.fmt_dt(config.now())
    main.db.execute("INSERT INTO channels(name,type,config,sources,enabled,created_at) "
                    "VALUES('bad','webhook','{}','',1,'')")
    main.db.execute("INSERT INTO channels(name,type,config,sources,enabled,created_at) "
                    "VALUES('off','webhook','{}','',0,'')")
    log(now, "api", "fake", 1, "a")
    log(now, "api", "bad", 1, "b")
    log(now, "api", "bad", 0, "c")
    h = {x["name"]: x for x in dashboard.channel_health(main.db, dashboard.period_for("7d", config.now()), {})}
    assert h["fake"]["status"][2] == "正常"
    assert h["bad"]["status"][0] == "critical" and h["bad"]["failed"] == 1
    assert h["off"]["status"][2] == "已停用"


def test_agenda_merges_plugins(marathon, reminders):
    now = config.now()
    soon = config.fmt_dt(now + timedelta(hours=3))
    past = config.fmt_dt(now - timedelta(days=1))
    race_day = (now + timedelta(days=3)).strftime("%Y-%m-%d")
    main.db.execute("INSERT INTO marathon_races(race_id,name,race_date,first_seen,last_seen,followed,reg_close_at)"
                    " VALUES('r1','测试马拉松',?,'','',1,?)", (race_day, soon))
    for title, at in [("交报名费", soon), ("没做的事", past)]:
        main.db.execute("INSERT INTO reminders_items(kind,title,remind_at,created_at,updated_at) "
                        "VALUES('todo',?,?,'','')", (title, at))
    a = dashboard.agenda(main.manager, now)
    flat = [(x["item"].tag, x["item"].title) for g in a["groups"].values() for x in g]
    assert ("报名截止", "测试马拉松") in flat and ("比赛日", "测试马拉松") in flat and ("待办", "交报名费") in flat
    assert [x["item"].title for x in a["overdue"]] == ["没做的事"]
    assert a["count"] == 3


def test_dashboard_pages_render():
    log(config.fmt_dt(config.now()), "marathon", "fake", 1, "z")
    for r in ("today", "7d", "30d", "bogus"):
        resp = client.get(f"/?range={r}", auth=AUTH)
        assert resp.status_code == 200 and 'id="trend-data"' in resp.text
    main.db.execute("DELETE FROM push_log")
    assert "还没有推送" in client.get("/?range=today", auth=AUTH).text


def test_notify_shares_msg_id():
    main.db.execute("INSERT INTO channels(name,type,config,sources,enabled,created_at) "
                    "VALUES('fake2','fake','{}','',1,'')")
    main.hub.notify("x", "y")
    ids = {r["msg_id"] for r in main.db.query("SELECT msg_id FROM push_log")}
    assert len(ids) == 1 and None not in ids
