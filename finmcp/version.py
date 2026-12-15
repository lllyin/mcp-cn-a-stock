"""Application version derived from the source tree's commit.

The base semantic version is kept here; the installed package metadata and the
runtime ``__version__`` add the current Git commit as a PEP 440 local version.
That makes every commit a distinct installation, so a package manager cannot
mistake a previously installed commit for the current checkout.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

BASE_VERSION = "2.2.0"


def resolve_version(root: str | Path | None = None) -> str:
    """Return the version for the Git checkout containing ``root``.

    A clean checkout gets ``<base>+g<short-sha>``. Local tracked edits add
    ``.dirty``; untracked files are ignored. Outside Git the base version
    is returned.
    """
    repo = Path(root).resolve() if root is not None else Path(__file__).resolve().parents[1]
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not head:
            return BASE_VERSION
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return BASE_VERSION
    dirty = ".dirty" if status else ""
    return f"{BASE_VERSION}+g{head}{dirty}"


__version__ = resolve_version()
