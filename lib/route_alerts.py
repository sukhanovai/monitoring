"""Observe Telegram probes from the core without making network calls."""

import logging
import threading
import time
from datetime import datetime
from uuid import uuid4

from lib import service_runtime as runtime

log = logging.getLogger(__name__)
KEY = "route_alerts"
NAMES = {"primary": "Основной", "backup": "Резервный"}
MAX_AGE = 86400


def _duration(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return (
        (f"{hours} ч " if hours else "") + (f"{minutes} мин " if minutes else "") + f"{seconds} с"
    )


def _changes(state, probe, now):
    """Consume each distinct sample once. Persist streaks across core restarts."""
    stamp = probe.get("checked_at", 0)
    fresh = (
        0 <= now - stamp < 60
        and probe.get("selected") in NAMES
        and all(type(probe.get(key)) is bool for key in NAMES)
    )
    if not fresh:
        if state.get("stamp") and now - state["stamp"] >= 60 and not state.get("stale"):
            state["stale"] = True
            state["streak"] = {}
            return ["⚠️ Нет свежих проверок маршрутов Telegram более минуты. Состояние неизвестно"]
        return []
    if stamp <= state.get("stamp", 0):
        return []
    if stamp - state.get("stamp", stamp) >= 60:
        state["streak"] = {}
    state["stamp"] = stamp
    lines = []
    if state.pop("stale", False):
        lines.append("Проверки маршрутов возобновились")
    down = state.setdefault("down", {})
    streak = state.setdefault("streak", {})
    selected = probe["selected"]
    previous = state.get("selected")
    for key, name in NAMES.items():
        if probe[key] == (key not in down):
            streak.pop(key, None)
            continue
        attempt = streak.setdefault(key, {"start": stamp, "count": 0})
        attempt["count"] += 1
        if attempt["count"] < 3:
            continue
        streak.pop(key)
        if not probe[key]:
            down[key] = attempt["start"]
            lines.append(f"🔴 {name} выход недоступен")
        else:
            elapsed = _duration(attempt["start"] - down.pop(key))
            lines.append(f"🟢 {name} выход восстановлен, сбой длился {elapsed}")
    if previous and selected != previous and probe[selected]:
        mode = probe.get("mode", "auto")
        reason = "по выбору администратора" if mode == selected else "автоматически"
        lines.append(f"Telegram переключён на {NAMES[selected].lower()} выход {reason}")
    if not previous and selected == "backup":
        lines.append("Telegram использует резервный выход")
    state["selected"] = selected
    if lines:
        if len(down) == 2 and not any(probe[key] for key in NAMES):
            lines.append("Оба выхода недоступны")
        elif probe[selected] and previous == selected:
            lines.append(f"Telegram использует {NAMES[selected].lower()} выход")
    return lines


def _publish(event):
    from core.users import user_registry
    from lib import alerts

    recipients = []
    for target in user_registry.delivery_targets(event["level"], "system", force=True):
        user = target["user"]
        if user["role"] == "admin":
            recipients.extend(
                ("matrix", room, user["id"]) for room in target["matrix"] if room.startswith("!")
            )
    if recipients and alerts._matrix_homeserver:
        alerts._outbox.enqueue(
            dict(
                route_alert=True,
                message=event["message"],
                level=event["level"],
                homeserver=alerts._matrix_homeserver,
                category="system",
                force=False,
                menu=True,
            ),
            recipients,
            event=event["id"],
        )


def observe(now):
    state = runtime.read(KEY, {})
    probe = runtime.read("telegram_route", {})
    if not state and not probe.get("selected"):
        return
    before = state.get("stamp")
    recovery_starts = {key: attempt["start"] for key, attempt in state.get("streak", {}).items()}
    was_critical = len(state.get("down", {})) == 2
    lines = _changes(state, probe, now)
    if before != state.get("stamp"):
        from lib import route_stats

        try:
            route_stats.record(probe, state["down"], recovery_starts)
        except Exception:
            log.exception("Failed to persist route statistics")
    if lines:
        stamp = datetime.fromtimestamp(now).strftime("%d.%m %H:%M")
        event = {
            "id": uuid4().hex,
            "at": int(now),
            "level": "critical" if was_critical or len(state.get("down", {})) == 2 else "warning",
            "message": f"Telegram · {stamp} · " + ". ".join(lines),
        }
        history = [e for e in state.get("events", []) if now - e["at"] < MAX_AGE]
        state["events"] = history[-63:] + [event]
        # Commit mobile history first. A blocked Matrix queue must not stall observation.
        state["pending"] = (state.get("pending", []) + [event])[-64:]
    if lines or before != state.get("stamp"):
        runtime.write(KEY, state)
    while state.get("pending"):
        event = state["pending"][0]
        if now - event["at"] < MAX_AGE:
            # A crash between the stores replays the same unique queue event ID.
            _publish(event)
        state["pending"].pop(0)
        runtime.write(KEY, state)


def mobile_events(actor):
    from core.users import user_registry
    from lib import alerts

    if not actor or actor.get("role") != "admin" or not actor.get("enabled"):
        return []
    now = time.time()
    levels = {
        level
        for level in ("critical", "warning")
        if alerts.should_send_alert(level, False)
        and user_registry.wants_alert(actor["id"], level, "system", False)
    }
    events = []
    for key in (KEY, "service_watchdog"):
        try:
            events.extend(
                event for event in runtime.read(key, {}).get("events", [])
                if 0 <= now - event["at"] < MAX_AGE and event["level"] in levels
            )
        except (ValueError, OSError):
            log.exception("Cannot read %s events", key)
    return sorted(events, key=lambda event: event["at"])


def start_observer():
    def watch():
        while True:
            try:
                observe(time.time())
            except Exception:
                log.exception("Telegram route observer failed")
            time.sleep(4)

    threading.Thread(target=watch, name="route-observer", daemon=True).start()
