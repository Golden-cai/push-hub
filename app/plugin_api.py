"""插件开发接口。

一个插件就是 plugins/ 下的一个目录：

    plugins/<id>/
        plugin.json        # {"id","name","version","description","entry": "模块:类名"}
        __init__.py
        <模块>.py          # 定义继承 BasePlugin 的类
        templates/         # 可选，页面模板，模板里用 {% extends "base.html" %}

插件通过 self.ctx（PluginContext）使用核心能力：推送消息、可靠投递、读写设置、
访问数据库、渲染页面、注册新的推送通道类型。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request

from .channels import ChannelType, register_channel_type

if TYPE_CHECKING:
    from fastapi.templating import Jinja2Templates

    from .db import Database
    from .hub import Hub, SendResult


@dataclass
class SettingField:
    """插件设置项，核心会自动在“插件设置”页渲染表单。

    type: text | textarea | bool | number | multiselect（options 为可选值，存为逗号分隔）
    """
    key: str
    label: str
    default: str = ""
    help: str = ""
    type: str = "text"
    options: list[str] = field(default_factory=list)


@dataclass
class DashboardCard:
    title: str
    lines: list[str]
    link: str | None = None


@dataclass
class AgendaItem:
    """看板“即将到来”时间线上的一个节点。"""
    time: datetime
    title: str
    tag: str                      # 例如 “报名截止”、“待办”
    link: str | None = None
    all_day: bool = False         # 只有日期没有具体时间（如比赛日）
    overdue: bool = False         # 已过期但未完成（如逾期待办）


class PluginContext:
    def __init__(self, plugin_id: str, db: "Database", hub: "Hub", templates: "Jinja2Templates",
                 settings_schema: list[SettingField]):
        self.plugin_id = plugin_id
        self.db = db
        self.hub = hub
        self.templates = templates
        self._schema = {f.key: f for f in settings_schema}
        self.log = logging.getLogger(f"pushhub.plugin.{plugin_id}")
        self.registered_channel_types: list[str] = []

    # ---- 推送 ----
    def notify(self, title: str, content: str = "", url: str | None = None) -> list["SendResult"]:
        return self.hub.notify(title, content, source=self.plugin_id, url=url)

    def deliver_once(self, key: str, title: str, content: str = "", url: str | None = None) -> str:
        return self.hub.deliver_once(f"{self.plugin_id}:{key}", title, content, self.plugin_id, url)

    def mark_delivered(self, key: str) -> None:
        self.hub.mark_delivered(f"{self.plugin_id}:{key}")

    # ---- 设置 ----
    def _skey(self, key: str) -> str:
        return f"plugin.{self.plugin_id}.{key}"

    def get_setting(self, key: str) -> str:
        default = self._schema[key].default if key in self._schema else ""
        return self.db.get_setting(self._skey(key), default) or ""

    def get_list(self, key: str) -> list[str]:
        raw = self.get_setting(key).replace("，", ",").replace("\n", ",")
        return [s.strip() for s in raw.split(",") if s.strip()]

    def get_bool(self, key: str) -> bool:
        return self.get_setting(key) in ("1", "true", "on", "yes")

    def set_setting(self, key: str, value: str) -> None:
        self.db.set_setting(self._skey(key), value)

    # ---- 页面 ----
    def url(self, path: str = "/") -> str:
        return f"/p/{self.plugin_id}{path}"

    def render(self, request: Request, template: str, **context: Any):
        return self.templates.TemplateResponse(
            request, f"{self.plugin_id}/{template}", {"plugin_url": self.url, **context})

    # ---- 扩展 ----
    def register_channel(self, ct: ChannelType) -> None:
        """注册代码实现的通道类型；插件卸载时会自动移除。"""
        ct.origin = "plugin"
        register_channel_type(ct)
        self.registered_channel_types.append(ct.type)


class BasePlugin:
    """所有插件的基类。子类按需覆盖下列属性和方法。"""

    # 以下元信息会被 plugin.json 中的同名字段覆盖
    id: str = ""
    name: str = ""
    version: str = "0.0.0"
    description: str = ""

    settings: list[SettingField] = []
    nav: list[tuple[str, str]] = []      # 导航菜单 [(标题, 插件内路径)]
    tick_interval: int = 60               # tick() 调用间隔（秒）

    def __init__(self, ctx: PluginContext):
        self.ctx = ctx

    def on_load(self) -> None:
        """启动时调用一次（无论是否启用），用于建表等初始化。"""

    def router(self) -> APIRouter | None:
        """返回页面/接口路由，挂载在 /p/<id>/ 下，已有登录保护。"""
        return None

    def tick(self, now: datetime) -> None:
        """插件启用时由调度器定期调用，用于定时抓取、到点提醒等。"""

    def dashboard(self) -> list[DashboardCard]:
        """首页展示的摘要卡片。"""
        return []

    def agenda(self, start: datetime, end: datetime) -> list[AgendaItem]:
        """看板时间线：返回 [start, end) 之间的节点，以及仍未处理的逾期项（overdue=True）。"""
        return []
