from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from esphome import automation, pins
import esphome.codegen as cg
from esphome.components import output
from esphome.components.nrf52.const import DEFAULT_PWM, VARIANT_PWM, VariantPWM
from esphome.components.nrf52.framework import get_nrf52_variant
from esphome.components.output import DOMAIN as OUTPUT_DOMAIN
from esphome.components.zephyr import (
    zephyr_add_overlay_builder,
    zephyr_add_prj_conf,
    zephyr_variant,
    zephyr_variant_family_name,
)
import esphome.config_validation as cv
from esphome.const import (
    CONF_ALLOW_OTHER_USES,
    CONF_FREQUENCY,
    CONF_ID,
    CONF_INVERTED,
    CONF_NUMBER,
    CONF_PIN,
)
from esphome.core import CORE, core_data_accessor
import esphome.final_validate as fv
from esphome.types import ConfigType

DEPENDENCIES = ["zephyr"]
DOMAIN = "zephyr_pwm"

zephyr_pwm_ns = cg.esphome_ns.namespace("zephyr_pwm")
ZephyrPWMChannel = zephyr_pwm_ns.class_(
    "ZephyrPWMChannel", output.FloatOutput, cg.Component
)
validate_frequency = cv.All(cv.frequency, cv.float_range(min=3.815, max=1e7))


def _pin_schema(value: Any) -> ConfigType:
    value = pins.internal_gpio_output_pin_schema(value)
    if value.get(CONF_ALLOW_OTHER_USES, False):
        raise cv.Invalid("allow_other_uses is not supported for zephyr_pwm pins")
    return value


def _get_variant_pwm() -> VariantPWM:
    return VARIANT_PWM.get(get_nrf52_variant(), DEFAULT_PWM)


def _validate_variant(config: ConfigType) -> ConfigType:
    """Reject chips without PWM, and nRF54L pins outside the power domain of the PWM instances."""
    if not CORE.is_nrf52:
        return config
    variant_pwm = _get_variant_pwm()
    if not variant_pwm.labels:
        raise cv.Invalid(f"{get_nrf52_variant()} has no PWM peripheral")
    if (ports := variant_pwm.ports) is None:
        return config
    port, pin = divmod(config[CONF_PIN][CONF_NUMBER], 32)
    if port not in ports:
        allowed = " or ".join(f"P{p}" for p in ports)
        raise cv.Invalid(
            f"P{port}.{pin:02d} is not in the power domain of the PWM peripherals; "
            f"use a pin on {allowed}",
            [CONF_PIN],
        )
    return config


def _pwm_node_labels() -> list[str]:
    """Devicetree node labels of this target's PWM peripheral instances.

    platform: nrf52 predates the variant registry and takes them from its own VARIANT_PWM.
    """
    if CORE.is_nrf52:
        return list(_get_variant_pwm().labels)
    return zephyr_variant().pwm_node_labels


def _pwm_pin_map() -> dict[int, tuple[int, int]]:
    """GPIO -> (block index, local channel) for variants whose PWM pins are wired
    to one fixed hardware position each. Empty for variants using the free
    allocator instead (nrf52/nordic)."""
    if CORE.is_nrf52:
        return {}
    return zephyr_variant().pwm_pin_map


def _only_on_pwm_hardware(value):
    if CORE.is_nrf52:
        return value
    if CORE.using_zephyr:
        family = zephyr_variant_family_name()
        if family in ("nordic", "rpi_pico") and _pwm_node_labels():
            return value
        if family == "renesas" and _pwm_pin_map():
            return value
    raise cv.Invalid(
        "zephyr_pwm is only available on platform: nrf52, or when using the zephyr "
        "framework with a variant that has PWM hardware wired up"
    )


CONFIG_SCHEMA = cv.All(
    output.FLOAT_OUTPUT_SCHEMA.extend(
        {
            cv.Required(CONF_ID): cv.declare_id(ZephyrPWMChannel),
            cv.Required(CONF_PIN): _pin_schema,
            cv.Optional(CONF_FREQUENCY, default="1kHz"): validate_frequency,
        }
    ).extend(cv.COMPONENT_SCHEMA),
    _only_on_pwm_hardware,
    _validate_variant,
)


def _pwm_channels_per_block() -> int:
    """Channels per PWM block on this target's hardware.

    platform: nrf52 predates the variant registry (see _pwm_node_labels' docstring),
    so its channel count is hardcoded here too: 4, Nordic's NRF_PWM peripheral IP
    block, consistent across nRF52/nRF54L.
    """
    if CORE.is_nrf52:
        return 4
    return zephyr_variant().pwm_channels_per_block


@dataclass
class PWMBlock:
    id: int
    period_ns: int
    pins: list[int]


@dataclass
class ZephyrPWMData:
    pwm_blocks: list[PWMBlock] = field(default_factory=list)


_get_data = core_data_accessor(DOMAIN, ZephyrPWMData)


def _rpi_pico_pwm_slice_channel(pin: int) -> tuple[int, int]:
    """RP2040/RP2350's fixed GPIO -> (slice, local channel A=0/B=1) mapping.

    8 slices, 2 channels each, repeating every 16 pins -- confirmed against
    upstream Zephyr's rpi-pico-pinctrl-common.h, which enumerates this exact
    mapping for P0-P29 (the full range this variant's gpio_port_width=30 exposes).
    """
    return (pin // 2) % 8, pin % 2


def _allocate_blocks_free(
    zephyr_pwm_conf: list[ConfigType],
    block_count: int,
    channels_per_block: int,
    one_port_per_block: bool,
) -> list[PWMBlock]:
    """Nordic-style allocation: any pin can be wired to any channel on any
    instance, so pack pins sharing a frequency into the same block greedily."""
    pwm_blocks: list[PWMBlock] = []
    for cfg in zephyr_pwm_conf:
        pin_number = cfg[CONF_PIN][CONF_NUMBER]
        period_ns = int(1e9 / cfg[CONF_FREQUENCY])
        pwm_block = next(
            (
                block
                for block in pwm_blocks
                if block.period_ns == period_ns
                and len(block.pins) < channels_per_block
                and (not one_port_per_block or block.pins[0] // 32 == pin_number // 32)
            ),
            None,
        )
        if pwm_block is None:
            if len(pwm_blocks) >= block_count:
                same_port = " and GPIO port" if one_port_per_block else ""
                raise cv.Invalid(
                    f"Only {block_count} PWM blocks with a distinct frequency{same_port} and "
                    f"{channels_per_block} channels each are supported on this hardware"
                )
            pwm_block = PWMBlock(id=len(pwm_blocks), period_ns=period_ns, pins=[])
            pwm_blocks.append(pwm_block)
        pwm_block.pins.append(pin_number)
    return pwm_blocks


def _allocate_blocks_fixed(
    zephyr_pwm_conf: list[ConfigType],
    resolve: Callable[[int], tuple[int, int] | None],
) -> list[PWMBlock]:
    """RP2040/RP2350/RA4M1-style allocation: each pin's block (hardware slice or
    GPT instance) is fixed by silicon wiring, not freely chosen -- group by that
    fixed block and reject pins sharing one block but requesting different
    frequencies (they'd share one physical counter/period register)."""
    blocks: dict[int, PWMBlock] = {}
    for cfg in zephyr_pwm_conf:
        pin_number = cfg[CONF_PIN][CONF_NUMBER]
        period_ns = int(1e9 / cfg[CONF_FREQUENCY])
        block_channel = resolve(pin_number)
        if block_channel is None:
            raise cv.Invalid(
                f"Pin {pin_number} does not have PWM hardware wired up on this variant"
            )
        block_id, _channel = block_channel
        block = blocks.get(block_id)
        if block is None:
            block = PWMBlock(id=block_id, period_ns=period_ns, pins=[])
            blocks[block_id] = block
        elif block.period_ns != period_ns:
            raise cv.Invalid(
                f"Pins {block.pins[0]} and {pin_number} share one PWM hardware "
                "counter and must use the same frequency"
            )
        block.pins.append(pin_number)
    return list(blocks.values())


def _allocate_blocks() -> None:
    zephyr_pwm_conf = fv.platform_entries(domain=OUTPUT_DOMAIN, platform=DOMAIN)

    if CORE.using_zephyr and zephyr_variant_family_name() == "rpi_pico":
        pwm_blocks = _allocate_blocks_fixed(
            zephyr_pwm_conf, _rpi_pico_pwm_slice_channel
        )
    elif CORE.using_zephyr and zephyr_variant_family_name() == "renesas":
        pwm_blocks = _allocate_blocks_fixed(zephyr_pwm_conf, _pwm_pin_map().get)
    else:
        # The nRF54L GPIO chapter says a peripheral cannot mix pins from different ports
        pwm_blocks = _allocate_blocks_free(
            zephyr_pwm_conf,
            len(_pwm_node_labels()),
            _pwm_channels_per_block(),
            CORE.is_nrf52 and _get_variant_pwm().ports is not None,
        )

    _get_data().pwm_blocks = pwm_blocks


def _final_validate(config: ConfigType) -> None:
    _allocate_blocks()


FINAL_VALIDATE_SCHEMA = _final_validate


def _rpi_pico_pwm_pinmux(pin: int) -> str:
    """Zephyr's PWM_<slice><A|B>_P<pin> pinctrl macro name for a given GPIO."""
    slice_id, channel = _rpi_pico_pwm_slice_channel(pin)
    return f"PWM_{slice_id}{'A' if channel == 0 else 'B'}_P{pin}"


def _overlay_pwm_rpi_pico(pwm_blocks: list[PWMBlock]) -> str:
    """RP2040/RP2350 overlay: a single "pwm" controller node, not one node per
    block -- each block is a hardware slice (2 channels sharing one period)
    addressed by global channel number, all pinmux'd together in one shared
    pinctrl group. No "sleep" pinctrl state: unlike Nordic's psels,
    low-power-enable isn't a supported property on this pinctrl binding."""
    pinmuxes = ", ".join(
        f"<{_rpi_pico_pwm_pinmux(pin)}>" for block in pwm_blocks for pin in block.pins
    )
    return f"""
        &pwm {{
            status = "okay";
            pinctrl-0 = <&pwm_default_custom>;
            pinctrl-names = "default";
        }};

        &pinctrl {{
            pwm_default_custom: pwm_default_custom {{
                group1 {{
                    pinmux = {pinmuxes};
                }};
            }};
        }};"""


def _overlay_pwm_renesas(pwm_blocks: list[PWMBlock], labels: list[str]) -> str:
    """RA4M1 overlay: one node per GPT instance (like Nordic), but only a single
    "default" pinctrl state -- low-power-enable isn't a supported property on
    this pinctrl binding, matching ek_ra4m1's own pwm1 example."""
    pin_map = _pwm_pin_map()
    overlay_parts = []

    overlay_parts.extend(
        f"""
        &{labels[block.id]} {{
            status = "okay";
            pinctrl-0 = <&{labels[block.id]}_default_custom>;
            pinctrl-names = "default";
        }};"""
        for block in pwm_blocks
    )

    pinctls = []
    for block in pwm_blocks:
        label = labels[block.id]
        # RA_PSEL_GPT1 is the GTIOCnA/B pin function for every GPT channel, not channel 1.
        psels = ", ".join(
            f"<RA_PSEL(RA_PSEL_GPT1, {pin // 16}, {pin % 16})>"
            for pin in sorted(block.pins, key=lambda pin: pin_map[pin][1])
        )
        pinctls.append(f"""
            {label}_default_custom: {label}_default_custom {{
                group1 {{
                    psels = {psels};
                }};
            }};""")

    overlay_parts.append(f"""
        &pinctrl {{
         {"\n".join(pinctls)}
        }};""")
    return "\n".join(overlay_parts)


def _overlay_pwm_nordic(pwm_blocks: list[PWMBlock], labels: list[str]) -> str:
    overlay_parts = []

    overlay_parts.extend(
        f"""
        &{labels[block.id]} {{
            status = "okay";
            pinctrl-0 = <&{labels[block.id]}_default_custom>;
            pinctrl-1 = <&{labels[block.id]}_sleep_custom>;
            pinctrl-names = "default", "sleep";
        }};"""
        for block in pwm_blocks
    )

    pinctls = []
    for block in pwm_blocks:
        label = labels[block.id]
        psels = ", ".join(
            f"<NRF_PSEL(PWM_OUT{channel_id}, {pin // 32}, {pin % 32})>"
            for channel_id, pin in enumerate(block.pins)
        )
        pinctls.append(f"""
            {label}_default_custom: {label}_default_custom {{
                group1 {{
                    psels = {psels};
                }};
            }};
            {label}_sleep_custom: {label}_sleep_custom {{
                group1 {{
                    psels = {psels};
                    low-power-enable;
                }};
            }};""")

    overlay_parts.append(f"""
        &pinctrl {{
         {"\n".join(pinctls)}
        }};""")
    return "\n".join(overlay_parts)


def _overlay_pwm() -> str:
    pwm_blocks: list[PWMBlock] = _get_data().pwm_blocks
    if CORE.using_zephyr:
        family = zephyr_variant_family_name()
        if family == "rpi_pico":
            return _overlay_pwm_rpi_pico(pwm_blocks)
        if family == "renesas":
            return _overlay_pwm_renesas(pwm_blocks, _pwm_node_labels())
    return _overlay_pwm_nordic(pwm_blocks, _pwm_node_labels())


async def to_code(config: ConfigType) -> None:
    zephyr_add_prj_conf("PWM", True)
    pin = config[CONF_PIN]
    pwm_blocks: list[PWMBlock] = _get_data().pwm_blocks
    pwm_block = next(
        (block for block in pwm_blocks if pin[CONF_NUMBER] in block.pins), None
    )
    if CORE.using_zephyr and zephyr_variant_family_name() == "rpi_pico":
        # RP2040/RP2350 share one "pwm" device across all blocks (slices), so the
        # driver's channel argument must be the pin's own real global slice*2+A/B
        # index -- not its position within the block, which is allocation order
        # and unrelated to the pin's actual fixed hardware channel.
        slice_id, local_channel = _rpi_pico_pwm_slice_channel(pin[CONF_NUMBER])
        channel_id = slice_id * 2 + local_channel
    elif CORE.using_zephyr and zephyr_variant_family_name() == "renesas":
        _, channel_id = _pwm_pin_map()[pin[CONF_NUMBER]]
    else:
        channel_id = pwm_block.pins.index(pin[CONF_NUMBER])

    zephyr_add_overlay_builder(_overlay_pwm)

    pin_inverted = pin.get(CONF_INVERTED, False)
    label = _pwm_node_labels()[pwm_block.id]
    var = cg.new_Pvariable(
        config[CONF_ID],
        cg.RawExpression(f"DEVICE_DT_GET_OR_NULL(DT_NODELABEL({label}))"),
        channel_id,
        pin_inverted,
        pwm_block.period_ns,
    )
    await cg.register_component(var, config)
    await output.register_output(var, config)


automation.register_apply_action(
    "output.zephyr_pwm.set_frequency",
    cv.Schema(
        {
            cv.Required(CONF_ID): cv.use_id(ZephyrPWMChannel),
            cv.Required(CONF_FREQUENCY): cv.templatable(validate_frequency),
        }
    ),
    automation.ApplyField(CONF_FREQUENCY, "update_frequency", cg.float_),
)
