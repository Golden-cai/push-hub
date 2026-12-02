# PushHub · 个人消息推送中控

一个自托管的消息推送中控：**核心**负责推送通道、消息路由、推送记录和对外推送 API，
**具体业务以插件形式安装**。目前自带两个插件：

| 插件 | 功能 |
|---|---|
| `marathon` 马拉松赛事 | 每天定时抓取中国田协赛事日历，新赛事上架推送汇总；关注的赛事改期/消失时提醒；可填写报名开始/截止、抽签时间，按提前量提醒；比赛日倒计时 |
| `reminders` 待办与备忘 | 待办/备忘定时提醒，支持每天/工作日/每周/每月/每年重复，每日早报汇总当天待办和逾期未完成 |

```
┌─────────────── 插件 ───────────────┐
│ marathon   reminders   (你的插件…) │ ── ctx.notify() / ctx.deliver_once()
└──────────────────┬─────────────────┘
外部脚本 ── /api/push ──┤
                   ▼
            ┌── 核心 Hub ──┐  按“接收来源”路由，记录日志，失败重试
            └──────┬───────┘
                   ▼
   通道类型（JSON 配置，非代码）：PushPlus / Server酱 / WxPusher / MeoW(鸿蒙)
   / Bark / ntfy / Gotify / 企业微信 / 钉钉 / 飞书 / Webhook / 你自定义的…
```

## 快速开始

需要 Python 3.10+。

```bash
# Linux / macOS
./run.sh
# Windows：双击 run.bat
```

首次启动会自动创建虚拟环境、安装依赖，并生成 `config.json`（随机后台密码和 API Token，
启动日志里会打印出来，也可以直接打开 `config.json` 查看/修改）。

浏览器打开 `http://<那台电脑的IP>:8080`，用 `admin` 和生成的密码登录。

### 第一次使用

1. **推送通道 → 添加通道**，选服务、填令牌，添加后点“测试”确认手机收到：
   - **微信**：PushPlus（pushplus.plus 扫码获取 token）或 Server酱（sct.ftqq.com 获取 SendKey），
     通过公众号推送，免费版有每日条数限制。
   - **WxPusher**：「标准推送」（建应用拿 appToken + 扫码关注拿 UID）推到**微信公众号**；
     「极简推送（SPT）」推到 **WxPusher App**（有纯鸿蒙版，系统通知），推不到公众号。两个都加，就能微信和手机通知同时收。
   - **鸿蒙手机原生通知**：在华为应用市场安装 **MeoW**，App 里设置昵称，把昵称填进通道。
     ⚠️ MeoW 规定同一 IP 一天内 3 次发给不存在的昵称会被封禁，填之前核对好。
     另外微信消息本身也会在鸿蒙手机上弹通知。
   - 通道可以设置“接收来源”，比如马拉松消息只发微信，待办同时发微信和 MeoW。
2. **插件 → 马拉松赛事 → 设置**：填关注地区（如 `广东,上海`）、项目、等级、抓取时间。
3. 打开 **马拉松赛事** 页，点“立即同步”。第一次同步会推送一条当前符合条件的赛事汇总，
   之后只推送新上架的。看中的赛事点“关注”，再点进去填报名时间，到点就会提醒。

> 田协日历接口不提供报名起止时间，所以报名时间需要你从赛事官方公众号/官网看到后手动填写。
> 新赛事上架（通常在报名开放前）会自动推送，保证你不会错过官宣。

## 部署到另一台电脑

把整个 `push-hub` 目录拷过去（不需要拷 `.venv`、`data/`），运行 `run.sh` / `run.bat` 即可。
数据都在 `data/pushhub.db`，备份这个文件就行。

**开机自启：**

- **Linux（systemd）**：`/etc/systemd/system/pushhub.service`
  ```ini
  [Unit]
  Description=PushHub
  After=network-online.target

  [Service]
  WorkingDirectory=/opt/push-hub
  ExecStart=/opt/push-hub/run.sh
  Restart=always
  User=你的用户名

  [Install]
  WantedBy=multi-user.target
  ```
  然后执行 `sudo systemctl enable --now pushhub`。
- **Windows**：在“任务计划程序”里新建任务，触发器选“计算机启动时”，操作选 `run.bat`，
  勾选“不管用户是否登录都要运行”。或者用 NSSM 注册成服务。

> 那台电脑需要一直开机并联网，否则关机期间的提醒会在下次开机时补发。
> 如果要从外网访问后台，建议放在路由器/内网穿透后面并改一个强密码。

## 通道类型：配置，不写代码

三方推送服务本质都是“带上令牌调一个 HTTP 接口”，所以通道类型全部是 JSON 配置：
内置预设在 `app/channel_presets.json`，在后台 **通道类型** 页面可以：

- **新建**自定义类型：填 JSON，点“预览请求”看渲染出的请求，保存后马上能在“推送通道”里用，无需重启；
- **复制**内置预设再修改；自定义类型与预设同名时会**覆盖**预设——服务商改了接口，自己改配置即可。

示例（一个用 GET 推送、返回 `{"code":0}` 表示成功的服务）：

```json
{
  "type": "my_service",
  "label": "我的推送服务",
  "fields": [{"key": "token", "label": "Token"}],
  "request": {
    "method": "GET",
    "url": "https://api.example.com/push?token={{ token }}&title={{ title | urlencode }}&body={{ content | urlencode }}",
    "body_type": "none"
  },
  "success": {"path": "code", "equals": 0},
  "error_path": "msg"
}
```

模板是 Jinja2（沙箱模式），可用变量：自定义字段、`title`、`content`、`url`、`markdown`（内容+详情链接）、
`text`（纯文本）、`now_ts` / `now_ms`；加签可用 `hmac_sha256_b64(key, msg)`（钉钉、飞书预设就是这么写的）。
完整字段说明见后台“通道类型”页底部。

内置预设的请求格式已对照各服务接口核对过（用无效令牌请求，服务端都返回了“令牌错误”而非格式错误），
但没有真实令牌做端到端验证，添加通道后请先点“测试”。

## 推送 API

其他脚本可以通过 PushHub 统一推送，消息来源记为 `api`：

```bash
curl -X POST http://IP:8080/api/push \
  -H "Authorization: Bearer <api_token>" \
  -H "Content-Type: application/json" \
  -d '{"title":"备份完成","content":"NAS 每日备份成功","url":"可选链接"}'

# 或者 GET
curl "http://IP:8080/api/push?token=<api_token>&title=hello&content=world"
```

命令行也可以：`python manage.py send "标题" "内容"`

## 插件

### 安装 / 卸载

```bash
python manage.py plugin list
python manage.py plugin install ./my_plugin        # 目录或 zip
python manage.py plugin remove my_plugin
```

安装后重启服务，在“插件”页启用。插件的启停不需要重启。

### 写一个插件

```
plugins/weather/
├── plugin.json
├── __init__.py        # 空文件
├── plugin.py
└── templates/         # 可选
```

`plugin.json`：

```json
{"id": "weather", "name": "天气提醒", "version": "0.1.0",
 "description": "每天早上推送天气", "entry": "plugin:WeatherPlugin"}
```

`plugin.py`：

```python
from datetime import datetime
from app.plugin_api import BasePlugin, SettingField

class WeatherPlugin(BasePlugin):
    settings = [SettingField("city", "城市", "深圳")]   # 自动生成设置页
    tick_interval = 60                                 # 每 60 秒调用一次 tick

    def tick(self, now: datetime):
        if now.strftime("%H:%M") >= "07:00":
            city = self.ctx.get_setting("city")
            # deliver_once 按 key 去重：每天只推一次，失败自动重试
            self.ctx.deliver_once(f"daily:{now:%Y-%m-%d}", f"{city}今日天气", "……")
```

插件可用的能力（`self.ctx`）：

| 方法 | 说明 |
|---|---|
| `notify(title, content, url=None)` | 立即推送（来源 = 插件 id） |
| `deliver_once(key, title, content, url=None)` | 按 key 去重的可靠推送，失败 5 分钟后重试，最多 5 次 |
| `get_setting / get_list / get_bool / set_setting` | 读写插件设置 |
| `db` | 数据库（`query/one/execute/executescript`），表名请以插件 id 开头 |
| `render(request, "x.html", **ctx)` | 渲染 `templates/x.html`（可 `{% extends "base.html" %}`） |
| `register_channel(ChannelType(...))` | 用代码注册通道类型。HTTP 类服务直接在后台配置 JSON 即可，只有 SMTP 邮件这类非 HTTP 的才需要 |

可覆盖的方法：`on_load()` 建表、`tick(now)` 定时任务、`router()` 返回页面路由（挂在 `/p/<id>/`，
已有登录保护）、`dashboard()` 首页卡片、`nav` 导航菜单。完整示例见 `plugins/marathon`、`plugins/reminders`。

## 开发

```bash
.venv/bin/pip install pytest
.venv/bin/python -m pytest -q
```

## 数据来源说明

马拉松赛事来自 runchina.org.cn（中国田协）赛事日历页面使用的公开接口
`api-changzheng.chinaath.com/.../searchCompetitionMls`。这是非官方文档接口，可能变更。
如果同步失败，插件卡片和首页会显示错误，失败后每 30 分钟重试一次。
