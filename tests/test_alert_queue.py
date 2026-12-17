from threading import Event

import pytest

from lib.alert_queue import DAY, LEASE, AlertQueue

TG = ("telegram", "123", 1)
MX = ("matrix", "!room:example.org", 1)


@pytest.fixture
def box(tmp_path):
    now = [1000]
    sent = []

    def send(channel, address, body, txn):
        sent.append((channel, address, body, txn))
        return True

    q = AlertQueue(tmp_path / "queue.db", send, lambda row: True, lambda: now[0])
    return q, now, sent


def test_restart_only_retries_failed_address(box):
    q, now, sent = box
    event = q.enqueue({"message": "test"}, [TG, TG, MX, ("telegram", "456", 2)])
    q.enqueue({"message": "test"}, [TG], event)
    original = q.send
    q.send = lambda channel, address, *args: address != "123"
    assert q.process("telegram")
    assert q.process("telegram")
    assert q.process("matrix")
    assert q.stats()["telegram"] == {"sent": 1, "retry": 1}
    q = AlertQueue(q.path, original, q.allowed, q.clock)
    assert not q.process("telegram")
    now[0] += 5
    assert q.process("telegram")
    assert not q.process("matrix")
    assert [s[1] for s in sent] == ["123"]
    assert q.acknowledged([event]) == {event}


def test_lease_fencing_and_cleanup(box):
    q, now, sent = box
    q.enqueue({"message": "test"}, [MX])
    stale = q.claim("matrix")
    assert not q.claim("matrix")
    now[0] += LEASE + 1
    fresh = q.claim("matrix")
    q.finish(stale, "sent")
    assert q.stats()["matrix"] == {"sending": 1}
    q.finish(fresh, "sent")
    now[0] += 7 * DAY + 1
    q.cleanup()
    assert q.stats()["matrix"] == {}
    with q.db() as db:
        assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_no_network_wait_or_write_lock_between_channels(box):
    q, now, sent = box
    entered, release, done = Event(), Event(), Event()

    def send(channel, *args):
        if channel == "telegram":
            entered.set()
            return release.wait(5)
        done.set()
        return True

    q.send = send
    q.start()
    try:
        q.enqueue({"message": "slow"}, [TG])
        assert entered.wait(3)
        q.enqueue({"message": "fast"}, [MX])
        assert done.wait(3)
    finally:
        q.stop.set()
        release.set()
        for event in q.wake.values():
            event.set()
        for worker in q.workers:
            worker.join(4)
    assert q.stats()["matrix"] == {"sent": 1}


def test_summary_after_repeated_outages_excludes_closed_and_revoked(box):
    q, now, sent = box
    q.enqueue(dict(message="obsolete", server="A", down=True), [TG])
    q.finish(q.claim("telegram"), "retry")
    q.enqueue(dict(message="up", server="A", down=False), [TG])
    q.enqueue(dict(message="active", server="B", down=True), [TG])
    q.enqueue(dict(message="private"), [TG])
    q.allowed = lambda row: row["body"]["message"] != "private"
    now[0] += 90
    q.send = lambda *args: False
    assert q.process("telegram")
    now[0] += 60
    q.send = lambda *args: sent.append(args) or True
    assert q.process("telegram")
    text = sent[0][2]["message"]
    assert "active" in text and "obsolete" not in text and "private" not in text
    assert "восстановлено: 1" in text and "/history" in text
    assert q.stats()["telegram"] == {"summarized": 3, "cancelled": 1}


def test_stale_report_and_isolated_history(box):
    q, now, sent = box
    q.enqueue({"message": "report", "report": True}, [TG])
    now[0] += 6 * 3600
    assert not q.process("telegram")
    assert not sent
    assert q.history(1, 100)[0]["state"] == "expired"
    assert not q.history(2, 100)
    assert not q.history(1, 100, 10, "telegram", "456")
    assert not q.history(1, 1)


def test_queued_alert_is_not_a_confirmed_delivery(box, monkeypatch):
    from lib import alerts

    q, now, sent = box
    monkeypatch.setattr(alerts, "_outbox", q)
    monkeypatch.setattr(alerts, "_alert_history", [])
    monkeypatch.setattr(
        alerts,
        "_resolve_delivery_targets",
        lambda *a, **kw: [{"user": {"id": 1, "username": "u"}, "telegram": ["123"], "matrix": []}],
    )
    assert alerts.send_alert("test", force=True)
    assert not sent and not alerts.get_alert_history()[0]["sent"]
    assert q.process("telegram")
    assert alerts.get_alert_history()[0]["sent"]


def test_revoked_binding_cannot_receive_old_messages(box, monkeypatch):
    from core.users import user_registry
    from lib import alerts

    q, now, sent = box
    q.allowed = alerts._still_allowed
    monkeypatch.setattr(user_registry, "resolve_user", lambda *args: {"id": 2, "enabled": True})
    q.enqueue({"message": "secret", "report": True}, [TG])
    assert q.process("telegram")
    assert not sent and q.stats()["telegram"] == {"cancelled": 1}


def test_recovery_when_up_message_is_filtered(box):
    q, now, sent = box
    q.enqueue({"server": "A", "down": True, "message": "offline"}, [TG])
    q.recovered("A")
    assert q.process("telegram")
    summary = sent[0][2]["message"]
    assert "offline" not in summary and "восстановлено: 1" in summary


def test_quiet_message_deferred_without_blocking_urgent(box):
    q, now, sent = box
    q.allowed = lambda row: True if row["body"]["message"] == "urgent" else None
    q.enqueue({"message": "normal"}, [TG])
    q.process("telegram")
    q.enqueue({"message": "urgent"}, [TG])
    assert q.process("telegram")
    assert sent[0][2]["message"] == "urgent"
    now[0] += 10
    assert q.oldest_pending_seconds() == {"telegram": 10}
    q.allowed = lambda row: True
    assert q.process("telegram")
    assert sent[1][2]["message"] == "normal"
    assert not q.oldest_pending_seconds()


def test_unclaimed_backlog_after_restart_is_summarized_per_address(box):
    q, now, sent = box
    for i in range(12):
        q.enqueue({"message": str(i), "server": str(i % 6), "down": i < 6}, [TG, MX])
    now[0] += 120
    restarted = AlertQueue(q.path, q.send, q.allowed, q.clock)
    for channel in ("telegram", "matrix"):
        assert restarted.process(channel)
        assert not restarted.process(channel)
        assert restarted.stats()[channel] == {"summarized": 12}
    assert len(sent) == 2
    assert all("восстановлено: 6" in item[2]["message"] for item in sent)


def test_permanent_rejection_does_not_block_next_alert(box):
    from lib.alert_queue import PermanentDeliveryError

    q, now, sent = box
    original = q.send

    def reject(*args):
        raise PermanentDeliveryError

    q.send = reject
    q.enqueue({"message": "invalid"}, [TG])
    q.enqueue({"message": "valid"}, [TG])
    q.process("telegram")
    q.send = original
    q.process("telegram")
    assert q.stats()["telegram"] == {"failed": 1, "sent": 1}


def test_report_buttons_after_restart(box, monkeypatch):
    from telegram import InlineKeyboardMarkup

    if not hasattr(InlineKeyboardMarkup, "to_dict"):
        pytest.skip("requires python-telegram-bot")
    from lib import alerts
    from modules.morning_report import (
        _REPORT_REGISTRY,
        build_report_keyboard,
        get_report_payload,
        register_report_payload,
    )

    q, now, sent = box
    monkeypatch.setattr(alerts, "_outbox", q)
    payload = {"sections": [{"title": "Test", "lines": ["data"], "has_issues": False}]}
    old = register_report_payload(payload)
    keyboard = build_report_keyboard(old, payload)
    alerts._enqueue(
        [{"telegram": ["123"], "matrix": []}],
        "report",
        "info",
        "html",
        keyboard,
        None,
        True,
        None,
        True,
        None,
        True,
    )
    _REPORT_REGISTRY.pop(old)
    monkeypatch.setattr(alerts, "_send_telegram_alert", lambda *a, **kw: sent.append(kw) or True)
    q.send = alerts._deliver_job
    q.process("telegram")
    new = sent[0]["reply_markup"].inline_keyboard[0][0].callback_data.split("|")[1]
    assert new != old and get_report_payload(new) == payload
