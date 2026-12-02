#!/usr/bin/env python3
"""PushHub 管理命令。

  python manage.py run                      启动服务（读取 config.json 中的 host/port）
  python manage.py send 标题 [内容]          通过已配置的通道推送一条消息
  python manage.py plugin list              列出插件
  python manage.py plugin install <目录|zip> 安装插件（复制到 plugins/，需重启服务）
  python manage.py plugin remove <id>       卸载插件（删除目录，数据表保留）
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path


def cmd_run() -> None:
    import uvicorn

    from app.config import CONFIG
    uvicorn.run("app.main:app", host=CONFIG.host, port=CONFIG.port)


def cmd_send(title: str, content: str = "") -> None:
    from app.config import CONFIG
    from app.db import Database
    from app.hub import Hub
    import app.main  # noqa: F401  加载插件，以便插件注册的通道类型可用

    for r in Hub(Database(CONFIG.db_file)).notify(title, content, source="manual"):
        print(("成功" if r.ok else "失败"), r.channel, r.detail)


def cmd_plugin(args: list[str]) -> None:
    from app.config import CONFIG
    from app.plugin_manager import read_manifest

    pdir = CONFIG.plugins_path
    if not args or args[0] == "list":
        for d in sorted(pdir.iterdir()) if pdir.is_dir() else []:
            try:
                m = read_manifest(d)
                print(f"{m['id']:<16} v{m.get('version', '?'):<8} {m['name']}  ({d.name}/)")
            except ValueError:
                continue
        return
    if args[0] == "install" and len(args) == 2:
        from app.plugin_manager import install_plugin
        try:
            manifest = install_plugin(Path(args[1]).resolve(), pdir)
        except ValueError as e:
            sys.exit(f"安装失败：{e}")
        print(f"已安装 {manifest['name']}，重启服务后生效（或直接在网页“插件”页上传 zip，无需重启）。")
        return
    if args[0] == "remove" and len(args) == 2:
        dest = pdir / args[1]
        if not (dest / "plugin.json").is_file():
            sys.exit(f"没有找到插件 {args[1]}")
        shutil.rmtree(dest)
        print(f"已删除 {dest}，重启服务生效。")
        return
    sys.exit(__doc__)


def main() -> None:
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
    elif argv[0] == "run":
        cmd_run()
    elif argv[0] == "send" and len(argv) >= 2:
        cmd_send(argv[1], " ".join(argv[2:]))
    elif argv[0] == "plugin":
        cmd_plugin(argv[1:])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
