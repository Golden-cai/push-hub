"""待办与备忘插件：定时提醒、重复提醒、每日早报。"""
from __future__ import annotations

import calendar
from datetime import datetime, timedelta

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from app import config
from app.plugin_api import AgendaItem, BasePlugin, DashboardCard, SettingField

SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL DEFAULT 'todo',        -- todo | memo
  title TEXT NOT NULL,
  content TEXT NOT NULL DEFAULT '',
  remind_at TEXT,                           -- 下一次提醒时间
  repeat TEXT NOT NULL DEFAULT 'none',
  repeat_anchor TEXT,                       -- 重复的起点，避免按月重复时日期漂移
  reminded INTEGER NOT NULL DEFAULT 0,      -- 非重复提醒是否已发
  done INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""

REPEATS = {"none": "不重复", "daily": "每天", "workday": "工作日", "weekly": "每周",
           "monthly": "每月", "yearly": "每年"}
KINDS = {"todo": "待办", "memo": "备忘"}
LATE_NOTE = timedelta(minutes=10)


def add_months(t: datetime, n: int) -> datetime:
    y, m = divmod(t.month - 1 + n, 12)
    year, month = t.year + y, m + 1
    day = min(t.day, calendar.monthrange(year, month)[1])
    return t.replace(year=year, month=month, day=day)


def next_occurrence(anchor: datetime, repeat: str, after: datetime) -> datetime | None:
    """返回 anchor 按 repeat 规则重复时，第一个晚于 after 的时间。"""
    if repeat == "none":
        return None
    if repeat in ("monthly", "yearly"):
        step = 1 if repeat == "monthly" else 12
        k = 0
        while True:
            t = add_months(anchor, k * step)
            if t > after:
                return t
            k += 1
    if repeat == "weekly":
        delta = timedelta(days=7)
    else:  # daily / workday
        delta = timedelta(days=1)
    t = anchor
    if t <= after:  # 跳到 after 附近再逐步前进，避免长时间循环
        periods = (after - t) // delta
        t += delta * periods
    while t <= after or (repeat == "workday" and t.weekday() >= 5):
        t += delta
    return t


class RemindersPlugin(BasePlugin):
    settings = [
        SettingField("digest", "每日早报（汇总今天的待办和逾期未完成）", "1", type="bool"),
        SettingField("digest_time", "早报发送时间", "08:00"),
    ]
    nav = [("待办备忘", "/")]
    tick_interval = 30

    def on_load(self) -> None:
        self.ctx.db.executescript(SCHEMA)

    # ---------------- 定时 ----------------
    def tick(self, now: datetime) -> None:
        self.check_due(now)
        self.maybe_digest(now)

    def check_due(self, now: datetime) -> None:
        db = self.ctx.db
        rows = db.query("SELECT * FROM reminders_items WHERE done=0 AND reminded=0 "
                        "AND remind_at IS NOT NULL AND remind_at<=?", (config.fmt_dt(now),))
        for row in rows:
            t = config.parse_dt(row["remind_at"])
            label = "待办提醒" if row["kind"] == "todo" else "备忘提醒"
            title = f"{'📝' if row['kind'] == 'todo' else '🗒'} {label}：{row['title']}"
            content = row["content"] or ""
            if now - t > LATE_NOTE:
                content = (content + "\n\n" if content else "") + f"（补发，原定 {row['remind_at']}）"
            if row["repeat"] != "none":
                content = (content + "\n" if content else "") + f"重复：{REPEATS.get(row['repeat'])}"
            status = self.ctx.deliver_once(f"item:{row['id']}:{row['remind_at']}", title, content)
            if status == "retry_later":
                continue
            anchor = config.parse_dt(row["repeat_anchor"]) or t
            nxt = next_occurrence(anchor, row["repeat"], max(now, t))
            if nxt:
                db.execute("UPDATE reminders_items SET remind_at=? WHERE id=?",
                           (config.fmt_dt(nxt), row["id"]))
            else:
                db.execute("UPDATE reminders_items SET reminded=1 WHERE id=?", (row["id"],))

    def maybe_digest(self, now: datetime) -> None:
        if not self.ctx.get_bool("digest"):
            return
        try:
            h, m = (int(x) for x in self.ctx.get_setting("digest_time").split(":"))
        except ValueError:
            return
        send_at = now.replace(hour=h, minute=m)
        # 只在发送时间后 2 小时内补发，避免中午开机才收到“早报”
        if not (send_at <= now < send_at + timedelta(hours=2)):
            return
        today = now.strftime("%Y-%m-%d")
        key = f"digest:{today}"
        if self.ctx.db.one("SELECT 1 FROM delivery_keys WHERE key=? AND done=1",
                           (f"{self.ctx.plugin_id}:{key}",)):
            return
        overdue, todays = self.todo_status(now)
        if not overdue and not todays:
            self.ctx.mark_delivered(key)
            return
        lines = []
        if todays:
            lines.append("**今天**")
            lines += [f"- {r['remind_at'][11:]} {r['title']}" for r in todays]
        if overdue:
            lines.append("**逾期未完成**")
            lines += [f"- {r['remind_at']} {r['title']}" for r in overdue]
        self.ctx.deliver_once(key, f"☀️ 今日待办（{len(todays)} 项）", "\n".join(lines))

    def todo_status(self, now: datetime):
        today = now.strftime("%Y-%m-%d")
        rows = self.ctx.db.query("SELECT * FROM reminders_items WHERE kind='todo' AND done=0 "
                                 "AND remind_at IS NOT NULL ORDER BY remind_at")
        overdue = [r for r in rows if r["remind_at"] < today]
        todays = [r for r in rows if r["remind_at"].startswith(today)]
        return overdue, todays

    def agenda(self, start: datetime, end: datetime) -> list[AgendaItem]:
        items = []
        for r in self.ctx.db.query("SELECT * FROM reminders_items WHERE done=0 AND remind_at IS NOT NULL "
                                   "AND remind_at<?", (config.fmt_dt(end),)):
            t = config.parse_dt(r["remind_at"])
            link = self.ctx.url(f"/{r['id']}/edit")
            tag = KINDS[r["kind"]] + ("（" + REPEATS[r["repeat"]] + "）" if r["repeat"] != "none" else "")
            if t >= start:
                items.append(AgendaItem(t, r["title"], tag, link))
            elif r["kind"] == "todo":  # 过了提醒时间还没完成的待办
                items.append(AgendaItem(t, r["title"], tag, link, overdue=True))
        return items

    def dashboard(self) -> list[DashboardCard]:
        """首页概况；具体时间点由 agenda() 放进看板时间线。"""
        overdue, todays = self.todo_status(config.now())
        counts = {r["kind"]: r["n"] for r in self.ctx.db.query(
            "SELECT kind, COUNT(*) n FROM reminders_items WHERE done=0 GROUP BY kind")}
        return [DashboardCard("📝 待办与备忘", [
            f"未完成待办 {counts.get('todo', 0)} 项（今天 {len(todays)}，逾期 {len(overdue)}）",
            f"备忘 {counts.get('memo', 0)} 条",
        ], self.ctx.url("/"))]

    # ---------------- 页面 ----------------
    def router(self) -> APIRouter:
        r = APIRouter()
        ctx = self.ctx

        def back(path: str = "/", msg: str = ""):
            return RedirectResponse(ctx.url(path) + (f"?msg={msg}" if msg else ""), status_code=303)

        @r.get("/")
        def list_page(request: Request, kind: str = "todo", show_done: int = 0, msg: str = ""):
            kind = kind if kind in KINDS else "todo"
            where = "kind=?" + ("" if show_done else " AND done=0")
            rows = ctx.db.query(
                f"SELECT * FROM reminders_items WHERE {where} "
                "ORDER BY done, remind_at IS NULL, remind_at, id DESC", (kind,))
            return ctx.render(request, "items.html", rows=rows, kind=kind, kinds=KINDS,
                              repeats=REPEATS, show_done=show_done, msg=msg, edit=None,
                              now=config.fmt_dt(config.now()))

        @r.get("/{item_id}/edit")
        def edit_page(request: Request, item_id: int):
            row = ctx.db.one("SELECT * FROM reminders_items WHERE id=?", (item_id,))
            if not row:
                raise HTTPException(404)
            return ctx.render(request, "items.html", rows=[], kind=row["kind"], kinds=KINDS,
                              repeats=REPEATS, show_done=0, msg="", edit=row,
                              now=config.fmt_dt(config.now()))

        @r.post("/save")
        def save(title: str = Form(...), content: str = Form(""), kind: str = Form("todo"),
                 remind_at: str = Form(""), repeat: str = Form("none"), item_id: str = Form("")):
            kind = kind if kind in KINDS else "todo"
            repeat = repeat if repeat in REPEATS else "none"
            t = config.parse_dt(remind_at)
            if repeat != "none" and not t:
                return back(f"/?kind={kind}", "重复提醒需要设置提醒时间")
            now = config.now()
            now_s = config.fmt_dt(now)
            anchor = t
            if t and repeat != "none" and t <= now:  # 重复提醒的起点已过：从下一次开始，不补发
                t = next_occurrence(t, repeat, now)
            vals = (kind, title.strip(), content.strip(), config.fmt_dt(t) or None, repeat,
                    config.fmt_dt(anchor) or None, now_s)
            if item_id:
                ctx.db.execute("UPDATE reminders_items SET kind=?, title=?, content=?, remind_at=?, repeat=?, "
                               "repeat_anchor=?, updated_at=?, reminded=0 WHERE id=?", (*vals, int(item_id)))
            else:
                ctx.db.execute("INSERT INTO reminders_items(kind,title,content,remind_at,repeat,repeat_anchor,"
                               "updated_at,created_at) VALUES(?,?,?,?,?,?,?,?)", (*vals, now_s))
            return RedirectResponse(ctx.url(f"/?kind={kind}"), status_code=303)

        @r.post("/{item_id}/done")
        def toggle_done(item_id: int):
            row = ctx.db.one("SELECT kind FROM reminders_items WHERE id=?", (item_id,))
            if not row:
                raise HTTPException(404)
            ctx.db.execute("UPDATE reminders_items SET done=1-done, updated_at=? WHERE id=?",
                           (config.fmt_dt(config.now()), item_id))
            return RedirectResponse(ctx.url(f"/?kind={row['kind']}"), status_code=303)

        @r.post("/{item_id}/delete")
        def delete(item_id: int):
            row = ctx.db.one("SELECT kind FROM reminders_items WHERE id=?", (item_id,))
            ctx.db.execute("DELETE FROM reminders_items WHERE id=?", (item_id,))
            return RedirectResponse(ctx.url(f"/?kind={row['kind'] if row else 'todo'}"), status_code=303)

        return r
