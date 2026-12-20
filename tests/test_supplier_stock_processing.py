import csv
import io
import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

import pytest

from extensions import supplier_stock_files as stock
from extensions.supplier_stock_files import _run_processing_rule


def test_yandex_public_folder_selects_latest_moscow_across_pages():
    folder = "https://disk.360.yandex.ru/d/example"
    page_url = "https://supplier.example/stock"
    download = "https://download.example/stock.xlsx"
    downloaded_paths = []

    def item(name, kind="file"):
        return {"name": name, "type": kind, "path": "/" + name}

    pages = [
        [
            item("31.01.2026 - Moskva.xlsx"),
            item("03.02.2026 - Ekaterinburg.xlsx"),
            item("31.02.2026 - Moskva.xlsx"),
        ],
        [
            item("01.02.2026 - Moskva.xlsx"),
            item("04.02.2026 - Moskva.xlsx", "dir"),
            item("02.02.2025 - Moskva.xlsx"),
        ],
    ]

    def open_url(request, timeout):
        if request.full_url == page_url:
            return io.BytesIO(f'<a href="{folder}">stock</a>'.encode())
        parsed = urlparse(request.full_url)
        params = parse_qs(parsed.query)
        assert params["public_key"] == [folder]
        if parsed.path.endswith("/download"):
            downloaded_paths.extend(params["path"])
            payload = {"href": download}
        else:
            offset = int(params["offset"][0])
            payload = {"type": "dir", "_embedded": {"items": pages[offset // 3], "total": 6}}
        return io.BytesIO(json.dumps(payload).encode())

    opener = SimpleNamespace(open=open_url)
    result = stock._discover_url(
        {
            "url": page_url,
            "pattern": r'https://disk\.360\.yandex\.ru/d/[^"]+',
            "yandex_filename": "Moskva.xlsx",
        },
        opener,
        datetime(2026, 12, 19),
        {},
        15,
    )
    assert result == {"success": True, "url": download, "remote_name": "01.02.2026 - Moskva.xlsx"}
    assert downloaded_paths == ["/01.02.2026 - Moskva.xlsx"]


def test_yandex_folder_without_matching_file_fails():
    opener = SimpleNamespace(
        open=lambda *args, **kwargs: io.BytesIO(
            b'{"type":"dir","_embedded":{"items":[],"total":0}}'
        )
    )
    with pytest.raises(ValueError, match="Moskva.xlsx"):
        stock._discover_yandex_file(
            opener, "https://disk.360.yandex.ru/d/example", "Moskva.xlsx", 10
        )


@pytest.mark.parametrize("merge_columns", [False, True])
def test_processing_exports_supplier_quantity_columns(tmp_path, merge_columns):
    source = tmp_path / "source.csv"
    with source.open("w", encoding="utf-8", newline="") as file:
        csv.writer(file).writerows(
            [
                ["article", *([""] * 14), "stock 1", "stock 2"],
                ["A1", *([""] * 14), "5", "2"],
                ["B2", *([""] * 14), "9", "3,5"],
                ["A3", *([""] * 14), "0,1", ""],
                ["A4", *([""] * 14), "", "8"],
                ["A3", *([""] * 14), "", "0,2"],
            ]
        )
    variant = {
        "article_col": 1,
        "article_filter": "^A",
        "use_article_filter_columns": [True, False],
        "data_columns": [16, 17],
        "output_names": ["first", "second"],
        "output_format": "csv",
        "orc": {"enabled": True, "output_index": 2, "output_name": "orc", "stor": "S"},
    }
    if merge_columns:
        variant["merge_data_columns"] = True
        variant["output_names"] = ["first"]

    def read_rows(path):
        with Path(path).open(encoding="utf-8-sig", newline="") as file:
            return list(csv.reader(file, delimiter=";"))

    result = _run_processing_rule(
        source, {"data_row": 2, "variants": [variant]}, {}, datetime(2026, 12, 4), None
    )
    outputs = result["variants"][0]["outputs"]
    first_rows = [["A1", "5"], ["A3", "0.1"]]
    second_rows = [["A1", "2"], ["B2", "3.5"], ["A4", "8"], ["A3", "0.2"]]
    header = [["Art.", "Quant."]]
    assert Path(outputs[0]["output"]).name == "first.csv"
    if merge_columns:
        assert len(outputs) == 1
        assert outputs[0]["rows"] == 4
        assert read_rows(outputs[0]["output"]) == header + [
            ["A1", "7"],
            ["A3", "0.3"],
            ["B2", "3.5"],
            ["A4", "8"],
        ]
        assert not (tmp_path / "second.csv").exists()
    else:
        assert len(outputs) == 2
        assert Path(outputs[1]["output"]).name == "second.csv"
        assert read_rows(outputs[0]["output"]) == header + first_rows
        assert read_rows(outputs[1]["output"]) == header + second_rows
        assert outputs[0]["orc_output"] is None

    assert read_rows(outputs[-1]["orc_output"]) == [
        ["Art", "Stor", "Quant", "Date"],
        *[[article, "S", quantity, "2026-12-04 00:00"] for article, quantity in second_rows],
    ]


def test_telegram_can_toggle_merged_output_for_one_supplier(monkeypatch):
    from bot.handlers.settings_handlers import callback_dispatcher, supplier_stock

    rule = {
        "id": "asd",
        "variants": [{"data_columns": [16, 17], "output_names": ["first", "second"]}],
    }
    other_rule = {"id": "other", "variants": [{"data_columns": [3, 4]}]}
    config = {"processing": {"rules": [deepcopy(rule), deepcopy(other_rule)]}}
    save = Mock()
    monkeypatch.setattr(supplier_stock, "get_supplier_stock_config", lambda: config)
    monkeypatch.setattr(supplier_stock, "save_supplier_stock_config", save)
    monkeypatch.setattr(
        supplier_stock, "InlineKeyboardButton", lambda text, callback_data: (text, callback_data)
    )
    monkeypatch.setattr(supplier_stock, "InlineKeyboardMarkup", lambda rows: rows)
    query = Mock(data="supplier_stock_processing_columns|menu|0")
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(user_data={"supplier_stock_processing_rule_data": rule})

    def buttons():
        return {
            text: callback
            for row in query.edit_message_text.call_args.kwargs["reply_markup"]
            for text, callback in row
        }

    callback_dispatcher.settings_callback_handler(update, context)
    query.data = buttons()["📄 Объединить в один файл"]
    callback_dispatcher.settings_callback_handler(update, context)
    save.assert_called_once_with(config)
    variant = config["processing"]["rules"][0]["variants"][0]
    assert variant["merge_data_columns"] is True
    assert config["processing"]["rules"][1] == other_rule
    assert "📄 Имя общего файла: first" in buttons()
    assert "📄 Имя файла 2: second" not in buttons()

    query.data = buttons()["📄 Выгружать по отдельности"]
    callback_dispatcher.settings_callback_handler(update, context)
    assert save.call_count == 2
    assert variant["merge_data_columns"] is False
    assert "📄 Имя файла 2: second" in buttons()


def test_combined_export_keeps_latest_final_files_and_copies_same_csv(tmp_path, monkeypatch):
    monkeypatch.setattr(stock, "_COMBINED_STOCK_DB", tmp_path / "combined.db")
    monkeypatch.setattr(stock, "_last_run_markers", {})
    destinations = [tmp_path / "main", tmp_path / "backup", tmp_path / "extra"]
    config = stock.normalize_supplier_stock_config({
        "download": {"sources": [{"id": "site", "name": "Сайт"}]},
        "mail": {
            "enabled": True,
            "sources": [{"id": "mail", "name": "Почта", "expected_attachments": 2}],
        },
        "combined_export": {
            "schedule": {"enabled": True, "time": "7:00"},
            "directories": [str(path) for path in destinations],
        },
    })
    monkeypatch.setattr(stock, "get_supplier_stock_config", lambda: config)

    old = datetime(2026, 12, 10, 7)
    new = datetime(2026, 12, 11, 7)
    schedule = config["combined_export"]["schedule"]
    assert stock._should_run_schedule(schedule, new, "download")
    assert stock._should_run_schedule(schedule, new, "combined_export")
    assert not stock._should_run_schedule(schedule, new, "combined_export")

    def capture(kind, source, index, time, *tables):
        outputs = []
        for num, table in enumerate(tables):
            path = tmp_path / f"{source}-{index}-{num}.csv"
            path.write_text(table, encoding="utf-8-sig")
            outputs.append({"output": str(path)})
        stock._transfer_processed_outputs(
            [{"status": "success", "outputs": outputs}],
            config, source, kind, None, time, input_index=index,
        )
        for output in outputs:
            Path(output["output"]).unlink()

    capture("download", "site", 1, old, "Art.;Quant.\n0001;10\n")
    capture("mail", "mail", 1, new, "Art.;Quant.\n0001;2\n")
    capture("mail", "mail", 2, new, "Skip;Quant.;Art.\n-;0;0002\n")
    capture(
        "download", "site", 1, new,
        "Art.;Quant.\n0001;3\n", "Art.;Quant.\n0001;4\n",
        "Art;Stor;Quant;Date\n0001;01;100;2026-12-11\n",
    )
    capture("download", "site", 1, old, "Art.;Quant.\n0001;99\n")

    result = stock.run_supplier_stock_combined_export()
    assert result["status"] == "success"
    assert result["rows"] == 4
    files = [directory / stock.COMBINED_STOCK_FILENAME for directory in destinations]
    assert all(path.read_bytes() == files[0].read_bytes() for path in files)
    with files[0].open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.reader(stream, delimiter=";")) == [
            ["поставщик", "артикул", "количество"],
            ["Сайт", "0001", "3"],
            ["Сайт", "0001", "4"],
            ["Почта", "0001", "2"],
            ["Почта", "0002", "0"],
        ]

    unavailable = tmp_path / "not-a-directory"
    unavailable.touch()
    config["combined_export"]["directories"] = [str(unavailable), str(destinations[2])]
    result = stock.run_supplier_stock_combined_export()
    assert [target["status"] for target in result["targets"]] == ["error", "success"]


def test_telegram_can_manage_combined_export_schedule_and_directories(monkeypatch):
    from bot.handlers.settings_handlers import callback_dispatcher, supplier_stock

    config = stock.normalize_supplier_stock_config(None)
    save = Mock(return_value=(True, ""))
    monkeypatch.setattr(supplier_stock, "get_supplier_stock_config", lambda: config)
    monkeypatch.setattr(supplier_stock, "save_supplier_stock_config", save)
    monkeypatch.setattr(
        supplier_stock, "InlineKeyboardButton", lambda text, callback_data: (text, callback_data)
    )
    monkeypatch.setattr(supplier_stock, "InlineKeyboardMarkup", lambda rows: rows)
    context = SimpleNamespace(user_data={}, bot=Mock())
    update = SimpleNamespace(callback_query=Mock(), message=Mock())

    def callback(data):
        update.callback_query.data = data
        callback_dispatcher.settings_callback_handler(update, context)
        return {
            text: callback_data
            for row in update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
            for text, callback_data in row
        }

    def enter(value):
        update.message.text = value
        supplier_stock.supplier_stock_handle_input(update, context)

    settings = config["combined_export"]
    initial = list(settings["directories"])
    buttons = callback("supplier_stock_combined")
    assert all(path in buttons for path in initial)
    callback(buttons["➕ Добавить каталог"])
    enter(r"\\extra\share\new")
    assert settings["directories"] == [*initial, r"\\extra\share\new"]

    buttons = callback("supplier_stock_combined")
    directory_buttons = callback(buttons[r"\\extra\share\new"])
    callback(directory_buttons["✏️ Изменить"])
    enter(r"\\extra\share\updated")
    assert settings["directories"] == [*initial, r"\\extra\share\updated"]

    buttons = callback("supplier_stock_combined")
    directory_buttons = callback(buttons[r"\\extra\share\updated"])
    buttons = callback(directory_buttons["🗑 Удалить"])
    assert settings["directories"] == initial
    callback(buttons["🕒 Время"])
    enter("8:15, 17:30")
    buttons = callback("supplier_stock_combined")
    callback(buttons["Включить"])
    assert settings["schedule"] == {"enabled": True, "time": "08:15, 17:30"}
    assert save.call_count == 5


def test_combined_export_restores_final_files_from_existing_reports(tmp_path, monkeypatch):
    # This test emulates Linux with an unmounted SMB share. Windows Path.is_file()
    # would otherwise access the real network before reaching the fake SMB reader.
    original_is_file = Path.is_file
    remote_file = Path("//storage/share/mail/from-mail.csv")

    def local_file_exists(path):
        return False if path == remote_file else original_is_file(path)

    monkeypatch.setattr(Path, "is_file", local_file_exists)
    monkeypatch.setattr(stock, "_COMBINED_STOCK_DB", tmp_path / "combined.db")
    monkeypatch.setattr(stock, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(stock, "_resolve_smbclient_path", lambda config: "smbclient")
    source_dir = tmp_path / "published"
    source_dir.mkdir()
    (source_dir / "old.csv").write_text("Art.;Quant.\n0001;50\n", encoding="utf-8")
    (source_dir / "latest.csv").write_text("Art.;Quant.\n0001;7\n", encoding="utf-8")
    config = stock.normalize_supplier_stock_config(
        {
            "download": {
                "reports_file": str(tmp_path / "reports.jsonl"),
                "sources": [
                    {"id": "download", "name": "Сайт"},
                    {"id": "missing", "name": "Нет файла"},
                ],
            },
            "mail": {"enabled": True, "sources": [{"id": "mail", "name": "Почта"}]},
            "resources": [{"unc_path": "//storage/share", "login": "stock-reader"}],
            "combined_export": {"directories": [str(tmp_path / "export")]},
        }
    )
    monkeypatch.setattr(stock, "get_supplier_stock_config", lambda: config)

    def report(kind, day, filename, directory, label="output", source_id=None):
        stock.append_supplier_stock_report(
            {
                "source_id": source_id or kind,
                "source_kind": kind,
                "status": "success",
                "timestamp": f"2026-12-{day}T06:00:00",
                "processing": {
                    "transfer": {
                        "items": [
                            {
                                "file": str(tmp_path / "deleted" / filename),
                                "label": label,
                                "targets": [{"target": directory, "status": "success"}],
                            }
                        ]
                    }
                },
            }
        )

    report("download", 10, "old.csv", str(source_dir))
    report("download", 11, "latest.csv", str(source_dir))
    report("download", 10, "old.csv", str(source_dir), source_id="missing")
    report("download", 11, "missing.csv", str(source_dir), source_id="missing")
    report("mail", 11, "from-mail.csv", "//storage/share/mail", label="original")

    def read_smb(directory, path, target, smbclient):
        assert directory == "//storage/share/mail"
        assert target["login"] == "stock-reader"
        assert smbclient == "smbclient"
        path.write_text("Art.;Quant.\n0099;2\n", encoding="utf-8")
        return True

    monkeypatch.setattr(stock, "_read_stock_file_from_smb", read_smb)

    result = stock.run_supplier_stock_combined_export()
    assert result["status"] == "success"
    assert result["rows"] == 2
    combined = tmp_path / "export" / stock.COMBINED_STOCK_FILENAME
    assert combined.read_text(encoding="utf-8-sig").splitlines() == [
        "поставщик;артикул;количество",
        "Сайт;0001;7",
        "Почта;0099;2",
    ]
