"""Unit tests for esphome.components.zephyr.framework."""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import subprocess
import time
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock, patch

import platformdirs
import pytest

from esphome.components.zephyr import framework, sdk_install
from esphome.components.zephyr.const import KEY_SDK_SOURCE_RESOLVED_REF, KEY_ZEPHYR
from esphome.components.zephyr.framework import (
    _git_output,
    _remote_commit,
    _source_cache_key,
    check_and_install,
    get_zephyr_tools_path,
    install_git_modules,
)
from esphome.components.zephyr.framework_helpers import FrameworkSource
from esphome.components.zephyr.variants import (
    NCS,
    ZEPHYR_MAINLINE,
    ZephyrManifest,
    ZephyrModule,
    ZephyrVariant,
    ZephyrVariantResolved,
    set_variant_core_data,
)
import esphome.config_validation as cv
from esphome.const import (
    CONF_BOARD,
    CONF_ENVIRONMENT_VARIABLES,
    CONF_ESPHOME,
    CONF_PATH,
    CONF_TYPE,
    KEY_CORE,
    KEY_FRAMEWORK_VERSION,
    TYPE_LOCAL,
)
from esphome.core import CORE, EsphomeError
import esphome.final_validate as fv
from esphome.framework_helpers import get_python_env_executable_path
from tests.unit_tests.components.zephyr.zephyr_state import empty_zephyr_data

TOOLCHAIN: str = "riscv64-zephyr-elf"
_SHA: str = "a" * 40
_SOURCE: FrameworkSource = FrameworkSource(
    name="Zephyr",
    url="https://example.invalid/zephyr",
    optional=("hal_.*",),
    required=frozenset({"hal_common"}),
)
_MANIFEST: ZephyrManifest = ZephyrManifest(
    framework_type="zephyr",
    source=_SOURCE,
    workspace_prefix="zephyr",
    default_version="4.5.0",
    min_version=cv.Version(4, 5, 0),
)


class _Calls(list):
    """run_command_ok() commands; cwds[i] is the cwd= that call i was given."""

    def __init__(self) -> None:
        super().__init__()
        self.cwds: list[str | None] = []


def _fake_create_venv(root: Path, msg: str | None = None) -> None:
    # Must match get_python_env_executable_path()'s real path (bin/python vs.
    # Scripts/python.exe), or the venv looks missing forever on Windows.
    python = get_python_env_executable_path(root, "python")
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()


def _git_source(sha: str | None = _SHA) -> dict[str, Any]:
    source: dict[str, Any] = {
        "type": "git",
        "url": "https://example.invalid/fork.git",
        "ref": "my-branch",
    }
    if sha is not None:
        source[KEY_SDK_SOURCE_RESOLVED_REF] = sha
    return source


def _venv(tmp_path: Path) -> Path:
    """The official workspace's own venv, named after the workspace folder."""
    return tmp_path / "zephyr" / "penvs" / _workspace(tmp_path).name


def _workspace(tmp_path: Path, source: dict[str, Any] | None = None) -> Path:
    return (
        tmp_path
        / "zephyr"
        / "frameworks"
        / _source_cache_key(_MANIFEST, "v4.4.1", source)
    )


def _set_source(source: dict[str, Any] | None) -> None:
    """A v4.4.1 build with this framework: source:."""
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data("STM32C5", sdk_source=source)
    CORE.data[KEY_CORE] = {KEY_FRAMEWORK_VERSION: cv.Version(4, 4, 1)}
    CORE.config = {CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: {}}}


def _install(
    tmp_path: Path,
    source: dict[str, Any] | None = None,
    projects: frozenset[str] = frozenset({"hal_stm32"}),
    manifest_path: str = "zephyr",
    manifest: ZephyrManifest = _MANIFEST,
) -> tuple[_Calls, tuple[Path, Path, dict[str, str]]]:
    """Run check_and_install() against a fake west; return its commands and the
    build's python, workspace and environment.

    A ``west init`` leaves .west/config (manifest.path is where west put the manifest
    repository) and Zephyr's requirements; ``west init -l`` leaves .west/.
    """
    _set_source(source)
    calls = _Calls()

    def fake_run_command_ok(cmd: list[str], **kwargs: Any) -> bool:
        calls.append(cmd)
        calls.cwds.append(kwargs.get("cwd"))
        if cmd[2:4] == ["west", "init"]:
            if "-l" in cmd:
                (Path(kwargs["cwd"]) / ".west").mkdir()
            else:
                workspace = Path(cmd[-1])
                (workspace / ".west").mkdir(parents=True, exist_ok=True)
                (workspace / ".west" / "config").write_text(
                    f"[manifest]\npath = {manifest_path}\n"
                )
                reqs = workspace / "zephyr" / "scripts" / "requirements.txt"
                reqs.parent.mkdir(parents=True, exist_ok=True)
                reqs.write_text("pyelftools\n")
        return True

    with (
        patch.object(
            framework, "get_zephyr_tools_path", return_value=tmp_path / "zephyr"
        ),
        patch(
            "esphome.components.zephyr.framework_helpers.run_command_ok",
            side_effect=fake_run_command_ok,
        ),
        patch(
            "esphome.components.zephyr.framework_helpers.create_venv",
            side_effect=_fake_create_venv,
        ),
        patch("esphome.components.zephyr.framework_helpers.rmdir"),
    ):
        check_and_install(manifest, "4.4.1", projects)
        python, framework_path = framework.get_build_paths(manifest, "v4.4.1")
        env = framework.get_build_env(python, framework_path, Path("/sdk"), None)
    return calls, (python, framework_path, env)


def _west(calls: _Calls, subcommand: str) -> list[list[str]]:
    return [c for c in calls if c[2:4] == ["west", subcommand]]


def _git(calls: _Calls) -> list[list[str]]:
    return [c for c in calls if c[0] == "git"]


def test_install_locks_are_per_workspace(tmp_path: Path) -> None:
    """Workspaces of one version install apart; each has its own venv, so the
    workspace's lock covers it too."""
    with patch("filelock.FileLock") as file_lock:
        _install(tmp_path)

    lock_files = [Path(c.args[0]).name for c in file_lock.call_args_list]
    workspace = _workspace(tmp_path).name
    assert lock_files == [f"{workspace}.lock"]


def test_official_source_fetches_the_build_projects(tmp_path: Path) -> None:
    calls, (python_bin, framework_path, west_env) = _install(tmp_path)

    workspace = _workspace(tmp_path)
    (init,) = _west(calls, "init")
    assert init[init.index("init") :] == [
        "init",
        "-m",
        _SOURCE.url,
        "-o=--depth=1",
        "--mr",
        "v4.4.1",
        str(workspace),
    ]
    assert _west(calls, "config")[0][-1] == "-hal_.*,+hal_common,+hal_stm32"
    assert (workspace / ".ready").exists()
    assert (workspace / ".west_projects").read_text().split() == [
        "hal_common",
        "hal_stm32",
    ]
    assert framework_path == workspace
    assert west_env["ZEPHYR_BASE"] == str(workspace / "zephyr")
    assert west_env["PATH"].startswith(str(python_bin.parent))


def test_finished_workspace_only_checks_the_names(tmp_path: Path) -> None:
    """Every build checks the names, so an unknown project fails on any workspace."""
    _install(tmp_path)
    calls, _ = _install(tmp_path)

    assert [c[2:4] for c in calls] == [["west", "list"]]
    assert "hal_stm32" in calls[0]


def test_unknown_project_fails_before_any_fetch(tmp_path: Path) -> None:
    """The failed name check leaves the workspace's filter and record alone."""
    _install(tmp_path)
    record = (_workspace(tmp_path) / ".west_projects").read_text()
    calls = _Calls()

    def fake_run_command_ok(cmd: list[str], **kwargs: Any) -> bool:
        calls.append(cmd)
        return cmd[2:4] != ["west", "list"]

    with (
        patch.object(
            framework, "get_zephyr_tools_path", return_value=tmp_path / "zephyr"
        ),
        patch(
            "esphome.components.zephyr.framework_helpers.run_command_ok",
            side_effect=fake_run_command_ok,
        ),
        pytest.raises(EsphomeError, match="west list failed .* Zephyr v4.4.1"),
    ):
        check_and_install(_MANIFEST, "4.4.1", frozenset({"hal_unknown"}))

    assert [c[2:4] for c in calls] == [["west", "list"]]
    assert (_workspace(tmp_path) / ".west_projects").read_text() == record


def test_new_project_is_added_to_the_filter(tmp_path: Path) -> None:
    """A workspace only gains projects; the ones already there stay in the filter,
    and west update names none (it refuses a project from a manifest import)."""
    _install(tmp_path, projects=frozenset({"hal_nordic"}))

    calls, _ = _install(tmp_path)

    assert [c[3] for c in calls] == ["list", "config", "update"]
    (update,) = _west(calls, "update")
    assert update[update.index("update") :] == [
        "update",
        "--narrow",
        "--fetch-opt=--depth=1",
    ]
    assert _west(calls, "config")[0][-1] == "-hal_.*,+hal_common,+hal_nordic,+hal_stm32"
    assert (_workspace(tmp_path) / ".west_projects").read_text().split() == [
        "hal_common",
        "hal_nordic",
        "hal_stm32",
    ]


def test_installed_workspace_gets_the_patches(tmp_path: Path) -> None:
    """Every run patches the workspace, which an existing install needs too."""
    _install(tmp_path)

    with (
        patch.object(framework, "patch_gen_defines_dts_path") as gen_defines,
        patch.object(framework, "patch_west_build_source_dir_relpath") as west_build,
    ):
        _install(tmp_path)

    gen_defines.assert_called_once_with(_workspace(tmp_path))
    west_build.assert_called_once_with(_workspace(tmp_path))


@pytest.mark.parametrize(
    ("project", "installs"), [("hal_espressif", True), ("hal_stm32", False)]
)
def test_espressif_requirements_only_for_espressif(
    tmp_path: Path, project: str, installs: bool
) -> None:
    with patch.object(framework, "ensure_espressif_requirements") as ensure:
        _install(tmp_path, projects=frozenset({project}))

    assert ensure.called is installs


def test_rebuilt_venv_keeps_the_workspace(tmp_path: Path) -> None:
    """A rebuilt venv (its interpreter was removed) only gets Zephyr's requirements."""
    _install(tmp_path)
    get_python_env_executable_path(_venv(tmp_path), "python").unlink()

    calls, _ = _install(tmp_path)

    assert not _west(calls, "init")
    assert not _west(calls, "update")
    assert calls[-1][-2:] == [
        "-r",
        str(_workspace(tmp_path) / "zephyr" / "scripts" / "requirements.txt"),
    ]
    assert (_venv(tmp_path) / ".zephyr_reqs_ready").exists()


def test_each_workspace_has_its_own_venv(tmp_path: Path) -> None:
    """A fork of the same version installs into a venv of its own, so its Zephyr
    requirements can't change the official workspace's packages."""
    _, (official_python, _, _) = _install(tmp_path)
    _, (fork_python, fork_path, _) = _install(tmp_path, source=_git_source())

    assert official_python == get_python_env_executable_path(_venv(tmp_path), "python")
    assert fork_python == get_python_env_executable_path(
        tmp_path / "zephyr" / "penvs" / fork_path.name, "python"
    )


def test_git_source_clones_the_fork_and_pins_its_commit(tmp_path: Path) -> None:
    """`west init --mr` can't take a commit: the default branch is cloned, then the
    manifest repository is moved to the commit resolve_sdk_source_version() chose."""
    calls, _ = _install(tmp_path, _git_source())

    workspace = _workspace(tmp_path, _git_source())
    (init,) = _west(calls, "init")
    assert "https://example.invalid/fork.git" in init
    assert "--mr" not in init
    assert _git(calls) == [
        ["git", "fetch", "--depth=1", "--", "origin", _SHA],
        ["git", "reset", "--hard", "FETCH_HEAD"],
    ]
    assert (workspace / ".resolved_ref").read_text() == _SHA
    assert (workspace / ".ready").exists()


def test_git_source_pins_where_west_put_the_manifest(tmp_path: Path) -> None:
    """The manifest repository isn't always zephyr/: NCS's declares `self: path: nrf`."""
    calls, _ = _install(tmp_path, _git_source(), manifest_path="nrf")

    nrf = _workspace(tmp_path, _git_source()) / "nrf"
    assert calls.cwds[calls.index(_git(calls)[0])] == nrf


def test_git_source_moved_branch_is_updated_in_place(tmp_path: Path) -> None:
    _install(tmp_path, _git_source())
    new_sha = "b" * 40

    calls, _ = _install(tmp_path, _git_source(new_sha))

    workspace = _workspace(tmp_path, _git_source())
    assert not _west(calls, "init")
    assert _git(calls)[0] == ["git", "fetch", "--depth=1", "--", "origin", new_sha]
    assert _west(calls, "update")
    assert (workspace / ".resolved_ref").read_text() == new_sha
    assert (workspace / ".ready").exists()


def test_git_source_unchanged_branch_only_checks_the_names(tmp_path: Path) -> None:
    _install(tmp_path, _git_source())
    calls, _ = _install(tmp_path, _git_source())

    assert [c[2:4] for c in calls] == [["west", "list"]]


def test_git_source_without_a_resolved_commit_inits_at_the_ref(
    tmp_path: Path,
) -> None:
    """Defensive: a source dict that bypassed resolve_sdk_source_version()."""
    calls, _ = _install(tmp_path, _git_source(sha=None))

    (init,) = _west(calls, "init")
    assert init[init.index("--mr") + 1] == "my-branch"
    assert not _git(calls)


def test_local_source_uses_the_checkout_where_it_is(tmp_path: Path) -> None:
    """The checkout's parent is the workspace; nothing is filtered or patched there."""
    checkout = tmp_path / "ws" / "my-zephyr"
    (checkout / "scripts").mkdir(parents=True)
    (checkout / "west.yml").touch()
    (checkout / "scripts" / "requirements.txt").write_text("pyelftools\n")
    source = {"type": "local", "path": checkout}

    calls, (_, framework_path, west_env) = _install(tmp_path, source)

    assert framework_path == checkout.parent
    assert west_env["ZEPHYR_BASE"] == str(checkout)
    assert [c[2:4] for c in calls if "west" in c] == [
        ["west", "init"],
        ["west", "update"],
    ]
    assert calls[-1][-1] == str(checkout / "scripts" / "requirements.txt")
    assert not (checkout.parent / ".ready").exists()


def test_local_source_without_a_manifest_raises(tmp_path: Path) -> None:
    checkout = tmp_path / "ws" / "my-zephyr"
    checkout.mkdir(parents=True)

    with pytest.raises(EsphomeError, match="does not look like a Zephyr manifest"):
        _install(tmp_path, {"type": "local", "path": checkout})


def test_manifest_without_optional_projects_filters_nothing(tmp_path: Path) -> None:
    """Silicon Labs' manifest already limits its projects itself."""
    manifest = ZephyrManifest(
        framework_type="silabs",
        source=FrameworkSource(
            name="Silicon Labs SDK",
            url="https://example.invalid/zephyr-silabs",
            optional=(),
            required=frozenset(),
        ),
        workspace_prefix="zephyr-silabs",
        default_version="4.5.0",
        min_version=cv.Version(4, 5, 0),
    )

    calls, _ = _install(tmp_path, projects=frozenset(), manifest=manifest)

    assert _west(calls, "config")[0][-1] == ""


# ---------------------------------------------------------------------------
# _source_cache_key
# ---------------------------------------------------------------------------


def test_source_cache_key_differs_across_manifests() -> None:
    # ZEPHYR_MAINLINE/NCS/SILABS share one machine-global cache root; a matching version:
    # string must not resolve to the same directory for different manifests.
    mainline = ZephyrManifest(
        framework_type="zephyr",
        source=FrameworkSource(
            name="Test",
            url="https://example.invalid/zephyr",
            optional=(),
            required=frozenset(),
        ),
        workspace_prefix="a",
        default_version="4.5.0",
        min_version=cv.Version(4, 5, 0),
    )
    ncs = ZephyrManifest(
        framework_type="ncs",
        source=FrameworkSource(
            name="Test",
            url="https://example.invalid/nrf",
            optional=(),
            required=frozenset(),
        ),
        workspace_prefix="b",
        default_version="4.5.0",
        min_version=cv.Version(4, 5, 0),
    )

    assert _source_cache_key(mainline, "v1.0.0", None) != _source_cache_key(
        ncs, "v1.0.0", None
    )


# ---------------------------------------------------------------------------
# install_git_modules
# ---------------------------------------------------------------------------

_NCS_URL = "https://github.com/nrfconnect/sdk-nrf"
_MODULE = ZephyrModule(
    name="mod", manifest_url="https://example.invalid/mod.git", revision="v1.4.0"
)


def _run_install_git_modules(
    tmp_path: Path,
    modules: list[ZephyrModule],
    fail_fetch: bool = False,
    module_yml: str | None = None,
    west_yml: str | None = None,
) -> tuple[_Calls, list[Path]]:
    """Return the run_command_ok() calls and the module folders; module_yml and
    west_yml are the zephyr/module.yml and west.yml the checkout leaves."""
    calls = _Calls()

    def fake_run_command_ok(cmd: list[str], **kwargs: Any) -> bool:
        calls.append(cmd)
        calls.cwds.append(kwargs.get("cwd"))
        if cmd[:2] == ["git", "init"]:
            (Path(kwargs["cwd"]) / ".git").mkdir()
        if cmd[:2] == ["git", "checkout"] and module_yml is not None:
            (Path(kwargs["cwd"]) / "zephyr").mkdir()
            (Path(kwargs["cwd"]) / "zephyr" / "module.yml").write_text(module_yml)
        if cmd[:2] == ["git", "checkout"] and west_yml is not None:
            (Path(kwargs["cwd"]) / "west.yml").write_text(west_yml)
        return not (fail_fetch and cmd[:2] == ["git", "fetch"])

    with (
        patch(
            "esphome.components.zephyr.framework.get_zephyr_tools_path",
            return_value=tmp_path,
        ),
        patch(
            "esphome.components.zephyr.framework.run_command_ok",
            side_effect=fake_run_command_ok,
        ),
    ):
        return calls, install_git_modules(modules, _NCS_URL)


def test_install_git_modules_fetches_each_module_once(tmp_path: Path) -> None:
    local = ZephyrModule(name="local", local_path=tmp_path / "mine")

    calls, paths = _run_install_git_modules(tmp_path, [_MODULE, local])

    assert len(paths) == 1
    assert paths[0].parent == tmp_path / "modules"
    assert paths[0].name.startswith("mod-v1.4.0-")
    assert calls == [
        ["git", "init", "-q"],
        [
            "git",
            "fetch",
            "--depth=1",
            "--",
            "https://example.invalid/mod.git",
            "v1.4.0",
        ],
        ["git", "checkout", "-q", "FETCH_HEAD"],
    ]
    assert set(calls.cwds) == {str(paths[0])}

    with patch("filelock.FileLock") as file_lock:
        calls, again = _run_install_git_modules(tmp_path, [_MODULE])
    assert again == paths
    assert not calls
    file_lock.assert_not_called()


def test_install_git_modules_skips_a_fetch_finished_while_waiting(
    tmp_path: Path,
) -> None:
    def _other_build_fetches(lock_file: str, **kwargs: Any) -> MagicMock:
        sentinel = (
            tmp_path / "modules" / Path(lock_file).stem / ".git" / "esphome-ready"
        )
        sentinel.parent.mkdir(parents=True)
        sentinel.touch()
        return MagicMock()

    with patch("filelock.FileLock", side_effect=_other_build_fetches):
        calls, paths = _run_install_git_modules(tmp_path, [_MODULE])

    assert not calls
    assert len(paths) == 1


_BRANCH_MODULE = ZephyrModule(
    name="mod",
    manifest_url="https://example.invalid/mod.git",
    revision="main",
    refresh=3600,
)
_HEAD = "a" * 40


def _fetched_hour_ago(tmp_path: Path) -> Path:
    """Fetch _BRANCH_MODULE and make its last check two hours old."""
    _, paths = _run_install_git_modules(tmp_path, [_BRANCH_MODULE])
    sentinel = paths[0] / ".git" / "esphome-ready"
    old = time.time() - 7200
    os.utime(sentinel, (old, old))
    return sentinel


def _refresh(
    tmp_path: Path, remote: str | None, fail_fetch: bool = False
) -> list[list[str]]:
    """Run a due refresh with the remote branch at `remote` (None = offline)."""

    def fake_git_output(cmd: list[str], cwd: Path | None = None) -> str | None:
        if cmd[1] == "ls-remote":
            return None if remote is None else f"{remote}\trefs/heads/main\n"
        return f"{_HEAD}\n"

    with patch(
        "esphome.components.zephyr.framework._git_output",
        side_effect=fake_git_output,
    ):
        calls, _ = _run_install_git_modules(
            tmp_path, [_BRANCH_MODULE], fail_fetch=fail_fetch
        )
    return calls


def test_install_git_modules_skips_the_check_before_refresh(tmp_path: Path) -> None:
    _run_install_git_modules(tmp_path, [_BRANCH_MODULE])

    with patch("esphome.components.zephyr.framework._git_output") as git_output:
        calls, _ = _run_install_git_modules(tmp_path, [_BRANCH_MODULE])

    assert not calls
    git_output.assert_not_called()


def test_install_git_modules_unchanged_branch_fetches_nothing(tmp_path: Path) -> None:
    sentinel = _fetched_hour_ago(tmp_path)

    assert not _refresh(tmp_path, remote=_HEAD)
    assert time.time() - sentinel.stat().st_mtime < 60


def test_install_git_modules_moved_branch_updates_in_place(tmp_path: Path) -> None:
    sentinel = _fetched_hour_ago(tmp_path)

    calls = _refresh(tmp_path, remote="b" * 40)

    assert calls == [
        ["git", "fetch", "--depth=1", "--", "https://example.invalid/mod.git", "main"],
        ["git", "checkout", "-q", "FETCH_HEAD"],
    ]
    assert time.time() - sentinel.stat().st_mtime < 60


def test_install_git_modules_offline_keeps_the_module(tmp_path: Path) -> None:
    sentinel = _fetched_hour_ago(tmp_path)

    assert not _refresh(tmp_path, remote=None)
    assert sentinel.exists()


def test_install_git_modules_failed_update_keeps_the_module(tmp_path: Path) -> None:
    sentinel = _fetched_hour_ago(tmp_path)

    with pytest.raises(EsphomeError, match="Can't fetch Zephyr module mod main"):
        _refresh(tmp_path, remote="b" * 40, fail_fetch=True)

    # Still there and still due, so the next build tries the update again
    assert sentinel.exists()
    assert time.time() - sentinel.stat().st_mtime > 3600


def test_git_output_runs_git(tmp_path: Path) -> None:
    """Against a local repository, so no network is needed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        [*git, "commit", "-q", "--allow-empty", "-m", "c"], cwd=repo, check=True
    )
    head = _git_output(["git", "rev-parse", "HEAD"], cwd=repo).strip()

    assert _remote_commit(str(repo), "main") == head
    assert _git_output(["git", "rev-parse", "HEAD"], cwd=tmp_path) is None


@pytest.mark.parametrize(
    ("ls_remote", "expected"),
    [
        (f"{'b' * 40}\trefs/heads/main\n", "b" * 40),
        # An annotated tag: its own object, then the commit on the ^{} line
        (
            f"{'c' * 40}\trefs/tags/main\n{'d' * 40}\trefs/tags/main^{{}}\n",
            "d" * 40,
        ),
        (f"{'e' * 40}\trefs/tags/main\n", "e" * 40),
        ("", None),  # a commit SHA, which ls-remote doesn't list
        (None, None),  # offline
    ],
)
def test_remote_commit(ls_remote: str | None, expected: str | None) -> None:
    with patch(
        "esphome.components.zephyr.framework._git_output",
        return_value=ls_remote,
    ):
        assert _remote_commit("https://example.invalid/mod.git", "main") == expected


def test_install_git_modules_failed_fetch_is_retried(tmp_path: Path) -> None:
    with pytest.raises(EsphomeError, match="Can't fetch Zephyr module mod v1.4.0"):
        _run_install_git_modules(tmp_path, [_MODULE], fail_fetch=True)

    calls, _ = _run_install_git_modules(tmp_path, [_MODULE])
    assert ["git", "checkout", "-q", "FETCH_HEAD"] in calls


def test_install_git_modules_folder_follows_the_url(tmp_path: Path) -> None:
    fork = ZephyrModule(
        name="mod", manifest_url="https://example.invalid/fork.git", revision="v1.4.0"
    )

    _, paths = _run_install_git_modules(tmp_path, [_MODULE, fork])

    assert paths[0] != paths[1]


def test_install_git_modules_refuses_a_module_with_blobs(tmp_path: Path) -> None:
    module_yml = "name: mod\nblobs:\n  - path: lib.a\n    sha256: 00\n    url: x\n"

    with pytest.raises(EsphomeError, match="needs binary blobs"):
        _run_install_git_modules(tmp_path, [_MODULE], module_yml=module_yml)

    # The folder is not marked done, so it is checked again on the next build
    calls, _ = _run_install_git_modules(tmp_path, [_MODULE])
    assert calls


def test_install_git_modules_accepts_a_module_without_blobs(tmp_path: Path) -> None:
    _, paths = _run_install_git_modules(
        tmp_path, [_MODULE], module_yml="name: mod\nbuild:\n  cmake: .\n"
    )

    assert len(paths) == 1


def test_install_git_modules_accepts_a_west_yml_listing_only_the_sdk(
    tmp_path: Path,
) -> None:
    # As ncs-zigbee's own west.yml
    west_yml = (
        "manifest:\n"
        "  remotes:\n"
        "    - name: ncs\n"
        "      url-base: https://github.com/nrfconnect\n"
        "  projects:\n"
        "    - name: nrf\n"
        "      remote: ncs\n"
        "      repo-path: sdk-nrf\n"
        "      revision: v3.4.0\n"
        "      import: true\n"
    )

    _, paths = _run_install_git_modules(tmp_path, [_MODULE], west_yml=west_yml)

    assert len(paths) == 1


def test_install_git_modules_refuses_other_projects(tmp_path: Path) -> None:
    west_yml = (
        "manifest:\n"
        "  defaults:\n"
        "    remote: ncs\n"
        "  remotes:\n"
        "    - name: ncs\n"
        "      url-base: https://github.com/nrfconnect\n"
        "  projects:\n"
        "    - name: sdk-nrf\n"
        "    - name: extra\n"
        "      url: https://example.invalid/extra.git\n"
    )

    with pytest.raises(EsphomeError, match=r"needs other projects \(extra\)"):
        _run_install_git_modules(tmp_path, [_MODULE], west_yml=west_yml)


# ---------------------------------------------------------------------------
# get_zephyr_tools_path -- machine-global cache location
# ---------------------------------------------------------------------------


def test_tools_path_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    override = tmp_path / "custom" / "zephyr"
    monkeypatch.setenv("ESPHOME_ZEPHYR_PREFIX", str(override))
    assert get_zephyr_tools_path() == override.resolve()


def test_tools_path_default_is_global_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ESPHOME_ZEPHYR_PREFIX", raising=False)
    expected = (
        Path(platformdirs.user_cache_dir("esphome", appauthor=False)) / "zephyr"
    ).resolve()
    assert get_zephyr_tools_path() == expected


def test_new_venv_gets_the_windows_rmtree_fix(tmp_path: Path) -> None:
    """As nrf52: west init's manifest move needs it on Windows; only a new venv gets it."""
    with patch(
        "esphome.components.zephyr.framework_helpers.install_sitecustomize"
    ) as install_sitecustomize:
        _install(tmp_path)
        _install(tmp_path)
    install_sitecustomize.assert_called_once_with(_venv(tmp_path))


VERSION = "v4.5.0"
# The workspace folder, which also names its venv
WORKSPACE = f"zephyr-{VERSION}"
HALS: frozenset[str] = frozenset({"hal_stm32"})


@pytest.fixture
def zephyr_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the test out of the real ~/.cache/esphome."""
    monkeypatch.setenv("ESPHOME_ZEPHYR_PREFIX", str(tmp_path / "cache"))
    return (tmp_path / "cache").resolve()


@pytest.fixture
def workspace(zephyr_tools: Path) -> Path:
    """The folder of a 4.5.0 build's official workspace."""
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data("STM32C5")
    CORE.data[KEY_CORE] = {KEY_FRAMEWORK_VERSION: cv.Version(4, 5, 0)}
    return zephyr_tools / "frameworks" / WORKSPACE


def _make_framework(tmp_path: Path, sdk_version: str = "1.0.1") -> Path:
    framework_path = tmp_path / "framework"
    (framework_path / "zephyr").mkdir(parents=True)
    (framework_path / "zephyr" / "SDK_VERSION").write_text(sdk_version)
    return framework_path


@pytest.fixture
def mock_download(zephyr_tools: Path) -> Iterator[MagicMock]:
    """download_and_extract() as seen by the installer; it creates the extract dir."""

    def _extract(*args: Any, **kwargs: Any) -> str:
        Path(args[3]).mkdir(parents=True, exist_ok=True)
        return "https://example.com/archive"

    with (
        patch.object(sdk_install, "download_and_extract", side_effect=_extract) as m,
        patch.object(
            sdk_install,
            "get_sdk_host_info",
            return_value=("linux", "x86_64", "tar.xz"),
        ),
    ):
        yield m


def test_toolchain_path_is_per_sdk_version_and_toolchain(zephyr_tools: Path) -> None:
    assert (
        framework._get_toolchain_path("1.0.1", TOOLCHAIN)
        == zephyr_tools / "toolchains" / f"zephyr-sdk-1.0.1-{TOOLCHAIN}"
    )


def test_toolchain_path_default_is_global_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ESPHOME_ZEPHYR_PREFIX", raising=False)
    expected = (
        Path(platformdirs.user_cache_dir("esphome", appauthor=False))
        / "zephyr"
        / "toolchains"
        / f"zephyr-sdk-1.0.1-{TOOLCHAIN}"
    ).resolve()
    assert framework._get_toolchain_path("1.0.1", TOOLCHAIN) == expected


def test_install_toolchain_downloads_minimal_and_toolchain(
    tmp_path: Path, mock_download: MagicMock
) -> None:
    """The SDK version comes from the workspace's zephyr/SDK_VERSION."""
    framework_path = _make_framework(tmp_path)
    sdk_path = framework._get_toolchain_path("1.0.1", TOOLCHAIN)

    assert framework.install_toolchain(framework_path, TOOLCHAIN) == sdk_path

    (minimal, toolchain) = mock_download.call_args_list
    assert minimal.args[0] == sdk_install.SDK_NG_MINIMAL_MIRRORS
    assert minimal.args[3] == sdk_path
    assert toolchain.args[0] == sdk_install.SDK_NG_TOOLCHAIN_GNU_MIRRORS
    assert toolchain.args[1]["VERSION"] == "1.0.1"
    assert toolchain.args[1]["toolchain"] == TOOLCHAIN
    assert toolchain.args[3] == sdk_path / "gnu" / TOOLCHAIN
    assert (sdk_path / ".ready").exists()


def test_install_toolchain_locks_per_sdk_and_toolchain(
    tmp_path: Path, mock_download: MagicMock
) -> None:
    framework_path = _make_framework(tmp_path)

    with patch("filelock.FileLock") as file_lock:
        framework.install_toolchain(framework_path, TOOLCHAIN)

    lock_files = [Path(c.args[0]).name for c in file_lock.call_args_list]
    assert lock_files == [f"toolchain-zephyr-sdk-1.0.1-{TOOLCHAIN}.lock"]


def test_install_toolchain_raises_without_sdk_version(
    tmp_path: Path, zephyr_tools: Path
) -> None:
    """A workspace with no SDK_VERSION file names the file it could not read."""
    with pytest.raises(EsphomeError, match="SDK_VERSION"):
        framework.install_toolchain(tmp_path, TOOLCHAIN)


def test_install_toolchain_raises_on_an_empty_sdk_version(
    tmp_path: Path, zephyr_tools: Path
) -> None:
    framework_path = _make_framework(tmp_path, sdk_version="\n")

    with pytest.raises(EsphomeError, match="names no Zephyr SDK version"):
        framework.install_toolchain(framework_path, TOOLCHAIN)


def test_install_toolchain_removes_only_stale_partial_downloads(
    tmp_path: Path, mock_download: MagicMock
) -> None:
    """A fresh leftover may belong to a running build; a resumed part keeps its old meta."""
    framework_path = _make_framework(tmp_path)
    toolchains = framework._get_toolchain_path("1.0.1", TOOLCHAIN).parent
    toolchains.mkdir(parents=True)
    stale = toolchains / "zephyr-sdk-0.17.4-arm-zephyr-eabi.toolchain.archive.part"
    stale_meta = stale.with_name(f"{stale.name}.meta")
    fresh = toolchains / "zephyr-sdk-1.0.2-arm-zephyr-eabi.toolchain.archive.part"
    fresh_meta = fresh.with_name(f"{fresh.name}.meta")
    for leftover in (stale, stale_meta, fresh, fresh_meta):
        leftover.write_text("")
    two_days_ago = time.time() - 2 * 24 * 60 * 60
    for old in (stale, stale_meta, fresh_meta):
        os.utime(old, (two_days_ago, two_days_ago))

    framework.install_toolchain(framework_path, TOOLCHAIN)

    assert not stale.exists()
    assert not stale_meta.exists()
    assert fresh.exists()
    assert fresh_meta.exists()


@pytest.mark.parametrize(
    ("source", "folder"),
    [
        (None, "zephyr-v4.5.0"),
        (_git_source(), _source_cache_key(ZEPHYR_MAINLINE, "v4.5.0", _git_source())),
    ],
)
def test_zephyr_base_is_the_installed_workspace(
    zephyr_tools: Path, source: dict[str, Any] | None, folder: str
) -> None:
    """The devicetree readers and the install name the same workspace."""
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data("STM32C5", sdk_source=source)
    CORE.data[KEY_CORE] = {KEY_FRAMEWORK_VERSION: cv.Version(4, 5, 0)}

    assert framework.build_workspace() == (ZEPHYR_MAINLINE, "v4.5.0")
    assert framework.get_zephyr_base() == (
        zephyr_tools / "frameworks" / folder / "zephyr"
    )


def test_zephyr_base_of_a_local_source_is_the_checkout(tmp_path: Path) -> None:
    """A local: source is used where it is, not copied into the cache."""
    checkout = tmp_path / "zephyr"
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data(
        "STM32C5", sdk_source={CONF_TYPE: TYPE_LOCAL, CONF_PATH: checkout}
    )
    CORE.data[KEY_CORE] = {KEY_FRAMEWORK_VERSION: cv.Version(4, 5, 0)}

    assert framework.get_zephyr_base() == checkout


def test_build_workspace_without_a_variant() -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    with pytest.raises(EsphomeError, match="no Zephyr variant"):
        framework.build_workspace()


def test_workspace_is_installed_before_the_variants_toolchain(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace first: the toolchain's version is in its zephyr/SDK_VERSION."""
    family = ModuleType("chipfam_family")
    family.FAMILY = "chipfam"
    family.ADDITIONAL_FRAMEWORK_PROJECTS = HALS
    variant = ZephyrVariant(
        name="chip1",
        family_module=family,
        manifest=ZEPHYR_MAINLINE,
        toolchain=TOOLCHAIN,
        rng_compat="st,stm32-rng",
    )
    CORE.data[KEY_CORE] = {}
    set_variant_core_data(
        ZephyrVariantResolved(variant, ZEPHYR_MAINLINE, cv.Version(4, 5, 0)),
        {CONF_BOARD: "chip1_dk"},
        bootloader="",
    )
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        framework, "check_and_install", lambda *args: calls.append(("workspace", *args))
    )
    sdk_path = Path("/sdk")

    def install_toolchain(*args: object) -> Path:
        calls.append(("toolchain", *args))
        return sdk_path

    monkeypatch.setattr(framework, "install_toolchain", install_toolchain)

    assert framework.install_workspace_and_toolchain() == (
        *framework.get_build_paths(ZEPHYR_MAINLINE, VERSION),
        sdk_path,
    )
    assert calls == [
        ("workspace", ZEPHYR_MAINLINE, VERSION, HALS),
        ("toolchain", workspace, TOOLCHAIN),
    ]


def test_build_paths_and_env(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """West runs from the workspace with the venv first on PATH and the SDK named."""
    CORE.build_path = workspace.parent / "build"
    CORE.config_path = workspace.parent / "test.yaml"
    CORE.config = {CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: {"PATH": "/configured"}}}
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("SHELL_ONLY", "1")
    monkeypatch.setenv(framework._HOME_VAR, "/home/user")
    python, framework_path = framework.get_build_paths(ZEPHYR_MAINLINE, VERSION)
    assert framework_path == workspace

    env = framework.get_build_env(python, framework_path, Path("/sdk"), None)

    assert env["PATH"].split(os.pathsep) == [str(python.parent), "/configured"]
    assert "SHELL_ONLY" not in env
    assert env[framework._HOME_VAR] == "/home/user"
    assert env["ZEPHYR_BASE"] == str(workspace / "zephyr")
    assert env["ZEPHYR_SDK_INSTALL_DIR"] == str(Path("/sdk"))
    assert env["ZEPHYR_TOOLCHAIN_VARIANT"] == "zephyr"
    assert env["CCACHE_DISABLE"] == "1"


def test_build_env_keeps_west_off_the_user_and_system_settings(
    workspace: Path,
) -> None:
    """West reads its global and system settings from files that don't exist, whatever
    esphome.environment_variables says, so only the workspace's own settings count."""
    CORE.build_path = workspace.parent / "build"
    CORE.config_path = workspace.parent / "test.yaml"
    CORE.config = {
        CONF_ESPHOME: {
            CONF_ENVIRONMENT_VARIABLES: {"WEST_CONFIG_GLOBAL": "/configured"}
        }
    }
    python, framework_path = framework.get_build_paths(ZEPHYR_MAINLINE, VERSION)

    env = framework.get_build_env(python, framework_path, Path("/sdk"), None)

    for name in ("WEST_CONFIG_GLOBAL", "WEST_CONFIG_SYSTEM"):
        assert Path(env[name]).parent == workspace / ".west"
        assert not Path(env[name]).exists()
    assert env["WEST_CONFIG_GLOBAL"] != env["WEST_CONFIG_SYSTEM"]


@pytest.mark.parametrize(
    ("found", "ccache", "roots"),
    [
        ({}, None, {}),
        ({"dtc": "/opt/dtc/bin/dtc"}, None, {"DTC_ROOT": str(Path("/opt/dtc/bin"))}),
        ({"git": "/opt/git/bin/git"}, None, {"GIT_ROOT": str(Path("/opt/git/bin"))}),
        ({}, "/opt/cc/ccache", {"CCACHE_ROOT": str(Path("/opt/cc"))}),
    ],
)
def test_build_env_points_cmake_at_its_tools(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    found: dict[str, str],
    ccache: str | None,
    roots: dict[str, str],
) -> None:
    """Set only for a tool that is there; Zephyr finds it through <Package>_ROOT."""
    CORE.build_path = workspace.parent / "build"
    CORE.config_path = workspace.parent / "test.yaml"
    CORE.config = {CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: {}}}
    monkeypatch.setattr(
        framework.shutil, "which", lambda program, path=None: found.get(program)
    )
    python, framework_path = framework.get_build_paths(ZEPHYR_MAINLINE, VERSION)

    env = framework.get_build_env(python, framework_path, Path("/sdk"), ccache)

    assert {k: v for k, v in env.items() if k.endswith("_ROOT")} == roots


def test_build_env_keeps_a_configured_tool_root(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A <Package>_ROOT from esphome.environment_variables wins over a tool found."""
    CORE.build_path = workspace.parent / "build"
    CORE.config_path = workspace.parent / "test.yaml"
    CORE.config = {
        CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: {"DTC_ROOT": "/configured/dtc"}}
    }
    monkeypatch.setattr(
        framework.shutil, "which", lambda program, path=None: f"/usr/bin/{program}"
    )
    python, framework_path = framework.get_build_paths(ZEPHYR_MAINLINE, VERSION)

    env = framework.get_build_env(python, framework_path, Path("/sdk"), None)

    assert env["DTC_ROOT"] == "/configured/dtc"
    assert env["GIT_ROOT"] == str(Path("/usr/bin"))


@pytest.mark.parametrize(
    ("env_vars", "banned"),
    [
        ({"APPLICATION_CONFIG_DIR": "mine"}, "APPLICATION_CONFIG_DIR"),
        ({"CONF_FILE": "mine"}, "CONF_FILE"),
        ({"DTC_OVERLAY_FILE": "mine"}, "DTC_OVERLAY_FILE"),
        ({"conf_file": "mine"}, "conf_file"),
        ({"EXTRA_DTC_OVERLAY_FILE": "mine"}, None),
    ],
)
def test_validate_environment_variables(
    env_vars: dict[str, str], banned: str | None
) -> None:
    """Each banned name would make Zephyr skip the prj.conf or app.overlay ESPHome writes."""
    token = fv.full_config.set({CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: env_vars}})
    try:
        if banned is None:
            framework.validate_environment_variables({})
        else:
            with pytest.raises(cv.Invalid, match=f"must not set {banned}$"):
                framework.validate_environment_variables({})
    finally:
        fv.full_config.reset(token)


def test_build_env_searches_the_configured_path_first(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tools are looked for where the step looks first, then on the shell's PATH."""
    CORE.build_path = workspace.parent / "build"
    CORE.config_path = workspace.parent / "test.yaml"
    CORE.config = {CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: {"PATH": "/configured"}}}
    monkeypatch.setenv("PATH", "/usr/bin")
    searched: list[str | None] = []

    def which(program: str, path: str | None = None) -> None:
        searched.append(path)

    monkeypatch.setattr(framework.shutil, "which", which)
    python, framework_path = framework.get_build_paths(ZEPHYR_MAINLINE, VERSION)

    framework.get_build_env(python, framework_path, Path("/sdk"), None)

    assert [path.split(os.pathsep) for path in searched] == [
        [str(python.parent), "/configured", "/usr/bin"]
    ] * 2


def test_build_env_keeps_the_windows_system_variables(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without SYSTEMROOT Python's platform module waits and sockets fail; PATHEXT
    differs between shells, so it stays out."""
    CORE.build_path = workspace.parent / "build"
    CORE.config_path = workspace.parent / "test.yaml"
    CORE.config = {CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: {}}}
    monkeypatch.setattr(
        framework, "_SHELL_VARS", ("USERPROFILE", "SYSTEMROOT", "TEMP", "TMP")
    )
    monkeypatch.setenv("USERPROFILE", "C:/Users/user")
    monkeypatch.setenv("SYSTEMROOT", "C:/Windows")
    monkeypatch.setenv("TEMP", "C:/Temp")
    monkeypatch.delenv("TMP", raising=False)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE")
    python, framework_path = framework.get_build_paths(ZEPHYR_MAINLINE, VERSION)

    env = framework.get_build_env(python, framework_path, Path("/sdk"), None)

    assert env["USERPROFILE"] == "C:/Users/user"
    assert env["SYSTEMROOT"] == "C:/Windows"
    assert env["TEMP"] == "C:/Temp"
    assert "TMP" not in env
    assert "PATHEXT" not in env


def test_build_env_keeps_the_shells_path_for_a_vendor_sdk(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NCS and Silicon Labs build on a Zephyr whose CMake ignores <Package>_ROOT."""
    CORE.build_path = workspace.parent / "build"
    CORE.config_path = workspace.parent / "test.yaml"
    CORE.config = {CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: {}}}
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("SHELL_ONLY", "1")
    monkeypatch.setattr(framework, "build_workspace", lambda: (NCS, "v3.4.1"))
    python, framework_path = framework.get_build_paths(NCS, "v3.4.1")

    env = framework.get_build_env(python, framework_path, Path("/sdk"), None)

    assert env["PATH"].split(os.pathsep) == [str(python.parent), "/usr/bin"]
    assert "SHELL_ONLY" not in env


def test_add_shell_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shell's variables are there for the flash tools, and the build's win."""
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HTTPS_PROXY", "proxy")
    monkeypatch.setenv("ZEPHYR_BASE", "/shell/zephyr")

    env = framework.add_shell_env({"PATH": "/venv/bin", "ZEPHYR_BASE": "/zephyr"})

    assert env["PATH"].split(os.pathsep) == ["/venv/bin", "/usr/bin"]
    assert env["HTTPS_PROXY"] == "proxy"
    assert env["ZEPHYR_BASE"] == "/zephyr"
