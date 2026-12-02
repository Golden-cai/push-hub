"""插件发现、加载、启停与调度。"""
from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import shutil
import sys
import tempfile
import threading
import time
import traceback
import types
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from fastapi import Depends, FastAPI, HTTPException
from jinja2 import FileSystemLoader

from . import config
from .db import Database
from .hub import Hub
from .channels import unregister_channel_type
from .plugin_api import BasePlugin, PluginContext

log = logging.getLogger("pushhub.plugins")
PKG = "pushhub_plugins"
REQUIRED_KEYS = ("id", "name", "entry")
MAX_ZIP_BYTES = 10 * 1024 * 1024        # 上传的 zip 最大 10MB
MAX_UNZIPPED_BYTES = 50 * 1024 * 1024   # 解压后最大 50MB（防 zip 炸弹）


@dataclass
class PluginInfo:
    id: str
    path: Path
    manifest: dict
    instance: BasePlugin | None = None
    error: str = ""
    last_tick: float = 0.0
    last_tick_error: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.manifest.get("name", self.id)


def read_manifest(plugin_dir: Path) -> dict:
    mf = plugin_dir / "plugin.json"
    if not mf.is_file():
        raise ValueError(f"{plugin_dir} 缺少 plugin.json")
    data = json.loads(mf.read_text(encoding="utf-8"))
    missing = [k for k in REQUIRED_KEYS if not data.get(k)]
    if missing:
        raise ValueError(f"plugin.json 缺少字段: {', '.join(missing)}")
    if not str(data["id"]).replace("_", "").isalnum():
        raise ValueError("插件 id 只能包含字母、数字和下划线")
    return data


def install_plugin(src: Path, plugins_dir: Path) -> dict:
    """从插件目录或 zip 安装到 plugins_dir/<id>，返回 plugin.json 内容。命令行和网页共用。"""
    with tempfile.TemporaryDirectory() as tmp:
        if src.is_file():
            if src.stat().st_size > MAX_ZIP_BYTES:
                raise ValueError("zip 超过 10MB")
            if not zipfile.is_zipfile(src):
                raise ValueError("不是有效的 zip 文件")
            with zipfile.ZipFile(src) as z:
                total = 0
                for info in z.infolist():
                    name = PurePosixPath(info.filename.replace("\\", "/"))
                    if name.is_absolute() or ".." in name.parts or (name.parts and ":" in name.parts[0]):
                        raise ValueError(f"zip 中包含非法路径：{info.filename}")
                    total += info.file_size
                if total > MAX_UNZIPPED_BYTES:
                    raise ValueError("解压后超过 50MB")
                z.extractall(tmp)
            found = [p.parent for p in Path(tmp).rglob("plugin.json") if "__MACOSX" not in p.parts]
            if len(found) != 1:
                raise ValueError(f"zip 中应恰好包含一个 plugin.json（找到 {len(found)} 个）")
            src = found[0]
        elif not src.is_dir():
            raise ValueError(f"找不到 {src}")
        manifest = read_manifest(src)
        dest = plugins_dir / manifest["id"]
        if dest.exists():
            raise ValueError(f"插件 {manifest['id']} 已安装；要升级请先卸载再上传新版本")
        plugins_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return manifest


def _import_plugin(plugin_id: str, plugin_dir: Path, entry: str) -> type[BasePlugin]:
    if PKG not in sys.modules:
        pkg = types.ModuleType(PKG)
        pkg.__path__ = []  # 命名空间包
        sys.modules[PKG] = pkg
    pkg_name = f"{PKG}.{plugin_id}"
    init = plugin_dir / "__init__.py"
    if init.exists():
        spec = importlib.util.spec_from_file_location(
            pkg_name, init, submodule_search_locations=[str(plugin_dir)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = module
        spec.loader.exec_module(module)
    else:  # 没有 __init__.py 也可以：当作命名空间包
        module = types.ModuleType(pkg_name)
        module.__path__ = [str(plugin_dir)]
        sys.modules[pkg_name] = module
    importlib.invalidate_caches()
    mod_name, _, cls_name = entry.partition(":")
    sub = importlib.import_module(f"{pkg_name}.{mod_name}")
    cls = getattr(sub, cls_name)
    if not (isinstance(cls, type) and issubclass(cls, BasePlugin)):
        raise TypeError(f"{entry} 不是 BasePlugin 的子类")
    return cls


class PluginManager:
    def __init__(self, db: Database, hub: Hub, templates, template_prefix_loader):
        self.db = db
        self.template_prefix_loader = template_prefix_loader
        self.hub = hub
        self.templates = templates
        self.plugins: dict[str, PluginInfo] = {}
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None

    # ---- 启停状态 ----
    def is_enabled(self, plugin_id: str) -> bool:
        info = self.plugins.get(plugin_id)
        if not info or not info.instance:
            return False
        default = "1" if info.manifest.get("default_enabled", True) else "0"
        return self.db.get_setting(f"plugin.{plugin_id}.__enabled", default) == "1"

    def set_enabled(self, plugin_id: str, enabled: bool) -> None:
        self.db.set_setting(f"plugin.{plugin_id}.__enabled", "1" if enabled else "0")

    def enabled_plugins(self) -> list[PluginInfo]:
        return [p for p in list(self.plugins.values()) if self.is_enabled(p.id)]

    # ---- 加载 ----
    def discover(self, plugins_dir: Path) -> list[Path]:
        if not plugins_dir.is_dir():
            return []
        return sorted(p for p in plugins_dir.iterdir() if (p / "plugin.json").is_file())

    def load_all(self, app: FastAPI, plugins_dir: Path, auth_dep) -> None:
        for d in self.discover(plugins_dir):
            self.load(app, d, auth_dep)

    def load(self, app: FastAPI, plugin_dir: Path, auth_dep) -> PluginInfo | None:
        try:
            manifest = read_manifest(plugin_dir)
        except Exception as e:  # noqa: BLE001
            log.error("跳过插件目录 %s: %s", plugin_dir, e)
            return None
        pid = manifest["id"]
        info = PluginInfo(pid, plugin_dir, manifest)
        self.plugins[pid] = info
        try:
            cls = _import_plugin(pid, plugin_dir, manifest["entry"])
            for attr in ("id", "name", "version", "description"):
                if manifest.get(attr):
                    setattr(cls, attr, manifest[attr])
            tpl_dir = plugin_dir / "templates"
            if tpl_dir.is_dir():
                self.template_prefix_loader.mapping[pid] = FileSystemLoader(str(tpl_dir))
            ctx = PluginContext(pid, self.db, self.hub, self.templates, list(cls.settings))
            inst = cls(ctx)
            inst.on_load()
            router = inst.router()
            if router is not None:
                before = {id(r) for r in app.router.routes}
                app.include_router(router, prefix=f"/p/{pid}",
                                   dependencies=[Depends(auth_dep), Depends(self._require_enabled(pid))])
                # 记下新增的路由对象，卸载时按对象移除（不依赖 FastAPI 内部如何存放子路由）
                info.extra["routes"] = [r for r in app.router.routes if id(r) not in before]
            info.instance = inst
            log.info("已加载插件 %s v%s", pid, cls.version)
        except Exception:  # noqa: BLE001
            info.error = traceback.format_exc()
            log.error("插件 %s 加载失败:\n%s", pid, info.error)
        return info

    def unload(self, app: FastAPI, pid: str) -> PluginInfo | None:
        """运行中卸载插件：撤掉路由、模板、它注册的通道类型和已导入的模块（不删文件、不删数据）。"""
        with self._lock:
            info = self.plugins.pop(pid, None)
            added = {id(r) for r in (info.extra.get("routes", []) if info else [])}
            app.router.routes[:] = [r for r in app.router.routes if id(r) not in added]
            self.template_prefix_loader.mapping.pop(pid, None)
            if getattr(self.templates.env, "cache", None) is not None:
                self.templates.env.cache.clear()
            if info and info.instance:
                for t in info.instance.ctx.registered_channel_types:
                    unregister_channel_type(t)
            mod = f"{PKG}.{pid}"
            for name in [n for n in sys.modules if n == mod or n.startswith(mod + ".")]:
                del sys.modules[name]
            app.openapi_schema = None
        return info

    def uninstall(self, app: FastAPI, pid: str) -> None:
        info = self.plugins.get(pid)
        if not info:
            raise ValueError(f"没有插件 {pid}")
        path = info.path
        self.unload(app, pid)
        shutil.rmtree(path)
        log.info("已卸载插件 %s（数据表和设置保留）", pid)

    def install_and_load(self, app: FastAPI, src: Path, plugins_dir: Path, auth_dep) -> PluginInfo:
        with self._lock:
            manifest = install_plugin(src, plugins_dir)
            info = self.load(app, plugins_dir / manifest["id"], auth_dep)
        return info

    def _require_enabled(self, pid: str):
        def dep():
            if not self.is_enabled(pid):
                raise HTTPException(404, f"插件 {pid} 未启用")
        return dep

    # ---- 调度 ----
    def run_tick(self, info: PluginInfo) -> None:
        info.last_tick = time.monotonic()
        try:
            info.instance.tick(config.now())
            info.last_tick_error = ""
        except Exception:  # noqa: BLE001
            info.last_tick_error = traceback.format_exc()
            log.error("插件 %s tick 出错:\n%s", info.id, info.last_tick_error)

    def _loop(self) -> None:
        while not self._stop.is_set():
            for info in self.enabled_plugins():
                if info.id not in self.plugins:  # 刚被卸载
                    continue
                if time.monotonic() - info.last_tick >= info.instance.tick_interval or not info.last_tick:
                    self.run_tick(info)
            self._stop.wait(10)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="pushhub-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
