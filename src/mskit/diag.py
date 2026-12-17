"""一键脱敏诊断包：敏感信息脱敏、环境摘要采集与 zip 打包导出。

面向问题排查场景：用户点击「导出诊断日志」或执行 CLI 诊断命令后，生成一份
可直接发给 IT / 维护者的脱敏压缩包（含 ``summary.json`` 与最近若干天日志），
避免泄露员工姓名、工号、本机用户路径或额外敏感词。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import getpass
import importlib.metadata
import json
import math
import os
import platform as std_platform
import re
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any

from mskit.paths import data_dir, desktop_dir, logs_dir

__all__ = [
    "DIAG_DIR_ENV",
    "DiagnosticResult",
    "collect_env_info",
    "default_diagnostic_zip_path",
    "export_diagnostic_zip",
    "redact_text",
    "reveal_in_file_manager",
]

DIAG_DIR_ENV = "MSKIT_DIAG_DIR"

# 用户名允许空格和内部单引号；末尾单引号属于路径外的引号。
_HOME_TAIL = r"[^\\/\"'\r\n]+(?:'[^\\/\"'\r\n]+)*"
_WIN_HOME_BS_RE = re.compile(
    rf"(?i)(?:\\{{2,4}}\?\\{{1,2}})?[A-Za-z]:\\{{1,2}}Users\\{{1,2}}{_HOME_TAIL}"
)
_UNC_HOME_RE = re.compile(
    rf"(?i)\\{{2,4}}(?:\?\\{{1,2}}UNC\\{{1,2}})?"
    rf"[^\\/\"'\r\n]+\\{{1,2}}Users\\{{1,2}}{_HOME_TAIL}"
)
# 等价分组保留匹配语义，避免包内正则文本被下游误识别为用户路径。
_WIN_HOME_FS_RE = re.compile(rf"(?i)[A-Za-z]:/(?:Users)/{_HOME_TAIL}")
_POSIX_HOME_RE = re.compile(rf"(?<![A-Za-z0-9_.-])/(?:Users|home)/{_HOME_TAIL}")

_LOG_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.log\Z")
_TIMELINE_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})")
_RUNLOG_WARN_ERR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) \[(告警|失败)\](?: (.*))?$")
_RUNLOG_ANY_HEADER_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[.+?\]")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TRUNCATION_BANNER = "[已按大小上限裁剪，仅保留本文件最新末尾内容]\n".encode("utf-8")
_TIMELINE_MAX_ENTRIES = 200
_TIMELINE_EMPTY_TEXT = "暂无操作记录或告警/失败日志。\n"
_TIMELINE_ACTIONS_TRUNCATED_NOTE = (
    "[提示] 部分或全部操作日志因体积上限被裁剪，以下时间线可能不完整。\n"
)


@dataclass(slots=True)
class DiagnosticResult:
    """脱敏诊断包导出结果，便于 GUI 返回前端或 CLI ``--json`` 直接序列化。"""

    zip_path: Path
    log_files: list[str]
    redacted: bool
    truncated: bool
    size_bytes: int
    revealed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "zip_path": str(self.zip_path),
            "log_files": list(self.log_files),
            "redacted": self.redacted,
            "truncated": self.truncated,
            "size_bytes": self.size_bytes,
            "revealed": self.revealed,
        }


def _collect_system_usernames() -> list[str]:
    """收集当前系统用户名候选（仅保留长度 > 2 的非空名字，避免误伤短英文词）。"""
    candidates: set[str] = set()
    # 容器或受限环境可能无 passwd 条目，静默忽略
    with contextlib.suppress(Exception):
        user = getpass.getuser()
        if user and user.strip():
            candidates.add(user.strip())

    for key in ("USER", "USERNAME"):
        val = os.environ.get(key, "").strip()
        if val:
            candidates.add(val)

    return sorted((name for name in candidates if len(name) > 2), key=len, reverse=True)


def _redact_standard_homes(text: str) -> str:
    text = _UNC_HOME_RE.sub("<USER_HOME>", text)
    text = _WIN_HOME_BS_RE.sub("<USER_HOME>", text)
    text = _WIN_HOME_FS_RE.sub("<USER_HOME>", text)
    text = _POSIX_HOME_RE.sub("<USER_HOME>", text)
    return text


def _collect_custom_home_variants() -> list[str]:
    """若当前用户主目录不在常见 /Users、/home、X:\\Users 模式内，补充精确主目录变体。"""
    try:
        home_str = str(Path.home()).rstrip("/\\")
    except Exception:  # noqa: BLE001 - HOME 未设或不可解析时跳过
        return []

    if len(home_str) <= 3:
        return []
    if _redact_standard_homes(home_str) != home_str:
        return []

    variants = {
        home_str,
        home_str.replace("\\", "/"),
        home_str.replace("\\", "\\\\"),
    }
    return sorted((v for v in variants if v), key=len, reverse=True)


def _normalize_extra_secrets(extra_secrets: Iterable[str]) -> tuple[str, ...]:
    """过滤空白、去重并按长度降序规范化额外敏感词。"""
    return tuple(
        sorted(
            {str(item) for item in extra_secrets if item is not None and str(item).strip()},
            key=len,
            reverse=True,
        )
    )


@dataclass(slots=True, frozen=True)
class _TextRedactor:
    """单次调用作用域内的脱敏器快照，预编译环境路径与用户名正则。"""

    custom_home_patterns: tuple[re.Pattern[str], ...]
    secrets: tuple[str, ...]
    username_patterns: tuple[re.Pattern[str], ...]

    def __call__(self, text: str) -> str:
        if not text:
            return text
        result = _redact_standard_homes(text)
        for pattern in self.custom_home_patterns:
            result = pattern.sub("<USER_HOME>", result)
        for secret in self.secrets:
            result = result.replace(secret, "<REDACTED>")
        for pattern in self.username_patterns:
            result = pattern.sub("<USER>", result)
        return result


def _build_text_redactor(
    extra_secrets: Iterable[str] = (),
    *,
    normalized_secrets: tuple[str, ...] | None = None,
) -> _TextRedactor:
    """构造仅在单次调用内复用的脱敏器快照（不做跨调用全局缓存）。"""
    return _TextRedactor(
        custom_home_patterns=tuple(
            re.compile(rf"{re.escape(v)}(?![A-Za-z0-9_.-])", re.IGNORECASE)
            for v in _collect_custom_home_variants()
        ),
        secrets=(
            normalized_secrets
            if normalized_secrets is not None
            else _normalize_extra_secrets(extra_secrets)
        ),
        username_patterns=tuple(
            re.compile(rf"(?<![A-Za-z0-9_]){re.escape(u)}(?![A-Za-z0-9_])", re.IGNORECASE)
            for u in _collect_system_usernames()
        ),
    )


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """对文本中的用户主目录路径、系统用户名与额外敏感词做脱敏替换。

    - 主目录路径（Windows 两种分隔符写法、macOS 与 Linux 主目录，
      及非标准 ``Path.home()``）统一替换为 ``<USER_HOME>``；
    - 调用方传入的 ``extra_secrets``（按长度降序精确替换）替换为 ``<REDACTED>``；
    - 系统用户名（长度 ``> 2``，避开超短名误伤普通英文词）按 ASCII 词边界替换为 ``<USER>``。
    """
    if not text:
        return text
    return _build_text_redactor(extra_secrets)(text)


_MAX_REDACT_DEPTH = 16


def _safe_str(value: Any) -> str:
    try:
        return str(value)
    except Exception:  # noqa: BLE001 - 任意异常对象不得拖垮诊断脱敏
        return f"<{type(value).__name__}>"


def _unique_redacted_key(existing: Mapping[str, Any], key: str) -> str:
    if key not in existing:
        return key
    suffix = 2
    while f"{key}-{suffix}" in existing:
        suffix += 1
    return f"{key}-{suffix}"


def _redact_value(
    value: Any,
    extra_secrets: Iterable[str] = (),
    *,
    _depth: int = 0,
    _seen: set[int] | None = None,
    _redactor: _TextRedactor | None = None,
) -> Any:
    """递归把任意结构转换成可 JSON 序列化且完成脱敏的值（防数字密钥泄露、NaN 与循环引用）。"""
    redactor = _redactor if _redactor is not None else _build_text_redactor(extra_secrets)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, (int, float)):
        if redactor.secrets:
            text_val = str(value)
            if redactor(text_val) != text_val:
                return "<REDACTED>"
        return value
    if isinstance(value, str):
        return redactor(value)
    if isinstance(value, PurePath):
        return redactor(str(value))

    if isinstance(value, (Mapping, list, tuple, set)):
        if _depth >= _MAX_REDACT_DEPTH:
            return redactor(_safe_str(value))
        obj_id = id(value)
        seen = set() if _seen is None else _seen
        if obj_id in seen:
            return "<CIRCULAR_REF>"
        seen.add(obj_id)
        try:
            if isinstance(value, Mapping):
                result: dict[str, Any] = {}
                for k, v in value.items():
                    redacted_key = redactor(_safe_str(k))
                    unique_key = _unique_redacted_key(result, redacted_key)
                    result[unique_key] = _redact_value(
                        v, _depth=_depth + 1, _seen=seen, _redactor=redactor
                    )
                return result
            return [
                _redact_value(item, _depth=_depth + 1, _seen=seen, _redactor=redactor)
                for item in value
            ]
        finally:
            seen.discard(obj_id)

    return redactor(_safe_str(value))


def _installed_package_version(package_name: str) -> str | None:
    try:
        return importlib.metadata.version(package_name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _collect_env_info_with_redactor(
    app_id: str,
    app_version: str,
    extra: dict[str, Any] | None,
    redactor: _TextRedactor,
) -> dict[str, Any]:
    from mskit import get_version

    info: dict[str, Any] = {
        "app_id": redactor(str(app_id)),
        "app_version": redactor(str(app_version)),
        "mskit_version": get_version(),
        "msui_version": _installed_package_version("msui"),
        "python_version": std_platform.python_version(),
        "platform": redactor(std_platform.platform()),
        "frozen": bool(getattr(sys, "frozen", False)),
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    if extra is not None:
        info["extra"] = _redact_value(extra, _redactor=redactor)
    return info


def collect_env_info(
    app_id: str,
    app_version: str,
    extra: dict[str, Any] | None = None,
    *,
    extra_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """采集应用与运行环境摘要，并对文本字段执行脱敏处理。"""
    redactor = _build_text_redactor(extra_secrets)
    return _collect_env_info_with_redactor(app_id, app_version, extra, redactor)


def _select_recent_dated_files(
    directory: Path, pattern: re.Pattern[str], max_days: int
) -> list[Path]:
    """按日期倒序选出最近 ``max_days`` 份匹配 ``pattern`` 的常规文件。"""
    if max_days <= 0:
        return []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []

    dated: list[tuple[dt.date, Path]] = []
    for entry in entries:
        match = pattern.match(entry.name)
        if not match:
            continue
        try:
            file_date = dt.date.fromisoformat(match.group(1))
        except ValueError:
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
        except OSError:
            continue
        dated.append((file_date, entry))

    dated.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in dated[:max_days]]


def _valid_utf8_tail(data: bytes, budget: int) -> bytes:
    """从 UTF-8 字节串末尾截取不超过 ``budget`` 字节的有效 UTF-8 片段。"""
    if budget <= 0 or not data:
        return b""
    if len(data) <= budget:
        return data
    chunk = data[-budget:]
    # 跳过开头可能被截断的 UTF-8 续字节（10xxxxxx），确保 decode("utf-8") 永不乱码。
    idx = 0
    while idx < len(chunk) and (chunk[idx] & 0xC0) == 0x80:
        idx += 1
    return chunk[idx:]


def _unique_zip_path(directory: Path, stem: str) -> Path:
    """在目标目录生成不与现有文件重名的 zip 路径，冲突时自动追加 ``-2``、``-3``。"""
    candidate = directory / f"{stem}.zip"
    if not candidate.exists():
        return candidate
    suffix = 2
    while True:
        candidate = directory / f"{stem}-{suffix}.zip"
        if not candidate.exists():
            return candidate
        suffix += 1


def default_diagnostic_zip_path(
    app_id: str,
    *,
    fallback_dir: str | Path | None = None,
    now: dt.datetime | None = None,
) -> Path:
    """生成诊断包默认落盘路径：优先放用户桌面，桌面不可用时退回 ``diag`` 目录。

    若环境变量 ``MSKIT_DIAG_DIR`` 设置了非空路径，则优先写入该目录（供测试与 CI
    隔离，避免污染真实桌面）；空串或纯空白视作未设置。

    文件名格式为 ``<safe_id>-diag-YYYYMMDD-HHMMSS.zip``，同目录重名时自动追加
    ``-2``、``-3`` 防止覆盖。
    """
    safe_id = _SAFE_NAME_RE.sub("_", str(app_id).strip()).strip("._-") or "app"
    moment = now if now is not None else dt.datetime.now()
    stamp = moment.strftime("%Y%m%d-%H%M%S")
    stem = f"{safe_id}-diag-{stamp}"

    override = os.environ.get(DIAG_DIR_ENV, "").strip()
    if override:
        target_dir = Path(override)
    else:
        desktop = desktop_dir()
        if desktop is not None:
            target_dir = desktop
        else:
            if fallback_dir is not None and (
                not isinstance(fallback_dir, str) or fallback_dir.strip()
            ):
                base = (
                    Path(fallback_dir.strip())
                    if isinstance(fallback_dir, str)
                    else Path(fallback_dir)
                )
            else:
                base = data_dir()
            target_dir = base / "diag"
    return _unique_zip_path(target_dir, stem)


def reveal_in_file_manager(path: str | Path, *, allow_ui: bool = True) -> bool:
    """在系统文件管理器中高亮选中目标文件；无头/测试环境或异常时静默返回 ``False``。

    返回 ``True`` 仅表示已成功拉起文件管理器进程，不强保证系统窗口抢焦。
    """
    if not allow_ui:
        return False
    if (
        os.environ.get("MSLAUNCHPAD_SCHEDULED", "").strip() == "1"
        or os.environ.get("APP_SMOKE", "").strip() == "1"
        or bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip())
    ):
        return False

    try:
        resolved = Path(path).resolve()
        resolved_str = str(resolved)
        if sys.platform == "win32":
            if '"' in resolved_str:
                return False
            system_root = os.environ.get("SYSTEMROOT", "").strip() or r"C:\Windows"
            explorer_exe = Path(system_root) / "explorer.exe"
            if explorer_exe.is_file():
                explorer_str = str(explorer_exe)
                if '"' in explorer_str:
                    return False
                # 直接构造单条命令串，避免 list2cmdline 给 /select, 整段加引号导致带空格路径失效。
                cmd_str = f'"{explorer_str}" /select,"{resolved_str}"'
                subprocess.Popen(cmd_str, shell=False)  # noqa: S603
                return True
            startfile = getattr(os, "startfile", None)
            if startfile is None:
                return False
            startfile(str(resolved.parent))
            return True

        if sys.platform == "darwin":
            open_exe = Path("/usr/bin/open")
            executable = str(open_exe) if open_exe.is_file() else "open"
            cmd = [executable, "-R", resolved_str]
        else:
            executable = next(
                (
                    str(candidate)
                    for candidate in (Path("/usr/bin/xdg-open"), Path("/bin/xdg-open"))
                    if candidate.is_file()
                ),
                "/usr/bin/xdg-open",
            )
            cmd = [executable, str(resolved.parent)]
        # 仅调用系统文件管理器定位已生成的本地文件，命令与参数均无 shell 注入。
        subprocess.Popen(cmd, shell=False)  # noqa: S603
        return True
    except Exception:  # noqa: BLE001 - 文件管理器拉起失败绝不中断诊断包导出
        return False


def _collect_redacted_files(
    selected_paths: list[Path],
    *,
    arc_prefix: str,
    redactor: _TextRedactor,
    remaining: int,
    remaining_read_bytes: int,
    partially_truncated: list[str],
    omitted_files: list[str],
    read_errors: list[str],
) -> tuple[list[tuple[str, bytes]], bool, int, int]:
    """在字节预算内按序读取、脱敏并裁剪一组日志文件。"""
    included: list[tuple[str, bytes]] = []
    truncated = False

    for index, file_path in enumerate(selected_paths):
        arcname = f"{arc_prefix}/{file_path.name}"
        if remaining <= 0 or remaining_read_bytes <= 0:
            truncated = True
            omitted_files.extend(
                f"{arc_prefix}/{path.name}" for path in selected_paths[index:]
            )
            break
        try:
            # 限制输入读取量；文件在读取期间增长也不会超本次预算。
            with file_path.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                offset = max(0, size - remaining_read_bytes)
                stream.seek(offset)
                raw_bytes = stream.read(min(size, remaining_read_bytes))
                # 脱敏和丢弃不完整首行会缩短输出，不能因此补回输入读取预算。
                remaining_read_bytes -= len(raw_bytes)
        except OSError:
            read_errors.append(arcname)
            continue

        source_truncated = offset > 0
        if source_truncated:
            # 丢掉不完整的首行，防止半截用户名或密钥绕过脱敏。
            _, separator, raw_bytes = raw_bytes.partition(b"\n")
            if not separator:
                raw_bytes = b""
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        redacted_bytes = redactor(raw_text).encode("utf-8")
        if not source_truncated and len(redacted_bytes) <= remaining:
            included.append((arcname, redacted_bytes))
            remaining -= len(redacted_bytes)
            continue

        truncated = True
        if remaining > len(_TRUNCATION_BANNER):
            tail = _valid_utf8_tail(redacted_bytes, remaining - len(_TRUNCATION_BANNER))
            payload = _TRUNCATION_BANNER + tail
        else:
            payload = _valid_utf8_tail(redacted_bytes, remaining)
        if payload:
            included.append((arcname, payload))
            partially_truncated.append(arcname)
        else:
            omitted_files.append(arcname)
        remaining = 0

    return included, truncated, remaining, remaining_read_bytes


def _summarize_detail(detail: Any, max_chars: int = 160) -> str:
    if detail is None:
        return ""
    if isinstance(detail, str):
        text = " ".join(detail.splitlines()).strip()
    else:
        text = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
    if len(text) > max_chars:
        return text[: max_chars - 1] + "…"
    return text


def _normalize_timeline_ts(raw_ts: Any) -> str | None:
    if not isinstance(raw_ts, str):
        return None
    match = _TIMELINE_TS_RE.match(raw_ts.strip())
    if not match:
        return None
    normalized = f"{match.group(1)} {match.group(2)}"
    try:
        dt.datetime.strptime(normalized, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return normalized


def _build_timeline_text(
    ordered_logs: list[tuple[str, bytes]],
    ordered_actions: list[tuple[str, bytes]],
    *,
    redactor: _TextRedactor,
    actions_truncated: bool = False,
) -> str:
    """合并操作日志与运行日志中的告警/失败条目，按时间正序输出最近 200 条可读时间线。"""
    events: list[tuple[str, int, str]] = []
    seq = 0

    for _, payload in ordered_actions:
        text = payload.decode("utf-8", errors="replace").lstrip("\ufeff")
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            ts_norm = _normalize_timeline_ts(item.get("ts"))
            if ts_norm is None:
                continue
            source = str(item.get("source") or "ui")
            status = str(item.get("status") or "ok")
            action = str(item.get("action") or "")
            target = str(item.get("target") or "")
            duration_ms = item.get("duration_ms")
            detail_text = _summarize_detail(item.get("detail"))

            parts = [f"{ts_norm} [操作][{source}][{status}] {action}".rstrip()]
            if target:
                parts.append(f"-> {target}")
            if duration_ms is not None and not isinstance(duration_ms, bool):
                parts.append(f"({duration_ms}ms)")
            if detail_text:
                parts.append(f"| {detail_text}")
            events.append((ts_norm, seq, " ".join(parts)))
            seq += 1

    for _, payload in ordered_logs:
        text = payload.decode("utf-8", errors="replace")
        current_ts: str | None = None
        current_prefix: str = ""
        current_body: list[str] = []

        def _flush_log_event() -> None:
            nonlocal seq, current_ts, current_prefix, current_body
            if current_ts is None:
                return
            summary_body = _summarize_detail(" ".join(current_body), max_chars=200)
            rendered = f"{current_prefix}: {summary_body}" if summary_body else current_prefix
            events.append((current_ts, seq, rendered))
            seq += 1
            current_ts = None
            current_prefix = ""
            current_body = []

        for raw_line in text.splitlines():
            line = raw_line.rstrip("\r")
            match = _RUNLOG_WARN_ERR_RE.match(line)
            if match:
                _flush_log_event()
                date_str, time_str, label, run_name = match.groups()
                current_ts = f"{date_str} {time_str}"
                run_suffix = f" {run_name.strip()}" if run_name and run_name.strip() else ""
                current_prefix = f"{current_ts} [日志][{label}]{run_suffix}"
                current_body = []
            elif _RUNLOG_ANY_HEADER_RE.match(line):
                _flush_log_event()
            elif current_ts is not None and line.startswith("    "):
                stripped = line[4:].strip()
                if stripped:
                    current_body.append(stripped)
        _flush_log_event()

    header = _TIMELINE_ACTIONS_TRUNCATED_NOTE if actions_truncated else ""
    if not events:
        return header + _TIMELINE_EMPTY_TEXT

    events.sort(key=lambda item: (item[0], item[1]))
    recent_events = events[-_TIMELINE_MAX_ENTRIES:]
    timeline = header + "\n".join(line for _, _, line in recent_events) + "\n"
    return redactor(timeline)


def _write_zip_atomic(target_path: Path, entries: list[tuple[str, bytes]]) -> int:
    """以临时文件 + fsync + 原子替换的方式写出 zip 归档，返回最终文件字节数。"""
    temporary_path: Path | None = None
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for arcname, payload in entries:
                    zf.writestr(arcname, payload)
            temporary.flush()
            with contextlib.suppress(OSError, ValueError):
                os.fsync(temporary.fileno())
        size_bytes = temporary_path.stat().st_size
        os.replace(temporary_path, target_path)
        temporary_path = None
        return size_bytes
    finally:
        if temporary_path is not None:
            with contextlib.suppress(OSError):
                temporary_path.unlink(missing_ok=True)


def export_diagnostic_zip(
    output_path: str | Path | None = None,
    *,
    app_id: str,
    app_version: str,
    log_dir: str | Path | None = None,
    action_log_dir: str | Path | None = None,
    max_days: int = 7,
    max_bytes: int = 5 * 1024 * 1024,
    extra_info: dict[str, Any] | None = None,
    extra_secrets: Iterable[str] = (),
    reveal: bool = False,
) -> DiagnosticResult:
    """生成脱敏诊断 zip 包，内含 ``summary.json``、``timeline.txt``、运行日志与操作日志。

    - 未显式传入 ``output_path`` 时默认落到用户桌面（失败时自动降级到 ``data_dir() / "diag"``）；
    - 若 ``log_dir`` 或 ``action_log_dir`` 不存在或为空，仍正常生成诊断包；
    - 若日志总大小超出 ``max_bytes``，优先保留最新日志并在 ``summary.json`` 说明裁剪情况；
    - 传入 ``reveal=True`` 时尽力在系统文件管理器中高亮选中生成的诊断包（无头/测试环境不弹窗）。
    """
    redactor = _build_text_redactor(extra_secrets)
    target_path = (
        Path(output_path) if output_path is not None else default_diagnostic_zip_path(app_id)
    )

    source_log_dir = Path(log_dir) if log_dir is not None else logs_dir()
    source_action_dir = Path(action_log_dir) if action_log_dir is not None else source_log_dir
    effective_max_days = max(0, int(max_days))
    effective_max_bytes = max(0, int(max_bytes))

    from mskit.actionlog import ACTION_LOG_FILE_RE

    selected_logs = _select_recent_dated_files(source_log_dir, _LOG_FILE_RE, effective_max_days)
    selected_actions = _select_recent_dated_files(
        source_action_dir, ACTION_LOG_FILE_RE, effective_max_days
    )

    partially_truncated: list[str] = []
    omitted_files: list[str] = []
    read_errors: list[str] = []
    action_reserve = effective_max_bytes // 4 if (selected_logs and selected_actions) else 0
    logs_budget = effective_max_bytes - action_reserve

    included_logs, logs_truncated, logs_rem, logs_rem_read = _collect_redacted_files(
        selected_logs,
        arc_prefix="logs",
        redactor=redactor,
        remaining=logs_budget,
        remaining_read_bytes=logs_budget,
        partially_truncated=partially_truncated,
        omitted_files=omitted_files,
        read_errors=read_errors,
    )
    actions_budget = action_reserve + logs_rem
    actions_read_budget = action_reserve + logs_rem_read
    included_actions, actions_truncated, _, _ = _collect_redacted_files(
        selected_actions,
        arc_prefix="actions",
        redactor=redactor,
        remaining=actions_budget,
        remaining_read_bytes=actions_read_budget,
        partially_truncated=partially_truncated,
        omitted_files=omitted_files,
        read_errors=read_errors,
    )
    truncated = logs_truncated or actions_truncated

    # 选材时按新到旧优先，落盘进 zip 按日期正序排列便于维护者阅读。
    ordered_logs = sorted(included_logs, key=lambda item: item[0])
    ordered_actions = sorted(included_actions, key=lambda item: item[0])
    log_names = [arcname for arcname, _ in ordered_logs]
    action_names = [arcname for arcname, _ in ordered_actions]

    timeline_bytes = _build_timeline_text(
        ordered_logs,
        ordered_actions,
        redactor=redactor,
        actions_truncated=actions_truncated,
    ).encode("utf-8")

    env_info = _collect_env_info_with_redactor(
        app_id=app_id,
        app_version=app_version,
        extra=extra_info,
        redactor=redactor,
    )
    summary = {
        "env": env_info,
        "redacted": True,
        "max_days": effective_max_days,
        "max_bytes": effective_max_bytes,
        "truncated": truncated,
        "truncation_note": (
            "日志总大小超出上限，已优先保留最新日志并裁剪较旧内容。"
            if truncated
            else ""
        ),
        "log_files": log_names,
        "action_files": action_names,
        "partially_truncated_files": sorted(partially_truncated),
        "omitted_files": sorted(omitted_files),
        "read_errors": sorted(read_errors),
        "files": ["summary.json", "timeline.txt", *log_names, *action_names],
    }
    summary_bytes = json.dumps(
        summary, ensure_ascii=False, indent=2, allow_nan=False
    ).encode("utf-8")

    zip_entries: list[tuple[str, bytes]] = [
        ("summary.json", summary_bytes),
        ("timeline.txt", timeline_bytes),
        *ordered_logs,
        *ordered_actions,
    ]

    final_path = target_path
    try:
        size_bytes = _write_zip_atomic(final_path, zip_entries)
    except Exception as exc:
        fallback_diag_dir = data_dir() / "diag"
        if output_path is None and final_path.parent != fallback_diag_dir:
            final_path = _unique_zip_path(fallback_diag_dir, target_path.stem)
            try:
                size_bytes = _write_zip_atomic(final_path, zip_entries)
            except Exception as fallback_exc:
                raise OSError("诊断包导出失败，请检查目标目录权限和磁盘空间。") from fallback_exc
        else:
            raise OSError("诊断包导出失败，请检查目标目录权限和磁盘空间。") from exc

    revealed = reveal_in_file_manager(final_path) if reveal else False
    return DiagnosticResult(
        zip_path=final_path,
        log_files=log_names,
        redacted=True,
        truncated=truncated,
        size_bytes=size_bytes,
        revealed=revealed,
    )
