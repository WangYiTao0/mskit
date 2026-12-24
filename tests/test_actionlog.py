"""mskit.actionlog 测试：JSONL 落盘、脱敏裁剪、线程安全、写盘降级与 30 天过期清理。"""
from __future__ import annotations

import datetime as dt
import getpass
import json
import threading
from pathlib import Path

from mskit.actionlog import ActionLog, cleanup_old_action_logs, read_action_log_file


def test_actionlog_records_jsonl_and_recent_order(tmp_path: Path):
    times = iter([
        dt.datetime(2026, 12, 8, 9, 0, 1),
        dt.datetime(2026, 12, 8, 9, 0, 2),
        dt.datetime(2026, 12, 8, 9, 0, 3),
    ])
    alog = ActionLog(log_dir=tmp_path, clock=lambda: next(times))

    first = alog.record("open_app", source="lifecycle", target="main", status="info")
    second = alog.record(
        "click_export",
        source="ui",
        target="btn-export",
        status="ok",
        duration_ms=145,
        detail={"rows": 12},
    )
    third = alog.record_frontend_error(
        "渲染超时",
        target="DataTable",
        detail={"component": "Grid"},
    )

    assert first["source"] == "lifecycle"
    assert first["duration_ms"] is None
    assert "T" in first["ts"]
    assert second["duration_ms"] == 145
    assert second["detail"] == {"rows": 12}
    assert third["source"] == "frontend"
    assert third["status"] == "error"
    assert third["action"] == "frontend_error"
    assert third["detail"] == {"message": "渲染超时", "component": "Grid"}

    recent_two = alog.recent(limit=2)
    assert [item["action"] for item in recent_two] == ["click_export", "frontend_error"]
    assert alog.recent(limit=0) == []

    # 修改返回值不影响内部缓存
    recent_two[0]["action"] = "mutated"
    assert alog.recent(limit=2)[0]["action"] == "click_export"

    path = alog.action_log_file_path(dt.date(2026, 12, 8))
    assert path == tmp_path / "actions-2026-12-08.jsonl"
    assert path.is_file()

    persisted = read_action_log_file(path)
    assert len(persisted) == 3
    assert persisted[1]["duration_ms"] == 145
    assert persisted[2]["detail"]["message"] == "渲染超时"


def test_actionlog_redacts_secrets_and_truncates_large_fields(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(getpass, "getuser", lambda: "David.Wang3")
    monkeypatch.setenv("USER", "David.Wang3")

    alog = ActionLog(
        log_dir=tmp_path,
        max_str_length=80,
        extra_secrets=["SECRET-TOKEN-999"],
        clock=lambda: dt.datetime(2026, 12, 8, 10, 0, 0),
    )

    huge_stack = (
        r"员工 David.Wang3 访问 C:\Users\David.Wang3\secret.xlsx 密钥=SECRET-TOKEN-999 "
        + "X" * 500
    )
    entry = alog.record(
        "bridge_call",
        source="bridge",
        target="api/David.Wang3/run",
        status="error",
        detail={"trace": huge_stack, "items": list(range(80))},
    )

    raw_line = (tmp_path / "actions-2026-12-08.jsonl").read_text(encoding="utf-8")
    assert "David.Wang3" not in raw_line
    assert "SECRET-TOKEN-999" not in raw_line
    assert "<USER>" in raw_line
    assert "<USER_HOME>" in raw_line
    assert "<REDACTED>" in raw_line
    assert len(entry["detail"]["trace"]) <= 80
    assert entry["detail"]["trace"].endswith("…[已截断]")
    assert len(entry["detail"]["items"]) == 51
    assert "已省略其余 30 项" in entry["detail"]["items"][-1]


def test_actionlog_record_frontend_error_detail_variants():
    alog = ActionLog(clock=lambda: dt.datetime(2026, 12, 8, 10, 0, 0))
    assert alog.action_log_file_path() is None

    e1 = alog.record_frontend_error("空白错误")
    assert e1["detail"] == "空白错误"

    e2 = alog.record_frontend_error("脚本报错", target="app.js", detail="line 10")
    assert e2["detail"] == "脚本报错\nline 10"


def test_actionlog_silent_degradation_when_disk_unwritable(tmp_path: Path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("occupied", encoding="utf-8")

    alog = ActionLog(
        log_dir=blocker,
        clock=lambda: dt.datetime(2026, 12, 8, 12, 0, 0),
    )
    # 写入失败绝不抛异常，内存 recent 仍可用
    entry = alog.record("click_save", target="btn-save")
    assert entry["action"] == "click_save"
    assert len(alog.recent()) == 1


def test_actionlog_thread_safety(tmp_path: Path):
    alog = ActionLog(
        log_dir=tmp_path,
        max_entries=500,
        clock=lambda: dt.datetime(2026, 12, 8, 14, 0, 0),
    )

    def worker(worker_id: int) -> None:
        for idx in range(25):
            alog.record(f"act-{worker_id}-{idx}", source="bridge", target=f"w{worker_id}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(alog.recent(limit=200)) == 100
    persisted = read_action_log_file(tmp_path / "actions-2026-12-08.jsonl")
    assert len(persisted) == 100


def test_cleanup_old_action_logs_and_rollover(tmp_path: Path):
    today = dt.date(2026, 12, 10)
    old_file = tmp_path / "actions-2026-11-01.jsonl"
    boundary_file = tmp_path / "actions-2026-11-10.jsonl"
    recent_file = tmp_path / "actions-2026-12-09.jsonl"
    other_file = tmp_path / "2026-11-01.log"

    for f in (old_file, boundary_file, recent_file, other_file):
        f.write_text("{}\n", encoding="utf-8")

    # retention_days <= 0 不删任何文件
    assert cleanup_old_action_logs(tmp_path, retention_days=0, today=today) == []
    assert old_file.exists()

    removed = cleanup_old_action_logs(tmp_path, retention_days=30, today=today)
    assert removed == [old_file]
    assert not old_file.exists()
    assert boundary_file.exists()
    assert recent_file.exists()
    assert other_file.exists()

    # 不存在的目录静默返回空列表
    assert cleanup_old_action_logs(tmp_path / "missing", retention_days=30, today=today) == []

    # 跨天写入自动清理
    expired_next = tmp_path / "actions-2026-11-10.jsonl"
    assert expired_next.exists()
    current_dt = [dt.datetime(2026, 12, 10, 23, 59, 0)]
    alog = ActionLog(log_dir=tmp_path, retention_days=30, clock=lambda: current_dt[0])
    alog.record("before_midnight")
    assert expired_next.exists()

    current_dt[0] = dt.datetime(2026, 12, 11, 0, 1, 0)
    alog.record("after_midnight")
    assert not expired_next.exists()


def test_read_action_log_file_skips_blank_and_corrupt_lines(tmp_path: Path):
    file_path = tmp_path / "actions-2026-12-08.jsonl"
    file_path.write_text(
        "\n"
        + json.dumps({"ts": "2026-12-08T09:00:00+08:00", "action": "ok1"})
        + "\n"
        + "{broken json\n"
        + '"just a string"\n'
        + json.dumps({"ts": "2026-12-08T09:01:00+08:00", "action": "ok2"})
        + "\n",
        encoding="utf-8",
    )
    records = read_action_log_file(file_path)
    assert [r["action"] for r in records] == ["ok1", "ok2"]


def test_actionlog_redacts_numeric_secrets_non_finite_floats_and_key_collisions(tmp_path: Path):
    alog = ActionLog(
        log_dir=tmp_path,
        extra_secrets=["10086", "9527.5", "KEY-A", "KEY-B", "KEY-C"],
        clock=lambda: dt.datetime(2026, 12, 8, 15, 0, 0),
    )

    entry = alog.record(
        "submit_form",
        duration_ms=float("nan"),  # type: ignore[arg-type]
        detail={
            "emp_id": 10086,
            "score": 9527.5,
            "safe_count": 42,
            "flag": True,
            "nested": [10086, float("nan"), float("inf"), float("-inf")],
            "KEY-A": "v1",
            "KEY-B": "v2",
            "KEY-C": "v3",
        },
    )

    assert entry["duration_ms"] is None
    detail = entry["detail"]
    assert detail["emp_id"] == "<REDACTED>"
    assert detail["score"] == "<REDACTED>"
    assert detail["safe_count"] == 42
    assert detail["flag"] is True
    assert detail["nested"] == ["<REDACTED>", "NaN", "Infinity", "-Infinity"]
    assert detail["<REDACTED>"] == "v1"
    assert detail["<REDACTED>-2"] == "v2"
    assert detail["<REDACTED>-3"] == "v3"

    raw = (tmp_path / "actions-2026-12-08.jsonl").read_text(encoding="utf-8")
    assert "10086" not in raw
    assert "9527.5" not in raw
    assert "KEY-A" not in raw
    assert "KEY-B" not in raw
    assert "KEY-C" not in raw

    # 严格标准 JSON 解析（若存在裸 NaN/Infinity 则抛错）
    def _forbid_constant(val: str) -> None:
        raise AssertionError(f"发现非法 JSON 常量: {val}")

    parsed = json.loads(raw.strip(), parse_constant=_forbid_constant)
    assert parsed["detail"]["nested"] == ["<REDACTED>", "NaN", "Infinity", "-Infinity"]
    assert parsed["detail"]["<REDACTED>-3"] == "v3"


def test_read_action_log_file_handles_utf8_bom_and_invalid_bytes(tmp_path: Path):
    log_file = tmp_path / "actions-2026-12-08.jsonl"
    first = json.dumps({"ts": "2026-12-08T09:00:00+08:00", "action": "first_with_bom"}).encode(
        "utf-8"
    )
    broken = b"\xff\xfe{not-valid-utf8-or-json\n"
    second = json.dumps({"ts": "2026-12-08T09:01:00+08:00", "action": "second_ok"}).encode("utf-8")
    log_file.write_bytes(b"\xef\xbb\xbf" + first + b"\n" + broken + second + b"\n")

    records = read_action_log_file(log_file)
    assert [r["action"] for r in records] == ["first_with_bom", "second_ok"]


def test_action_log_record_survives_broken_str_object(tmp_path: Path):
    class _BrokenStr:
        def __str__(self) -> str:
            raise RuntimeError("boom in __str__")

    alog = ActionLog(log_dir=tmp_path, clock=lambda: dt.datetime(2026, 12, 8, 16, 0, 0))
    entry = alog.record("inspect", detail={"obj": _BrokenStr()})
    assert entry["detail"]["obj"] == "<_BrokenStr>"

    entry2 = alog.record("inspect_direct", detail=_BrokenStr())  # type: ignore[arg-type]
    assert entry2["detail"] == "<_BrokenStr>"

    entry3 = alog.record(
        _BrokenStr(),  # type: ignore[arg-type]
        source=_BrokenStr(),  # type: ignore[arg-type]
        target=_BrokenStr(),  # type: ignore[arg-type]
        status=_BrokenStr(),  # type: ignore[arg-type]
    )
    assert entry3["action"] == "<_BrokenStr>"
    assert entry3["source"] == "<_BrokenStr>"
    assert entry3["target"] == "<_BrokenStr>"
    assert entry3["status"] == "<_BrokenStr>"

    fe1 = alog.record_frontend_error(
        _BrokenStr(),  # type: ignore[arg-type]
        target=_BrokenStr(),  # type: ignore[arg-type]
        detail=_BrokenStr(),  # type: ignore[arg-type]
    )
    assert fe1["target"] == "<_BrokenStr>"
    assert fe1["detail"] == "<_BrokenStr>\n<_BrokenStr>"

    fe2 = alog.record_frontend_error(
        _BrokenStr(),  # type: ignore[arg-type]
        detail={"message": _BrokenStr(), "other": _BrokenStr()},
    )
    assert fe2["detail"] == {"message": "<_BrokenStr>", "other": "<_BrokenStr>"}


def test_actionlog_none_fields_fallback_to_defaults(tmp_path: Path):
    alog = ActionLog(log_dir=tmp_path, clock=lambda: dt.datetime(2026, 12, 8, 17, 0, 0))
    entry = alog.record(None, source=None, target=None, status=None)
    assert entry["source"] == "ui"
    assert entry["action"] == ""
    assert entry["target"] == ""
    assert entry["status"] == "ok"

    fe = alog.record_frontend_error(None, target=None)
    assert fe["source"] == "frontend"
    assert fe["target"] == ""
    assert fe["status"] == "error"
    assert fe["detail"] == ""

    raw = (tmp_path / "actions-2026-12-08.jsonl").read_text(encoding="utf-8")
    assert "None" not in raw


def test_actionlog_record_frontend_error_preserves_explicit_message():
    alog = ActionLog(clock=lambda: dt.datetime(2026, 12, 8, 18, 0, 0))

    e1 = alog.record_frontend_error(
        "渲染超时",
        target="DataTable",
        detail={"message": "内部次级消息", "component": "Grid"},
    )
    assert e1["detail"] == {
        "message": "渲染超时",
        "detail_message": "内部次级消息",
        "component": "Grid",
    }

    e2 = alog.record_frontend_error(
        "渲染超时",
        detail={"message": "渲染超时", "component": "Grid"},
    )
    assert e2["detail"] == {"message": "渲染超时", "component": "Grid"}

    e3 = alog.record_frontend_error(
        "渲染超时",
        detail={"message": "内部次级消息", "detail_message": "已有字段"},
    )
    assert e3["detail"] == {
        "message": "渲染超时",
        "detail_message-2": "内部次级消息",
        "detail_message": "已有字段",
    }
