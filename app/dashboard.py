"""首页看板的数据汇总。

口径：一次 notify 是一条“消息”，发往多个通道时在 push_log 中有多行、共享 msg_id；
消息“送达” = 至少一个通道成功。通道健康按 push_log 每行（每个通道一次发送）统计。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import config
from .db import Database
from .plugin_api import AgendaItem

RANGES = {"today": ("今天", 1), "7d": ("近 7 天", 7), "30d": ("近 30 天", 30)}
MAX_SERIES = 6           # 来源超过这个数折叠为“其他”
AGENDA_DAYS = 7
WEEKDAYS = "一二三四五六日"


@dataclass
class Period:
    key: str
    label: str
    start: datetime
    end: datetime
    prev_start: datetime
    hourly: bool


def period_for(key: str, now: datetime) -> Period:
    key = key if key in RANGES else "7d"
    label, days = RANGES[key]
    start = datetime(now.year, now.month, now.day) - timedelta(days=days - 1)
    end = datetime(now.year, now.month, now.day) + timedelta(days=1)
    return Period(key, label, start, end, start - timedelta(days=days), hourly=(days == 1))


def _messages(db: Database, since: datetime, until: datetime) -> list[dict]:
    rows = db.query(
        "SELECT COALESCE(msg_id, 'row' || id) AS mid, MIN(created_at) AS at, MIN(source) AS source, "
        "MAX(ok) AS ok FROM push_log WHERE created_at>=? AND created_at<? GROUP BY mid",
        (config.fmt_dt(since), config.fmt_dt(until)))
    return [dict(r) for r in rows]


def _pct(ok: int, total: int) -> float | None:
    return round(ok * 100 / total, 1) if total else None


def kpis(db: Database, p: Period) -> dict:
    cur = _messages(db, p.start, p.end)
    prev = _messages(db, p.prev_start, p.start)
    cur_ok, prev_ok = sum(m["ok"] for m in cur), sum(m["ok"] for m in prev)
    return {
        "messages": len(cur), "messages_prev": len(prev),
        "failed": len(cur) - cur_ok,
        "rate": _pct(cur_ok, len(cur)), "rate_prev": _pct(prev_ok, len(prev)),
    }


def source_order(db: Database, plugin_names: dict[str, str]) -> list[tuple[str, str]]:
    """来源的固定顺序（颜色跟随来源，不随数据多少变化）：插件按 id 排序，然后 API、手动。"""
    known = [(pid, name) for pid, name in sorted(plugin_names.items())]
    known += [("api", "推送 API"), ("manual", "手动发送")]
    seen = {k for k, _ in known}
    extra = [r["source"] for r in db.query("SELECT DISTINCT source FROM push_log") if r["source"] not in seen]
    return known + [(s, s) for s in sorted(extra)]


def trend(db: Database, p: Period, sources: list[tuple[str, str]]) -> dict:
    if len(sources) > MAX_SERIES:
        kept = sources[:MAX_SERIES - 1]
        series = kept + [("__other", "其他")]
    else:
        kept = series = sources
    keep_ids = {k for k, _ in kept}
    if p.hourly:
        buckets = [(f"{h:02d}", f"{h:02d}:00") for h in range(24)]
        key_of = lambda at: at[11:13]  # noqa: E731
    else:
        days = (p.end - p.start).days
        dates = [p.start + timedelta(days=i) for i in range(days)]
        buckets = [(d.strftime("%Y-%m-%d"), f"{d:%m-%d} 周{WEEKDAYS[d.weekday()]}") for d in dates]
        key_of = lambda at: at[:10]  # noqa: E731
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    failed: dict[str, int] = defaultdict(int)
    for m in _messages(db, p.start, p.end):
        b = key_of(m["at"])
        sid = m["source"] if m["source"] in keep_ids else "__other"
        counts[b][sid] += 1
        if not m["ok"]:
            failed[b] += 1
    rows = []
    for key, label in buckets:
        values = [counts[key].get(sid, 0) for sid, _ in series]
        rows.append({"key": key, "label": label,
                     "short": key if p.hourly else key[5:], "values": values,
                     "total": sum(values), "failed": failed.get(key, 0)})
    totals = [sum(r["values"][i] for r in rows) for i in range(len(series))]
    return {"series": [{"id": s, "name": n, "total": t} for (s, n), t in zip(series, totals)],
            "rows": rows, "hourly": p.hourly}


def channel_health(db: Database, p: Period, type_labels: dict[str, str]) -> list[dict]:
    out = []
    since = config.fmt_dt(p.start)
    for ch in db.query("SELECT * FROM channels ORDER BY id"):
        stats = db.one("SELECT COUNT(*) total, COALESCE(SUM(ok),0) ok FROM push_log "
                       "WHERE channel=? AND created_at>=?", (ch["name"], since))
        last = db.one("SELECT created_at, ok, detail FROM push_log WHERE channel=? ORDER BY id DESC LIMIT 1",
                      (ch["name"],))
        last_ok = db.one("SELECT created_at FROM push_log WHERE channel=? AND ok=1 ORDER BY id DESC LIMIT 1",
                         (ch["name"],))
        last_err = db.one("SELECT created_at, detail FROM push_log WHERE channel=? AND ok=0 "
                          "AND created_at>=? ORDER BY id DESC LIMIT 1", (ch["name"], since))
        total, ok = stats["total"], stats["ok"]
        if not ch["enabled"]:
            status = ("muted", "–", "已停用")
        elif last and not last["ok"]:
            status = ("critical", "✕", "最近一次失败")
        elif total and ok < total:
            status = ("warning", "!", "有失败")
        elif total:
            status = ("good", "✓", "正常")
        else:
            status = ("muted", "–", "暂无推送")
        out.append({
            "id": ch["id"], "name": ch["name"], "type": type_labels.get(ch["type"], ch["type"]),
            "total": total, "ok": ok, "failed": total - ok,
            "last_ok": last_ok["created_at"] if last_ok else "",
            "last_err": last_err["detail"] if last_err else "",
            "last_err_at": last_err["created_at"] if last_err else "",
            "status": status,
        })
    return out


def agenda(manager, now: datetime) -> dict:
    end = now + timedelta(days=AGENDA_DAYS)
    items: list[tuple[AgendaItem, str]] = []
    for info in manager.enabled_plugins():
        try:
            items += [(it, info.name) for it in info.instance.agenda(now, end)]
        except Exception:  # noqa: BLE001  一个插件出错不影响看板
            continue
    overdue = sorted((x for x in items if x[0].overdue), key=lambda x: x[0].time)
    upcoming = sorted((x for x in items if not x[0].overdue), key=lambda x: (x[0].time, not x[0].all_day))
    groups: dict[str, list] = {}
    for it, plugin in upcoming:
        d = it.time.date()
        delta = (d - now.date()).days
        head = {0: "今天", 1: "明天", 2: "后天"}.get(delta, f"{d:%m-%d}")
        head += f" · 周{WEEKDAYS[d.weekday()]}"
        groups.setdefault(head, []).append({"item": it, "plugin": plugin})
    return {"overdue": [{"item": it, "plugin": p} for it, p in overdue], "groups": groups,
            "count": len(upcoming), "days": AGENDA_DAYS}


def build(db: Database, manager, type_labels: dict[str, str], range_key: str) -> dict:
    now = config.now()
    p = period_for(range_key, now)
    plugin_names = {i.id: i.name for i in manager.plugins.values() if i.instance}
    sources = source_order(db, plugin_names)
    health = channel_health(db, p, type_labels)
    return {
        "period": p, "ranges": RANGES, "now": now,
        "kpi": kpis(db, p),
        "trend": trend(db, p, sources),
        "health": health,
        "health_bad": sum(1 for h in health if h["status"][0] in ("critical", "warning")),
        "health_critical": sum(1 for h in health if h["status"][0] == "critical"),
        "enabled_channels": sum(1 for h in health if h["status"][2] != "已停用"),
        "agenda": agenda(manager, now),
    }
