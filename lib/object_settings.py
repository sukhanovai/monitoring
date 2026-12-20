"""Shared, versioned object editor for the four ComDone clients."""

import json
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import time
from contextlib import closing
from ipaddress import IPv4Address
from urllib.parse import urlsplit

from config.settings import DATA_DIR
from lib.channel_diagnostics import allowed

log = logging.getLogger(__name__)
LABEL = {
    "name": "Название",
    "ip": "IPv4-адрес",
    "type": "Метод",
    "timeout": "Тайм-аут, с",
    "enabled": "Включён",
    "url": "URL файла",
    "page": "Страница со ссылкой на Яндекс Диск",
    "suffix": "Окончание имени после даты, например Moskva.xlsx",
    "sender_pattern": "Отправитель письма",
    "subject_pattern": "Тема содержит",
    "filename_pattern": "Имя вложения содержит",
    "ext": "Формат исходника",
    "data_row": "Первая строка товаров",
    "article_col": "Колонка артикула",
    "quantity": "Колонки количества по порядку",
    "output_format": "Формат результата",
    "upload_subdir": "Подкаталог выгрузки",
    "skip": "Пропускать пустые значения в колонке",
}
CHOICES = {
    "type": ["ping", "ssh", "rdp"],
    "enabled": ["Да", "Нет"],
    "ext": ["xlsx", "xls", "csv"],
    "output_format": ["xls", "xlsx", "csv"],
}
KINDS = {
    "server": "Сервер",
    "download": "Файл по ссылке",
    "yandex": "Яндекс Диск",
    "mail": "Почтовое вложение",
}
PAGE = 7


def stock_file():
    from extensions.supplier_stock_files import SUPPLIER_STOCK_EXTENSION_ID, extension_manager

    return extension_manager.get_extension_config_path(SUPPLIER_STOCK_EXTENSION_ID)


def stock_config():
    path = stock_file()
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def sources(cfg):
    for kind in ("download", "mail"):
        for src in cfg.get(kind, {}).get("sources", []):
            yield kind, src


def rules(cfg, kind, key):
    return [
        r
        for r in cfg.get("processing", {}).get("rules", [])
        if r.get("source_id") == key and r.get("source_kind", kind) == kind
    ]


def server_manager():
    from config.db_settings_app import settings_manager

    return settings_manager


def catalogue(section):
    if section == "server":
        return [
            (s["name"] + " · " + s["ip"], "server", s["ip"], s["enabled"])
            for s in server_manager().get_all_servers(include_disabled=True)
        ]
    return sorted(
        [(s["name"], k, s["id"], s.get("enabled", True)) for k, s in sources(stock_config())],
        key=lambda row: row[0].casefold(),
    )


def version(data):
    import hashlib

    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def public_url(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        validate("url", value, "")
        return True
    except ValueError:
        return False


def existing(kind, key):
    if kind == "server":
        with closing(server_manager().get_connection()) as db:
            row = db.execute(
                "SELECT name,type,timeout,enabled FROM servers WHERE ip=?", (key,)
            ).fetchone()
        if not row:
            raise ValueError("Сервер удалён. Вернитесь к списку.")
        return dict(
            name=row[0], ip=key, type=row[1], timeout=str(row[2]), enabled="Да" if row[3] else "Нет"
        ), version(row)
    cfg = stock_config()
    s = next((x for k, x in sources(cfg) if k == kind and x["id"] == key), None)
    if not s:
        raise ValueError("Источник удалён. Вернитесь к списку.")
    values = dict(
        name=s["name"],
        enabled="Да" if s.get("enabled", True) else "Нет",
        upload_subdir=s.get("upload_subdir") or "",
    )
    discover = s.get("discover") or {}
    disk = discover.get("yandex_filename")
    if disk:
        values["suffix"] = disk
        if public_url(discover.get("url")) and not any(
            s.get(k) for k in ("auth", "headers", "pre_request", "vars")
        ):
            values["page"] = discover["url"]
    elif kind == "mail":
        for field in ("sender_pattern", "subject_pattern", "filename_pattern"):
            if isinstance(s.get(field), str) and s[field] and not s.get("filename_aliases"):
                values[field] = s[field]
    elif (
        s.get("processing_mode", "table") == "table"
        and s.get("method", "http") == "http"
        and not any(s.get(k) for k in ("auth", "pre_request", "headers", "discover", "vars"))
        and public_url(s.get("url"))
    ):
        values["url"] = s["url"]
    matches = rules(cfg, kind, key)
    if len(matches) == 1 and matches[0].get("requires_processing", True):
        rule = matches[0]
        if len(rule.get("variants", [])) == 1:
            v = rule["variants"][0]
            if v.get("data_columns") and v.get("article_col"):
                values.update(
                    data_row=str(rule.get("data_row", 1)),
                    article_col=str(v["article_col"]),
                    quantity=", ".join(map(str, v["data_columns"])),
                )
                if not v.get("extra_filter") or v.get("extra_filter") == r"\S":
                    values["skip"] = (
                        str(v.get("extra_filter_col") or 0) if v.get("extra_filter") else "0"
                    )
                if v.get("output_format") in CHOICES["output_format"]:
                    values["output_format"] = v["output_format"]
    return values, version(cfg)


def initial(kind):
    if kind == "server":
        return dict(name="", ip="", type="ping", timeout="10", enabled="Да")
    fields = {
        "download": dict(url=""),
        "yandex": dict(page="", suffix="Moskva.xlsx"),
        "mail": dict(sender_pattern="", subject_pattern="", filename_pattern=""),
    }[kind]
    if kind != "yandex":
        fields["ext"] = "xlsx"
    return dict(
        name="",
        **fields,
        data_row="2",
        article_col="1",
        quantity="2",
        skip="0",
        output_format="xls",
        upload_subdir="",
        enabled="Нет",
    )


def validate(field, value, previous):
    value = value.strip()
    if not value and field != "upload_subdir":
        raise ValueError("Заполните поле.")
    if len(value) > 240 or any(ord(c) < 32 for c in value):
        raise ValueError("Введите одну строку до 240 символов.")
    if field in CHOICES and value not in CHOICES[field]:
        raise ValueError("Выберите вариант из списка.")
    if field == "ip":
        try:
            value = str(IPv4Address(value))
        except ValueError:
            raise ValueError("Введите IPv4-адрес, например 192.168.20.2.") from None
    if field in ("url", "page"):
        url = urlsplit(value)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or any(c.isspace() or c in "{}\\" for c in value)
        ):
            raise ValueError("Нужна публичная HTTP(S)-ссылка без параметров, логина и пароля.")
    if field == "suffix" and not re.fullmatch(r"[^/\\]+\.xlsx", value, re.I):
        raise ValueError("Введите имя XLSX, например Moskva.xlsx.")
    if field in ("name", "upload_subdir") and (
        re.search(r'[<>:"/\\|?*;{}]', value) or value in (".", "..") or len(value) > 80
    ):
        raise ValueError("Введите простое название до 80 символов без спецсимволов и путей.")
    if field in ("timeout", "data_row", "article_col", "skip", "quantity"):
        parts = [x.strip() for x in value.split(",")]
        limit = {"timeout": 3600, "data_row": 1048576}.get(field, 16384)
        if len(parts) != len(previous.split(",")) or any(
            not x.isdecimal() or not (0 if field == "skip" else 1) <= int(x) <= limit for x in parts
        ):
            raise ValueError(
                f"Допустимо чисел: {len(previous.split(','))}. Верхняя граница {limit}."
            )
        value = ", ".join(str(int(x)) for x in parts)
    if field.endswith("_pattern") and (value.lower().startswith("re:") or "|" in value):
        raise ValueError("Введите обычный текст без регулярного выражения.")
    return value


def save_server(d):
    v = d["values"]
    args = (v["name"], v["type"], int(v["timeout"]), int(v["enabled"] == "Да"), v["ip"])
    with closing(server_manager().get_connection()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT name,type,timeout,enabled FROM servers WHERE ip=?", (v["ip"],)
        ).fetchone()
        if d.get("key"):
            if version(row) != d["version"]:
                raise ValueError("Сервер изменился. Отмените черновик и откройте его заново.")
            db.execute(
                "UPDATE servers SET name=?,type=?,timeout=?,enabled=?,updated_at=CURRENT_TIMESTAMP WHERE ip=?",
                args,
            )
        elif row:
            raise ValueError("Этот IP уже используется. Откройте существующий сервер.")
        else:
            db.execute(
                "INSERT INTO servers(name,type,timeout,enabled,ip,credentials) VALUES(?,?,?,?,?,'[]')",
                args,
            )


def save_supplier(d):
    path = stock_file()
    cfg = stock_config()
    if version(cfg) != d["version"]:
        raise ValueError("Конфигурация изменилась. Отмените черновик и откройте заново.")
    v = d["values"]
    mode = d["kind"]
    kind = "mail" if mode == "mail" else "download"
    key = d.get("key")
    changed = {k: x for k, x in v.items() if d["old"].get(k) != x}
    if "name" in changed and any(
        s["name"].casefold() == v["name"].casefold() and (k, s["id"]) != (kind, key)
        for k, s in sources(cfg)
    ):
        raise ValueError("Поставщик с таким названием уже есть.")
    if key:
        src = next(s for k, s in sources(cfg) if k == kind and s["id"] == key)
        if "suffix" in changed:
            src["discover"]["yandex_filename"] = v["suffix"]
        if "page" in changed:
            src["discover"]["url"] = v["page"]
    else:
        key = "src_" + secrets.token_hex(5)
        src = {"id": key}
        cfg.setdefault(kind, {}).setdefault("sources", []).append(src)
        ext = v.get("ext", "xlsx")
        filename = key + "_orig." + ext
        if kind == "mail":
            src.update(output_template=filename, expected_attachments=1)
        else:
            src.update(output_name=filename, method="http", processing_mode="table")
        if mode == "yandex":
            src.update(
                url=v["page"],
                discover=dict(
                    url=v["page"],
                    prefix="",
                    yandex_filename=v["suffix"],
                    pattern=r"https://disk(?:\.360)?\.yandex\.ru/d/[A-Za-z0-9_-]+",
                ),
            )
        cfg.setdefault("processing", {}).setdefault("rules", []).append(
            dict(
                id="rule_" + key,
                name=v["name"],
                source_kind=kind,
                source_id=key,
                source_file=filename,
                enabled=True,
                active=True,
                requires_processing=True,
                variants_count=1,
                variants=[
                    dict(output_format=v["output_format"], output_names=[key], data_columns_count=1)
                ],
            )
        )
    if "enabled" in changed:
        src["enabled"] = v["enabled"] == "Да"
    for field in (
        "name",
        "upload_subdir",
        "url",
        "sender_pattern",
        "subject_pattern",
        "filename_pattern",
    ):
        if field in changed:
            src[field] = v[field]
    if "quantity" in v:
        rule = rules(cfg, kind, key)[0]
        if "data_row" in changed:
            rule["data_row"] = int(v["data_row"])
        variant = rule["variants"][0]
        if "article_col" in changed:
            variant["article_col"] = int(v["article_col"])
        if "quantity" in changed:
            variant["data_columns"] = [int(n) for n in v["quantity"].split(",")]
        if "output_format" in changed:
            variant["output_format"] = v["output_format"]
        if "skip" in changed:
            variant.update(
                extra_filter_col=int(v["skip"]), extra_filter=r"\S" if int(v["skip"]) else ""
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, encoding="utf-8", delete=False
    ) as tmp:
        temp = tmp.name
        json.dump(cfg, tmp, ensure_ascii=False, indent=2)
    try:
        if version(stock_config()) != d["version"]:
            raise ValueError("Конфигурация изменилась. Откройте её заново.")
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def screen(d):
    if d.get("step") == "center":
        from lib.supplier_center import center_screen

        return center_screen(d)
    if d.get("step") == "result":
        buttons = [("К параметрам", "summary")]
        if d.get("sample"):
            buttons.insert(0, ("Назад к образцу", "preview"))
        return d["result"], buttons, False
    if d.get("step") == "preview":
        from lib.supplier_preview import preview

        try:
            cfg = stock_config()
            if version(cfg) != d["version"]:
                raise ValueError("Настройки изменились. Откройте поставщика заново.")
            return preview(cfg, d)
        except ValueError as exc:
            advance(d, "summary", "")
            text, buttons, accept = screen(d)
            return str(exc) + "\n\n" + text, buttons, accept
    step = d.get("step", "home")
    if step == "home":
        return (
            "Серверы и поставщики\nВыберите раздел, чтобы добавить объект или изменить существующий. Черновик хранится сутки.",
            [("Серверы", "server"), ("Поставщики", "stock"), ("Центр остатков", "center")],
            False,
        )
    if step == "list":
        section = d["section"]
        rows = catalogue(section)
        pos = d.get("pos", 0)
        items = [("＋ Добавить", "add"), ("Поиск", "search")]
        q = d.get("query", "")
        rows = [r for r in rows if q.casefold() in r[0].casefold()]
        for name, kind, key, on in rows[pos : pos + PAGE]:
            items.append((("🟢 " if on else "⚪ ") + name[:50], ["open", kind, key]))
        if pos:
            items.append(("← Предыдущие", "prev"))
        if pos + PAGE < len(rows):
            items.append(("Следующие →", "next"))
        if q:
            items.append(("Сбросить поиск", "clear"))
        return (
            ("Серверы" if section == "server" else "Поставщики") + f" · {len(rows)}",
            items + [("Все объекты", "cancel")],
            False,
        )
    if step == "search":
        return "Введите часть названия или IP.", [("Назад", "list")], True
    if step == "kind":
        return (
            "Как поставщик передаёт остатки?",
            [(v, ["new", k]) for k, v in KINDS.items() if k != "server"] + [("Назад", "list")],
            False,
        )
    v = d["values"]
    title = KINDS[d["kind"]] + " · " + (v["name"] or "Новый объект")
    if step == "field":
        f = d["field"]
        help_text = {
            "skip": "Номер колонки для проверки заполненности. 0 — выключить.",
            "quantity": "Номера колонок через запятую, A = 1. Для нового правила укажите одну колонку.",
            "page": "Укажите страницу поставщика, на которой опубликована ссылка на папку.",
            "url": "Прямая публичная ссылка на файл без параметров.",
            "upload_subdir": "Один каталог. Для корня введите минус.",
            "type": "ping — доступность, ssh — Linux, rdp — Windows. Учётные данные задаются отдельно.",
            "enabled": "Включить мониторинг сервера?"
            if d["kind"] == "server"
            else "Новые поставщики по умолчанию выключены. При включении действует общее расписание и настроенные адреса выгрузки.",
        }
        text = [title, LABEL[f], help_text.get(f, ""), "Текущее значение · " + (v[f] or "—")]
        buttons = [(x, ["value", x]) for x in CHOICES.get(f, [])]
        if d.get("guided"):
            text.insert(1, f"Шаг {list(v).index(f)+1} из {len(v)}")
            if f == "data_row" and d["kind"] in ("download", "yandex") and v.get("ext") != "xls":
                buttons.append(("Скачать пробу и выбрать колонки", "download_sample"))
                text.append(
                    "После выбора проверьте формат и каталог в карточке. Источник пока выключен."
                )
            if v[f] or f == "upload_subdir":
                buttons.append(("Оставить и далее", "keep"))
            if f != "name":
                buttons.append(("← Назад", "back"))
        else:
            buttons.append(("К параметрам", "summary"))
        return "\n".join(filter(None, text)), buttons + [("Отменить", "cancel")], f not in CHOICES
    if step == "review":
        lines = [
            f"{LABEL[k]} · {d['old'].get(k,'—') or '—'} → {x or '—'}"
            for k, x in v.items()
            if d["old"].get(k) != x
        ]
        if d["kind"] != "server":
            lines.append("Назначения — из настроек поставщика и общих ресурсов.")
        return (
            title + "\nПроверка изменений\n" + "\n".join(lines),
            [("Подтвердить сохранение", "save"), ("Назад", "summary"), ("Отменить", "cancel")],
            False,
        )
    items = [(LABEL[k], ["edit", k]) for k in v if not (k == "ip" and d.get("key"))]
    text = title + "\n" + "\n".join(f"{LABEL[k]} · {x or '—'}" for k, x in v.items())
    if d.get("key") and d["kind"] != "server":
        if "quantity" in v:
            items.insert(0, ("Просмотр строк из архива", "preview"))
        text += "\nРасширенные правила и доступы — в настройках остатков поставщиков."
    if d["kind"] != "server":
        items.insert(0, ("Проверить каталоги · чтение", "directories"))
        if "quantity" in v and ("page" in v or "url" in v) and v.get("ext") != "xls":
            items.insert(0, ("Скачать пробу и выбрать колонки", "download_sample"))
    if v != d["old"]:
        items.insert(0, ("Сравнить и проверить", "review"))
    return text, items + [("Отменить" if v != d["old"] else "Назад", "list")], False


def run_check(d, action):
    from lib.supplier_preview import trial_result
    from lib.supplier_trial import TrialError, check_directories, download_sample

    cfg = stock_config()
    if version(cfg) != d["version"]:
        raise ValueError("Настройки изменились. Откройте поставщика заново.")
    try:
        if action == "download_sample":
            sample = download_sample(d["values"])
            d.update(step="preview", sample=sample, trial=True, pick=None)
        elif action == "preview":
            d.update(step="preview", pick=None)
        else:
            result = trial_result(cfg, d) if action == "dry_run" else check_directories(cfg, d)
            d.update(step="result", result=result)
    except Exception as exc:
        log.warning("Supplier check %s failed: %s", action, type(exc).__name__)
        if isinstance(exc, TrialError) or (type(exc) is ValueError and action == "dry_run"):
            raise
        raise ValueError(
            "Проверка не удалась. Проверьте доступность, ссылку и формат файла."
        ) from exc


def advance(d, action, value):
    if action[0] == "suggest":
        for field, proposed in action[1].items():
            d["values"][field] = validate(field, proposed, d["values"][field])
    elif action[0] == "pick":
        d["pick"] = action[1:]
    elif action[0] == "column":
        _, field, index, col = action
        values = d["values"]
        parts = values[field].split(",")
        parts[index] = str(col)
        values[field] = validate(field, ",".join(parts), values[field])
        d["pick"] = None
    elif action == "cancel":
        d.clear()
    elif action in ("server", "stock"):
        d.update(section=action, step="list")
    elif action == "list":
        section = d["section"]
        d.clear()
        d.update(step="list", section=section)
    elif action in ("next", "prev"):
        d["pos"] = max(0, d.get("pos", 0) + (PAGE if action == "next" else -PAGE))
    elif action == "search":
        d["step"] = "search"
    elif action == "clear" or (action == "input" and d["step"] == "search"):
        d.update(step="list", pos=0, query=value[:80] if action == "input" else "")
    elif action == "add" and d["section"] == "stock":
        d["step"] = "kind"
    elif action == "add" or action[0] == "new":
        kind = "server" if action == "add" else action[1]
        d.update(step="field", kind=kind, field="name", guided=True, values=initial(kind), old={})
        if kind != "server":
            d["version"] = version(stock_config())
    elif action[0] == "open":
        _, kind, key = action
        v, stamp = existing(kind, key)
        d.update(step="summary", kind=kind, key=key, values=v, old=v.copy(), version=stamp)
    elif action[0] == "edit":
        d.update(step="field", field=action[1], guided=False)
    elif action == "summary":
        for key in ("sample", "trial", "result", "pick"):
            d.pop(key, None)
        d.update(step="summary", guided=False)
    elif action == "back":
        keys = list(d["values"])
        d["field"] = keys[keys.index(d["field"]) - 1]
    elif action == "review":
        d["step"] = "review"
    elif action == "save":
        if d["kind"] == "server":
            save_server(d)
        else:
            save_supplier(d)
        title = d["values"]["name"]
        d.clear()
        return "Сохранено · " + title
    else:
        f = d["field"]
        v = d["values"]
        if action != "keep":
            raw = value if action == "input" else action[1]
            v[f] = validate(f, "" if f == "upload_subdir" and raw == "-" else raw, v[f])
            if f == "type" and d.get("guided"):
                v["timeout"] = {"ping": "10", "rdp": "30", "ssh": "15"}[v[f]]
        keys = list(v)
        if d.get("guided") and f != keys[-1]:
            d["field"] = keys[keys.index(f) + 1]
        else:
            d.update(step="summary", guided=False)
    return ""


def interact(actor, command="", source="web"):
    if not allowed(actor):
        raise PermissionError
    try:
        return _session(actor, command, source)
    except (OSError, sqlite3.Error, json.JSONDecodeError, KeyError, TypeError) as exc:
        log.error("Object settings unavailable: %s", type(exc).__name__)
        return {
            "text": "Не удалось прочитать или сохранить настройки. Проверьте конфигурацию и откройте мастер снова.",
            "buttons": [],
            "input": "",
        }


def _session(actor, command, source):
    owner = int(actor["id"])
    path = DATA_DIR / "object_sessions.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS drafts(owner INTEGER PRIMARY KEY,stamp REAL,body TEXT)"
        )
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM drafts WHERE stamp<?", (time.time() - 86400,))
        row = db.execute("SELECT body FROM drafts WHERE owner=?", (owner,)).fetchone()
        d = json.loads(row[0]) if row else {}
        note = ""
        rendered = None
        if command:
            code, _, value = command.strip().partition(" ")
            try:
                if code == d.get("input") and d.get("input"):
                    action = "input"
                elif code in d.get("actions", {}):
                    action = d["actions"][code]
                else:
                    raise ValueError("Шаг устарел. Используйте актуальные кнопки.")
                if action == "center" or (d.get("step") == "center" and action != "cancel"):
                    from lib.supplier_center import navigate

                    note = navigate(d, action, owner)
                elif action in ("download_sample", "directories", "preview", "dry_run"):
                    # Network and workbook reads must not block other administrators.
                    db.commit()
                    try:
                        run_check(d, action)
                        rendered = screen(d)
                    finally:
                        db.execute("BEGIN IMMEDIATE")
                        current = db.execute(
                            "SELECT body FROM drafts WHERE owner=?", (owner,)
                        ).fetchone()
                        if current != row:
                            rendered = None
                            d = json.loads(current[0]) if current else {}
                            raise ValueError(
                                "Черновик изменился во время проверки. Результат отброшен."
                            )
                else:
                    note = advance(d, action, value)
                if action == "save":
                    log.info("Object saved by admin %s via %s", owner, source)
            except ValueError as exc:
                note = str(exc)
        text, buttons, accept = rendered or screen(d)
        token = secrets.token_hex(4)
        d["input"] = token if accept else ""
        d["actions"] = {f"{token}.{i}": action for i, (_, action) in enumerate(buttons, 1)}
        db.execute(
            "INSERT OR REPLACE INTO drafts VALUES(?,?,?)", (owner, time.time(), json.dumps(d))
        )
        return {
            "text": (note + "\n\n" if note else "") + text,
            "input": d["input"],
            "buttons": [{"label": b[0], "action": k} for k, b in zip(d["actions"], buttons)],
        }
