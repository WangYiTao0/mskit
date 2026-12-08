"""发布闸门 scripts/check_tag_version.py：tag 与 pyproject.toml 版本必须一致。"""
from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE = REPO_ROOT / "scripts" / "check_tag_version.py"


def _run_gate(tag: str, pyproject: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GATE), tag, str(pyproject)],
        capture_output=True,
        text=True,
        check=False,
    )


def _write_pyproject(tmp_path: Path, version: str) -> Path:
    p = tmp_path / "pyproject.toml"
    p.write_text(f'[project]\nname = "mskit"\nversion = "{version}"\n', encoding="utf-8")
    return p


def test_gate_passes_when_tag_matches(tmp_path: Path):
    result = _run_gate("v0.1.0", _write_pyproject(tmp_path, "0.1.0"))
    assert result.returncode == 0, result.stderr


def test_gate_fails_when_tag_mismatches(tmp_path: Path):
    result = _run_gate("v0.1.0", _write_pyproject(tmp_path, "0.2.0"))
    assert result.returncode != 0
    assert "0.1.0" in result.stderr and "0.2.0" in result.stderr


def test_gate_fails_when_tag_has_no_v_prefix(tmp_path: Path):
    result = _run_gate("0.1.0", _write_pyproject(tmp_path, "0.1.0"))
    assert result.returncode != 0


def test_gate_passes_real_repo_pyproject():
    version = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    result = _run_gate(f"v{version}", REPO_ROOT / "pyproject.toml")
    assert result.returncode == 0, result.stderr
