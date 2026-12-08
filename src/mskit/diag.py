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
import os
import platform as std_platform
import re
import sys
import tempfile
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any

from mskit.paths import data_dir, logs_dir

__all__ = [
    "DiagnosticResult",
    "collect_env_info",
    "export_diagnostic_zip",
    "redact_text",
]

# 用户名允许空格和内部单引号；末尾单引号属于路径外的引号。
_HOME_TAIL = r"[^\\/\"'\r\n]+(?:'[^\\/\"'\r\n]+)*"
_WIN_HOME_BS_RE = re.compile(
    rf"(?i)(?:\\{{2,4}}\?\\{{1,2}})?[A-Za-z]:\\{{1,2}}Users\\{{1,2}}{_HOME_TAIL}"
)
_UNC_HOME_RE = re.compile(
    rf"(?i)\\{{2,4}}(?:\?\\{{1,2}}UNC\\{{1,2}})?"
    rf"[^\\/\"'\r\n]+\\{{1,2}}Users\\{{1,2}}{_HOME_TAIL}"
)
_WIN_HOME_FS_RE = re.compile(rf"(?i)[A-Za-z]:/Users/{_HOME_TAIL}")
_POSIX_HOME_RE = re.compile(rf"(?<![A-Za-z0-9_.-])/(?:Users|home)/{_HOME_TAIL}")

_LOG_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.log\Z")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TRUNCATION_BANNER = "[已按大小上限裁剪，仅保留本文件最新末尾内容]\n".encode("utf-8")


@dataclass(slots=True)
class DiagnosticResult:
    """脱敏诊断包导出结果，便于 GUI 返回前端或 CLI ``--json`` 直接序列化。"""

    zip_path: Path
    log_files: list[str]
    redacted: bool
    truncated: bool
    size_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "zip_path": str(self.zip_path),
            "log_files": list(self.log_files),
            "redacted": self.redacted,
            "truncated": self.truncated,
            "size_bytes": self.size_bytes,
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


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """对文本中的用户主目录路径、系统用户名与额外敏感词做脱敏替换。

    - 主目录路径（``C:\\Users\\<name>``、``C:/Users/<name>``、``/Users/<name>``、
      ``/home/<name>`` 及非标准 ``Path.home()``）统一替换为 ``<USER_HOME>``；
    - 调用方传入的 ``extra_secrets``（按长度降序精确替换）替换为 ``<REDACTED>``；
    - 系统用户名（长度 ``> 2``，避开超短名误伤普通英文词）按 ASCII 词边界替换为 ``<USER>``。
    """
    if not text:
        return text

    result = _redact_standard_homes(text)

    for home_variant in _collect_custom_home_variants():
        pattern = re.compile(
            rf"{re.escape(home_variant)}(?![A-Za-z0-9_.-])",
            re.IGNORECASE,
        )
        result = pattern.sub("<USER_HOME>", result)

    secrets = sorted(
        {str(item) for item in extra_secrets if item is not None and str(item).strip()},
        key=len,
        reverse=True,
    )
    for secret in secrets:
        result = result.replace(secret, "<REDACTED>")

    for username in _collect_system_usernames():
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_]){re.escape(username)}(?![A-Za-z0-9_])",
            re.IGNORECASE,
        )
        result = pattern.sub("<USER>", result)

    return result


def _redact_value(value: Any, extra_secrets: Iterable[str] = ()) -> Any:
    """递归把任意结构转换成可 JSON 序列化且完成脱敏的值。"""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value, extra_secrets=extra_secrets)
    if isinstance(value, PurePath):
        return redact_text(str(value), extra_secrets=extra_secrets)
    if isinstance(value, Mapping):
        return {
            redact_text(str(k), extra_secrets=extra_secrets): _redact_value(v, extra_secrets)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [_redact_value(item, extra_secrets) for item in value]
    return redact_text(str(value), extra_secrets=extra_secrets)


def _installed_package_version(package_name: str) -> str | None:
    try:
        return importlib.metadata.version(package_name)
    except importlib.metadata.PackageNotFoundError:
        return None


def collect_env_info(
    app_id: str,
    app_version: str,
    extra: dict[str, Any] | None = None,
    *,
    extra_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """采集应用与运行环境摘要，并对文本字段执行脱敏处理。"""
    from mskit import get_version

    extra_secrets = tuple(extra_secrets)
    info: dict[str, Any] = {
        "app_id": redact_text(str(app_id), extra_secrets=extra_secrets),
        "app_version": redact_text(str(app_version), extra_secrets=extra_secrets),
        "mskit_version": get_version(),
        "msui_version": _installed_package_version("msui"),
        "python_version": std_platform.python_version(),
        "platform": redact_text(std_platform.platform(), extra_secrets=extra_secrets),
        "frozen": bool(getattr(sys, "frozen", False)),
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    if extra is not None:
        info["extra"] = _redact_value(extra, extra_secrets=extra_secrets)
    return info


def _select_recent_log_files(directory: Path, max_days: int) -> list[Path]:
    """按日期倒序选出最近 ``max_days`` 份符合 ``YYYY-MM-DD.log`` 命名的常规日志文件。"""
    if max_days <= 0:
        return []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []

    dated: list[tuple[dt.date, Path]] = []
    for entry in entries:
        match = _LOG_FILE_RE.match(entry.name)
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


def _default_zip_path(app_id: str) -> Path:
    safe_id = _SAFE_NAME_RE.sub("_", str(app_id).strip()).strip("._-") or "app"
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return data_dir() / "diag" / f"{safe_id}-diag-{stamp}.zip"


def export_diagnostic_zip(
    output_path: str | Path | None = None,
    *,
    app_id: str,
    app_version: str,
    log_dir: str | Path | None = None,
    max_days: int = 7,
    max_bytes: int = 5 * 1024 * 1024,
    extra_info: dict[str, Any] | None = None,
    extra_secrets: Iterable[str] = (),
) -> DiagnosticResult:
    """生成脱敏诊断 zip 包，内含 ``summary.json`` 与脱敏后的 ``logs/<YYYY-MM-DD>.log``。

    - 若 ``log_dir`` 不存在或为空，仍正常生成含 ``summary.json`` 的诊断包；
    - 若日志总大小超出 ``max_bytes``，优先保留最新日志并在 ``summary.json`` 说明裁剪情况。
    """
    secrets_tuple = tuple(extra_secrets)
    target_path = Path(output_path) if output_path is not None else _default_zip_path(app_id)

    source_log_dir = Path(log_dir) if log_dir is not None else logs_dir()
    effective_max_days = max(0, int(max_days))
    effective_max_bytes = max(0, int(max_bytes))

    selected_logs = _select_recent_log_files(source_log_dir, effective_max_days)

    included_logs: list[tuple[str, bytes]] = []
    partially_truncated: list[str] = []
    omitted_files: list[str] = []
    read_errors: list[str] = []
    truncated = False
    remaining = effective_max_bytes
    remaining_read_bytes = effective_max_bytes

    for index, log_path in enumerate(selected_logs):
        arcname = f"logs/{log_path.name}"
        if remaining <= 0 or remaining_read_bytes <= 0:
            truncated = True
            omitted_files.extend(f"logs/{path.name}" for path in selected_logs[index:])
            break
        try:
            # 限制输入读取量；日志在读取期间增长也不会超本次预算。
            with log_path.open("rb") as stream:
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
        redacted_bytes = redact_text(raw_text, extra_secrets=secrets_tuple).encode("utf-8")
        if not source_truncated and len(redacted_bytes) <= remaining:
            included_logs.append((arcname, redacted_bytes))
            remaining -= len(redacted_bytes)
            continue

        truncated = True
        if remaining > len(_TRUNCATION_BANNER):
            tail = _valid_utf8_tail(redacted_bytes, remaining - len(_TRUNCATION_BANNER))
            payload = _TRUNCATION_BANNER + tail
        else:
            payload = _valid_utf8_tail(redacted_bytes, remaining)
        if payload:
            included_logs.append((arcname, payload))
            partially_truncated.append(arcname)
        else:
            omitted_files.append(arcname)
        remaining = 0

    # 选材时按新到旧优先，落盘进 zip 按日期正序排列便于维护者阅读。
    ordered_logs = sorted(included_logs, key=lambda item: item[0])
    log_names = [arcname for arcname, _ in ordered_logs]

    env_info = collect_env_info(
        app_id=app_id,
        app_version=app_version,
        extra=extra_info,
        extra_secrets=secrets_tuple,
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
        "partially_truncated_files": sorted(partially_truncated),
        "omitted_files": sorted(omitted_files),
        "read_errors": sorted(read_errors),
        "files": ["summary.json", *log_names],
    }
    summary_bytes = json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8")

    temporary_path: Path | None = None
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=target_path.parent, prefix=f".{target_path.name}.", suffix=".tmp", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
        with zipfile.ZipFile(temporary_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("summary.json", summary_bytes)
            for arcname, payload in ordered_logs:
                zf.writestr(arcname, payload)
        size_bytes = temporary_path.stat().st_size
        os.replace(temporary_path, target_path)
    except Exception as exc:
        raise OSError("诊断包导出失败，请检查目标目录权限和磁盘空间。") from exc
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

    return DiagnosticResult(
        zip_path=target_path,
        log_files=log_names,
        redacted=True,
        truncated=truncated,
        size_bytes=size_bytes,
    )
