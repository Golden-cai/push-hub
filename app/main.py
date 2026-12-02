"""PushHub 网页后台、推送 API 与应用装配。"""
from __future__ import annotations

import json
import logging
import secrets
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, PrefixLoader, select_autoescape

from . import __version__, config, dashboard
from .channels import all_channel_types, all_preset_names, build_request, validate_spec
from .db import Database
from .hub import Hub
from .plugin_manager import MAX_ZIP_BYTES, PluginManager

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("pushhub")

CFG = config.CONFIG
_basic = HTTPBasic(realm="PushHub")


def require_login(cred: HTTPBasicCredentials = Depends(_basic)) -> str:
    ok_user = secrets.compare_digest(cred.username.encode(), CFG.username.encode())
    ok_pass = secrets.compare_digest(cred.password.encode(), CFG.password.encode())
    if not (ok_user and ok_pass):
        raise HTTPException(401, "用户名或密码错误", headers={"WWW-Authenticate": 'Basic realm="PushHub"'})
    return cred.username


# ---------------- 装配 ----------------
db = Database(CFG.db_file)
hub = Hub(db)
_prefix_loader = PrefixLoader({})
_env = Environment(
    loader=ChoiceLoader([FileSystemLoader(str(Path(__file__).parent / "templates")), _prefix_loader]),
    autoescape=select_autoescape(["html"]),
)
manager: PluginManager  # 下方赋值，模板上下文要用


def _template_globals(request: Request) -> dict:
    return {
        "version": __version__,
        "nav_plugins": [p for p in manager.enabled_plugins() if p.instance.nav],
        "path": request.url.path,
    }


templates = Jinja2Templates(env=_env, context_processors=[_template_globals])
manager = PluginManager(db, hub, templates, _prefix_loader)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if config.CONFIG_CREATED:
        log.warning("已生成 config.json —— 后台账号 %s / 密码 %s，推送 API Token: %s",
                    CFG.username, CFG.password, CFG.api_token)
    manager.start()
    yield
    manager.stop()


app = FastAPI(title="PushHub", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)


@app.middleware("http")
async def same_origin_post(request: Request, call_next):
    """后台表单使用 Basic 认证，拦截来自其他站点的跨站 POST。"""
    if request.method == "POST" and not request.url.path.startswith("/api/"):
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            return PlainTextResponse("跨站请求被拒绝", status_code=403)
    return await call_next(request)


def back(url: str, msg: str = "") -> RedirectResponse:
    if msg:
        url += ("&" if "?" in url else "?") + "msg=" + msg
    return RedirectResponse(url, status_code=303)


def all_sources() -> list[tuple[str, str]]:
    return [("manual", "手动发送"), ("api", "推送 API")] + [
        (p.id, p.name) for p in manager.plugins.values() if p.instance]


ui = Depends(require_login)


# ---------------- 首页 ----------------
@app.get("/", dependencies=[ui])
def index(request: Request, msg: str = "", range: str = "7d"):  # noqa: A002
    types = {t: ct.label for t, ct in all_channel_types(db).items()}
    data = dashboard.build(db, manager, types, range)
    cards = []
    for p in manager.enabled_plugins():
        try:
            cards.extend(p.instance.dashboard())
        except Exception as e:  # noqa: BLE001
            log.warning("插件 %s dashboard 出错: %s", p.id, e)
    logs = db.query("SELECT * FROM push_log ORDER BY id DESC LIMIT 8")
    return templates.TemplateResponse(request, "index.html", {
        **data, "cards": cards, "logs": logs, "msg": msg})


@app.post("/send", dependencies=[ui])
def manual_send(title: str = Form(...), content: str = Form("")):
    results = hub.notify(title.strip(), content, source="manual")
    ok = sum(r.ok for r in results)
    return back("/", f"已发送：{ok}/{len(results)} 个通道成功")


# ---------------- 推送通道 ----------------
def _channel_form_config(ct, form) -> dict:
    cfg = {}
    for f in ct.fields:
        v = (form.get(f"cfg_{f.key}") or "").strip()
        if f.required and not v:
            raise HTTPException(400, f"请填写 {f.label}")
        cfg[f.key] = v
    return cfg


@app.get("/channels", dependencies=[ui])
def channels_page(request: Request, msg: str = ""):
    rows = db.query("SELECT * FROM channels ORDER BY id")
    return templates.TemplateResponse(request, "channels.html", {
        "channels": rows, "types": all_channel_types(db), "sources": all_sources(), "msg": msg,
        "edit": None, "edit_cfg": {}})


@app.get("/channels/{cid}/edit", dependencies=[ui])
def channel_edit_page(request: Request, cid: int):
    row = db.one("SELECT * FROM channels WHERE id=?", (cid,))
    if not row:
        raise HTTPException(404)
    return templates.TemplateResponse(request, "channels.html", {
        "channels": db.query("SELECT * FROM channels ORDER BY id"), "types": all_channel_types(db),
        "sources": all_sources(), "msg": "", "edit": row, "edit_cfg": json.loads(row["config"])})


@app.post("/channels", dependencies=[ui])
async def channel_save(request: Request):
    form = await request.form()
    ct = all_channel_types(db).get(form.get("type", ""))
    if not ct:
        raise HTTPException(400, "未知通道类型")
    cfg = _channel_form_config(ct, form)
    name = (form.get("name") or ct.label).strip()
    sources = ",".join(form.getlist("sources"))
    cid = form.get("id")
    if cid:
        db.execute("UPDATE channels SET name=?, type=?, config=?, sources=? WHERE id=?",
                   (name, ct.type, json.dumps(cfg, ensure_ascii=False), sources, int(cid)))
        return back("/channels", "已保存")
    db.execute("INSERT INTO channels(name,type,config,sources,enabled,created_at) VALUES(?,?,?,?,1,?)",
               (name, ct.type, json.dumps(cfg, ensure_ascii=False), sources, config.fmt_dt(config.now())))
    return back("/channels", "已添加，建议点“测试”确认能收到")


@app.post("/channels/{cid}/toggle", dependencies=[ui])
def channel_toggle(cid: int):
    db.execute("UPDATE channels SET enabled=1-enabled WHERE id=?", (cid,))
    return back("/channels")


@app.post("/channels/{cid}/delete", dependencies=[ui])
def channel_delete(cid: int):
    db.execute("DELETE FROM channels WHERE id=?", (cid,))
    return back("/channels", "已删除")


@app.post("/channels/{cid}/test", dependencies=[ui])
def channel_test(cid: int):
    row = db.one("SELECT * FROM channels WHERE id=?", (cid,))
    if not row:
        raise HTTPException(404)
    title = "PushHub 测试消息"
    content = f"通道「{row['name']}」配置成功，发送时间 {config.fmt_dt(config.now())}"
    r = hub.send_to_channel(row, title, content, None)
    hub._log("manual", title, content, r)
    return back("/channels", ("测试成功：" if r.ok else "测试失败：") + r.detail[:200])


# ---------------- 通道类型（JSON 描述，可在后台自定义） ----------------
SPEC_EXAMPLE = {
    "type": "my_service",
    "label": "我的推送服务",
    "help": "在这里写获取令牌的说明",
    "fields": [{"key": "token", "label": "Token"}],
    "request": {
        "method": "POST",
        "url": "https://api.example.com/send?token={{ token }}",
        "headers": {},
        "body_type": "json",
        "body": {"title": "{{ title }}", "content": "{{ markdown }}"},
    },
    "success": {"path": "code", "equals": 0},
    "error_path": "msg",
}


def _types_page(request: Request, msg: str = "", spec_text: str = "", preview: dict | None = None,
                error: str = ""):
    types = all_channel_types(db)
    used = {r["type"]: r["n"] for r in db.query("SELECT type, COUNT(*) n FROM channels GROUP BY type")}
    hidden = [(t, label) for t, label in all_preset_names() if t not in types] if CFG.channel_presets else []
    return templates.TemplateResponse(request, "channel_types.html", {
        "types": types, "used": used, "msg": msg, "spec_text": spec_text, "preview": preview,
        "error": error, "hidden_presets": hidden})


@app.get("/channel-types", dependencies=[ui])
def channel_types_page(request: Request, msg: str = "", edit: str = "", copy: str = ""):
    types = all_channel_types(db)
    spec_text = json.dumps(SPEC_EXAMPLE, ensure_ascii=False, indent=2)
    src = types.get(edit or copy)
    if src and src.spec:
        spec = dict(src.spec)
        if copy and src.origin != "custom":
            spec["label"] = spec["label"] + "（自定义）"
        spec_text = json.dumps(spec, ensure_ascii=False, indent=2)
    return _types_page(request, msg, spec_text)


@app.post("/channel-types", dependencies=[ui])
def channel_type_save(request: Request, spec_text: str = Form(...), action: str = Form("save")):
    try:
        spec = json.loads(spec_text)
        fields = validate_spec(spec)
    except ValueError as e:  # json.JSONDecodeError 也是 ValueError
        return _types_page(request, spec_text=spec_text, error=f"不合法：{e}")
    if action == "preview":
        sample = {f.key: f"<{f.key}>" for f in fields}
        p = build_request(spec, fields, sample, "示例标题", "示例内容\n第二行", "https://example.com/detail")
        body = p.kwargs.get("json", p.kwargs.get("data", p.kwargs.get("content", b"")))
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        elif not isinstance(body, str):
            body = json.dumps(body, ensure_ascii=False, indent=2)
        return _types_page(request, spec_text=spec_text, preview={
            "method": p.method, "url": p.url, "headers": p.headers, "body": body})
    db.execute("INSERT INTO channel_types(type,spec,updated_at) VALUES(?,?,?) ON CONFLICT(type) DO UPDATE "
               "SET spec=excluded.spec, updated_at=excluded.updated_at",
               (spec["type"], json.dumps(spec, ensure_ascii=False), config.fmt_dt(config.now())))
    return back("/channel-types", f"已保存通道类型 {spec['label']}，现在可以去“推送通道”添加了")


@app.post("/channel-types/{ctype}/delete", dependencies=[ui])
def channel_type_delete(ctype: str):
    db.execute("DELETE FROM channel_types WHERE type=?", (ctype,))
    return back("/channel-types", "已删除自定义类型（若与内置预设同名，已恢复为预设）")


# ---------------- 插件 ----------------
@app.get("/plugins", dependencies=[ui])
def plugins_page(request: Request, msg: str = ""):
    items = [{"info": p, "enabled": manager.is_enabled(p.id)} for p in manager.plugins.values()]
    return templates.TemplateResponse(request, "plugins.html", {
        "items": items, "msg": msg, "allow_upload": CFG.allow_plugin_upload})


@app.post("/plugins/{pid}/toggle", dependencies=[ui])
def plugin_toggle(pid: str):
    if pid not in manager.plugins or not manager.plugins[pid].instance:
        raise HTTPException(404)
    manager.set_enabled(pid, not manager.is_enabled(pid))
    return back("/plugins")


def _require_upload_allowed() -> None:
    if not CFG.allow_plugin_upload:
        raise HTTPException(403, "已在 config.json 关闭网页安装插件（allow_plugin_upload）")


@app.post("/plugins/upload", dependencies=[ui])
async def plugin_upload(file: UploadFile = File(...)):
    _require_upload_allowed()
    data = await file.read(MAX_ZIP_BYTES + 1)
    if len(data) > MAX_ZIP_BYTES:
        return back("/plugins", "安装失败：zip 超过 10MB")
    with tempfile.TemporaryDirectory() as tmp:
        zpath = Path(tmp) / "plugin.zip"
        zpath.write_bytes(data)
        try:
            info = await run_in_threadpool(manager.install_and_load, app, zpath, CFG.plugins_path, require_login)
        except ValueError as e:
            return back("/plugins", f"安装失败：{e}")
    if info is None or info.error:
        return back("/plugins", f"已安装 {info.id if info else ''}，但加载出错，详见插件卡片")
    state = "已启用" if manager.is_enabled(info.id) else "未启用，可点“启用”"
    return back("/plugins", f"已安装插件 {info.name}（{state}）")


@app.post("/plugins/{pid}/uninstall", dependencies=[ui])
def plugin_uninstall(pid: str):
    _require_upload_allowed()
    try:
        name = manager.plugins[pid].name if pid in manager.plugins else pid
        manager.uninstall(app, pid)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    return back("/plugins", f"已卸载 {name}（它的数据和设置保留，重新安装后可继续使用）")


@app.post("/plugins/{pid}/run", dependencies=[ui])
def plugin_run(pid: str):
    info = manager.plugins.get(pid)
    if not info or not manager.is_enabled(pid):
        raise HTTPException(404)
    manager.run_tick(info)
    return back("/plugins", "执行完成" if not info.last_tick_error else "执行出错，详见插件卡片")


@app.get("/plugins/{pid}/settings", dependencies=[ui])
def plugin_settings_page(request: Request, pid: str, msg: str = ""):
    info = manager.plugins.get(pid)
    if not info or not info.instance:
        raise HTTPException(404)
    ctx = info.instance.ctx
    values = {f.key: ctx.get_setting(f.key) for f in info.instance.settings}
    return templates.TemplateResponse(request, "plugin_settings.html", {
        "info": info, "fields": info.instance.settings, "values": values, "msg": msg})


@app.post("/plugins/{pid}/settings", dependencies=[ui])
async def plugin_settings_save(request: Request, pid: str):
    info = manager.plugins.get(pid)
    if not info or not info.instance:
        raise HTTPException(404)
    form = await request.form()
    ctx = info.instance.ctx
    for f in info.instance.settings:
        if f.type == "bool":
            value = "1" if form.get(f.key) else "0"
        elif f.type == "multiselect":
            value = ",".join(form.getlist(f.key))
        else:
            value = (form.get(f.key) or "").strip()
        ctx.set_setting(f.key, value)
    return back(f"/plugins/{pid}/settings", "已保存")


# ---------------- 推送记录 ----------------
@app.get("/logs", dependencies=[ui])
def logs_page(request: Request, source: str = "", failed: int = 0, page: int = 1):
    where, args = [], []
    if source:
        where.append("source=?")
        args.append(source)
    if failed:
        where.append("ok=0")
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    size = 50
    rows = db.query(f"SELECT * FROM push_log {sql_where} ORDER BY id DESC LIMIT ? OFFSET ?",
                    [*args, size + 1, (max(page, 1) - 1) * size])
    return templates.TemplateResponse(request, "logs.html", {
        "logs": rows[:size], "has_next": len(rows) > size, "page": page, "source": source,
        "failed": failed, "sources": all_sources()})


# ---------------- 推送 API ----------------
def _check_token(request: Request, token: str | None) -> None:
    t = token or request.headers.get("x-token") or ""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        t = auth[7:]
    if not secrets.compare_digest(t.encode(), CFG.api_token.encode()):
        raise HTTPException(401, "token 无效")


@app.api_route("/api/push", methods=["GET", "POST"])
async def api_push(request: Request, token: str | None = None):
    """供其他脚本/系统调用的推送接口。

    GET  /api/push?token=xxx&title=标题&content=内容
    POST /api/push  (Header: Authorization: Bearer xxx)  JSON 或表单: {title, content, url}
    """
    _check_token(request, token)
    data: dict = dict(request.query_params)
    if request.method == "POST":
        if request.headers.get("content-type", "").startswith("application/json"):
            data.update(await request.json())
        else:
            data.update(dict(await request.form()))
    title = str(data.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "缺少 title")
    results = await run_in_threadpool(hub.notify, title, str(data.get("content") or ""),
                                      "api", data.get("url") or None)
    return JSONResponse({"ok": any(r.ok for r in results),
                         "results": [r.__dict__ for r in results]})


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": __version__}


# 插件最后加载，路由挂在 /p/<id>/ 下
manager.load_all(app, CFG.plugins_path, require_login)
