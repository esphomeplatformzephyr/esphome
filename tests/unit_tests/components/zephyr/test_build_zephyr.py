"""Unit tests for esphome.components.zephyr.build_zephyr."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import patch

import pytest

from esphome.build_helpers.tools_cache import ZEPHYR_TOOLS_CACHE, tools_cache_path
from esphome.components.zephyr.build_zephyr import (
    _runner_supports_dev_id,
    add_ccache_env,
    check_bootloader_built,
    clean_changed_build,
    generate_cmake_lists,
    resolve_dev_id,
    run_west_blobs_fetch,
    west_build_command,
)
from esphome.core import CORE, EsphomeError

# ---------------------------------------------------------------------------
# _runner_supports_dev_id
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_west_runners(tmp_path: Path) -> Path:
    """A framework tree whose `runners` package answers like west's, so the real
    query script runs end to end: jlink has dev_id, openocd does not, any other
    name raises."""
    package = tmp_path / "zephyr" / "scripts" / "west_commands" / "runners"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "from types import SimpleNamespace\n"
        "_DEV_ID = {'jlink': True, 'openocd': False}\n"
        "def get_runner_cls(name):\n"
        "    if name not in _DEV_ID:\n"
        "        raise ValueError(name)\n"
        "    caps = SimpleNamespace(dev_id=_DEV_ID[name])\n"
        "    return SimpleNamespace(capabilities=lambda: caps)\n"
    )
    return tmp_path


@pytest.mark.parametrize(
    ("runner", "expected"),
    [("jlink", True), ("openocd", False), ("not_a_real_runner", False)],
)
def test_runner_supports_dev_id_reads_the_runners_own_capability(
    fake_west_runners: Path, runner: str, expected: bool
) -> None:
    assert (
        _runner_supports_dev_id(Path(sys.executable), fake_west_runners, runner)
        is expected
    )


def test_runner_supports_dev_id_false_when_runners_package_missing(
    tmp_path: Path,
) -> None:
    assert _runner_supports_dev_id(Path(sys.executable), tmp_path, "jlink") is False


def test_runner_supports_dev_id_queries_the_given_runner_in_the_west_tree(
    tmp_path: Path,
) -> None:
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout="True\n")
        _runner_supports_dev_id(Path("python"), tmp_path, "jlink")

    cmd = mock_run.call_args.args[0]
    assert cmd[:2] == ["python", "-c"]
    assert "get_runner_cls('jlink')" in cmd[2]
    assert repr(str(tmp_path / "zephyr" / "scripts" / "west_commands")) in cmd[2]
    assert mock_run.call_args.kwargs["timeout"] == 10


def test_runner_supports_dev_id_false_when_subprocess_unavailable(
    tmp_path: Path,
) -> None:
    with patch("subprocess.run", side_effect=OSError("no such file")):
        assert _runner_supports_dev_id(Path("python"), tmp_path, "jlink") is False


def test_runner_supports_dev_id_false_on_timeout(tmp_path: Path) -> None:
    with patch(
        "subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["python"], timeout=10),
    ):
        assert _runner_supports_dev_id(Path("python"), tmp_path, "jlink") is False


# ---------------------------------------------------------------------------
# resolve_dev_id
# ---------------------------------------------------------------------------


def test_resolve_dev_id_returns_none_when_runner_lacks_dev_id(tmp_path: Path) -> None:
    build_dir = tmp_path / "build"
    (build_dir / "zephyr").mkdir(parents=True)
    (build_dir / "zephyr" / "runners.yaml").write_text("flash-runner: uf2\n")

    with patch(
        "esphome.components.zephyr.build_zephyr._runner_supports_dev_id",
        return_value=False,
    ):
        assert (
            resolve_dev_id(Path("python"), tmp_path, build_dir, "/dev/ttyACM0") is None
        )


def test_resolve_dev_id_returns_serial_number_when_runner_supports_dev_id(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build"
    (build_dir / "zephyr").mkdir(parents=True)
    (build_dir / "zephyr" / "runners.yaml").write_text("flash-runner: jlink\n")

    with (
        patch(
            "esphome.components.zephyr.build_zephyr._runner_supports_dev_id",
            return_value=True,
        ) as mock_supports,
        patch(
            "esphome.components.zephyr.build_zephyr.get_serial_number",
            return_value="ABC123",
        ),
    ):
        result = resolve_dev_id(Path("python"), tmp_path, build_dir, "/dev/ttyACM0")

    assert result == "ABC123"
    mock_supports.assert_called_once_with(Path("python"), tmp_path, "jlink")


def test_resolve_dev_id_returns_none_when_runners_yaml_missing(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    assert resolve_dev_id(Path("python"), tmp_path, build_dir, "/dev/ttyACM0") is None


@pytest.mark.parametrize("runner_override", [None, "dfu-util"])
def test_resolve_dev_id_returns_none_for_dfu_util(
    tmp_path: Path, runner_override: str | None
) -> None:
    """dfu-util's device ID is a USB VID:PID, not the serial number of the port."""
    build_dir = tmp_path / "build"
    (build_dir / "zephyr").mkdir(parents=True)
    (build_dir / "zephyr" / "runners.yaml").write_text("flash-runner: dfu-util\n")
    with patch(
        "esphome.components.zephyr.build_zephyr._runner_supports_dev_id",
        return_value=True,
    ) as mock_supports:
        assert (
            resolve_dev_id(
                Path("python"),
                tmp_path,
                build_dir,
                "/dev/ttyACM0",
                runner_override=runner_override,
            )
            is None
        )
    mock_supports.assert_not_called()


# ---------------------------------------------------------------------------
# run_west_blobs_fetch -- fetch once per module revision
# ---------------------------------------------------------------------------

_SENTINEL = ".blobs_hal_espressif_ready"


def _fetch_blobs(tmp_path: Path, revision: str | None) -> list[list[str]]:
    """Run run_west_blobs_fetch with `west list` reporting `revision` (None = west
    fails); return the `west blobs fetch` commands it ran."""

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if revision is None:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{revision}\n", stderr="")

    fetches: list[list[str]] = []
    with (
        patch("subprocess.run", side_effect=fake_run),
        patch(
            "esphome.components.zephyr.build_zephyr.run_command_ok",
            side_effect=lambda cmd, **kw: fetches.append(cmd) or True,
        ),
    ):
        run_west_blobs_fetch(
            Path("python"), tmp_path, {}, "hal_espressif", ".*", _SENTINEL
        )
    return fetches


def test_blobs_fetched_and_revision_recorded_first_time(tmp_path: Path) -> None:
    assert len(_fetch_blobs(tmp_path, "a" * 40)) == 1
    assert (tmp_path / _SENTINEL).read_text() == "a" * 40


def test_blobs_skipped_when_revision_unchanged(tmp_path: Path) -> None:
    (tmp_path / _SENTINEL).write_text("a" * 40)
    assert _fetch_blobs(tmp_path, "a" * 40) == []


def test_blobs_refetched_when_module_revision_moved(tmp_path: Path) -> None:
    (tmp_path / _SENTINEL).write_text("a" * 40)
    assert len(_fetch_blobs(tmp_path, "b" * 40)) == 1
    assert (tmp_path / _SENTINEL).read_text() == "b" * 40


def test_blobs_refetched_for_legacy_empty_sentinel(tmp_path: Path) -> None:
    (tmp_path / _SENTINEL).touch()
    assert len(_fetch_blobs(tmp_path, "a" * 40)) == 1


def test_blobs_always_fetched_when_revision_unknown(tmp_path: Path) -> None:
    (tmp_path / _SENTINEL).write_text("a" * 40)
    assert len(_fetch_blobs(tmp_path, None)) == 1


# ---------------------------------------------------------------------------
# add_ccache_env
# ---------------------------------------------------------------------------

_CCACHE_KEYS = (
    "CCACHE_DIR",
    "CCACHE_DEPEND",
    "CCACHE_NOHASHDIR",
    "CCACHE_BASEDIR",
    "CCACHE_DISABLE",
    "CCACHE_IGNOREOPTIONS",
)


@pytest.fixture
def clean_ccache_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _CCACHE_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.mark.usefixtures("clean_ccache_env")
def test_ccache_env_disabled_turns_zephyr_ccache_off() -> None:
    """Without a resolved ccache, Zephyr's self-enabled ccache must not cache."""
    env: dict[str, str] = {}
    add_ccache_env(env, None, ZEPHYR_TOOLS_CACHE)
    assert env == {"CCACHE_DISABLE": "1"}
    # A caller-supplied value is left alone
    env = {"CCACHE_DISABLE": "0"}
    add_ccache_env(env, None, ZEPHYR_TOOLS_CACHE)
    assert env == {"CCACHE_DISABLE": "0"}


@pytest.mark.usefixtures("clean_ccache_env")
def test_ccache_env_enabled_uses_managed_settings(tmp_path: Path) -> None:
    """A resolved ccache gets the shared settings and the zephyr cache dir."""
    CORE.build_path = tmp_path / "build"
    source_dir = tmp_path / "build" / "zephyr"
    env: dict[str, str] = {}
    add_ccache_env(env, "/usr/bin/ccache", ZEPHYR_TOOLS_CACHE)
    assert env["CCACHE_DIR"] == str(tools_cache_path(*ZEPHYR_TOOLS_CACHE) / "ccache")
    assert env["CCACHE_DEPEND"] == "1"
    assert env["CCACHE_BASEDIR"] == str((tmp_path / "build").resolve())
    assert "CCACHE_DISABLE" not in env
    assert env["CCACHE_IGNOREOPTIONS"] == (
        f"-fmacro-prefix-map={source_dir.as_posix()}=CMAKE_SOURCE_DIR"
    )


@pytest.mark.usefixtures("clean_ccache_env")
def test_ccache_env_skips_the_map_entry_on_whitespace(tmp_path: Path) -> None:
    """The ignore list splits on spaces, so a spaced path stays hashed."""
    CORE.build_path = tmp_path / "with space" / "build"
    env: dict[str, str] = {}
    add_ccache_env(env, "/usr/bin/ccache", ZEPHYR_TOOLS_CACHE)
    assert "CCACHE_IGNOREOPTIONS" not in env


# ---------------------------------------------------------------------------
# --skip-bootloader
# ---------------------------------------------------------------------------


def test_west_build_command_places_the_extra_arguments() -> None:
    """West options go before "--", CMake options after the build type."""
    cmd = west_build_command(
        Path("/py"),
        "board",
        Path("/build/.west_build"),
        Path("/build/zephyr"),
        sysbuild=True,
        west_args=["--domain", "zephyr"],
        cmake_args=["-DSHIELD=x"],
    )

    split = cmd.index("--")
    assert {"--sysbuild", "--domain"} <= set(cmd[:split])
    assert cmd[split + 1 :] == ["-DCMAKE_BUILD_TYPE=MinSizeRel", "-DSHIELD=x"]


def _domains(build_dir: Path, *names: str) -> None:
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / "domains.yaml").write_text(
        "domains:\n" + "".join(f"- name: {n}\n" for n in names)
    )


def test_check_bootloader_built_refuses_a_skipped_mcuboot(tmp_path: Path) -> None:
    _domains(tmp_path, "zephyr", "mcuboot")
    with pytest.raises(EsphomeError, match="--skip-bootloader"):
        check_bootloader_built(tmp_path)


def test_check_bootloader_built_accepts_a_built_mcuboot(tmp_path: Path) -> None:
    _domains(tmp_path, "zephyr", "mcuboot")
    elf = tmp_path / "mcuboot" / "zephyr" / "zephyr.elf"
    elf.parent.mkdir(parents=True)
    elf.write_bytes(b"")
    check_bootloader_built(tmp_path)


def test_check_bootloader_built_without_mcuboot(tmp_path: Path) -> None:
    _domains(tmp_path, "zephyr")
    check_bootloader_built(tmp_path)
    check_bootloader_built(tmp_path / "never-built")


# ---------------------------------------------------------------------------
# generate_cmake_lists
# ---------------------------------------------------------------------------


def _cmake_lists(tmp_path: Path, build_flags: set[str]) -> str:
    CORE.config_path = tmp_path / "test.yaml"
    CORE.build_path = tmp_path / "build"
    CORE.name = "livingroom"
    CORE.build_flags = build_flags
    generate_cmake_lists("Zephyr", False)
    return (tmp_path / "build" / "zephyr" / "CMakeLists.txt").read_text()


def test_build_flags_are_split_and_quoted(tmp_path: Path) -> None:
    """Entries are split like the other builds do, each flag is quoted as a
    CMake argument, and the linker flags of one entry stay one group."""
    text = _cmake_lists(
        tmp_path,
        {
            '-DSTR=\\"hi\\" -DSP="a b" -Wno-unused',
            "-Wl,--start-group -Wl,-lfoo -Wl,--end-group",
            "-Wl,--start-group -Wl,-lbar -Wl,--end-group",
        },
    )
    assert (
        'target_compile_options(app PRIVATE\n  "-DSTR=\\"hi\\""\n  "-DSP=a b"\n)'
    ) in text
    assert '  COMPILE_OPTIONS "-Wno-unused"\n' in text
    assert (
        "zephyr_ld_options(\n"
        '  "-Wl,--start-group,-lbar,--end-group"\n'
        '  "-Wl,--start-group,-lfoo,--end-group"\n'
        ")"
    ) in text


def test_build_flag_with_semicolon_is_dropped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    text = _cmake_lists(tmp_path, {"-DLIST=a;b", "-DKEEP=1"})
    assert "-DLIST" not in text
    assert '"-DKEEP=1"' in text
    assert "CMake splits arguments at ';'" in caplog.text


@pytest.mark.parametrize(
    ("has_cache", "cmake_lists_changed", "wiped"),
    [
        pytest.param(True, False, False, id="unchanged"),
        pytest.param(True, True, True, id="cmake_lists_changed"),
        pytest.param(False, False, True, id="cache_dropped"),
    ],
)
def test_clean_changed_build(
    tmp_path: Path, has_cache: bool, cmake_lists_changed: bool, wiped: bool
) -> None:
    build_dir = tmp_path / "build"
    (build_dir / "zephyr").mkdir(parents=True)
    if has_cache:
        (build_dir / "CMakeCache.txt").write_text("")

    clean_changed_build(build_dir, cmake_lists_changed)

    assert build_dir.exists() is not wiped


def test_clean_changed_build_without_a_build(tmp_path: Path) -> None:
    """A first build has nothing to clean."""
    clean_changed_build(tmp_path / "build", True)

    assert not (tmp_path / "build").exists()
