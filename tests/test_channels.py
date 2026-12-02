import base64
import hashlib
import hmac
import json
import urllib.parse

import pytest
from fastapi.testclient import TestClient

from app import channels, main

client = TestClient(main.app)
AUTH = ("admin", "pw")
P = channels._presets


def build(t, cfg, title="标题", content="内容", url="https://x.y/z"):
    ct = P[t]
    return channels.build_request(ct.spec, ct.fields, cfg, title, content, url)


def test_presets_load():
    assert {"pushplus", "serverchan", "wxpusher", "wxpusher_app", "meow", "bark", "ntfy", "gotify",
            "wecom_bot", "dingtalk_bot", "feishu_bot", "webhook"} <= set(P)


def test_pushplus_omits_empty_topic():
    p = build("pushplus", {"token": "T"})
    assert p.url == "https://www.pushplus.plus/send"
    assert p.kwargs["json"] == {"token": "T", "title": "标题", "content": "内容\n\n[查看详情](https://x.y/z)",
                                "template": "markdown"}
    assert build("pushplus", {"token": "T", "topic": "g"}).kwargs["json"]["topic"] == "g"


def test_serverchan_url_and_title_limit():
    assert build("serverchan", {"sendkey": "SCT123abc"}).url == "https://sctapi.ftqq.com/SCT123abc.send"
    assert build("serverchan", {"sendkey": "sctp42tABC"}).url == "https://42.push.ft07.com/send/sctp42tABC.send"
    long = "长" * 40
    data = build("serverchan", {"sendkey": "SCT1"}, title=long).kwargs["data"]
    assert len(data["title"]) == 32 and data["title"].endswith("…")
    assert data["desp"].startswith(f"**{long}**")


def test_meow_url_encoding():
    p = build("meow", {"nickname": "我的 手机"}, title="a/b", url=None)
    assert p.url == "https://api.chuckfang.com/%E6%88%91%E7%9A%84%20%E6%89%8B%E6%9C%BA/a%2Fb"
    assert p.kwargs["content"] == "内容".encode()


def test_dingtalk_sign_matches_official_algorithm():
    p = build("dingtalk_bot", {"access_token": "AT", "secret": "SECabc"})
    q = urllib.parse.parse_qs(urllib.parse.urlparse(p.url).query)
    ts = q["timestamp"][0]
    expect = base64.b64encode(hmac.new(b"SECabc", f"{ts}\nSECabc".encode(), hashlib.sha256).digest()).decode()
    assert q["sign"][0] == expect and q["access_token"] == ["AT"]
    assert "timestamp" not in build("dingtalk_bot", {"access_token": "AT"}).url


def test_feishu_sign_and_omit():
    body = build("feishu_bot", {"webhook": "https://f/x", "secret": "s"}).kwargs["json"]
    expect = base64.b64encode(hmac.new(f"{body['timestamp']}\ns".encode(), b"", hashlib.sha256).digest()).decode()
    assert body["sign"] == expect
    body = build("feishu_bot", {"webhook": "https://f/x"}).kwargs["json"]
    assert "sign" not in body and "timestamp" not in body


def test_ntfy_optional_auth_header():
    assert build("ntfy", {"topic": "t"}).headers == {}
    assert build("ntfy", {"topic": "t", "token": "tk"}).headers == {"Authorization": "Bearer tk"}


def test_check_response():
    spec = {"success": {"path": "code", "equals": [0, 200]}, "error_path": "msg"}
    assert channels.check_response(spec, 200, '{"code": 200}') == 'ok {"code": 200}'
    with pytest.raises(channels.ChannelError, match="token 错误"):
        channels.check_response(spec, 200, '{"code": 903, "msg": "token 错误"}')
    with pytest.raises(channels.ChannelError, match="HTTP 500"):
        channels.check_response({}, 500, "oops")
    with pytest.raises(channels.ChannelError, match="HTTP 400：错误的Key"):
        channels.check_response({"error_path": "message"}, 400, '{"message": "错误的Key"}')
    assert channels.check_response({}, 204, "") == "HTTP 204"
    assert channels.mask_secrets('{"spt": "SPT_abcdef123"}', {"spt": "SPT_abcdef123"}) == '{"spt": "SPT_***"}'


def test_validate_spec_errors():
    base = {"type": "x", "label": "X", "request": {"url": "https://a"}}
    channels.validate_spec(base)
    for bad, msg in [
        ({**base, "type": "a-b"}, "type"),
        ({**base, "request": {"url": "{{ oops"}}, "模板"),
        ({**base, "fields": [{"key": "title"}]}, "保留"),
        ({**base, "request": {"url": "https://a", "body_type": "xml"}}, "body_type"),
    ]:
        with pytest.raises(ValueError, match=msg):
            channels.validate_spec(bad)


def test_custom_type_end_to_end(monkeypatch, sent):
    captured = []

    class Resp:
        status_code = 200
        text = '{"ok": true}'

    monkeypatch.setattr(channels, "_do_request", lambda p: captured.append(p) or Resp())
    spec = {"type": "my_svc", "label": "我的服务", "fields": [{"key": "key", "label": "Key"}],
            "request": {"url": "https://api.example.com/{{ key }}", "body": {"t": "{{ title }}"}},
            "success": {"path": "ok", "equals": True}}
    # 非法 JSON：留在页面并提示
    r = client.post("/channel-types", data={"spec_text": "{bad"}, auth=AUTH)
    assert r.status_code == 200 and "不合法" in r.text
    # 预览不保存
    r = client.post("/channel-types", data={"spec_text": json.dumps(spec), "action": "preview"}, auth=AUTH)
    assert "https://api.example.com/&lt;key&gt;" in r.text
    assert main.db.one("SELECT 1 FROM channel_types") is None
    # 保存 → 可以添加该类型的通道并推送
    client.post("/channel-types", data={"spec_text": json.dumps(spec)}, auth=AUTH)
    client.post("/channels", data={"type": "my_svc", "name": "mine", "cfg_key": "K1"}, auth=AUTH)
    main.hub.notify("你好", "c")
    assert captured[0].url == "https://api.example.com/K1" and captured[0].kwargs["json"] == {"t": "你好"}
    assert main.db.one("SELECT ok FROM push_log WHERE channel='mine'")["ok"] == 1


def test_custom_type_overrides_preset():
    spec = json.loads(json.dumps(P["pushplus"].spec))
    spec["request"]["url"] = "https://new.pushplus.example/send"
    client.post("/channel-types", data={"spec_text": json.dumps(spec)}, auth=AUTH)
    ct = channels.all_channel_types(main.db)["pushplus"]
    assert ct.origin == "custom"
    client.post("/channel-types/pushplus/delete", auth=AUTH)
    assert channels.all_channel_types(main.db)["pushplus"].origin == "preset"


def test_wxpusher_app_per_uid_result():
    p = build("wxpusher_app", {"app_token": "AT_x", "uid": "UID_y"}, url=None)
    assert p.kwargs["json"]["uids"] == ["UID_y"] and "url" not in p.kwargs["json"]
    spec = P["wxpusher_app"].spec
    ok = '{"code":1000,"data":[{"uid":"UID_y","code":1000,"status":"创建发送任务成功"}]}'
    assert channels.check_response(spec, 200, ok).startswith("ok")
    with pytest.raises(channels.ChannelError, match="用户未关注"):
        channels.check_response(spec, 200, '{"code":1000,"data":[{"code":1001,"status":"用户未关注"}]}')
    with pytest.raises(channels.ChannelError, match="appToken不正确"):
        channels.check_response(spec, 200, '{"code":1001,"msg":"appToken不正确","data":null}')


def test_missing_required_field_does_not_send(monkeypatch):
    called = []
    monkeypatch.setattr(channels, "_do_request", lambda p: called.append(p))
    with pytest.raises(channels.ChannelError, match="未填写：MeoW 昵称"):
        P["meow"].send({"nickname": "  "}, "t", "c", None)
    with pytest.raises(channels.ChannelError, match="未填写"):
        P["wxpusher_app"].send({}, "t", "c", None)
    assert called == []


def test_preset_whitelist():
    try:
        only = channels.load_presets(only=["wxpusher_app", "wxpusher"])
        assert set(only) == {"wxpusher_app", "wxpusher"}
        assert "pushplus" in dict(channels.all_preset_names())
    finally:
        channels.load_presets()
