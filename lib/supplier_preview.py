"""Read a bounded sample of an archived supplier file without running a job."""

import csv
import io
import re
from datetime import datetime
from itertools import islice
from pathlib import Path
from zipfile import ZipFile

LIMIT = 32


def archive_sample(config, kind, key):
    from extensions.supplier_stock_files import DEFAULT_SUPPLIER_STOCK_CONFIG

    section = config[kind]
    src = next((x for x in section["sources"] if x.get("id") == key), None)
    if not src:
        raise ValueError("Источник изменился. Откройте карточку заново.")
    name = src.get("output_name" if kind == "download" else "output_template") or ""
    file = Path(name)
    if file.name != name or not name or "{" in name or file.suffix.lower() not in (".xlsx", ".csv"):
        raise ValueError("Для просмотра нужен постоянный файл XLSX или CSV.")
    root = Path(section.get("archive_dir") or DEFAULT_SUPPLIER_STOCK_CONFIG[kind]["archive_dir"])
    pattern = re.compile(
        re.escape(file.stem)
        + r"_(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)(?:_(\d+))?"
        + re.escape(file.suffix)
    )
    matches = (
        (
            (m[1], int(m[2] or 1), p)
            for p in root.iterdir()
            if (m := pattern.fullmatch(p.name)) and not p.is_symlink() and p.is_file()
        )
        if root.is_dir()
        else ()
    )
    latest = max(matches, default=None)
    if not latest:
        raise ValueError("В архиве пока нет исходного файла этого поставщика.")
    stamp, _, path = latest
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("Файл больше 16 МБ. Используйте ручную настройку.")
    with path.open("rb") as stream:
        return stamp, table_sample(stream, file.suffix.lower())


def table_sample(stream, suffix):
    from extensions.supplier_stock_files import _guess_csv_delimiter, _normalize_cell

    if suffix == ".csv":
        with io.TextIOWrapper(stream, encoding="utf-8-sig", errors="replace", newline="") as stream:
            delimiter = _guess_csv_delimiter(stream.read(2048))
            stream.seek(0)
            rows = list(islice(csv.reader(stream, delimiter=delimiter), 40))
    else:
        import openpyxl

        with ZipFile(stream) as archive:
            if sum(info.file_size for info in archive.infolist()) > 64 * 1024 * 1024:
                raise ValueError("Слишком большая книга для быстрого просмотра.")
        book = openpyxl.load_workbook(stream, read_only=True, data_only=True)
        try:
            rows = list(book.active.iter_rows(max_row=40, max_col=LIMIT, values_only=True))
        finally:
            book.close()
    sample = [[_normalize_cell(x) for x in row[:LIMIT]] for row in rows]
    if not any(any(row) for row in sample):
        raise ValueError("Первые 40 строк пусты.")
    if any(len(x) > 512 for row in sample for x in row):
        raise ValueError("В образце есть ячейки длиннее 512 символов.")
    return sample


def suggest(headers, rows, index, values):
    """Only propose unambiguous columns. Keep multi-output mappings intact."""
    from extensions.supplier_stock_files import _parse_quantity

    def unique(pattern):
        found = [n for n, title in headers.items() if re.search(pattern, title, re.I)]
        return found[0] if len(found) == 1 else None

    article = unique(r"артикул|^код$|^sku$")
    quantity = unique(r"количеств|остаток|доступно|^qty$")
    name = unique(r"^номенклатура$|^наименование")
    if not article:
        return {}
    result = {"article_col": str(article)}
    if quantity and "," not in values["quantity"]:
        result["quantity"] = str(quantity)
    else:
        quantity = int(values["quantity"].split(",")[0])

    def cell(row, n):
        return row[n - 1] if 0 < n <= len(row) else ""

    for n, row in enumerate(rows[index + 1 :], index + 2):
        if (
            cell(row, article)
            and (not name or cell(row, name))
            and _parse_quantity(cell(row, quantity)) is not None
        ):
            result["data_row"] = str(n)
            break
    return {k: x for k, x in result.items() if values[k] != x}


def trial_result(cfg, d):
    from extensions.supplier_stock_files import _process_variant
    from lib.object_settings import rules

    v = d["values"]
    rows = d["sample"][1]
    start = int(v["data_row"])
    if start > len(rows):
        raise ValueError("Первая строка товаров за пределами образца.")
    rule = {}
    variant = {"output_names": ["sample"]}
    if d.get("key"):
        rule = rules(cfg, d["kind"], d["key"])[0]
        variant = dict(rule["variants"][0])
    variant.update(
        article_col=int(v["article_col"]), data_columns=[int(n) for n in v["quantity"].split(",")]
    )
    if "skip" in v:
        variant.update(
            extra_filter_col=int(v["skip"]), extra_filter=r"\S" if int(v["skip"]) else ""
        )
    if (
        max(
            [
                variant["article_col"],
                int(variant.get("extra_filter_col") or 0),
                *variant["data_columns"],
            ]
        )
        > LIMIT
    ):
        raise ValueError("В образце доступны только первые 32 колонки.")
    result = _process_variant(
        rows,
        Path("sample.xlsx"),
        rule,
        variant,
        cfg.get("processing", {}),
        datetime.now(),
        start,
        None,
        v["name"],
        preview_only=True,
    )
    if result.get("status") != "success":
        raise ValueError("Ошибка обработки. Проверьте колонки и фильтры правила.")
    outputs = result["outputs"]
    lines = [
        f"Пробная обработка · строк в образце после заголовков: {len(rows)-start+1}",
        "Только основные результаты. Файлы не создавались.",
    ]
    for idx, out in enumerate(outputs[:6], 1):
        lines.append(
            f"Результат {idx} · строк {out['rows']}, исключено значений {out['excluded']}, объединено {out['merged']}"
        )
        for article, qty in out["sample"]:
            lines.append(" · ".join([" ".join(article.split())[:55], qty[:25]]))
    if len(outputs) > 6:
        lines.append(f"Показано 6 из {len(outputs)} результатов.")
    return "\n".join(lines)


def preview(config, d):
    try:
        if not d.get("sample"):
            d["sample"] = archive_sample(config, d["kind"], d["key"])
        stamp, raw = d["sample"]
        rows = [[" ".join(x.split())[:36] for x in row] for row in raw]
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Не удалось прочитать архивную таблицу. Проверьте формат файла.") from exc
    v = d["values"]
    start = int(v["data_row"])
    fields = {"article_col": "Артикул", "quantity": "Количество", "skip": "Проверка заполненности"}

    # A two-row header is common, including separate warehouse and amount labels.
    def score(row):
        return sum(
            bool(
                re.search(
                    r"артикул|номенклатур|количеств|остаток|доступно|наименован|^код$|^sku$|^qty$",
                    x,
                    re.I,
                )
            )
            for x in row
        )

    index = max(range(len(rows)), key=lambda i: score(rows[i]))
    if not score(rows[index]):
        index = max(0, min(start - 2, len(rows) - 1))
    headers = {i: x for i, x in enumerate(rows[index], 1) if x}
    if index:
        for i, x in headers.items():
            parent = rows[index - 1][i - 1] if i <= len(rows[index - 1]) else ""
            if parent and list(rows[index]).count(x) > 1:
                headers[i] = parent[:16] + " / " + x[:18]
    lines = [
        ("Проба · " if d.get("trial") else "Архив · ")
        + stamp.replace("_", " ")
        + " · первые 40 строк, до 32 колонок",
        f"Заголовки · строка {index+1}",
        "  |  ".join(f"{i}. {x[:20]}" for i, x in headers.items())[:1100] or "Без заголовков",
        f"Первая строка товаров · {start}",
    ]

    def cell(row, n):
        return row[n - 1] if 0 < n <= len(row) else ""

    article = int(v["article_col"])
    quantities = [int(n) for n in v["quantity"].split(",")]
    skip = int(v.get("skip", 0))
    lines.append(f"Артикул ({article}) · Количество ({v['quantity']})")
    for pos, row in enumerate(rows[max(0, start - 2) : start + 4], max(1, start - 1)):
        marker = (
            "до начала"
            if pos < start
            else "пустая колонка фильтра"
            if skip and not cell(row, skip)
            else ""
        )
        lines.append(
            f"{pos}. {cell(row,article) or '—'} · "
            + ", ".join(cell(row, n) or "—" for n in quantities)[:100]
            + (" · " + marker if marker else "")
        )
    if start > len(rows):
        lines.append("Начало данных за пределами образца.")
    lines.append("Показаны исходные ячейки до преобразований.")
    buttons = [("Пробная обработка без выгрузки", "dry_run")]
    suggestion = suggest(headers, rows, index, v)
    if suggestion:
        from lib.object_settings import LABEL

        lines.append(
            "Предложение · " + ", ".join(f"{LABEL[k]} → {x}" for k, x in suggestion.items())
        )
        buttons.append(("Применить предложение к черновику", ["suggest", suggestion]))
    for field, label in fields.items():
        if field not in v:
            continue
        if field == "quantity" and len(quantities) > 1:
            buttons.extend(
                [
                    (f"{label} {i+1} · колонка {n}", ["pick", field, i, stamp])
                    for i, n in enumerate(quantities[:8])
                ]
            )
        else:
            buttons.append((label, ["pick", field, 0, stamp]))
    if d.get("pick"):
        field, idx, previous = d["pick"]
        if stamp != previous:
            raise ValueError("Архив обновился. Откройте просмотр снова.")
        lines.append("Выберите колонку · " + fields[field])
        buttons = [(f"{i} · {x}", ["column", field, idx, i]) for i, x in headers.items()]
        if field == "skip":
            buttons.append(("Выключить фильтр", ["column", field, idx, 0]))
        buttons.append(("Назад", "preview"))
    return "\n".join(lines), buttons + [("К параметрам", "summary")], False
