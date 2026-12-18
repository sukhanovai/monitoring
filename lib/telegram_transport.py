"""Telegram-only SSH SOCKS endpoint. Unset preserves existing installations."""

import logging
import os
import threading
import time
from functools import lru_cache

from lib import service_runtime

log = logging.getLogger(__name__)


def _port(name):
    value = os.environ.get(name)
    if value is None:
        return None
    if not (value.isascii() and value.isdecimal() and len(value) <= 5 and 1 <= int(value) <= 65535):
        raise ValueError(f"Invalid {name}")
    return int(value)


def _url(port):
    return f"socks5h://127.0.0.1:{port}"


def _probe(port):
    import requests

    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(
                "https://api.telegram.org/",
                proxies={"https": _url(port)},
                allow_redirects=False,
                timeout=(3, 4),
            )
            return response.status_code in (200, 301, 302)
    except requests.RequestException:
        return False


class Routes:
    """Probe the network independently of polling, credentials and API limits."""

    def __init__(self, primary, backup):
        self.ports = (primary, backup)
        self.active = primary
        self.health = {}
        self.failures = 0
        self.recovered = None
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def update(self, primary_ok, backup_ok, now, mode="auto"):
        primary, backup = self.ports
        with self.lock:
            old = self.active
            self.health = {"primary": primary_ok, "backup": backup_ok}
            self.failures = 0 if primary_ok else self.failures + 1
            if not primary_ok:
                self.recovered = None
            elif self.recovered is None:
                self.recovered = now
            if mode == "backup" and backup_ok:
                self.active = backup
            elif mode == "primary" and primary_ok:
                self.active = primary
            elif old == primary and self.failures >= 3 and backup_ok:
                self.active = backup
            elif old == backup and primary_ok and (not backup_ok or now - self.recovered >= 300):
                self.active = primary
            if old != self.active:
                log.warning("Telegram SOCKS %s -> %s", old, self.active)

    def status(self):
        with self.lock:
            return {"active_port": self.active, **self.health}

    def run(self):
        while not self.stop.is_set():
            try:
                primary, backup = _probe(self.ports[0]), _probe(self.ports[1])
                try:
                    mode = service_runtime.read("tunnel_mode", "auto")
                except (ValueError, OSError):
                    mode = "auto"
                self.update(primary, backup, time.monotonic(), mode)
                if service_runtime.role == "telegram":
                    from lib import tunnel_recovery

                    probe = {
                        **self.status(),
                        "selected": "primary" if self.active == self.ports[0] else "backup",
                        "mode": mode,
                        "checked_at": time.time(),
                    }
                    service_runtime.write("telegram_route", probe)
                    try:
                        tunnel_recovery.observe(probe)
                    except Exception:
                        log.exception("Tunnel recovery check failed")
            except Exception:
                log.exception("Telegram SOCKS probe failed")
            self.stop.wait(10)


@lru_cache(maxsize=1)
def _routes(primary, backup):
    return Routes(primary, backup)


def routes():
    primary = _port("COMDONE_TELEGRAM_SOCKS_PORT")
    backup = _port("COMDONE_TELEGRAM_BACKUP_PORT")
    if backup is None:
        return None
    if not primary or primary == backup:
        raise ValueError("Telegram backup requires a distinct primary SOCKS port")
    return _routes(primary, backup)


def status():
    selector = routes()
    if selector:
        if service_runtime.role == "api":
            saved = service_runtime.read("telegram_route", {})
            if saved.get("active_port") in selector.ports:
                return {**saved, "stale": time.time() - saved["checked_at"] > 60}
        return selector.status()
    return {"active_port": _port("COMDONE_TELEGRAM_SOCKS_PORT")}


def proxy_url():
    port = status()["active_port"]
    return _url(port) if port else None


def request_options():
    url = proxy_url()
    return {"proxy_url": url} if url else {}


class RoutedRequest:
    """One PTB pool per tunnel. Never replay a possibly accepted POST."""

    con_pool_size = 8

    def __init__(self, selector):
        from telegram.utils.request import Request

        self.selector = selector
        self.clients = {
            port: Request(proxy_url=_url(port), con_pool_size=self.con_pool_size, connect_timeout=5)
            for port in selector.ports
        }

    def __getattr__(self, name):
        if name not in ("post", "retrieve", "download"):
            raise AttributeError(name)
        return getattr(self.clients[self.selector.active], name)

    def stop(self):
        for client in self.clients.values():
            client.stop()


def make_request():
    from telegram.utils.request import Request

    selector = routes()
    return RoutedRequest(selector) if selector else Request(**request_options())


def get_me(token):
    import requests

    url = f"https://api.telegram.org/bot{token}/getMe"
    proxy = proxy_url()
    if not proxy:
        return requests.get(url, timeout=10)
    with requests.Session() as session:
        session.trust_env = False
        return session.get(url, proxies={"https": proxy}, timeout=10, allow_redirects=False)
