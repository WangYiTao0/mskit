"""mskit.runlog 测试：记录、分组、增量读取、并发、按天落盘与自动过期清理。"""
from __future__ import annotations

import datetime as dt
import errno
import json
import logging
import threading
from pathlib import Path

import pytest

from mskit.runlog import RunLog, RunLogHandler, cleanup_old_logs, read_log_file


class FakeClock:
    """每次调用前进一秒，默认起点 2026-11-18 09:00:00。"""

    def __init__(self, start: dt.datetime = dt.datetime(2026, 11, 18, 9, 0, 0)) -> None:
        self.now = start

    def __call__(self) -> dt.datetime:
        current = self.now
        self.now += dt.timedelta(seconds=1)
        return current


def test_log_levels_and_incremental_since():
    log = RunLog(clock=FakeClock())
    log.info("启动")
    log.warn("缺省列")
    log.error("导出失败")

    first = log.since(0)
    json.dumps(first)
    assert [line["level"] for line in first["lines"]] == ["info", "warn", "error"]
    assert first["last"] == 3
    assert log.since(first["last"]) == {"lines": [], "runs": [], "last": 3}

    with pytest.raises(ValueError):
        log.log("debug", "不支持")


def test_runs_grouping_and_auto_stop_previous_run():
    log = RunLog(clock=FakeClock())
    log.info("散行")
    r1 = log.start_run("批次一")
    log.info("处理中")
    r2 = log.start_run("批次二")
    log.end_run("ok", "全部完成")

    got = log.since(0)
    runs = {r["id"]: r for r in got["runs"]}
    assert runs[r1]["status"] == "stopped"
    assert runs[r2]["status"] == "ok"
    assert runs[r2]["result"] == "全部完成"

    with pytest.raises(RuntimeError):
        log.end_run("ok", "无运行")
    log.start_run("批次三")
    with pytest.raises(ValueError):
        log.end_run("unknown", "非法状态")


def test_memory_cap_and_concurrent_writers_keep_seq_order(tmp_path: Path):
    capped = RunLog(max_lines=3, clock=FakeClock())
    for i in range(5):
        capped.info(f"行-{i}")
    assert [line["seq"] for line in capped.since(0)["lines"]] == [3, 4, 5]

    log = RunLog(log_dir=tmp_path, clock=lambda: dt.datetime(2026, 11, 18, 9, 0, 0))
    threads, per_thread = 6, 80
    barrier = threading.Barrier(threads)

    def write(tag: int) -> None:
        barrier.wait()
        for n in range(per_thread):
            log.info(f"{tag}-{n}")

    workers = [threading.Thread(target=write, args=(t,)) for t in range(threads)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=10)

    in_memory = [line["text"] for line in log.since(0)["lines"]]
    in_file = [entry["text"] for entry in read_log_file(tmp_path / "2026-11-18.log")]
    assert len(in_memory) == threads * per_thread
    assert in_file == in_memory


def test_handler_maps_standard_logging_levels():
    log = RunLog(clock=FakeClock())
    logger = logging.getLogger("mskit.test_runlog.handler")
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    handler = RunLogHandler(log)
    logger.addHandler(handler)
    try:
        logger.debug("调试")
        logger.info("信息")
        logger.warning("警告")
        logger.error("错误")
        logger.critical("严重")
    finally:
        logger.removeHandler(handler)

    assert [line["level"] for line in log.since(0)["lines"]] == [
        "info",
        "info",
        "warn",
        "error",
        "error",
    ]


def test_daily_file_roundtrip_and_unwritable_plain_warning(tmp_path: Path, monkeypatch):
    log = RunLog(log_dir=tmp_path / "日志", clock=FakeClock())
    log.info("程序已启动")
    log.start_run("导出\n报表")
    log.error("甲\r\n乙\r丙")

    path = tmp_path / "日志" / "2026-11-18.log"
    entries = read_log_file(path)
    assert entries == [
        {"date": "2026-11-18", "time": "09:00:00", "level": "info", "run": "", "text": "程序已启动"},
        {"date": "2026-11-18", "time": "09:00:02", "level": "error", "run": "导出 报表", "text": "甲\n乙\n丙"},
    ]

    # 写盘失败只警告一次且说中文人话、不泄露原始路径或英文 Errno。
    broken = RunLog(log_dir=tmp_path / "secret_dir", clock=FakeClock())
    monkeypatch.setattr(
        broken,
        "_append_file",
        lambda *_a: PermissionError(errno.EACCES, "Permission denied", "/secret/path"),
    )
    broken.info("第一条")
    broken.info("第二条")
    warns = [line["text"] for line in broken.since(0)["lines"] if line["level"] == "warn"]
    assert len(warns) == 1
    assert "没有写入权限" in warns[0]
    assert "secret_dir" not in warns[0]
    assert "Permission denied" not in warns[0]


# ---------------------------------------------------------------------------
# 过期日志自动清理
# ---------------------------------------------------------------------------


def test_cleanup_old_logs_deletes_expired_only_and_keeps_unrelated_files(tmp_path: Path):
    today = dt.date(2026, 12, 8)
    files = {
        "2026-10-01.log": "超过 30 天",
        "2026-11-07.log": "31 天前，应删除",
        "2026-11-08.log": "恰好 30 天，应保留",
        "2026-12-08.log": "今天，应保留",
        "2026-12-10.log": "未来日期，应保留",
        "2026-99-99.log": "非法日期，不误删",
        "notes.log": "非按天日志，不误删",
        "config.json": "业务文件，不误删",
    }
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    # 同名目录也不应被误删
    dir_named_like_log = tmp_path / "2020-01-01.log"
    dir_named_like_log.mkdir()

    removed = cleanup_old_logs(tmp_path, retention_days=30, today=today)

    assert [p.name for p in removed] == ["2026-10-01.log", "2026-11-07.log"]
    remaining = sorted(p.name for p in tmp_path.iterdir())
    assert remaining == [
        "2020-01-01.log",
        "2026-11-08.log",
        "2026-12-08.log",
        "2026-12-10.log",
        "2026-99-99.log",
        "config.json",
        "notes.log",
    ]


def test_cleanup_old_logs_handles_disabled_missing_dir_and_unlink_failure(
    tmp_path: Path, monkeypatch
):
    expired = tmp_path / "2020-01-01.log"
    expired.write_text("old", encoding="utf-8")

    # retention_days <= 0 关闭清理
    assert cleanup_old_logs(tmp_path, retention_days=0, today=dt.date(2026, 12, 8)) == []
    assert expired.exists()

    # 目录不存在不抛异常
    assert cleanup_old_logs(tmp_path / "missing", retention_days=30) == []

    # unlink 被占用或无权限时静默降级不抛异常
    real_unlink = Path.unlink

    def blocked_unlink(self: Path, *args, **kwargs):
        if self == expired:
            raise PermissionError("file in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", blocked_unlink)
    assert cleanup_old_logs(tmp_path, retention_days=30, today=dt.date(2026, 12, 8)) == []
    assert expired.exists()


def test_runlog_triggers_cleanup_on_init_and_day_rollover(tmp_path: Path):
    (tmp_path / "2026-11-01.log").write_text("old-init", encoding="utf-8")
    (tmp_path / "2026-11-11.log").write_text("boundary-init", encoding="utf-8")
    (tmp_path / "keep.txt").write_text("do not delete", encoding="utf-8")

    # 初始化时刻 2026-11-18 23:59:59，retention_days=7：
    # 2026-11-01 距今 17 天（初始化时删除），2026-11-11 距今 7 天（初始化时保留）。
    clock = FakeClock(dt.datetime(2026, 11, 18, 23, 59, 59))
    log = RunLog(log_dir=tmp_path, retention_days=7, clock=clock)

    assert not (tmp_path / "2026-11-01.log").exists()
    assert (tmp_path / "2026-11-11.log").exists()
    assert (tmp_path / "keep.txt").exists()

    # 推进时间跨天：clock 在 __init__ 消费了 23:59:59，下一秒即 2026-11-19 00:00:00；
    # 此时 2026-11-11 距今 8 天 > 7，跨天写入时自动清理掉。
    log.info("跨天第一条")

    assert not (tmp_path / "2026-11-11.log").exists()
    assert (tmp_path / "2026-11-19.log").exists()
    assert (tmp_path / "keep.txt").exists()


def test_read_log_file_handles_crlf_and_rejects_corrupted_line(tmp_path: Path):
    crlf_log = tmp_path / "2026-11-18.log"
    crlf_log.write_bytes("2026-11-18 09:00:00 [信息]\r\n    正常\r\n".encode("utf-8"))
    assert read_log_file(crlf_log) == [
        {"date": "2026-11-18", "time": "09:00:00", "level": "info", "run": "", "text": "正常"},
    ]

    broken = tmp_path / "2026-11-19.log"
    broken.write_text("2026-11-19 09:00:00 [信息]\n    好\n坏行没有缩进\n", encoding="utf-8")
    with pytest.raises(ValueError, match="坏行没有缩进"):
        read_log_file(broken)


def test_slow_disk_never_blocks_concurrent_since(tmp_path: Path, monkeypatch):
    log = RunLog(log_dir=tmp_path, clock=lambda: dt.datetime(2026, 11, 18, 9, 0, 0))
    entered = threading.Event()
    release = threading.Event()
    real_append = log._append_file

    def slow_append(now, level, run_name, text):
        if text == "慢写-1":
            entered.set()
            assert release.wait(timeout=5)
        return real_append(now, level, run_name, text)

    monkeypatch.setattr(log, "_append_file", slow_append)

    t1 = threading.Thread(target=log.info, args=("慢写-1",))
    t1.start()
    assert entered.wait(timeout=5)

    t2 = threading.Thread(target=log.info, args=("并发-2",))
    t2.start()

    seen_both = threading.Event()

    def poll() -> None:
        while not seen_both.is_set():
            texts = [line["text"] for line in log.since(0)["lines"]]
            if texts == ["慢写-1", "并发-2"]:
                seen_both.set()
                return

    reader = threading.Thread(target=poll)
    reader.start()
    try:
        assert seen_both.wait(timeout=2.0), "慢盘期间 since() 被阻塞"
    finally:
        release.set()
        t1.join(timeout=5)
        t2.join(timeout=5)
        seen_both.set()
        reader.join(timeout=5)

    assert [e["text"] for e in read_log_file(tmp_path / "2026-11-18.log")] == ["慢写-1", "并发-2"]


def test_cleanup_preserves_newline_suffixed_filename(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from mskit.runlog import cleanup_old_logs

    # Windows 禁止真实文件名包含换行；保留真实文件验证不会误删。
    backing = tmp_path / "odd.log"
    backing.write_text("keep")
    odd = Mock(wraps=backing)
    odd.name = "2020-01-01.log\n"
    normal = tmp_path / "2020-01-01.log"
    normal.write_text("remove")
    monkeypatch.setattr(Path, "iterdir", lambda self: iter([odd, normal]))
    assert cleanup_old_logs(tmp_path) == [normal]
    odd.unlink.assert_not_called()
    assert backing.read_text() == "keep"


def test_read_log_file_handles_utf8_bom(tmp_path: Path):
    log_path = tmp_path / "2026-12-08.log"
    content = "2026-12-08 09:00:00 [信息] 导入任务\n    已完成 5 条\n"
    log_path.write_bytes(b"\xef\xbb\xbf" + content.encode("utf-8"))

    entries = read_log_file(log_path)
    assert len(entries) == 1
    assert entries[0]["level"] == "info"
    assert entries[0]["run"] == "导入任务"
    assert entries[0]["text"] == "已完成 5 条"
