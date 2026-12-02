from app import main


def test_notify_routes_by_source(sent):
    main.db.execute("INSERT INTO channels(name,type,config,sources,enabled,created_at) "
                    "VALUES('only-marathon','fake','{\"x\":1}','marathon',1,'')")
    main.hub.notify("t1", "c", source="reminders")
    assert len(sent) == 1
    main.hub.notify("t2", "c", source="marathon")
    assert len(sent) == 3
    assert main.db.one("SELECT COUNT(*) n FROM push_log")["n"] == 3


def test_notify_without_channels_is_logged(sent):
    main.db.execute("DELETE FROM channels")
    res = main.hub.notify("t", "c")
    assert not res[0].ok and sent == []
    assert main.db.one("SELECT ok FROM push_log")["ok"] == 0


def test_deliver_once_dedupes_and_retries(sent, fail):
    fail["on"] = True
    assert main.hub.deliver_once("k", "t") == "retry_later"
    assert main.hub.deliver_once("k", "t") == "retry_later"   # 5 分钟内不重试
    assert main.db.one("SELECT attempts FROM delivery_keys")["attempts"] == 1
    main.db.execute("UPDATE delivery_keys SET last_try='2000-01-01 00:00'")
    fail["on"] = False
    assert main.hub.deliver_once("k", "t") == "sent"
    assert main.hub.deliver_once("k", "t") == "already"
    assert len(sent) == 1


def test_deliver_once_gives_up(fail):
    fail["on"] = True
    for _ in range(5):
        main.db.execute("UPDATE delivery_keys SET last_try='2000-01-01 00:00'")
        status = main.hub.deliver_once("k2", "t")
    assert status == "gave_up"
    assert main.hub.deliver_once("k2", "t") == "already"
