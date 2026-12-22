"""Tests for the Zephyr toolchain build, run_compile()."""

from collections.abc import Iterator
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from esphome.components import stm32
from esphome.components.zephyr import run_compile, zephyr_data
from esphome.components.zephyr.const import (
    KEY_BOARD_ROOT,
    KEY_SHIELD_ROOT,
    KEY_SHIELDS,
    KEY_SNIPPET_ROOT,
    KEY_SNIPPETS,
)
from esphome.const import (
    CONF_COMPILE_PROCESS_LIMIT,
    CONF_ENVIRONMENT_VARIABLES,
    CONF_ESPHOME,
    KEY_CORE,
    Toolchain,
)
from esphome.core import CORE, EsphomeError


@pytest.fixture
def build(tmp_path: Path) -> Iterator[MagicMock]:
    """run_compile on an STM32C5 config, with the install, the toolchain and west mocked."""
    CORE.data[KEY_CORE] = {}
    CORE.config_path = tmp_path / "test.yaml"
    CORE.config = {CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: {}}}
    CORE.build_path = tmp_path / "build"
    CORE.name = "test"
    stm32.CONFIG_SCHEMA({"variant": "STM32C5", "board": "xiao_stm32c5"})
    CORE.toolchain = Toolchain.ZEPHYR
    module = MagicMock(local_path=tmp_path / "module")
    with (
        patch.multiple(
            "esphome.components.zephyr.framework",
            check_and_install=MagicMock(),
            get_build_paths=MagicMock(return_value=(Path("/py"), tmp_path / "ws")),
            get_zephyr_base=MagicMock(return_value=tmp_path / "ws" / "zephyr"),
            install_git_modules=MagicMock(return_value=[]),
            install_toolchain=MagicMock(return_value=Path("/sdk")),
        ),
        patch(
            "esphome.components.zephyr.resolve_zephyr_modules", return_value=[module]
        ),
        patch("esphome.components.zephyr.build_zephyr.log_available_runners"),
        patch("esphome.components.zephyr.mcuboot.check_mcuboot_swap_limit"),
        patch("esphome.build_helpers.pch.pch_enabled", return_value=False),
        patch("esphome.framework_helpers.run_command_ok", return_value=True) as run,
    ):
        yield run


def _cmd(run: MagicMock) -> list[str]:
    return run.call_args.args[0]


def test_builds_with_sysbuild_in_the_workspace(
    build: MagicMock, tmp_path: Path
) -> None:
    assert run_compile(None, CORE.config) is True

    cmd = _cmd(build)
    assert "--sysbuild" in cmd
    assert cmd[cmd.index("-b") + 1] == "xiao_stm32c5"
    assert cmd[cmd.index("-d") + 1] == str(tmp_path / "build" / ".west_build")
    assert build.call_args.kwargs["cwd"] == str(tmp_path / "ws")
    assert build.call_args.kwargs["clean_env"] is True
    env = build.call_args.kwargs["env"]
    assert env["ZEPHYR_BASE"] == str(tmp_path / "ws" / "zephyr")
    assert env["ZEPHYR_SDK_INSTALL_DIR"] == str(Path("/sdk"))


@pytest.mark.parametrize(("limit", "expected"), [(None, None), (2, "2")])
def test_passes_compile_process_limit(
    build: MagicMock, limit: int | None, expected: str | None
) -> None:
    if limit is not None:
        CORE.config[CONF_ESPHOME][CONF_COMPILE_PROCESS_LIMIT] = limit

    run_compile(None, CORE.config)

    env = build.call_args.kwargs["env"]
    assert env.get("CMAKE_BUILD_PARALLEL_LEVEL") == expected


def test_relative_paths(
    build: MagicMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """West runs in the workspace, where a relative path names another folder."""
    monkeypatch.chdir(tmp_path)
    CORE.build_path = Path("data") / "build"
    zephyr_data()[KEY_BOARD_ROOT] = Path("data") / "boards"
    zephyr_data()[KEY_SNIPPET_ROOT] = Path("data") / "snippets"
    library = Path("data") / "pio_components" / "lib"

    with patch(
        "esphome.components.zephyr.library.generate_zephyr_modules",
        return_value=[library],
    ):
        run_compile(None, CORE.config)

    cmd = _cmd(build)
    data = Path.cwd() / "data"
    assert cmd[cmd.index("-d") + 1] == str(data / "build" / ".west_build")
    assert str(data / "build" / "zephyr") in cmd
    assert f"-DBOARD_ROOT={data / 'boards'}" in cmd
    assert f"-DSNIPPET_ROOT={data / 'snippets'}" in cmd
    cmake_lists = (data / "build" / "zephyr" / "CMakeLists.txt").read_text()
    assert (Path.cwd() / library).as_posix() in cmake_lists


def test_modules_join_the_cmake_lists(build: MagicMock, tmp_path: Path) -> None:
    """In CMakeLists, not on the command line, where they would hide the libraries."""
    run_compile(None, CORE.config)

    cmake_lists = (tmp_path / "build" / "zephyr" / "CMakeLists.txt").read_text()
    assert (tmp_path / "module").as_posix() in cmake_lists
    assert not any("EXTRA_ZEPHYR_MODULES" in arg for arg in _cmd(build))


def test_board_root_shields_and_snippets(build: MagicMock, tmp_path: Path) -> None:
    zephyr_data()[KEY_BOARD_ROOT] = tmp_path / "boards"
    zephyr_data()[KEY_SHIELDS] = ["a", "b"]
    zephyr_data()[KEY_SHIELD_ROOT] = tmp_path / "shields"
    zephyr_data()[KEY_SNIPPETS] = ["cdc-acm-console"]

    run_compile(None, CORE.config)

    cmd = _cmd(build)
    split = cmd.index("--")
    assert cmd[cmd.index("-S") + 1] == "cdc-acm-console"
    assert cmd.index("-S") < split
    # Zephyr looks for shields under BOARD_ROOT; it has no SHIELD_ROOT
    assert f"-DBOARD_ROOT={tmp_path / 'boards'};{tmp_path / 'shields'}" in cmd[split:]
    assert not any(arg.startswith("-DSHIELD_ROOT=") for arg in cmd)
    assert "-DSHIELD=a;b" in cmd[split:]


@pytest.mark.parametrize("skip", [True, False])
def test_skip_bootloader_builds_only_the_app(build: MagicMock, skip: bool) -> None:
    """MCUboot is still configured, which the app's signing needs."""
    CORE.skip_bootloader = skip

    run_compile(None, CORE.config)

    cmd = _cmd(build)
    assert ("--domain" in cmd[: cmd.index("--")]) is skip


def test_fails_with_west(build: MagicMock) -> None:
    build.return_value = False
    with pytest.raises(EsphomeError, match="Zephyr native build failed"):
        run_compile(None, CORE.config)


_COMMIT = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def configured(build: MagicMock, tmp_path: Path) -> Iterator[MagicMock]:
    """A build whose CMake already ran: its folder and workspace are in place."""
    zephyr_data()["sdk_source"] = None
    (tmp_path / "test.yaml").write_text("a: !include part.yaml\nb: !secret key\n")
    (tmp_path / "part.yaml").write_text("c: 1\n")
    (tmp_path / "secrets.yaml").write_text("key: d\n")
    build_dir = tmp_path / "build" / ".west_build"
    (tmp_path / "ws" / ".west").mkdir(parents=True)
    for name in (".ready", ".west_projects", ".west/config"):
        (tmp_path / "ws" / name).write_text("a")

    def west(*args: object, **kwargs: object) -> bool:
        build_dir.mkdir(parents=True, exist_ok=True)
        for name in ("CMakeCache.txt", "build.ninja", "domains.yaml"):
            (build_dir / name).touch()
        return True

    build.side_effect = west
    with (
        patch("esphome.components.zephyr.resolve_zephyr_modules", return_value=[]),
        patch(
            "esphome.components.zephyr.build_zephyr._sdk_revision", return_value=_COMMIT
        ),
    ):
        run_compile(None, CORE.config)
        yield build


def _ran_cmake(run: MagicMock) -> bool:
    run_compile(None, CORE.config)
    return "--" in _cmd(run)


def test_unchanged_build_skips_cmake(configured: MagicMock, tmp_path: Path) -> None:
    """Any CMake argument, a snippet or a shield makes west run CMake."""
    assert "--" in _cmd(configured)

    run_compile(None, CORE.config)

    build_dir = tmp_path / "build" / ".west_build"
    assert _cmd(configured) == [
        str(Path("/py")),
        "-m",
        "west",
        "build",
        "-d",
        str(build_dir),
    ]
    assert not _ran_cmake(configured)


@pytest.mark.parametrize(
    "path",
    [
        "ws/.ready",
        "ws/.resolved_ref",
        "ws/.west_projects",
        "ws/.west/config",
        "ws/.blobs_hal_espressif_ready",
        "build/zephyr/prj.conf",
        "build/zephyr/sysbuild/mcuboot.conf",
    ],
)
def test_changed_file_runs_cmake(
    configured: MagicMock, tmp_path: Path, path: str
) -> None:
    file = tmp_path / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("b")

    assert _ran_cmake(configured)
    assert not _ran_cmake(configured)


def test_reinstalled_workspace_runs_cmake(
    configured: MagicMock, tmp_path: Path
) -> None:
    os.utime(tmp_path / "ws" / ".ready", (1, 1))
    assert _ran_cmake(configured)


def test_new_zephyr_commit_runs_cmake(configured: MagicMock) -> None:
    with patch(
        "esphome.components.zephyr.build_zephyr._sdk_revision", return_value="f" * 40
    ):
        assert _ran_cmake(configured)


def test_unknown_zephyr_commit_always_runs_cmake(configured: MagicMock) -> None:
    with patch("esphome.components.zephyr.build_zephyr._sdk_revision", return_value=""):
        assert _ran_cmake(configured)
        assert _ran_cmake(configured)


def test_environment_and_esphome_version_run_cmake(configured: MagicMock) -> None:
    CORE.config[CONF_ESPHOME][CONF_ENVIRONMENT_VARIABLES]["A"] = "1"
    assert _ran_cmake(configured)
    assert not _ran_cmake(configured)
    with patch("esphome.components.zephyr.build_zephyr.__version__", "0.0.0"):
        assert _ran_cmake(configured)


def test_config_change_runs_cmake(
    configured: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(CORE, "_config_hash", 1)
    assert _ran_cmake(configured)
    assert not _ran_cmake(configured)


@pytest.mark.parametrize("name", ["test.yaml", "part.yaml", "secrets.yaml"])
def test_yaml_comment_runs_cmake(
    configured: MagicMock, tmp_path: Path, name: str
) -> None:
    with (tmp_path / name).open("a") as file:
        file.write("# comment\n")
    assert _ran_cmake(configured)
    assert not _ran_cmake(configured)


def test_git_package_runs_cmake(configured: MagicMock) -> None:
    package = CORE.data_dir / "packages" / "1234abcd" / "package.yml"
    package.parent.mkdir(parents=True)
    package.write_text("# comment\n")
    assert _ran_cmake(configured)
    assert not _ran_cmake(configured)


def test_unlistable_yaml_always_runs_cmake(
    configured: MagicMock, tmp_path: Path
) -> None:
    (tmp_path / "test.yaml").write_text("a: !include missing.yaml\n")
    assert _ran_cmake(configured)
    assert _ran_cmake(configured)


def test_snippet_change_runs_cmake(configured: MagicMock) -> None:
    zephyr_data()[KEY_SNIPPETS] = ["cdc-acm-console"]
    assert _ran_cmake(configured)
    assert not _ran_cmake(configured)


@pytest.mark.parametrize(
    "key", ["sdk_source", KEY_BOARD_ROOT, KEY_SHIELD_ROOT, KEY_SNIPPET_ROOT]
)
def test_own_sources_always_run_cmake(
    configured: MagicMock, tmp_path: Path, key: str
) -> None:
    zephyr_data()[key] = tmp_path
    assert _ran_cmake(configured)
    assert _ran_cmake(configured)


def test_modules_always_run_cmake(configured: MagicMock, tmp_path: Path) -> None:
    module = MagicMock(local_path=tmp_path / "module")
    with patch(
        "esphome.components.zephyr.resolve_zephyr_modules", return_value=[module]
    ):
        assert _ran_cmake(configured)
        assert _ran_cmake(configured)


def test_app_only_build_always_runs_cmake(configured: MagicMock) -> None:
    CORE.skip_bootloader = True
    assert _ran_cmake(configured)
    assert _ran_cmake(configured)
    CORE.skip_bootloader = False
    assert _ran_cmake(configured)


@pytest.mark.parametrize("name", ["CMakeCache.txt", "build.ninja", "domains.yaml"])
def test_missing_build_file_runs_cmake(
    configured: MagicMock, tmp_path: Path, name: str
) -> None:
    (tmp_path / "build" / ".west_build" / name).unlink()
    assert _ran_cmake(configured)


@pytest.mark.parametrize("result", [False, KeyboardInterrupt])
def test_failed_or_interrupted_build_runs_cmake_next(
    configured: MagicMock, result: bool | type[BaseException]
) -> None:
    west = configured.side_effect
    configured.side_effect = [result]
    with pytest.raises((EsphomeError, KeyboardInterrupt)):
        run_compile(None, CORE.config)

    configured.side_effect = west
    assert _ran_cmake(configured)
    assert not _ran_cmake(configured)
