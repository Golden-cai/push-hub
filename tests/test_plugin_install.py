import io
import json
import zipfile

from fastapi.testclient import TestClient

from app import channels, main

client = TestClient(main.app)
AUTH = ("admin", "pw")

PLUGIN_PY = '''
from fastapi import APIRouter
from app.channels import ChannelType
from app.plugin_api import BasePlugin

class Demo(BasePlugin):
    nav = [("演示", "/")]
    def on_load(self):
        self.ctx.register_channel(ChannelType("demo_ch", "演示通道", "", [], lambda c, t, b, u: "ok"))
    def router(self):
        r = APIRouter()
        @r.get("/")
        def hello():
            return {"version": "VERSION"}
        return r
'''


def make_zip(version="1", files=None, top="demo"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        files = files if files is not None else {
            f"{top}/plugin.json": json.dumps({"id": "demo", "name": "演示插件", "version": version,
                                             "entry": "plugin:Demo"}),
            f"{top}/__init__.py": "",
            f"{top}/plugin.py": PLUGIN_PY.replace("VERSION", version),
        }
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()


def upload(data):
    return client.post("/plugins/upload", auth=AUTH, files={"file": ("p.zip", data, "application/zip")})


def test_upload_uninstall_reinstall():
    r = upload(make_zip("1"))
    assert "已安装插件 演示插件" in r.text
    assert client.get("/p/demo/", auth=AUTH).json() == {"version": "1"}
    assert "demo_ch" in channels.all_channel_types(main.db)
    assert "/p/demo/" in client.get("/", auth=AUTH).text          # 导航出现

    assert "已安装" in upload(make_zip("2")).text and "先卸载" in upload(make_zip("2")).text

    client.post("/plugins/demo/uninstall", auth=AUTH)
    assert client.get("/p/demo/", auth=AUTH).status_code == 404
    assert "demo_ch" not in channels.all_channel_types(main.db)
    assert not (main.CFG.plugins_path / "demo").exists()

    upload(make_zip("2"))                                         # 重新安装加载的是新代码
    assert client.get("/p/demo/", auth=AUTH).json() == {"version": "2"}
    client.post("/plugins/demo/uninstall", auth=AUTH)


def test_upload_rejects_bad_zips():
    assert "不是有效的 zip" in upload(b"not a zip").text
    assert "非法路径" in upload(make_zip(files={"../evil/plugin.json": "{}"})).text
    two = {"a/plugin.json": "{}", "b/plugin.json": "{}"}
    assert "恰好包含一个" in upload(make_zip(files=two)).text
    assert "缺少字段" in upload(make_zip(files={"x/plugin.json": json.dumps({"id": "x"})})).text
    assert not (main.CFG.plugins_path / "x").exists()


def test_broken_plugin_reports_error():
    files = {"bad/plugin.json": json.dumps({"id": "bad", "name": "坏插件", "entry": "plugin:Nope"}),
             "bad/plugin.py": "raise RuntimeError('boom')"}
    assert "加载出错" in upload(make_zip(files=files)).text
    assert "RuntimeError" in client.get("/plugins", auth=AUTH).text
    client.post("/plugins/bad/uninstall", auth=AUTH)
    assert not (main.CFG.plugins_path / "bad").exists()


def test_upload_disabled(monkeypatch):
    monkeypatch.setattr(main.CFG, "allow_plugin_upload", False)
    assert upload(make_zip()).status_code == 403
    assert client.post("/plugins/marathon/uninstall", auth=AUTH).status_code == 403
    assert "网页安装已关闭" in client.get("/plugins", auth=AUTH).text
