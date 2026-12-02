"""运行配置与时间工具。

配置文件 config.json 放在项目根目录；首次启动时若不存在会自动生成，
并随机生成后台密码与推送 API Token。
"""
from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("PUSHHUB_CONFIG") or ROOT / "config.json")
DT_FMT = "%Y-%m-%d %H:%M"


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 8080
    username: str = "admin"
    password: str = ""
    api_token: str = ""
    timezone: str = "Asia/Shanghai"
    db_path: str = "data/pushhub.db"
    plugins_dir: str = "plugins"
    # 对外访问地址（可选），用于消息里的链接，例如 http://192.168.1.10:8080
    public_url: str = ""
    # 允许在网页上传/卸载插件。插件是 Python 代码，若后台暴露到外网，建议改为 false
    allow_plugin_upload: bool = True
    # 只启用这些内置通道预设（type 名，见 app/channel_presets.json）；留空 = 全部
    channel_presets: list = field(default_factory=list)

    @property
    def db_file(self) -> Path:
        p = Path(self.db_path)
        return p if p.is_absolute() else ROOT / p

    @property
    def plugins_path(self) -> Path:
        p = Path(self.plugins_dir)
        return p if p.is_absolute() else ROOT / p


def load_config(path: Path = CONFIG_PATH) -> tuple[Config, bool]:
    """读取配置；不存在时生成。返回 (配置, 是否新生成)。"""
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        known = {k: v for k, v in data.items() if k in Config.__dataclass_fields__}
        return Config(**known), False
    cfg = Config(password=secrets.token_urlsafe(9), api_token=secrets.token_urlsafe(18))
    path.write_text(json.dumps(cfg.__dict__, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg, True


CONFIG, CONFIG_CREATED = load_config()
TZ = ZoneInfo(CONFIG.timezone)


def now() -> datetime:
    """当前本地时间（按配置时区，去掉时区信息，精确到分钟）。"""
    return datetime.now(TZ).replace(tzinfo=None, second=0, microsecond=0)


def fmt_dt(dt: datetime | None) -> str:
    return dt.strftime(DT_FMT) if dt else ""


def parse_dt(value: str | None) -> datetime | None:
    """解析 'YYYY-MM-DD HH:MM' 或 HTML datetime-local 的 'YYYY-MM-DDTHH:MM'。空值返回 None。"""
    if not value or not value.strip():
        return None
    s = value.strip().replace("T", " ")
    if len(s) == 10:
        s += " 00:00"
    return datetime.strptime(s[:16], DT_FMT)
