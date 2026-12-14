"""mskit.files 单元测试：原子写盘、异常清理、占用转译、锁检测与静默打开。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mskit import files
from mskit.files import (
    FileBusyError,
    atomic_output,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    is_file_locked,
    open_path,
)


def test_atomic_output_writes_and_fsyncs_without_leftover_tmp(tmp_path: Path, monkeypatch):
    target = tmp_path / "nested" / "report.txt"
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)

    with atomic_output(target, mode="w", encoding="utf-8") as fh:
        fh.write("第一行\n第二行\n")

    assert target.read_text(encoding="utf-8") == "第一行\n第二行\n"
    assert len(fsync_calls) == 1
    assert [p.name for p in target.parent.iterdir()] == ["report.txt"]


def test_atomic_output_cleans_tmp_on_exception_and_keeps_original(tmp_path: Path):
    target = tmp_path / "data.bin"
    target.write_bytes(b"original")

    with pytest.raises(RuntimeError, match="写入中断"), atomic_output(target, mode="wb") as fh:
        fh.write(b"partial-broken")
        raise RuntimeError("写入中断")

    assert target.read_bytes() == b"original"
    assert [p.name for p in tmp_path.iterdir()] == ["data.bin"]


def test_atomic_output_translates_permission_error_to_file_busy(tmp_path: Path, monkeypatch):
    target = tmp_path / "月报汇总.xlsx"
    target.write_bytes(b"old")

    def _raise_perm(src: str | Path, dst: str | Path) -> None:
        raise PermissionError(13, "Permission denied", str(dst))

    monkeypatch.setattr(os, "replace", _raise_perm)

    with pytest.raises(FileBusyError) as exc_info, atomic_output(target, mode="wb") as fh:
        fh.write(b"new-content")

    err = exc_info.value
    assert isinstance(err, OSError)
    assert err.path == target
    assert "月报汇总.xlsx" in str(err)
    assert "占用" in str(err)
    # 临时文件必须被清理
    assert [p.name for p in tmp_path.iterdir()] == ["月报汇总.xlsx"]


@pytest.mark.parametrize("winerror_code", [5, 32, 33])
def test_atomic_output_translates_winerror_busy_codes(
    tmp_path: Path, monkeypatch, winerror_code: int
):
    target = tmp_path / "导出表.xlsx"

    class _FakeWinOSError(OSError):
        def __init__(self, code: int) -> None:
            super().__init__(f"winerror={code}")
            self.winerror = code

    def _raise_win_busy(src: str | Path, dst: str | Path) -> None:
        raise _FakeWinOSError(winerror_code)

    monkeypatch.setattr(os, "replace", _raise_win_busy)

    with pytest.raises(FileBusyError) as exc_info:
        atomic_write_bytes(target, b"abc")

    assert exc_info.value.path == target
    assert "导出表.xlsx" in str(exc_info.value)
    assert list(tmp_path.iterdir()) == []


def test_atomic_write_helpers(tmp_path: Path):
    bin_path = atomic_write_bytes(tmp_path / "a.bin", b"\x00\x01\x02")
    assert bin_path.read_bytes() == b"\x00\x01\x02"

    txt_path = atomic_write_text(tmp_path / "b.txt", "中文文本")
    assert txt_path.read_text(encoding="utf-8") == "中文文本"

    json_path = atomic_write_json(tmp_path / "c.json", {"标题": "周报", "数量": 3})
    raw = json_path.read_text(encoding="utf-8")
    assert "周报" in raw
    assert json.loads(raw) == {"标题": "周报", "数量": 3}


def test_is_file_locked_basic_and_posix_flock(tmp_path: Path):
    missing = tmp_path / "not_here.xlsx"
    assert is_file_locked(missing) is False
    assert is_file_locked(tmp_path) is False

    sample = tmp_path / "sample.txt"
    sample.write_text("hello", encoding="utf-8")
    assert is_file_locked(sample) is False

    if sys.platform != "win32":
        import fcntl

        with sample.open("r+b") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                assert is_file_locked(sample) is True
            finally:
                fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        assert is_file_locked(sample) is False


def test_open_path_silent_in_pytest_and_headless_envs(tmp_path: Path, monkeypatch):
    sample = tmp_path / "report.txt"
    sample.write_text("ok", encoding="utf-8")

    # pytest 默认设置了 PYTEST_CURRENT_TEST，应直接静默返回 False
    assert open_path(sample) is False

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    for env_key in ("MSLAUNCHPAD_SCHEDULED", "APP_SMOKE"):
        monkeypatch.setenv(env_key, "1")
        assert open_path(sample) is False
        monkeypatch.delenv(env_key, raising=False)


def test_open_path_dispatches_when_interactive(tmp_path: Path, monkeypatch):
    sample = tmp_path / "report.txt"
    sample.write_text("ok", encoding="utf-8")

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("MSLAUNCHPAD_SCHEDULED", raising=False)
    monkeypatch.delenv("APP_SMOKE", raising=False)

    # 不存在的文件不弹窗直接返回 False
    assert open_path(tmp_path / "missing.txt") is False

    launched: list[list[str]] = []

    def _fake_popen(cmd: list[str], *, shell: bool = False) -> object:
        assert shell is False
        launched.append(cmd)
        return object()

    if sys.platform == "win32":
        started: list[str] = []
        monkeypatch.setattr(os, "startfile", started.append, raising=False)
        assert open_path(sample) is True
        assert started == [str(sample.resolve())]
    else:
        monkeypatch.setattr(subprocess, "Popen", _fake_popen)
        assert open_path(sample) is True
        assert len(launched) == 1
        assert launched[0][-1] == str(sample.resolve())

    # 覆盖内部异常静默降级
    monkeypatch.setattr(files.Path, "resolve", lambda _self: (_ for _ in ()).throw(OSError("boom")))
    assert open_path(sample) is False


def test_atomic_output_does_not_misclassify_user_block_permission_error(tmp_path: Path):
    target = tmp_path / "export.csv"
    target.write_text("old\n", encoding="utf-8")

    with pytest.raises(PermissionError) as exc_info, atomic_output(target, mode="w") as fh:
        fh.write("partial\n")
        raise PermissionError(13, "读取来源文件无权限", "source.csv")

    assert not isinstance(exc_info.value, FileBusyError)
    assert "读取来源文件无权限" in str(exc_info.value)
    assert target.read_text(encoding="utf-8") == "old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["export.csv"]


def test_atomic_output_and_json_preserve_lf_newlines(tmp_path: Path, monkeypatch):
    captured_kwargs: list[dict[str, object]] = []
    real_ntf = files.tempfile.NamedTemporaryFile

    def _spy_ntf(*args, **kwargs):
        captured_kwargs.append(dict(kwargs))
        return real_ntf(*args, **kwargs)

    monkeypatch.setattr(files.tempfile, "NamedTemporaryFile", _spy_ntf)

    txt_path = atomic_write_text(tmp_path / "lf.txt", "line1\nline2\n")
    json_path = atomic_write_json(tmp_path / "lf.json", {"a": 1, "b": "中文"})

    assert captured_kwargs[0].get("newline") == "\n"
    assert captured_kwargs[1].get("newline") == "\n"
    assert b"\r\n" not in txt_path.read_bytes()
    assert b"\r\n" not in json_path.read_bytes()
    assert json_path.read_bytes().endswith(b"\n")
