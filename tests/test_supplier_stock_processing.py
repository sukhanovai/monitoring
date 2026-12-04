import csv
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from extensions.supplier_stock_files import _run_processing_rule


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
