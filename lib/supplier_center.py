"""Cross-process progress and one-shot retries for supplier downloads."""

import hashlib
import json
import logging
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

from config.settings import DATA_DIR

log = logging.getLogger(__name__)
current_run = ContextVar("current_run", default=None)
PAGE = 7
TTL = 300


@contextmanager
def database():
    with closing(sqlite3.connect(DATA_DIR / "supplier_center.db")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY,body TEXT NOT NULL)")
        yield db


def get(db, key):
    row = db.execute("SELECT body FROM state WHERE name=?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, json.dumps(value)))


@contextmanager
def run_lock(timeout):
    # A separate database keeps the progress page readable during a long fetch.
    with closing(sqlite3.connect(DATA_DIR / "supplier_fetch_lock.db", timeout=timeout)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
            yield False
        else:
            yield True


def snapshot():
    with database() as db:
        state = get(db, "run")
        pending = get(db, "pending")
    if state.get("active"):
        with run_lock(0) as free:
            if free:
                state.update(active=False, phase="Прервано")
    if pending and time.time() - pending["created"] > TTL:
        pending = {}
    return state, pending


def publish(state, **changes):
    state.update(changes)
    try:
        with database() as db:
            put(db, "run", state)
    except sqlite3.Error:
        log.exception("Could not publish supplier progress")


def fingerprint(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()


def source_by_id(cfg, key):
    sources = [s for s in cfg["download"]["sources"] if s.get("id") == key]
    if not key or len(sources) != 1 or not sources[0].get("enabled", True):
        raise ValueError("Источник отсутствует, выключен или ID неоднозначен.")
    return sources[0]


def check_retry(cfg, key, stamp):
    from extensions.supplier_stock_files import SUPPLIER_STOCK_EXTENSION_ID, extension_manager

    if not extension_manager.is_extension_enabled(SUPPLIER_STOCK_EXTENSION_ID):
        raise ValueError("Расширение остатков выключено.")
    if fingerprint(cfg) != stamp:
        raise ValueError("Настройки изменились. Обновите карточку.")
    return source_by_id(cfg, key)


def enqueue(cfg, key, stamp, actor):
    check_retry(cfg, key, stamp)
    with run_lock(0) as free:
        if not free:
            raise ValueError("Сбор уже идёт. Дождитесь его окончания.")
        with database() as db:
            current = get(db, "pending")
            if current and time.time() - current["created"] <= TTL:
                raise ValueError("Уже есть запрос на повтор. Обновите центр.")
            put(db, "pending", dict(key=key, stamp=stamp, actor=actor, created=time.time()))
    log.info("Admin %s requested supplier retry %s", actor, key)


def execute(fetch, *, retry=False):
    from extensions.supplier_stock_files import get_supplier_stock_config

    if retry:
        with database() as db:
            if not get(db, "pending"):
                return
    with run_lock(0 if retry else 600) as free:
        if not free:
            if retry:
                return
            raise TimeoutError("Не удалось дождаться предыдущего сбора остатков")
        cfg = get_supplier_stock_config()
        sources = cfg["download"]["sources"]
        if not retry:
            # A full collection already includes any waiting single-source request.
            with database() as db:
                db.execute("DELETE FROM state WHERE name='pending'")
        else:
            with database() as db:
                job = get(db, "pending")
                if not job:
                    return
                db.execute("DELETE FROM state WHERE name='pending'")
            key = job["key"]
            try:
                if time.time() - job["created"] > TTL:
                    raise ValueError("Запрос на повтор устарел")
                sources = [check_retry(cfg, key, job["stamp"])]
            except ValueError as exc:
                publish({}, active=False, phase=str(exc), key=key)
                return
            log.info("Starting supplier retry %s by admin %s", key, job["actor"])
        state = dict(
            active=True,
            phase="Подготовка",
            started=datetime.now().isoformat(timespec="seconds"),
            total=sum(bool(s.get("enabled", True)) for s in sources),
            done=0,
            errors=0,
            retry=retry,
        )
        publish(state)
        token = current_run.set(state)
        try:
            result = fetch(cfg, sources, state)
        except Exception:
            publish(state, active=False, phase="Сбор прерван с ошибкой")
            raise
        finally:
            current_run.reset(token)
        publish(
            state,
            active=False,
            phase="Завершено",
            ended=datetime.now().isoformat(timespec="seconds"),
        )
        return result


def history(cfg):
    from extensions.supplier_stock_files import summarize_supplier_stock_entry

    path = Path(cfg["download"]["reports_file"])
    rows = {}
    if not path.is_file():
        return rows
    with path.open("rb") as f:
        offset = max(0, f.seek(0, 2) - 4 * 1024 * 1024)
        f.seek(offset)
        if offset:
            f.readline()
        for line in f:
            try:
                entry = json.loads(line)
                report = summarize_supplier_stock_entry(entry)
            except (ValueError, TypeError, AttributeError):
                continue
            key = (report["source_kind"], report["source_id"])
            if not isinstance(key[0], str) or not isinstance(key[1], str):
                continue
            bucket = rows.setdefault(key, [])
            bucket.insert(0, report)
            del bucket[5:]
    return rows


def center_screen(d):
    from extensions.supplier_stock_files import get_supplier_stock_config

    cfg = get_supplier_stock_config()
    sources = {
        (kind, s["id"]): s
        for kind in ("download", "mail")
        for s in cfg[kind]["sources"]
        if s.get("id")
    }
    state, pending = snapshot()
    lines = ["Остатки поставщиков"]
    if state:
        lines.append(("Повтор" if state.get("retry") else "Сбор") + " · " + state.get("phase", ""))
        if "started" in state:
            lines.append(
                f"{state['started'].replace('T',' ')} · готово {state['done']} из {state['total']} · ошибок {state['errors']}"
            )
        if state.get("name") and (state.get("active") or state.get("retry")):
            lines.append(("Сейчас · " if state.get("active") else "Источник · ") + state["name"])
        if state.get("ended"):
            lines.append("Окончание · " + state["ended"].replace("T", " "))
    else:
        lines.append("Активных загрузок нет")
    if pending:
        lines.append(
            "Ожидает повтора · "
            + sources.get(("download", pending["key"]), {}).get("name", "источник")
        )
    reports = history(cfg)
    buttons = [("Обновить", "refresh")]
    selected = tuple(d.get("selected", []))
    if selected in sources:
        kind, key = selected
        src = sources[selected]
        lines.append(src["name"] + " · " + ("почта" if kind == "mail" else "загрузка"))
        if d.get("confirm"):
            lines.append(
                "Повторить загрузку только этого источника? Будут выполнены обработка и отправка в рабочие каталоги по действующим правилам."
            )
            return "\n".join(lines), [("Подтвердить повтор", "retry"), ("Отмена", "refresh")], False
        lines.append("Получение · обработка · выгрузка")
        for r in reports.get(selected, []):
            icons = " ".join(r[stage]["icon"] for stage in ("receive", "processing", "transfer"))
            lines.append(
                f"{str(r['timestamp'])[:19].replace('T',' ')} · {icons} · строк {r['rows'] if r['rows'] is not None else '—'}"
            )
            failed = [
                label
                for stage, label in (
                    ("receive", "получение"),
                    ("processing", "обработка"),
                    ("transfer", "выгрузка"),
                )
                if r[stage]["status"] == "error"
            ]
            if failed:
                lines.append("Ошибка · " + ", ".join(failed))
                reason = str(r.get("error") or "").lower()
                for code, hint in (
                    ("timed out", "Истекло время ожидания"),
                    ("timeout", "Истекло время ожидания"),
                    ("url не задан", "Не указан URL"),
                    ("certificate", "Проверка сертификата"),
                    ("connection refused", "Соединение отклонено"),
                    ("не найден датированный", "Нет файла нужного склада"),
                    ("403", "Доступ запрещён"),
                    ("404", "Файл не найден"),
                ):
                    if code in reason:
                        lines.append(hint)
                        break
        if not reports.get(selected):
            lines.append("В последних записях нет данных.")
        if (
            kind == "download"
            and src.get("enabled", True)
            and not pending
            and not state.get("active")
        ):
            buttons.append(("Повторить загрузку", ["confirm", fingerprint(cfg)]))
        if kind == "mail":
            lines.append("Поступает по почте. Для новой загрузки нужно новое письмо.")
        buttons.append(("Все поставщики", "center"))
    else:

        def priority(pair):
            recent = reports.get(pair, [])
            return (not recent or recent[0]["overall"] != "error", sources[pair]["name"].casefold())

        keys = sorted(sources, key=priority)
        if d.get("errors_only"):
            keys = [key for key in keys if not priority(key)[0]]
        offset = d.get("offset", 0)
        if offset >= len(keys):
            offset = 0
        lines.append(f"Источников {len(keys)} · сначала ошибки")
        buttons.append(("Показать всех" if d.get("errors_only") else "Только ошибки", "filter"))
        for pair in keys[offset : offset + PAGE]:
            src = sources[pair]
            recent = reports.get(pair, [])
            icon = (
                {"success": "🟢", "warning": "🟡", "error": "🔴"}.get(recent[0]["overall"], "⚪")
                if recent
                else "⚪"
            )
            if not src.get("enabled", True):
                icon = "⏸"
            elif state.get("active") and pair == ("download", state.get("key")):
                icon = "⏳"
            buttons.append((icon + " " + src["name"][:48], ["details", *pair]))
        if offset:
            buttons.append(("← Предыдущие", ["offset", offset - PAGE]))
        if offset + PAGE < len(keys):
            buttons.append(("Следующие →", ["offset", offset + PAGE]))
    return "\n".join(lines), buttons + [("К разделам", "cancel")], False


def navigate(d, action, owner):
    from extensions.supplier_stock_files import get_supplier_stock_config

    if action == "center":
        d.update(step="center", selected=[])
    elif action == "filter":
        d.update(errors_only=not d.get("errors_only"), offset=0)
    elif action[0] == "offset":
        d["offset"] = action[1]
    elif action[0] == "details":
        d["selected"] = action[1:]
    elif action[0] == "confirm":
        d["confirm"] = action[1]
        return ""
    elif action == "retry":
        enqueue(get_supplier_stock_config(), d["selected"][1], d.pop("confirm"), owner)
        return "Запрос принят. Обновите страницу через 30 секунд."
    d.pop("confirm", None)
    return ""
