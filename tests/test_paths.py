"""mskit.paths 测试：MSLAUNCHPAD_DATA_DIR 优先级、空串处理、冻结态回退与 ensure 安全建目录。"""
from __future__ import annotations

import sys
from pathlib import Path

from mskit.paths import DATA_DIR_ENV, data_dir, desktop_dir, logs_dir


def test_data_dir_prefers_env_var_and_strips_whitespace(monkeypatch, tmp_path: Path):
    target = tmp_path / "env_data"
    monkeypatch.setenv(DATA_DIR_ENV, f"  {target}  ")

    assert data_dir(fallback=tmp_path / "fallback") == target
    assert logs_dir(base_dir=tmp_path / "fallback") == target / "logs"


def test_data_dir_treats_blank_or_empty_env_as_unset(monkeypatch, tmp_path: Path):
    fallback = tmp_path / "fb"
    monkeypatch.setenv(DATA_DIR_ENV, "   ")

    assert data_dir(fallback=fallback) == fallback

    monkeypatch.setenv(DATA_DIR_ENV, "")
    assert data_dir(fallback=fallback) == fallback


def test_data_dir_falls_back_to_cwd_in_source_mode(monkeypatch, tmp_path: Path):
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.chdir(tmp_path)

    assert data_dir().resolve() == tmp_path.resolve()
    assert logs_dir().resolve() == (tmp_path / "logs").resolve()


def test_data_dir_falls_back_to_executable_parent_when_frozen(monkeypatch, tmp_path: Path):
    fake_exe = tmp_path / "app" / "MyTool.exe"
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))

    assert data_dir() == fake_exe.parent
    assert logs_dir() == fake_exe.parent / "logs"


def test_data_dir_ignores_blank_string_fallback(monkeypatch, tmp_path: Path):
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.chdir(tmp_path)

    assert data_dir(fallback="   ").resolve() == tmp_path.resolve()


def test_ensure_creates_directories_and_never_raises_when_blocked(monkeypatch, tmp_path: Path):
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    fresh = tmp_path / "nested" / "data"
    assert not fresh.exists()

    got = data_dir(fallback=fresh, ensure=True)
    assert got == fresh
    assert fresh.is_dir()

    got_logs = logs_dir(base_dir=fresh, ensure=True)
    assert got_logs == fresh / "logs"
    assert got_logs.is_dir()

    # 路径被同名普通文件占住时，ensure=True 绝不抛异常，仍返回目标 Path。
    blocker = tmp_path / "blocker_file"
    blocker.write_text("occupied", encoding="utf-8")
    blocked_data = data_dir(fallback=blocker / "sub", ensure=True)
    assert blocked_data == blocker / "sub"
    blocked_logs = logs_dir(base_dir=blocker, ensure=True)
    assert blocked_logs == blocker / "logs"


def test_desktop_dir_posix_returns_existing_desktop_or_none(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(sys, "platform", "darwin")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # Desktop 目录不存在时返回 None
    assert desktop_dir() is None

    # 同名普通文件也不算有效桌面目录
    desktop_file = fake_home / "Desktop"
    desktop_file.write_text("not a dir", encoding="utf-8")
    assert desktop_dir() is None

    # 真实目录存在时返回该 Path
    desktop_file.unlink()
    desktop_file.mkdir()
    assert desktop_dir() == desktop_file


def test_desktop_dir_handles_home_exception(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    def _boom(cls):
        raise RuntimeError("no home")

    monkeypatch.setattr(Path, "home", classmethod(_boom))
    assert desktop_dir() is None


def test_desktop_dir_windows_prefers_known_folder_and_frees_memory(monkeypatch, tmp_path: Path):
    import ctypes
    from types import SimpleNamespace

    import mskit.paths as paths_mod

    onedrive_desktop = tmp_path / "OneDrive" / "Desktop"
    onedrive_desktop.mkdir(parents=True)
    freed: list[int] = []

    def fake_shgetknownfolderpath(rfid, flags, token, out_ptr):
        # 写入一个非零哨兵指针值
        ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_void_p)).contents.value = 0x123456
        return 0

    def fake_cotaskmemfree(ptr):
        freed.append(ptr.value)

    fake_windll = SimpleNamespace(
        shell32=SimpleNamespace(SHGetKnownFolderPath=fake_shgetknownfolderpath),
        ole32=SimpleNamespace(CoTaskMemFree=fake_cotaskmemfree),
    )

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    monkeypatch.setattr(ctypes, "wstring_at", lambda addr: str(onedrive_desktop))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "other_home"))

    assert paths_mod.desktop_dir() == onedrive_desktop
    assert freed == [0x123456]
    assert len(fake_shgetknownfolderpath.argtypes) == 4
    assert fake_shgetknownfolderpath.restype is ctypes.c_int32
    assert fake_cotaskmemfree.argtypes == [ctypes.c_void_p]
    assert fake_cotaskmemfree.restype is None


def test_desktop_dir_windows_falls_back_to_home_desktop_on_api_failure(monkeypatch, tmp_path: Path):
    import ctypes
    from types import SimpleNamespace

    fake_home = tmp_path / "win_home"
    fallback_desktop = fake_home / "Desktop"
    fallback_desktop.mkdir(parents=True)

    def fail_shgetknownfolderpath(*args):
        return -1

    fake_windll = SimpleNamespace(
        shell32=SimpleNamespace(SHGetKnownFolderPath=fail_shgetknownfolderpath),
        ole32=SimpleNamespace(CoTaskMemFree=lambda ptr: None),
    )

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    assert desktop_dir() == fallback_desktop


def test_desktop_dir_windows_falls_back_when_dll_load_or_symbol_fails(monkeypatch, tmp_path: Path):
    import ctypes
    from types import SimpleNamespace

    class _Shell32Error:
        def __init__(self, exc_type: type[Exception]):
            self._exc_type = exc_type

        @property
        def shell32(self):
            raise self._exc_type("shell32.dll load failed")

        ole32 = SimpleNamespace(CoTaskMemFree=lambda ptr: None)

    class _Ole32Error:
        def __init__(self, exc_type: type[Exception]):
            self._exc_type = exc_type

        shell32 = SimpleNamespace(SHGetKnownFolderPath=lambda *args: -1)

        @property
        def ole32(self):
            raise self._exc_type("ole32.dll load failed")

    broken_windlls = [
        _Shell32Error(OSError),
        _Shell32Error(AttributeError),
        _Ole32Error(OSError),
        _Ole32Error(AttributeError),
        SimpleNamespace(shell32=SimpleNamespace(), ole32=SimpleNamespace(CoTaskMemFree=lambda ptr: None)),
        SimpleNamespace(shell32=SimpleNamespace(SHGetKnownFolderPath=lambda *args: -1), ole32=SimpleNamespace()),
    ]

    monkeypatch.setattr(sys, "platform", "win32")

    # 存在 ~/Desktop 时安全降级返回 ~/Desktop
    home_with_desktop = tmp_path / "home_with_desktop"
    fallback_desktop = home_with_desktop / "Desktop"
    fallback_desktop.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home_with_desktop))
    for fake_windll in broken_windlls:
        monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
        assert desktop_dir() == fallback_desktop

    # 不存在 ~/Desktop 时安全降级返回 None
    home_without_desktop = tmp_path / "home_without_desktop"
    home_without_desktop.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home_without_desktop))
    for fake_windll in broken_windlls:
        monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
        assert desktop_dir() is None
