import asyncio
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import alerts, service_runtime as runtime


@pytest.fixture
def split(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_directory", tmp_path)
    monkeypatch.setattr(runtime, "role", "api")
    monkeypatch.setattr(runtime, "_locks", [])
    yield tmp_path
    for handle in runtime._locks:
        handle.close()


def test_shared_control_survives_new_process(split, monkeypatch):
    from core import monitor_core
    from core.monitor import monitor
    from core.monitor_state import state

    monkeypatch.setattr(state, "_active", True)
    monkeypatch.setattr(alerts, "_silent_override", None)
    monitor_core.set_monitoring_active(False)
    alerts.set_silent_override(True)
    assert not monitor.monitoring_active
    # Import only the standalone runtime module in the second process.
    code = """
import sys
from pathlib import Path
sys.path.append(str(Path.cwd()/'lib'))
import service_runtime as runtime
runtime._directory=Path(sys.argv[1])
assert runtime.read('silent') is True
assert runtime.read('monitoring') is False
runtime.write('silent',None)
runtime.write('monitoring',True)
"""
    subprocess.run([sys.executable, "-c", code, str(split)], check=True)
    assert monitor.monitoring_active and monitor_core.monitoring_active
    assert alerts.get_silent_override() is None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd lock")
def test_legacy_and_duplicate_roles_cannot_start(split):
    runtime.activate("matrix", split)
    with pytest.raises(BlockingIOError):
        runtime.activate("all", split)
    with pytest.raises(BlockingIOError):
        runtime.activate("matrix", split)
    runtime.activate("api", split)


@pytest.mark.parametrize(
    "role,expected",
    [
        ("api", []),
        ("core", []),
        ("matrix", []),
        ("telegram", ["telegram"]),
        ("all", ["telegram", "matrix"]),
    ],
)
def test_queue_workers_are_owned_by_channels(split, monkeypatch, role, expected):
    from config import settings
    from lib.alert_queue import AlertQueue

    workers = []
    monkeypatch.setattr(settings, "DATA_DIR", split)
    monkeypatch.setattr(runtime, "role", role)
    monkeypatch.setattr(alerts, "_outbox", None)
    monkeypatch.setattr(
        AlertQueue, "start", lambda self, channels=("telegram", "matrix"): workers.extend(channels)
    )
    alerts.start_delivery_queue()
    alerts.start_delivery_queue()
    assert workers == expected
    if role == "matrix":
        alerts.start_matrix_delivery(lambda *args: True)
        assert workers == ["matrix"]


def test_route_in_api_follows_telegram_only_for_configured_ports(split, monkeypatch):
    from lib.telegram_transport import proxy_url, status

    monkeypatch.setenv("COMDONE_TELEGRAM_SOCKS_PORT", "1082")
    monkeypatch.setenv("COMDONE_TELEGRAM_BACKUP_PORT", "1083")
    runtime.write("telegram_route", {"active_port": 1083, "checked_at": time.time()})
    assert proxy_url() == "socks5h://127.0.0.1:1083" and not status()["stale"]
    runtime.write("telegram_route", {"active_port": 9999, "checked_at": 0})
    assert proxy_url() == "socks5h://127.0.0.1:1082"


def test_matrix_uses_own_session_and_requires_joined_room():
    from lib.matrix_commands import MatrixCommandBot

    sent = []

    async def send(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(event_id="event")

    client = SimpleNamespace(rooms={"!room": object()}, room_send=send)
    bot = SimpleNamespace(client=client, _sent_event_ids={}, _cap_ordered=lambda *a: None)

    async def test_send(room):
        return await MatrixCommandBot._deliver_queued(
            bot, room, {"message": "test", "matrix_html": "<b>test</b>"}, "tx"
        )

    assert not asyncio.run(test_send("!other"))
    assert asyncio.run(test_send("!room"))
    assert len(sent) == 1 and sent[0]["tx_id"] == "tx"
    assert sent[0]["content"]["formatted_body"] == "<b>test</b>"


def test_service_status_marks_stale_heartbeat(split):
    runtime.write("core", {"timestamp": time.time() - 80})
    runtime.write("api", {"timestamp": time.time()})
    runtime.write("last_cycle", 123)
    state = runtime.status()
    assert state["last_cycle"] == 123 and state["processes"]["api"]["recent"]
    assert not state["processes"]["core"]["recent"]
    assert not state["processes"]["matrix"]["recent"]


def test_split_workers_observe_schedule_changes(split, monkeypatch):
    from core.config_manager import config_manager

    hours = {"SILENT_START": 0, "SILENT_END": 24}
    runtime.write("silent", None)
    monkeypatch.setattr(config_manager, "get_setting", lambda key, *a, **k: hours[key])
    assert alerts.is_silent_time()
    hours["SILENT_END"] = 0
    assert not alerts.is_silent_time()


@pytest.mark.parametrize("role", ["api", "core", "matrix"])
def test_services_boot_without_telegram_token(role, split, monkeypatch):
    import main
    from config import db_settings, settings

    calls = []
    monkeypatch.setattr(settings, "DATA_DIR", split)
    monkeypatch.setattr(db_settings, "TELEGRAM_TOKEN", "")
    monkeypatch.setattr(alerts, "init_telegram_bot", lambda bot, ids: calls.append(bot))
    monkeypatch.setattr(alerts, "init_matrix_bot", lambda *args: None)
    monkeypatch.setattr(alerts, "configure_alerts", lambda **kwargs: None)
    monkeypatch.setattr(alerts, "start_delivery_queue", lambda: calls.append("queue"))
    monkeypatch.setattr(main, "run_component", calls.append)
    main.main(main.build_arg_parser().parse_args(["--service", role]))
    assert calls == [None, "queue", role]


def test_only_core_schedules_stock_checks(split, monkeypatch):
    import main
    from core.monitor import monitor
    from extensions import supplier_stock_files
    from extensions.extension_manager import extension_manager

    calls = []
    monkeypatch.setattr(runtime, "heartbeat", lambda: None)
    monkeypatch.setattr(extension_manager, "is_extension_enabled", lambda name: True)
    monkeypatch.setattr(
        supplier_stock_files, "start_supplier_stock_scheduler", lambda: calls.append("stock")
    )
    monkeypatch.setattr(monitor, "start", lambda: calls.append("monitor"))
    monkeypatch.setattr(main, "run_matrix", lambda: calls.append("matrix"))
    with pytest.raises(RuntimeError, match="Core"):
        main.run_component("core")
    with pytest.raises(RuntimeError, match="Matrix"):
        main.run_component("matrix")
    assert calls == ["stock", "monitor", "matrix"]
    pytest.importorskip("flask")
    from extensions import web_interface

    monkeypatch.setattr(
        web_interface, "start_web_server", lambda start_scheduler: calls.append(start_scheduler)
    )
    with pytest.raises(RuntimeError, match="API"):
        main.run_component("api")
    assert calls[-1] is False


def test_role_unit_contract():
    root = Path(__file__).resolve().parents[1] / "deploy" / "systemd"
    group = (root / "server-monitor.service").read_text()
    for role in runtime.ROLES:
        unit = root / f"comdone-{role}.service"
        assert unit.name in group
        text = unit.read_text()
        assert f"--service {role}" in text and "PartOf=server-monitor.service" in text
        assert "proxychains4" not in text
