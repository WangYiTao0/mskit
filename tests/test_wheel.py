"""真构建 wheel 测试：验证包内容完整、版本号对齐且运行时零第三方依赖。"""
from __future__ import annotations

import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _version_from_pyproject() -> str:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]["version"]


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tmp_path = tmp_path_factory.mktemp("wheel")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            str(tmp_path),
        ],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )

    version = _version_from_pyproject()
    wheels = list(tmp_path.glob("mskit-*.whl"))
    assert len(wheels) == 1, f"应恰好构建出一个 wheel，实际：{wheels}"

    whl = wheels[0]
    assert whl.name == f"mskit-{version}-py3-none-any.whl"
    return whl


def test_wheel_contains_mskit_and_has_zero_runtime_dependencies(wheel: Path):
    version = _version_from_pyproject()
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        expected_modules = {
            "mskit/__init__.py",
            "mskit/paths.py",
            "mskit/single_instance.py",
            "mskit/runlog.py",
            "mskit/actionlog.py",
            "mskit/diag.py",
            "mskit/crash.py",
            "mskit/files.py",
            "mskit/config.py",
            "mskit/preflight.py",
            "mskit/cancel.py",
        }
        assert expected_modules.issubset(names), f"wheel 缺少模块：{expected_modules - names}"

        metadata = zf.read(f"mskit-{version}.dist-info/METADATA").decode("utf-8")

    header_section = metadata.split("\n\n", 1)[0]
    requires = [
        line.split(":", 1)[1].strip()
        for line in header_section.splitlines()
        if line.startswith("Requires-Dist:")
    ]
    runtime_requires = [r for r in requires if "extra ==" not in r]
    assert runtime_requires == [], f"mskit 运行时必须零第三方依赖，实际：{runtime_requires}"
    assert "pywebview" not in header_section.lower()
    assert "msui" not in header_section.lower()


def test_wheel_has_no_user_paths(wheel: Path):
    # 与 Windows 发布扫描的 Select-String 默认忽略大小写口径一致。
    pattern = re.compile(rb"C:\\Users\\|/Users/", re.IGNORECASE)
    with zipfile.ZipFile(wheel) as zf:
        hits = [name for name in zf.namelist() if pattern.search(zf.read(name))]
    assert hits == [], f"wheel 文件含用户路径（含 METADATA）：{hits}"
