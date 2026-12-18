"""Local coordination for independent ComDone processes sharing one data directory."""

import json
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import IO, Any

ROLES = ("core", "telegram", "matrix", "api")
role = "all"
_directory: Path | None = None
_locks: list[IO[bytes]] = []
_progress: dict[str, float] = {}


def activate(name: str, data: Path) -> None:
    global role, _directory
    if name not in ("all", "watchdog", *ROLES):
        raise ValueError(name)
    directory = data / "runtime"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform == "linux":
        import fcntl

        # A legacy instance owns all four roles. The kernel releases locks on exit.
        acquired = []
        try:
            for item in ROLES if name == "all" else (name,):
                handle = (directory / f"{item}.lock").open("ab")
                acquired.append(handle)
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            for handle in acquired:
                handle.close()
            raise
        _locks.extend(acquired)
    role = name
    _progress.clear()
    _directory = directory if name != "all" else None


def runtime_file(name: str) -> Path:
    if _directory is None:
        raise ValueError("Split services required")
    return _directory / name


def read(key: str, default: Any = None) -> Any:
    if _directory is None:
        return default
    try:
        return json.loads((_directory / f"{key}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write(key: str, value: Any) -> None:
    if _directory is None:
        return
    encoded = json.dumps(value, ensure_ascii=False).encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=_directory, delete=False) as temp:
        path = Path(temp.name)
        temp.write(encoded)
    try:
        path.replace(_directory / f"{key}.json")
    finally:
        path.unlink(missing_ok=True)


def progress(name: str, sleep_seconds: float = 0) -> None:
    """Only the monitored loop advances its own deadline, including intentional sleeps."""
    if role != "all":
        _progress[name] = time.monotonic() + max(0, sleep_seconds)


def heartbeat() -> None:
    if role == "all":
        return

    def update() -> None:
        while True:
            try:
                write(role, {
                    "pid": os.getpid(), "timestamp": time.time(),
                    "monotonic": time.monotonic(), "progress": _progress.copy(),
                })
            except OSError:
                logging.getLogger(__name__).exception("Failed to publish process status")
            time.sleep(10)

    threading.Thread(target=update, name="service-heartbeat", daemon=True).start()


def status() -> dict[str, Any]:
    if role == "all":
        return {"mode": "all"}
    result = {}
    for service in ROLES:
        beat = read(service, {})
        result[service] = {**beat, "recent": 0 <= time.time() - beat.get("timestamp", 0) < 35}
    return {"mode": "split", "processes": result, "last_cycle": read("last_cycle")}
