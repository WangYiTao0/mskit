"""mskit.config 单元测试：默认值深合并、坏文件自动备份、原子写盘与一键重置。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mskit.config import ConfigStore


def test_config_store_default_location_uses_data_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MSLAUNCHPAD_DATA_DIR", str(tmp_path / "app_data"))
    store = ConfigStore({"theme": "light"}, filename="prefs.json")

    assert store.path == tmp_path / "app_data" / "prefs.json"
    assert store.path.parent.is_dir()


def test_config_store_load_missing_returns_deep_copy(tmp_path: Path):
    defaults = {"theme": "light", "export": {"auto_open": True, "columns": ["a", "b"]}}
    store = ConfigStore(defaults, path=tmp_path / "config.json")

    loaded = store.load()
    assert loaded == defaults
    loaded["export"]["columns"].append("c")
    assert store.load()["export"]["columns"] == ["a", "b"]


def test_config_store_deep_merges_missing_keys_and_preserves_user_values(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "theme": "dark",
                "export": {"auto_open": False},
                "custom_flag": 42,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = ConfigStore(
        {
            "theme": "light",
            "language": "zh-CN",
            "export": {"auto_open": True, "indent": 2},
        },
        path=cfg_path,
    )

    loaded = store.load()
    assert loaded == {
        "theme": "dark",
        "language": "zh-CN",
        "export": {"auto_open": False, "indent": 2},
        "custom_flag": 42,
    }


def test_config_store_backs_up_corrupt_json_and_falls_back(tmp_path: Path):
    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text("{broken json...", encoding="utf-8")

    defaults = {"retries": 3}
    store = ConfigStore(defaults, path=cfg_path)

    loaded = store.load()
    assert loaded == defaults
    assert not cfg_path.exists()

    backups = list(tmp_path.glob("settings.corrupt-*.json"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{broken json..."


def test_config_store_backs_up_non_dict_top_level_json(tmp_path: Path):
    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text("[1, 2, 3]", encoding="utf-8")

    store = ConfigStore({"enabled": True}, path=cfg_path)
    assert store.load() == {"enabled": True}

    backups = list(tmp_path.glob("settings.corrupt-*.json"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "[1, 2, 3]"


def test_config_store_save_update_and_reset(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    defaults = {"theme": "light", "export": {"auto_open": True, "format": "xlsx"}}
    store = ConfigStore(defaults, path=cfg_path)

    updated = store.update({"export": {"auto_open": False}})
    assert updated == {"theme": "light", "export": {"auto_open": False, "format": "xlsx"}}
    assert json.loads(cfg_path.read_text(encoding="utf-8")) == updated

    # 再次 update 保留前次修改
    updated2 = store.update({"theme": "dark"})
    assert updated2 == {"theme": "dark", "export": {"auto_open": False, "format": "xlsx"}}

    # reset 一键恢复默认并落盘
    reset_cfg = store.reset()
    assert reset_cfg == defaults
    assert json.loads(cfg_path.read_text(encoding="utf-8")) == defaults

    with pytest.raises(TypeError):
        store.save(["not-a-dict"])  # type: ignore[arg-type]


def test_config_store_loads_utf8_bom_without_treating_as_corrupt(tmp_path: Path):
    cfg_path = tmp_path / "settings.json"
    bom_payload = "\ufeff" + json.dumps({"theme": "dark", "export": {"auto_open": False}})
    cfg_path.write_bytes(bom_payload.encode("utf-8"))

    defaults = {"theme": "light", "export": {"auto_open": True, "indent": 2}}
    store = ConfigStore(defaults, path=cfg_path)

    loaded = store.load()
    assert loaded == {"theme": "dark", "export": {"auto_open": False, "indent": 2}}
    assert cfg_path.exists()
    assert list(tmp_path.glob("settings.corrupt-*.json")) == []


def test_config_store_concurrent_updates_do_not_lose_keys(tmp_path: Path):
    import threading

    cfg_path = tmp_path / "concurrent.json"
    store = ConfigStore({"flags": {}}, path=cfg_path)
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5)
            store.update({"flags": {f"k{idx}": idx}})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    final_cfg = store.load()
    assert final_cfg["flags"] == {f"k{i}": i for i in range(8)}
