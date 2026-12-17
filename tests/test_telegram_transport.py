import socket

import pytest

from lib.telegram_transport import get_me, request_options


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch):
    monkeypatch.delenv("COMDONE_TELEGRAM_BACKUP_PORT", raising=False)
    monkeypatch.delenv("COMDONE_TELEGRAM_SOCKS_PORT", raising=False)


def test_unset_preserves_defaults(monkeypatch):
    monkeypatch.delenv("COMDONE_TELEGRAM_SOCKS_PORT", raising=False)
    assert request_options() == {}


@pytest.mark.parametrize("port", ["", "-1", "0", "65536", "1082/path", "1082 "])
def test_invalid_port_never_falls_back(monkeypatch, port):
    monkeypatch.setenv("COMDONE_TELEGRAM_SOCKS_PORT", port)
    with pytest.raises(ValueError):
        request_options()


def test_proxy_is_local_and_resolves_dns(monkeypatch):
    monkeypatch.setenv("COMDONE_TELEGRAM_SOCKS_PORT", "1083")
    assert request_options() == {"proxy_url": "socks5h://127.0.0.1:1083"}


def test_clients_only_connect_to_local_proxy_on_failure(monkeypatch):
    pytest.importorskip("socks")
    request = pytest.importorskip("telegram.utils.request")
    import requests
    from telegram.error import NetworkError

    monkeypatch.setenv("COMDONE_TELEGRAM_SOCKS_PORT", "1082")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("NO_PROXY", "*")
    attempts = []

    def deny(self, address):
        attempts.append(address)
        raise ConnectionRefusedError()

    monkeypatch.setattr(socket.socket, "connect", deny)
    client = request.Request(**request_options())
    with pytest.raises(NetworkError):
        client.post("https://api.telegram.org/", {})
    assert set(attempts) == {("127.0.0.1", 1082)}
    attempts.clear()
    with pytest.raises(requests.exceptions.RequestException):
        get_me("fake")
    assert set(attempts) == {("127.0.0.1", 1082)}


def test_routes_failover_stability_and_recovery():
    from lib.telegram_transport import Routes

    r = Routes(1082, 1083)
    for now in (0, 10):
        r.update(False, True, now)
        assert r.active == 1082
    r.update(False, False, 20)
    assert r.active == 1082
    r.update(False, True, 30)
    assert r.active == 1083
    r.update(True, True, 40)
    r.update(False, True, 50)
    r.update(True, True, 60)
    r.update(True, True, 359)
    assert r.active == 1083
    r.update(True, True, 360)
    assert r.active == 1082


def test_real_updater_switches_without_duplicate_pollers(monkeypatch):
    pytest.importorskip("socks")
    ext = pytest.importorskip("telegram.ext")
    from lib.telegram_transport import make_request, proxy_url, routes

    monkeypatch.setenv("COMDONE_TELEGRAM_SOCKS_PORT", "1082")
    monkeypatch.setenv("COMDONE_TELEGRAM_BACKUP_PORT", "1083")
    request = make_request()
    updater = ext.Updater(bot=ext.ExtBot(token="123456:fake", request=request), use_context=True)
    assert updater.bot.request.post.__self__ is request.clients[1082]
    for now in range(3):
        routes().update(False, True, now)
    assert updater.bot.request.post.__self__ is request.clients[1083]
    assert updater.bot.request.download.__self__ is request.clients[1083]
    assert proxy_url().endswith(":1083")
    routes().update(True, False, 4)
    assert updater.bot.request.retrieve.__self__ is request.clients[1082]
    request.stop()


def test_matrix_all_rooms_before_telegram_finishes(monkeypatch):
    from threading import Event

    from lib import alerts

    done = Event()
    rooms = []
    waited = []

    def telegram(*args, **kwargs):
        waited.append(done.wait(2))
        return False

    def matrix(*args, **kwargs):
        rooms.append(kwargs["room_id"])
        if len(rooms) == 2:
            done.set()
        return True

    monkeypatch.setattr(alerts, "_telegram_bot", object())
    monkeypatch.setattr(alerts, "_send_telegram_alert", telegram)
    monkeypatch.setattr(alerts, "_send_matrix_alert", matrix)
    targets = [{"telegram": [1], "matrix": ["a"]}, {"telegram": [], "matrix": ["b"]}]
    sent, errors = alerts._deliver_channels(targets, "test", "info", None, None, None, False)
    assert sent and errors and waited == [True] and rooms == ["a", "b"]
