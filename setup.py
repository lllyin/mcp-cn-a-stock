"""Setuptools build hook that stamps the installed package with its commit."""

from __future__ import annotations

import runpy
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

ROOT = Path(__file__).resolve().parent
_version = runpy.run_path(str(ROOT / "finmcp" / "version.py"))
VERSION = _version["resolve_version"](ROOT)
BASE_VERSION = _version["BASE_VERSION"]

# Keep this template in sync with finmcp/version.py's generated form. The
# source checkout keeps its own file so `git diff` stays clean; only the file
# copied into build_lib (and thus the installed wheel) receives the commit.
_GENERATED_VERSION = '''"""Application version stamped at package build time."""

BASE_VERSION = %r
__version__ = %r
'''


class BuildPy(build_py):
    def run(self):
        super().run()
        target = Path(self.build_lib) / "finmcp" / "version.py"
        target.write_text(
            _GENERATED_VERSION % (BASE_VERSION, VERSION), encoding="utf-8"
        )


setup(version=VERSION, cmdclass={"build_py": BuildPy})
