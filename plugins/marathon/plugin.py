"""马拉松赛事插件。

- 按设定时间抓取中国田协赛事日历，发现新上架且符合筛选条件的赛事就推送汇总；
- 关注的赛事改期或从日历消失时推送；
- 关注的赛事可填写报名开始/截止、抽签公布时间，按提前量提醒；比赛日前也会提醒。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from app import config
from app.plugin_api import AgendaItem, BasePlugin, DashboardCard, SettingField

from .source import Race, fetch_upcoming

SCHEMA = """
CREATE TABLE IF NOT EXISTS marathon_races(
  race_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  grade TEXT NOT NULL DEFAULT '',
  race_date TEXT NOT NULL,
  province TEXT NOT NULL DEFAULT '',
  city TEXT NOT NULL DEFAULT '',
  items TEXT NOT NULL DEFAULT '[]',
  custom INTEGER NOT NULL DEFAULT 0,       -- 1 = 手动添加（非田协日历）
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  missing INTEGER NOT NULL DEFAULT 0,      -- 关注的赛事从日历消失
  followed INTEGER NOT NULL DEFAULT 0,
  reg_open_at TEXT, reg_close_at TEXT, draw_at TEXT,
  note TEXT NOT NULL DEFAULT '',
  notified INTEGER NOT NULL DEFAULT 0,     -- 上架通知已送达（或无需通知）
  notified_date TEXT                       -- 已告知用户的比赛日期，用于改期通知
);
CREATE INDEX IF NOT EXISTS idx_marathon_date ON marathon_races(race_date);
"""

EVENTS = (("reg_open_at", "报名开始"), ("reg_close_at", "报名截止"), ("draw_at", "抽签结果公布"))
SYNC_RETRY = timedelta(minutes=30)
MAX_LIST_LINES = 40


@dataclass
class Candidate:
    key: str
    fire_at: datetime
    expire_at: datetime


def _ints(values: list[str]) -> list[int]:
    out = []
    for v in values:
        try:
            out.append(int(float(v)))
        except ValueError:
            pass
    return out


def humanize(delta: timedelta) -> str:
    mins = int(delta.total_seconds() // 60)
    if mins <= 0:
        return "就是现在"
    days, rem = divmod(mins, 1440)
    hours, m = divmod(rem, 60)
    if days:
        return f"还有 {days} 天" + (f" {hours} 小时" if hours else "")
    if hours:
        return f"还有 {hours} 小时" + (f" {m} 分钟" if m else "")
    return f"还有 {m} 分钟"


def pick_due(candidates: list[Candidate], now: datetime) -> tuple[Candidate | None, list[Candidate]]:
    """在已到点且未过期的提醒中只取最近的一条，其余视为被合并（避免停机重启后连发多条）。"""
    due = sorted((c for c in candidates if c.fire_at <= now < c.expire_at), key=lambda c: c.fire_at)
    if not due:
        return None, []
    return due[-1], due[:-1]


def row_to_race(row) -> Race:
    return Race(row["race_id"], row["name"], row["grade"], row["race_date"],
                row["province"], row["city"], json.loads(row["items"] or "[]"))


class MarathonPlugin(BasePlugin):
    settings = [
        SettingField("sync_times", "每天抓取时间", "08:30,12:30,20:30",
                     "24 小时制，逗号分隔。"),
        SettingField("notify_new", "新赛事上架时推送", "1", type="bool"),
        SettingField("regions", "关注地区", "",
                     "省份或城市，逗号分隔，例如：广东,上海,杭州。留空 = 全国。"),
        SettingField("items", "关注项目", "全程,半程", "都不勾 = 全部项目。", type="multiselect",
                     options=["全程", "半程", "10公里"]),
        SettingField("grades", "赛事等级", "", "都不勾 = 全部等级。", type="multiselect",
                     options=["A", "B", "C", "系列赛"]),
        SettingField("keywords", "名称须包含（任一）", "", "逗号分隔，留空不限制。"),
        SettingField("exclude_keywords", "名称排除（任一）", "", "逗号分隔，例如：越野,迷你。"),
        SettingField("event_offsets", "报名/抽签提前提醒（小时）", "24,2,0",
                     "逗号分隔。0 表示到点提醒。"),
        SettingField("race_day_offsets", "比赛日提前提醒（天）", "7,1", "逗号分隔。"),
        SettingField("race_day_time", "比赛日提醒发送时间", "20:00", "例如 20:00 表示在提前那天晚上 8 点提醒。"),
    ]
    nav = [("马拉松赛事", "/")]
    tick_interval = 60

    # ---------------- 生命周期 ----------------
    def on_load(self) -> None:
        db = self.ctx.db
        db.executescript(SCHEMA)
        cols = {r["name"] for r in db.query("PRAGMA table_info(marathon_races)")}
        if "notified" not in cols:
            db.execute("ALTER TABLE marathon_races ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")
        if "notified_date" not in cols:
            db.execute("ALTER TABLE marathon_races ADD COLUMN notified_date TEXT")
            db.execute("UPDATE marathon_races SET notified_date=race_date")

    def tick(self, now: datetime) -> None:
        if self.should_sync(now):
            self.sync(now)
        self.check_reminders(now)

    # ---------------- 筛选 ----------------
    def matches(self, race: Race) -> bool:
        ctx = self.ctx
        regions = ctx.get_list("regions")
        if regions and not any(r in race.province or r in race.city for r in regions):
            return False
        items = ctx.get_list("items")
        if items and race.items and not set(items) & set(race.items):
            return False
        grades = ctx.get_list("grades")
        if grades and not any(race.grade.startswith(g) for g in grades):
            return False
        kws = ctx.get_list("keywords")
        if kws and not any(k in race.name for k in kws):
            return False
        if any(k in race.name for k in ctx.get_list("exclude_keywords")):
            return False
        return True

    # ---------------- 同步 ----------------
    def should_sync(self, now: datetime) -> bool:
        last_try = config.parse_dt(self.ctx.get_setting("__last_attempt"))
        if last_try and now - last_try < SYNC_RETRY and self.ctx.get_setting("__last_ok") != "1":
            return False  # 上次失败，30 分钟内不重试
        last = config.parse_dt(self.ctx.get_setting("__last_sync"))
        if last is None:
            return True
        slots = []
        for day in (now.date() - timedelta(days=1), now.date()):
            for hm in self.ctx.get_list("sync_times"):
                try:
                    h, m = (int(x) for x in hm.split(":"))
                    slots.append(datetime(day.year, day.month, day.day, h, m))
                except ValueError:
                    continue
        passed = [s for s in slots if s <= now]
        return bool(passed) and last < max(passed)

    def sync(self, now: datetime | None = None) -> str:
        ctx, db = self.ctx, self.ctx.db
        now = now or config.now()
        now_s = config.fmt_dt(now)
        today = now.strftime("%Y-%m-%d")
        ctx.set_setting("__last_attempt", now_s)
        try:
            races = fetch_upcoming(today)
        except Exception as e:  # noqa: BLE001
            ctx.set_setting("__last_ok", "0")
            ctx.set_setting("__last_result", f"{now_s} 抓取失败：{e}")
            raise
        existing = {r["race_id"]: r for r in db.query("SELECT * FROM marathon_races WHERE custom=0")}
        new_count = 0
        for r in races:
            items = json.dumps(r.items, ensure_ascii=False)
            if r.race_id not in existing:
                db.execute(
                    "INSERT INTO marathon_races(race_id,name,grade,race_date,province,city,items,"
                    "first_seen,last_seen,notified_date) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (r.race_id, r.name, r.grade, r.race_date, r.province, r.city, items, now_s, now_s,
                     r.race_date))
                new_count += 1
            else:
                db.execute(
                    "UPDATE marathon_races SET name=?,grade=?,race_date=?,province=?,city=?,items=?,"
                    "last_seen=?,missing=0 WHERE race_id=?",
                    (r.name, r.grade, r.race_date, r.province, r.city, items, now_s, r.race_id))
        if races:  # 抓取结果为空时不判断消失，防止接口异常导致误报
            seen = {r.race_id for r in races}
            for row in db.query("SELECT race_id FROM marathon_races WHERE custom=0 AND missing=0 "
                                "AND race_date>=?", (today,)):
                if row["race_id"] not in seen:
                    db.execute("UPDATE marathon_races SET missing=1 WHERE race_id=?", (row["race_id"],))

        pending = self.notify_pending(today, races)
        self.notify_followed_changes(today)

        result = (f"{now_s} 同步成功：未来赛事 {len(races)} 场，新增 {new_count} 场"
                  f"（符合条件待推送 {pending} 场）")
        if not ctx.hub.channels_for(ctx.plugin_id):
            result += "。⚠️ 还没有可用的推送通道，添加通道后点“立即同步”即可补发"
        ctx.set_setting("__last_sync", now_s)
        ctx.set_setting("__last_ok", "1")
        ctx.set_setting("__last_result", result)
        ctx.log.info(result)
        return result

    def notify_pending(self, today: str, races: list[Race]) -> int:
        """推送尚未送达的上架通知；推送失败（如还没配置通道）则保留，下次同步再发。"""
        ctx, db = self.ctx, self.ctx.db
        rows = db.query("SELECT * FROM marathon_races WHERE custom=0 AND notified=0 AND race_date>=? "
                        "ORDER BY race_date", (today,))
        if not rows:
            return 0
        matched = [row_to_race(r) for r in rows if self.matches(row_to_race(r))]
        ids = [r["race_id"] for r in rows]

        def mark_all():
            db.executemany("UPDATE marathon_races SET notified=1 WHERE race_id=?", [(i,) for i in ids])

        if ctx.get_setting("__initialized") != "1":
            matched_all = [r for r in races if self.matches(r)]
            res = ctx.notify("🏃 马拉松赛事监控已开启",
                             f"田协日历当前共 {len(races)} 场未来赛事，符合你筛选条件的 {len(matched_all)} 场：\n\n"
                             + self._race_lines(matched_all)
                             + "\n\n之后有新赛事上架会第一时间推送。", url=self._page_url())
            if any(r.ok for r in res):
                ctx.set_setting("__initialized", "1")
                mark_all()
                return 0
            return len(matched_all)
        if not matched or not ctx.get_bool("notify_new"):
            mark_all()  # 不符合条件 / 关闭了上架通知：无需推送
            return 0
        title = (f"🏃 新赛事上架：{matched[0].name}" if len(matched) == 1
                 else f"🏃 新上架 {len(matched)} 场马拉松赛事")
        url = matched[0].url if len(matched) == 1 else self._page_url()
        res = ctx.notify(title, self._race_lines(matched)
                         + "\n\n报名一般在官宣后陆续开放。关注赛事并填写报名时间，到点会提醒你。", url=url)
        if any(r.ok for r in res):
            mark_all()
            return 0
        return len(matched)

    def notify_followed_changes(self, today: str) -> None:
        """关注赛事的改期 / 从日历消失提醒（按 key 去重，失败会在后续同步时重试）。"""
        ctx, db = self.ctx, self.ctx.db
        db.execute("UPDATE marathon_races SET notified_date=race_date WHERE followed=0 OR notified_date IS NULL")
        for row in db.query("SELECT * FROM marathon_races WHERE custom=0 AND followed=1 "
                            "AND notified_date != race_date"):
            r = row_to_race(row)
            status = ctx.deliver_once(f"moved:{r.race_id}:{r.race_date}", f"📅 关注的赛事改期：{r.name}",
                                      f"比赛日期 {row['notified_date']} → {r.race_date}\n地点：{r.place}", url=r.url)
            if status != "retry_later":
                db.execute("UPDATE marathon_races SET notified_date=race_date WHERE race_id=?", (r.race_id,))
        for row in db.query("SELECT * FROM marathon_races WHERE custom=0 AND followed=1 AND missing=1 "
                            "AND race_date>=?", (today,)):
            r = row_to_race(row)
            ctx.deliver_once(f"vanished:{r.race_id}:{r.race_date}", f"⚠️ 关注的赛事从田协日历消失：{r.name}",
                             f"原定 {r.race_date}（{r.place}）。可能延期、取消或改名，请到官方渠道确认。", url=r.url)

    def _race_lines(self, races: list[Race]) -> str:
        if not races:
            return "（暂无）"
        races = sorted(races, key=lambda r: r.race_date)
        lines = [f"- {r.race_date} {r.name}（{r.place}｜{'/'.join(r.items) or '项目未知'}｜{r.grade}）"
                 for r in races[:MAX_LIST_LINES]]
        if len(races) > MAX_LIST_LINES:
            lines.append(f"- ……等共 {len(races)} 场")
        return "\n".join(lines)

    def _page_url(self) -> str | None:
        base = config.CONFIG.public_url.rstrip("/")
        return f"{base}{self.ctx.url('/')}" if base else None

    # ---------------- 提醒 ----------------
    def candidates_for(self, row) -> list[tuple[Candidate, str, datetime]]:
        """返回 [(候选提醒, 事件名, 事件时间)]。"""
        out = []
        offsets_h = _ints(self.ctx.get_list("event_offsets"))
        for field, label in EVENTS:
            t = config.parse_dt(row[field])
            if not t:
                continue
            cands = []
            for h in offsets_h:
                expire = t if h > 0 else t + timedelta(hours=6)
                cands.append(Candidate(f"{row['race_id']}:{field}:{config.fmt_dt(t)}:{h}",
                                       t - timedelta(hours=h), expire))
            out.append((cands, label, t))
        race_day = datetime.strptime(row["race_date"], "%Y-%m-%d")
        try:
            hh, mm = (int(x) for x in (self.ctx.get_setting("race_day_time") or "20:00").split(":"))
        except ValueError:
            hh, mm = 20, 0
        cands = [Candidate(f"{row['race_id']}:race_day:{row['race_date']}:{d}",
                           race_day - timedelta(days=d) + timedelta(hours=hh, minutes=mm),
                           race_day + timedelta(days=1))
                 for d in _ints(self.ctx.get_list("race_day_offsets"))]
        out.append((cands, "比赛日", race_day))
        return out

    def check_reminders(self, now: datetime) -> None:
        since = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        for row in self.ctx.db.query(
                "SELECT * FROM marathon_races WHERE followed=1 AND race_date>=?", (since,)):
            race = row_to_race(row)
            for cands, label, t in self.candidates_for(row):
                chosen, skipped = pick_due(cands, now)
                if not chosen:
                    continue
                for c in skipped:
                    self.ctx.mark_delivered(c.key)
                if label == "比赛日":
                    days = (t.date() - now.date()).days
                    title = f"🏁 {race.name} " + ("就在明天！" if days == 1 else f"还有 {days} 天")
                    content = f"比赛日期：{race.race_date}\n地点：{race.place}\n项目：{'/'.join(race.items)}"
                else:
                    title = f"⏰ {label}提醒：{race.name}"
                    content = (f"{label}时间：{config.fmt_dt(t)}（{humanize(t - now)}）\n"
                               f"比赛日期：{race.race_date}\n地点：{race.place}")
                if row["note"]:
                    content += f"\n备注：{row['note']}"
                self.ctx.deliver_once(chosen.key, title, content,
                                      url=None if row["custom"] else race.url)

    def upcoming_events(self, now: datetime, limit: int = 5) -> list[tuple[datetime, str, str]]:
        today = now.strftime("%Y-%m-%d")
        events = []
        for row in self.ctx.db.query(
                "SELECT * FROM marathon_races WHERE followed=1 AND race_date>=?", (today,)):
            for field, label in EVENTS:
                t = config.parse_dt(row[field])
                if t and t >= now:
                    events.append((t, label, row["name"]))
            events.append((datetime.strptime(row["race_date"], "%Y-%m-%d"), "比赛日", row["name"]))
        return sorted(events)[:limit]

    def agenda(self, start: datetime, end: datetime) -> list[AgendaItem]:
        items = []
        for row in self.ctx.db.query("SELECT * FROM marathon_races WHERE followed=1 AND race_date>=?",
                                     (start.strftime("%Y-%m-%d"),)):
            link = self.ctx.url(f"/race/{row['race_id']}")
            for field, label in EVENTS:
                t = config.parse_dt(row[field])
                if t and start <= t < end:
                    items.append(AgendaItem(t, row["name"], label, link))
            day = datetime.strptime(row["race_date"], "%Y-%m-%d")
            if start.date() <= day.date() <= end.date():
                items.append(AgendaItem(day, row["name"], "比赛日", link, all_day=True))
        return items

    # ---------------- 首页卡片 ----------------
    def dashboard(self) -> list[DashboardCard]:
        """首页概况；具体的报名/比赛日节点由 agenda() 放进看板时间线，这里不重复列出。"""
        ctx = self.ctx
        today = config.now().strftime("%Y-%m-%d")
        last = ctx.get_setting("__last_sync")
        if ctx.get_setting("__last_ok") == "0":
            status = "✕ " + (ctx.get_setting("__last_result") or "上次同步失败")[:80]
        elif last:
            status = f"✓ 上次同步 {last[5:]}"
        else:
            status = "尚未同步"
        rows = ctx.db.query("SELECT * FROM marathon_races WHERE race_date>=?", (today,))
        matched = sum(1 for r in rows if r["followed"] or self.matches(row_to_race(r)))
        followed = sum(1 for r in rows if r["followed"])
        return [DashboardCard("🏃 马拉松赛事", [
            status,
            f"未来赛事 {len(rows)} 场，符合筛选 {matched} 场，已关注 {followed} 场",
        ], ctx.url("/"))]

    # ---------------- 页面 ----------------
    def router(self) -> APIRouter:
        r = APIRouter()
        ctx = self.ctx

        def back(path: str = "/", msg: str = ""):
            url = ctx.url(path) + (f"?msg={msg}" if msg else "")
            return RedirectResponse(url, status_code=303)

        @r.get("/")
        def races_page(request: Request, scope: str = "matched", q: str = "", msg: str = ""):
            now = config.now()
            today = now.strftime("%Y-%m-%d")
            rows = ctx.db.query("SELECT * FROM marathon_races WHERE race_date>=? "
                                "ORDER BY race_date, name", (today,))
            out = []
            for row in rows:
                race = row_to_race(row)
                if q and q not in race.name and q not in race.place:
                    continue
                if scope == "followed" and not row["followed"]:
                    continue
                if scope == "matched" and not (row["followed"] or self.matches(race)):
                    continue
                is_new = config.parse_dt(row["first_seen"]) >= now - timedelta(days=7)
                out.append({"row": row, "race": race, "new": is_new})
            return ctx.render(request, "races.html", races=out, scope=scope, q=q, msg=msg,
                              total=len(rows), last=ctx.get_setting("__last_result"),
                              events=self.upcoming_events(now, 8))

        @r.post("/sync")
        def sync_now():
            try:
                return back("/", self.sync())
            except Exception as e:  # noqa: BLE001
                return back("/", f"同步失败：{e}")

        @r.post("/add")
        def add_custom(name: str = Form(...), race_date: str = Form(...), place: str = Form("")):
            now_s = config.fmt_dt(config.now())
            rid = f"custom-{int(datetime.now().timestamp())}"
            ctx.db.execute(
                "INSERT INTO marathon_races(race_id,name,race_date,province,custom,first_seen,last_seen,followed)"
                " VALUES(?,?,?,?,1,?,?,1)", (rid, name.strip(), race_date, place.strip(), now_s, now_s))
            return RedirectResponse(ctx.url(f"/race/{rid}"), status_code=303)

        @r.post("/race/{race_id}/follow")
        def toggle_follow(race_id: str, back_to: str = Form("/")):
            ctx.db.execute("UPDATE marathon_races SET followed=1-followed WHERE race_id=?", (race_id,))
            return RedirectResponse(ctx.url(back_to if back_to.startswith("/") else "/"), status_code=303)

        @r.get("/race/{race_id}")
        def race_page(request: Request, race_id: str, msg: str = ""):
            row = ctx.db.one("SELECT * FROM marathon_races WHERE race_id=?", (race_id,))
            if not row:
                raise HTTPException(404)
            return ctx.render(request, "race_edit.html", row=row, race=row_to_race(row), msg=msg)

        @r.post("/race/{race_id}")
        def race_save(race_id: str, reg_open_at: str = Form(""), reg_close_at: str = Form(""),
                      draw_at: str = Form(""), note: str = Form(""), followed: str = Form(""),
                      delete: str = Form("")):
            row = ctx.db.one("SELECT * FROM marathon_races WHERE race_id=?", (race_id,))
            if not row:
                raise HTTPException(404)
            if delete and row["custom"]:
                ctx.db.execute("DELETE FROM marathon_races WHERE race_id=?", (race_id,))
                return back("/", "已删除")
            vals = [config.fmt_dt(config.parse_dt(v)) or None for v in (reg_open_at, reg_close_at, draw_at)]
            ctx.db.execute("UPDATE marathon_races SET reg_open_at=?, reg_close_at=?, draw_at=?, note=?, "
                           "followed=? WHERE race_id=?", (*vals, note.strip(), 1 if followed else 0, race_id))
            return back(f"/race/{race_id}", "已保存")

        return r
