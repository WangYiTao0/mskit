"""运行日志缓冲、按天落盘与过期清理。

与 ``msui.runlog`` 保持完全兼容的 API 与落盘格式，并新增过期日志文件自动清理：

- 记一条：:meth:`RunLog.log`（或 ``info`` / ``warn`` / ``error``），等级固定三档
  ``info`` / ``warn`` / ``error``，对应中文标签「信息 / 告警 / 失败」。
- 一次运行：:meth:`RunLog.start_run` 开始、:meth:`RunLog.end_run` 结束（``ok`` / ``error`` / ``stopped``）。
- 增量读取：:meth:`RunLog.since` 按序号返回新增行、有变化的运行及最新序号。
- 线程安全与慢盘隔离：内存锁只做队列入队，文件锁在内存锁外顺序落盘，慢盘不阻塞 ``since()``。
- 按天落盘与清理：传入 ``log_dir`` 时写入 ``<log_dir>/<YYYY-MM-DD>.log``；
  初始化及跨天轮转时自动调用 :func:`cleanup_old_logs` 清理超过 ``retention_days`` 天的旧日志，
  仅删符合 ``YYYY-MM-DD.log`` 命名的常规文件，失败静默降级不中断业务。
"""
from __future__ import annotations

import datetime as dt
import errno
import logging
import re
import threading
from collections import OrderedDict, deque
from collections.abc import Callable
from pathlib import Path

__all__ = [
    "LEVELS",
    "LEVEL_LABELS",
    "RUN_STATUSES",
    "RunLog",
    "RunLogHandler",
    "cleanup_old_logs",
    "read_log_file",
]

LEVELS = ("info", "warn", "error")
LEVEL_LABELS = {"info": "信息", "warn": "告警", "error": "失败"}
RUN_STATUSES = ("ok", "error", "stopped")

_INDENT = "    "
_HEADER_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) \[(.+?)\](?: (.*))?$")
_LOG_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.log\Z")
_LEVEL_BY_LABEL = {label: level for level, label in LEVEL_LABELS.items()}


def cleanup_old_logs(
    log_dir: str | Path,
    retention_days: int = 30,
    today: dt.date | None = None,
) -> list[Path]:
    """清理超过 ``retention_days`` 天的 ``YYYY-MM-DD.log`` 旧日志文件。

    - 仅删除文件名严格符合 ``YYYY-MM-DD.log`` 且为常规文件（非目录、非符号链接）的日志；
    - ``retention_days <= 0`` 时不执行删除；
    - 目录不存在或单文件权限/占用导致删除失败时静默跳过，绝不抛异常中断业务；
    - 返回本次实际成功删除的文件路径列表（按文件名排序）。
    """
    if retention_days <= 0:
        return []

    base_day = today if today is not None else dt.date.today()
    directory = Path(log_dir)
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    removed: list[Path] = []
    for entry in entries:
        match = _LOG_FILE_RE.match(entry.name)
        if not match:
            continue
        try:
            file_date = dt.date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if (base_day - file_date).days <= retention_days:
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            entry.unlink()
        except OSError:
            continue
        removed.append(entry)
    return removed


def _has_dated_log_files(directory: Path) -> bool:
    """检查目录里是否已有按天命名的日志文件，避免空目录初始化时多调一次注入时钟。"""
    try:
        return any(_LOG_FILE_RE.match(entry.name) for entry in directory.iterdir())
    except OSError:
        return False


class RunLog:
    """一份运行日志缓冲。线程安全，支持按天落盘与过期清理。

    ``clock`` 供测试注入假时间；``log_dir`` 不传时只在内存中保存；
    ``retention_days`` 默认保留 30 天（传 ``<= 0`` 关闭自动清理）。
    """

    def __init__(
        self,
        *,
        max_lines: int = 5000,
        max_runs: int = 500,
        log_dir: str | Path | None = None,
        retention_days: int = 30,
        clock: Callable[[], dt.datetime] = dt.datetime.now,
    ) -> None:
        self._lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._pending_writes: deque[tuple[dt.datetime, str, str, str]] = deque()
        self._file_warned = False
        self._lines: deque[dict] = deque(maxlen=max_lines)
        self._runs: OrderedDict[int, dict] = OrderedDict()  # id → {..., "rev": 最后变化的序号}
        self._max_runs = max_runs
        self._seq = 0
        self._current: int | None = None
        self._clock = clock
        self.log_dir = Path(log_dir) if log_dir is not None else None
        self.retention_days = retention_days
        self._last_cleanup_date: dt.date | None = None

        if self.log_dir is not None and self.retention_days > 0 and _has_dated_log_files(self.log_dir):
            today = self._clock().date()
            cleanup_old_logs(self.log_dir, retention_days=self.retention_days, today=today)
            self._last_cleanup_date = today

    # ---- 记行 ----

    def log(self, level: str, text: str) -> None:
        """记一条日志。``level`` 只认 ``info`` / ``warn`` / ``error``，其余抛 ``ValueError``。"""
        if level not in LEVELS:
            raise ValueError(f"运行日志的等级只认 {LEVELS}，收到 {level!r}")
        text = _one_newline(str(text))
        with self._lock:
            now = self._clock()
            run_name = self._runs[self._current]["name"] if self._current is not None else ""
            self._append_line(now, level, text)
            if self.log_dir is None:
                return
            self._pending_writes.append((now, level, run_name, text))
        self._flush_pending_writes()

    def _flush_pending_writes(self) -> None:
        """持文件锁顺序排空待写队列：每弹一条仅短持内存锁，慢盘不阻塞 since()。"""
        with self._file_lock:
            while True:
                with self._lock:
                    if not self._pending_writes:
                        return
                    now, level, run_name, text = self._pending_writes.popleft()
                error = self._append_file(now, level, run_name, text)
                if error is not None:
                    self._warn_file_once(error)

    def _append_line(self, now: dt.datetime, level: str, text: str) -> None:
        """内存里追加一行（调用方持有内存锁）。"""
        self._seq += 1
        self._lines.append({
            "seq": self._seq,
            "time": now.strftime("%H:%M:%S"),
            "level": level,
            "text": text,
            "run": self._current,
        })

    def _warn_file_once(self, error: OSError) -> None:
        """文件写不进：只在内存里提示一次（不再落文件、不走 logging）。"""
        reason = _describe_write_error(error)
        with self._lock:
            if self._file_warned:
                return
            self._file_warned = True
            self._append_line(
                self._clock(),
                "warn",
                f"日志文件写不进：{reason}。界面仍正常显示，请检查目录权限或磁盘空间。",
            )

    def info(self, text: str) -> None:
        self.log("info", text)

    def warn(self, text: str) -> None:
        self.log("warn", text)

    def error(self, text: str) -> None:
        self.log("error", text)

    # ---- 运行 ----

    def start_run(self, name: str) -> int:
        """开始一次运行，返回它的 id。若上一次还未结束，先自动记为 ``stopped``。"""
        with self._lock:
            now = self._clock()
            if self._current is not None:
                self._finish(self._current, "stopped", self._runs[self._current]["result"])
            self._seq += 1
            run_id = self._seq
            self._runs[run_id] = {
                "id": run_id,
                "name": _one_newline(str(name)).replace("\n", " "),
                "start": now.strftime("%H:%M:%S"),
                "status": "running",
                "result": "",
                "rev": self._seq,
            }
            self._current = run_id
            self._trim_runs()
            return run_id

    def end_run(self, status: str, result: str = "") -> None:
        """结束当前运行。``status`` 只认 ``ok`` / ``error`` / ``stopped``。"""
        if status not in RUN_STATUSES:
            raise ValueError(f"运行的结局只认 {RUN_STATUSES}，收到 {status!r}")
        with self._lock:
            if self._current is None:
                raise RuntimeError("没有开着的运行：end_run 之前要先 start_run")
            self._finish(self._current, status, str(result))

    def _finish(self, run_id: int, status: str, result: str) -> None:
        self._seq += 1
        self._runs[run_id].update(status=status, result=result, rev=self._seq)
        self._current = None

    def _trim_runs(self) -> None:
        while len(self._runs) > self._max_runs:
            oldest = next((rid for rid in self._runs if rid != self._current), None)
            if oldest is None:
                return
            del self._runs[oldest]

    # ---- 增量读取 ----

    def since(self, seq: int = 0) -> dict:
        """序号 ``seq`` 之后的变化（JSON 可序列化）。"""
        seq = int(seq or 0)
        with self._lock:
            last = self._seq
            if seq >= last:
                return {"lines": [], "runs": [], "last": last}
            if seq <= 0:
                lines = [dict(line) for line in self._lines]
                runs = [
                    {k: v for k, v in run.items() if k != "rev"}
                    for run in self._runs.values()
                ]
                return {"lines": lines, "runs": runs, "last": last}

            lines: list[dict] = []
            for line in reversed(self._lines):
                if line["seq"] <= seq:
                    break
                lines.append(dict(line))
            lines.reverse()

            runs: list[dict] = []
            for run in reversed(self._runs.values()):
                if run["rev"] <= seq:
                    break
                runs.append({k: v for k, v in run.items() if k != "rev"})
            runs.reverse()

            return {"lines": lines, "runs": runs, "last": last}

    # ---- 落文件 ----

    def log_file_path(self, day: dt.date | None = None) -> Path | None:
        """返回指定日期（默认今天）的日志文件路径；未配置 ``log_dir`` 时返回 ``None``。"""
        if self.log_dir is None:
            return None
        day = day or self._clock().date()
        return self.log_dir / f"{day.isoformat()}.log"

    def _append_file(
        self, now: dt.datetime, level: str, run_name: str, text: str
    ) -> OSError | None:
        """追加一条进当天的文件（调用方持有文件锁）；写不进返回 OSError，不抛。"""
        if self.log_dir is None:
            return None
        today = now.date()
        if self.retention_days > 0 and self._last_cleanup_date != today:
            self._last_cleanup_date = today
            cleanup_old_logs(self.log_dir, retention_days=self.retention_days, today=today)

        path = self.log_file_path(today)
        if path is None:
            return None
        header = f"{now:%Y-%m-%d %H:%M:%S} [{LEVEL_LABELS[level]}]"
        if run_name:
            header += f" {run_name}"
        block = header + "\n" + "".join(f"{_INDENT}{part}\n" for part in text.split("\n"))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="") as f:
                f.write(block)
        except OSError as error:
            return error
        return None


def read_log_file(path: str | Path) -> list[dict]:
    """把一份日志文件读回为 ``[{"date", "time", "level", "run", "text"}, ...]``。"""
    entries: list[dict] = []
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        lines = [line.removesuffix("\r") for line in f.read().split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    for line in lines:
        match = _HEADER_RE.match(line)
        if match and match[3] in _LEVEL_BY_LABEL:
            entries.append({
                "date": match[1],
                "time": match[2],
                "level": _LEVEL_BY_LABEL[match[3]],
                "run": match[4] or "",
                "text": [],
            })
        elif entries and line.startswith(_INDENT):
            entries[-1]["text"].append(line[len(_INDENT):])
        else:
            raise ValueError(
                f"日志文件 {path} 里有一行认不出来：{line!r}——这份文件只该由程序写。"
            )
    for entry in entries:
        entry["text"] = "\n".join(entry["text"])
    return entries


def _describe_write_error(error: OSError) -> str:
    """把常见写盘 OSError 翻成中文原因，不把英文错误码或原始路径直接甩给业务用户。"""
    if isinstance(error, PermissionError) or error.errno in (errno.EACCES, errno.EPERM):
        return "没有写入权限"
    if isinstance(error, FileNotFoundError) or error.errno == errno.ENOENT:
        return "目录不存在或已被移除"
    if isinstance(
        error, (IsADirectoryError, NotADirectoryError, FileExistsError)
    ) or error.errno in (errno.EISDIR, errno.ENOTDIR, errno.EEXIST):
        return "日志路径不是可用目录"
    if error.errno in (errno.ENOSPC, errno.EDQUOT):
        return "磁盘空间不足"
    if error.errno == errno.EROFS:
        return "所在位置只读"
    return "磁盘写入异常"


def _one_newline(text: str) -> str:
    """把 ``\\r\\n`` 与单独的 ``\\r`` 统一成 ``\\n``。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


class RunLogHandler(logging.Handler):
    """把标准 ``logging`` 接进运行日志：WARNING → warn，ERROR 及以上 → error，其余 → info。"""

    def __init__(self, runlog: RunLog, level: int = logging.NOTSET) -> None:
        super().__init__(level)
        self.runlog = runlog

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.levelno >= logging.ERROR:
                level = "error"
            elif record.levelno >= logging.WARNING:
                level = "warn"
            else:
                level = "info"
            self.runlog.log(level, self.format(record))
        except Exception:  # noqa: BLE001 - logging 约定：交给 handleError，不向业务抛异常
            self.handleError(record)
