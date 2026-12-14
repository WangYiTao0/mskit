"""通用 JSON 配置存储：缺键自动补默认、坏文件自动备份、原子写盘与一键重置。

面向小程序持久化用户偏好与参数：
- 默认落盘在 ``data_dir(fallback=app_fallback_dir, ensure=True) / filename``；
- ``load()`` 自动将已有配置与 ``defaults`` 递归深合并，版本升级新增配置项不会丢；
- 配置文件损坏或顶层非 JSON 对象时，自动备份为 ``<stem>.corrupt-<时间戳><suffix>``
  并回退到默认值，绝不因配置文件损坏把业务程序挡死；
- 所有写入均经由 :func:`mskit.files.atomic_write_json` 原子落盘。
"""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import json
import os
import shutil
import threading
from pathlib import Path
from typing import Any

from mskit.files import atomic_write_json
from mskit.paths import data_dir

__all__ = ["ConfigStore"]


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归深合并两个字典：缺键补 ``base``，嵌套字典逐层合并，其余以 ``override`` 为准。"""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _unique_corrupt_backup_path(target: Path, *, now: dt.datetime | None = None) -> Path:
    moment = now if now is not None else dt.datetime.now()
    stamp = moment.strftime("%Y%m%d-%H%M%S")
    stem = target.stem
    suffix = target.suffix
    candidate = target.with_name(f"{stem}.corrupt-{stamp}{suffix}")
    if not candidate.exists():
        return candidate
    idx = 2
    while True:
        candidate = target.with_name(f"{stem}.corrupt-{stamp}-{idx}{suffix}")
        if not candidate.exists():
            return candidate
        idx += 1


def _backup_corrupt_file(target: Path) -> Path | None:
    """将损坏的配置文件备份到同目录，失败时静默返回 ``None``。"""
    try:
        backup = _unique_corrupt_backup_path(target)
        try:
            os.replace(target, backup)
        except OSError:
            shutil.copy2(target, backup)
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)
        return backup
    except OSError:
        return None


class ConfigStore:
    """带默认值深合并、损坏自动备份与原子写入的 JSON 配置存储。"""

    def __init__(
        self,
        defaults: dict[str, Any],
        *,
        path: str | Path | None = None,
        filename: str = "config.json",
        app_fallback_dir: str | Path | None = None,
    ) -> None:
        if not isinstance(defaults, dict):
            raise TypeError("defaults 必须是 dict 类型。")
        self._lock = threading.RLock()
        self._defaults: dict[str, Any] = copy.deepcopy(defaults)
        if path is not None:
            self.path = Path(path)
        else:
            self.path = data_dir(fallback=app_fallback_dir, ensure=True) / filename

    @property
    def defaults(self) -> dict[str, Any]:
        """返回默认配置的深拷贝，避免外部修改污染内部模板。"""
        return copy.deepcopy(self._defaults)

    def load(self) -> dict[str, Any]:
        """加载配置并与默认值递归深合并；文件不存在或损坏时安全回退到默认值。"""
        with self._lock:
            if not self.path.exists():
                return copy.deepcopy(self._defaults)

            try:
                raw = self.path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                _backup_corrupt_file(self.path)
                return copy.deepcopy(self._defaults)
            except OSError:
                return copy.deepcopy(self._defaults)

            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                _backup_corrupt_file(self.path)
                return copy.deepcopy(self._defaults)

            if not isinstance(parsed, dict):
                _backup_corrupt_file(self.path)
                return copy.deepcopy(self._defaults)

            return _deep_merge(self._defaults, parsed)

    def save(self, data: dict[str, Any]) -> Path:
        """将配置字典原子写盘，返回配置文件路径。"""
        if not isinstance(data, dict):
            raise TypeError("配置数据必须是 dict 类型。")
        with self._lock:
            return atomic_write_json(self.path, data)

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        """加载现有配置、深合并 ``patch`` 并原子写盘，返回最新完整配置。"""
        if not isinstance(patch, dict):
            raise TypeError("patch 必须是 dict 类型。")
        with self._lock:
            current = self.load()
            merged = _deep_merge(current, patch)
            self.save(merged)
            return merged

    def reset(self) -> dict[str, Any]:
        """一键恢复默认配置并原子写盘，返回默认配置深拷贝。"""
        with self._lock:
            fresh = copy.deepcopy(self._defaults)
            self.save(fresh)
            return fresh
