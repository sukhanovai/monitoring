"""Local control of the two dedicated Telegram tunnels."""

import logging
import os
import subprocess
import time
import uuid
from contextlib import contextmanager

from lib import channel_diagnostics, service_runtime

log = logging.getLogger(__name__)
UNITS = {
    "restart_primary": "comdone-tunnel@primary.service",
    "restart_backup": "comdone-tunnel@backup.service",
}
LABELS = {
    "check": "Проверить оба выхода",
    "primary": "Выбрать основной",
    "backup": "Выбрать резервный",
    "auto": "Вернуть автоматику",
    "restart_primary": "Перезапустить основной",
    "restart_backup": "Перезапустить резервный",
}
ICONS = dict(zip(("🔎", "🟢", "🔵", "🔄", "1️⃣", "2️⃣"), LABELS))


def matrix_actor(room_id, sender):
    from core.users import CHANNEL_MATRIX, user_registry

    if not sender or not sender.startswith("@"):
        return None
    actor = user_registry.resolve_user(CHANNEL_MATRIX, sender)
    if actor is None and sender == os.getenv("COMDONE_MATRIX_TUNNEL_ADMIN"):
        actor = user_registry.resolve_user(CHANNEL_MATRIX, room_id)
    return actor


def _apply(action, *, automatic=False):
    from lib.telegram_transport import _probe, routes

    selector = routes()
    if selector is None or set(selector.ports) & {1080, 1081}:
        return False, "Не настроены два выделенных выхода."
    primary, backup = selector.ports
    if action in UNITS:
        subprocess.run(
            ["/usr/bin/systemctl", "try-restart" if automatic else "restart", UNITS[action]],
            check=True,
            timeout=12,
            capture_output=True,
        )
        port = primary if action == "restart_primary" else backup
        time.sleep(1)
        if not _probe(port):
            return False, "Служба перезапущена, доступ к Telegram пока не подтверждён."
        return True, "Туннель перезапущен, Telegram доступен."
    if action == "check":
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_probe, selector.ports))
        labels = ["доступен" if ok else "недоступен" for ok in results]
        return True, f"Основной {labels[0]}, резервный {labels[1]}."
    if action in ("primary", "backup") and not _probe(primary if action == "primary" else backup):
        return False, "Выход недоступен. Настройки сохранены без изменений."
    if action not in ("primary", "backup", "auto"):
        raise ValueError("Invalid mode")
    service_runtime.write("tunnel_mode", action)
    return True, "Режим сохранён. Telegram применит его при следующей проверке."


@contextmanager
def operation_lock():
    import fcntl

    with service_runtime.runtime_file("tunnel.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def execute(action, actor, source):
    if not channel_diagnostics.allowed(actor):
        log.warning("Tunnel control denied source=%s", source)
        return 403, "Требуется личная привязка администратора."
    if action not in LABELS:
        return 400, "Неизвестная команда туннеля."
    if service_runtime.role not in ("matrix", "telegram", "api"):
        return 503, "Требуется запуск раздельных служб."
    try:
        with operation_lock():
            return _execute_locked(action, actor["id"], source)
    except BlockingIOError:
        return 409, "Другая операция ещё выполняется."
    except (ImportError, OSError, ValueError, TypeError, KeyError):
        log.exception("Tunnel control unavailable")
        return 503, "Управление туннелями временно недоступно."


def _execute_locked(action, user_id, source):
    now = time.time()
    key = "restart" if action in UNITS else "check" if action == "check" else "mode"
    cooldown = {"restart": 60, "check": 5, "mode": 10}[key]
    stamp = "tunnel_limit_" + key
    elapsed = now - service_runtime.read(stamp, 0)
    if 0 <= elapsed < cooldown:
        return 429, f"Повторите через {int(cooldown - elapsed) + 1} с."
    service_runtime.write(stamp, now)
    op = uuid.uuid4().hex[:10]
    entry = {
        "id": op,
        "action": action,
        "time": int(now),
        "message": "Выполняется",
        "source": source,
    }
    service_runtime.write("tunnel_last", entry)
    log.info("Tunnel op=%s source=%s admin=%s action=%s", op, source, user_id, action)
    try:
        ok, message = _apply(action, automatic=True) if source == "watchdog" else _apply(action)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.error("Tunnel op=%s failed type=%s", op, type(exc).__name__)
        ok, message = False, "Операция не подтверждена. Проверьте состояние каналов."
    service_runtime.write("tunnel_last", {**entry, "message": message})
    log.info("Tunnel op=%s ok=%s result=%s", op, ok, message)
    return (200 if ok else 503), f"№{op} · {message}"
