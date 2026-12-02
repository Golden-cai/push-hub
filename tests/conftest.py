import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_tmp = Path(tempfile.mkdtemp(prefix="pushhub-test-"))
shutil.copytree(ROOT / "plugins", _tmp / "plugins", ignore=shutil.ignore_patterns("__pycache__"))
(_tmp / "config.json").write_text(json.dumps({
    "username": "admin", "password": "pw", "api_token": "tok",
    "db_path": str(_tmp / "test.db"), "plugins_dir": str(_tmp / "plugins"),
}), encoding="utf-8")
os.environ["PUSHHUB_CONFIG"] = str(_tmp / "config.json")

from app import main  # noqa: E402
from app.channels import ChannelType, register_channel_type  # noqa: E402

SENT: list[dict] = []
FAIL = {"on": False}


def _fake_send(cfg, title, content, url):
    if FAIL["on"]:
        raise RuntimeError("boom")
    SENT.append({"cfg": cfg, "title": title, "content": content, "url": url})
    return "ok"


register_channel_type(ChannelType("fake", "Fake", "", [], _fake_send))


@pytest.fixture(autouse=True)
def clean_db():
    db = main.db
    for t in ("channels", "channel_types", "push_log", "delivery_keys", "settings", "marathon_races", "reminders_items"):
        db.execute(f"DELETE FROM {t}")
    db.execute("INSERT INTO channels(name,type,config,sources,enabled,created_at) "
               "VALUES('fake','fake','{}','',1,'2026-01-01 00:00')")
    SENT.clear()
    FAIL["on"] = False
    yield


@pytest.fixture
def sent():
    return SENT


@pytest.fixture
def fail():
    return FAIL


@pytest.fixture
def marathon():
    return main.manager.plugins["marathon"].instance


@pytest.fixture
def reminders():
    return main.manager.plugins["reminders"].instance
