"""用户操作日志底座：结构化 JSONL 按天落盘、脱敏裁剪与过期清理。

面向 GUI 点击、前端桥接调用、前端报错、应用生命周期与 CLI 关键动作的追踪：

- 按天写入 ``<log_dir>/actions-YYYY-MM-DD.jsonl``（UTF-8 JSON Lines）；
- 线程安全且慢盘隔离：内存锁只入队，文件锁顺序落盘，写入失败静默降级不中断业务；
- 落盘前统一经 :func:`mskit.diag.redact_text` 脱敏并自动裁剪过长文本与超大嵌套对象；
- 初始化及跨天轮转时自动清理超过 ``retention_days``（默认 30）天的旧操作日志。
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import math
import re
import threading
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path, PurePath
from typing import Any

from mskit.diag import redact_text

__all__ = [
    "ACTION_LOG_FILE_RE",
    "ACTION_SOURCES",
    "ACTION_STATUSES",
    "ActionLog",
    "cleanup_old_action_logs",
    "read_action_log_file",
]

ACTION_SOURCES = ("ui", "bridge", "frontend", "lifecycle", "cli")
ACTION_STATUSES = ("ok", "error", "busy", "info")

ACTION_LOG_FILE_RE = re.compile(r"^actions-(\d{4}-\d{2}-\d{2})\.jsonl\Z")
_ACTION_LOG_FILE_RE = ACTION_LOG_FILE_RE
_SHORT_FIELD_MAX_CHARS = 256
_MAX_DETAIL_DEPTH = 4
_MAX_DETAIL_ITEMS = 50
_TRUNCATE_SUFFIX = "…[已截断]"


def cleanup_old_action_logs(
    log_dir: str | Path,
    retention_days: int = 30,
    today: dt.date | None = None,
) -> list[Path]:
    """清理超过 ``retention_days`` 天的 ``actions-YYYY-MM-DD.jsonl`` 旧操作日志。

    - 仅删除文件名严格符合 ``actions-YYYY-MM-DD.jsonl`` 且为常规文件（非目录、非符号链接）的文件；
    - ``retention_days <= 0`` 时不执行删除；
    - 目录不存在或单文件权限/占用导致删除失败时静默跳过，绝不抛异常；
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
        match = _ACTION_LOG_FILE_RE.match(entry.name)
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


def read_action_log_file(path: str | Path) -> list[dict[str, Any]]:
    """读取一份 ``actions-YYYY-MM-DD.jsonl`` 文件并返回记录列表。

    空行与无法解析为 JSON 对象的损坏行会被安全跳过，避免异常中断排查流程。
    """
    records: list[dict[str, Any]] = []
    with Path(path).open(encoding="utf-8-sig", errors="replace", newline="") as stream:
        for raw_line in stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
    return records


def _has_dated_action_files(directory: Path) -> bool:
    try:
        return any(_ACTION_LOG_FILE_RE.match(entry.name) for entry in directory.iterdir())
    except OSError:
        return False


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_TRUNCATE_SUFFIX):
        return text[:max_chars]
    return text[: max_chars - len(_TRUNCATE_SUFFIX)] + _TRUNCATE_SUFFIX


def _safe_str(value: Any) -> str:
    try:
        return str(value)
    except Exception:  # noqa: BLE001 - 任意异常对象不得中断操作日志记录
        return f"<{type(value).__name__}>"


def _normalize_short_field(value: Any, *, default: str = "") -> str:
    if value is None:
        return default
    return _safe_str(value).strip() or default


def _sanitize_text(text: str, *, max_chars: int, extra_secrets: tuple[str, ...]) -> str:
    redacted = redact_text(text, extra_secrets=extra_secrets)
    return _truncate_text(redacted, max_chars)


def _unique_dict_key(existing: Mapping[str, Any], key: str) -> str:
    if key not in existing:
        return key
    suffix = 2
    while f"{key}-{suffix}" in existing:
        suffix += 1
    return f"{key}-{suffix}"


def _sanitize_detail(
    value: Any,
    *,
    max_chars: int,
    extra_secrets: tuple[str, ...],
    depth: int = 0,
) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, (int, float)):
        if extra_secrets:
            text_val = _safe_str(value)
            if redact_text(text_val, extra_secrets=extra_secrets) != text_val:
                return "<REDACTED>"
        return value
    if isinstance(value, str):
        return _sanitize_text(value, max_chars=max_chars, extra_secrets=extra_secrets)
    if isinstance(value, PurePath):
        return _sanitize_text(_safe_str(value), max_chars=max_chars, extra_secrets=extra_secrets)
    if depth >= _MAX_DETAIL_DEPTH:
        return _sanitize_text(_safe_str(value), max_chars=max_chars, extra_secrets=extra_secrets)
    if isinstance(value, Mapping):
        sanitized_dict: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= _MAX_DETAIL_ITEMS:
                trunc_key = _unique_dict_key(sanitized_dict, "__truncated__")
                sanitized_dict[trunc_key] = f"已省略其余 {len(value) - idx} 项"
                break
            raw_key = _sanitize_text(
                _safe_str(k), max_chars=_SHORT_FIELD_MAX_CHARS, extra_secrets=extra_secrets
            )
            key = _unique_dict_key(sanitized_dict, raw_key)
            sanitized_dict[key] = _sanitize_detail(
                v, max_chars=max_chars, extra_secrets=extra_secrets, depth=depth + 1
            )
        return sanitized_dict
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        sanitized_list = [
            _sanitize_detail(
                item, max_chars=max_chars, extra_secrets=extra_secrets, depth=depth + 1
            )
            for item in items[:_MAX_DETAIL_ITEMS]
        ]
        if len(items) > _MAX_DETAIL_ITEMS:
            sanitized_list.append(f"…[已省略其余 {len(items) - _MAX_DETAIL_ITEMS} 项]")
        return sanitized_list
    return _sanitize_text(_safe_str(value), max_chars=max_chars, extra_secrets=extra_secrets)


def _normalize_duration_ms(duration_ms: int | float | None) -> int | None:
    if duration_ms is None or isinstance(duration_ms, bool):
        return None
    if isinstance(duration_ms, float) and not math.isfinite(duration_ms):
        return None
    try:
        return int(duration_ms)
    except (TypeError, ValueError, OverflowError):
        return None


class ActionLog:
    """线程安全的用户操作日志记录器，支持脱敏裁剪、按天 JSONL 落盘与自动清理。"""

    def __init__(
        self,
        *,
        log_dir: str | Path | None = None,
        retention_days: int = 30,
        max_entries: int = 1000,
        max_str_length: int = 2000,
        extra_secrets: Iterable[str] = (),
        clock: Callable[[], dt.datetime] = dt.datetime.now,
    ) -> None:
        self._lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._pending_writes: deque[tuple[dt.date, str]] = deque()
        self._entries: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_entries)))
        self._max_str_length = max(32, int(max_str_length))
        self._extra_secrets = tuple(extra_secrets)
        self._clock = clock
        self.log_dir = Path(log_dir) if log_dir is not None else None
        self.retention_days = int(retention_days)
        self._last_cleanup_date: dt.date | None = None

        if (
            self.log_dir is not None
            and self.retention_days > 0
            and _has_dated_action_files(self.log_dir)
        ):
            today = self._clock().date()
            cleanup_old_action_logs(self.log_dir, retention_days=self.retention_days, today=today)
            self._last_cleanup_date = today

    def record(
        self,
        action: str | None,
        *,
        source: str | None = "ui",
        target: str | None = "",
        status: str | None = "ok",
        duration_ms: int | None = None,
        detail: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        """记录一条操作日志并尽力落盘，写入失败时静默降级绝不抛异常。"""
        clean_source = _sanitize_text(
            _normalize_short_field(source, default="ui"),
            max_chars=_SHORT_FIELD_MAX_CHARS,
            extra_secrets=self._extra_secrets,
        )
        clean_action = _sanitize_text(
            _normalize_short_field(action),
            max_chars=_SHORT_FIELD_MAX_CHARS,
            extra_secrets=self._extra_secrets,
        )
        clean_target = _sanitize_text(
            _normalize_short_field(target),
            max_chars=_SHORT_FIELD_MAX_CHARS,
            extra_secrets=self._extra_secrets,
        )
        clean_status = _sanitize_text(
            _normalize_short_field(status, default="ok"),
            max_chars=_SHORT_FIELD_MAX_CHARS,
            extra_secrets=self._extra_secrets,
        )
        clean_duration = _normalize_duration_ms(duration_ms)
        if detail is None:
            clean_detail: dict[str, Any] | str | None = None
        elif isinstance(detail, Mapping):
            clean_detail = _sanitize_detail(
                detail,
                max_chars=self._max_str_length,
                extra_secrets=self._extra_secrets,
            )
        else:
            clean_detail = _sanitize_text(
                _safe_str(detail),
                max_chars=self._max_str_length,
                extra_secrets=self._extra_secrets,
            )

        with self._lock:
            now = self._clock()
            ts = now.astimezone().isoformat(timespec="seconds")
            entry: dict[str, Any] = {
                "ts": ts,
                "source": clean_source,
                "action": clean_action,
                "target": clean_target,
                "status": clean_status,
                "duration_ms": clean_duration,
                "detail": clean_detail,
            }
            self._entries.append(entry)
            if self.log_dir is None:
                return copy.deepcopy(entry)
            line = (
                json.dumps(entry, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                + "\n"
            )
            self._pending_writes.append((now.date(), line))

        self._flush_pending_writes()
        return copy.deepcopy(entry)

    def record_frontend_error(
        self,
        message: str | None,
        *,
        target: str | None = "",
        detail: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        """便捷记录前端未捕获异常或界面错误事件。"""
        msg_text = "" if message is None else _safe_str(message)
        merged_detail: dict[str, Any] | str | None
        if detail is None:
            merged_detail = msg_text
        elif isinstance(detail, Mapping):
            merged_detail = {"message": msg_text}
            for k, v in detail.items():
                if isinstance(k, str) and k == "message":
                    if v is not None and (detail_msg := _safe_str(v)) and detail_msg != msg_text:
                        fallback_key = _unique_dict_key(detail, "detail_message")
                        fallback_key = _unique_dict_key(merged_detail, fallback_key)
                        merged_detail[fallback_key] = v
                    continue
                merged_detail[k] = v
        else:
            extra_text = _safe_str(detail)
            if msg_text and extra_text:
                merged_detail = f"{msg_text}\n{extra_text}"
            else:
                merged_detail = msg_text or extra_text
        return self.record(
            "frontend_error",
            source="frontend",
            target=target,
            status="error",
            detail=merged_detail,
        )

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """返回内存中最近 ``limit`` 条操作日志（按时间正序）。"""
        count = int(limit)
        if count <= 0:
            return []
        with self._lock:
            items = list(self._entries)[-count:]
        return copy.deepcopy(items)

    def action_log_file_path(self, day: dt.date | None = None) -> Path | None:
        """返回指定日期（默认今天）的操作日志路径；未配置 ``log_dir`` 时返回 ``None``。"""
        if self.log_dir is None:
            return None
        target_day = day if day is not None else self._clock().date()
        return self.log_dir / f"actions-{target_day.isoformat()}.jsonl"

    def _flush_pending_writes(self) -> None:
        with self._file_lock:
            while True:
                with self._lock:
                    if not self._pending_writes:
                        return
                    day, line = self._pending_writes.popleft()
                self._append_file(day, line)

    def _append_file(self, day: dt.date, line: str) -> None:
        if self.log_dir is None:
            return
        if self.retention_days > 0 and self._last_cleanup_date != day:
            self._last_cleanup_date = day
            cleanup_old_action_logs(self.log_dir, retention_days=self.retention_days, today=day)

        path = self.action_log_file_path(day)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="") as stream:
                stream.write(line)
        except OSError:
            # 写入失败静默降级，绝不中断调用方业务。
            return
