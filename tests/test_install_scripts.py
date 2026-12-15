"""安装脚本必须按当前提交重装本地包。"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.mark.parametrize("args,extra", [([], []), (["--dev"], ["--extra", "dev"])])
def test_install_forces_uv_to_rebuild_the_local_package(tmp_path, args, extra):
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy(ROOT / "install.sh", repo / "install.sh")
    (repo / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "postinstall_check.py", repo / "scripts" / "postinstall_check.py")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv_log = tmp_path / "uv.log"
    _executable(bin_dir / "uv", '#!/usr/bin/env bash\nprintf "%s\\n" "$*" > "$UV_LOG"\n')

    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "activate").write_text(
        f'export PATH="{venv_bin}:$PATH"\n', encoding="utf-8"
    )
    _executable(venv_bin / "python", '#!/usr/bin/env bash\nexit 2\n')

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["UV_LOG"] = str(uv_log)
    proc = subprocess.run(
        ["bash", str(repo / "install.sh"), *args],
        cwd=repo, env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    called = uv_log.read_text(encoding="utf-8").strip()
    assert called.startswith("sync "), called
    assert "--no-editable" in called
    assert "--reinstall-package cn-stock-mcp" in called
    for item in extra:
        assert item in called
