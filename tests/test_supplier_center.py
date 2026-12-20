import pytest

from extensions import supplier_stock_files as stock
from lib import object_settings as ui, supplier_center as center


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    cfg = stock.normalize_supplier_stock_config(
        {
            "download": {
                "reports_file": str(tmp_path / "reports.jsonl"),
                "temp_dir": str(tmp_path / "tmp"),
                "archive_dir": str(tmp_path / "archive"),
                "sources": [
                    {"name": "A", "id": "a", "url": ""},
                    {"name": "B", "id": "b", "url": ""},
                    {"name": "C", "id": "c", "enabled": False},
                ],
            },
            "mail": {"sources": [{"name": "Mail", "id": "m"}]},
        }
    )
    monkeypatch.setattr(ui, "DATA_DIR", tmp_path)
    monkeypatch.setattr(center, "DATA_DIR", tmp_path)
    monkeypatch.setattr(stock, "get_supplier_stock_config", lambda: cfg)
    monkeypatch.setattr(stock.extension_manager, "is_extension_enabled", lambda *a: True)
    return cfg


def test_retry_success(cfg, monkeypatch):
    seen = []
    cfg["download"]["sources"][0]["url"] = "https://example.org/sample"

    def download(source, path, *args):
        assert center.snapshot()[0]["phase"] == "Получение"
        seen.append(source["id"])
        path.write_text("test", encoding="utf-8")
        return {"success": True}

    def process(*args):
        assert center.snapshot()[0]["phase"] == "Обработка"
        return {"status": "success", "transfer": {"status": "error"}}

    monkeypatch.setattr(stock, "_download_http", download)
    monkeypatch.setattr(stock, "_process_supplier_stock_file", process)
    monkeypatch.setattr(stock, "cleanup_supplier_stock_archives", lambda *a: pytest.fail("cleanup"))
    center.enqueue(cfg, "a", center.fingerprint(cfg), 1)
    center.execute(stock._fetch_sources, retry=True)
    assert seen == ["a"] and center.snapshot()[0]["errors"] == 1


def test_full_run_covers_pending_and_expiry(cfg, monkeypatch):
    center.enqueue(cfg, "a", center.fingerprint(cfg), 1)
    stock.run_supplier_stock_fetch()
    assert not center.snapshot()[1]
    center.enqueue(cfg, "a", center.fingerprint(cfg), 1)
    monkeypatch.setattr(center, "TTL", -1)
    center.execute(lambda *_: pytest.fail("expired"), retry=True)
    assert "устарел" in center.snapshot()[0]["phase"]


def test_single_retry(cfg):
    actor = {"id": 5, "role": "admin", "enabled": True}

    def click(page, label):
        return ui.interact(actor, next(b["action"] for b in page["buttons"] if label in b["label"]))

    p = click(ui.interact(actor), "Центр")
    p = click(p, " A")
    p = click(p, "Повторить")
    assert not center.snapshot()[1]
    result = click(p, "Подтвердить")
    assert "Запрос принят" in result["text"]
    assert center.snapshot()[1]["key"] == "a"
    assert "устарел" in click(p, "Подтвердить")["text"]
    outcome = center.execute(stock._fetch_sources, retry=True)
    assert [r["source_id"] for r in outcome["results"]] == ["a"]
    assert not center.snapshot()[1]
    assert center.snapshot()[0]["errors"] == 1
    assert center.execute(stock._fetch_sources, retry=True) is None
    assert "Ошибка · получение" in ui.interact(actor)["text"]


def test_busy_and_changed(cfg):
    with center.run_lock(0):
        with pytest.raises(ValueError):
            center.enqueue(cfg, "a", center.fingerprint(cfg), 1)
    center.enqueue(cfg, "b", center.fingerprint(cfg), 1)
    with pytest.raises(ValueError):
        center.enqueue(cfg, "a", center.fingerprint(cfg), 1)
    cfg["download"]["sources"][1]["url"] = "changed"
    center.execute(lambda *_: pytest.fail("changed"), retry=True)
    assert "изменились" in center.snapshot()[0]["phase"]
    for key in ["c", "m"]:
        with pytest.raises(ValueError):
            center.enqueue(cfg, key, center.fingerprint(cfg), 1)


def test_progress(cfg):
    def fetch(config, sources, state):
        assert center.snapshot()[0]["active"]
        assert state["total"] == 2
        return stock._fetch_sources(config, sources, state)

    center.execute(fetch)
    state, _ = center.snapshot()
    assert state["done"] == state["errors"] == 2
    assert not state["active"]
    assert center.current_run.get() is None


def test_history(cfg):
    for i in range(7):
        stock.append_supplier_stock_report(
            {
                "source_id": "m",
                "source_kind": "mail",
                "timestamp": str(i),
                "status": "success",
                "processing": {"transfer": {"status": "error"}},
                "error": "secret",
            }
        )
    text, buttons, _ = center.center_screen({"selected": ["mail", "m"]})
    assert "secret" not in text and text.count("Ошибка · выгрузка") == 5
    assert not any("Повторить" in label for label, _ in buttons)
