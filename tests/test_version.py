"""版本号单一真源：包报出的版本必须与 pyproject.toml 一致。"""
from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path

import mskit


def _version_from_pyproject() -> str:
    pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    return data["project"]["version"]


def test_package_version_matches_pyproject():
    expected = _version_from_pyproject()
    assert mskit.get_version() == expected
    assert mskit.__version__ == expected


def test_get_version_falls_back_when_not_installed(monkeypatch):
    def _raise_not_found(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", _raise_not_found)

    assert mskit.get_version() == "0.0.0+unknown"


def test_public_exports_include_v020_apis():
    expected = {
        "desktop_dir",
        "default_diagnostic_zip_path",
        "reveal_in_file_manager",
        "ActionLog",
        "cleanup_old_action_logs",
        "read_action_log_file",
        "actionlog",
    }
    assert expected.issubset(set(mskit.__all__))
    for name in expected:
        assert hasattr(mskit, name)


def test_public_exports_include_v030_apis():
    expected = {
        "files",
        "FileBusyError",
        "atomic_output",
        "atomic_write_bytes",
        "atomic_write_text",
        "atomic_write_json",
        "is_file_locked",
        "open_path",
        "config",
        "ConfigStore",
        "preflight",
        "PreflightItem",
        "PreflightReport",
        "check_path_accessible",
        "check_tcp_reachable",
        "run_preflight",
        "cancel",
        "TaskCancelled",
        "CancelToken",
    }
    assert expected.issubset(set(mskit.__all__))
    for name in expected:
        assert hasattr(mskit, name)
