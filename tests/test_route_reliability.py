from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from lib import (
    route_alerts,
    route_stats,
    service_runtime as runtime,
    telegram_transport,
    tunnel_control,
    tunnel_recovery,
)


@pytest.fixture
def observer(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_directory", tmp_path)
    monkeypatch.setattr(runtime, "role", "core")
    monkeypatch.setattr(route_alerts, "_publish", lambda _: None)

    def sample(stamp, primary=True, backup=True, selected="primary", mode="auto"):
        runtime.write(
            "telegram_route",
            dict(checked_at=stamp, primary=primary, backup=backup, selected=selected, mode=mode),
        )
        route_alerts.observe(stamp)

    return sample


def test_confirmed_downtime_and_switches(observer):
    for t in (100, 110, 120, 130, 140, 150, 160, 170):
        observer(t, primary=not 110 <= t < 140, selected="backup" if 130 <= t < 170 else "primary")
    observer(170)
    periods, switches = route_stats.summary(170)
    assert [days for days, _, _ in periods] == [1, 7, 30]
    for _, routes, count in periods:
        assert routes["primary"] == (70, 30, 1)
        assert routes["backup"] == (70, 0, 0)
        assert count == 2
    assert switches == [(170, "primary", 0), (130, "backup", 0)]
    assert any("57.14%" in line for line in route_stats.lines(170))


def test_gaps_and_window_edges(observer):
    for day in (0, 24, 30):
        start = 100 + day * 86400
        observer(start)
        observer(start + 10, selected="backup", mode="backup")
        observer(start + 20, selected="backup", mode="backup")
    periods, switches = route_stats.summary(30 * 86400 + 115)
    assert [row["primary"][0] for _, row, _ in periods] == [15, 35, 40]
    assert [count for _, _, count in periods] == [1, 2, 2]
    assert switches[0][2] == 1


def test_history_does_not_shift_when_a_new_switch_arrives(observer, monkeypatch):
    monkeypatch.setattr(route_stats.time, "time", lambda: 1000)
    for i in range(24):
        observer(100 + i * 10, selected="backup" if i % 2 else "primary")
    page, cursor = route_stats.history(command="/channels")
    assert cursor == "140000" and page.count(" · авто") == 20
    observer(340)
    older, end = route_stats.history(cursor)
    assert older.count(" · авто") == 3 and end is None
    assert "Некорректная" in route_stats.history("invalid")[0]


def test_statistics_failure_does_not_break_alerts(observer, monkeypatch):
    def failed(*args):
        raise OSError("no space")

    monkeypatch.setattr(route_stats, "record", failed)
    observer(100)
    observer(110, selected="backup")
    assert len(runtime.read("route_alerts")["events"]) == 1


def test_long_outage_across_missing_samples(observer):
    for t in (100, 110, 120, 130, 500, 510):
        observer(t, backup=False)
    periods, _ = route_stats.summary(510)
    assert periods[0][1]["backup"] == (40, 40, 1)
    assert periods[0][1]["primary"] == (40, 0, 0)


def test_no_false_outage_or_partial_streak_across_gap(observer):
    for t in (100, 110, 220, 230):
        observer(t, primary=False)
    observer(240)
    assert not runtime.read("route_alerts").get("down")
    assert route_stats.summary(240)[0][0][1]["primary"] == (30, 0, 0)


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_directory", tmp_path)
    monkeypatch.setattr(runtime, "role", "telegram")
    monkeypatch.setenv("COMDONE_TUNNEL_RECOVERY", "1")
    calls = []
    selector = SimpleNamespace(ports=(1082, 1083), active=1083)
    monkeypatch.setattr(telegram_transport, "routes", lambda: selector)
    monkeypatch.setattr(telegram_transport, "_probe", lambda port: port == 1083)
    monkeypatch.setattr(tunnel_control, "operation_lock", nullcontext)
    monkeypatch.setattr(tunnel_recovery, "_running", lambda unit: True)
    monkeypatch.setattr(
        tunnel_control,
        "_apply",
        lambda action, *, automatic: (calls.append(action) or False, "test"),
    )

    def sample(t, primary=False, backup=True, selected="backup"):
        monkeypatch.setattr(tunnel_recovery.time, "time", lambda: t)
        tunnel_recovery.observe(
            dict(checked_at=t, primary=primary, backup=backup, selected=selected)
        )

    return sample, calls, selector


def test_watchdog_only_tries_restart_of_existing_service(monkeypatch):
    calls = []
    monkeypatch.setattr(telegram_transport, "routes", lambda: SimpleNamespace(ports=(1082, 1083)))
    monkeypatch.setattr(telegram_transport, "_probe", lambda _: True)
    monkeypatch.setattr(tunnel_control.time, "sleep", lambda _: None)
    monkeypatch.setattr(tunnel_control.subprocess, "run", lambda args, **kw: calls.append(args))
    assert tunnel_control._apply("restart_backup", automatic=True)[0]
    assert calls == [["/usr/bin/systemctl", "try-restart", "comdone-tunnel@backup.service"]]


def test_backup_recovery(recovery, monkeypatch):
    observe, calls, selector = recovery
    selector.active = 1082
    monkeypatch.setattr(telegram_transport, "_probe", lambda port: port == 1082)
    for stamp in range(1000, 1130, 10):
        observe(stamp, primary=True, backup=False, selected="primary")
    assert calls == ["restart_backup"]


def test_retry_budget_persists_and_resets_only_after_recovery(recovery):
    observe, calls, _ = recovery
    for t in range(1000, 1120, 10):
        observe(t)
    assert not calls
    observe(1120)
    assert calls == ["restart_primary"]
    assert runtime.read("tunnel_last")["source"] == "watchdog"
    for t in range(1130, 2020, 10):
        observe(t)
    assert len(calls) == 1
    observe(2020)
    observe(2030, True)
    observe(2040, True)
    for t in range(2050, 3200, 30):
        observe(t)
    assert len(calls) == 2
    for t in (3200, 3210, 3220):
        observe(t, True)
    assert runtime.read("tunnel_recovery")["primary"]["attempts"] == 0


@pytest.mark.parametrize(
    "reason",
    ["both", "selected", "recovered", "inactive", "disabled", "shared", "gap", "manual", "busy"],
)
def test_restart_guards(recovery, reason, monkeypatch):
    observe, calls, selector = recovery
    if reason == "disabled":
        monkeypatch.delenv("COMDONE_TUNNEL_RECOVERY")
    if reason == "recovered":
        monkeypatch.setattr(telegram_transport, "_probe", lambda _: True)
    if reason == "inactive":
        monkeypatch.setattr(tunnel_recovery, "_running", lambda _: False)
    if reason == "shared":
        selector.ports = (1080, 1083)
    if reason == "manual":
        runtime.write("tunnel_limit_restart", 1100)
    if reason == "busy":

        def busy():
            raise BlockingIOError

        monkeypatch.setattr(tunnel_control, "operation_lock", busy)
    for t in range(1000, 1130, 10):
        if reason == "gap" and 1030 <= t < 1110:
            continue
        observe(
            t, backup=reason != "both", selected="primary" if reason == "selected" else "backup"
        )
    assert not calls
