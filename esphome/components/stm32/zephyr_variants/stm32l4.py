import esphome.codegen as cg
from esphome.components.zephyr.const import (
    ADVANCED_SCHEMA,
    BOOTLOADER_MCUBOOT,
    BOOTLOADER_SCHEMA,
    CONF_BOOTLOADER,
    CONF_RUNNER,
    KEY_BOOTLOADER,
)
from esphome.components.zephyr.dts_lookup import node_status
from esphome.components.zephyr.partitions import BootLayout
from esphome.components.zephyr.variants import (
    ZEPHYR_MAINLINE,
    ZephyrVariant,
    qualify_board,
    resolve_variant,
    set_variant_core_data,
)
import esphome.config_validation as cv
from esphome.const import (
    CONF_ADVANCED,
    CONF_BOARD,
    CONF_FRAMEWORK,
    CONF_SOURCE,
    ThreadModel,
    Toolchain,
)
from esphome.types import ConfigType

from ..const import VARIANT_STM32L4
from . import stm32_family

# Bare name; no SoC/qualifier segment needed -- upstream's board.yml declares a single
# SoC for this board (stm32l476xx), so qualify_board() is a no-op here (soc= is left
# unset below).
_DEFAULT_BOARD = "nucleo_l476rg"

# nucleo_l476rg's stock board has no slot0/slot1 partitions -- MCUboot is opt-in, same
# shape as rp2040.py/ra4m1.py: anyone choosing it supplies their own fully-qualified
# board and MCUboot-shaped partition overlay.
_ADVANCED_SCHEMA: cv.Schema = ADVANCED_SCHEMA.extend(BOOTLOADER_SCHEMA)

VARIANT: ZephyrVariant = ZephyrVariant(
    name=VARIANT_STM32L4,
    family_module=stm32_family,
    manifest=ZEPHYR_MAINLINE,
    # Resets from the start of flash (nucleo_l476rg.dts has no code partition).
    boot=BootLayout(0x0),
    valid_toolchains=(Toolchain.ZEPHYR,),
    toolchain="arm-zephyr-eabi",
    rng_compat="st,stm32-rng",
    soc_series="stm32l4x",
    transports=frozenset(),
    swap_methods=frozenset({"move", "offset"}),
    # STM32 GPIO controllers are 16 pins/port (dts/bindings/gpio/st,stm32-gpio.yaml's
    # ngpios defaults to 16), labeled gpioa..gpioh in devicetree -- not Nordic/Espressif's
    # flat gpio0/gpio1 numeric scheme. The full a-h range covers every STM32L4 board, even
    # though the default board (nucleo_l476rg) only wires up a/b/c/h in its SoC dtsi;
    # requesting a port absent from a given board's DTS fails at DTS-compile time with a
    # clear error, the same class of failure an out-of-range pin already produces.
    gpio_port_width=16,
    gpio_port_labels=("a", "b", "c", "d", "e", "f", "g", "h"),
    # wdt_iwdg_stm32.c's IWDG_PRESCALER_MAX is 256 on L4 (stm32l4xx_ll_iwdg.h has no
    # LL_IWDG_PRESCALER_1024), reload max 4095, LSI 32kHz (dts/arm/st/l4/stm32l4.dtsi):
    # 4095 x 256 / 32000 =~ 32.76s real ceiling, below the generic 60s schema max.
    watchdog_max_timeout_ms=32000,
    die_temp_nodes=("die_temp", "adc1", "adc123_common"),
    compatible_watchdogs=("st,stm32-watchdog",),
)


def config_schema(config: ConfigType) -> ConfigType:
    config = dict(config)
    if CONF_BOARD not in config:
        config[CONF_BOARD] = _DEFAULT_BOARD
    config[CONF_FRAMEWORK][CONF_ADVANCED] = _ADVANCED_SCHEMA(
        config[CONF_FRAMEWORK].get(CONF_ADVANCED, {})
    )
    bootloader = config[CONF_FRAMEWORK][CONF_ADVANCED][CONF_BOOTLOADER]
    config[CONF_BOARD] = qualify_board(VARIANT, config[CONF_BOARD])
    resolved = resolve_variant(VARIANT, config)
    set_variant_core_data(
        resolved,
        config,
        bootloader=bootloader if bootloader == BOOTLOADER_MCUBOOT else "",
        sdk_source=config[CONF_FRAMEWORK].get(CONF_SOURCE),
        runner=config[CONF_FRAMEWORK][CONF_ADVANCED].get(CONF_RUNNER),
    )
    return config


def to_code(config: ConfigType) -> None:
    from esphome.components.zephyr import (
        zephyr_add_overlay,
        zephyr_add_prj_conf,
        zephyr_add_sysbuild_conf,
        zephyr_data,
        zephyr_entropy_to_code,
        zephyr_setup_preferences,
    )

    cg.add_build_flag("-DUSE_ZEPHYR_VARIANT_STM32L4")
    cg.add_define("ESPHOME_BOARD", config[CONF_BOARD])
    cg.add_define("ESPHOME_MANUFACTURER", "STMicroelectronics")
    cg.add_define("ESPHOME_VARIANT", "STM32L4")
    cg.add_define(ThreadModel.MULTI_ATOMICS)
    zephyr_setup_preferences()
    zephyr_add_prj_conf("REBOOT", True)
    # get_mac_address_raw() (zephyr/core.cpp) derives the MAC from the unique ID via hwinfo.
    zephyr_add_prj_conf("HWINFO", True)
    zephyr_entropy_to_code(VARIANT.rng_compat)
    board = config[CONF_BOARD]
    # Boards that leave the RNG off may leave its 48 MHz clock off too
    if node_status(board, "rng") != "okay":
        if node_status(board, "clk_hsi48") is not None:
            zephyr_add_overlay('&clk_hsi48 { status = "okay"; };')
        else:
            zephyr_add_overlay('&clk_msi { status = "okay"; msi-range = <11>; };')

    if zephyr_data()[KEY_BOOTLOADER] == BOOTLOADER_MCUBOOT:
        zephyr_add_sysbuild_conf("BOOTLOADER_MCUBOOT", True)
        # sysbuild's own BOOT_SIGNATURE_TYPE choice overrides a per-image setting.
        zephyr_add_sysbuild_conf("BOOT_SIGNATURE_TYPE_ECDSA_P256", True)
