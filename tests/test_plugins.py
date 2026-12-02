import json
from datetime import datetime

import httpx
import pytest

from app import main
from pushhub_plugins.marathon import plugin as mp
from pushhub_plugins.marathon import source
from pushhub_plugins.reminders.plugin import next_occurrence

D = datetime


def raw(rid, name, date, addr="广东省/广州市/", items='["全程","半程"]', grade="A"):
    return {"raceId": rid, "raceName": name, "raceGrade": grade, "raceTime": date,
            "raceAddress": addr, "raceItem": items, "raceScale": None}


# ---------------- 数据源 ----------------
def test_parse_race():
    r = source.parse_race(raw(1, "广马", "2026.12.6", "重庆市/重庆市/巴南区", '["半程"]'))
    assert (r.race_id, r.race_date, r.province, r.city, r.items) == ("1", "2026-12-06", "重庆市", "重庆市", ["半程"])
    assert r.place == "重庆市"
    assert source.parse_items("全程,半程") == ["全程", "半程"]
    assert source.parse_items(None) == []


def test_fetch_upcoming_stops_at_past():
    pages = {1: [raw(3, "c", "2027-01-02"), raw(2, "b", "2026-12-30")],
             2: [raw(1, "a", "2026-12-02"), raw(0, "old", "2026-11-30")],
             3: [raw(9, "never", "2026-01-01")]}
    calls = []

    def handler(req):
        page = json.loads(req.content)["pageNo"]
        calls.append(page)
        return httpx.Response(200, json={"success": True, "code": 0, "data": {
            "results": pages[page], "pageCount": 3}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        races = source.fetch_upcoming("2026-12-01", client=c)
    assert [r.name for r in races] == ["c", "b", "a"]
    assert calls == [1, 2]


def test_fetch_upcoming_raises_on_error_envelope():
    t = httpx.MockTransport(lambda req: httpx.Response(200, json={"success": False, "code": 500}))
    with httpx.Client(transport=t) as c, pytest.raises(source.SourceError):
        source.fetch_upcoming("2026-12-01", client=c)


# ---------------- 马拉松同步 ----------------
def _races(*items):
    return [source.parse_race(raw(*i)) for i in items]


def test_sync_flow(monkeypatch, marathon, sent):
    data = _races((1, "广州马拉松", "2026-12-13"), (2, "上海半程马拉松", "2026-12-20", "上海市/上海市/"))
    monkeypatch.setattr(mp, "fetch_upcoming", lambda today: data)
    marathon.ctx.set_setting("regions", "广东")
    now = D(2026, 12, 1, 9, 0)

    # 首次同步：只发一条初始化汇总
    marathon.sync(now)
    assert len(sent) == 1 and "已开启" in sent[0]["title"]
    assert "广州马拉松" in sent[0]["content"] and "上海半程" not in sent[0]["content"]

    # 新增一场符合条件 + 一场不符合
    data += _races((3, "深圳马拉松", "2026-12-27", "广东省/深圳市/"), (4, "北京半马", "2026-12-27", "北京市/北京市/"))
    sent.clear()
    marathon.sync(now)
    assert len(sent) == 1 and sent[0]["title"] == "🏃 新赛事上架：深圳马拉松"
    assert sent[0]["url"].endswith("/race/v/detail/3")

    # 关注的赛事改期 & 消失
    main.db.execute("UPDATE marathon_races SET followed=1 WHERE race_id IN ('1','2')")
    data[:] = _races((1, "广州马拉松", "2026-12-14"), (3, "深圳马拉松", "2026-12-27", "广东省/深圳市/"))
    sent.clear()
    marathon.sync(now)
    titles = [s["title"] for s in sent]
    assert any("改期" in t for t in titles) and any("消失" in t and "上海" in t for t in titles)
    sent.clear()
    marathon.sync(now)  # 不重复通知
    assert sent == []


def test_sync_empty_result_does_not_mark_vanished(monkeypatch, marathon, sent):
    monkeypatch.setattr(mp, "fetch_upcoming", lambda today: _races((1, "广马", "2026-12-13")))
    marathon.sync(D(2026, 12, 1))
    main.db.execute("UPDATE marathon_races SET followed=1")
    monkeypatch.setattr(mp, "fetch_upcoming", lambda today: [])
    sent.clear()
    marathon.sync(D(2026, 12, 1))
    assert sent == []


def test_matches_filters(marathon):
    r = source.parse_race(raw(1, "2027厦门马拉松", "2027-01-04", "福建省/厦门市/", '["全程"]', "A"))
    assert marathon.matches(r)
    marathon.ctx.set_setting("items", "半程")
    assert not marathon.matches(r)
    marathon.ctx.set_setting("items", "")
    marathon.ctx.set_setting("grades", "C")
    assert not marathon.matches(r)
    marathon.ctx.set_setting("grades", "A")
    marathon.ctx.set_setting("exclude_keywords", "厦门")
    assert not marathon.matches(r)


def test_should_sync_schedule(marathon):
    marathon.ctx.set_setting("sync_times", "09:00,18:00")
    assert marathon.should_sync(D(2026, 12, 1, 8, 0))           # 从未同步
    marathon.ctx.set_setting("__last_sync", "2026-12-01 09:01")
    marathon.ctx.set_setting("__last_ok", "1")
    assert not marathon.should_sync(D(2026, 12, 1, 17, 59))
    assert marathon.should_sync(D(2026, 12, 1, 18, 0))
    # 失败后 30 分钟内不重试
    marathon.ctx.set_setting("__last_ok", "0")
    marathon.ctx.set_setting("__last_attempt", "2026-12-01 18:00")
    assert not marathon.should_sync(D(2026, 12, 1, 18, 20))
    assert marathon.should_sync(D(2026, 12, 1, 18, 31))


def test_pick_due_merges():
    c = [mp.Candidate("24", D(2026, 1, 1, 10), D(2026, 1, 2, 10)),
         mp.Candidate("2", D(2026, 1, 2, 8), D(2026, 1, 2, 10)),
         mp.Candidate("0", D(2026, 1, 2, 10), D(2026, 1, 2, 16))]
    chosen, skipped = mp.pick_due(c, D(2026, 1, 2, 9))
    assert chosen.key == "2" and [s.key for s in skipped] == ["24"]
    assert mp.pick_due(c, D(2026, 1, 1, 9)) == (None, [])
    chosen, skipped = mp.pick_due(c, D(2026, 1, 2, 11))
    assert chosen.key == "0" and skipped == []


def test_race_event_reminders(monkeypatch, marathon, sent):
    monkeypatch.setattr(mp, "fetch_upcoming", lambda today: _races((1, "广州马拉松", "2026-12-13")))
    marathon.sync(D(2026, 12, 1))
    main.db.execute("UPDATE marathon_races SET followed=1, reg_close_at='2026-12-03 12:00', note='小程序报名'")
    sent.clear()
    marathon.check_reminders(D(2026, 12, 2, 11, 59))
    assert sent == []
    marathon.check_reminders(D(2026, 12, 2, 12, 0))   # 提前 24h
    assert len(sent) == 1 and sent[0]["title"] == "⏰ 报名截止提醒：广州马拉松"
    assert "还有 1 天）" in sent[0]["content"] and "小程序报名" in sent[0]["content"]
    marathon.check_reminders(D(2026, 12, 2, 12, 1))
    assert len(sent) == 1
    marathon.check_reminders(D(2026, 12, 3, 10, 30))  # 提前 2h
    marathon.check_reminders(D(2026, 12, 3, 12, 0))   # 到点
    assert len(sent) == 3
    # 比赛日：提前 7 天 20:00
    marathon.check_reminders(D(2026, 12, 6, 20, 0))
    assert sent[-1]["title"] == "🏁 广州马拉松 还有 7 天"


# ---------------- 待办 ----------------
def test_next_occurrence():
    assert next_occurrence(D(2026, 1, 31, 9), "monthly", D(2026, 1, 31, 9)) == D(2026, 2, 28, 9)
    assert next_occurrence(D(2026, 1, 31, 9), "monthly", D(2026, 2, 28, 9)) == D(2026, 3, 31, 9)
    assert next_occurrence(D(2026, 12, 4, 9), "workday", D(2026, 12, 4, 9)) == D(2026, 12, 7, 9)  # 周五→周一
    assert next_occurrence(D(2020, 1, 1, 8), "daily", D(2026, 12, 1, 10)) == D(2026, 12, 2, 8)
    assert next_occurrence(D(2026, 12, 1, 8), "weekly", D(2026, 12, 1, 7)) == D(2026, 12, 1, 8)
    assert next_occurrence(D(2024, 2, 29, 8), "yearly", D(2024, 2, 29, 8)) == D(2025, 2, 28, 8)
    assert next_occurrence(D(2026, 1, 1), "none", D(2026, 1, 1)) is None


def _item(**kw):
    vals = {"kind": "todo", "title": "t", "content": "", "remind_at": None, "repeat": "none",
            "repeat_anchor": None, "created_at": "", "updated_at": ""}
    vals.update(kw)
    vals.setdefault("repeat_anchor", vals["remind_at"])
    main.db.execute(f"INSERT INTO reminders_items({','.join(vals)}) VALUES({','.join('?' * len(vals))})",
                    list(vals.values()))


def test_todo_reminder_once_and_repeat(reminders, sent):
    _item(title="一次性", remind_at="2026-12-01 09:00")
    _item(title="每天", remind_at="2026-12-01 09:00", repeat="daily", repeat_anchor="2026-12-01 09:00")
    _item(title="未来", remind_at="2026-12-01 10:00")
    reminders.check_due(D(2026, 12, 1, 9, 0))
    assert sorted(s["title"] for s in sent) == ["📝 待办提醒：一次性", "📝 待办提醒：每天"]
    reminders.check_due(D(2026, 12, 1, 9, 1))
    assert len(sent) == 2
    assert main.db.one("SELECT remind_at FROM reminders_items WHERE title='每天'")["remind_at"] == "2026-12-02 09:00"
    reminders.check_due(D(2026, 12, 3, 9, 30))  # 停机两天：每天的只补发一次
    titles = [s["title"] for s in sent[2:]]
    assert titles.count("📝 待办提醒：每天") == 1 and "📝 待办提醒：未来" in titles
    assert main.db.one("SELECT remind_at FROM reminders_items WHERE title='每天'")["remind_at"] == "2026-12-04 09:00"


def test_daily_digest(reminders, sent):
    _item(title="今天的事", remind_at="2026-12-01 15:00")
    _item(title="昨天没做", remind_at="2026-11-30 15:00")
    reminders.maybe_digest(D(2026, 12, 1, 7, 59))
    assert sent == []
    reminders.maybe_digest(D(2026, 12, 1, 8, 0))
    reminders.maybe_digest(D(2026, 12, 1, 8, 1))
    assert len(sent) == 1 and "今天的事" in sent[0]["content"] and "昨天没做" in sent[0]["content"]


def test_backfill_after_channel_added(monkeypatch, marathon, sent):
    data = _races((1, "广州马拉松", "2026-12-13"))
    monkeypatch.setattr(mp, "fetch_upcoming", lambda today: data)
    main.db.execute("UPDATE channels SET enabled=0")
    assert "还没有可用的推送通道" in marathon.sync(D(2026, 12, 1))
    assert sent == []
    main.db.execute("UPDATE channels SET enabled=1")
    marathon.sync(D(2026, 12, 1, 12))
    assert len(sent) == 1 and "已开启" in sent[0]["title"]
    # 已初始化后：新赛事推送失败也会在下次同步补发
    data += _races((2, "深圳马拉松", "2026-12-27", "广东省/深圳市/"))
    main.db.execute("UPDATE channels SET enabled=0")
    marathon.sync(D(2026, 12, 1, 18))
    main.db.execute("UPDATE channels SET enabled=1")
    marathon.sync(D(2026, 12, 2, 9))
    assert sent[-1]["title"] == "🏃 新赛事上架：深圳马拉松"
    marathon.sync(D(2026, 12, 2, 12))
    assert len(sent) == 2
