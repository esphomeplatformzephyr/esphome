"""Tests for the port: of a uart: on Zephyr RTOS builds."""

from pathlib import Path

import pytest

from esphome.__main__ import generate_cpp_contents
from esphome.components.zephyr import dts_lookup, zephyr_claim_cdc_acm, zephyr_data
from esphome.components.zephyr.const import KEY_OVERLAY
from esphome.config import read_config
from esphome.core import CORE, EsphomeError
from esphome.final_validate import full_config
from tests.unit_tests.components.zephyr.zephyr_state import FakeEdt, FakeNode

STM32 = "stm32:\n  variant: STM32C5"
ESP32 = "esp32:\n  variant: ESP32C6\n  framework:\n    type: zephyr"
RP2 = "rp2:\n  variant: RP2040\n  framework:\n    type: zephyr"
PINS = [object()]


def _uart(
    label: str,
    status: str = "okay",
    pinctrls: list[object] | None = PINS,
    compats: list[str] | None = None,
) -> FakeNode:
    return FakeNode([label], ["uart"], status, pinctrls=pinctrls, compats=compats)


def _usb(label: str, status: str = "okay") -> FakeNode:
    compat = (
        "espressif,esp32-usb-serial" if label == "usb_serial" else "zephyr,cdc-acm-uart"
    )
    return _uart(label, status, None, [compat])


@pytest.fixture
def generate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Generate the code of `uarts` on a board with `nodes`, whose console is the first
    one; returns the devicetree label each entry got."""

    def _generate(
        platform: str, nodes: list[FakeNode], uarts: str, logger: str = "logger:"
    ) -> list[str]:
        edt = FakeEdt(
            nodes, {"zephyr,console": nodes[0], "zephyr,entropy": FakeNode(["rng"])}
        )
        monkeypatch.setattr(dts_lookup, "_get_edt", lambda board: edt)
        path = tmp_path / "test.yaml"
        path.write_text(f"esphome:\n  name: test\n{platform}\n{logger}\nuart:\n{uarts}")
        CORE.config_path = path
        CORE.config = read_config({})
        assert CORE.config is not None
        # reset_full_config's empty one would hide the config from code generation
        full_config.set(CORE.config)
        generate_cpp_contents(CORE.config)
        return [
            line.split("DT_NODELABEL(")[1].split(")")[0]
            for line in CORE.cpp_main_section.splitlines()
            if "->set_device(" in line
        ]

    return _generate


ONE = "  - id: a\n    baud_rate: 9600\n"
TWO = ONE + "  - id: b\n    baud_rate: 9600\n"


@pytest.mark.parametrize(
    ("platform", "nodes", "uarts", "logger", "expected"),
    [
        # Skips the logger's, enabled ones before disabled ones
        (
            STM32,
            [_uart("usart2"), _uart("usart1", "disabled"), _uart("usart3")],
            TWO,
            "logger:",
            ["usart3", "usart1"],
        ),
        # Skips one that another entry names, also a later one
        (
            STM32,
            [_uart("usart2"), _uart("usart3"), _uart("usart4")],
            ONE + "  - id: b\n    baud_rate: 9600\n    port: usart3\n",
            "logger:",
            ["usart4", "usart3"],
        ),
        # A silent logger has no UART
        (STM32, [_uart("usart2")], ONE, "logger:\n  baud_rate: 0", ["usart2"]),
        # The logger's own choice, not the console
        (
            STM32,
            [_uart("usart2"), _uart("usart3")],
            ONE,
            "logger:\n  hardware_uart: USART3",
            ["usart2"],
        ),
        # A disabled one the board gives no pins can't work
        (
            STM32,
            [
                _uart("usart2"),
                _uart("usart1", "disabled", None),
                _uart("usart5", "disabled"),
            ],
            ONE,
            "logger:",
            ["usart5"],
        ),
        # A USB UART is picked like any other
        (
            STM32,
            [_uart("usart2"), _usb("cdc_acm_uart0")],
            ONE,
            "logger:",
            ["cdc_acm_uart0"],
        ),
        (
            ESP32,
            [_uart("uart0"), _usb("usb_serial", "disabled")],
            ONE,
            "logger:",
            ["usb_serial"],
        ),
        # also on RP2, whose 1200 baud touch watches the port, and by name
        *(
            (
                RP2,
                [_uart("uart0"), _usb("cdc_acm_uart0"), _uart("uart1", "disabled")],
                ONE + port,
                "logger:",
                ["cdc_acm_uart0"],
            )
            for port in ("", "    port: USB_CDC\n")
        ),
        # but not with pins
        (
            ESP32,
            [_uart("uart0"), _usb("usb_serial"), _uart("uart1", "disabled", None)],
            ONE + "    tx_pin: 4\n    rx_pin: 5\n",
            "logger:",
            ["uart1"],
        ),
        # Each RP2 UART has its own pins
        (
            RP2,
            [_usb("cdc_acm_uart0"), _uart("uart0"), _uart("uart1", "disabled", None)],
            ONE + "    tx_pin: 4\n    rx_pin: 5\n",
            "logger:",
            ["uart1"],
        ),
    ],
)
def test_picks_a_free_uart(
    generate,
    platform: str,
    nodes: list[FakeNode],
    uarts: str,
    logger: str,
    expected: list[str],
) -> None:
    assert generate(platform, nodes, uarts, logger) == expected


@pytest.mark.parametrize(
    ("nodes", "uarts", "error"),
    [
        (
            [_uart("usart2"), _uart("usart1")],
            ONE + "    port: usart2\n",
            "uart 'a' can't use USART2: the logger uses it",
        ),
        (
            [_usb("cdc_acm_uart0"), _uart("usart1")],
            ONE + "    port: USB_CDC\n",
            "uart 'a' can't use USB_CDC: the logger uses it",
        ),
        (
            [_uart("usart2"), _uart("usart1")],
            TWO,
            "no free UART for uart 'b': it has USART1, USART2, the logger uses USART2",
        ),
        ([_uart("usart2")], ONE + "    port: UART0\n", "no 'UART0'.*: USART2$"),
    ],
)
def test_rejects(generate, nodes: list[FakeNode], uarts: str, error: str) -> None:
    with pytest.raises(EsphomeError, match=error):
        generate(STM32, nodes, uarts)


def test_usb_cdc_sets_up_the_usb_device(generate) -> None:
    uarts = ONE + "    port: usb_cdc\n"
    # Added when the board's devicetree has none
    assert generate(STM32, [_uart("usart2")], uarts) == ["cdc_acm_uart0"]
    assert "USE_UART_ZEPHYR_USB_CDC" in {d.name for d in CORE.defines}
    assert [u.name for u in zephyr_data()["cdc_acm_users"][0]] == ["uart 'a'"]
    assert 'compatible = "zephyr,cdc-acm-uart"' in zephyr_data()[KEY_OVERLAY][""]


def test_skips_a_usb_port_another_component_claimed(
    generate, monkeypatch: pytest.MonkeyPatch
) -> None:
    from esphome.components import logger  # noqa: PLC0415

    label = logger.zephyr_uart_label

    def _claim() -> str | None:
        zephyr_claim_cdc_acm(0, "usb_cdc_acm")
        return label()

    monkeypatch.setattr(logger, "zephyr_uart_label", _claim)
    nodes = [_uart("usart2"), _usb("cdc_acm_uart0"), _uart("usart3")]
    assert generate(STM32, nodes, ONE) == ["usart3"]


@pytest.mark.parametrize(
    ("platform", "lines", "error"),
    [
        (STM32, "    port: '&usart1'\n", "is not a UART name"),
        (ESP32, "    port: USB_CDC\n", "This chip has no USB_CDC"),
        (ESP32, "    port: USB_SERIAL_JTAG\n    tx_pin: 4\n", "not used by a USB port"),
        (RP2, "    tx_pin: 0\n    rx_pin: 5\n", "No UART of RP2040 can use these pins"),
        (RP2, "    port: UART0\n    tx_pin: 4\n", "GPIO4 does not support UART TX"),
    ],
)
def test_validation_rejects(
    generate, capsys: pytest.CaptureFixture[str], platform: str, lines: str, error: str
) -> None:
    with pytest.raises(AssertionError):
        generate(platform, [_uart("uart0")], ONE + lines)
    assert error in capsys.readouterr().out


def test_usb_uart_without_pins_is_not_warned_about(
    generate, caplog: pytest.LogCaptureFixture
) -> None:
    nodes = [_uart("uart0"), _usb("usb_serial", "disabled")]
    assert generate(ESP32, nodes, ONE) == ["usb_serial"]
    assert "no pinctrl configured" not in caplog.text


def _ota(port: str) -> str:
    """A logger on the board's console, and OTA on `port`."""
    return (
        "logger:\nota:\n  - platform: zephyr_mcumgr\n    transport:\n"
        f"      hardware_uart: {port}"
    )


RP2_MCUBOOT = f"{RP2}\n    advanced:\n      bootloader: mcuboot"


@pytest.mark.parametrize(
    ("platform", "nodes", "port", "ota_label", "uart_label"),
    [
        # A UART of its own, in any case; a disabled one is enabled
        (
            ESP32,
            [_uart("uart0"), _uart("uart1", "disabled"), _uart("lp_uart")],
            "Uart1",
            "uart1",
            "lp_uart",
        ),
        # Shared with the logger
        (ESP32, [_uart("uart0"), _uart("uart1")], "uart0", "uart0", "uart1"),
        (
            ESP32,
            [_uart("uart0"), _usb("usb_serial"), _uart("uart1")],
            "USB_SERIAL_JTAG",
            "usb_serial",
            "uart1",
        ),
        # All the names of a board's own USB port
        *(
            (
                RP2_MCUBOOT,
                [_uart("uart0"), _usb("board_cdc"), _uart("uart1")],
                port,
                "board_cdc",
                "uart1",
            )
            for port in ("CDC", "usb_cdc", "BOARD_CDC")
        ),
        # A second USB port, which code generation adds
        (
            RP2_MCUBOOT,
            [_uart("uart0"), _uart("uart1")],
            "CDC1",
            "cdc_acm_uart1",
            "uart1",
        ),
    ],
)
def test_mcumgr_ota_keeps_its_uart(
    generate,
    platform: str,
    nodes: list[FakeNode],
    port: str,
    ota_label: str,
    uart_label: str,
) -> None:
    assert generate(platform, nodes, ONE, _ota(port)) == [uart_label]
    overlay = zephyr_data()[KEY_OVERLAY][""]
    assert f"zephyr,uart-mcumgr = &{ota_label};" in overlay
    users = {
        (id, user.name)
        for id, users in zephyr_data()["cdc_acm_users"].items()
        for user in users
    }
    if ota_label == "board_cdc":
        assert (0, "zephyr_mcumgr") in users
    elif ota_label == "cdc_acm_uart1":
        assert (1, "zephyr_mcumgr") in users
    else:
        assert f'&{ota_label} {{ status = "okay"; }};' in overlay


@pytest.mark.parametrize(
    ("uarts", "port", "error"),
    [
        (
            ONE + "    port: uart1\n",
            "UART1",
            "uart 'a' can't use UART1: zephyr_mcumgr OTA uses it",
        ),
        (
            ONE,
            "UART1",
            "no free UART for uart 'a': it has .*zephyr_mcumgr OTA uses UART1, the logger",
        ),
        (ONE, "USART1", "no 'USART1'"),
    ],
)
def test_mcumgr_ota_rejects(generate, uarts: str, port: str, error: str) -> None:
    with pytest.raises(EsphomeError, match=error):
        generate(ESP32, [_uart("uart0"), _uart("uart1")], uarts, _ota(port))


@pytest.mark.parametrize(
    ("port", "error"),
    [
        ("RTT0", "OTA can't run over RTT"),
        ("USB_CDC", "'USB_CDC' is not available on this variant"),
        ("'&uart1'", "is not a UART name"),
    ],
)
def test_mcumgr_ota_validation_rejects(
    generate, capsys: pytest.CaptureFixture[str], port: str, error: str
) -> None:
    with pytest.raises(AssertionError):
        generate(ESP32, [_uart("uart0")], ONE, _ota(port))
    assert error in capsys.readouterr().out
