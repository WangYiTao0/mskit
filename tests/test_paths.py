"""mskit.paths 测试：MSLAUNCHPAD_DATA_DIR 优先级、空串处理、冻结态回退与 ensure 安全建目录。"""
from __future__ import annotations

import sys
from pathlib import Path

from mskit.paths import DATA_DIR_ENV, data_dir, logs_dir


def test_data_dir_prefers_env_var_and_strips_whitespace(monkeypatch, tmp_path: Path):
    target = tmp_path / "env_data"
    monkeypatch.setenv(DATA_DIR_ENV, f"  {target}  ")

    assert data_dir(fallback=tmp_path / "fallback") == target
    assert logs_dir(base_dir=tmp_path / "fallback") == target / "logs"


def test_data_dir_treats_blank_or_empty_env_as_unset(monkeypatch, tmp_path: Path):
    fallback = tmp_path / "fb"
    monkeypatch.setenv(DATA_DIR_ENV, "   ")

    assert data_dir(fallback=fallback) == fallback

    monkeypatch.setenv(DATA_DIR_ENV, "")
    assert data_dir(fallback=fallback) == fallback


def test_data_dir_falls_back_to_cwd_in_source_mode(monkeypatch, tmp_path: Path):
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.chdir(tmp_path)

    assert data_dir().resolve() == tmp_path.resolve()
    assert logs_dir().resolve() == (tmp_path / "logs").resolve()


def test_data_dir_falls_back_to_executable_parent_when_frozen(monkeypatch, tmp_path: Path):
    fake_exe = tmp_path / "app" / "MyTool.exe"
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))

    assert data_dir() == fake_exe.parent
    assert logs_dir() == fake_exe.parent / "logs"


def test_data_dir_ignores_blank_string_fallback(monkeypatch, tmp_path: Path):
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.chdir(tmp_path)

    assert data_dir(fallback="   ").resolve() == tmp_path.resolve()


def test_ensure_creates_directories_and_never_raises_when_blocked(monkeypatch, tmp_path: Path):
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    fresh = tmp_path / "nested" / "data"
    assert not fresh.exists()

    got = data_dir(fallback=fresh, ensure=True)
    assert got == fresh
    assert fresh.is_dir()

    got_logs = logs_dir(base_dir=fresh, ensure=True)
    assert got_logs == fresh / "logs"
    assert got_logs.is_dir()

    # 路径被同名普通文件占住时，ensure=True 绝不抛异常，仍返回目标 Path。
    blocker = tmp_path / "blocker_file"
    blocker.write_text("occupied", encoding="utf-8")
    blocked_data = data_dir(fallback=blocker / "sub", ensure=True)
    assert blocked_data == blocker / "sub"
    blocked_logs = logs_dir(base_dir=blocker, ensure=True)
    assert blocked_logs == blocker / "logs"
