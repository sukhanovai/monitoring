import asyncio
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from core import users
from lib import (
    service_runtime as runtime,
    telegram_transport as transport,
    tunnel_control as control,
)

ADMIN = {"role": "admin", "id": 8, "enabled": True}


@pytest.fixture
def split(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_directory", tmp_path)
    monkeypatch.setattr(runtime, "role", "api")
    selector = transport.Routes(1082, 1083)
    monkeypatch.setattr(transport, "routes", lambda: selector)
    monkeypatch.setattr(transport, "_probe", lambda port: port == 1083)
    return selector


def test_preference_and_recovery(split):
    assert not control._apply("primary")[0]
    assert runtime.read("tunnel_mode") is None
    assert control._apply("backup")[0]
    split.update(True, True, 0, runtime.read("tunnel_mode"))
    split.update(True, True, 600, runtime.read("tunnel_mode"))
    assert split.active == 1083
    split.update(True, False, 610, "backup")
    assert split.active == 1082
    assert control._apply("auto")[0]
    assert runtime.read("tunnel_mode") == "auto"
    assert "резервный доступен" in control._apply("check")[1]


def test_restart_is_fixed_and_throttled(split, monkeypatch):
    commands = []
    monkeypatch.setattr(control.subprocess, "run", lambda args, **kw: commands.append(args))
    monkeypatch.setattr(control.time, "sleep", lambda _: None)
    assert control.execute("restart_backup", None, "api")[0] == 403
    assert control.execute("restart_backup", dict(ADMIN, enabled=False), "api")[0] == 403
    assert control.execute("restart_anything", ADMIN, "api")[0] == 400
    assert control._execute_locked("restart_backup", 8, "telegram")[0] == 200
    assert control._execute_locked("restart_primary", 8, "matrix")[0] == 429
    assert commands == [["/usr/bin/systemctl", "restart", "comdone-tunnel@backup.service"]]
    assert runtime.read("tunnel_last")["action"] == "restart_backup"
    split.ports = (1080, 1083)
    assert not control._apply("restart_primary")[0]
    assert len(commands) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Linux flock")
def test_lock(split):
    import fcntl

    with runtime.runtime_file("tunnel.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert control.execute("check", ADMIN, "api")[0] == 409
    assert control.execute("check", ADMIN, "api")[0] == 200


def test_matrix_requires_sender(split, monkeypatch):
    from lib.matrix_commands import MatrixCommandBot

    monkeypatch.setattr(
        users.user_registry, "resolve_user", lambda _, ref: ADMIN if ref == "!room" else None
    )
    monkeypatch.setenv("COMDONE_MATRIX_TUNNEL_ADMIN", "@owner:example.org")
    assert control.matrix_actor("!room", "@other:example.org") is None
    assert control.matrix_actor("!room", "@owner:example.org") == ADMIN
    monkeypatch.setattr(
        control, "execute", lambda action, actor, source: (200, str(actor == ADMIN))
    )
    result = asyncio.run(
        MatrixCommandBot._route_command(None, "!channels auto", "@owner:example.org", "!room")
    )
    assert result == ("tunnel_result", "True")


def test_api_admin_identity(split, monkeypatch):
    pytest.importorskip("flask")
    from extensions import web_interface as web

    monkeypatch.setattr(users.user_registry, "resolve_user", lambda *_: ADMIN)
    monkeypatch.setenv("COMDONE_TUNNEL_TOKEN_IDS", "7")
    token = {"sub": "admin", "iat": int(time.time())}
    assert web._tunnel_actor(token) is None
    token["tunnel_proof"] = web._web_proof("admin", token["iat"])
    assert web._tunnel_actor(token) == ADMIN
    assert web._tunnel_actor(dict(token, sub="other")) is None
    token = {"auth_type": "db", "token_id": 5, "device_id": "test"}
    monkeypatch.setattr(web, "_validate_mobile_token", lambda _: (True, token))
    client = web.app.test_client()
    url = "/v1/control/actions"
    assert client.post(url, json={"action": "tunnel_check"}).status_code == 403
    token["token_id"] = 7
    assert client.post(url, json={"action": "tunnel_arbitrary"}).status_code == 400
    monkeypatch.setattr(control, "execute", lambda a, u, s: (200, f"{s} {a} {u['id']}"))
    assert client.post(url, json={"action": "tunnel_auto"}).get_json()["message"] == "mobile auto 8"


def test_telegram_button_rechecks_user(split, monkeypatch):
    pytest.importorskip("telegram")
    from bot.handlers.commands import tunnel_callback

    replies = []
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=42),
        data="tunnel|auto",
        answer=lambda *a, **k: None,
        message=SimpleNamespace(date=datetime.now(timezone.utc), reply_text=replies.append),
    )
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=42))
    monkeypatch.setattr(users, "resolve_telegram_user", lambda _: ADMIN)
    monkeypatch.setattr(control, "execute", lambda *_: (200, "ok"))
    tunnel_callback(update)
    monkeypatch.setattr(users, "resolve_telegram_user", lambda _: None)
    tunnel_callback(update)
    assert replies == ["ok"]
