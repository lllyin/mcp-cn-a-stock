"""Application version tests."""

import importlib
import importlib.util
import logging
import subprocess
import tomllib
from pathlib import Path

import pytest

from finmcp import __version__
from finmcp.version import BASE_VERSION, resolve_version

ROOT = Path(__file__).resolve().parents[1]


def _git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(root, name, content):
    (root / name).write_text(content, encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-q", "-m", name)
    return _git(root, "rev-parse", "--short=7", "HEAD")


@pytest.fixture
def git_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "test")
    return root


def test_runtime_version_matches_project_metadata():
    pyproject_path = ROOT / "pyproject.toml"
    with pyproject_path.open("rb") as pyproject_file:
        project = tomllib.load(pyproject_file)

    assert "version" in project["project"].get("dynamic", [])
    assert "version" not in project["project"]
    assert __version__ == resolve_version(ROOT)
    assert __version__.split("+", 1)[0] == BASE_VERSION


def test_version_includes_the_commit_and_changes_with_it(git_repo):
    first = _commit(git_repo, "first.txt", "one\n")
    assert resolve_version(git_repo) == f"{BASE_VERSION}+g{first}"

    second = _commit(git_repo, "second.txt", "two\n")
    assert second != first
    assert resolve_version(git_repo) == f"{BASE_VERSION}+g{second}"


def test_version_marks_a_dirty_worktree(git_repo):
    sha = _commit(git_repo, "tracked.txt", "one\n")
    (git_repo / "tracked.txt").write_text("changed\n", encoding="utf-8")

    assert resolve_version(git_repo) == f"{BASE_VERSION}+g{sha}.dirty"


def test_untracked_files_do_not_mark_the_version_dirty(git_repo):
    sha = _commit(git_repo, "tracked.txt", "one\n")
    (git_repo / "scratch.txt").write_text("untracked\n", encoding="utf-8")

    assert resolve_version(git_repo) == f"{BASE_VERSION}+g{sha}"


def test_version_falls_back_when_git_is_unavailable(tmp_path):
    independent = tmp_path / "not-a-repo"
    independent.mkdir()

    assert resolve_version(independent) == BASE_VERSION


def test_mcp_handshake_reports_the_service_version():
    """握手回给客户端的 serverInfo.version 是本服务的版本，不是 mcp SDK 的。

    FastMCP 不往底层 Server 传 version，底层就报 SDK 包自己的版本号；靠的是
    QtfMCP 构造时补上的那一行，SDK 改了内部结构时这里会先红。
    """
    from finmcp import mcp_app

    options = mcp_app._mcp_server.create_initialization_options()

    assert options.server_version == __version__


def test_application_version_is_logged(caplog):
    app_main = importlib.import_module("main")
    caplog.set_level(logging.INFO, logger="finmcp")

    app_main.log_application_version()

    assert f"cn-stock-mcp version={__version__}" in caplog.text


def test_http_channel_is_logged_at_startup(caplog):
    app_main = importlib.import_module("main")
    caplog.set_level(logging.INFO, logger="finmcp")

    app_main.log_http_channel()

    assert "HTTP channel mode=" in caplog.text
    assert "reason=" in caplog.text


def test_postinstall_rejects_an_installed_package_from_another_commit():
    path = ROOT / "scripts" / "postinstall_check.py"
    spec = importlib.util.spec_from_file_location("postinstall_check_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.version_mismatch("2.2.0+g77ad556", "2.2.0+g73eaf67")
    assert module.version_mismatch("2.2.0", "2.2.0+g73eaf67")
    assert module.version_mismatch("2.2.0+g73eaf67", "2.2.0+g73eaf67") is None
