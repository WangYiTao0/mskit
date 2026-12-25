"""mskit.diag 测试：路径与用户名脱敏、环境采集、诊断 zip 打包与大小裁剪。"""
from __future__ import annotations

import datetime as dt
import getpass
import importlib.metadata
import json
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

import mskit.diag as diag_mod
from mskit.actionlog import ActionLog
from mskit.diag import (
    DIAG_DIR_ENV,
    DiagnosticResult,
    collect_env_info,
    default_diagnostic_zip_path,
    export_diagnostic_zip,
    redact_text,
    reveal_in_file_manager,
)
from mskit.paths import DATA_DIR_ENV
from mskit.runlog import RunLog


@pytest.fixture(autouse=True)
def _isolate_diag_dir_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离外部 MSKIT_DIAG_DIR，避免默认路径测试受调用环境影响。"""
    monkeypatch.delenv(DIAG_DIR_ENV, raising=False)


def test_redact_text_masks_paths_usernames_and_extra_secrets(monkeypatch):
    monkeypatch.setattr(getpass, "getuser", lambda: "David.Wang3")
    monkeypatch.setenv("USER", "wangyt")
    monkeypatch.setenv("USERNAME", "David.Wang3")

    sample = (
        r"员工 David.Wang3 打开 C:\Users\David.Wang3\Desktop\报表.xlsx 失败，"
        "备用路径 C:/Users/Alice/data.csv，Mac 路径 /Users/wangyt/Repo/tool，"
        "Linux 路径 /home/deploy_bot/app，账号 wangyt@corp.com，"
        "密钥 TOKEN-SECRET-888。"
    )

    got = redact_text(sample, extra_secrets=["TOKEN-SECRET-888"])

    assert "David.Wang3" not in got
    assert "Alice" not in got
    assert "wangyt" not in got
    assert "deploy_bot" not in got
    assert "TOKEN-SECRET-888" not in got
    assert r"<USER_HOME>\Desktop\报表.xlsx" in got
    assert "<USER_HOME>/data.csv" in got
    assert "<USER_HOME>/Repo/tool" in got
    assert "<USER_HOME>/app" in got
    assert "<USER>@corp.com" in got
    assert "<REDACTED>" in got


def test_redact_text_skips_short_username_for_plain_words_but_redacts_paths(monkeypatch):
    monkeypatch.setattr(getpass, "getuser", lambda: "ab")
    monkeypatch.setenv("USER", "ab")
    monkeypatch.setenv("USERNAME", "ab")

    sample = r"about table /Users/ab/work/a.txt and C:\Users\ab\cfg.json"
    got = redact_text(sample)

    assert "about table" in got
    assert "<USER_HOME>/work/a.txt" in got
    assert r"<USER_HOME>\cfg.json" in got
    assert "/Users/ab" not in got
    assert r"C:\Users\ab" not in got


def test_collect_env_info_includes_expected_fields_and_redacts_extra(monkeypatch):
    monkeypatch.setattr(getpass, "getuser", lambda: "David.Wang3")
    monkeypatch.setenv("USER", "David.Wang3")
    real_version = importlib.metadata.version

    def fake_version(name: str) -> str:
        if name == "msui":
            raise importlib.metadata.PackageNotFoundError("msui")
        return real_version(name)

    monkeypatch.setattr(importlib.metadata, "version", fake_version)

    info = collect_env_info(
        app_id="pqpr",
        app_version="1.4.0",
        extra={
            "posix_dir": PurePosixPath("/Users/David.Wang3/work"),
            "win_dir": PureWindowsPath(r"C:\Users\David.Wang3\work"),
            "home_sub": Path.home() / "work",
            "owner": "David.Wang3",
        },
        extra_secrets=["EMP-9527"],
    )

    assert info["app_id"] == "pqpr"
    assert info["app_version"] == "1.4.0"
    assert info["mskit_version"]
    assert info["msui_version"] is None
    assert info["python_version"]
    assert info["platform"]
    assert isinstance(info["frozen"], bool)
    assert "T" in info["generated_at"]
    assert info["extra"]["posix_dir"] == "<USER_HOME>/work"
    assert info["extra"]["win_dir"] == r"<USER_HOME>\work"
    assert info["extra"]["home_sub"].startswith("<USER_HOME>")
    assert info["extra"]["owner"] == "<USER>"


def test_export_diagnostic_zip_redacts_chinese_logs_and_respects_max_days(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setattr(getpass, "getuser", lambda: "David.Wang3")
    monkeypatch.setenv("USER", "David.Wang3")

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    for day in ("2026-12-01", "2026-12-05", "2026-12-06", "2026-12-07", "2026-12-08"):
        (log_dir / f"{day}.log").write_text(
            f"{day} 09:00:00 [信息]\n    用户 David.Wang3 处理 C:\\Users\\David.Wang3\\{day}.xlsx 密钥=KEY123\n",
            encoding="utf-8",
        )
    # 非按天日志不打进诊断包
    (log_dir / "random.txt").write_text("ignored", encoding="utf-8")

    out_zip = tmp_path / "out" / "diag.zip"
    result = export_diagnostic_zip(
        out_zip,
        app_id="pqpr",
        app_version="2.0.0",
        log_dir=log_dir,
        max_days=3,
        extra_info={"operator": "David.Wang3"},
        extra_secrets=["KEY123"],
    )

    assert isinstance(result, DiagnosticResult)
    assert result.zip_path == out_zip
    assert out_zip.is_file()
    assert result.redacted is True
    assert result.truncated is False
    assert result.size_bytes == out_zip.stat().st_size
    assert result.log_files == [
        "logs/2026-12-06.log",
        "logs/2026-12-07.log",
        "logs/2026-12-08.log",
    ]
    json.dumps(result.to_dict())

    with zipfile.ZipFile(out_zip) as zf:
        names = zf.namelist()
        assert names == [
            "summary.json",
            "timeline.txt",
            "logs/2026-12-06.log",
            "logs/2026-12-07.log",
            "logs/2026-12-08.log",
        ]
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["env"]["app_id"] == "pqpr"
        assert summary["env"]["extra"]["operator"] == "<USER>"
        assert summary["truncated"] is False
        assert summary["action_files"] == []
        assert summary["files"] == names

        latest_log = zf.read("logs/2026-12-08.log").decode("utf-8")
        assert "David.Wang3" not in latest_log
        assert "KEY123" not in latest_log
        assert "<USER>" in latest_log
        assert r"<USER_HOME>\2026-12-08.xlsx" in latest_log
        assert "<REDACTED>" in latest_log


def test_export_diagnostic_zip_truncates_by_max_bytes_prioritizing_newest_logs(tmp_path: Path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "2026-12-06.log").write_text("旧日志-" * 80, encoding="utf-8")
    (log_dir / "2026-12-07.log").write_text("中间日志-" * 80, encoding="utf-8")
    (log_dir / "2026-12-08.log").write_text("最新日志尾部标志-\n" * 40, encoding="utf-8")

    out_zip = tmp_path / "capped.zip"
    max_bytes = 300
    result = export_diagnostic_zip(
        out_zip,
        app_id="demo",
        app_version="0.1.0",
        log_dir=log_dir,
        max_days=7,
        max_bytes=max_bytes,
    )

    assert result.truncated is True
    assert result.log_files == ["logs/2026-12-08.log"]

    with zipfile.ZipFile(out_zip) as zf:
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["truncated"] is True
        assert summary["truncation_note"]
        assert "logs/2026-12-06.log" in summary["omitted_files"]
        assert "logs/2026-12-07.log" in summary["omitted_files"]
        assert summary["partially_truncated_files"] == ["logs/2026-12-08.log"]

        raw_bytes = zf.read("logs/2026-12-08.log")
        assert len(raw_bytes) <= max_bytes
        decoded = raw_bytes.decode("utf-8")
        assert "最新日志尾部标志" in decoded


def test_export_diagnostic_zip_succeeds_without_log_dir_and_uses_default_output_path(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "appdata"))
    monkeypatch.setattr(diag_mod, "desktop_dir", lambda: None)

    result = export_diagnostic_zip(
        app_id="demo-tool",
        app_version="0.1.0",
        log_dir=tmp_path / "nonexistent_logs",
    )

    assert result.zip_path.is_file()
    assert result.zip_path.parent == tmp_path / "appdata" / "diag"
    assert result.zip_path.name.startswith("demo-tool-diag-")
    assert result.log_files == []
    assert result.truncated is False
    assert result.revealed is False
    assert result.to_dict()["revealed"] is False

    with zipfile.ZipFile(result.zip_path) as zf:
        assert zf.namelist() == ["summary.json", "timeline.txt"]
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["log_files"] == []
        assert summary["action_files"] == []
        assert "暂无操作记录" in zf.read("timeline.txt").decode("utf-8")


def test_redact_text_handles_json_escaped_paths_and_custom_home(monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/srv/profiles/staff_a")))
    monkeypatch.setattr(getpass, "getuser", lambda: "staff_a")
    monkeypatch.setenv("USER", "staff_a")
    monkeypatch.setenv("USERNAME", "")

    sample = (
        '{"win": "C:\\\\Users\\\\Bob\\\\doc.txt", '
        '"custom": "/srv/profiles/staff_a/cache/x.db"}'
    )
    got = redact_text(sample)

    assert "Bob" not in got
    assert "staff_a" not in got
    assert "<USER_HOME>" in got


def test_collect_env_info_reads_installed_msui_version(monkeypatch):
    real_version = importlib.metadata.version

    def fake_version(name: str) -> str:
        if name == "msui":
            return "0.16.1"
        return real_version(name)

    monkeypatch.setattr(importlib.metadata, "version", fake_version)
    info = collect_env_info(app_id="demo", app_version="1.0.0")
    assert info["msui_version"] == "0.16.1"


@pytest.mark.parametrize("home", [
    r"C:\Users\Alice Smith", "C:/Users/Alice Smith", "/Users/Alice Smith",
    r"\\server\Users\Alice", r"\\?\C:\Users\Alice Smith",
    r"\\?\UNC\server\Users\Alice",
])
@pytest.mark.parametrize("suffix", ["/file.txt", '"', "\n", ""])
def test_home_paths_with_spaces_and_unc(home, suffix):
    assert redact_text(home + suffix) == "<USER_HOME>" + suffix


def test_env_secrets_iterator_redacts_every_field():
    info = collect_env_info("secret-xyz", "secret-xyz",
                            extra={"secret-xyz": ["secret-xyz", "secret-xyz"]},
                            extra_secrets=iter(["secret-xyz"]))
    assert "secret-xyz" not in json.dumps(info)
    assert info["extra"]["<REDACTED>"] == ["<REDACTED>", "<REDACTED>"]


@pytest.mark.parametrize("budget", [0, 301])
def test_log_read_is_bounded_and_stops_at_budget(tmp_path, monkeypatch, budget):
    newest = tmp_path / "2026-12-08.log"
    newest.write_bytes(("私密旧内容\n" * 100000 + "最新内容\n" * 100).encode())
    older = tmp_path / "2026-12-07.log"
    older.write_text("older")
    real_open = Path.open
    reads = []

    class BoundedReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def seek(self, *args):
            return self.stream.seek(*args)

        def tell(self):
            return self.stream.tell()

        def read(self, size=-1):
            assert 0 <= size <= budget
            reads.append(size)
            return self.stream.read(size)

    def guarded_open(path, *args, **kwargs):
        if path in (newest, older):
            assert budget > 0
            assert path == newest
            assert args == ("rb",)
            return BoundedReader(real_open(path, *args, **kwargs))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    result = export_diagnostic_zip(tmp_path / "out.zip", app_id="demo", app_version="1",
                                   log_dir=tmp_path, max_bytes=budget)
    assert result.truncated
    with zipfile.ZipFile(result.zip_path) as archive:
        summary = json.loads(archive.read("summary.json"))
        assert "logs/2026-12-07.log" in summary["omitted_files"]
        if budget:
            payload = archive.read("logs/2026-12-08.log")
            assert len(payload) <= budget
            assert "最新内容" in payload.decode("utf-8")
            assert "\ufffd" not in payload.decode("utf-8")
            assert summary["partially_truncated_files"] == ["logs/2026-12-08.log"]
        else:
            assert not result.log_files
    assert sum(reads) <= budget


@pytest.mark.parametrize("stage", ["write", "replace"])
def test_atomic_zip_failure_preserves_existing_target(tmp_path, monkeypatch, stage):
    import mskit.diag as diag

    target = tmp_path / "existing.zip"
    target.write_bytes(b"original archive")
    before = set(tmp_path.iterdir())

    def fail(*args, **kwargs):
        raise OSError("simulated failure")

    if stage == "write":
        monkeypatch.setattr(zipfile.ZipFile, "writestr", fail)
    else:
        monkeypatch.setattr(diag.os, "replace", fail)
    with pytest.raises(OSError, match="诊断包"):
        export_diagnostic_zip(target, app_id="demo", app_version="1", log_dir=tmp_path)
    assert target.read_bytes() == b"original archive"
    assert set(tmp_path.iterdir()) == before


def test_diagnostic_ignores_newline_suffixed_filename(tmp_path, monkeypatch):
    from unittest.mock import Mock

    # Windows 禁止真实文件名包含换行；通过目录枚举模拟该输入。
    backing = tmp_path / "odd.log"
    backing.write_text("must not export")
    odd = Mock(wraps=backing)
    odd.name = "2020-01-01.log\n"
    monkeypatch.setattr(Path, "iterdir", lambda self: iter([odd]))
    result = export_diagnostic_zip(tmp_path / "out.zip", app_id="demo", app_version="1",
                                   log_dir=tmp_path)
    assert result.log_files == []


def test_truncated_line_does_not_leak_partial_secret(tmp_path):
    path = tmp_path / "2026-12-08.log"
    path.write_text("x" * 1000 + "secret-xyz\nsafe final line\n", newline="\n")
    result = export_diagnostic_zip(tmp_path / "out.zip", app_id="demo", app_version="1",
                                   log_dir=tmp_path, max_bytes=24,
                                   extra_secrets=["secret-xyz"])
    with zipfile.ZipFile(result.zip_path) as archive:
        assert archive.read("logs/2026-12-08.log") == b"safe final line\n"


def test_atomic_zip_success_replaces_existing_target(tmp_path):
    target = tmp_path / "out.zip"
    target.write_bytes(b"old")
    export_diagnostic_zip(target, app_id="demo", app_version="1", log_dir=tmp_path)
    with zipfile.ZipFile(target) as archive:
        assert archive.namelist() == ["summary.json", "timeline.txt"]
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("home", [
    r"C:\Users\Alice O'Connor",
    r"\\server\Users\Alice O'Connor",
    r"\\?\C:\Users\Alice O'Connor",
    r"\\?\UNC\server\Users\Alice O'Connor",
    "C:/Users/Alice O'Connor",
    "/Users/Alice O'Connor",
])
@pytest.mark.parametrize("suffix", [r"\file.txt", "/file.txt", "", "\n"])
@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_home_paths_with_apostrophe(home, suffix, quote):
    assert redact_text(quote + home + suffix + quote) == quote + "<USER_HOME>" + suffix + quote


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("suffix", [r"\file.txt", ""])
def test_quoted_home_preserves_external_quote(quote, suffix):
    assert redact_text(quote + r"C:\Users\Alice" + suffix + quote) == (
        quote + "<USER_HOME>" + suffix + quote
    )


@pytest.mark.parametrize("file_size", [50, 60])
def test_multiple_logs_share_input_read_budget(tmp_path, monkeypatch, file_size):
    logs = [tmp_path / f"2026-12-{day:02d}.log" for day in (8, 7, 6)]
    secret = "s" * (file_size - 1)
    for path in logs:
        path.write_bytes((secret + "\n").encode())
    real_open = Path.open
    reads = []
    opened = []

    class CountingReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def seek(self, *args):
            return self.stream.seek(*args)

        def read(self, size=-1):
            assert size >= 0
            data = self.stream.read(size)
            reads.append(len(data))
            return data

    def counted_open(path, *args, **kwargs):
        stream = real_open(path, *args, **kwargs)
        if path in logs and args == ("rb",):
            opened.append(path)
            return CountingReader(stream)
        return stream

    monkeypatch.setattr(Path, "open", counted_open)
    result = export_diagnostic_zip(
        tmp_path / "out.zip", app_id="demo", app_version="1", log_dir=tmp_path,
        max_bytes=100, extra_secrets=[secret],
    )
    assert sum(reads) <= 100
    assert reads == [file_size, 100 - file_size]
    assert opened == logs[:2]
    assert result.truncated
    with zipfile.ZipFile(result.zip_path) as archive:
        assert sum(len(archive.read(name)) for name in result.log_files) <= 100
        assert archive.read("logs/2026-12-08.log") == b"<REDACTED>\n"
        summary = json.loads(archive.read("summary.json"))
        assert "logs/2026-12-06.log" in summary["omitted_files"]


def test_default_diagnostic_zip_path_prefers_desktop_and_avoids_same_second_collision(
    monkeypatch, tmp_path: Path
):
    fake_desktop = tmp_path / "Desktop"
    fake_desktop.mkdir()
    monkeypatch.setattr(diag_mod, "desktop_dir", lambda: fake_desktop)

    fixed_now = dt.datetime(2026, 12, 10, 9, 30, 45)
    p1 = default_diagnostic_zip_path("my tool!", now=fixed_now)
    assert p1 == fake_desktop / "my_tool-diag-20261210-093045.zip"

    p1.write_bytes(b"zip1")
    p2 = default_diagnostic_zip_path("my tool!", now=fixed_now)
    assert p2 == fake_desktop / "my_tool-diag-20261210-093045-2.zip"

    p2.write_bytes(b"zip2")
    p3 = default_diagnostic_zip_path("my tool!", now=fixed_now)
    assert p3 == fake_desktop / "my_tool-diag-20261210-093045-3.zip"


def test_default_diagnostic_zip_path_respects_mskit_diag_dir_env(monkeypatch, tmp_path: Path):
    override_dir = tmp_path / "ci-diag-out"
    monkeypatch.setenv("MSKIT_DIAG_DIR", str(override_dir))

    def _forbid_desktop():
        raise AssertionError("设置 MSKIT_DIAG_DIR 时不应查询真实桌面")

    monkeypatch.setattr(diag_mod, "desktop_dir", _forbid_desktop)

    fixed_now = dt.datetime(2026, 12, 11, 1, 30, 0)
    p = default_diagnostic_zip_path("ledata", now=fixed_now)
    assert p == override_dir / "ledata-diag-20261211-013000.zip"

    res = export_diagnostic_zip(app_id="ledata", app_version="1.0.0", log_dir=tmp_path / "logs")
    assert res.zip_path.parent == override_dir
    assert res.zip_path.is_file()

    # 空串或纯空白视作未设置，恢复默认走桌面。
    fake_desktop = tmp_path / "Desktop"
    fake_desktop.mkdir()
    monkeypatch.setenv("MSKIT_DIAG_DIR", "   ")
    monkeypatch.setattr(diag_mod, "desktop_dir", lambda: fake_desktop)
    p_blank = default_diagnostic_zip_path("ledata", now=fixed_now)
    assert p_blank == fake_desktop / "ledata-diag-20261211-013000.zip"


def test_default_diagnostic_zip_path_falls_back_when_no_desktop(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(diag_mod, "desktop_dir", lambda: None)
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "appdata"))

    fixed_now = dt.datetime(2026, 12, 10, 8, 0, 0)
    p_custom = default_diagnostic_zip_path("pqpr", fallback_dir=tmp_path / "custom", now=fixed_now)
    assert p_custom == tmp_path / "custom" / "diag" / "pqpr-diag-20261210-080000.zip"

    p_default = default_diagnostic_zip_path("pqpr", now=fixed_now)
    assert p_default == tmp_path / "appdata" / "diag" / "pqpr-diag-20261210-080000.zip"


def test_export_diagnostic_zip_falls_back_to_data_diag_when_desktop_unwritable(
    monkeypatch, tmp_path: Path
):
    fake_desktop = tmp_path / "readonly_desktop"
    fake_desktop.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "appdata"))
    monkeypatch.setattr(diag_mod, "desktop_dir", lambda: fake_desktop)

    real_write = diag_mod._write_zip_atomic

    def fail_on_desktop(target: Path, entries):
        if target.parent == fake_desktop:
            raise PermissionError("desktop is read-only")
        return real_write(target, entries)

    monkeypatch.setattr(diag_mod, "_write_zip_atomic", fail_on_desktop)

    result = export_diagnostic_zip(app_id="pqpr", app_version="1.0.0", log_dir=tmp_path / "logs")
    assert result.zip_path.parent == tmp_path / "appdata" / "diag"
    assert result.zip_path.is_file()

    # 显式传入 output_path 时不自动改道
    explicit_target = fake_desktop / "explicit.zip"
    with pytest.raises(OSError, match="诊断包"):
        export_diagnostic_zip(
            explicit_target, app_id="pqpr", app_version="1.0.0", log_dir=tmp_path / "logs"
        )


def test_reveal_in_file_manager_blocks_headless_and_test_envs(monkeypatch, tmp_path: Path):
    target = tmp_path / "diag.zip"
    target.write_bytes(b"zip")
    called = []
    monkeypatch.setattr(subprocess, "Popen", called.append)

    # 默认在 pytest 下被 PYTEST_CURRENT_TEST 拦截
    assert reveal_in_file_manager(target) is False
    assert called == []

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert reveal_in_file_manager(target, allow_ui=False) is False

    monkeypatch.setenv("MSLAUNCHPAD_SCHEDULED", "1")
    assert reveal_in_file_manager(target) is False
    monkeypatch.delenv("MSLAUNCHPAD_SCHEDULED", raising=False)

    monkeypatch.setenv("APP_SMOKE", "1")
    assert reveal_in_file_manager(target) is False
    assert called == []


@pytest.mark.parametrize(
    "platform_name",
    ["win32", "darwin", "linux"],
)
def test_reveal_in_file_manager_platform_branches(
    monkeypatch, tmp_path: Path, platform_name: str
):
    target = tmp_path / "diag.zip"
    target.write_bytes(b"zip")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("MSLAUNCHPAD_SCHEDULED", raising=False)
    monkeypatch.delenv("APP_SMOKE", raising=False)
    monkeypatch.setattr(sys, "platform", platform_name)

    fake_explorer: Path | None = None
    if platform_name == "win32":
        fake_win = tmp_path / "Windows"
        fake_win.mkdir()
        fake_explorer = fake_win / "explorer.exe"
        fake_explorer.write_bytes(b"exe")
        monkeypatch.setenv("SYSTEMROOT", str(fake_win))

    launched: list[tuple[object, dict[str, object]]] = []

    def fake_popen(cmd, **kwargs):
        launched.append((cmd, kwargs))

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    assert reveal_in_file_manager(target) is True
    assert len(launched) == 1
    cmd, kwargs = launched[0]
    assert kwargs.get("shell") is False
    if platform_name == "win32":
        assert cmd == f'"{fake_explorer}" /select,"{target.resolve()}"'
    elif platform_name == "darwin":
        assert isinstance(cmd, list)
        assert cmd[0] in ("/usr/bin/open", "open")
        assert cmd[1] == "-R"
        assert cmd[2] == str(target.resolve())
    else:
        assert isinstance(cmd, list)
        assert cmd[0] in ("/usr/bin/xdg-open", "/bin/xdg-open")
        assert cmd[1] == str(target.resolve().parent)


def test_reveal_in_file_manager_windows_quotes_spaces_ignores_cwd_and_falls_back(
    monkeypatch, tmp_path: Path
):
    space_dir = tmp_path / "My Folder With Spaces"
    space_dir.mkdir()
    target = space_dir / "diag report.zip"
    target.write_bytes(b"zip")

    # 在当前工作目录放置同名恶意 explorer.exe，确保不会被优先命中
    decoy_cwd = tmp_path / "cwd"
    decoy_cwd.mkdir()
    (decoy_cwd / "explorer.exe").write_bytes(b"decoy")
    monkeypatch.chdir(decoy_cwd)

    fake_win = tmp_path / "WinRoot"
    fake_win.mkdir()
    real_explorer = fake_win / "explorer.exe"
    real_explorer.write_bytes(b"real")

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("MSLAUNCHPAD_SCHEDULED", raising=False)
    monkeypatch.delenv("APP_SMOKE", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SYSTEMROOT", str(fake_win))

    launched: list[tuple[object, dict[str, object]]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: launched.append((cmd, kw)))

    assert reveal_in_file_manager(target) is True
    assert launched == [(f'"{real_explorer}" /select,"{target.resolve()}"', {"shell": False})]

    # explorer.exe 不存在时回退到 os.startfile(parent)
    real_explorer.unlink()
    started: list[str] = []
    monkeypatch.setattr(diag_mod.os, "startfile", started.append, raising=False)
    assert reveal_in_file_manager(target) is True
    assert started == [str(target.resolve().parent)]

    # 含双引号的路径直接拒绝，不拉起任何进程
    launched.clear()
    started.clear()
    assert reveal_in_file_manager(tmp_path / 'bad"name.zip') is False
    assert launched == []
    assert started == []


def test_reveal_in_file_manager_returns_false_on_popen_error(monkeypatch, tmp_path: Path):
    target = tmp_path / "diag.zip"
    target.write_bytes(b"zip")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("MSLAUNCHPAD_SCHEDULED", raising=False)
    monkeypatch.delenv("APP_SMOKE", raising=False)

    def _boom(cmd, **kwargs):
        raise OSError("cannot launch")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    assert reveal_in_file_manager(target) is False


def test_export_diagnostic_zip_reveal_flag(monkeypatch, tmp_path: Path):
    target = tmp_path / "out.zip"
    seen: list[Path] = []

    def fake_reveal(path: Path) -> bool:
        seen.append(Path(path))
        return True

    monkeypatch.setattr(diag_mod, "reveal_in_file_manager", fake_reveal)

    res_no_reveal = export_diagnostic_zip(
        target, app_id="demo", app_version="1.0", log_dir=tmp_path, reveal=False
    )
    assert res_no_reveal.revealed is False
    assert seen == []

    res_reveal = export_diagnostic_zip(
        target, app_id="demo", app_version="1.0", log_dir=tmp_path, reveal=True
    )
    assert res_reveal.revealed is True
    assert res_reveal.to_dict()["revealed"] is True
    assert seen == [target]


def test_export_diagnostic_zip_includes_actions_and_sorted_redacted_timeline(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setattr(getpass, "getuser", lambda: "David.Wang3")
    monkeypatch.setenv("USER", "David.Wang3")

    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    # 写入运行日志（含信息、告警、失败）
    runlog_times = iter([
        dt.datetime(2026, 12, 8, 9, 0, 1),
        dt.datetime(2026, 12, 8, 9, 0, 5),
        dt.datetime(2026, 12, 8, 9, 0, 15),
    ])
    rl = RunLog(log_dir=log_dir, clock=lambda: next(runlog_times))
    rl.info("普通信息不进入时间线")
    rl.warn("网络波动，密钥=TOP-SECRET-777，重试中")
    rl.error(r"读取 C:\Users\David.Wang3\data.xlsx 失败")

    # 写入操作日志（故意不传 extra_secrets，验证导出阶段也会二次脱敏）
    action_times = iter([
        dt.datetime(2026, 12, 8, 9, 0, 2),
        dt.datetime(2026, 12, 8, 9, 0, 10),
    ])
    al = ActionLog(log_dir=log_dir, clock=lambda: next(action_times))
    al.record("click_sync", source="ui", target="btn-sync", status="ok", duration_ms=88)
    al.record(
        "fetch_api",
        source="bridge",
        target="/api/sync",
        status="error",
        detail="token=TOP-SECRET-777",
    )

    out_zip = tmp_path / "diag_with_actions.zip"
    result = export_diagnostic_zip(
        out_zip,
        app_id="pqpr",
        app_version="0.2.0",
        log_dir=log_dir,
        extra_secrets=["TOP-SECRET-777"],
    )
    assert result.zip_path == out_zip

    with zipfile.ZipFile(out_zip) as zf:
        names = zf.namelist()
        assert names == [
            "summary.json",
            "timeline.txt",
            "logs/2026-12-08.log",
            "actions/actions-2026-12-08.jsonl",
        ]
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["action_files"] == ["actions/actions-2026-12-08.jsonl"]
        assert summary["files"] == names

        actions_payload = zf.read("actions/actions-2026-12-08.jsonl").decode("utf-8")
        assert "TOP-SECRET-777" not in actions_payload
        assert "<REDACTED>" in actions_payload

        timeline = zf.read("timeline.txt").decode("utf-8")
        assert "TOP-SECRET-777" not in timeline
        assert "David.Wang3" not in timeline
        assert "普通信息不进入时间线" not in timeline
        lines = [line for line in timeline.splitlines() if line.strip()]
        assert len(lines) == 4
        # 按时间正序：09:00:02 操作 -> 09:00:05 告警 -> 09:00:10 操作 -> 09:00:15 失败
        assert lines[0].startswith("2026-12-08 09:00:02 [操作][ui][ok] click_sync")
        assert lines[1].startswith("2026-12-08 09:00:05 [日志][告警]")
        assert lines[2].startswith("2026-12-08 09:00:10 [操作][bridge][error] fetch_api")
        assert lines[3].startswith("2026-12-08 09:00:15 [日志][失败]")


def test_export_diagnostic_zip_timeline_caps_at_200_and_supports_separate_action_dir(
    tmp_path: Path,
):
    log_dir = tmp_path / "logs"
    action_dir = tmp_path / "actions_custom"
    log_dir.mkdir()
    action_dir.mkdir()

    base = dt.datetime(2026, 12, 8, 8, 0, 0)
    idx = [0]

    def tick() -> dt.datetime:
        val = base + dt.timedelta(seconds=idx[0])
        idx[0] += 1
        return val

    al = ActionLog(log_dir=action_dir, clock=tick)
    for i in range(250):
        al.record(f"step_{i:03d}")

    out_zip = tmp_path / "capped_timeline.zip"
    export_diagnostic_zip(
        out_zip,
        app_id="demo",
        app_version="0.2.0",
        log_dir=log_dir,
        action_log_dir=action_dir,
    )

    with zipfile.ZipFile(out_zip) as zf:
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["action_files"] == ["actions/actions-2026-12-08.jsonl"]
        lines = [line for line in zf.read("timeline.txt").decode("utf-8").splitlines() if line]
        assert len(lines) == 200
        assert "step_050" in lines[0]
        assert "step_249" in lines[-1]


def test_export_diagnostic_zip_bad_timestamps_do_not_crowd_out_timeline(tmp_path: Path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    action_file = log_dir / "actions-2026-12-08.jsonl"

    base = dt.datetime(2026, 12, 8, 8, 0, 0)
    raw_lines = [
        json.dumps(
            {
                "ts": (base + dt.timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                "source": "ui",
                "action": f"valid_{i:03d}",
                "status": "ok",
            },
            ensure_ascii=False,
        )
        for i in range(200)
    ]
    # 注入字典序排在正常年份之后的坏时间戳，确保不会把正常记录挤出 200 条窗口
    for bad_ts in ("zzz-corrupt-ts", "9999-99-99T99:99:99", "not-a-date", "", None):
        raw_lines.append(
            json.dumps(
                {"ts": bad_ts, "source": "ui", "action": "bad_entry", "status": "ok"},
                ensure_ascii=False,
            )
        )
    action_file.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    out_zip = tmp_path / "bad_ts.zip"
    export_diagnostic_zip(out_zip, app_id="demo", app_version="0.2.0", log_dir=log_dir)

    with zipfile.ZipFile(out_zip) as zf:
        lines = [line for line in zf.read("timeline.txt").decode("utf-8").splitlines() if line]
        assert len(lines) == 200
        assert "valid_000" in lines[0]
        assert "valid_199" in lines[-1]
        assert all("bad_entry" not in line for line in lines)


def test_export_diagnostic_zip_reserves_action_budget_and_notes_truncation(tmp_path: Path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    # 运行日志远超总预算，验证操作日志仍有预留预算
    (log_dir / "2026-12-08.log").write_text("2026-12-08 09:00:00 [信息]\n    " + "A" * 4000 + "\n", encoding="utf-8")
    al = ActionLog(log_dir=log_dir, clock=lambda: dt.datetime(2026, 12, 8, 9, 1, 0))
    al.record("click_sync", target="btn-sync")

    out_zip = tmp_path / "reserved.zip"
    result = export_diagnostic_zip(
        out_zip, app_id="demo", app_version="0.2.0", log_dir=log_dir, max_bytes=1200
    )
    assert result.truncated is True
    with zipfile.ZipFile(out_zip) as zf:
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["action_files"] == ["actions/actions-2026-12-08.jsonl"]
        timeline = zf.read("timeline.txt").decode("utf-8")
        assert "click_sync" in timeline
        assert "部分或全部操作日志因体积上限被裁剪" not in timeline

    # 操作日志本身也超预留预算时，timeline.txt 顶部明确标注裁剪提示
    for idx in range(20):
        al.record(f"bulk_action_{idx:02d}", detail="D" * 80)
    out_zip_trunc = tmp_path / "reserved_trunc.zip"
    export_diagnostic_zip(
        out_zip_trunc, app_id="demo", app_version="0.2.0", log_dir=log_dir, max_bytes=800
    )
    with zipfile.ZipFile(out_zip_trunc) as zf:
        timeline = zf.read("timeline.txt").decode("utf-8")
        assert timeline.splitlines()[0].startswith("[提示] 部分或全部操作日志因体积上限被裁剪")


def test_collect_env_info_redacts_numeric_secrets_and_handles_nan_cycles_and_key_collision(
    tmp_path: Path,
):
    cyc: dict[str, object] = {"label": "loop"}
    cyc["self"] = cyc

    info = collect_env_info(
        app_id="pqpr",
        app_version="1.0.0",
        extra={
            "emp_id": 88481234,
            "score": 9527.5,
            "safe_num": 42,
            "nan_val": float("nan"),
            "inf_val": float("inf"),
            "neg_inf": float("-inf"),
            "SECRET_KEY_1": "first",
            "SECRET_KEY_2": "second",
            "cycle": cyc,
        },
        extra_secrets=["88481234", "9527.5", "SECRET_KEY_1", "SECRET_KEY_2"],
    )

    extra = info["extra"]
    assert extra["emp_id"] == "<REDACTED>"
    assert extra["score"] == "<REDACTED>"
    assert extra["safe_num"] == 42
    assert extra["nan_val"] == "NaN"
    assert extra["inf_val"] == "Infinity"
    assert extra["neg_inf"] == "-Infinity"
    assert extra["<REDACTED>"] == "first"
    assert extra["<REDACTED>-2"] == "second"
    assert extra["cycle"]["self"] == "<CIRCULAR_REF>"

    # 验证 export_diagnostic_zip 可在含 NaN、循环引用与数字密钥时正常写出严格 JSON
    out_zip = tmp_path / "hardened.zip"
    export_diagnostic_zip(
        out_zip,
        app_id="pqpr",
        app_version="1.0.0",
        log_dir=tmp_path / "empty_logs",
        extra_info={"emp_id": 88481234, "nan_val": float("nan"), "cycle": cyc},
        extra_secrets=["88481234"],
    )
    with zipfile.ZipFile(out_zip) as zf:
        raw_summary = zf.read("summary.json").decode("utf-8")
        assert "88481234" not in raw_summary
        json.loads(raw_summary, parse_constant=lambda c: (_ for _ in ()).throw(AssertionError(c)))


def test_export_diagnostic_zip_handles_bom_action_log_and_blank_fallback_dir(
    monkeypatch, tmp_path: Path
):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    action_file = log_dir / "actions-2026-12-08.jsonl"
    bom_line = "\ufeff" + json.dumps(
        {
            "ts": "2026-12-08T09:00:00+08:00",
            "source": "ui",
            "action": "bom_first_action",
            "status": "ok",
        },
        ensure_ascii=False,
    )
    action_file.write_bytes((bom_line + "\n").encode("utf-8"))

    out_zip = tmp_path / "bom_diag.zip"
    export_diagnostic_zip(out_zip, app_id="demo", app_version="1.0.0", log_dir=log_dir)
    with zipfile.ZipFile(out_zip) as zf:
        timeline = zf.read("timeline.txt").decode("utf-8")
        assert "bom_first_action" in timeline

    # 空白 fallback_dir 视作未设置，退回 data_dir() / "diag"
    monkeypatch.setattr(diag_mod, "desktop_dir", lambda: None)
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "appdata"))
    p = default_diagnostic_zip_path("demo", fallback_dir="   ", now=dt.datetime(2026, 12, 8, 9, 0))
    assert p.parent == tmp_path / "appdata" / "diag"


def test_write_zip_atomic_cleanup_oserror_does_not_mask_original_error(
    monkeypatch, tmp_path: Path
):
    target = tmp_path / "out.zip"
    replace_err = PermissionError("replace denied")

    def _fail_replace(_src, _dst):
        raise replace_err

    def _fail_unlink(self, *args, **kwargs):
        raise PermissionError("unlink denied")

    monkeypatch.setattr(diag_mod.os, "replace", _fail_replace)
    monkeypatch.setattr(Path, "unlink", _fail_unlink)

    with pytest.raises(OSError, match="诊断包") as exc_info:
        export_diagnostic_zip(target, app_id="demo", app_version="1.0.0", log_dir=tmp_path)

    assert exc_info.value.__cause__ is replace_err


def test_export_diagnostic_zip_preserves_first_warn_or_error_in_bom_run_log(tmp_path: Path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    run_log = log_dir / "2026-12-08.log"
    content = (
        "\ufeff2026-12-08 09:00:00 [告警] 同步任务\n"
        "    首次告警带 BOM 不应漏采\n"
        "2026-12-08 09:05:00 [失败] 导出任务\n"
        "    写入超时\n"
    )
    run_log.write_bytes(content.encode("utf-8"))

    out_zip = tmp_path / "bom_runlog.zip"
    export_diagnostic_zip(out_zip, app_id="demo", app_version="1.0.0", log_dir=log_dir)

    with zipfile.ZipFile(out_zip) as zf:
        lines = [line for line in zf.read("timeline.txt").decode("utf-8").splitlines() if line]
        assert len(lines) == 2
        assert lines[0] == "2026-12-08 09:00:00 [日志][告警] 同步任务: 首次告警带 BOM 不应漏采"
        assert lines[1] == "2026-12-08 09:05:00 [日志][失败] 导出任务: 写入超时"


def test_single_oversized_line_omits_file_without_banner_only_stub_or_zeroing_budget(
    tmp_path: Path,
):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    oversized = log_dir / "2026-12-08.log"
    oversized.write_bytes(("A" * 500 + "\n").encode("utf-8"))

    # 直接验证 _collect_redacted_files 既不写入仅含横幅的空文件，也不清零 remaining 输出预算
    partially_truncated: list[str] = []
    omitted_files: list[str] = []
    read_errors: list[str] = []
    included, truncated, remaining, remaining_read = diag_mod._collect_redacted_files(
        [oversized],
        arc_prefix="logs",
        secrets_tuple=(),
        remaining=200,
        remaining_read_bytes=200,
        partially_truncated=partially_truncated,
        omitted_files=omitted_files,
        read_errors=read_errors,
    )
    assert included == []
    assert truncated is True
    assert remaining == 200
    assert remaining_read == 0
    assert partially_truncated == []
    assert omitted_files == ["logs/2026-12-08.log"]
    assert read_errors == []

    # 端到端验证导出诊断包不包含空横幅文件，且正确记入 omitted_files
    out_zip = tmp_path / "oversized_single_line.zip"
    result = export_diagnostic_zip(
        out_zip,
        app_id="demo",
        app_version="1.0.0",
        log_dir=log_dir,
        max_bytes=200,
    )
    assert result.truncated is True
    assert result.log_files == []
    with zipfile.ZipFile(out_zip) as zf:
        assert "logs/2026-12-08.log" not in zf.namelist()
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["partially_truncated_files"] == []
        assert summary["omitted_files"] == ["logs/2026-12-08.log"]


def test_export_diagnostic_zip_invalid_run_log_timestamps_do_not_crowd_out_timeline(
    tmp_path: Path,
):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    run_log = log_dir / "2026-12-08.log"

    base = dt.datetime(2026, 12, 8, 8, 0, 0)
    chunks = []
    for i in range(200):
        ts = (base + dt.timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S")
        chunks.append(f"{ts} [失败] valid_{i:03d}\n    normal_body_{i:03d}\n")

    # 注入非法日期头（含字典序大于正常年份的 9999-99-99 与不存在日期 2026-02-30）
    chunks.append("9999-99-99 99:99:99 [失败] bad_future\n    should_not_appear_future\n")
    chunks.append("2026-02-30 10:00:00 [告警] bad_feb\n    should_not_appear_feb\n")
    run_log.write_text("".join(chunks), encoding="utf-8")

    out_zip = tmp_path / "bad_runlog_ts.zip"
    export_diagnostic_zip(out_zip, app_id="demo", app_version="1.0.0", log_dir=log_dir)

    with zipfile.ZipFile(out_zip) as zf:
        lines = [line for line in zf.read("timeline.txt").decode("utf-8").splitlines() if line]
        assert len(lines) == 200
        assert "valid_000" in lines[0]
        assert "valid_199" in lines[-1]
        assert "should_not_appear" not in "\n".join(lines)
        assert all("bad_future" not in line and "bad_feb" not in line for line in lines)
