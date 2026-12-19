"""Durable per-destination delivery. All network I/O runs outside SQLite."""

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from uuid import uuid4

log = logging.getLogger(__name__)
CHANNELS = ("telegram", "matrix")
DAY = 86400
LEASE = 300


class PermanentDeliveryError(Exception):
    """The provider rejected the destination or payload permanently."""


class AlertQueue:
    def __init__(self, path, send, allowed, clock=time.time):
        self.path = path
        self.send = send
        self.allowed = allowed
        self.clock = clock
        self.wake = {name: threading.Event() for name in CHANNELS}
        self.stop = threading.Event()
        self.workers = []
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    event TEXT PRIMARY KEY, created REAL NOT NULL, expires REAL NOT NULL,
                    body TEXT NOT NULL, server TEXT, recovered INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL REFERENCES events(event),
                    channel TEXT NOT NULL, address TEXT NOT NULL, owner INTEGER,
                    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    due REAL NOT NULL, lease TEXT, finished REAL, error TEXT,
                    UNIQUE(event, channel, address)
                );
                CREATE INDEX IF NOT EXISTS ready ON deliveries(channel,state,due);
                CREATE INDEX IF NOT EXISTS recipient ON deliveries(channel,address,state,id);
                CREATE INDEX IF NOT EXISTS terminal ON deliveries(finished);
                CREATE INDEX IF NOT EXISTS expiring ON events(expires);
                CREATE INDEX IF NOT EXISTS incidents ON events(server,recovered);
            """
            )

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def enqueue(self, body, recipients, event=None):
        if not recipients:
            return None
        event = event or uuid4().hex
        now = self.clock()
        expires = now + (6 * 3600 if body.get("report") else 7 * DAY)
        data = json.dumps(body, ensure_ascii=False)
        with self.db(True) as db:
            if not db.execute(
                "INSERT OR IGNORE INTO events(event,created,expires,body,server) VALUES(?,?,?,?,?)",
                (event, now, expires, data, body.get("server") if body.get("down") else None),
            ).rowcount:
                return event
            db.executemany(
                """INSERT INTO deliveries(event,channel,address,owner,due) VALUES(?,?,?,?,?)
                   ON CONFLICT(event,channel,address) DO NOTHING""",
                [
                    (event, channel, str(address), owner, now)
                    for channel, address, owner in recipients
                ],
            )
        for channel, _, _ in recipients:
            self.wake[channel].set()
        return event

    def recovered(self, server):
        # A recovery may be filtered out by quiet hours or the recipient's alert level.
        with self.db() as db:
            db.execute("UPDATE events SET recovered=1 WHERE server=? AND recovered=0", (server,))

    def claim(self, channel):
        now = self.clock()
        with self.db(True) as db:
            db.execute(
                """UPDATE deliveries SET state='retry',lease=NULL,error='lease'
                          WHERE channel=? AND state='sending' AND due<=?""",
                (channel, now),
            )
            db.execute(
                """UPDATE deliveries SET state='expired',finished=?
                          WHERE channel=? AND state IN ('pending','retry')
                          AND event IN (SELECT event FROM events WHERE expires<=?)""",
                (now, channel, now),
            )
            # FIFO per address. An offline room must not starve other recipients.
            head = db.execute(
                """
                SELECT d.*,e.created,e.body,e.recovered FROM deliveries d JOIN events e USING(event)
                WHERE d.channel=? AND d.state IN ('pending','retry') AND d.due<=?
                AND NOT EXISTS (SELECT 1 FROM deliveries p WHERE p.channel=d.channel
                    AND p.address=d.address AND p.id<d.id
                    AND p.state IN ('pending','retry','sending')
                    AND (p.error IS NULL OR p.error!='quiet'))
                ORDER BY d.due,d.id LIMIT 1""",
                (channel, now),
            ).fetchone()
            if head is None:
                return []
            rows = [head]
            payload = json.loads(head["body"])
            if not payload.get("report") and (
                now - head["created"] >= 60
                or ((head["attempts"] or head["recovered"]) and payload.get("server"))
            ):
                more = db.execute(
                    """
                    SELECT d.*,e.body,e.created,e.recovered FROM deliveries d JOIN events e USING(event)
                    WHERE channel=? AND address=? AND owner IS ? AND id>?
                    AND state IN ('pending','retry') ORDER BY id LIMIT 499""",
                    (channel, head["address"], head["owner"], head["id"]),
                )
                for row in more:
                    other = json.loads(row["body"])
                    if not other.get("report") and (
                        now - head["created"] >= 60 or other.get("server") == payload.get("server")
                    ):
                        rows.append(row)
            lease = uuid4().hex
            db.executemany(
                """UPDATE deliveries SET state='sending',lease=?,due=?,attempts=attempts+1
                             WHERE id=?""",
                [(lease, now + LEASE, r["id"]) for r in rows],
            )
            return [dict(r, lease=lease, body=json.loads(r["body"])) for r in rows]

    def finish(self, rows, state, error=None):
        now = self.clock()
        with self.db(True) as db:
            for row in rows:
                delay = min(300, 5 * 2 ** min(6, row["attempts"]))
                db.execute(
                    """UPDATE deliveries SET state=?,lease=NULL,error=?,due=?,finished=?
                              WHERE id=? AND lease=?""",
                    (
                        state,
                        error,
                        now + delay,
                        None if state == "retry" else now,
                        row["id"],
                        row["lease"],
                    ),
                )

    def process(self, channel):
        rows = self.claim(channel)
        if not rows:
            return False
        try:
            allowed = []
            for row in rows:
                decision = self.allowed(row)
                if decision is None:
                    self.finish([row], "retry", "quiet")
                elif decision:
                    allowed.append(row)
                else:
                    self.finish([row], "cancelled", "recipient")
            if not allowed:
                return True
            digest = len(allowed) > 1 or bool(allowed[0]["recovered"])
            body = recovery_summary(allowed) if digest else allowed[0]["body"]
            txn = f"{allowed[0]['event']}-{allowed[-1]['id']}"
            if self.send(channel, allowed[0]["address"], body, txn):
                self.finish(allowed, "summarized" if digest else "sent")
            else:
                self.finish(allowed, "retry", "delivery")
        except PermanentDeliveryError:
            self.finish(rows, "failed", "rejected")
        except Exception as exc:
            self.finish(rows, "retry", type(exc).__name__)
            log.warning("Delivery deferred: %s %s", channel, type(exc).__name__)
        return True

    def cleanup(self):
        with self.db(True) as db:
            db.execute("DELETE FROM deliveries WHERE finished<?", (self.clock() - 7 * DAY,))
            db.execute(
                "DELETE FROM events WHERE NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.event=events.event)"
            )

    def run(self, channel):
        clean_at = 0
        while not self.stop.is_set():
            self.wake[channel].clear()
            try:
                if channel == "telegram" and self.clock() >= clean_at:
                    self.cleanup()
                    clean_at = self.clock() + 3600
                if self.process(channel):
                    continue
            except Exception:
                log.exception("Queue worker %s", channel)
            self.wake[channel].wait(2)

    def start(self, channels=CHANNELS):
        for channel in channels:
            worker = threading.Thread(
                target=self.run, args=(channel,), daemon=True, name=f"alerts-{channel}"
            )
            worker.start()
            self.workers.append(worker)

    def stats(self):
        with self.db() as db:
            return {
                c: {
                    r["state"]: r["n"]
                    for r in db.execute(
                        "SELECT state,count(*) AS n FROM deliveries WHERE channel=? GROUP BY state",
                        (c,),
                    )
                }
                for c in CHANNELS
            }

    def backlog(self):
        """One snapshot of unfinished work. Never count delay alerts as a new incident."""
        with self.db() as db:
            return {
                row["channel"]: dict(row)
                for row in db.execute(
                    """SELECT channel,
                        sum(quiet) AS quiet,
                        sum(state!='sending' AND NOT quiet) AS waiting,
                        sum(state='sending' AND NOT quiet) AS sending,
                        min(CASE WHEN NOT quiet THEN created END) AS oldest,
                        min(CASE WHEN NOT quiet AND NOT coalesce(json_extract(body,'$.delay_alert'),0)
                                 THEN id END) AS head
                    FROM (SELECT d.channel,d.id,d.state,e.created,e.body,
                          coalesce(d.error='quiet',0) AS quiet
                          FROM deliveries d JOIN events e USING(event)
                          WHERE d.finished IS NULL)
                    GROUP BY channel"""
                )
            }

    def oldest_pending_seconds(self):
        with self.db() as db:
            return {
                r["channel"]: max(0, int(self.clock() - r["oldest"]))
                for r in db.execute(
                    """SELECT channel,min(created) AS oldest FROM deliveries
                    JOIN events USING(event) WHERE finished IS NULL GROUP BY channel"""
                )
            }

    def acknowledged(self, events):
        if not events:
            return set()
        marks = ",".join("?" for _ in events)
        with self.db() as db:
            return {
                r[0]
                for r in db.execute(
                    f"SELECT DISTINCT event FROM deliveries WHERE state IN ('sent','summarized') AND event IN ({marks})",
                    tuple(events),
                )
            }

    def history(self, owner, before, limit=50, channel=None, address=None):
        with self.db() as db:
            rows = db.execute(
                """SELECT id,channel,state,attempts,created,finished,body
                 FROM deliveries JOIN events USING(event)
                 WHERE owner IS ? AND id<? AND (? IS NULL OR (channel=? AND address=?))
                 ORDER BY id DESC LIMIT ?""",
                (owner, before, channel, channel, address, limit),
            )
            return [dict(r, body=json.loads(r["body"])["message"]) for r in rows]


def recovery_summary(rows):
    states = {}
    other = {}
    for row in rows:
        body = row["body"]
        if body.get("server"):
            states[body["server"]] = {**body, "down": body["down"] and not row["recovered"]}
        else:
            other[body["message"]] = body
    active = [b["message"] for b in states.values() if b["down"]]
    restored = [server for server, b in states.items() if not b["down"]]
    lines = [
        f"📬 Пропущено уведомлений: {len(rows)}",
        f"По последним событиям недоступно: {len(active)}, восстановлено: {len(states)-len(active)}",
    ]
    for text in active + [f"✅ {ip}" for ip in restored] + list(other):
        line = text.split("\n", 1)[0][:220]
        if sum(map(len, lines)) + len(line) > 3400:
            lines.append("Остальные события сохранены в истории.")
            break
        lines.append(line)
    command = "/history" if rows[0]["channel"] == "telegram" else "!history"
    lines.append(f"История событий — {command}")
    return {"message": "\n".join(lines), "level": "info"}
