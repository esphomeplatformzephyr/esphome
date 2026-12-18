import logging
from typing import Any

from esphome import pins
import esphome.codegen as cg
from esphome.components import network
from esphome.components.nrf52.boards import BOOTLOADER_CONFIG, MCUMGR_OTA_BOOTLOADERS
from esphome.components.nrf52.const import (
    CONF_TRANSPORT,
    CONF_UDP,
    FLASH_SECTOR_SIZE,
    IPV4_UDP_HEADERS,
    IPV6_UDP_HEADERS,
    SMP_UDP_LINK_MTU,
)
from esphome.components.nrf52.framework import include_west_project
from esphome.components.ota import (
    BASE_OTA_SCHEMA,
    SWAP_METHOD_SCHEMA,
    OTAComponent,
    ota_to_code,
)
from esphome.components.zephyr import (
    HexValue,
    apply_swap_method,
    validate_swap_method,
    zephyr_add_overlay,
    zephyr_add_prj_conf,
    zephyr_add_sysbuild_conf,
    zephyr_cdc_acm_label,
    zephyr_claim_cdc_acm,
    zephyr_data,
    zephyr_framework_type,
    zephyr_setup_uart_pinctrl,
    zephyr_variant,
    zephyr_variant_name as zephyr_variant_name,
)
from esphome.components.zephyr.const import (
    BOOTLOADER_MCUBOOT,
    KEY_BOARD,
    KEY_BOOTLOADER,
    KEY_PM_STATIC,
    KEY_SYSBUILD,
)
from esphome.components.zephyr.variants import variant_value
from esphome.components.zephyr_ble_server import request_ble_l2cap_mtu
import esphome.config_validation as cv
from esphome.const import (
    CONF_HARDWARE_UART,
    CONF_ID,
    CONF_INVERTED,
    CONF_NUMBER,
    CONF_OTA,
    CONF_PIN,
    CONF_PLATFORM,
    CONF_STATUS,
)
from esphome.core import CORE, EsphomeError, coroutine_with_priority
from esphome.coroutine import CoroPriority
import esphome.final_validate as fv
from esphome.schema_extractors import SCHEMA_EXTRACT, schema_extractor
from esphome.types import ConfigType

_LOGGER = logging.getLogger(__name__)

CODEOWNERS = ["@tomaszduda23"]
DEPENDENCIES = ["zephyr"]


def AUTO_LOAD() -> list[str]:
    # Legacy platform: nrf52 doesn't touch the shared ota component's own backend
    # file at all -- this OTAComponent is entirely separate. Zephyr RTOS does:
    # it always compiles ota_backend_zephyr.cpp regardless of which ota: platform
    # is selected (see ota's own AUTO_LOAD()), and that backend needs sha256 (NCS's
    # PSA crypto drivers, and mainline's default crypto backend, can't do MD5).
    return ["sha256"] if CORE.using_toolchain_zephyr else []


ZephyrMcumgrOTAComponent = cg.esphome_ns.namespace("zephyr_mcumgr").class_(
    "OTAComponent", OTAComponent
)

CONF_BLE = "ble"


def _validate_transport(conf: ConfigType) -> ConfigType:
    transport = conf[CONF_TRANSPORT]
    if transport[CONF_BLE] or transport[CONF_UDP] or CONF_HARDWARE_UART in transport:
        return conf
    raise cv.Invalid(
        f"At least one transport protocol has to be enabled. "
        f"Set '{CONF_BLE}: true', '{CONF_UDP}: true' or '{CONF_HARDWARE_UART}'"
    )


def _require_ipv6_for_udp(conf: ConfigType) -> ConfigType:
    if conf[CONF_TRANSPORT][CONF_UDP]:
        network.require_ipv6("zephyr_mcumgr")(conf)
    return conf


UARTS = {
    "CDC": ("cdc_acm_uart0", 0),
    "CDC1": ("cdc_acm_uart1", 1),
    "UART0": ("uart0", -1),
    "UART1": ("uart1", -1),
}
CDC_IDS = {"CDC": 0, "CDC1": 1, "USB_CDC": 0}


@schema_extractor("one_of")
def _validate_hardware_uart(value: Any) -> str:
    if value is SCHEMA_EXTRACT:
        return list(UARTS)
    if not CORE.using_toolchain_zephyr:
        return cv.one_of(*UARTS, upper=True)(value)
    from esphome.components.logger import validate_zephyr_uart
    from esphome.components.zephyr import rtt_channel

    port = cv.string_strict(value).upper()
    if port in CDC_IDS:
        return port
    if rtt_channel(port) is not None:
        raise cv.Invalid("OTA can't run over RTT")
    return validate_zephyr_uart(port)


def _validate_platform(conf: ConfigType) -> ConfigType:
    # Two ways to end up on a supported chip: the legacy platform: nrf52
    # component, or the Zephyr toolchain with a variant that sets mcumgr_ota (a
    # separate, mainline/NCS-based port).
    if not (
        CORE.is_nrf52
        or (
            CORE.using_toolchain_zephyr
            and (variant := zephyr_variant()) is not None
            and variant.mcumgr_ota
        )
    ):
        raise cv.Invalid(
            "This feature is only available on platform: nrf52, or when using the zephyr "
            "framework with a variant that supports MCUmgr OTA."
        )
    hw_uart = conf[CONF_TRANSPORT].get(CONF_HARDWARE_UART)
    if hw_uart in CDC_IDS and not (
        CORE.is_nrf52 or variant_value(zephyr_variant(), "mcumgr_cdc")
    ):
        raise cv.Invalid(
            f"'{hw_uart}' is not available on this variant -- it has no USB "
            f"peripheral. Use one of the board's UARTs, or 'ble: true', instead.",
            [CONF_TRANSPORT, CONF_HARDWARE_UART],
        )
    if CONF_STATUS in conf and not CORE.is_nrf52:
        # The overlay this generates assumes Nordic's 32-pins-per-port &gpio{N}
        # devicetree numbering -- not valid on EFR32MG24/RP2040/RP2350/nRF54 yet.
        raise cv.Invalid(
            f"'{CONF_STATUS}' is only available on platform: nrf52.", [CONF_STATUS]
        )
    return conf


CONFIG_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.GenerateID(): cv.declare_id(ZephyrMcumgrOTAComponent),
            cv.Optional(CONF_TRANSPORT, default={CONF_BLE: True}): cv.Schema(
                {
                    cv.Optional(CONF_BLE, default=False): cv.boolean,
                    cv.Optional(CONF_UDP, default=False): cv.boolean,
                    cv.Optional(
                        CONF_HARDWARE_UART,
                    ): _validate_hardware_uart,
                }
            ),
            **SWAP_METHOD_SCHEMA,
            cv.Optional(CONF_STATUS): cv.Schema(
                {
                    cv.Required(CONF_PIN): pins.gpio_output_pin_schema,
                }
            ),
        }
    )
    .extend(BASE_OTA_SCHEMA)
    .extend(cv.COMPONENT_SCHEMA),
    _validate_transport,
    _require_ipv6_for_udp,
    _validate_platform,
    validate_swap_method,
)


KEY_ZEPHYR_BLE_SERVER = "zephyr_ble_server"


def _validate_ble_server(config: ConfigType) -> None:
    if (
        config[CONF_TRANSPORT][CONF_BLE]
        and KEY_ZEPHYR_BLE_SERVER not in CORE.loaded_integrations
    ):
        raise cv.Invalid(f"'{KEY_ZEPHYR_BLE_SERVER}' component is required for BLE OTA")


def _validate_udp_network(config: ConfigType) -> None:
    if config[CONF_TRANSPORT][CONF_UDP] and "network" not in CORE.loaded_integrations:
        raise cv.Invalid(
            f"'{CONF_UDP}' OTA transport requires a network, for example 'openthread:'"
        )


def _validate_bootloader(config: ConfigType) -> None:
    bootloader = zephyr_data()[KEY_BOOTLOADER]
    if bootloader == BOOTLOADER_MCUBOOT:
        return
    if bootloader not in MCUMGR_OTA_BOOTLOADERS:
        raise cv.Invalid(f"{bootloader} does not support OTA")
    if CORE.framework_version < cv.Version(2, 9, 2):
        raise cv.Invalid(
            "OTA with Adafruit_nRF52_Bootloader requires at least SDK 2.9.2"
        )


def _final_validate(config: ConfigType) -> None:
    _validate_ble_server(config)
    _validate_udp_network(config)
    _validate_bootloader(config)
    if "zephyr_coredump" in fv.full_config.get():
        _LOGGER.warning(
            "zephyr_coredump moves the OTA image slots. A device that already runs mcumgr OTA "
            "needs one flash over USB after enabling or disabling it; an OTA update alone leaves "
            "the installed MCUboot with the old slot layout"
        )
    uart = config[CONF_TRANSPORT].get(CONF_HARDWARE_UART)
    if (cdc_id := CDC_IDS.get(uart)) is not None:
        # SMP frames are marked, so log text from the logger on the same port is skipped
        zephyr_claim_cdc_acm(cdc_id, "zephyr_mcumgr", allow_write_only=True)


FINAL_VALIDATE_SCHEMA = _final_validate


def zephyr_ota_uart_label() -> str | None:
    """The devicetree label of the UART that takes OTA updates on Zephyr RTOS, for code
    generation. None without one."""
    from esphome.components.logger import zephyr_port_label

    for conf in CORE.config.get(CONF_OTA, []):
        if (
            conf[CONF_PLATFORM] == "zephyr_mcumgr"
            and (port := conf[CONF_TRANSPORT].get(CONF_HARDWARE_UART)) is not None
        ):
            if (cdc_id := CDC_IDS.get(port)) is not None:
                return zephyr_cdc_acm_label(cdc_id)
            return zephyr_port_label(port)
    return None


def _zephyr_uart_to_code() -> str:
    """Enable the OTA UART and return its devicetree label."""
    label = zephyr_ota_uart_label()
    if label == zephyr_cdc_acm_label(0):
        try:
            # Validation can't tell that a devicetree name is the USB port
            zephyr_claim_cdc_acm(0, "zephyr_mcumgr", allow_write_only=True)
        except cv.Invalid as err:
            raise EsphomeError(str(err)) from err
    elif label != zephyr_cdc_acm_label(1):
        zephyr_setup_uart_pinctrl(zephyr_data()[KEY_BOARD], label, None, None, 0)
    return label


@coroutine_with_priority(CoroPriority.OTA_UPDATES)
async def to_code(config: ConfigType) -> None:
    var = cg.new_Pvariable(config[CONF_ID])
    await ota_to_code(var, config)

    await cg.register_component(var, config)

    apply_swap_method(config)

    zephyr_add_prj_conf("NET_BUF", True)
    zephyr_add_prj_conf("ZCBOR", True)
    if CORE.is_nrf52 or zephyr_framework_type() == "ncs":
        include_west_project("zcbor")
        # The image manager includes MCUboot headers with any bootloader
        include_west_project("mcuboot")
    zephyr_add_prj_conf("MCUMGR", True)

    zephyr_add_prj_conf("MCUMGR_GRP_IMG", True)

    zephyr_add_prj_conf("IMG_MANAGER", True)
    zephyr_add_prj_conf("STREAM_FLASH", True)
    zephyr_add_prj_conf("FLASH_MAP", True)
    zephyr_add_prj_conf("FLASH", True)

    zephyr_add_prj_conf("IMG_ERASE_PROGRESSIVELY", True)

    zephyr_add_prj_conf("BOOTLOADER_MCUBOOT", True)
    if CORE.using_toolchain_zephyr:
        zephyr_add_sysbuild_conf("BOOTLOADER_MCUBOOT", True)

    zephyr_add_prj_conf("MCUMGR_MGMT_NOTIFICATION_HOOKS", True)
    zephyr_add_prj_conf("MCUMGR_GRP_IMG_STATUS_HOOKS", True)
    zephyr_add_prj_conf("MCUMGR_GRP_IMG_UPLOAD_CHECK_HOOK", True)
    # OS management group (reset, MCUMGR_PARAMETERS query, etc.) isn't transport-specific --
    # every mcumgr transport needs it, not just BLE.
    zephyr_add_prj_conf("MCUMGR_GRP_OS", True)
    zephyr_add_prj_conf("MCUMGR_GRP_OS_MCUMGR_PARAMS", True)
    transport = config[CONF_TRANSPORT]
    if transport[CONF_BLE]:
        zephyr_add_prj_conf("MCUMGR_TRANSPORT_BT", True)
        zephyr_add_prj_conf("MCUMGR_TRANSPORT_BT_REASSEMBLY", True)

        # NCS-only sample Kconfig (undefined in mainline Zephyr -- EFR32MG24 is the
        # first supported variant that isn't NCS-based, and mainline treats an
        # undefined-symbol assignment as a fatal Kconfig warning).
        if CORE.is_nrf52 or zephyr_framework_type() == "ncs":
            zephyr_add_prj_conf("NCS_SAMPLE_MCUMGR_BT_OTA_DFU_SPEEDUP", True)
            request_ble_l2cap_mtu(498)  # matches NCS_SAMPLE_MCUMGR_BT_OTA_DFU_SPEEDUP
    if transport[CONF_UDP]:
        ipv4 = CORE.config[network.DOMAIN][network.CONF_ENABLE_IPV4]
        zephyr_add_prj_conf("NET_SOCKETS", True)
        zephyr_add_prj_conf("MCUMGR_TRANSPORT_UDP", True)
        zephyr_add_prj_conf("MCUMGR_TRANSPORT_UDP_IPV6", True)
        zephyr_add_prj_conf("MCUMGR_TRANSPORT_UDP_IPV4", ipv4)
        # The largest frame the host sends; the default 1500 MTU and 2048 B buffers waste RAM
        udp_mtu = SMP_UDP_LINK_MTU - (IPV4_UDP_HEADERS if ipv4 else IPV6_UDP_HEADERS)
        zephyr_add_prj_conf("MCUMGR_TRANSPORT_UDP_MTU", udp_mtu)
        if not transport[CONF_BLE]:
            # BLE sets its own buffer size; UDP needs only room for one frame
            zephyr_add_prj_conf("MCUMGR_TRANSPORT_NETBUF_SIZE", udp_mtu)
    if CONF_HARDWARE_UART in transport:
        zephyr_add_prj_conf("SERIAL", True)
        uart_name = (
            _zephyr_uart_to_code()
            if CORE.using_toolchain_zephyr
            else UARTS[transport[CONF_HARDWARE_UART]][0]
        )
        zephyr_add_prj_conf("MCUMGR_TRANSPORT_UART", True)
        # The mcumgr serial driver; MCUMGR_TRANSPORT_UART depends on it and is dropped without it
        zephyr_add_prj_conf("UART_MCUMGR", True)
        zephyr_add_prj_conf("BASE64", True)
        zephyr_add_prj_conf("CONSOLE", True)
        zephyr_add_overlay(
            f"""
                / {{
                    chosen {{
                        zephyr,uart-mcumgr = &{uart_name};
                    }};
                }};
                """
        )
    if CONF_STATUS in config:
        pin_conf = config[CONF_STATUS][CONF_PIN]
        pin_num = pin_conf[CONF_NUMBER]
        port = pin_num // 32
        pin_in_port = pin_num % 32
        active_flag = (
            "GPIO_ACTIVE_LOW" if pin_conf[CONF_INVERTED] else "GPIO_ACTIVE_HIGH"
        )
        zephyr_add_prj_conf("MCUBOOT_INDICATION_LED", True, image="mcuboot")
        zephyr_add_overlay(
            f"""
                #include <dt-bindings/gpio/gpio.h>
                / {{
                    mcuboot_leds {{
                        compatible = "gpio-leds";
                        mcuboot_led0: mcuboot_led0 {{
                            gpios = <&gpio{port} {pin_in_port} {active_flag}>;
                        }};
                    }};
                    aliases {{
                        mcuboot-led0 = &mcuboot_led0;
                    }};
                }};
                """,
            image="mcuboot",
        )
    if CORE.framework_version >= cv.Version(2, 9, 2):
        zephyr_data()[KEY_SYSBUILD] = True

    bootloader = zephyr_data()[KEY_BOOTLOADER]
    if bootloader != BOOTLOADER_MCUBOOT:
        # Derive partition addresses from the sections registered with the
        # Partition Manager (moved in testing mode) so that the DTS flash map
        # matches what it produces:
        #   MCUboot sits immediately after the SoftDevice, then slot0, then slot1,
        #   which ends at the lowest section reserved above (bootloader, coredump).
        # the Zephyr RTOS nrf52 variant never registers PM static sections
        sections = zephyr_data()[KEY_PM_STATIC] or BOOTLOADER_CONFIG[bootloader]
        mcuboot_size = 0x9000
        sd_end = next(s.end_address for s in sections if "SoftDevice" in s.name)
        top = min(s.address for s in sections if s.address >= sd_end)
        slot0_start = sd_end + mcuboot_size
        # Align slot size down to a 4 KB sector boundary
        slot_size = (top - slot0_start) // 2 // FLASH_SECTOR_SIZE * FLASH_SECTOR_SIZE
        slot1_start = slot0_start + slot_size

        def _mcuboot_partition_overlay() -> str:
            def part(name: str, start: int, size: int) -> str:
                return f"""
                {name}: partition@{start:x} {{
                    reg = <0x{start:x} 0x{size:x}>;
                }};"""

            return f"""
                /delete-node/ &boot_partition;
                /delete-node/ &storage_partition;
                /delete-node/ &code_partition;
                /delete-node/ &reserved_partition_0;

                &flash0 {{
                    partitions {{
                        compatible = "fixed-partitions";
                        #address-cells = <1>;
                        #size-cells = <1>;
                        {part("slot0_partition", slot0_start, slot_size)}
                        {part("slot1_partition", slot1_start, slot_size)}
                    }};
                }};
            """

        def _code_partition_overlay() -> str:
            return """
                / {
                    chosen {
                        zephyr,code-partition = &slot0_partition;
                    };
                };
                """

        zephyr_add_overlay(_mcuboot_partition_overlay())
        zephyr_add_overlay(_mcuboot_partition_overlay(), "mcuboot")
        zephyr_add_overlay(_code_partition_overlay())
        zephyr_add_overlay(_code_partition_overlay(), "mcuboot")
        # mcuboot is second bootloader. It's only task is to swap partitions.
        # recovery can be done by first bootloader. Keep it small.
        zephyr_add_overlay(
            """
                &zephyr_udc0 {
                    status = "disabled";
                };
            """,
            "mcuboot",
        )
        zephyr_add_prj_conf("USB_DEVICE_STACK", False, image="mcuboot")
        zephyr_add_prj_conf("CONSOLE", False, image="mcuboot")
        zephyr_add_prj_conf(
            "PM_PARTITION_SIZE_MCUBOOT", HexValue(mcuboot_size), image="mcuboot"
        )
