#!/usr/bin/env bash
# 首次运行自动创建虚拟环境并安装依赖，然后启动 PushHub
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.txt
fi
exec .venv/bin/python manage.py run
