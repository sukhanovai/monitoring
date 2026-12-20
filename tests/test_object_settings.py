import asyncio
import json
from datetime import datetime

import pytest

from lib import object_settings as ui

ADMIN = {"role": "admin", "enabled": True, "id": 18}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    from config.db_settings_app import SettingsManager

    manager = SettingsManager(tmp_path / "servers.db")
    monkeypatch.setattr(ui, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ui, "server_manager", lambda: manager)
    monkeypatch.setattr(ui, "stock_file", lambda: tmp_path / "stock.json")
    return manager


def send(command=""):
    return ui.interact(ADMIN, command)


def step(page, choice):
    if choice.startswith("="):
        assert page["input"], page
        return send(page["input"] + " " + choice[1:])
    for item in page["buttons"]:
        if choice in item["label"]:
            return send(item["action"])
    pytest.fail(str(page))


def walk(page, *choices):
    for choice in choices:
        page = step(page, choice)
    return page


def test_server(setup):
    page = walk(send(), "Серверы", "Добавить", "=Test", "=999.0.0.1")
    assert page["input"]
    page = walk(page, "=192.0.2.1", "ssh", "Оставить", "Нет", "Сравнить")
    assert "15" in page["text"]
    assert not setup.get_all_servers(True)
    assert "Сохранено" in step(page, "Подтвердить")["text"]
    assert "устарел" in step(page, "Подтвердить")["text"]
    assert not setup.get_all_servers()
    setup.add_server("192.0.2.1", "Test", "ssh", ["secret"])
    page = walk(send(), "Серверы", "Поиск", "=Test", "Test", "Название", "=New", "Сравнить")
    assert "secret" not in str(page)
    step(page, "Подтвердить")
    assert setup.get_all_servers()[0]["credentials"] == ["secret"]
    page = walk(send(), "Серверы", "New", "Название", "=Changed", "Сравнить")
    setup.update_server("192.0.2.1", name="Other")
    assert "изменился" in step(page, "Подтвердить")["text"]
    assert setup.get_all_servers()[0]["name"] == "Other"


@pytest.mark.parametrize(
    "kind,inputs",
    [
        ("Яндекс", ["=https://example.org/stock", "Оставить"]),
        ("Файл", ["=https://example.org/file.xlsx", "xlsx"]),
        ("Почтовое", ["=test@example.org", "=Stock", "=stock", "xlsx"]),
    ],
)
def test_stock(setup, tmp_path, kind, inputs):
    from extensions.supplier_stock_files import _process_variant, normalize_supplier_stock_config

    page = walk(
        send(),
        "Поставщики",
        "Добавить",
        kind,
        "=Test",
        *inputs,
        "=2",
        "=1",
        "=2",
        "=3",
        "csv",
        "=../bad",
    )
    assert "без спецсимволов" in page["text"]
    page = walk(page, "=Test", "Оставить", "Сравнить")
    assert not ui.stock_file().exists()
    assert "Сохранено" in step(page, "Подтвердить")["text"]
    config = normalize_supplier_stock_config(ui.stock_config())
    _, src = next(ui.sources(config))
    assert not src["enabled"]
    rule = config["processing"]["rules"][0]
    variant = rule["variants"][0]
    result = _process_variant(
        [["Header"], ["A", "5", "Part"], ["Group", "8", ""]],
        tmp_path / rule["source_file"],
        rule,
        variant,
        config["processing"],
        datetime.now(),
        rule["data_row"],
        None,
        "Test",
    )
    assert result["outputs"][0]["rows"] == 1
    src["auth"] = {"password": "secret"}
    variant["custom"] = ["x"]
    ui.stock_file().write_text(json.dumps(config), encoding="utf-8")
    page = walk(send(), "Поставщики", "Test")
    assert "secret" not in str(page)
    walk(page, "Включён", "Да", "Сравнить", "Подтвердить")
    saved = ui.stock_config()
    assert saved["processing"] == config["processing"]
    assert next(ui.sources(saved))[1] == dict(src, enabled=True)


def test_permissions_and_resume(setup, monkeypatch):
    for user in [None, dict(ADMIN, enabled=False), dict(ADMIN, role="user")]:
        with pytest.raises(PermissionError):
            ui.interact(user)
    page = walk(send(), "Серверы", "Добавить", "=Example")
    assert "Example" in ui.interact(ADMIN, "", "android")["text"]
    assert "Example" not in ui.interact(dict(ADMIN, id=19))["text"]
    assert "устарел" in step(page, "=192.0.2.1")["text"]


def test_telegram(setup, monkeypatch):
    from types import SimpleNamespace

    from bot.handlers import base, commands

    # Smoke CI supplies import-only Telegram stubs without constructors.
    monkeypatch.setattr(
        commands, "InlineKeyboardButton", lambda text, **kw: SimpleNamespace(text=text, **kw)
    )
    monkeypatch.setattr(
        commands, "InlineKeyboardMarkup", lambda rows: SimpleNamespace(inline_keyboard=rows)
    )
    monkeypatch.setattr(commands, "check_access", lambda _: True)
    monkeypatch.setattr(base, "current_user", lambda _: ADMIN)
    replies = []

    def reply(text, **kwargs):
        replies.append((text, kwargs))

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=1),
        effective_user=SimpleNamespace(id=1),
        message=SimpleNamespace(text="/objects", reply_text=reply),
        callback_query=None,
    )
    commands.objects_command(update, None)
    key = replies[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data
    update.callback_query = SimpleNamespace(data=key, answer=lambda: None, edit_message_text=reply)
    commands.objects_command(update, None)
    assert "Серверы" in replies[-1][0]
    update.callback_query = None
    update.effective_chat.id = -1
    commands.objects_command(update, None)
    assert "⛔" in replies[-1][0]


def test_stock_conflict(setup):
    page = walk(
        send(),
        "Поставщики",
        "Добавить",
        "Файл",
        "=New",
        "=https://example.org/a",
        "xlsx",
        *["Оставить"] * 7,
        "Сравнить",
    )
    ui.stock_file().write_text('{"resources":[]}', encoding="utf-8")
    assert "изменилась" in step(page, "Подтвердить")["text"]
    assert ui.stock_config() == {"resources": []}


def test_archive_preview(setup, tmp_path):
    page = walk(
        send(),
        "Поставщики",
        "Добавить",
        "Файл",
        "=New",
        "=https://example.org/a",
        "csv",
        *["Оставить"] * 7,
        "Сравнить",
        "Подтвердить",
    )
    cfg = ui.stock_config()
    source = cfg["download"]["sources"][0]
    cfg["download"]["archive_dir"] = str(tmp_path)
    ui.stock_file().write_text(json.dumps(cfg), encoding="utf-8")
    page = walk(page, "Поставщики", "New", "Просмотр")
    assert "пока нет" in page["text"]
    prefix = source["output_name"][:-4]
    for year in [2026, 2025]:
        (tmp_path / f"{prefix}_{year}-01-01_06-00-00.csv").write_text(
            "Артикул;Наименование;Доступно\nA;Товар;20\nB;;10\n", encoding="utf-8"
        )
    page = step(page, "Просмотр")
    assert "2026-01-01" in page["text"]
    page = walk(page, "Количество", "3 · Доступно", "Проверка заполненности", "2 · Наименование")
    assert "A · 20" in page["text"] and "пустая колонка фильтра" in page["text"]
    assert ui.stock_config() == cfg
    walk(page, "К параметрам", "Сравнить", "Подтвердить")
    variant = ui.stock_config()["processing"]["rules"][0]["variants"][0]
    assert variant["data_columns"] == [3]
    assert variant["extra_filter_col"] == 2


def test_download_dry_run(setup, monkeypatch):
    from extensions import supplier_stock_files as stock
    from lib.supplier_trial import PublicReader

    data = "Отчёт;;\nКод;Название;Количество\nA;Товар;9\nB;Другой;0\nC;Товар;2\n"
    monkeypatch.setattr(PublicReader, "read", lambda *a: data.encode())
    monkeypatch.setattr(stock, "_write_output_file", lambda *a: pytest.fail("unexpected write"))
    monkeypatch.setattr(
        stock, "_transfer_processed_outputs", lambda *a: pytest.fail("unexpected transfer")
    )
    page = walk(
        send(),
        "Поставщики",
        "Добавить",
        "Файл",
        "=New",
        "=https://example.org/a.csv",
        "csv",
        "Скачать пробу",
        "Применить предложение",
        "Пробная обработка",
    )
    assert "A · 9" in page["text"] and "C · 2" in page["text"]
    assert "исключено значений 1" in page["text"]
    assert not ui.stock_file().exists()
    page = walk(page, "К параметрам", "Сравнить")
    assert "Первая строка товаров · — → 3" in page["text"]
    assert not ui.stock_file().exists()


def test_directory_read_only(tmp_path):
    from lib.supplier_trial import check_directories

    cfg = {"resources": [dict(name="Store", unc_path=str(tmp_path), password="secret")]}
    draft = {"kind": "download", "values": {"upload_subdir": "Stock"}}
    text = check_directories(cfg, draft)
    assert "недоступен" in text and "secret" not in text
    assert not list(tmp_path.iterdir())
    (tmp_path / "Stock").mkdir()
    assert "чтение доступно" in check_directories(cfg, draft)
    assert not list((tmp_path / "Stock").iterdir())


def test_ambiguous_warehouse():
    from lib.supplier_preview import suggest

    headers = {1: "Артикул", 3: "Номенклатура", 6: "Москва / Доступно", 7: "Итого / Доступно"}
    rows = [[], ["Группа", "", "", "", "", "30"], ["A", "", "Товар", "", "", "20"]]
    result = suggest(headers, rows, 0, {"quantity": "6, 6", "article_col": "1", "data_row": "2"})
    assert result == {"data_row": "3"}


def test_trial_rejects_nonpublic(monkeypatch):
    from lib import supplier_trial as trial

    monkeypatch.setattr(
        trial.socket, "getaddrinfo", lambda *a, **kw: [(None, None, None, None, ("127.0.0.1", 80))]
    )
    monkeypatch.setattr(
        trial.socket, "create_connection", lambda *a: pytest.fail("unexpected connection")
    )
    with pytest.raises(ValueError):
        trial.PublicReader().read("http://example.org/a.csv")


def test_stale_download(setup, monkeypatch):
    from lib import supplier_trial

    def concurrent(values):
        walk(send(), "Отменить")
        return "sample", [["Code"]]

    monkeypatch.setattr(supplier_trial, "download_sample", concurrent)
    page = walk(
        send(),
        "Поставщики",
        "Добавить",
        "Файл",
        "=New",
        "=https://example.org/a.csv",
        "csv",
        "Скачать пробу",
    )
    assert "Результат отброшен" in page["text"]
    assert not ui.stock_file().exists()


def test_web(setup, monkeypatch):
    pytest.importorskip("flask")
    from core import users
    from extensions import web_interface as web

    monkeypatch.setattr(users.user_registry, "resolve_user", lambda *_: ADMIN)
    token = {"auth_type": "db", "token_id": 7, "device_id": "test"}
    monkeypatch.setattr(web, "_validate_mobile_token", lambda _: (True, token))
    monkeypatch.setenv("COMDONE_TUNNEL_TOKEN_IDS", "8")

    def post(action):
        return web.app.test_client().post("/v1/settings/objects", json={"action": action})

    assert post("").status_code == 403
    monkeypatch.setenv("COMDONE_TUNNEL_TOKEN_IDS", "7")
    assert post(None).status_code == 400
    assert post("").get_json()["buttons"][0]["label"] == "Серверы"


def test_matrix(setup, monkeypatch):
    from lib import tunnel_control
    from lib.matrix_commands import MatrixCommandBot

    monkeypatch.setattr(
        tunnel_control,
        "matrix_actor",
        lambda room, sender: ADMIN if sender == "@admin:test" else None,
    )

    def run(sender):
        return asyncio.run(MatrixCommandBot._route_command(None, "!objects", sender, "!room"))[1]

    assert "Серверы" in run("@admin:test")
    assert "⛔" in run("@guest:test")
