"""Local service supervisor, independent of all four application loops."""

import http.client
import ipaddress
import json
import logging
import os
import socket
import subprocess
import time
from datetime import datetime
from uuid import uuid4

from lib import service_runtime as runtime

KEY = "service_watchdog"
NAMES = {"core": "Ядро", "matrix": "Matrix", "api": "API", "telegram": "Telegram"}
UNITS = {name: f"comdone-{name}.service" for name in NAMES}
GRACE = 120
CONFIRM = 60
COOLDOWN = 900
LIMIT = 2
log = logging.getLogger(__name__)


def unit_status(role):
    output = subprocess.run(
        [
            "/usr/bin/systemctl",
            "show",
            UNITS[role],
            "-p",
            "ActiveState",
            "-p",
            "MainPID",
            "-p",
            "ActiveEnterTimestampMonotonic",
            "-p",
            "InvocationID",
        ],
        capture_output=True,
        text=True,
        timeout=4,
        check=True,
    ).stdout
    fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    return (
        fields["ActiveState"],
        int(fields["MainPID"]),
        int(fields["ActiveEnterTimestampMonotonic"]) / 1_000_000,
        fields["InvocationID"],
    )


def api_health(pid):
    endpoint = runtime.read("api_endpoint", {})
    if endpoint.get("pid") != pid:
        return "нет адреса API для текущего процесса"
    host = endpoint["host"]
    if host in ("0.0.0.0", "localhost"):
        host = "127.0.0.1"
    if host == "::":
        host = "::1"
    address = ipaddress.ip_address(host)
    # Never probe a remote server or follow redirects. An unavailable local
    # interface is not evidence that the Flask worker has stopped.
    with socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET) as sock:
        sock.bind((str(address), 0))
    conn = http.client.HTTPConnection(str(address), int(endpoint["port"]), timeout=3)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        if response.status == 200 and json.loads(response.read(4096)).get("status") == "healthy":
            return ""
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return "локальный /health не отвечает"


def problem(role, pid, started, now):
    beat = runtime.read(role, {})
    if beat.get("pid") != pid or not -5 <= now - beat.get("monotonic", -1000) < 45:
        return "нет свежей отметки процесса"
    marks = beat.get("progress", {})
    if role == "api":
        return api_health(pid)
    if role == "core" and now - marks.get("cycle", started) >= 600:
        return "основной цикл не продвигается"
    if role == "matrix" and now - marks.get("event_loop", started) >= 90:
        return "цикл событий не отвечает"
    if role == "telegram":
        if now - marks.get("dispatcher", started) >= 300:
            return "обработчик команд не отвечает"
        if now - marks.get("polling", started) >= 180:
            route = runtime.read("telegram_route", {})
            selected = route.get("selected")
            if (
                selected in ("primary", "backup")
                and route.get(selected) is True
                and (0 <= time.time() - route.get("checked_at", 0) < 35)
            ):
                return "опрос остановился при доступном маршруте"
    return ""


def notify(state, role, message, now, *, delay=False):
    event = {
        "id": uuid4().hex,
        "at": int(now),
        "level": "critical",
        "kind": "service",
        "message": f"{NAMES[role]} · {datetime.fromtimestamp(now):%d.%m %H:%M} · {message}",
    }
    if delay:
        event["delayed_channel"] = role
    log.warning("%s", event["message"])
    state["events"] = (state.get("events", []) + [event])[-64:]
    state["pending"] = (state.get("pending", []) + [event])[-64:]


def publish(event):
    from core.users import user_registry
    from lib import alerts

    recipients = []
    for target in user_registry.delivery_targets("critical", "system", force=True):
        user = target["user"]
        if user["role"] != "admin":
            continue
        recipients.extend(
            ("telegram", chat, user["id"]) for chat in target["telegram"] if str(chat).isdecimal()
        )
        recipients.extend(
            ("matrix", room, user["id"])
            for room in target["matrix"]
            if room.startswith("!") and alerts._matrix_homeserver
        )
    delayed = event.get("delayed_channel")
    recipients = [target for target in recipients if target[0] != delayed]
    if recipients:
        alerts._outbox.enqueue(
            dict(
                service_alert=True,
                delay_alert=bool(delayed),
                message=event["message"],
                level="critical",
                homeserver=alerts._matrix_homeserver,
                category="system",
                force=False,
                menu=False,
            ),
            recipients,
            event=event["id"],
        )


def check(state, role, now, mono):
    unit = unit_status(role)
    active, pid, started, invocation = unit
    item = state.setdefault("services", {}).setdefault(role, {})
    attempts = [t for t in item.get("attempts", []) if now - t < 3600]
    item["attempts"] = attempts
    if item.get("invocation") != invocation:
        item.pop("since", None)
        item.pop("last_bad", None)
        item["invocation"] = invocation
    if active != "active" or not pid or not invocation or started <= 0 or mono - started < GRACE:
        item["status"] = active if active != "active" else "starting"
        item.pop("since", None)
        if active == "failed" and not item.get("incident"):
            item["incident"] = True
            notify(state, role, "служба завершилась с ошибкой. Проверьте systemd", now)
        return
    reason = problem(role, pid, started, mono)
    if not reason:
        item.pop("since", None)
        if item.get("incident") and role != "api":
            required = {
                "core": ("cycle",),
                "matrix": ("event_loop",),
                "telegram": ("dispatcher", "polling"),
            }
            beat = runtime.read(role, {})
            marks = beat.get("progress", {})
            if beat.get("pid") != pid or any(
                marks.get(key, 0) <= item.get("last_bad", started) for key in required[role]
            ):
                item["status"] = "checking"
                return
        item["status"] = "ok"
        if item.pop("incident", False):
            notify(state, role, "работа восстановлена", now)
        return
    if item.get("reason") != reason or mono - item.get("last_bad", mono) > 50:
        item["since"] = mono
    item.update(reason=reason, last_bad=mono, status="checking")
    if mono - item.setdefault("since", mono) < CONFIRM:
        return
    item["status"] = "stalled"
    if not item.get("incident"):
        item["incident"] = True
        notify(state, role, reason, now)
    if (
        not state["enabled"]
        or len(attempts) >= LIMIT
        or (attempts and now - attempts[-1] < COOLDOWN)
    ):
        return
    if now - state.get("last_attempt", -GRACE) < GRACE:
        return
    if unit_status(role) != unit or problem(role, pid, started, time.monotonic()) != reason:
        return
    attempts.append(now)
    state["last_attempt"] = now
    item["status"] = "restarting"
    notify(state, role, f"попытка перезапуска {len(attempts)} из {LIMIT} за час", now)
    runtime.write(KEY, state)
    try:
        subprocess.run(
            ["/usr/bin/systemctl", "--no-block", "try-restart", UNITS[role]],
            timeout=5,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        notify(state, role, "systemd не подтвердил запрос перезапуска", now)


def check_delivery(state, queue, now, mono):
    snapshot = queue.backlog()
    for channel in ("telegram", "matrix"):
        head = snapshot.get(channel, {}).get("head")
        item = state.setdefault("delivery", {}).setdefault(channel, {})
        if head is None:
            if item.get("incident"):
                notify(state, channel, "очередь без задержанных заданий", now, delay=True)
            item.clear()
            continue
        # A long pause in observations or a new oldest job starts a fresh window.
        if item.get("head") != head or not 0 <= mono - item["last"] <= 60:
            item.update(head=head, since=mono)
        item["last"] = mono
        if not item.get("incident") and mono - item["since"] >= 600:
            item["incident"] = True
            notify(state, channel, "задание в очереди не завершено за 10 минут", now, delay=True)


def tick():
    from lib import alerts

    state = runtime.read(KEY, {})
    state["enabled"] = os.getenv("COMDONE_SERVICE_RECOVERY") == "1"
    for role in NAMES:
        try:
            check(state, role, time.time(), time.monotonic())
        except Exception:
            log.exception("Cannot verify %s, skipping recovery", role)
            item = state.setdefault("services", {}).setdefault(role, {})
            item["status"] = "unknown"
            item.pop("since", None)
    try:
        check_delivery(state, alerts._outbox, time.time(), time.monotonic())
    except Exception:
        log.exception("Cannot verify delivery delays")
    state["timestamp"] = time.time()
    runtime.write(KEY, state)
    while state.get("pending"):
        event = state["pending"][0]
        if time.time() - event["at"] < 86400:
            publish(event)
        state["pending"].pop(0)
        runtime.write(KEY, state)


def main():
    from config import db_settings, settings
    from lib import alerts

    runtime.activate("watchdog", settings.DATA_DIR)
    alerts.init_matrix_bot(db_settings.MATRIX_HOMESERVER, "", db_settings.MATRIX_ROOM_ID)
    alerts.start_delivery_queue()
    while True:
        try:
            tick()
        except Exception:
            log.exception("Service supervisor iteration failed")
        time.sleep(15)


if __name__ == "__main__":
    main()
