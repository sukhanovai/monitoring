import pytest

from core.users import user_registry
from lib import alerts, route_alerts, service_runtime as runtime
from lib.alert_queue import AlertQueue


@pytest.fixture
def observer(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_directory", tmp_path)
    monkeypatch.setattr(runtime, "role", "core")
    sent = []
    queue = AlertQueue(
        tmp_path / "alerts.db", lambda *args: sent.append(args) or True, alerts._still_allowed
    )
    monkeypatch.setattr(alerts, "_outbox", queue)
    monkeypatch.setattr(alerts, "_matrix_homeserver", "https://example.org")
    monkeypatch.setattr(alerts, "should_send_alert", lambda *_: True)
    monkeypatch.setattr(user_registry, "wants_alert", lambda *_: True)
    admin = {"id": 5, "role": "admin", "enabled": True}
    monkeypatch.setattr(user_registry, "resolve_user", lambda *_: admin)
    monkeypatch.setattr(
        user_registry,
        "delivery_targets",
        lambda *a, **k: [
            {"user": admin, "telegram": ["42"], "matrix": ["!admin:test", "@someone:test"]},
            {"user": {"id": 6, "role": "user"}, "matrix": ["!staff:test"]},
        ],
    )
    return queue, sent, admin


def sample(stamp, primary=True, backup=True, selected="primary", mode="auto"):
    runtime.write(
        "telegram_route",
        dict(checked_at=stamp, primary=primary, backup=backup, selected=selected, mode=mode),
    )
    route_alerts.observe(stamp)


def history():
    return runtime.read("route_alerts", {}).get("events", [])


def test_failover_recovery_and_mobile_history(observer, monkeypatch):
    queue, sent, actor = observer
    sample(100)
    sample(110, False)
    route_alerts.observe(111)
    route_alerts.observe(115)
    sample(120, False)
    assert not history()
    sample(130, False, selected="backup")
    assert len(history()) == 1
    assert "Основной выход недоступен" in history()[0]["message"]
    assert "переключён на резервный" in history()[0]["message"]
    assert queue.process("matrix")
    assert not queue.process("telegram")
    assert sent[0][:2] == ("matrix", "!admin:test")
    for t in (140, 150, 160, 170):
        sample(t, selected="backup")
    assert "сбой длился 30 с" in history()[-1]["message"]
    sample(440)
    sample(450)
    assert len(history()) == 3
    assert "переключён на основной" in history()[-1]["message"]
    monkeypatch.setattr(route_alerts.time, "time", lambda: 460)
    assert route_alerts.mobile_events(actor) == history()
    assert not route_alerts.mobile_events(dict(actor, role="user"))
    assert not route_alerts.mobile_events(None)
    monkeypatch.setattr(alerts, "should_send_alert", lambda *_: False)
    assert not route_alerts.mobile_events(actor)
    monkeypatch.setattr(alerts, "should_send_alert", lambda *_: True)
    monkeypatch.setattr(route_alerts.time, "time", lambda: 90000)
    assert not route_alerts.mobile_events(actor)


def test_both_down_stalled_probe_and_recheck_permissions(observer):
    queue, sent, actor = observer
    sample(100)
    for t in (110, 120, 130):
        sample(t, False, False)
    assert history()[0]["level"] == "critical"
    assert "Оба выхода недоступны" in history()[0]["message"]
    route_alerts.observe(190)
    route_alerts.observe(250)
    assert len(history()) == 2
    assert "Нет свежих" in history()[-1]["message"]
    sample(260)
    assert "возобновились" in history()[-1]["message"]
    actor["role"] = "user"
    assert queue.process("matrix")
    assert not sent


def test_short_failure_manual_switch_and_replay(observer, monkeypatch):
    queue, sent, _ = observer
    sample(10)
    sample(20, False)
    sample(30)
    assert not history()
    original = route_alerts._publish

    def interrupt(event):
        original(event)
        raise OSError("interrupted")

    monkeypatch.setattr(route_alerts, "_publish", interrupt)
    with pytest.raises(OSError):
        sample(40, selected="backup", mode="backup")
    monkeypatch.setattr(route_alerts, "_publish", original)
    route_alerts.observe(41)
    assert len(history()) == 1
    assert "по выбору администратора" in history()[0]["message"]
    assert queue.process("matrix")
    assert not queue.process("matrix")
    assert len(sent) == 1


def test_matrix_queue_unavailable_does_not_hide_new_events(observer, monkeypatch):
    queue, _, actor = observer
    sample(50)
    with monkeypatch.context() as patch:

        def blocked(_):
            raise OSError("queue busy")

        patch.setattr(route_alerts, "_publish", blocked)
        patch.setattr(route_alerts.time, "time", lambda: 75)
        with pytest.raises(OSError):
            sample(60, selected="backup")
        with pytest.raises(OSError):
            sample(70, selected="primary")
        assert len(route_alerts.mobile_events(actor)) == 2
    route_alerts.observe(76)
    assert queue.stats()["matrix"]["pending"] == 2


def test_no_probes_no_false_alarm(observer):
    route_alerts.observe(1000)
    assert not history()
