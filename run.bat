@echo off
rem 首次运行自动创建虚拟环境并安装依赖，然后启动 PushHub
cd /d "%~dp0"
if not exist .venv (
  python -m venv .venv
  .venv\Scripts\pip install -r requirements.txt
)
.venv\Scripts\python manage.py run
