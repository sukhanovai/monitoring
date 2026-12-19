"""Read-only local snapshot shared by the four admin interfaces."""

import logging
import sqlite3
import time
from datetime import datetime

from lib import service_runtime


def allowed(user):
    """Call only after normal channel authentication and ACL checks."""
    from core.users import ROLE_ADMIN

    return bool(user and user.get("enabled") and user.get("role") == ROLE_ADMIN)


def _age(timestamp, now):
    if type(timestamp) in (float, int) and 0 < timestamp <= now:
        return int(now - timestamp)
    return None


def _read(name):
    try:
        return service_runtime.read(name)
    except (OSError, ValueError):
        return None


def _queue_lines():
    from lib.alerts import _outbox

    if _outbox is None:
        return ["Очередь отключена"]
    try:
        stats = _outbox.backlog()
    except sqlite3.Error:
        logging.getLogger(__name__).exception("Cannot read delivery counters")
        return ["Очередь недоступна"]
    lines = []
    for channel, label in (("telegram", "Telegram"), ("matrix", "Matrix")):
        counts = stats.get(channel, {})
        waiting = counts.get("waiting", 0)
        line = f"{label} · ждут {waiting}, отправляются {counts.get('sending', 0)}"
        if counts.get("oldest") is not None:
            line += f", старейшее задание {max(0, int(time.time() - counts['oldest']))} с"
        if counts.get("quiet"):
            line += f", тихие часы {counts['quiet']}"
        lines.append(line)
    return lines


def report():
    now = time.time()
    lines = [datetime.fromtimestamp(now).strftime("Каналы · %d.%m %H:%M:%S (сервер)")]
    if service_runtime.role == "all":
        lines.append("Единый процесс, раздельных отметок нет")
    else:
        telegram_recent = False
        for role, label in (("core", "Ядро"), ("api", "API"), ("matrix", "Matrix"), ("telegram", "Telegram")):
            beat = _read(role)
            age = _age(beat.get("timestamp"), now) if isinstance(beat, dict) else None
            recent = age is not None and age < 35
            if role == "telegram":
                telegram_recent = recent
            mark = "нет отметки" if age is None else f"{age} с назад"
            if age is not None and not recent:
                mark += " (устарела)"
            lines.append(f"{label} · отметка процесса {mark}")
        cycle = _age(_read("last_cycle"), now)
        lines.append("Последний цикл · " + ("нет данных" if cycle is None else f"{cycle} с назад"))
        watchdog = _read("service_watchdog")
        if isinstance(watchdog, dict):
            age = _age(watchdog.get("timestamp"), now)
            if age is None or age >= 60:
                lines.append("⚠️ Контроль служб · нет свежих данных")
            else:
                mode = "автовосстановление" if watchdog.get("enabled") else "только наблюдение"
                lines.append(f"Контроль служб · {mode} · {age} с назад")
                states = {
                    "ok": "работает", "checking": "перепроверка", "stalled": "зависание",
                    "starting": "запуск", "restarting": "перезапуск", "failed": "ошибка",
                    "inactive": "остановлена", "deactivating": "остановка",
                }
                for role, item in watchdog.get("services", {}).items():
                    status = states.get(item.get("status"), "нет данных")
                    attempts = len(item.get("attempts", []))
                    lines.append(f"{role} · {status} · попыток за час {attempts}/2")
            recent = watchdog.get("events", [])
            if recent and now - recent[-1]["at"] < 86400:
                lines.append(recent[-1]["message"])
        route = _read("telegram_route")
        if not isinstance(route, dict):
            route = {}
        age = _age(route.get("checked_at"), now)
        if not telegram_recent or age is None or age >= 35:
            lines.append("SOCKS5 · нет свежих данных")
        else:
            port = route.get("active_port")
            selected = str(port) if type(port) is int and 0 < port <= 65535 else "неизвестен"
            lines.append(f"SOCKS5 · выбран порт {selected}, проверка {age} с назад")
            for key, name in (("primary", "Основной"), ("backup", "Резервный")):
                ok = route.get(key)
                state = "доступен" if ok is True else "недоступен" if ok is False else "нет данных"
                lines.append(f"{name} · {state}")
        from lib.tunnel_control import LABELS

        modes = {"auto": "авто", "primary": "приоритет основного", "backup": "приоритет резерва"}
        mode = _read("tunnel_mode")
        lines.append("Режим · " + modes.get(str(mode), "авто"))
        recovery = _read("tunnel_recovery")
        if isinstance(recovery, dict):
            age = _age(recovery.get("stamp"), now)
            if age is None or age >= 60:
                lines.append("Автовосстановление · нет свежих данных")
            elif recovery.get("enabled"):
                from lib.tunnel_recovery import LIMIT

                lines.append("Автовосстановление · включено")
                for key, label in (("primary", "Основной"), ("backup", "Резервный")):
                    attempts = recovery.get(key, {}).get("attempts", 0)
                    if attempts:
                        lines.append(f"{label} · попыток {attempts} из {LIMIT}")
            else:
                lines.append("Автовосстановление · выключено")
        from lib import route_stats

        try:
            lines.extend(route_stats.lines(now))
        except (OSError, sqlite3.Error, ValueError):
            lines.append("Статистика маршрутов временно недоступна")
        history = _read("route_alerts")
        if isinstance(history, dict):
            recent = [
                event["message"] for event in history.get("events", [])
                if 0 <= now - event["at"] < 86400
            ]
            if recent:
                lines.append("Последние события за сутки")
                lines.extend(recent[-3:])
        last = _read("tunnel_last")
        if isinstance(last, dict) and last.get("id") and str(last.get("action")) in LABELS:
            age = _age(last.get("time"), now)
            if age is not None:
                source = "авто · " if last.get("source") == "watchdog" else ""
                lines.append(f"№{last['id']} · {source}{LABELS[last['action']]} · {age} с назад")
                message = str(last.get("message", ""))
                if message == "Выполняется" and age > 60:
                    message = "Результат не подтверждён"
                lines.append(message)
    return "\n".join(lines + _queue_lines())
