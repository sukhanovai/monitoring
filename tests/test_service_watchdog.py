import time
from types import SimpleNamespace

import pytest

from lib import service_runtime as runtime, service_watchdog as wd


@pytest.fixture
def watch(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_directory", tmp_path)
    monkeypatch.setattr(runtime, "role", "watchdog")
    unit = SimpleNamespace(status=("active", 111, 1, "original"), reason="stuck", calls=[])
    monkeypatch.setattr(wd, "unit_status", lambda role: unit.status)
    monkeypatch.setattr(wd.subprocess, "run", lambda args, **kw: unit.calls.append(args))
    return unit


@pytest.mark.parametrize("role", runtime.ROLES)
def test_stale_heartbeat_and_real_loop_progress(watch, role, monkeypatch):
    now = time.monotonic()
    assert wd.problem(role, 111, now - 900, now)
    beat = dict(pid=111, monotonic=now, progress={})
    runtime.write(role, beat)
    monkeypatch.setattr(wd, "api_health", lambda pid: "unhealthy")
    assert wd.problem(role, 111, now - 900, now)
    beat["progress"] = dict(cycle=now + 1200, event_loop=now, dispatcher=now, polling=now)
    runtime.write(role, beat)
    monkeypatch.setattr(wd, "api_health", lambda pid: "")
    assert not wd.problem(role, 111, now - 900, now)
    assert wd.problem(role, 112, now - 900, now)


def test_scheduled_core_sleep_is_not_a_stall(watch, monkeypatch):
    monkeypatch.setattr(runtime, "role", "core")
    monkeypatch.setattr(runtime, "_progress", {})
    now = time.monotonic()
    runtime.progress("cycle", 1800)
    runtime.write("core", dict(pid=111, monotonic=now + 1200, progress=runtime._progress))
    assert not wd.problem("core", 111, now - 60, now + 1200)


def test_api_health_local_only(watch, monkeypatch):
    runtime.write("api_endpoint", dict(pid=111, host="0.0.0.0", port=5000))
    calls = []

    class LocalConnection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("127.0.0.1", 5000, 3)

        def request(self, method, path):
            calls.append((method, path))

        def getresponse(self):
            if len(calls) > 1:
                raise TimeoutError
            return SimpleNamespace(status=200, read=lambda _: b'{"status":"healthy"}')

        def close(self):
            pass

    monkeypatch.setattr(wd.http.client, "HTTPConnection", LocalConnection)
    assert not wd.api_health(111)
    assert wd.api_health(111)
    assert wd.api_health(222)
    assert calls == [("GET", "/health")] * 2


def test_vpn_loss_is_not_a_telegram_hang(watch):
    runtime.write("telegram", {"pid": 111, "monotonic": 500, "progress": {"dispatcher": 495}})
    probe = dict(checked_at=time.time(), selected="primary", primary=False, backup=False)
    runtime.write("telegram_route", probe)
    assert not wd.problem("telegram", 111, 1, 500)
    runtime.write("telegram_route", dict(probe, primary=True))
    assert wd.problem("telegram", 111, 1, 500)
    runtime.write("telegram_route", dict(probe, primary=True, checked_at=time.time() - 60))
    assert not wd.problem("telegram", 111, 1, 500)


def test_restart_requires_continuous_failure_and_confirmed_recovery(watch, monkeypatch):
    state = {"enabled": True}
    monkeypatch.setattr(wd, "problem", lambda *args: watch.reason)
    for t in (50, 200, 215, 230, 245):
        wd.check(state, "matrix", t, t)
    assert not watch.calls
    wd.check(state, "matrix", 260, 260)
    assert watch.calls == [
        ["/usr/bin/systemctl", "--no-block", "try-restart", "comdone-matrix.service"]
    ]
    saved = runtime.read(wd.KEY)
    assert saved["services"]["matrix"]["attempts"] == [260]
    watch.status = ("active", 222, 265, "new")
    watch.reason = ""
    wd.check(saved, "matrix", 300, 300)
    assert saved["services"]["matrix"]["incident"]
    wd.check(saved, "matrix", 400, 400)
    assert saved["services"]["matrix"]["incident"]
    runtime.write("matrix", dict(pid=222, progress={"event_loop": 409}))
    wd.check(saved, "matrix", 415, 415)
    assert not saved["services"]["matrix"].get("incident")
    assert "восстановлена" in saved["events"][-1]["message"]


def test_rate_limit_survives_watchdog_restart(watch, monkeypatch):
    state = {"enabled": True}
    monkeypatch.setattr(wd, "problem", lambda *args: "stalled")
    for t in range(200, 3000, 15):
        wd.check(state, "core", t, t)
        if t == 260:
            state = runtime.read(wd.KEY)
    assert len(watch.calls) == 2
    assert state["services"]["core"]["attempts"] == [260, 1160]


def test_stopped_and_observe_only_never_restart(watch, monkeypatch):
    monkeypatch.setattr(wd, "problem", lambda *args: "stalled")
    state = {"enabled": False}
    for t in range(200, 301, 15):
        wd.check(state, "api", t, t)
    assert len(state["events"]) == 1
    state["enabled"] = True
    watch.status = ("inactive", 0, 0, "")
    wd.check(state, "api", 320, 320)
    assert not watch.calls


def test_pid_changed_during_recheck(watch, monkeypatch):
    state = {"enabled": True}
    monkeypatch.setattr(wd, "problem", lambda *args: "stalled")
    for t in range(200, 260, 15):
        wd.check(state, "api", t, t)
    units = iter([watch.status, ("active", 222, 259, "replacement")])
    monkeypatch.setattr(wd, "unit_status", lambda _: next(units))
    wd.check(state, "api", 260, 260)
    assert not watch.calls


def test_real_telegram_dispatcher_marker(monkeypatch):
    ext = pytest.importorskip("telegram.ext")
    if not hasattr(getattr(ext, "Updater", None), "start_polling"):
        pytest.skip("requires python-telegram-bot")
    import main

    updater = ext.Updater(token="123456:fake", use_context=True)
    monkeypatch.setattr(runtime, "role", "telegram")
    monkeypatch.setattr(runtime, "_progress", {})
    monkeypatch.setattr(main.threading.Thread, "start", lambda self: None)
    main.watch_dispatcher(updater)
    handler = updater.dispatcher.handlers[-10000][0]
    updater.dispatcher.process_update(handler.type())
    assert runtime._progress.get("dispatcher")


def test_queued_alerts_only_for_admins(watch, monkeypatch):
    from core.users import user_registry
    from lib import alerts

    rows = []
    monkeypatch.setattr(
        alerts,
        "_outbox",
        SimpleNamespace(enqueue=lambda body, targets, event: rows.extend(targets)),
    )
    monkeypatch.setattr(alerts, "_matrix_homeserver", "https://example.org")
    monkeypatch.setattr(
        user_registry,
        "delivery_targets",
        lambda *a, **kw: [
            dict(
                user=dict(role="admin", id=3),
                telegram=["123", "-99"],
                matrix=["!room:test", "@user:test"],
            ),
            dict(user=dict(role="user", id=4), telegram=["456"], matrix=["!other:test"]),
        ],
    )
    wd.publish({"id": "abc", "message": "test"})
    assert rows == [("telegram", "123", 3), ("matrix", "!room:test", 3)]
    for channel, other in [("telegram", "matrix"), ("matrix", "telegram")]:
        rows.clear()
        wd.publish({"id": "delay", "message": "test", "delayed_channel": channel})
        assert [target[0] for target in rows] == [other]


def test_delivery_delay_filters_quiet_and_does_not_restart(watch, tmp_path):
    from lib.alert_queue import AlertQueue

    q = AlertQueue(tmp_path / "alerts.db", None, None, lambda: 10)
    state = {"enabled": True}
    q.enqueue({}, [("telegram", "123", 1), ("matrix", "!room:test", 1)])
    q.finish(q.claim("matrix"), "retry", "quiet")
    q.enqueue({"delay_alert": True}, [("matrix", "!other:test", 1)])
    assert q.backlog()["matrix"]["quiet"] == 1
    assert q.backlog()["matrix"]["head"] is None
    assert q.backlog()["telegram"]["waiting"] == 1
    for t in range(0, 600, 15):
        wd.check_delivery(state, q, t, t)
    assert not state.get("events")
    wd.check_delivery(state, q, 600, 600)
    assert state["events"][0]["delayed_channel"] == "telegram"
    runtime.write(wd.KEY, state)
    state = runtime.read(wd.KEY)
    rows = q.claim("telegram")
    assert q.backlog()["telegram"]["sending"] == 1
    wd.check_delivery(state, q, 615, 615)
    assert len(state["events"]) == 1
    q.finish(rows, "failed")
    wd.check_delivery(state, q, 630, 630)
    wd.check_delivery(state, q, 645, 645)
    assert len(state["events"]) == 2
    assert "без задержанных" in state["events"][-1]["message"]
    assert not watch.calls


def test_interrupted_observation_and_changing_jobs_reset_timer(watch):
    state = {}
    item = {"head": 1}
    q = SimpleNamespace(backlog=lambda: {"matrix": item})
    for t in (0, *range(600, 1200, 30)):
        wd.check_delivery(state, q, t, t)
    item["head"] = 2
    wd.check_delivery(state, q, 1200, 1200)
    assert not state.get("events")
