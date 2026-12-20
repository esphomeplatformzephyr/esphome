"""Tests for reading a board's devicetree with Zephyr's own devicetree step."""

from __future__ import annotations

from collections.abc import Callable, Hashable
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
import zipfile

import pytest

from esphome.components import zephyr
from esphome.components.zephyr import dts_lookup, framework
from esphome.components.zephyr.const import (
    KEY_APP_OVERLAY,
    KEY_BOARD_EDT_CACHE,
    KEY_BOARD_LOOKUP_CACHE,
    KEY_BOARD_ROOT,
    KEY_MODULE_OVERRIDES,
    KEY_SHIELD_ROOT,
    KEY_SHIELDS,
    KEY_SNIPPET_ROOT,
    KEY_SNIPPETS,
    KEY_ZEPHYR,
)
from esphome.components.zephyr.dts_lookup import (
    DtsReadError,
    _bus_node_labels,
    _cached_for_board,
    _find_board_yaml,
    _format_size,
    _get_edt,
    _load_edtlib,
    _stock_zip,
    clock_enabled,
    devicetree_zip,
    get_board_partitions,
    get_board_yaml_supported,
    get_can_controller_labels,
    get_console_uart_label,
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
        for module in (dts_lookup, framework):
            monkeypatch.setattr(
                module, "build_workspace", lambda: (ZEPHYR_MAINLINE, "v4.5.0")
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
        monkeypatch.setattr(dts_lookup, "_stock_zip", lambda: None)

    def _install(self, framework_path: Path, toolchain: str) -> Path:
        self.installed.append((framework_path, toolchain))
        return SDK

    def _run(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append((cmd, kwargs))
        if self.raises is not None:
            raise self.raises
        if "-B" not in cmd:
            # gen_edt.py on a stored devicetree
            if self.edt is not None:
                out_file = Path(cmd[cmd.index("--edt-pickle-out") + 1])
                out_file.write_bytes(pickle.dumps(self.edt))
        elif self.edt is not None:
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
def step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Step:
    CORE.data[KEY_ZEPHYR] = {
        KEY_BOARD_EDT_CACHE: {},
        KEY_BOARD_ROOT: None,
        KEY_SHIELDS: [],
        KEY_SHIELD_ROOT: None,
        KEY_SNIPPETS: [],
        KEY_SNIPPET_ROOT: None,
        KEY_APP_OVERLAY: None,
        "sdk_source": None,
        KEY_MODULE_OVERRIDES: {},
    }
    return _Step(tmp_path, monkeypatch)


def test_get_edt_runs_zephyrs_dts_step(step: _Step) -> None:
    """package_helper runs the dts module as the build does, with the SDK's compiler."""
    assert _get_edt(BOARD) == {"nodes": 1}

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

    _get_edt(BOARD)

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

    _get_edt(BOARD)

    [(cmd, _)] = step.calls
    assert f"-DBOARD_ROOT={tmp_path / 'boards'}" in cmd


def test_get_edt_reruns_when_the_app_overlay_is_edited(step: _Step) -> None:
    CORE.data[KEY_ZEPHYR][KEY_APP_OVERLAY] = "/ { };"
    _get_edt(BOARD)
    overlay = CORE.relative_build_path(".zephyr_dts", "user_app.overlay")
    touch(overlay, -500)
    # Unchanged text keeps the file's time, so the last run is reused
    _second_build()
    assert len(step.calls) == 1

    CORE.data[KEY_ZEPHYR][KEY_APP_OVERLAY] = "/ { chosen { }; };"
    _second_build()
    assert len(step.calls) == 2


def test_extra_cmake_arguments_come_before_the_script(step: _Step) -> None:
    """CMake ignores options after -P <script>."""
    dts_lookup.reuse_or_build_edt(BOARD, ["--trace-expand"])
    [(cmd, _)] = step.calls
    assert cmd.index("--trace-expand") < cmd.index("-P")


def test_get_edt_with_a_relative_build_path(
    step: _Step, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CMake runs in the workspace, so it gets the build folder as an absolute path."""
    monkeypatch.chdir(tmp_path)
    CORE.build_path = Path("build")

    assert _get_edt(BOARD) == {"nodes": 1}

    [(cmd, _)] = step.calls
    build_dir = tmp_path / "build" / ".zephyr_dts"
    assert cmd[cmd.index("-S") + 1] == str(build_dir / "app")
    assert cmd[cmd.index("-B") + 1] == str(build_dir)


def test_get_edt_uses_the_configured_environment(step: _Step) -> None:
    """esphome.environment_variables reach the step; ESPHome's own variables win
    over them."""
    _configured_env().update(
        EXTRA_DTC_OVERLAY_FILE="configured.overlay",
        ZEPHYR_TOOLCHAIN_VARIANT="gnuarmemb",
        PATH="configured-path",
    )

    _get_edt(BOARD)

    [(_, kwargs)] = step.calls
    env = kwargs["env"]
    assert env["EXTRA_DTC_OVERLAY_FILE"] == "configured.overlay"
    assert env["ZEPHYR_TOOLCHAIN_VARIANT"] == "zephyr"
    assert env["PATH"] == os.pathsep.join((str(step.python.parent), "configured-path"))


def test_get_edt_is_read_once_per_board(step: _Step) -> None:
    first = _get_edt(BOARD)
    assert _get_edt(BOARD) is first
    _get_edt("nucleo_c562re")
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
        _get_edt(BOARD)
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
        (_no_cmake, "can't run .*cmake: no cmake"),
        (_cmake_error, "CMake Error: Invalid BOARD"),
        (_silent_failure, "exit code 2"),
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
        _get_edt(BOARD)
    assert BOARD not in CORE.data[KEY_ZEPHYR][KEY_BOARD_EDT_CACHE]


def _second_build(board: str = BOARD) -> Any:
    """`board`'s devicetree in a new build: the per-build cache is empty."""
    CORE.data[KEY_ZEPHYR][KEY_BOARD_EDT_CACHE] = {}
    return _get_edt(board)


def test_get_edt_reuses_the_last_run(step: _Step) -> None:
    """A new build with no input changed loads the last run's pickle without CMake."""
    _get_edt(BOARD)
    step.edt = {"nodes": "not read"}
    assert _second_build() == {"nodes": 1}
    assert len(step.calls) == 1
    # Still loaded before unpickling
    assert step.edtlib_bases == [step.workspace / "zephyr"] * 2


@pytest.mark.parametrize("name", ["revision", "pre_dt_board"])
def test_get_edt_reuses_a_board_without_the_cmake_file(step: _Step, name: str) -> None:
    """Most boards have none; Zephyr then doesn't read it."""
    getattr(step, name).unlink()
    _get_edt(BOARD)
    _second_build()
    assert len(step.calls) == 1


@pytest.mark.parametrize("name", ["revision", "pre_dt_board"])
def test_get_edt_reruns_when_the_cmake_file_is_added(
    step: _Step, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    path: Path = getattr(step, name)
    path.unlink()
    _get_edt(BOARD)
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
        _configured_env()["ZEPHYR_BOARD_ALIASES"] = (
            aliases.name if relative else str(aliases)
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
    _get_edt(BOARD)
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
    _get_edt(BOARD)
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
    _get_edt(BOARD)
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
    _get_edt(BOARD)
    _second_build()
    assert len(step.calls) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_get_edt_drops_the_bindings_list_of_an_earlier_run(step: _Step) -> None:
    """A run on an SDK that writes none doesn't take the list an earlier one left."""
    _get_edt(BOARD)
    step.writes_bindings = False
    _second_build("nucleo_c562re")
    assert str(step.binding) not in _args_file().read_text()
    _second_build("nucleo_c562re")
    assert len(step.calls) == 2


def test_get_edt_ignores_the_shell_environment(
    step: _Step, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shell variable neither reaches the step nor causes a rerun."""
    monkeypatch.setenv("EXTRA_DTC_OVERLAY_FILE", "first.overlay")
    _get_edt(BOARD)
    monkeypatch.setenv("EXTRA_DTC_OVERLAY_FILE", "second.overlay")
    _second_build()
    [(_, kwargs)] = step.calls
    assert "EXTRA_DTC_OVERLAY_FILE" not in kwargs["env"]


def test_get_edt_saves_no_environment_values(step: _Step) -> None:
    """Only a hash of the environment is written; it may hold secrets."""
    _configured_env().update(SOME_TOKEN="secret-value")
    _get_edt(BOARD)
    assert "secret-value" not in _args_file().read_text()


def test_get_edt_failed_run_leaves_nothing_to_reuse(step: _Step) -> None:
    """A run that fails after Zephyr wrote edt.pickle; the next build runs again."""
    _get_edt(BOARD)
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
    assert _get_edt(BOARD) == {"nodes": 1}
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
    assert _get_edt(BOARD) == {"nodes": 1}
    assert not _args_file().exists()
    assert (
        "Can't list the devicetree step's input files (zephyr.dts.d lists no "
        "sources); the next build reads the devicetree again"
    ) in caplog.text


def test_get_edt_without_a_variant() -> None:
    CORE.data[KEY_ZEPHYR] = {}
    with pytest.raises(EsphomeError, match="This build has no Zephyr variant"):
        _get_edt(BOARD)


STORED_VERSION = "4.5.0"
STORED_FILES = {
    "zephyr.dts.pre": '# 1 "@WORKSPACE@/zephyr/boards/x.dts"\n/ { };\n',
    "gen_edt.json": json.dumps(["--bindings-dirs", "@WORKSPACE@/zephyr/dts/bindings"]),
    "build_info.yml": json.dumps(
        {"cmake": {"board": {"path": ["@WORKSPACE@/zephyr/boards/x"]}}}
    ),
}


class _Stored:
    """A zip of stored devicetrees that the build may use."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.write()

    def write(self, index: Any = None, **changes: str | None) -> None:
        """Write the zip with BOARD's files, some changed or, when None, left out."""
        files = STORED_FILES | {
            name.replace("__", "."): text for name, text in changes.items()
        }
        if index is None:
            index = {"version": STORED_VERSION, "format": 1, "boards": [BOARD]}
        with zipfile.ZipFile(self.path, "w") as stored:
            stored.writestr("index.json", json.dumps(index))
            for name, text in files.items():
                if text is not None:
                    stored.writestr(f"{BOARD}/{name}", text)


@pytest.fixture
def stored(step: _Step, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Stored:
    CORE.data[KEY_CORE] = {KEY_FRAMEWORK_VERSION: cv.Version.parse(STORED_VERSION)}
    result = _Stored(tmp_path / "stored.zip")
    monkeypatch.setattr(dts_lookup, "_stock_zip", lambda: result.path)
    return result


def _programs(step: _Step) -> list[str]:
    """What each run started: CMake for the live read, gen_edt.py for a stored one."""
    return ["cmake" if "-B" in cmd else Path(cmd[1]).name for cmd, _ in step.calls]


def test_get_edt_uses_the_stored_devicetree(step: _Step, stored: _Stored) -> None:
    """Zephyr's own gen_edt.py reads it, with the paths of this workspace."""
    assert _get_edt(BOARD) == {"nodes": 1}

    build_dir = CORE.relative_build_path(".zephyr_dts")
    workspace = step.workspace.as_posix()
    [(cmd, kwargs)] = step.calls
    assert cmd == [
        str(step.python),
        str(step.gen_edt),
        "--dts",
        str(build_dir / "zephyr" / "zephyr.dts.pre"),
        "--dts-out",
        str(build_dir / "zephyr" / "zephyr.dts"),
        "--edt-pickle-out",
        str(build_dir / "zephyr" / "edt.pickle"),
        "--bindings-dirs",
        f"{workspace}/zephyr/dts/bindings",
    ]
    assert kwargs["cwd"] == step.workspace
    assert (build_dir / "zephyr" / "zephyr.dts.pre").read_text() == (
        f'# 1 "{workspace}/zephyr/boards/x.dts"\n/ {{ }};\n'
    )
    # Where the live read leaves it
    assert dts_lookup.read_board_dirs(build_dir / "build_info.yml") == [
        step.workspace / "zephyr" / "boards" / "x"
    ]
    # Before unpickling: edt.pickle's classes come from the workspace's edtlib
    assert step.edtlib_bases == [step.workspace / "zephyr"]


def test_get_edt_in_a_workspace_with_a_quote_in_its_path(
    step: _Step, stored: _Stored
) -> None:
    """Such as a data folder named so; JSON and line markers need it escaped."""
    workspace = Path('/my "x" dir')
    step.monkeypatch.setattr(
        dts_lookup, "get_build_paths", lambda *_: (step.python, workspace)
    )
    assert _get_edt(BOARD) == {"nodes": 1}
    [(cmd, _)] = step.calls
    assert cmd[-1] == f"{workspace.as_posix()}/zephyr/dts/bindings"
    dts = CORE.relative_build_path(".zephyr_dts") / "zephyr" / "zephyr.dts.pre"
    assert dts.read_text().startswith('# 1 "/my \\"x\\" dir/zephyr/boards/x.dts"')


def test_get_edt_reuses_the_last_stored_run(step: _Step, stored: _Stored) -> None:
    _get_edt(BOARD)
    step.edt = {"nodes": "not read"}
    assert _second_build() == {"nodes": 1}
    assert len(step.calls) == 1


def _other_dts(step: _Step, stored: _Stored) -> None:
    stored.write(zephyr__dts__pre="/ { changed; };")


def _other_args(step: _Step, stored: _Stored) -> None:
    stored.write(gen_edt__json='["--edtlib-Werror"]')


def _lost_pickle(step: _Step, stored: _Stored) -> None:
    (_out_dir() / "edt.pickle").unlink()


def _damaged_pickle(step: _Step, stored: _Stored) -> None:
    (_out_dir() / "edt.pickle").write_bytes(b"not a pickle")


@pytest.mark.parametrize(
    "change", [_other_dts, _other_args, _lost_pickle, _damaged_pickle]
)
def test_get_edt_reruns_for_another_stored_devicetree(
    step: _Step, stored: _Stored, change: Callable[[_Step, _Stored], None]
) -> None:
    _get_edt(BOARD)
    change(step, stored)
    step.edt = {"nodes": 2}
    assert _second_build() == {"nodes": 2}
    assert _programs(step) == ["gen_edt.py"] * 2


def test_get_edt_reads_a_board_that_is_not_stored(
    step: _Step, stored: _Stored, caplog: pytest.LogCaptureFixture
) -> None:
    """Such as a board of the user's own; nothing is wrong, so no warning."""
    _get_edt("my_board")
    assert _programs(step) == ["cmake"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def _damaged_data(stored: _Stored) -> None:
    """The zip opens, but the compressed index in it can't be unpacked."""
    with zipfile.ZipFile(stored.path, "w", zipfile.ZIP_DEFLATED) as damaged:
        damaged.writestr("index.json", "x" * 100)
        start = damaged.getinfo("index.json").header_offset + 30 + len("index.json")
    data = bytearray(stored.path.read_bytes())
    data[start] = 0xFF
    stored.path.write_bytes(data)


def _index(**changes: Any) -> Callable[[_Stored], None]:
    index = {"version": STORED_VERSION, "format": 1, "boards": [BOARD]} | changes
    return lambda stored: stored.write(index)


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        pytest.param(
            lambda stored: stored.path.write_bytes(b"PK"), "BadZipFile", id="no_zip"
        ),
        pytest.param(lambda stored: stored.path.unlink(), "FileNotFound", id="gone"),
        pytest.param(_damaged_data, "error('Error -3", id="damaged_data"),
        pytest.param(_index(version="4.4.0"), "(1, '4.4.0'), not", id="version"),
        pytest.param(_index(format=2), "(2, '4.5.0'), not", id="format"),
        pytest.param(lambda stored: stored.write([]), "TypeError", id="index"),
        pytest.param(
            lambda stored: stored.write(gen_edt__json=None), "KeyError", id="file_gone"
        ),
        pytest.param(
            lambda stored: stored.write(gen_edt__json="{x"),
            "can't read gen_edt.json",
            id="damaged_args",
        ),
    ],
)
def test_get_edt_reads_live_when_the_zip_is_unusable(
    step: _Step,
    stored: _Stored,
    caplog: pytest.LogCaptureFixture,
    damage: Callable[[_Stored], None],
    reason: str,
) -> None:
    """The user is told why the slower read runs."""
    damage(stored)
    assert _get_edt(BOARD) == {"nodes": 1}
    assert _programs(step) == ["cmake"]
    assert f"Can't use the stored devicetree of board {BOARD}" in caplog.text
    assert reason in caplog.text


def test_get_edt_reads_live_when_gen_edt_fails(
    step: _Step, stored: _Stored, caplog: pytest.LogCaptureFixture
) -> None:
    run = step._run

    def _fail_gen_edt(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        result = run(cmd, **kwargs)
        if "-B" in cmd:
            return result
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="devicetree error")

    step.monkeypatch.setattr(subprocess, "run", _fail_gen_edt)
    assert _get_edt(BOARD) == {"nodes": 1}
    assert _programs(step) == ["gen_edt.py", "cmake"]
    assert "devicetree error" in caplog.text


def test_get_edt_reads_live_when_the_stored_run_cant_be_prepared(
    step: _Step, stored: _Stored, caplog: pytest.LogCaptureFixture
) -> None:
    write_text = Path.write_text

    def _denied_dts(path: Path, *args: Any, **kwargs: Any) -> int:
        if path.name == "zephyr.dts.pre":
            raise PermissionError("denied")
        return write_text(path, *args, **kwargs)

    step.monkeypatch.setattr(Path, "write_text", _denied_dts)
    assert _get_edt(BOARD) == {"nodes": 1}
    assert _programs(step) == ["cmake"]
    assert "can't prepare the run: denied" in caplog.text


def test_get_edt_switching_between_stored_and_live(
    step: _Step, stored: _Stored
) -> None:
    """Both write the same edt.pickle, so neither may take the other's for its own."""
    zip_path = stored.path
    for path, edt in ((zip_path, 1), (None, 2), (zip_path, 3), (None, 4)):
        step.monkeypatch.setattr(dts_lookup, "_stock_zip", lambda path=path: path)
        step.edt = {"nodes": edt}
        assert _second_build() == {"nodes": edt}
    assert _programs(step) == ["gen_edt.py", "cmake"] * 2


def test_get_edt_when_the_stored_run_cant_be_saved(
    step: _Step, stored: _Stored, caplog: pytest.LogCaptureFixture
) -> None:
    """The devicetree is still returned; only the next build pays a rerun."""

    def _fail(path: Path, text: str) -> None:
        raise EsphomeError(f"Could not write file at {path}") from OSError("disk full")

    step.monkeypatch.setattr(dts_lookup, "write_file", _fail)
    assert _get_edt(BOARD) == {"nodes": 1}
    assert "disk full); the next build reads the devicetree again" in caplog.text
    _second_build()
    assert _programs(step) == ["gen_edt.py"] * 2


def test_devicetree_zip() -> None:
    components = Path(dts_lookup.__file__).parent.parent
    assert devicetree_zip("stm32", "zephyr", "4.5.0") == (
        components / "stm32" / "zephyr_variants" / "zephyr_4.5.0_devicetree.zip"
    )


@pytest.mark.parametrize(
    ("version", "environment", "changes", "found"),
    [
        ("4.5.0", {}, {}, True),
        ("4.6.0", {}, {}, False),
        # Zephyr reads many of its settings from the environment
        ("4.5.0", {"EXTRA_DTC_OVERLAY_FILE": "my.overlay"}, {}, False),
        ("4.5.0", {}, {KEY_BOARD_ROOT: Path("/boards")}, False),
        ("4.5.0", {}, {KEY_SHIELDS: ["a_shield"]}, False),
        ("4.5.0", {}, {KEY_SNIPPETS: ["a_snippet"]}, False),
        ("4.5.0", {}, {KEY_APP_OVERLAY: "/ { };"}, False),
        # A fork or another module may change the board at the same version
        ("4.5.0", {}, {"sdk_source": {"type": "local", "path": "/zephyr"}}, False),
        ("4.5.0", {}, {KEY_MODULE_OVERRIDES: {"hal_stm32": "v1.0.0"}}, False),
    ],
)
def test_stock_zip(
    step: _Step,
    tmp_path: Path,
    version: str,
    environment: dict[str, str],
    changes: dict[str, Any],
    found: bool,
) -> None:
    """Only for a Zephyr with stored devicetrees that nothing changes."""

    def _zip(platform: str, framework_type: str, version: str) -> Path:
        return tmp_path / f"{platform}_{framework_type}_{version}.zip"

    _zip("stm32", "zephyr", "4.5.0").touch()
    step.monkeypatch.setattr(dts_lookup, "devicetree_zip", _zip)
    CORE.data[KEY_CORE] = {
        KEY_TARGET_PLATFORM: "stm32",
        KEY_FRAMEWORK_VERSION: cv.Version.parse(version),
    }
    _configured_env().update(environment)
    CORE.data[KEY_ZEPHYR].update(changes)
    expected = _zip("stm32", "zephyr", "4.5.0") if found else None
    assert _stock_zip() == expected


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
    with pytest.raises(DtsReadError, match="can't load edtlib from .*: "):
        _load_edtlib(tmp_path)


def test_load_edtlib_without_the_workspace_copy(tmp_path: Path) -> None:
    with pytest.raises(DtsReadError, match="has no devicetree library"):
        _load_edtlib(tmp_path)


def test_cached_for_board_builds_once_per_board_and_name() -> None:
    CORE.data[KEY_ZEPHYR] = {}
    built: list[tuple[str, Hashable]] = []

    def lookup(board: str, name: Hashable, value: object) -> object:
        def build() -> object:
            built.append((board, name))
            return value

        return _cached_for_board(board, name, build)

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
        _cached_for_board(BOARD, "a", build)
    assert CORE.data[KEY_ZEPHYR][KEY_BOARD_LOOKUP_CACHE] == {}


@pytest.fixture
def board_edt(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeEdt]:
    """Give every board the devicetree passed in."""

    def _set(
        nodes: list[FakeNode], chosen_nodes: dict[str, FakeNode] | None = None
    ) -> FakeEdt:
        CORE.data[KEY_ZEPHYR] = {}
        edt = FakeEdt(nodes, chosen_nodes or {})
        monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: edt)
        monkeypatch.setattr(
            zephyr,
            "zephyr_variant",
            lambda: SimpleNamespace(compatible_watchdogs=(_WDT_COMPAT,)),
        )
        return edt

    return _set


_WDT_COMPAT: str = "st,stm32-watchdog"


def _uart(label: str, status: str = "okay") -> FakeNode:
    return FakeNode([label], ["uart"], status)


def _cdc_acm(label: str, status: str = "okay") -> FakeNode:
    return FakeNode([label], ["uart"], status, compats=["zephyr,cdc-acm-uart"])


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
        # One without a label, by its path
        (
            FakeNode([], [], path="/soc/rng@420c0800", compats=["st,stm32-rng"]),
            "{/soc/rng@420c0800}",
        ),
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


@pytest.mark.parametrize(
    ("nodes", "expected"),
    [
        # The board already aliases watchdog0 to an enabled node
        (
            [
                FakeNode(
                    ["wdt0"], [], aliases=["watchdog0"], matching_compat=_WDT_COMPAT
                )
            ],
            ("wdt0", True),
        ),
        (
            [FakeNode([], [], aliases=["watchdog0"], matching_compat=_WDT_COMPAT)],
            (None, True),
        ),
        # A watchdog node exists, but nothing aliases it
        (
            [
                FakeNode(["uart0"], [], matching_compat="st,stm32-uart"),
                FakeNode([], [], matching_compat=_WDT_COMPAT),
                FakeNode(["iwdg"], [], status="disabled", matching_compat=_WDT_COMPAT),
            ],
            ("iwdg", False),
        ),
        # An alias on a disabled node doesn't count as working
        (
            [
                FakeNode(
                    ["iwdg"],
                    [],
                    status="disabled",
                    aliases=["watchdog0"],
                    matching_compat=_WDT_COMPAT,
                )
            ],
            ("iwdg", False),
        ),
        # The board's alias wins over a guess even when its node is disabled
        (
            [
                FakeNode(["wdt30"], [], status="disabled", matching_compat=_WDT_COMPAT),
                FakeNode(
                    ["wdt31"],
                    [],
                    status="disabled",
                    aliases=["watchdog0"],
                    matching_compat=_WDT_COMPAT,
                ),
            ],
            ("wdt31", False),
        ),
        # Without an alias, an enabled watchdog before a disabled one listed first
        (
            [
                FakeNode(["wdt0"], [], status="disabled", matching_compat=_WDT_COMPAT),
                FakeNode(["iwdg"], [], matching_compat=_WDT_COMPAT),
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
        ([FakeNode(["iwdg"], [], matching_compat=_WDT_COMPAT)], "iwdg", "iwdg"),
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
        matching_compat=_WDT_COMPAT,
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
    ("name", "label"),
    [("USART1", "usart1"), ("usart2", "usart2"), ("LPUART1", "lpuart1")],
)
def test_resolve_uart_node_label(
    board_edt: Callable[..., FakeEdt], name: str, label: str
) -> None:
    """The name is the label in any case, enabled or not, and the console doesn't
    change it."""
    console = _uart("usart2")
    edt = board_edt(
        [_uart("usart1", "disabled"), console, _uart("lpuart1")],
        _console(console),
    )
    for _ in range(2):
        assert resolve_uart_node_label("nucleo_c5a3zg", name) == label
    # The UART map is worked out once
    assert edt.scans == 1


@pytest.mark.parametrize(
    ("nodes", "label"),
    [
        # Enabled before disabled
        (
            [_cdc_acm("cdc_acm_uart0", "disabled"), _cdc_acm("cdc_acm_uart1")],
            "cdc_acm_uart1",
        ),
        # Then by label
        ([_cdc_acm("cdc_acm_uart10"), _cdc_acm("cdc_acm_uart2")], "cdc_acm_uart2"),
    ],
)
def test_resolve_uart_node_label_usb_cdc(
    board_edt: Callable[..., FakeEdt], nodes: list[FakeNode], label: str
) -> None:
    board_edt([_uart("usart1"), *nodes])
    assert resolve_uart_node_label("xiao_stm32c5", "USB_CDC") == label
    # Its own name still works
    assert resolve_uart_node_label("xiao_stm32c5", label.upper()) == label


@pytest.mark.parametrize(
    ("nodes", "name", "error"),
    [
        (
            [_uart("usart2"), _uart("lpuart1")],
            "UART0",
            r"no 'UART0': its devicetree has 2 UART\(s\): LPUART1, USART2$",
        ),
        ([_uart("usart1")], "USB_CDC", r"no 'USB_CDC': .* 1 UART\(s\): USART1$"),
        ([], "USART1", r"0 UART\(s\): none$"),
        # USB_CDC is a second name, not a second UART
        (
            [_cdc_acm("cdc_acm_uart0")],
            "UART0",
            r"1 UART\(s\): USB_CDC, CDC_ACM_UART0$",
        ),
    ],
)
def test_resolve_uart_node_label_rejects_a_missing_uart(
    board_edt: Callable[..., FakeEdt],
    nodes: list[FakeNode],
    name: str,
    error: str,
) -> None:
    board_edt(nodes)
    with pytest.raises(EsphomeError, match=error):
        resolve_uart_node_label("nucleo_c5a3zg", name)


@pytest.mark.parametrize(
    ("wwdg", "iwdg", "expected", "warnings"),
    [
        # The fallback skips the unlisted one
        (("disabled", []), ("disabled", []), ("iwdg", False), []),
        # An alias to an unlisted one counts as no alias (nucleo_f401re)
        (
            ("okay", ["watchdog0"]),
            ("disabled", []),
            ("iwdg", False),
            [
                (
                    "Board 'nucleo_c5a3zg': its watchdog0 alias names "
                    "/soc/watchdog@40002c00, which is st,stm32-window-watchdog, not "
                    "in the variant's compatible_watchdogs; using iwdg instead"
                )
            ],
        ),
        # An alias to a listed one (nucleo_c5a3zg)
        (("okay", []), ("okay", ["watchdog0"]), ("iwdg", True), []),
    ],
)
def test_watchdog_node_label_variant_compatibles(
    board_edt: Callable[..., FakeEdt],
    caplog: pytest.LogCaptureFixture,
    wwdg: tuple[str, list[str]],
    iwdg: tuple[str, list[str]],
    expected: tuple[str | None, bool],
    warnings: list[str],
) -> None:
    """A watchdog whose compatible the variant doesn't list is never picked."""
    board_edt(
        [
            FakeNode(
                ["wwdg"],
                [],
                status=wwdg[0],
                path="/soc/watchdog@40002c00",
                aliases=wwdg[1],
                matching_compat="st,stm32-window-watchdog",
            ),
            FakeNode(
                ["iwdg"],
                [],
                status=iwdg[0],
                aliases=iwdg[1],
                matching_compat=_WDT_COMPAT,
            ),
        ]
    )
    with caplog.at_level(logging.WARNING, logger=dts_lookup.__name__):
        assert get_watchdog_node_label("nucleo_c5a3zg") == expected
    assert [r.getMessage() for r in caplog.records] == warnings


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
    with pytest.raises(dts_lookup.DtsReadError, match="can't load edtlib from .*: "):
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
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: None)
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
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
    assert get_i2c_controller_labels("some_board") == ["i2c1", "i2c0"]


def test_get_spi_controller_labels_returns_enabled_then_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [
        FakeNode(labels=["spi0"], buses=["spi"], status="disabled"),
        FakeNode(labels=["spi1"], buses=["spi"], status="okay"),
    ]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
    assert get_spi_controller_labels("some_board") == ["spi1", "spi0"]


def test_get_uart_controller_labels_returns_disabled_when_none_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [
        FakeNode(labels=["uart0"], buses=["uart"], status="disabled"),
        FakeNode(labels=["uart1"], buses=["uart"], status="disabled"),
    ]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
    assert get_uart_controller_labels("some_board") == ["uart0", "uart1"]


def test_get_uart_controller_labels_compares_numbers_as_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [
        FakeNode(labels=["usart10"], buses=["uart"], status="okay"),
        FakeNode(labels=["usart2"], buses=["uart"], status="okay"),
    ]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
    assert get_uart_controller_labels("some_board") == ["usart2", "usart10"]


def test_has_pinctrl_configured_true_on_node_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["uart0"], pinctrls=[object()])]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
    assert has_pinctrl_configured("some_board", "uart0") is True


def test_has_pinctrl_configured_true_on_ancestor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Renesas RA shape: pinctrl-0 lives on the sci<N> parent, not the uart<N>
    # child label a numbered port resolves to.
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    sci2 = FakeNode(labels=["sci2"], pinctrls=[object()])
    uart2 = FakeNode(labels=["uart2"], parent=sci2)
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([sci2, uart2]))
    assert has_pinctrl_configured("some_board", "uart2") is True


def test_has_pinctrl_configured_false_when_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["uart0"])]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
    assert has_pinctrl_configured("some_board", "uart0") is False


def test_has_pinctrl_configured_false_for_unknown_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["uart0"], pinctrls=[object()])]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
    assert has_pinctrl_configured("some_board", "uart9") is False


@pytest.mark.parametrize(("status", "expected"), [("okay", True), ("disabled", False)])
def test_dts_node_enabled_follows_status(
    monkeypatch: pytest.MonkeyPatch, status: str, expected: bool
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["clk48"], status=status)]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
    assert clock_enabled("some_board", "clk48") is expected


def test_dts_node_enabled_false_for_unknown_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["usb"])]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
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
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([spi2]))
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
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([i2c0]))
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
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([uart1]))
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
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([sci2, uart2]))
    assert get_pinctrl_states("some_board", "uart2") == [("sci2_default", ["group1"])]


def test_get_pinctrl_states_none_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["spi2"])]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
    assert get_pinctrl_states("some_board", "spi2") is None


def test_get_pinctrl_states_none_for_unknown_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    spim2_default = FakeNode(labels=["spim2_default"])
    spi2 = FakeNode(labels=["spi2"], pinctrls=[_FakePinCtrl([spim2_default])])
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([spi2]))
    assert get_pinctrl_states("some_board", "spi9") is None


def test_get_pinctrl_states_none_when_conf_node_has_no_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    unlabeled = FakeNode(labels=[])
    spi2 = FakeNode(labels=["spi2"], pinctrls=[_FakePinCtrl([unlabeled])])
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([spi2]))
    assert get_pinctrl_states("some_board", "spi2") is None


def test_get_pinctrl_group_property_returns_real_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group1 = FakeNode(labels=[], props={"pinmux": FakeProp([229328])})
    uart0_default = FakeNode(labels=["uart0_default"], children={"group1": group1})
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([uart0_default]))
    assert get_pinctrl_group_property(
        "some_board", "uart0_default", "group1", "pinmux"
    ) == [229328]


def test_get_pinctrl_group_property_none_for_unknown_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uart0_default = FakeNode(labels=["uart0_default"], children={})
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([uart0_default]))
    assert (
        get_pinctrl_group_property("some_board", "uart0_default", "group1", "pinmux")
        is None
    )


def test_get_pinctrl_group_property_none_for_unknown_property(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group1 = FakeNode(labels=[], props={})
    uart0_default = FakeNode(labels=["uart0_default"], children={"group1": group1})
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([uart0_default]))
    assert (
        get_pinctrl_group_property("some_board", "uart0_default", "group1", "pinmux")
        is None
    )


def test_get_pinctrl_group_property_none_for_unknown_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uart0_default = FakeNode(labels=["uart0_default"])
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt([uart0_default]))
    assert (
        get_pinctrl_group_property("some_board", "uart1_default", "group1", "pinmux")
        is None
    )


def test_get_can_controller_labels_returns_disabled_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every STM32 SoC dtsi ships its CAN node disabled, so a disabled-only board
    must still report it -- zephyr_can is what enables the node."""
    CORE.data[KEY_ZEPHYR] = empty_zephyr_data()
    nodes = [FakeNode(labels=["fdcan1"], status="disabled", classes=["can"])]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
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
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
    assert get_can_controller_labels("some_board") == ["can1", "fdcan2"]


def test_get_board_partitions_matches_parent_fixed_partitions_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = FakeNode(compats=["fixed-partitions"])
    nodes = [
        FakeNode(label="image-1", regs=[FakeReg(0x1E0000, 0x1C0000)], parent=parent),
        FakeNode(label="mcuboot", regs=[FakeReg(0x1000, 0xF000)], parent=parent),
    ]
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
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
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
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
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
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
    "get_watchdog_labels",
    "get_board_partitions",
)


@pytest.fixture
def no_board_info(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Make every board query log_board_capabilities() makes report 'nothing found'."""
    for name in _BOARD_QUERIES:
        monkeypatch.setattr(dts_lookup, name, lambda board: [])
    monkeypatch.setattr(dts_lookup, "_discover_uart_node_labels", lambda board: {})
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
    monkeypatch.setattr(dts_lookup, "get_spi_controller_labels", lambda board: [])
    monkeypatch.setattr(dts_lookup, "get_uart_controller_labels", lambda board: [])
    monkeypatch.setattr(
        dts_lookup, "get_can_controller_labels", lambda board: ["can2", "can1"]
    )
    monkeypatch.setattr(dts_lookup, "get_watchdog_labels", lambda board: [])
    monkeypatch.setattr(
        dts_lookup,
        "_labeled_node",
        lambda board, label: FakeNode(
            labels=[label], status="disabled" if label == "can1" else "okay"
        ),
    )
    monkeypatch.setattr(
        dts_lookup,
        "_discover_uart_node_labels",
        lambda board: {"USB_CDC": "board_cdc_acm_uart", "USART1": "usart1"},
    )
    monkeypatch.setattr(
        dts_lookup,
        "get_board_partitions",
        lambda board: [("mcuboot", 0x1000, 0xF000)],
    )

    with caplog.at_level("INFO"):
        log_board_capabilities("my_board", "esp32_c6", variant, "4.4.1", None)

    message = caplog.text
    assert (
        "Board 'my_board' (stock Zephyr board), variant esp32_c6, Zephyr 4.4.1"
        in message
    )
    assert "Declared in board definition: adc, i2c" in message
    assert "Transports available on this hardware" in message and "WiFi" in message
    assert "I2C buses present: i2c0(e)" in message
    assert "SPI buses present: (none)" in message
    assert "UART buses present: (none)" in message
    assert "CAN buses present: can2(e), can1(d)" in message
    assert "hardware_uart label mapping:\n" in message
    assert "[zephyr]     USB_CDC  board_cdc_acm_uart\n" in message
    assert "[zephyr]     USART1   usart1\n" in message
    assert "MCUboot swap methods this variant's port supports: move, scratch" in message
    assert "Flash partitions:" in message
    assert "mcuboot" in message and "0x001000" in message and "60K" in message
    assert "(e) = enabled, (d) = disabled" in message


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
    assert "hardware available to ESPHome, from the board and any shields:" in message


@pytest.mark.usefixtures("no_board_info")
@pytest.mark.parametrize(
    ("timeout_ms", "found", "expected"),
    [
        (15000, ("iwdg", False), "Watchdog chosen: iwdg, timeout 15000 ms"),
        (15000, (None, True), "Watchdog chosen: watchdog0, timeout 15000 ms"),
        (15000, (None, False), "Watchdog chosen: (none usable), timeout 15000 ms"),
        (0, ("iwdg", False), None),
    ],
)
def test_log_board_capabilities_watchdog(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    timeout_ms: int,
    found: tuple[str | None, bool],
    expected: str | None,
) -> None:
    variant = ZephyrVariant(
        name="TEST", manifest=_FAKE_MANIFEST, toolchain=TOOLCHAIN, rng_compat=None
    )
    monkeypatch.setattr(dts_lookup, "get_watchdog_labels", lambda board: ["iwdg"])
    monkeypatch.setattr(
        dts_lookup,
        "_labeled_node",
        lambda board, label: FakeNode(labels=[label], status="disabled"),
    )
    monkeypatch.setattr(dts_lookup, "get_watchdog_node_label", lambda board: found)

    with caplog.at_level("INFO"):
        log_board_capabilities(
            "my_board", "stm32c5", variant, "4.5.1", None, None, timeout_ms
        )

    assert "Watchdogs present: iwdg(d)" in caplog.text
    if expected is None:
        assert "Watchdog chosen" not in caplog.text
    else:
        assert expected in caplog.text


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
    monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: FakeEdt(nodes))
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
