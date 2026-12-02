"""消息中枢：把一条消息按路由规则分发到各推送通道，并记录推送日志。"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from . import config
from .channels import all_channel_types
from .db import Database

log = logging.getLogger("pushhub.hub")

RETRY_INTERVAL = timedelta(minutes=5)
MAX_ATTEMPTS = 5


@dataclass
class SendResult:
    channel: str
    ok: bool
    detail: str


class Hub:
    def __init__(self, db: Database):
        self.db = db

    def channels_for(self, source: str):
        rows = self.db.query("SELECT * FROM channels WHERE enabled=1 ORDER BY id")
        picked = []
        for r in rows:
            allowed = [s.strip() for s in r["sources"].split(",") if s.strip()]
            if not allowed or source in allowed:
                picked.append(r)
        return picked

    def send_to_channel(self, ch, title: str, content: str, url: str | None,
                        types: dict | None = None) -> SendResult:
        ct = (types if types is not None else all_channel_types(self.db)).get(ch["type"])
        if ct is None:
            return SendResult(ch["name"], False, f"未知通道类型 {ch['type']}（提供它的插件可能未启用）")
        try:
            detail = ct.send(json.loads(ch["config"]), title, content, url)
            return SendResult(ch["name"], True, detail)
        except Exception as e:  # noqa: BLE001  任何通道异常都不应影响其他通道
            log.warning("通道 %s 推送失败: %s", ch["name"], e)
            return SendResult(ch["name"], False, f"{type(e).__name__}: {e}")

    def _log(self, source: str, title: str, content: str, r: SendResult, msg_id: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO push_log(created_at,source,title,content,channel,ok,detail,msg_id) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (config.fmt_dt(config.now()), source, title, content, r.channel, int(r.ok), r.detail[:500],
             msg_id or uuid.uuid4().hex[:16]),
        )

    def notify(self, title: str, content: str = "", source: str = "core",
               url: str | None = None) -> list[SendResult]:
        """推送一条消息到所有匹配的已启用通道。至少一个通道成功即视为送达。"""
        channels = self.channels_for(source)
        if not channels:
            results = [SendResult("(无可用通道)", False, f"没有接收来源 {source} 的已启用通道")]
        else:
            types = all_channel_types(self.db)
            results = [self.send_to_channel(ch, title, content, url, types) for ch in channels]
        msg_id = uuid.uuid4().hex[:16]
        for r in results:
            self._log(source, title, content, r, msg_id)
        return results

    def deliver_once(self, key: str, title: str, content: str = "", source: str = "core",
                     url: str | None = None) -> str:
        """按 key 去重的可靠投递，适合提醒类消息。

        返回 'sent'（本次送达）、'already'（之前已处理）、'retry_later'（失败，稍后重试）、
        'gave_up'（多次失败后放弃）。
        """
        now = config.now()
        row = self.db.one("SELECT * FROM delivery_keys WHERE key=?", (key,))
        if row:
            if row["done"]:
                return "already"
            if now - config.parse_dt(row["last_try"]) < RETRY_INTERVAL:
                return "retry_later"
        attempts = (row["attempts"] if row else 0) + 1
        ok = any(r.ok for r in self.notify(title, content, source, url))
        done = ok or attempts >= MAX_ATTEMPTS
        self.db.execute(
            "INSERT INTO delivery_keys(key,attempts,done,last_try) VALUES(?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET attempts=excluded.attempts, done=excluded.done, "
            "last_try=excluded.last_try",
            (key, attempts, int(done), config.fmt_dt(now)),
        )
        if ok:
            return "sent"
        return "gave_up" if done else "retry_later"

    def mark_delivered(self, key: str) -> None:
        """不推送，直接把 key 标记为已处理（用于跳过过期/被合并的提醒）。"""
        self.db.execute(
            "INSERT OR IGNORE INTO delivery_keys(key,attempts,done,last_try) VALUES(?,0,1,?)",
            (key, config.fmt_dt(config.now())),
        )
