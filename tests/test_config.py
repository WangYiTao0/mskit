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
