"""Rate-limited recovery for live but unresponsive SSH tunnels."""

import logging
import os
import subprocess
import time

from lib import service_runtime as runtime, tunnel_control

KEY = "tunnel_recovery"
WAIT = 120
COOLDOWN = 900
LIMIT = 2
ROUTES = ("primary", "backup")
log = logging.getLogger(__name__)


def _running(unit):
    """Leave a stopped unit or a recent systemd restart alone."""
    status = subprocess.run(
        [
            "/usr/bin/systemctl",
            "show",
            unit,
            "-p",
            "ActiveState",
            "-p",
            "ActiveEnterTimestampMonotonic",
        ],
        text=True,
        capture_output=True,
        timeout=3,
        check=True,
    )
    fields = dict(line.split("=", 1) for line in status.stdout.splitlines() if "=" in line)
    entered = int(fields.get("ActiveEnterTimestampMonotonic", "0")) / 1_000_000
    return (
        fields.get("ActiveState") == "active" and entered > 0 and time.monotonic() - entered >= WAIT
    )


def _candidate(state, probe, now):
    if now - state.get("last_attempt", -COOLDOWN) < COOLDOWN:
        return None
    for key in ROUTES:
        other = "backup" if key == "primary" else "primary"
        item = state[key]
        if probe[key] or item.get("attempts", 0) >= LIMIT:
            continue
        if now - item["since"] < WAIT or item["failures"] < 3:
            continue
        if probe[other] and probe["selected"] == other:
            return key
    return None


def _restart(state, probe, key):
    from lib.telegram_transport import _probe, routes

    selector = routes()
    if not selector or selector.ports != (1082, 1083):
        return
    action = "restart_" + key
    index = ROUTES.index(key)
    with tunnel_control.operation_lock():
        now = time.time()
        if now - runtime.read("tunnel_limit_restart", -WAIT) < WAIT:
            return
        if not _running(tunnel_control.UNITS[action]):
            return
        if _probe(selector.ports[index]) or not _probe(selector.ports[1 - index]):
            return
        now = time.time()
        if not 0 <= now - probe["checked_at"] < 35:
            return
        if selector.active != selector.ports[1 - index]:
            return
        # Reserve before calling systemd so a crash cannot reset the retry budget.
        state["last_attempt"] = now
        item = state[key]
        item["attempts"] = item.get("attempts", 0) + 1
        runtime.write(KEY, state)
        code, message = tunnel_control._execute_locked(action, None, "watchdog")
        log.warning(
            "Tunnel recovery %s attempt=%s status=%s %s", key, item["attempts"], code, message
        )


def observe(probe):
    if runtime.role != "telegram":
        return
    enabled = os.getenv("COMDONE_TUNNEL_RECOVERY") == "1"
    state = runtime.read(KEY, {})
    stamp = probe["checked_at"]
    now = time.time()
    previous = state.get("stamp", 0)
    if stamp <= previous or not 0 <= now - stamp < 35:
        return
    state.update(stamp=stamp, enabled=enabled)
    for key in ROUTES:
        item = state.setdefault(key, {})
        if stamp - previous >= 60 or not enabled:
            item.pop("since", None)
            item["failures"] = item["good"] = 0
        if probe[key]:
            item.pop("since", None)
            item["failures"] = 0
            item["good"] = min(3, item.get("good", 0) + 1)
            if item["good"] >= 3:
                item["attempts"] = 0
        else:
            item["good"] = 0
            item.setdefault("since", stamp)
            item["failures"] = item.get("failures", 0) + 1
    runtime.write(KEY, state)
    key = _candidate(state, probe, now) if enabled else None
    if key:
        try:
            _restart(state, probe, key)
        except BlockingIOError:
            pass
