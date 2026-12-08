"""mskit.diag 测试：路径与用户名脱敏、环境采集、诊断 zip 打包与大小裁剪。"""
from __future__ import annotations

import getpass
import importlib.metadata
import json
import zipfile

import pytest
from pathlib import Path, PurePosixPath, PureWindowsPath

from mskit.diag import DiagnosticResult, collect_env_info, export_diagnostic_zip, redact_text
from mskit.paths import DATA_DIR_ENV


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
            "logs/2026-12-06.log",
            "logs/2026-12-07.log",
            "logs/2026-12-08.log",
        ]
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["env"]["app_id"] == "pqpr"
        assert summary["env"]["extra"]["operator"] == "<USER>"
        assert summary["truncated"] is False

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

    with zipfile.ZipFile(result.zip_path) as zf:
        assert zf.namelist() == ["summary.json"]
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["log_files"] == []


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
        assert archive.namelist() == ["summary.json"]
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
