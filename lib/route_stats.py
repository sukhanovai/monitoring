"""Rolling statistics for Telegram HTTPS probes. Only the core writes."""

import sqlite3
import time
from contextlib import closing
from datetime import datetime

from lib import service_runtime

DAY = 86400
PERIODS = (1, 7, 30)
LABELS = {"primary": "Основной", "backup": "Резервный"}
DB = "route_stats.db"


def record(probe, down, recovery_starts):
    """Extend contiguous observations. Backdate confirmed changes to their first probe."""
    stamp = probe["checked_at"]
    path = service_runtime.runtime_file(DB)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS spans (
            route TEXT, start REAL, end REAL, failed INTEGER, incident REAL,
            PRIMARY KEY(route,start))""")
        db.execute("""CREATE TABLE IF NOT EXISTS switches (
            stamp REAL PRIMARY KEY, target TEXT, manual INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS latest (
            id INTEGER PRIMARY KEY, stamp REAL, selected TEXT)""")
        last = db.execute("SELECT stamp,selected FROM latest WHERE id=1").fetchone()
        if last and stamp <= last[0]:
            return
        continuous = last is not None and stamp - last[0] < 60
        selected = probe["selected"]
        if continuous and last[1] != selected:
            db.execute(
                "INSERT INTO switches VALUES(?,?,?)",
                (stamp, selected, int(probe.get("mode") == selected)),
            )
        db.execute("INSERT OR REPLACE INTO latest VALUES(1,?,?)", (stamp, selected))
        for key in LABELS:
            failed = int(key in down)
            row = db.execute(
                "SELECT start,failed FROM spans WHERE route=? ORDER BY start DESC LIMIT 1",
                (key,),
            ).fetchone()
            start = stamp
            if continuous and row:
                if row[1] == failed:
                    db.execute(
                        "UPDATE spans SET end=? WHERE route=? AND start=?", (stamp, key, row[0])
                    )
                    continue
                start = max(row[0], down.get(key, recovery_starts.get(key, stamp)))
                db.execute("UPDATE spans SET end=? WHERE route=? AND start=?", (start, key, row[0]))
            db.execute(
                "INSERT OR REPLACE INTO spans VALUES(?,?,?,?,?)",
                (key, start, stamp, failed, down.get(key)),
            )
        if not last or int(stamp // 3600) != int(last[0] // 3600):
            db.execute("DELETE FROM spans WHERE end<?", (stamp - 30 * DAY,))
            db.execute("DELETE FROM switches WHERE stamp<?", (stamp - 30 * DAY,))


def summary(now):
    path = service_runtime.runtime_file(DB)
    if not path.exists():
        return [], []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db, db:
        db.execute("BEGIN")
        periods = []
        for days in PERIODS:
            cutoff = now - days * DAY
            routes = {}
            for name, total, downtime, outages in db.execute(
                """SELECT route, sum(duration), sum(duration*failed), count(DISTINCT incident)
                   FROM (SELECT route, failed, incident, min(end,?)-max(start,?) AS duration
                         FROM spans WHERE end>? AND start<?)
                   WHERE duration>0 GROUP BY route""",
                (now, cutoff, cutoff, now),
            ):
                routes[name] = (total, downtime, outages)
            count = db.execute(
                "SELECT count(*) FROM switches WHERE stamp>? AND stamp<=?", (cutoff, now)
            ).fetchone()[0]
            periods.append((days, routes, count))
        recent = db.execute(
            """SELECT stamp,target,manual FROM switches WHERE stamp>? AND stamp<=?
               ORDER BY stamp DESC LIMIT 5""",
            (now - 30 * DAY, now),
        ).fetchall()
    return periods, recent


def _switch_text(row):
    stamp, target, manual = row
    date = datetime.fromtimestamp(stamp).strftime("%d.%m %H:%M:%S")
    return f"{date} → {LABELS[target]} · {'вручную' if manual else 'авто'}"


def history(cursor="", command=None):
    """Fetch older switches by timestamp, without shifting pages on new probes."""
    now = time.time()
    if cursor and (not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 16):
        return "Некорректная граница истории.", None
    before = min(now + 1, int(cursor) / 1000) if cursor else now + 1
    rows = []
    try:
        path = service_runtime.runtime_file(DB)
        if path.exists():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                rows = db.execute(
                    """SELECT stamp,target,manual FROM switches WHERE stamp>? AND stamp<?
                       ORDER BY stamp DESC LIMIT 21""",
                    (now - 30 * DAY, before),
                ).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return "История временно недоступна.", None
    if not rows:
        return "За этот период переключений нет.", None
    result = ["Переключения за 30 дней · время сервера"]
    result.extend(_switch_text(row) for row in rows[:20])
    next_cursor = str(int(rows[19][0] * 1000)) if len(rows) > 20 else None
    if command and next_cursor:
        result.append(f"Ранее → {command} history {next_cursor}")
    return "\n".join(result), next_cursor


def lines(now):
    from lib.route_alerts import _duration

    periods, recent = summary(now)
    if not any(routes for _, routes, _ in periods):
        return ["Статистика маршрутов · пока нет измерений"]
    result = ["Доступность Telegram по результатам проверок"]
    for days, routes, count in periods:
        if not routes:
            result.append(f"{days} сут. · нет измерений")
            continue
        duration = routes.get("primary", (0,))[0]
        result.append(f"{days} сут. · наблюдение {_duration(duration)} · переключений {count}")
        for name, (total, downtime, outages) in routes.items():
            rate = 100 * (total - downtime) / total
            result.append(
                f"{LABELS[name]} {rate:.2f}% · сбоев {outages} · простой {_duration(downtime)}"
            )
    if recent:
        result.append("Последние переключения")
        result.extend(_switch_text(row) for row in recent)
    return result
