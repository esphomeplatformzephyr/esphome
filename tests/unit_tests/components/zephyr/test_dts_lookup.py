"""Tests for reading a board's devicetree with Zephyr's own devicetree step."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterator
import json
import logging
import os
from pathlib import Path
import pickle
import re
import subprocess
import sys
import time
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from esphome.components import zephyr
from esphome.components.zephyr import dts_lookup
from esphome.components.zephyr.const import (
    KEY_APP_OVERLAY,
    KEY_BOARD_EDT_CACHE,
    KEY_BOARD_LOOKUP_CACHE,
    KEY_BOARD_ROOT,
    KEY_SHIELD_ROOT,
    KEY_SHIELDS,
    KEY_SNIPPET_ROOT,
    KEY_SNIPPETS,
    KEY_ZEPHYR,
)
from esphome.components.zephyr.dts_lookup import (
    _bus_node_labels,
    _cached_for_board,
    _DtsReadError,
    _find_board_yaml,
    _format_size,
    _load_edtlib,
    clock_enabled,
    get_board_partitions,
    get_board_yaml_supported,
    get_can_controller_labels,
    get_console_uart_label,
    get_edt,
    get_i2c_controller_labels,
    get_pinctrl_group_property,
    get_pinctrl_states,
    get_rng_node_label,
    get_spi_controller_labels,
    get_uart_controller_labels,
    get_watchdog_node_label,
    has_pinctrl_configured,
    log_board_capabilities,
    resolve_uart_node_label,
    resolve_zephyr_bus,
)
from esphome.components.zephyr.framework_helpers import FrameworkSource
from esphome.components.zephyr.variants import (
    NRF_CONNECT_SDK,
    ZEPHYR_MAINLINE,
    ZephyrManifest,
    ZephyrVariant,
)
import esphome.config_validation as cv
from esphome.const import (
    CONF_ENVIRONMENT_VARIABLES,
    CONF_ESPHOME,
    KEY_CORE,
    KEY_FRAMEWORK_VERSION,
    KEY_TARGET_PLATFORM,
)
from esphome.core import CORE, EsphomeError
from tests.unit_tests.components.zephyr.zephyr_state import (
    FakeEdt,
    FakeNode,
    FakeProp,
    FakeReg,
    empty_zephyr_data,
    use_empty_devicetree,
)

BOARD = "xiao_stm32c5"


@pytest.fixture(autouse=True)
def _no_variant() -> None:
    """Zephyr data with no variant, so no board table row; a test may replace it."""
    CORE.data[KEY_ZEPHYR] = {}


TOOLCHAIN = "arm-zephyr-eabi"

SDK = Path("/sdk")

# What package_helper writes to stderr on every run
NOTICE = "Loading Zephyr module(s) (Zephyr base): zephyr_default:dts\n"


class _Step:
    """Fakes for the workspace, the toolchain and the CMake run of Zephyr's dts step."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.workspace = tmp_path / "frameworks" / "zephyr-v4.5.0"
        self.python = tmp_path / "penvs" / "zephyr-v4.5.0" / "bin" / "python"
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.edtlib_bases: list[Path] = []
        self.installed: list[tuple[Path, str]] = []
        # What the run does: write this pickle, return this process
        self.edt: Any = {"nodes": 1}
        self.result = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        self.raises: Exception | None = None
        # Zephyr before 4.5 (NCS 3.4, silabs) writes no dts_bindings_used.txt
        self.writes_bindings = True
        self.monkeypatch = monkeypatch
        # The step's inputs, older than any run; a space, "#" or "$" in a path is
        # escaped in zephyr.dts.d
        self.empty_c = tmp_path / "misc" / "empty_file.c"
        self.dts = tmp_path / "boards dir" / f"{BOARD}.dts"
        self.dtsi = tmp_path / "soc #2 $x" / "soc.dtsi"
        self.binding = tmp_path / "bindings" / "st,stm32-uart.yaml"
        self.west_config = self.workspace / ".west" / "config"
        self.gen_edt = self.workspace / "zephyr" / "scripts" / "dts" / "gen_edt.py"
        # The board's main folder and a board extension's, in build_info.yml
        self.board_dirs = [self.dts.parent, tmp_path / "extension" / BOARD]
        self.board_ymls = [d / "board.yml" for d in self.board_dirs]
        self.revision = self.dts.parent / "revision.cmake"
        self.pre_dt_board = self.dts.parent / "pre_dt_board.cmake"
        # Sources named relative to the app folder in zephyr.dts.d
        self.relative_sources: list[str] = []
        inputs = (
            self.empty_c,
            self.dts,
            self.dtsi,
            self.binding,
            self.gen_edt,
            self.west_config,
            *self.board_ymls,
            self.revision,
            self.pre_dt_board,
        )
        for path in inputs:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
            touch(path, -1000)
        CORE.build_path = tmp_path / "build"
        CORE.config_path = tmp_path / "test.yaml"
        CORE.config = {CONF_ESPHOME: {CONF_ENVIRONMENT_VARIABLES: {}}}
        monkeypatch.setattr(
            "esphome.components.zephyr.zephyr_variant",
            lambda: SimpleNamespace(toolchain=TOOLCHAIN),
        )
        monkeypatch.setattr(
            dts_lookup, "build_workspace", lambda: (ZEPHYR_MAINLINE, "v4.5.0")
        )
        monkeypatch.setattr(
            dts_lookup, "get_build_paths", lambda *_: (self.python, self.workspace)
        )
        monkeypatch.setattr(dts_lookup, "install_toolchain", self._install)
        monkeypatch.setattr(
            "esphome.components.zephyr.framework.get_zephyr_base",
            lambda: self.workspace / "zephyr",
        )
        monkeypatch.setattr(dts_lookup, "_load_edtlib", self.edtlib_bases.append)
        monkeypatch.setattr(subprocess, "run", self._run)

    def _install(self, framework_path: Path, toolchain: str) -> Path:
        self.installed.append((framework_path, toolchain))
        return SDK

    def _run(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append((cmd, kwargs))
        if self.raises is not None:
            raise self.raises
        if self.edt is not None:
            out = Path(cmd[cmd.index("-B") + 1]) / "zephyr"
            out.mkdir(parents=True, exist_ok=True)
            data = self.edt if isinstance(self.edt, bytes) else pickle.dumps(self.edt)
            (out / "edt.pickle").write_bytes(data)
            dts, dtsi = (make_escape(p) for p in (self.dts, self.dtsi))
            # Zephyr appends EXTRA_DTC_OVERLAY_FILE after the board's files
            extra = [
                make_escape(Path(arg.split("=", 1)[1]))
                for arg in cmd
                if arg.startswith("-DEXTRA_DTC_OVERLAY_FILE=")
            ]
            deps = " \\\n ".join(
                [str(self.empty_c), dts, dtsi, *extra, *self.relative_sources]
            )
            (out / "zephyr.dts.d").write_text(f"empty_file.o: {deps}\n")
            if self.writes_bindings:
                (out / "dts_bindings_used.txt").write_text(f"{self.binding}\n")
            # CMake-style paths, as Zephyr writes them
            paths = "".join(f"\n     - '{d.as_posix()}'" for d in self.board_dirs)
            (out.parent / "build_info.yml").write_text(
                f"cmake:\n  board:\n    name: '{BOARD}'\n    path:{paths}\n"
            )
        return self.result


def make_escape(path: Path) -> str:
    """`path` as GCC writes it in a dependency file."""
    return str(path).replace(" ", "\\ ").replace("#", "\\#").replace("$", "$$")


def touch(path: Path, offset: float) -> None:
    """Set `path`'s time to now plus `offset` seconds."""
    when = time.time() + offset
    os.utime(path, (when, when))


@pytest.fixture
def step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Step]:
    CORE.data[KEY_ZEPHYR] = {
        KEY_BOARD_EDT_CACHE: {},
        KEY_BOARD_ROOT: None,
        KEY_SHIELDS: [],
        KEY_SHIELD_ROOT: None,
        KEY_SNIPPETS: [],
        KEY_SNIPPET_ROOT: None,
        KEY_APP_OVERLAY: None,
    }
    # The lookup sets the configured environment variables in os.environ
    with mock.patch.dict(os.environ):
        yield _Step(tmp_path, monkeypatch)


def test_get_edt_runs_zephyrs_dts_step(step: _Step) -> None:
    """package_helper runs the dts module as the build does, with the SDK's compiler."""
    assert get_edt(BOARD) == {"nodes": 1}

    build_dir = CORE.relative_build_path(".zephyr_dts")
    [(cmd, kwargs)] = step.calls
    assert cmd == [
        str(step.python.with_name(f"cmake{step.python.suffix}")),
        f"-DBOARD={BOARD}",
        f"-DWEST_PYTHON={step.python}",
        "-S",
        str(build_dir / "app"),
        "-B",
        str(build_dir),
        "-DMODULES=dts",
        "-P",
        str(step.workspace / "zephyr" / "cmake" / "package_helper.cmake"),
    ]
    assert (build_dir / "app" / "prj.conf").read_text() == ""
    assert kwargs["cwd"] == step.workspace
    assert kwargs["env"]["ZEPHYR_SDK_INSTALL_DIR"] == str(SDK)
    assert kwargs["env"]["ZEPHYR_TOOLCHAIN_VARIANT"] == "zephyr"
    assert kwargs["env"]["ZEPHYR_BASE"] == str(step.workspace / "zephyr")
    assert step.installed == [(step.workspace, TOOLCHAIN)]
    # Before unpickling: edt.pickle's classes come from the workspace's edtlib
    assert step.edtlib_bases == [step.workspace / "zephyr"]


def test_get_edt_reads_the_boards_extras(step: _Step, tmp_path: Path) -> None:
    """board_source:, shields:, snippets: and the user's app overlay reach the
    devicetree step as they reach the build, ahead of -P."""
    data = CORE.data[KEY_ZEPHYR]
    data[KEY_BOARD_ROOT] = tmp_path / "boards"
    data[KEY_SHIELDS] = ["a", "b"]
    data[KEY_SHIELD_ROOT] = tmp_path / "shields"
    data[KEY_SNIPPETS] = ["s1", "s2"]
    data[KEY_SNIPPET_ROOT] = tmp_path / "snippets"
    data[KEY_APP_OVERLAY] = '&uart0 { status = "okay"; };'

    get_edt(BOARD)

    overlay = CORE.relative_build_path(".zephyr_dts", "user_app.overlay")
    [(cmd, _)] = step.calls
    extras = cmd[cmd.index("-DMODULES=dts") + 1 : cmd.index("-P")]
    assert extras == [
        f"-DBOARD_ROOT={tmp_path / 'boards'};{tmp_path / 'shields'}",
        "-DSHIELD=a;b",
        f"-DSNIPPET_ROOT={tmp_path / 'snippets'}",
        "-DSNIPPET=s1;s2",
        f"-DEXTRA_DTC_OVERLAY_FILE={overlay}",
    ]
    assert overlay.read_text() == data[KEY_APP_OVERLAY]
    # Outside the app folder, where Zephyr would take it as app.overlay
    assert overlay.parent != CORE.relative_build_path(".zephyr_dts", "app")


def test_get_edt_shares_a_board_root_with_its_shield(
    step: _Step, tmp_path: Path
) -> None:
    CORE.data[KEY_ZEPHYR][KEY_BOARD_ROOT] = tmp_path / "boards"
    CORE.data[KEY_ZEPHYR][KEY_SHIELD_ROOT] = tmp_path / "boards"

    get_edt(BOARD)

    [(cmd, _)] = step.calls
    assert f"-DBOARD_ROOT={tmp_path / 'boards'}" in cmd


def test_get_edt_reruns_when_the_app_overlay_is_edited(step: _Step) -> None:
    CORE.data[KEY_ZEPHYR][KEY_APP_OVERLAY] = "/ { };"
    get_edt(BOARD)
    overlay = CORE.relative_build_path(".zephyr_dts", "user_app.overlay")
    touch(overlay, -500)
    # Unchanged text keeps the file's time, so the last run is reused
    _second_build()
    assert len(step.calls) == 1

    CORE.data[KEY_ZEPHYR][KEY_APP_OVERLAY] = "/ { chosen { }; };"
    _second_build()
    assert len(step.calls) == 2


def test_get_edt_with_a_relative_build_path(
    step: _Step, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CMake runs in the workspace, so it gets the build folder as an absolute path."""
    monkeypatch.chdir(tmp_path)
    CORE.build_path = Path("build")

    assert get_edt(BOARD) == {"nodes": 1}

    [(cmd, _)] = step.calls
    build_dir = tmp_path / "build" / ".zephyr_dts"
    assert cmd[cmd.index("-S") + 1] == str(build_dir / "app")
    assert cmd[cmd.index("-B") + 1] == str(build_dir)


def test_get_edt_uses_the_configured_environment(
    step: _Step, monkeypatch: pytest.MonkeyPatch
) -> None:
    """esphome.environment_variables reach the step before core sets them; as in the
    build, they win over the process environment and ESPHome's own variables win
    over them."""
    monkeypatch.setenv("EXTRA_DTC_OVERLAY_FILE", "process.overlay")
    _configured_env().update(
        EXTRA_DTC_OVERLAY_FILE="configured.overlay",
        ZEPHYR_TOOLCHAIN_VARIANT="gnuarmemb",
        PATH="configured-path",
    )

    get_edt(BOARD)

    [(_, kwargs)] = step.calls
    env = kwargs["env"]
    assert env["EXTRA_DTC_OVERLAY_FILE"] == "configured.overlay"
    assert env["ZEPHYR_TOOLCHAIN_VARIANT"] == "zephyr"
    assert env["PATH"] == os.pathsep.join((str(step.python.parent), "configured-path"))


def test_get_edt_is_read_once_per_board(step: _Step) -> None:
    first = get_edt(BOARD)
    assert get_edt(BOARD) is first
    get_edt("nucleo_c562re")
    assert [cmd[1] for cmd, _ in step.calls] == [
        f"-DBOARD={BOARD}",
        "-DBOARD=nucleo_c562re",
    ]


@pytest.mark.parametrize(
    ("stderr", "logged"),
    [
        (NOTICE + "unit address\n", "Zephyr's devicetree step: unit address"),
        (NOTICE, None),
    ],
)
def test_get_edt_logs_zephyrs_warnings_at_debug(
    step: _Step, caplog: pytest.LogCaptureFixture, stderr: str, logged: str | None
) -> None:
    """Zephyr's warnings, without its loading notice; nothing when only the notice."""
    step.result = subprocess.CompletedProcess([], 0, stdout="", stderr=stderr)
    with caplog.at_level(logging.DEBUG, logger=dts_lookup.__name__):
        get_edt(BOARD)
    messages = [
        r.getMessage()
        for r in caplog.records
        if r.name == dts_lookup.__name__
        and r.getMessage().startswith("Zephyr's devicetree step:")
    ]
    assert messages == ([logged] if logged else [])


def _timeout(step: _Step) -> None:
    step.raises = subprocess.TimeoutExpired("cmake", 120)


def _no_cmake(step: _Step) -> None:
    step.raises = FileNotFoundError("no cmake")


def _cmake_error(step: _Step) -> None:
    step.result = subprocess.CompletedProcess(
        [], 1, stdout="", stderr=NOTICE + "CMake Error: Invalid BOARD\n"
    )


def _silent_failure(step: _Step) -> None:
    step.edt = None
    step.result = subprocess.CompletedProcess([], 2, stdout="", stderr=NOTICE)


def _stdout_only_failure(step: _Step) -> None:
    """The end of stdout when stderr has only the notice."""
    stdout = "".join(f"line {i}\n" for i in range(1, 13))
    step.edt = None
    step.result = subprocess.CompletedProcess([], 1, stdout=stdout, stderr=NOTICE)


def _denied(method: str) -> Callable[[_Step], None]:
    """A build folder the user can't write to: Path.`method` fails."""

    def _setup(step: _Step) -> None:
        def _raise(*args: Any, **kwargs: Any) -> None:
            raise PermissionError("denied")

        step.monkeypatch.setattr(Path, method, _raise)

    return _setup


def _no_pickle(step: _Step) -> None:
    step.edt = None


def _broken_pickle(step: _Step) -> None:
    step.edt = b"not a pickle"


def _stale_pickle(step: _Step) -> None:
    """A run that writes no pickle leaves an earlier run's."""
    out = CORE.relative_build_path(".zephyr_dts") / "zephyr"
    out.mkdir(parents=True)
    (out / "edt.pickle").write_bytes(pickle.dumps({"nodes": "earlier board"}))
    step.edt = None


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (_timeout, "Zephyr's devicetree step timed out"),
        (_no_cmake, "can't run CMake: no cmake"),
        (_cmake_error, "CMake Error: Invalid BOARD"),
        (_silent_failure, "CMake exit code 2"),
        (_stdout_only_failure, "line 3\nline 4\n(.|\n)*line 12$"),
        pytest.param(
            _denied("unlink"), "can't prepare the run: denied", id="unlink_denied"
        ),
        pytest.param(
            _denied("mkdir"), "can't prepare the run: denied", id="mkdir_denied"
        ),
        pytest.param(
            _denied("touch"), "can't prepare the run: denied", id="touch_denied"
        ),
        (_no_pickle, "can't read .*edt.pickle: "),
        (_broken_pickle, "can't read .*edt.pickle: "),
        (_stale_pickle, "can't read .*edt.pickle: "),
    ],
)
def test_get_edt_failures(
    step: _Step, setup: Callable[[_Step], None], message: str
) -> None:
    setup(step)
    with pytest.raises(
        EsphomeError, match=f"Can't read the devicetree of board '{BOARD}': {message}"
    ):
        get_edt(BOARD)
    assert BOARD not in CORE.data[KEY_ZEPHYR][KEY_BOARD_EDT_CACHE]


def _second_build(board: str = BOARD) -> Any:
    """`board`'s devicetree in a new build: the per-build cache is empty."""
    CORE.data[KEY_ZEPHYR][KEY_BOARD_EDT_CACHE] = {}
    return get_edt(board)


def test_get_edt_reuses_the_last_run(step: _Step) -> None:
    """A new build with no input changed loads the last run's pickle without CMake."""
    get_edt(BOARD)
    step.edt = {"nodes": "not read"}
    assert _second_build() == {"nodes": 1}
    assert len(step.calls) == 1
    # Still loaded before unpickling
    assert step.edtlib_bases == [step.workspace / "zephyr"] * 2


@pytest.mark.parametrize("name", ["revision", "pre_dt_board"])
def test_get_edt_reuses_a_board_without_the_cmake_file(step: _Step, name: str) -> None:
    """Most boards have none; Zephyr then doesn't read it."""
    getattr(step, name).unlink()
    get_edt(BOARD)
    _second_build()
    assert len(step.calls) == 1


@pytest.mark.parametrize("name", ["revision", "pre_dt_board"])
def test_get_edt_reruns_when_the_cmake_file_is_added(
    step: _Step, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    path: Path = getattr(step, name)
    path.unlink()
    get_edt(BOARD)
    # Written before the last run, so only the input list shows it
    path.write_text("", encoding="utf-8")
    touch(path, -10)
    with caplog.at_level(logging.INFO, logger=dts_lookup.__name__):
        _second_build()
    assert len(step.calls) == 2
    assert re.search(
        f"input files added or gone: .*{path.name}$", caplog.text, re.MULTILINE
    )


def _relative_source(step: _Step) -> Path:
    """Zephyr's preprocessor runs in the app folder, so a relative path in
    zephyr.dts.d is relative to it."""
    overlay = CORE.relative_build_path(".zephyr_dts") / "app" / "my.overlay"
    step.relative_sources = [overlay.name]
    return overlay


def _board_aliases(relative: bool) -> Callable[[_Step], Path]:
    """Zephyr includes the ZEPHYR_BOARD_ALIASES file to pick the board; a relative
    one from the workspace, where CMake runs."""

    def _setup(step: _Step) -> Path:
        aliases = step.workspace / "aliases.cmake"
        step.monkeypatch.setenv(
            "ZEPHYR_BOARD_ALIASES", aliases.name if relative else str(aliases)
        )
        return aliases

    return _setup


@pytest.mark.parametrize(
    "setup",
    [_relative_source, _board_aliases(False), _board_aliases(True)],
    ids=["relative_source", "board_aliases", "relative_board_aliases"],
)
def test_get_edt_watches_each_input_from_its_folder(
    step: _Step,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[_Step], Path],
) -> None:
    """The file is found from the right folder, not ESPHome's working folder: the
    next build reuses the run, and one after a change to the file reruns it."""
    path = setup(step)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    touch(path, -1000)
    monkeypatch.chdir(tmp_path)
    get_edt(BOARD)
    _second_build()
    assert len(step.calls) == 1
    touch(path, 10)
    _second_build()
    assert len(step.calls) == 2


def _out_dir() -> Path:
    return CORE.relative_build_path(".zephyr_dts") / "zephyr"


def _build_info() -> Path:
    return CORE.relative_build_path(".zephyr_dts") / "build_info.yml"


def _args_file() -> Path:
    return CORE.relative_build_path(".zephyr_dts") / "esphome_dts_args.json"


def _configured_env() -> dict[str, str]:
    return CORE.config[CONF_ESPHOME][CONF_ENVIRONMENT_VARIABLES]


def _edit_args(**changes: Any) -> None:
    args = json.loads(_args_file().read_text())
    _args_file().write_text(json.dumps(args | changes))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            lambda s: touch(s.dts, 10),
            re.escape(str(Path("boards dir") / f"{BOARD}.dts")) + " changed",
        ),
        (lambda s: touch(s.dtsi, 10), "soc.dtsi changed"),
        (lambda s: touch(s.binding, 10), "st,stm32-uart.yaml changed"),
        (lambda s: touch(s.gen_edt, 10), "gen_edt.py changed"),
        # The board's default revision, and so its overlay files
        (
            lambda s: touch(s.board_ymls[0], 10),
            re.escape(str(Path("boards dir") / "board.yml")) + " changed",
        ),
        (
            lambda s: touch(s.board_ymls[1], 10),
            re.escape(str(Path("extension") / BOARD / "board.yml")) + " changed",
        ),
        (lambda s: touch(s.revision, 10), "revision.cmake changed"),
        # Zephyr then picks another revision; a gone file has no time to compare
        (
            lambda s: s.revision.unlink(),
            "input files added or gone: .*revision.cmake$",
        ),
        # Included before the dts module, so its flags and overlays count
        (lambda s: touch(s.pre_dt_board, 10), "pre_dt_board.cmake changed"),
        (
            lambda s: s.pre_dt_board.unlink(),
            "input files added or gone: .*pre_dt_board.cmake$",
        ),
        # A project was fetched
        (
            lambda s: touch(s.west_config, 10),
            re.escape(str(Path(".west") / "config")) + " changed",
        ),
        (lambda s: s.dtsi.unlink(), "can't check .*soc.dtsi: "),
        (lambda s: _args_file().unlink(), "no finished earlier run$"),
        (
            lambda s: _args_file().write_text("{"),
            "can't read .*esphome_dts_args.json: Expecting",
        ),
        # Another version's fields
        (
            lambda s: _args_file().write_text('{"cmd": []}'),
            "esphome_dts_args.json has unexpected contents$",
        ),
        (
            lambda s: _args_file().write_text("[]"),
            "esphome_dts_args.json has unexpected contents$",
        ),
        (
            lambda s: _edit_args(inputs=5),
            "esphome_dts_args.json has unexpected contents$",
        ),
        (
            lambda s: _edit_args(inputs=[5]),
            "esphome_dts_args.json has unexpected contents$",
        ),
        (lambda s: _edit_args(cmd=[]), "the board or CMake arguments changed$"),
        (
            lambda s: s.monkeypatch.setenv("EXTRA_DTC_OVERLAY_FILE", "b.overlay"),
            "the environment changed$",
        ),
        (
            lambda s: _configured_env().update(EXTRA_DTC_OVERLAY_FILE="b.overlay"),
            "the environment changed$",
        ),
        (
            lambda s: (_out_dir() / "edt.pickle").unlink(),
            "the last run's output is incomplete: .*edt.pickle",
        ),
        (
            lambda s: (_out_dir() / "zephyr.dts.d").unlink(),
            "the last run's output is incomplete: .*zephyr.dts.d",
        ),
        (
            lambda s: (_out_dir() / "zephyr.dts.d").write_text("garbage\n"),
            "the last run's output is incomplete: zephyr.dts.d lists no sources$",
        ),
        (
            lambda s: (_out_dir() / "dts_bindings_used.txt").unlink(),
            "input files added or gone: .*st,stm32-uart.yaml$",
        ),
        (
            lambda s: _build_info().unlink(),
            "the last run's output is incomplete: .*build_info.yml",
        ),
        (
            lambda s: _build_info().write_text("cmake: {}\n"),
            "build_info.yml lists no board folder: KeyError",
        ),
        (
            lambda s: _build_info().write_text("cmake:\n  board:\n    path: []\n"),
            "build_info.yml lists no board folder$",
        ),
        (
            lambda s: _build_info().write_text("cmake:\n  board:\n    path: [1]\n"),
            "build_info.yml lists no board folder$",
        ),
        (
            lambda s: _build_info().write_text(""),
            "build_info.yml lists no board folder: TypeError",
        ),
        (
            lambda s: _build_info().write_text("[1"),
            "build_info.yml lists no board folder: ParserError",
        ),
        (
            lambda s: (_out_dir() / "edt.pickle").write_bytes(b"not a pickle"),
            "can't read .*edt.pickle: ",
        ),
        # Corrupt in a way that raises TypeError, not UnpicklingError
        (
            lambda s: (_out_dir() / "edt.pickle").write_bytes(b"}]]s."),
            "can't read .*edt.pickle: .*'list'",
        ),
    ],
)
def test_get_edt_reruns_when_an_input_changed(
    step: _Step,
    caplog: pytest.LogCaptureFixture,
    change: Callable[[_Step], None],
    reason: str,
) -> None:
    get_edt(BOARD)
    change(step)
    step.edt = {"nodes": 2}
    with caplog.at_level(logging.INFO, logger=dts_lookup.__name__):
        assert _second_build() == {"nodes": 2}
    assert len(step.calls) == 2
    assert any(
        r.levelno == logging.INFO
        and re.search(
            f"^Reading the devicetree of board {BOARD}: .*{reason}", r.getMessage()
        )
        for r in caplog.records
    )


def test_get_edt_reruns_for_another_board(step: _Step) -> None:
    """The rerun's arguments are saved, so the build after it reuses it."""
    get_edt(BOARD)
    _second_build("nucleo_c562re")
    _second_build("nucleo_c562re")
    assert [cmd[1] for cmd, _ in step.calls] == [
        f"-DBOARD={BOARD}",
        "-DBOARD=nucleo_c562re",
    ]


def test_get_edt_reuses_a_run_without_the_bindings_list(
    step: _Step, caplog: pytest.LogCaptureFixture
) -> None:
    step.writes_bindings = False
    get_edt(BOARD)
    _second_build()
    assert len(step.calls) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_get_edt_drops_the_bindings_list_of_an_earlier_run(step: _Step) -> None:
    """A run on an SDK that writes none doesn't take the list an earlier one left."""
    get_edt(BOARD)
    step.writes_bindings = False
    _second_build("nucleo_c562re")
    assert str(step.binding) not in _args_file().read_text()
    _second_build("nucleo_c562re")
    assert len(step.calls) == 2


@pytest.mark.parametrize(
    "name",
    [
        "PWD",
        "OLDPWD",
        "HOSTNAME",
        "SHLVL",
        "_",
        "SSH_CONNECTION",
        "VSCODE_IPC_HOOK_CLI",
        "WSL_INTEROP",
        "TERM_SESSION_ID",
        "WT_SESSION",
        "EFC_1404_1592913036",
    ],
)
def test_get_edt_reuses_across_sessions(
    step: _Step, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Session variables Zephyr doesn't read don't cause a rerun."""
    monkeypatch.setenv(name, "first session")
    get_edt(BOARD)
    monkeypatch.setenv(name, "second session")
    _second_build()
    assert len(step.calls) == 1


def test_get_edt_saves_no_environment_values(
    step: _Step, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a hash of the environment is written; it may hold secrets."""
    monkeypatch.setenv("SOME_TOKEN", "secret-value")
    get_edt(BOARD)
    assert "secret-value" not in _args_file().read_text()


def test_get_edt_failed_run_leaves_nothing_to_reuse(step: _Step) -> None:
    """A run that fails after Zephyr wrote edt.pickle; the next build runs again."""
    get_edt(BOARD)
    touch(step.dts, 10)
    _cmake_error(step)
    with pytest.raises(EsphomeError, match="Invalid BOARD"):
        _second_build()
    assert not _args_file().exists()
    assert (_out_dir() / "edt.pickle").exists()

    step.result = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    _second_build()
    assert len(step.calls) == 3


def test_get_edt_when_the_run_args_cant_be_saved(
    step: _Step, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The devicetree is still returned; only the next build pays a rerun."""

    def _fail(path: Path, text: str) -> None:
        raise EsphomeError(f"Could not write file at {path}") from OSError("disk full")

    monkeypatch.setattr(dts_lookup, "write_file", _fail)
    assert get_edt(BOARD) == {"nodes": 1}
    assert "disk full); the next build reads the devicetree again" in caplog.text
    _second_build()
    assert len(step.calls) == 2


def test_get_edt_when_the_input_files_cant_be_listed(
    step: _Step, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The devicetree is still returned; only the next build pays a rerun."""

    def _fail(out_dir: Path, app_dir: Path) -> list[Path]:
        raise ValueError("zephyr.dts.d lists no sources")

    monkeypatch.setattr(dts_lookup, "_input_files", _fail)
    assert get_edt(BOARD) == {"nodes": 1}
    assert not _args_file().exists()
    assert (
        "Can't list the devicetree step's input files (zephyr.dts.d lists no "
        "sources); the next build reads the devicetree again"
    ) in caplog.text


def test_get_edt_without_a_variant() -> None:
    CORE.data[KEY_ZEPHYR] = {}
    with pytest.raises(EsphomeError, match="This build has no Zephyr variant"):
        get_edt(BOARD)


def _edtlib_src(base: Path) -> Path:
    src = base / "scripts" / "dts" / "python-devicetree" / "src"
    src.mkdir(parents=True)
    return src


def test_load_edtlib_imports_the_workspace_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _edtlib_src(tmp_path)
    (src / "devicetree").mkdir()
    (src / "devicetree" / "__init__.py").write_text("")
    (src / "devicetree" / "edtlib.py").write_text(f"WHERE = {str(src)!r}\n")
    # Copies, so another workspace's loaded copy is dropped and the test leaves none
    monkeypatch.setattr(
        sys, "modules", {**sys.modules, "devicetree": ModuleType("devicetree")}
    )
    monkeypatch.setattr(sys, "path", list(sys.path))

    assert str(src) == _load_edtlib(tmp_path).WHERE
    assert str(src.resolve()) not in sys.path


def test_load_edtlib_with_a_broken_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _edtlib_src(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "modules", dict(sys.modules))
    with pytest.raises(_DtsReadError, match="can't load edtlib from .*: "):
        _load_edtlib(tmp_path)


def test_load_edtlib_without_the_workspace_copy(tmp_path: Path) -> None:
    with pytest.raises(_DtsReadError, match="has no devicetree library"):
        _load_edtlib(tmp_path)


def test_cached_for_board_builds_once_per_board_and_name() -> None:
    CORE.data[KEY_ZEPHYR] = {}
    built: list[tuple[str, Hashable]] = []

    def lookup(board: str, name: Hashable, value: object) -> object:
        def build() -> object:
            built.append((board, name))
            return value

        return _cached_for_board(board, name, build, None)

    for _ in range(2):
        assert lookup(BOARD, "a", [1]) == [1]
        # A different name or board is a different lookup
        assert lookup(BOARD, ("b", "x"), [2]) == [2]
        assert lookup("other_board", "a", [3]) == [3]
        # None is a result too
        assert lookup(BOARD, "none", None) is None
    assert built == [
        (BOARD, "a"),
        (BOARD, ("b", "x")),
        ("other_board", "a"),
        (BOARD, "none"),
    ]


def test_cached_for_board_keeps_nothing_when_build_raises() -> None:
    CORE.data[KEY_ZEPHYR] = {}

    def build() -> object:
        raise EsphomeError("no devicetree")

    with pytest.raises(EsphomeError, match="no devicetree"):
        _cached_for_board(BOARD, "a", build, None)
    assert CORE.data[KEY_ZEPHYR][KEY_BOARD_LOOKUP_CACHE] == {}


@pytest.fixture
def board_edt(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeEdt]:
    """Give every board the devicetree passed in."""

    def _set(
        nodes: list[FakeNode], chosen_nodes: dict[str, FakeNode] | None = None
    ) -> FakeEdt:
        CORE.data[KEY_ZEPHYR] = {}
        edt = FakeEdt(nodes, chosen_nodes or {})
        monkeypatch.setattr(dts_lookup, "get_edt", lambda board: edt)
        return edt

    return _set


def _uart(label: str, status: str = "okay") -> FakeNode:
    return FakeNode([label], ["uart"], status)


def test_bus_node_labels_enabled_first(board_edt: Callable[..., FakeEdt]) -> None:
    board_edt(
        [
            _uart("usart3", "disabled"),
            _uart("usart10"),
            _uart("usart2"),
            _uart("lpuart1"),
            _uart("usart10", "disabled"),
            _uart("usart1", "disabled"),
            # Another bus
            FakeNode(["i2c1"], ["i2c"]),
        ]
    )
    # Numbers compare as numbers: usart2 before usart10
    assert _bus_node_labels(BOARD, "uart") == [
        "lpuart1",
        "usart2",
        "usart10",
        "usart1",
        "usart3",
    ]
    assert _bus_node_labels(BOARD, "i2c") == ["i2c1"]


@pytest.mark.parametrize(
    ("chosen_as", "listed"),
    [
        ((), "/soc/serial@40004800"),
        (("zephyr,console",), "/soc/serial@40004800 (zephyr,console)"),
        # Every name a node is chosen as
        (
            ("zephyr,console", "zephyr,shell-uart"),
            "/soc/serial@40004800 (zephyr,console, zephyr,shell-uart)",
        ),
    ],
)
def test_bus_nodes_without_a_label_warn_once(
    board_edt: Callable[..., FakeEdt],
    caplog: pytest.LogCaptureFixture,
    chosen_as: tuple[str, ...],
    listed: str,
) -> None:
    chosen = FakeNode([], ["uart"], path="/soc/serial@40004800")
    edt = board_edt(
        [
            _uart("usart1"),
            FakeNode([], ["uart"]),
            chosen,
            # Another bus: not listed
            FakeNode([], ["i2c"], path="/soc/i2c@40005400"),
        ],
        dict.fromkeys(chosen_as, chosen),
    )
    for _ in range(2):
        assert _bus_node_labels(BOARD, "uart") == ["usart1"]
    message = "ESPHome can't use these uart nodes, which have no label"
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        f"Board '{BOARD}': {message}: /soc/serial@40004400, {listed}"
    ]
    assert edt.scans == 1


def _rng(label: str, status: str = "okay") -> FakeNode:
    return FakeNode([label], [], status=status, compats=["st,stm32-rng"])


@pytest.mark.parametrize(
    ("nodes", "compat", "expected"),
    [
        # The SoC file ships it disabled; the variant enables it
        ([FakeNode(["usart1"], []), _rng("rng", "disabled")], "st,stm32-rng", "rng"),
        ([_rng("rng")], "st,stm32-rng", "rng"),
        # A matching node without a label can't be referenced
        (
            [FakeNode([], [], compats=["st,stm32-rng"]), _rng("rng2")],
            "st,stm32-rng",
            "rng2",
        ),
        ([FakeNode(["usart1"], [])], "st,stm32-rng", None),
        # Another vendor's compatible
        (
            [_rng("rng"), FakeNode(["trng"], [], compats=["nxp,els-trng"])],
            "nxp,els-trng",
            "trng",
        ),
    ],
)
def test_rng_node_label(
    board_edt: Callable[..., FakeEdt],
    nodes: list[FakeNode],
    compat: str,
    expected: str | None,
) -> None:
    edt = board_edt(nodes)
    # Read once per board and compatible
    for _ in range(2):
        assert get_rng_node_label("nucleo_c5a3zg", compat) == expected
    assert edt.scans == 1


@pytest.mark.parametrize(
    ("entropy", "expected"),
    [
        # Zephyr's own choice, whatever its compatible
        (FakeNode(["trng"], [], compats=["nxp,els-trng"]), "trng"),
        # One without a label can't be referenced: the compatible's node
        (FakeNode([], [], compats=["st,stm32-rng"]), "rng"),
    ],
)
def test_rng_node_label_from_zephyr_entropy(
    board_edt: Callable[..., FakeEdt], entropy: FakeNode, expected: str
) -> None:
    edt = board_edt([entropy, _rng("rng")], {"zephyr,entropy": entropy})
    assert get_rng_node_label("nucleo_c5a3zg", "st,stm32-rng") == expected
    # The chosen node is read once too
    edt.chosen_nodes = {}
    assert get_rng_node_label("nucleo_c5a3zg", "st,stm32-rng") == expected


_WDT_BINDING: str = "/zephyr/dts/bindings/watchdog/st,stm32-window-watchdog.yaml"


@pytest.mark.parametrize(
    ("nodes", "expected"),
    [
        # The board already aliases watchdog0 to an enabled node
        ([FakeNode(["wdt0"], [], aliases=["watchdog0"])], ("wdt0", True)),
        ([FakeNode([], [], aliases=["watchdog0"])], (None, True)),
        # STM32 shape: a watchdog node exists, found by its binding, but nothing
        # aliases it
        (
            [
                FakeNode(
                    ["uart0"], [], binding_path="/zephyr/dts/bindings/serial/x.yaml"
                ),
                FakeNode([], [], binding_path=_WDT_BINDING),
                FakeNode(["wwdg"], [], status="disabled", binding_path=_WDT_BINDING),
            ],
            ("wwdg", False),
        ),
        # An alias on a disabled node doesn't count as working
        (
            [
                FakeNode(
                    ["wwdg"],
                    [],
                    status="disabled",
                    aliases=["watchdog0"],
                    binding_path=_WDT_BINDING,
                )
            ],
            ("wwdg", False),
        ),
        # The board's alias wins over a guess even when its node is disabled
        (
            [
                FakeNode(["wdt30"], [], status="disabled", binding_path=_WDT_BINDING),
                FakeNode(
                    ["wdt31"],
                    [],
                    status="disabled",
                    aliases=["watchdog0"],
                    binding_path=_WDT_BINDING,
                ),
            ],
            ("wdt31", False),
        ),
        # Without an alias, an enabled watchdog before a disabled one listed first
        (
            [
                FakeNode(["wwdg"], [], status="disabled", binding_path=_WDT_BINDING),
                FakeNode(["iwdg"], [], binding_path=_WDT_BINDING),
            ],
            ("iwdg", False),
        ),
        ([FakeNode(["uart0"], [])], (None, False)),
    ],
)
def test_watchdog_node_label(
    board_edt: Callable[..., FakeEdt],
    nodes: list[FakeNode],
    expected: tuple[str | None, bool],
) -> None:
    edt = board_edt(nodes)
    assert get_watchdog_node_label("nucleo_c5a3zg") == expected
    scans = edt.scans
    # Read once per board
    assert get_watchdog_node_label("nucleo_c5a3zg") == expected
    assert edt.scans == scans


@pytest.mark.parametrize(
    ("others", "expected", "instead"),
    [
        ([FakeNode(["iwdg"], [], binding_path=_WDT_BINDING)], "iwdg", "iwdg"),
        ([], None, "no watchdog"),
    ],
)
def test_watchdog_node_label_unlabeled_alias(
    board_edt: Callable[..., FakeEdt],
    caplog: pytest.LogCaptureFixture,
    others: list[FakeNode],
    expected: str | None,
    instead: str,
) -> None:
    """A disabled aliased node without a label can't be enabled: the guess, with a warning."""
    aliased = FakeNode(
        [],
        [],
        status="disabled",
        aliases=["watchdog0"],
        binding_path=_WDT_BINDING,
        path="/soc/watchdog@40003000",
    )
    board_edt([aliased, *others])
    with caplog.at_level(logging.WARNING, logger=dts_lookup.__name__):
        # Warns once however often it is asked
        for _ in range(2):
            assert get_watchdog_node_label("nucleo_c5a3zg") == (expected, False)
    message = (
        "Board 'nucleo_c5a3zg': its watchdog0 alias names /soc/watchdog@40003000, "
        f"which is disabled and has no label to enable it by; using {instead} instead"
    )
    assert [r.getMessage() for r in caplog.records] == [message]


def _console(node: FakeNode | None) -> dict[str, FakeNode]:
    return {} if node is None else {"zephyr,console": node}


@pytest.mark.parametrize(
    ("console", "expected"),
    [(_uart("usart2"), "usart2"), (FakeNode([], []), None), (None, None)],
)
def test_console_uart_label(
    board_edt: Callable[..., FakeEdt],
    console: FakeNode | None,
    expected: str | None,
) -> None:
    board_edt([], _console(console))
    assert get_console_uart_label("nucleo_c5a3zg") == expected


@pytest.mark.parametrize(
    ("console", "labels"),
    [
        # UART0 is the console whatever its name
        (_uart("usart2"), ["usart2", "lpuart1", "usart1"]),
        # No console, or one without a label: every UART from UART0
        (None, ["lpuart1", "usart2", "usart1"]),
        (FakeNode([], []), ["lpuart1", "usart2", "usart1"]),
    ],
)
def test_resolve_uart_node_label(
    board_edt: Callable[..., FakeEdt], console: FakeNode | None, labels: list[str]
) -> None:
    """After the console, the UARTs by label, enabled ones first."""
    edt = board_edt(
        [_uart("usart1", "disabled"), _uart("usart2"), _uart("lpuart1")],
        _console(console),
    )
    for _ in range(2):
        assert [
            resolve_uart_node_label("nucleo_c5a3zg", f"UART{i}") for i in range(3)
        ] == labels
    # The UART map is worked out once
    assert edt.scans == 1


def test_resolve_uart_node_label_rejects_a_missing_uart(
    board_edt: Callable[..., FakeEdt],
) -> None:
    console = _uart("usart2")
    board_edt([console, _uart("lpuart1")], _console(console))
    with pytest.raises(
        EsphomeError,
        match=r"no 'UART2': its devicetree has 2 UART\(s\): UART0=usart2, UART1=lpuart1$",
    ):
        resolve_uart_node_label("nucleo_c5a3zg", "UART2")


def test_resolve_uart_node_label_on_a_board_without_uarts(
    board_edt: Callable[..., FakeEdt],
) -> None:
    board_edt([])
    with pytest.raises(EsphomeError, match=r"0 UART\(s\): none$"):
        resolve_uart_node_label("nucleo_c5a3zg", "UART0")


# ---------------------------------------------------------------------------
# Aligned's lookups
# ---------------------------------------------------------------------------


def _bundled_zephyr_base(tmp_path: Path) -> Path:
    """A zephyr/ folder with an (empty) devicetree library folder."""
    base = tmp_path / "zephyr"
    (base / "scripts" / "dts" / "python-devicetree" / "src").mkdir(parents=True)
    return base


def test_load_edtlib_reports_a_broken_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zephyr_base = _bundled_zephyr_base(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "modules", {**sys.modules, "devicetree": None})
    with pytest.raises(dts_lookup._DtsReadError, match="can't load edtlib from .*: "):
        dts_lookup._load_edtlib(zephyr_base)


def test_resolve_zephyr_bus_returns_explicit_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_empty_devicetree(monkeypatch)
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    assert (
        resolve_zephyr_bus(
            "i2c", "some_board", override_key="dts_node_override", override="i2c99"
        )
        == "i2c99"
    )


def test_resolve_zephyr_bus_raises_when_nothing_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_empty_devicetree(monkeypatch)
    # resolve_zephyr_bus() raises EsphomeError, not cv.Invalid -- it runs from
    # to_code(), not CONFIG_SCHEMA, where only cv.Invalid is caught/formatted.
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    with pytest.raises(EsphomeError, match="Cannot determine I2C bus label"):
        resolve_zephyr_bus("i2c", "unknown_board", override_key="dts_node_override")


def test_resolve_zephyr_bus_error_hint_uses_caller_supplied_override_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_empty_devicetree(monkeypatch)
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    with pytest.raises(EsphomeError, match="interface: spi0"):
        resolve_zephyr_bus("spi", "unknown_board", override_key="interface")


@pytest.fixture
def fake_zephyr_base(tmp_path: Path) -> Path:
    """Build a minimal boards/ tree mimicking HWMv2 layout, including a board
    with two qualifier-suffixed .dts files (like esp32c6_devkitc's hpcore/lpcore)
    to exercise the qualifier-disambiguation fix in _find_board_yaml, and a board
    whose qualified filenames repeat the <soc> segment (like rpi_pico's plain/
    w/mcuboot family and nRF54L15's multi-die DK) to exercise
    _find_qualified_file's <board>_<soc>_<qualifier> match.
    """
    boards = tmp_path / "boards"
    single = boards / "espressif" / "esp32h2_devkitm"
    single.mkdir(parents=True)
    (single / "esp32h2_devkitm.dts").write_text("/ { };")

    dual = boards / "espressif" / "esp32c6_devkitc"
    dual.mkdir(parents=True)
    (dual / "esp32c6_devkitc_lpcore.dts").write_text("/* lpcore */")
    (dual / "esp32c6_devkitc_hpcore.dts").write_text("/* hpcore */")

    # Real upstream filenames (raspberrypi/rpi_pico) -- soc "rp2040" repeats in the
    # qualified variants' filenames, but not the plain board's.
    rpi_pico = boards / "raspberrypi" / "rpi_pico"
    rpi_pico.mkdir(parents=True)
    (rpi_pico / "rpi_pico.dts").write_text("/* plain */")
    (rpi_pico / "rpi_pico_rp2040_mcuboot.dts").write_text("/* mcuboot */")
    (rpi_pico / "rpi_pico_rp2040_w.dts").write_text("/* w */")
    (rpi_pico / "rpi_pico_rp2040_w_mcuboot.dts").write_text("/* w mcuboot */")

    # Real upstream filenames (nordic/nrf54l15dk) -- many adjacent qualified
    # variants sharing a prefix, to make sure disambiguation doesn't false-match
    # a neighbor (e.g. nrf54l15dk_nrf54l15_cpuapp vs. _cpuapp_ns/_cpuflpr).
    nrf54l15dk = boards / "nordic" / "nrf54l15dk"
    nrf54l15dk.mkdir(parents=True)
    for suffix in (
        "nrf54l05_cpuapp",
        "nrf54l05_cpuflpr",
        "nrf54l10_cpuapp",
        "nrf54l10_cpuapp_ns",
        "nrf54l10_cpuflpr",
        "nrf54l15_cpuapp",
        "nrf54l15_cpuapp_ns",
        "nrf54l15_cpuflpr",
        "nrf54l15_cpuflpr_xip",
    ):
        (nrf54l15dk / f"nrf54l15dk_{suffix}.dts").write_text(f"/* {suffix} */")

    # Real upstream filenames (adafruit/feather_nrf52840) -- board.yml nests a
    # "uf2" variant under the "sense" variant, giving a 4-segment identifier
    # (board/soc/sense/uf2) whose filename doubles the soc AND both variant levels.
    feather = boards / "adafruit" / "feather_nrf52840"
    feather.mkdir(parents=True)
    (feather / "adafruit_feather_nrf52840.dts").write_text("/* plain */")
    (feather / "adafruit_feather_nrf52840_nrf52840_uf2.dts").write_text("/* uf2 */")
    (feather / "adafruit_feather_nrf52840_nrf52840_sense.dts").write_text("/* sense */")
    (feather / "adafruit_feather_nrf52840_nrf52840_sense_uf2.dts").write_text(
        "/* sense uf2 */"
    )

    # Real upstream filenames (raspberrypi/rpi_pico2) -- board.yml's `cpucluster:`
    # attribute inserts its own path segment ("m33"), on top of the variant
    # nesting, giving a 5-segment identifier (board/soc/cpucluster/variant/
    # subvariant) for rp2350a/m33/w/mcuboot.
    rpi_pico2 = boards / "raspberrypi" / "rpi_pico2"
    rpi_pico2.mkdir(parents=True)
    (rpi_pico2 / "rpi_pico2_rp2350a_m33.dts").write_text("/* m33 */")
    (rpi_pico2 / "rpi_pico2_rp2350a_m33_mcuboot.dts").write_text("/* m33 mcuboot */")
    (rpi_pico2 / "rpi_pico2_rp2350a_m33_w.dts").write_text("/* m33 w */")
    (rpi_pico2 / "rpi_pico2_rp2350a_m33_w_mcuboot.dts").write_text(
        "/* m33 w mcuboot */"
    )

    return tmp_path


def test_find_board_yaml_two_part_board_string(fake_zephyr_base: Path) -> None:
    board_dir = fake_zephyr_base / "boards" / "espressif" / "esp32h2_devkitm"
    (board_dir / "esp32h2_devkitm.yaml").write_text("supported:\n  - uart\n")
    result = _find_board_yaml(board_dir, "esp32h2_devkitm/esp32h2")
    assert result == board_dir / "esp32h2_devkitm.yaml"


def test_find_board_yaml_picks_correct_qualifier(fake_zephyr_base: Path) -> None:
    board_dir = fake_zephyr_base / "boards" / "espressif" / "esp32c6_devkitc"
    (board_dir / "esp32c6_devkitc_hpcore.yaml").write_text("supported:\n  - spi\n")
    (board_dir / "esp32c6_devkitc_lpcore.yaml").write_text("supported:\n  - uart\n")
    result = _find_board_yaml(board_dir, "esp32c6_devkitc/esp32c6/hpcore")
    assert result == board_dir / "esp32c6_devkitc_hpcore.yaml"


def test_find_board_yaml_doubled_soc_segment_picks_qualified_variant(
    fake_zephyr_base: Path,
) -> None:
    """Same regression as the .dts case, for the .yaml sibling file."""
    board_dir = fake_zephyr_base / "boards" / "raspberrypi" / "rpi_pico"
    (board_dir / "rpi_pico.yaml").write_text("supported:\n  - uart\n")
    (board_dir / "rpi_pico_rp2040_mcuboot.yaml").write_text("supported:\n  - flash\n")
    result = _find_board_yaml(board_dir, "rpi_pico/rp2040/mcuboot")
    assert result == board_dir / "rpi_pico_rp2040_mcuboot.yaml"


def _board_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board_dir: Path
) -> None:
    """The board folder the devicetree step names in build_info.yml."""
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    CORE.build_path = tmp_path / "build"
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: None)
    build_info = _build_info()
    build_info.parent.mkdir(parents=True, exist_ok=True)
    build_info.write_text(
        f"cmake:\n  board:\n    path:\n     - '{board_dir.as_posix()}'\n"
    )


def test_get_board_yaml_supported_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boards = tmp_path / "boards" / "espressif" / "esp32h2_devkitm"
    boards.mkdir(parents=True)
    (boards / "esp32h2_devkitm.yaml").write_text(
        "identifier: esp32h2_devkitm/esp32h2\nsupported:\n  - uart\n  - i2c\n  - adc\n"
    )
    _board_folder(tmp_path, monkeypatch, boards)
    assert get_board_yaml_supported("esp32h2_devkitm/esp32h2") == ["adc", "i2c", "uart"]


def test_get_board_yaml_supported_is_empty_for_malformed_yaml(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boards = tmp_path / "boards" / "espressif" / "esp32h2_devkitm"
    boards.mkdir(parents=True)
    (boards / "esp32h2_devkitm.yaml").write_text("not: valid: yaml: at: all:")
    _board_folder(tmp_path, monkeypatch, boards)
    assert get_board_yaml_supported("esp32h2_devkitm/esp32h2") == []


def test_get_board_yaml_supported_is_empty_without_a_supported_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boards = tmp_path / "boards" / "espressif" / "esp32h2_devkitm"
    boards.mkdir(parents=True)
    (boards / "esp32h2_devkitm.yaml").write_text("identifier: esp32h2_devkitm\n")
    _board_folder(tmp_path, monkeypatch, boards)
    assert get_board_yaml_supported("esp32h2_devkitm/esp32h2") == []


def test_get_board_yaml_supported_is_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boards = tmp_path / "boards" / "espressif" / "esp32h2_devkitm"
    boards.mkdir(parents=True)
    yaml_file = boards / "esp32h2_devkitm.yaml"
    yaml_file.write_text("supported:\n  - uart\n")
    _board_folder(tmp_path, monkeypatch, boards)

    assert get_board_yaml_supported("esp32h2_devkitm/esp32h2") == ["uart"]
    yaml_file.unlink()
    # Cached, so removing the file afterward must not change the (cached) result.
    assert get_board_yaml_supported("esp32h2_devkitm/esp32h2") == ["uart"]


def test_get_i2c_controller_labels_returns_enabled_then_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [
        FakeNode(labels=["i2c0"], buses=["i2c"], status="disabled"),
        FakeNode(labels=["i2c1"], buses=["i2c"], status="okay"),
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_i2c_controller_labels("some_board") == ["i2c1", "i2c0"]


def test_get_spi_controller_labels_returns_enabled_then_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [
        FakeNode(labels=["spi0"], buses=["spi"], status="disabled"),
        FakeNode(labels=["spi1"], buses=["spi"], status="okay"),
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_spi_controller_labels("some_board") == ["spi1", "spi0"]


def test_get_uart_controller_labels_returns_disabled_when_none_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [
        FakeNode(labels=["uart0"], buses=["uart"], status="disabled"),
        FakeNode(labels=["uart1"], buses=["uart"], status="disabled"),
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_uart_controller_labels("some_board") == ["uart0", "uart1"]


def test_get_uart_controller_labels_compares_numbers_as_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [
        FakeNode(labels=["usart10"], buses=["uart"], status="okay"),
        FakeNode(labels=["usart2"], buses=["uart"], status="okay"),
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_uart_controller_labels("some_board") == ["usart2", "usart10"]


def test_has_pinctrl_configured_true_on_node_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["uart0"], pinctrls=[object()])]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert has_pinctrl_configured("some_board", "uart0") is True


def test_has_pinctrl_configured_true_on_ancestor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Renesas RA shape: pinctrl-0 lives on the sci<N> parent, not the uart<N>
    # child label a numbered port resolves to.
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    sci2 = FakeNode(labels=["sci2"], pinctrls=[object()])
    uart2 = FakeNode(labels=["uart2"], parent=sci2)
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([sci2, uart2]))
    assert has_pinctrl_configured("some_board", "uart2") is True


def test_has_pinctrl_configured_false_when_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["uart0"])]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert has_pinctrl_configured("some_board", "uart0") is False


def test_has_pinctrl_configured_false_for_unknown_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["uart0"], pinctrls=[object()])]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert has_pinctrl_configured("some_board", "uart9") is False


@pytest.mark.parametrize(("status", "expected"), [("okay", True), ("disabled", False)])
def test_dts_node_enabled_follows_status(
    monkeypatch: pytest.MonkeyPatch, status: str, expected: bool
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["clk48"], status=status)]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert clock_enabled("some_board", "clk48") is expected


def test_dts_node_enabled_false_for_unknown_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["usb"])]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert clock_enabled("some_board", "clk48") is False


class _FakePinCtrl:
    def __init__(self, conf_nodes: list[FakeNode], name: str | None = None) -> None:
        self.conf_nodes = conf_nodes
        self.name = name


def test_get_pinctrl_states_reads_real_conf_node_label_and_single_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # esp32's real shape: &spi2's pinctrl-0 points at spim2_default, not spi2_default,
    # with a single shared "group1" child.
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    group1 = FakeNode(labels=[])
    spim2_default = FakeNode(labels=["spim2_default"], children={"group1": group1})
    spi2 = FakeNode(labels=["spi2"], pinctrls=[_FakePinCtrl([spim2_default])])
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([spi2]))
    assert get_pinctrl_states("some_board", "spi2") == [("spim2_default", ["group1"])]


def test_get_pinctrl_states_returns_every_pinctrl_n_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # nRF52's real shape: pinctrl-0 = default, pinctrl-1 = sleep -- both states
    # must come back, in pinctrl-<N> index order.
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    i2c0_default = FakeNode(
        labels=["i2c0_default"], children={"group1": FakeNode(labels=[])}
    )
    i2c0_sleep = FakeNode(
        labels=["i2c0_sleep"], children={"group1": FakeNode(labels=[])}
    )
    i2c0 = FakeNode(
        labels=["i2c0"],
        pinctrls=[_FakePinCtrl([i2c0_default]), _FakePinCtrl([i2c0_sleep])],
    )
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([i2c0]))
    assert get_pinctrl_states("some_board", "i2c0") == [
        ("i2c0_default", ["group1"]),
        ("i2c0_sleep", ["group1"]),
    ]


def test_get_pinctrl_states_reports_multiple_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The UART TX/RX shape: some boards split signals across more than one group.
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    uart1_default = FakeNode(
        labels=["uart1_default"],
        children={"group1": FakeNode(labels=[]), "group2": FakeNode(labels=[])},
    )
    uart1 = FakeNode(labels=["uart1"], pinctrls=[_FakePinCtrl([uart1_default])])
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([uart1]))
    assert get_pinctrl_states("some_board", "uart1") == [
        ("uart1_default", ["group1", "group2"])
    ]


def test_get_pinctrl_states_true_on_ancestor(monkeypatch: pytest.MonkeyPatch) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    sci2_default = FakeNode(
        labels=["sci2_default"], children={"group1": FakeNode(labels=[])}
    )
    sci2 = FakeNode(labels=["sci2"], pinctrls=[_FakePinCtrl([sci2_default])])
    uart2 = FakeNode(labels=["uart2"], parent=sci2)
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([sci2, uart2]))
    assert get_pinctrl_states("some_board", "uart2") == [("sci2_default", ["group1"])]


def test_get_pinctrl_states_none_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["spi2"])]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_pinctrl_states("some_board", "spi2") is None


def test_get_pinctrl_states_none_for_unknown_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    spim2_default = FakeNode(labels=["spim2_default"])
    spi2 = FakeNode(labels=["spi2"], pinctrls=[_FakePinCtrl([spim2_default])])
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([spi2]))
    assert get_pinctrl_states("some_board", "spi9") is None


def test_get_pinctrl_states_none_when_conf_node_has_no_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    unlabeled = FakeNode(labels=[])
    spi2 = FakeNode(labels=["spi2"], pinctrls=[_FakePinCtrl([unlabeled])])
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([spi2]))
    assert get_pinctrl_states("some_board", "spi2") is None


def test_get_pinctrl_group_property_returns_real_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group1 = FakeNode(labels=[], props={"pinmux": FakeProp([229328])})
    uart0_default = FakeNode(labels=["uart0_default"], children={"group1": group1})
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([uart0_default]))
    assert get_pinctrl_group_property(
        "some_board", "uart0_default", "group1", "pinmux"
    ) == [229328]


def test_get_pinctrl_group_property_none_for_unknown_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uart0_default = FakeNode(labels=["uart0_default"], children={})
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([uart0_default]))
    assert (
        get_pinctrl_group_property("some_board", "uart0_default", "group1", "pinmux")
        is None
    )


def test_get_pinctrl_group_property_none_for_unknown_property(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group1 = FakeNode(labels=[], props={})
    uart0_default = FakeNode(labels=["uart0_default"], children={"group1": group1})
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([uart0_default]))
    assert (
        get_pinctrl_group_property("some_board", "uart0_default", "group1", "pinmux")
        is None
    )


def test_get_pinctrl_group_property_none_for_unknown_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uart0_default = FakeNode(labels=["uart0_default"])
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt([uart0_default]))
    assert (
        get_pinctrl_group_property("some_board", "uart1_default", "group1", "pinmux")
        is None
    )


def test_get_watchdog_node_label_already_working(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # nRF52/ESP32 shape: board already aliases watchdog0 to an enabled node.
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["wdt0"], aliases=["watchdog0"], status="okay")]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_watchdog_node_label("some_board") == ("wdt0", True)


def test_get_watchdog_node_label_found_but_not_aliased(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # STM32/Renesas shape: a real watchdog-class node exists (found by binding
    # path, not a hardcoded compat/family list) but isn't enabled or aliased.
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [
        FakeNode(
            labels=["wdt"],
            status="disabled",
            binding_path="/zephyr/dts/bindings/watchdog/renesas,ra-wdt.yaml",
        )
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_watchdog_node_label("some_board") == ("wdt", False)


def test_get_watchdog_node_label_ignores_disabled_alias_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An alias pointing at a disabled node doesn't count as already-working, but it
    # is still the board's choice.
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [
        FakeNode(
            labels=["wdt"],
            aliases=["watchdog0"],
            status="disabled",
            binding_path="/zephyr/dts/bindings/watchdog/renesas,ra-wdt.yaml",
        )
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_watchdog_node_label("some_board") == ("wdt", False)


def test_get_watchdog_node_label_prefers_the_disabled_alias_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # XIAO nRF54L15 shape: watchdog0 names the disabled wdt31, wdt30 comes first
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    binding = "/zephyr/dts/bindings/watchdog/nordic,nrf-wdt.yaml"
    nodes = [
        FakeNode(labels=["wdt30"], status="disabled", binding_path=binding),
        FakeNode(
            labels=["wdt31"],
            aliases=["watchdog0"],
            status="disabled",
            binding_path=binding,
        ),
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_watchdog_node_label("some_board") == ("wdt31", False)


def test_get_watchdog_node_label_prefers_an_enabled_watchdog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    binding = "/zephyr/dts/bindings/watchdog/st,stm32-watchdog.yaml"
    nodes = [
        FakeNode(labels=["wwdg"], status="disabled", binding_path=binding),
        FakeNode(labels=["iwdg"], status="okay", binding_path=binding),
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_watchdog_node_label("some_board") == ("iwdg", False)


def test_get_watchdog_node_label_none_when_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["uart0"], status="okay")]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_watchdog_node_label("some_board") == (None, False)


def test_get_can_controller_labels_returns_disabled_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every STM32 SoC dtsi ships its CAN node disabled, so a disabled-only board
    must still report it -- zephyr_can is what enables the node."""
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["fdcan1"], status="disabled", classes=["can"])]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_can_controller_labels("some_board") == ["fdcan1"]


def test_get_can_controller_labels_matches_the_can_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CAN bindings have no bus:, so the name alone does not make a node a CAN."""
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [
        FakeNode(labels=["can1"], classes=["can"]),
        FakeNode(labels=["fdcan2"], classes=["can"]),
        FakeNode(labels=["scan1"]),
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_can_controller_labels("some_board") == ["can1", "fdcan2"]


def test_get_board_partitions_matches_parent_fixed_partitions_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = FakeNode(compats=["fixed-partitions"])
    nodes = [
        FakeNode(label="image-1", regs=[FakeReg(0x1E0000, 0x1C0000)], parent=parent),
        FakeNode(label="mcuboot", regs=[FakeReg(0x1000, 0xF000)], parent=parent),
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_board_partitions("some_board") == [
        ("mcuboot", 0x1000, 0xF000),
        ("image-1", 0x1E0000, 0x1C0000),
    ]


def test_get_board_partitions_matches_own_mapped_partition_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers this project's custom boards, which set compatible directly on each
    partition child instead of only on the parent (see esp32_devkit_procpu_only)."""
    nodes = [
        FakeNode(
            label="storage",
            compats=["zephyr,mapped-partition"],
            regs=[FakeReg(0x3A0000, 0x40000)],
        ),
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_board_partitions("some_board") == [("storage", 0x3A0000, 0x40000)]


def test_get_board_partitions_skips_nodes_without_label_or_regs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = FakeNode(compats=["fixed-partitions"])
    nodes = [
        FakeNode(label=None, regs=[FakeReg(0, 0x1000)], parent=parent),
        FakeNode(label="unlabeled-but-no-regs", regs=[], parent=parent),
        FakeNode(label="storage", regs=[FakeReg(0x10000, 0x1000)], parent=parent),
    ]
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert get_board_partitions("some_board") == [("storage", 0x10000, 0x1000)]


def test_format_size_scales_to_k_when_aligned() -> None:
    assert _format_size(1835008) == "1792K"
    assert _format_size(4096) == "4K"


def test_format_size_falls_back_to_bytes_when_not_k_aligned() -> None:
    assert _format_size(1000) == "1000B"


_FAKE_MANIFEST = ZephyrManifest(
    framework_type="zephyr",
    source=FrameworkSource(
        name="Test",
        url="https://example.invalid/zephyr",
        optional=(),
        required=frozenset(),
    ),
    workspace_prefix="zephyr",
    default_version="4.5.0",
    min_version=cv.Version(4, 5, 0),
)


_BOARD_QUERIES = (
    "get_board_yaml_supported",
    "get_board_features",
    "get_i2c_controller_labels",
    "get_spi_controller_labels",
    "get_uart_controller_labels",
    "get_can_controller_labels",
    "get_board_partitions",
)


@pytest.fixture
def no_board_info(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Make every board query log_board_capabilities() makes report 'nothing found'."""
    for name in _BOARD_QUERIES:
        monkeypatch.setattr(dts_lookup, name, lambda board: None)
    monkeypatch.setattr(dts_lookup, "format_uart_node_label_map", lambda board: "none")
    return monkeypatch


def test_log_board_capabilities_stock_board_full_report(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    variant = ZephyrVariant(
        name="TEST",
        manifest=_FAKE_MANIFEST,
        toolchain=TOOLCHAIN,
        rng_compat=None,
        swap_methods=frozenset({"scratch", "move"}),
    )
    monkeypatch.setattr(
        dts_lookup, "get_board_yaml_supported", lambda board: ["adc", "i2c"]
    )
    monkeypatch.setattr(dts_lookup, "get_board_features", lambda board: ["WiFi"])
    monkeypatch.setattr(dts_lookup, "get_i2c_controller_labels", lambda board: ["i2c0"])
    monkeypatch.setattr(dts_lookup, "get_spi_controller_labels", lambda board: None)
    monkeypatch.setattr(dts_lookup, "get_uart_controller_labels", lambda board: [])
    monkeypatch.setattr(dts_lookup, "get_can_controller_labels", lambda board: ["can1"])
    monkeypatch.setattr(
        dts_lookup, "format_uart_node_label_map", lambda board: "UART0=usart1"
    )
    monkeypatch.setattr(
        dts_lookup,
        "get_board_partitions",
        lambda board: [("mcuboot", 0x1000, 0xF000)],
    )

    with caplog.at_level("INFO"):
        log_board_capabilities("my_board", "esp32_c6", variant, "4.4.1", None)

    message = caplog.text
    assert "Board 'my_board' (stock Zephyr board), Zephyr 4.4.1" in message
    assert "Declared in board definition: adc, i2c" in message
    assert "Also detected via DTS scan" in message and "WiFi" in message
    assert "I2C buses present: i2c0" in message
    assert "SPI buses present: (none)" in message
    assert "UART buses present: (none)" in message
    assert "CAN buses present: can1" in message
    assert "hardware_uart label mapping: UART0=usart1" in message
    assert "MCUboot swap methods this variant's port supports: move, scratch" in message
    assert "Flash partitions defined by the board:" in message
    assert "mcuboot" in message and "0x001000" in message and "60K" in message


def test_log_board_capabilities_custom_board_shows_board_root(
    no_board_info: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    variant = ZephyrVariant(
        name="TEST", manifest=_FAKE_MANIFEST, toolchain=TOOLCHAIN, rng_compat=None
    )

    with caplog.at_level("INFO"):
        log_board_capabilities("my_board", "esp32_c6", variant, "4.4.1", tmp_path)

    message = caplog.text
    assert f"custom board, from board_source: {tmp_path.resolve()}" in message


def test_log_board_capabilities_empty_swap_methods_omits_partitions(
    no_board_info: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """siwx917-shaped case: no swap_methods (no real MCUboot), so the partition
    section must be omitted entirely -- even though the board's DTS still defines a
    mcuboot/image-* partition layout as boilerplate, showing it would misleadingly
    imply a real bootloader/OTA partition scheme on this variant."""
    # swap_methods defaults to empty
    variant = ZephyrVariant(
        name="TEST", manifest=_FAKE_MANIFEST, toolchain=TOOLCHAIN, rng_compat=None
    )
    partitions_called = False

    def _unexpected_partitions_call(board: str) -> list[tuple[str, int, int]]:
        nonlocal partitions_called
        partitions_called = True
        return [("mcuboot", 0, 0xC000)]

    no_board_info.setattr(
        dts_lookup, "get_board_partitions", _unexpected_partitions_call
    )

    with caplog.at_level("INFO"):
        log_board_capabilities("siwx917_rb4338a", "siwx917", variant, "4.4.1", None)

    message = caplog.text
    assert "MCUboot swap methods this variant's port supports: (none)" in message
    assert "Flash partitions" not in message
    assert not partitions_called


@pytest.mark.usefixtures("no_board_info")
def test_log_board_capabilities_lists_shields(caplog: pytest.LogCaptureFixture) -> None:
    variant = ZephyrVariant(
        name="TEST", manifest=_FAKE_MANIFEST, toolchain=TOOLCHAIN, rng_compat=None
    )

    with caplog.at_level("INFO"):
        log_board_capabilities(
            "my_board", "esp32_c6", variant, "4.4.1", None, ["nrf7002ek"]
        )

    message = caplog.text
    assert "Shields: nrf7002ek" in message
    assert "hardware, as defined by the board itself and its shield(s)" in message


_UICR = FakeNode(labels=["uicr"], compats=["nordic,nrf-uicr"])


@pytest.mark.parametrize(
    ("nodes", "expected"),
    [
        # nRF52 / nRF5340: the property goes on the UICR
        ([_UICR, FakeNode(labels=["nfct"], compats=["nordic,nrf-nfct"])], "uicr"),
        # nRF54: on the (disabled) NFCT node itself
        (
            [
                FakeNode(
                    labels=["nfct"], compats=["nordic,nrf-nfct-v2"], status="disabled"
                )
            ],
            "nfct",
        ),
        # A chip without NFCT keeps its UICR untouched
        ([_UICR], None),
    ],
)
def test_get_nfct_pins_node_label(
    monkeypatch: pytest.MonkeyPatch, nodes: list[FakeNode], expected: str | None
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: FakeEdt(nodes))
    assert dts_lookup.get_nfct_pins_node_label("some_board") == expected


def test_uart_controller_labels_enabled_first(board_edt: Callable[..., None]) -> None:
    board_edt(
        [
            _uart("usart3", "disabled"),
            _uart("usart10"),
            _uart("usart2"),
            _uart("lpuart1"),
            _uart("usart10", "disabled"),
            _uart("usart1", "disabled"),
            # Not a UART, and a UART node without a label
            FakeNode(["i2c1"], buses=["i2c"]),
            FakeNode([], buses=["uart"]),
        ]
    )
    # Numbers compare as numbers: usart2 before usart10
    assert get_uart_controller_labels("nucleo_c5a3zg") == [
        "lpuart1",
        "usart2",
        "usart10",
        "usart1",
        "usart3",
    ]


def test_rng_node_label_of_another_compatible(board_edt: Callable[..., None]) -> None:
    board_edt([_rng("rng"), FakeNode(["trng"], compats=["nxp,els-trng"])])
    assert get_rng_node_label("frdm_mcxn236", "nxp,els-trng") == "trng"


@pytest.mark.parametrize(
    ("enabled_only", "expected"), [(True, "rng2"), (False, "rng1")]
)
def test_find_node_label_by_compat_can_skip_disabled_nodes(
    board_edt: Callable[..., None], enabled_only: bool, expected: str
) -> None:
    board_edt([_rng("rng1", "disabled"), _rng("rng2")])
    assert (
        dts_lookup._find_node_label_by_compat(
            "nucleo_c5a3zg", "st,stm32-rng", enabled_only=enabled_only
        )
        == expected
    )


# ---------------------------------------------------------------------------
# The board table
# ---------------------------------------------------------------------------

_NCS: ZephyrManifest = ZephyrManifest(
    framework_type="ncs",
    source=NRF_CONNECT_SDK,
    workspace_prefix="ncs",
    default_version="3.4.0",
    min_version=cv.Version(3, 4, 0),
)
_ROW: dict[str, object] = {
    "name": "Nucleo",
    "variant": "STM32C5",
    "console": "usart2",
    "uart": [
        {"name": "lpuart1", "enabled": True},
        {"name": "usart2", "enabled": True},
    ],
    "watchdog": [{"name": "iwdg", "enabled": True, "watchdog0": True}],
    "rng": [{"name": "rng", "enabled": False}],
}


@pytest.fixture
def board_table(
    board_edt: Callable[..., FakeEdt],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Callable[..., FakeEdt]:
    """A platform with a table per framework type: both have BOARD's row, the
    zephyr one also another variant's board and a board NCS lacks. The devicetree
    answers differently."""

    def _set(
        manifest: ZephyrManifest = ZEPHYR_MAINLINE, version: str = "4.5.0"
    ) -> FakeEdt:
        console = _uart("usart1")
        edt = board_edt(
            [
                console,
                _uart("usart3"),
                FakeNode(["wwdg"], [], binding_path=_WDT_BINDING),
                _rng("rng2"),
            ],
            _console(console),
        )
        variant = ZephyrVariant(
            name="STM32C5",
            manifest=ZEPHYR_MAINLINE,
            alt_manifests=(_NCS,),
            toolchain=TOOLCHAIN,
            rng_compat="st,stm32-rng",
        )
        monkeypatch.setattr(zephyr, "zephyr_variant", lambda: variant)
        monkeypatch.setattr(zephyr, "zephyr_manifest", lambda: manifest)
        tables = {
            "zephyr": (
                "4.5.0",
                {
                    BOARD: _ROW,
                    "nucleo_c071rb": {**_ROW, "variant": "STM32C0"},
                    "zephyr_only": _ROW,
                },
            ),
            "ncs": ("3.4.0", {BOARD: _ROW}),
        }
        for framework_type, (table_version, boards) in tables.items():
            name = f"esphome.components.stm32.{framework_type}_boards"
            module = ModuleType(name)
            module.VERSION = table_version
            module.BOARDS = boards
            monkeypatch.setitem(sys.modules, name, module)
        # For the board YAML board_row() reads; there is none
        CORE.build_path = tmp_path
        # A stock board: nothing that changes its devicetree
        CORE.data[KEY_ZEPHYR].update(
            {
                KEY_BOARD_ROOT: None,
                KEY_SHIELDS: [],
                KEY_SNIPPETS: [],
                KEY_APP_OVERLAY: None,
            }
        )
        CORE.data[KEY_CORE] = {
            KEY_FRAMEWORK_VERSION: cv.Version.parse(version),
            KEY_TARGET_PLATFORM: "stm32",
        }
        return edt

    return _set


def _lookups(board: str) -> tuple[object, ...]:
    return (
        get_rng_node_label(board, "st,stm32-rng"),
        get_watchdog_node_label(board),
        [resolve_uart_node_label(board, f"UART{i}") for i in range(2)],
    )


@pytest.mark.parametrize(
    ("manifest", "version"), [(ZEPHYR_MAINLINE, "4.5.0"), (_NCS, "3.4.0")]
)
def test_lookups_read_the_board_table(
    board_table: Callable[..., FakeEdt],
    monkeypatch: pytest.MonkeyPatch,
    manifest: ZephyrManifest,
    version: str,
) -> None:
    board_table(manifest, version)

    def no_devicetree(board: str) -> None:
        raise AssertionError(f"read the devicetree of {board}")

    monkeypatch.setattr(dts_lookup, "get_edt", no_devicetree)
    assert _lookups(BOARD) == ("rng", ("iwdg", True), ["usart2", "lpuart1"])


def test_a_lookup_missing_from_the_board_table_reads_the_devicetree(
    board_table: Callable[..., FakeEdt],
) -> None:
    edt = board_table()
    # Another compatible's RNG, which the generator never looked up
    assert get_rng_node_label(BOARD, "st,stm32-rng-noirq") is None
    assert edt.scans == 1


@pytest.mark.parametrize(
    ("board", "manifest", "version"),
    [
        # Not in the table
        ("nucleo_c5a3zg", ZEPHYR_MAINLINE, "4.5.0"),
        # Another variant's board
        ("nucleo_c071rb", ZEPHYR_MAINLINE, "4.5.0"),
        # Each table was made at its VERSION
        (BOARD, ZEPHYR_MAINLINE, "4.6.0"),
        (BOARD, _NCS, "3.5.0"),
        # Not in the table of the build's framework type
        ("zephyr_only", _NCS, "3.4.0"),
    ],
)
def test_lookups_read_the_devicetree_without_a_table_row(
    board_table: Callable[..., FakeEdt],
    board: str,
    manifest: ZephyrManifest,
    version: str,
) -> None:
    board_table(manifest, version)
    assert _lookups(board) == ("rng2", ("wwdg", False), ["usart1", "usart3"])


def test_lookups_read_the_devicetree_without_a_table_for_the_platform(
    board_table: Callable[..., FakeEdt],
) -> None:
    board_table()
    CORE.data[KEY_CORE][KEY_TARGET_PLATFORM] = "nxp"
    assert _lookups(BOARD) == ("rng2", ("wwdg", False), ["usart1", "usart3"])


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (KEY_BOARD_ROOT, Path("/boards")),
        (KEY_SHIELDS, ["a_shield"]),
        (KEY_SNIPPETS, ["a_snippet"]),
        (KEY_APP_OVERLAY, "/ { };"),
    ],
)
def test_lookups_read_the_devicetree_of_a_changed_board(
    board_table: Callable[..., FakeEdt], key: str, value: object
) -> None:
    """board_source:, shields:, snippets: and an app overlay can change what the
    stock board's table says."""
    board_table()
    CORE.data[KEY_ZEPHYR][key] = value
    assert _lookups(BOARD) == ("rng2", ("wwdg", False), ["usart1", "usart3"])


def _round_trip_devicetree() -> FakeEdt:
    """A devicetree with a node for every key of the board table."""
    pinctrl_node = FakeNode(["pinctrl"])
    group = FakeNode(props={"pinmux": FakeProp([7, 9])})
    uart0_default = FakeNode(["uart0_default"], children={"group1": group})
    uart0_sleep = FakeNode(["uart0_sleep"], children={"group1": group})
    sci0 = FakeNode(
        ["sci0"],
        pinctrls=[
            _FakePinCtrl([uart0_default], "default"),
            _FakePinCtrl([uart0_sleep], "sleep"),
        ],
    )
    adc_group = FakeNode(
        props={"pinmux": FakeProp([1]), "silabs,analog-bus": FakeProp([0x80005100])}
    )
    adc0_default = FakeNode(["adc0_default"], children={"group0": adc_group})
    console = FakeNode(["uart0"], ["uart"], parent=sci0)
    entropy = FakeNode(["trng"], compats=["st,stm32-rng"], status="disabled")
    parent = FakeNode(compats=["fixed-partitions"])
    nodes = [
        pinctrl_node,
        uart0_default,
        uart0_sleep,
        sci0,
        adc0_default,
        console,
        FakeNode(["uart1"], ["uart"], "disabled"),
        # A state of one node per pin, such as m5stack_core2's UART
        FakeNode(
            ["spi1"],
            ["spi"],
            pinctrls=[_FakePinCtrl([uart0_default, uart0_sleep], "default")],
        ),
        FakeNode(["i2c1"], ["i2c"], "disabled"),
        FakeNode(["can1"], classes=["can"]),
        FakeNode(["iwdg"], aliases=["watchdog0"], status="disabled"),
        FakeNode(["wwdg"], binding_path=_WDT_BINDING),
        FakeNode(["gpioa"], props={"gpio-controller": FakeProp(True)}),
        FakeNode(
            ["gpiob"],
            props={"gpio-controller": FakeProp(True), "ngpios": FakeProp(6)},
        ),
        FakeNode(["clk48"], binding_path="/zephyr/dts/bindings/clock/fixed-clock.yaml"),
        FakeNode(["nfct"], compats=["nordic,nrf-nfct"]),
        FakeNode(["uicr"], compats=["nordic,nrf-uicr"]),
        FakeNode(["rtt0"], compats=["segger,rtt-uart"], status="disabled"),
        FakeNode(["cdc_acm_uart0"], compats=["zephyr,cdc-acm-uart"]),
        entropy,
        FakeNode(["adc0"], pinctrls=[_FakePinCtrl([adc0_default], "default")]),
        FakeNode(compats=["zephyr,power-state"]),
        FakeNode(name="performance-states"),
        FakeNode(compats=["nordic,nrf-radio"]),
        FakeNode(label="mcuboot", regs=[FakeReg(0x0, 0x10000)], parent=parent),
    ]
    return FakeEdt(nodes, {"zephyr,console": console, "zephyr,entropy": entropy})


def _every_lookup_with_labels(board: str) -> dict[str, object]:
    # Each lookup with the labels its callers ask about
    asked = {
        "has_pinctrl": (has_pinctrl_configured, ["uart0", "uart1", "spi1", "adc0"]),
        "states": (get_pinctrl_states, ["uart0", "uart1", "spi1", "adc0"]),
        "state_names": (
            dts_lookup.get_pinctrl_state_names,
            ["uart0", "uart1", "spi1", "adc0"],
        ),
        "gpio": (dts_lookup.get_gpio_port_size, ["gpioa", "gpiob", "gpioc"]),
        "clock": (clock_enabled, ["clk48", "clk_hse"]),
        "rtt": (dts_lookup.rtt_node_exists, ["rtt0", "rtt1"]),
    }
    return {
        "rng": get_rng_node_label(board, "st,stm32-rng"),
        "watchdog": get_watchdog_node_label(board),
        "console": get_console_uart_label(board),
        "uart_map": dts_lookup.uart_node_label_map(board),
        "spi": get_spi_controller_labels(board),
        "i2c": dts_lookup.get_i2c_controller_labels(board),
        "can": get_can_controller_labels(board),
        "cdc_acm": dts_lookup.get_existing_cdc_acm_uart_label(board),
        "nfct": dts_lookup.get_nfct_pins_node_label(board),
        "pm_states": dts_lookup.board_has_pm_states(board),
        "cpu_freq_pstates": dts_lookup.board_has_cpu_freq_pstates(board),
        "supported": get_board_yaml_supported(board),
        "features": dts_lookup.get_board_features(board),
        "partitions": get_board_partitions(board),
        "adc0": dts_lookup.get_silabs_adc0_analog_buses(board),
        **{
            f"{name} {label}": lookup(board, label)
            for name, (lookup, labels) in asked.items()
            for label in labels
        },
        **{
            f"group {node}": get_pinctrl_group_property(board, node, "group1", "pinmux")
            for node in ("uart0_default", "uart0_sleep", "uart9_default")
        },
    }


def test_board_row_answers_every_lookup_on_a_full_devicetree(
    board_edt: Callable[..., FakeEdt], monkeypatch: pytest.MonkeyPatch
) -> None:
    board_edt(_round_trip_devicetree().nodes, _round_trip_devicetree().chosen_nodes)
    variant = ZephyrVariant(
        name="STM32C5",
        manifest=ZEPHYR_MAINLINE,
        toolchain=TOOLCHAIN,
        rng_compat="st,stm32-rng",
        family_module=SimpleNamespace(PROPERTY_NAME="pinmux"),
        swap_methods=frozenset({"move"}),
    )
    monkeypatch.setattr(zephyr, "zephyr_variant", lambda: variant)
    monkeypatch.setattr(
        dts_lookup, "_lookup_board_yaml_supported", lambda board: ["uart"]
    )
    monkeypatch.setattr(dts_lookup, "_board_table_row", lambda board: None)
    from_devicetree = _every_lookup_with_labels(BOARD)
    row = dts_lookup.board_row(BOARD, variant)

    def no_devicetree(board: str) -> None:
        raise AssertionError(f"read the devicetree of {board}")

    CORE.data[KEY_ZEPHYR] = {}
    monkeypatch.setattr(dts_lookup, "get_edt", no_devicetree)
    monkeypatch.setattr(dts_lookup, "_board_table_row", lambda board: row)
    assert _every_lookup_with_labels(BOARD) == from_devicetree
    # Every key of the shape has something to say here
    assert set(row) == {
        "console", "entropy", "uart", "spi", "i2c", "can", "watchdog", "gpio",
        "nfct", "rng", "clocks", "uicr", "rtt", "cdc_acm", "pinctrl",
        "pinctrl_states", "adc0_analog_bus", "pm_states", "cpu_freq_pstates",
        "supported", "features", "partitions",
    }  # fmt: skip


def _every_lookup(board: str) -> tuple[object, ...]:
    return (
        get_rng_node_label(board, "st,stm32-rng"),
        get_watchdog_node_label(board),
        get_console_uart_label(board),
        dts_lookup.get_uart_controller_labels(board),
        dts_lookup.uart_node_label_map(board),
    )


@pytest.mark.parametrize(
    ("nodes", "chosen"),
    [
        # A disabled watchdog0 node, an RNG the entropy chosen names
        (
            [
                _uart("usart1"),
                _uart("lpuart1", "disabled"),
                FakeNode(["iwdg"], [], "disabled", aliases=["watchdog0"]),
                FakeNode(["wwdg"], [], binding_path=_WDT_BINDING),
                _rng("rng"),
            ],
            {"zephyr,entropy": "rng", "zephyr,console": "lpuart1"},
        ),
        # No alias: the first enabled watchdog; the first RNG node
        (
            [
                _uart("usart1"),
                FakeNode(["wwdg"], [], "disabled", binding_path=_WDT_BINDING),
                FakeNode(["iwdg"], [], binding_path=_WDT_BINDING),
                _rng("rng2", "disabled"),
                _rng("rng1"),
            ],
            {},
        ),
        # Nothing to say
        ([], {}),
    ],
)
def test_board_row_answers_every_lookup_as_the_devicetree_does(
    board_table: Callable[..., FakeEdt],
    monkeypatch: pytest.MonkeyPatch,
    nodes: list[FakeNode],
    chosen: dict[str, str],
) -> None:
    board_table()
    by_label = {node.labels[0]: node for node in nodes}
    edt = FakeEdt(nodes, {name: by_label[label] for name, label in chosen.items()})
    monkeypatch.setattr(dts_lookup, "get_edt", lambda board: edt)
    variant = zephyr.zephyr_variant()
    table = sys.modules["esphome.components.stm32.zephyr_boards"]
    monkeypatch.setattr(table, "BOARDS", {})
    from_devicetree = _every_lookup(BOARD)
    row = {"name": "B", "variant": "STM32C5"} | dts_lookup.board_row(BOARD, variant)

    def no_devicetree(board: str) -> None:
        raise AssertionError(f"read the devicetree of {board}")

    CORE.data[KEY_ZEPHYR][KEY_BOARD_LOOKUP_CACHE] = {}
    monkeypatch.setattr(dts_lookup, "get_edt", no_devicetree)
    monkeypatch.setattr(table, "BOARDS", {BOARD: row})
    assert _every_lookup(BOARD) == from_devicetree


def test_board_row_rejects_a_pinctrl_state_it_cannot_name(
    board_edt: Callable[..., FakeEdt],
) -> None:
    state = FakeNode(["spi1_default"])
    board_edt([state, FakeNode(["spi1"], pinctrls=[_FakePinCtrl([state])])])
    variant = ZephyrVariant(
        name="ESP32C3",
        manifest=ZEPHYR_MAINLINE,
        toolchain=TOOLCHAIN,
        rng_compat=None,
        family_module=SimpleNamespace(PROPERTY_NAME="pinmux"),
    )
    with pytest.raises(EsphomeError, match="pinctrl-0 of .* needs a name"):
        dts_lookup.board_row(BOARD, variant)


def test_board_row_rejects_a_watchdog0_alias_without_a_label(
    board_edt: Callable[..., FakeEdt],
) -> None:
    node = FakeNode([], [], aliases=["watchdog0"], path="/soc/watchdog@0")
    board_edt([node])
    variant = ZephyrVariant(
        name="STM32C5",
        manifest=ZEPHYR_MAINLINE,
        toolchain=TOOLCHAIN,
        rng_compat="st,stm32-rng",
    )
    with pytest.raises(EsphomeError, match="watchdog0 alias names /soc/watchdog@0"):
        dts_lookup.board_row(BOARD, variant)
