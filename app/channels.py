"""推送通道类型。

推送通道不写死在代码里：每种“通道类型”就是一份 JSON 描述 —— 要填哪些字段（令牌等），
以及如何拼出 HTTP 请求、如何判断成功。来源有三处：

1. 内置预设  app/channel_presets.json（PushPlus、Server酱、钉钉、飞书、Bark……）
2. 自定义类型  在后台“通道类型”页面新建，存在数据库 channel_types 表，即改即用
3. 插件代码  极少数无法用 HTTP 模板描述的（比如 SMTP 邮件），插件可用 register_channel 注册

JSON 描述格式见 README 的“自定义通道类型”一节。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import quote

import httpx
from jinja2 import TemplateSyntaxError
from jinja2.sandbox import SandboxedEnvironment

if TYPE_CHECKING:
    from .db import Database

TIMEOUT = httpx.Timeout(15.0)
PRESETS_FILE = Path(__file__).parent / "channel_presets.json"
BODY_TYPES = ("json", "form", "text", "none")
# 模板内置变量，字段 key 不能与之重名
RESERVED = {"title", "content", "url", "markdown", "text", "now_ts", "now_ms"}


class ChannelError(Exception):
    pass


@dataclass
class Field:
    key: str
    label: str
    placeholder: str = ""
    required: bool = True


@dataclass
class ChannelType:
    type: str
    label: str
    help: str
    fields: list[Field]
    send: Callable[[dict, str, str, str | None], str]  # (配置, 标题, 内容, 链接) -> 结果说明
    origin: str = "plugin"          # preset | custom | plugin
    spec: dict | None = None        # HTTP 类型的原始 JSON 描述
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 模板渲染
_env = SandboxedEnvironment(autoescape=False, keep_trailing_newline=True)
_env.filters["urlpath"] = lambda v: quote(str(v), safe="")   # 连 / 也编码，适合放在路径里
_env.filters["json"] = lambda v: json.dumps(v, ensure_ascii=False)


def _hmac_sha256_b64(key: str, msg: str) -> str:
    return base64.b64encode(hmac.new(str(key).encode(), str(msg).encode(), hashlib.sha256).digest()).decode()


_env.globals.update(hmac_sha256_b64=_hmac_sha256_b64)
_cache: dict[str, Any] = {}


def render(tpl: str, ctx: dict) -> str:
    t = _cache.get(tpl)
    if t is None:
        t = _cache[tpl] = _env.from_string(tpl)
    return t.render(ctx)


def render_obj(obj: Any, ctx: dict, omit_empty: bool) -> Any:
    """递归渲染 JSON 结构中的字符串；omit_empty 时去掉渲染后为空字符串的字段。"""
    if isinstance(obj, str):
        return render(obj, ctx)
    if isinstance(obj, list):
        return [render_obj(v, ctx, omit_empty) for v in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            rv = render_obj(v, ctx, omit_empty)
            if omit_empty and rv == "":
                continue
            out[k] = rv
        return out
    return obj


def build_context(fields: list[Field], cfg: dict, title: str, content: str, url: str | None) -> dict:
    ctx = {f.key: (cfg.get(f.key) or "").strip() for f in fields}
    url = url or ""
    now = time.time()
    ctx.update(
        title=title, content=content, url=url,
        markdown=content + (f"\n\n[查看详情]({url})" if url else ""),
        text=f"{title}\n{content}" + (f"\n{url}" if url else ""),
        now_ts=str(int(now)), now_ms=str(int(now * 1000)),
    )
    return ctx


@dataclass
class PreparedRequest:
    method: str
    url: str
    headers: dict
    kwargs: dict


def build_request(spec: dict, fields: list[Field], cfg: dict, title: str, content: str,
                  url: str | None) -> PreparedRequest:
    ctx = build_context(fields, cfg, title, content, url)
    req = spec["request"]
    omit = bool(req.get("omit_empty", True))
    headers = {k: v for k, v in render_obj(req.get("headers") or {}, ctx, True).items()}
    body_type = req.get("body_type", "json")
    kwargs: dict = {}
    if body_type == "json":
        kwargs["json"] = render_obj(req.get("body") or {}, ctx, omit)
    elif body_type == "form":
        kwargs["data"] = render_obj(req.get("body") or {}, ctx, omit)
    elif body_type == "text":
        kwargs["content"] = render(req.get("body") or "", ctx).encode("utf-8")
        headers.setdefault("Content-Type", "text/plain; charset=utf-8")
    return PreparedRequest(req.get("method", "POST").upper(), render(req["url"], ctx).strip(), headers, kwargs)


def dig(data: Any, path: str | None) -> Any:
    if not path:
        return None
    for part in path.split("."):
        if isinstance(data, dict):
            data = data.get(part)
        elif isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        else:
            return None
    return data


def _error_msg(data: Any, paths: Any) -> Any:
    """error_path 可以是一个路径，也可以是按顺序回退的路径列表。"""
    for p in paths if isinstance(paths, list) else [paths]:
        v = dig(data, p)
        if v not in (None, ""):
            return v
    return None


def check_response(spec: dict, status: int, text: str) -> str:
    if status >= 400:
        try:
            msg = _error_msg(json.loads(text), spec.get("error_path"))
        except ValueError:
            msg = None
        raise ChannelError(f"HTTP {status}：{msg or text[:200]}")
    succ = spec.get("success") or {}
    if not succ.get("path"):
        return f"HTTP {status} {text[:300]}".strip()
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ChannelError(f"返回的不是 JSON：{text[:200]}") from e
    value = dig(data, succ["path"])
    expected = succ.get("equals")
    ok = value in expected if isinstance(expected, list) else value == expected
    if not ok:
        msg = _error_msg(data, spec.get("error_path")) or text[:200]
        raise ChannelError(f"{succ['path']}={value!r}：{msg}")
    return f"ok {text[:300]}"


def mask_secrets(text: str, cfg: dict) -> str:
    """服务端返回里可能回显令牌（如 WxPusher 回显 SPT），写日志前遮掉。"""
    for v in cfg.values():
        v = str(v or "").strip()
        if len(v) >= 6:
            text = text.replace(v, v[:4] + "***")
    return text


def _do_request(p: PreparedRequest) -> httpx.Response:
    return httpx.request(p.method, p.url, headers=p.headers, timeout=TIMEOUT, **p.kwargs)


# ---------------------------------------------------------------- JSON 描述 → 通道类型
def validate_spec(spec: Any) -> list[Field]:
    """校验通道类型描述，返回字段列表；不合法时抛 ValueError（信息给用户看）。"""
    if not isinstance(spec, dict):
        raise ValueError("顶层必须是 JSON 对象")
    for k in ("type", "label", "request"):
        if not spec.get(k):
            raise ValueError(f"缺少 {k}")
    if not str(spec["type"]).replace("_", "").isalnum():
        raise ValueError("type 只能包含字母、数字和下划线")
    req = spec["request"]
    if not isinstance(req, dict) or not req.get("url"):
        raise ValueError("request.url 必填")
    if req.get("body_type", "json") not in BODY_TYPES:
        raise ValueError(f"request.body_type 只能是 {', '.join(BODY_TYPES)}")
    if req.get("method", "POST").upper() not in ("GET", "POST", "PUT", "PATCH"):
        raise ValueError("request.method 只能是 GET/POST/PUT/PATCH")
    fields = []
    for f in spec.get("fields") or []:
        if not isinstance(f, dict) or not f.get("key") or not str(f["key"]).isidentifier():
            raise ValueError(f"字段定义不合法：{f}")
        if f["key"] in RESERVED:
            raise ValueError(f"字段 key 不能用保留名 {f['key']}（保留：{', '.join(sorted(RESERVED))}）")
        fields.append(Field(f["key"], f.get("label") or f["key"], f.get("placeholder", ""),
                            bool(f.get("required", True))))
    # 预渲染一遍，提前暴露模板语法错误
    try:
        build_request(spec, fields, {f.key: "x" for f in fields}, "t", "c", "https://e.x")
    except TemplateSyntaxError as e:
        raise ValueError(f"模板语法错误（第 {e.lineno} 行）：{e.message}") from e
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"模板渲染失败：{e}") from e
    return fields


def http_channel_type(spec: dict, origin: str) -> ChannelType:
    fields = validate_spec(spec)

    def send(cfg: dict, title: str, content: str, url: str | None) -> str:
        # 必填项为空时不发请求：避免拿空令牌/空昵称打到真实服务（如 MeoW 会按错误次数封 IP）
        missing = [f.label for f in fields if f.required and not str(cfg.get(f.key) or "").strip()]
        if missing:
            raise ChannelError(f"未填写：{'、'.join(missing)}（未发送）")
        p = build_request(spec, fields, cfg, title, content, url)
        try:
            resp = _do_request(p)
            return mask_secrets(check_response(spec, resp.status_code, resp.text), cfg)
        except ChannelError as e:
            raise ChannelError(mask_secrets(str(e), cfg)) from None

    return ChannelType(spec["type"], spec["label"], spec.get("help", ""), fields, send, origin, spec)


# ---------------------------------------------------------------- 注册表
_code_types: dict[str, ChannelType] = {}
_presets: dict[str, ChannelType] = {}


def register_channel_type(ct: ChannelType) -> None:
    """插件用代码注册通道类型（无法用 HTTP 模板描述时才需要）。"""
    _code_types[ct.type] = ct


def unregister_channel_type(type_: str) -> None:
    _code_types.pop(type_, None)


def load_presets(path: Path = PRESETS_FILE, only: list[str] | None = None) -> dict[str, ChannelType]:
    """加载内置预设。only 为白名单（config.json 的 channel_presets），为空则全部加载。"""
    _presets.clear()
    for spec in json.loads(path.read_text(encoding="utf-8")):
        if only and spec["type"] not in only:
            continue
        _presets[spec["type"]] = http_channel_type(spec, "preset")
    return _presets


def all_preset_names(path: Path = PRESETS_FILE) -> list[tuple[str, str]]:
    return [(s["type"], s["label"]) for s in json.loads(path.read_text(encoding="utf-8"))]


def custom_types(db: "Database") -> dict[str, ChannelType]:
    out = {}
    for row in db.query("SELECT spec FROM channel_types ORDER BY type"):
        try:
            ct = http_channel_type(json.loads(row["spec"]), "custom")
            out[ct.type] = ct
        except (ValueError, KeyError):
            continue
    return out


def all_channel_types(db: "Database") -> dict[str, ChannelType]:
    """预设 + 插件 + 自定义。同名时自定义优先（可以用来覆盖预设）。"""
    return {**_presets, **_code_types, **custom_types(db)}


def _init() -> None:
    from .config import CONFIG
    load_presets(only=list(CONFIG.channel_presets or []))


_init()
