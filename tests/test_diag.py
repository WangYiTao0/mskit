"""mskit.diag 测试：路径与用户名脱敏、环境采集、诊断 zip 打包与大小裁剪。"""
from __future__ import annotations

import getpass
import importlib.metadata
import json
import zipfile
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
    (log_dir / "2026-12-08.log").write_text("最新日志尾部标志-" * 40, encoding="utf-8")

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
