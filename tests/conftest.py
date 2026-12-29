from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "demo"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    shutil.copytree(DEMO_FIXTURES, tmp_path / "fixtures")
    return tmp_path


@pytest.fixture
def run_cli(workspace: Path):
    def _run(*args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            str(REPO_ROOT) if not existing else f"{REPO_ROOT}{os.pathsep}{existing}"
        )
        return subprocess.run(
            [sys.executable, "-m", "steakscout", *args],
            cwd=workspace,
            env=env,
            text=True,
            capture_output=True,
        )

    return _run
