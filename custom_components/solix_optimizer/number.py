"""Number entities for live tuning of SolixHA power guardrails and economics."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SolixOptimizerCoordinator


def _device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="SolixHA Battery Optimizer",
        manufacturer="SolixHA",
        model="Deterministic LP Optimizer",
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up SolixHA runtime tuning numbers."""
    coord: SolixOptimizerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            SolixMaxChargePowerNumber(coord, entry),
            SolixMaxDischargePowerNumber(coord, entry),
            SolixMinSocNumber(coord, entry),
            SolixDegradationCostNumber(coord, entry),
            SolixMinProfitMarginNumber(coord, entry),
        ]
    )


class _BaseSolixNumber(CoordinatorEntity[SolixOptimizerCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: SolixOptimizerCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_icon = icon
        self._attr_device_info = _device_info(entry)


class SolixMaxChargePowerNumber(_BaseSolixNumber):
    """Variable Max AC Charge Power (W), dynamically bounded by connection-group guardrail."""

    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_native_min_value = 0.0
    _attr_native_step = 100.0

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator, entry, "max_charge_power", "Max Charge Power", "mdi:battery-charging"
        )

    @property
    def native_max_value(self) -> float:
        return self.coordinator.battery.hard_max_power_w

    @property
    def native_value(self) -> float:
        return round(self.coordinator.battery.max_charge_power_w)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_battery_param(max_charge_power_w=value)


class SolixMaxDischargePowerNumber(_BaseSolixNumber):
    """Variable Max AC Discharge Power (W), dynamically bounded by connection-group guardrail."""

    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_native_min_value = 0.0
    _attr_native_step = 100.0

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "max_discharge_power",
            "Max Discharge Power",
            "mdi:battery-arrow-down",
        )

    @property
    def native_max_value(self) -> float:
        return self.coordinator.battery.hard_max_power_w

    @property
    def native_value(self) -> float:
        return round(self.coordinator.battery.max_discharge_power_w)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_battery_param(max_discharge_power_w=value)


class SolixMinSocNumber(_BaseSolixNumber):
    """Minimum Reserve SoC (%)."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0.0
    _attr_native_max_value = 80.0
    _attr_native_step = 1.0

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "min_soc", "Minimum Reserve SoC", "mdi:battery-low")

    @property
    def native_value(self) -> float:
        return round(self.coordinator.battery.min_soc_pct, 1)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_battery_param(min_soc_pct=value)


class SolixDegradationCostNumber(_BaseSolixNumber):
    """Battery cycle degradation wear cost (€/kWh)."""

    _attr_native_unit_of_measurement = "€/kWh"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 0.30
    _attr_native_step = 0.005

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator, entry, "degradation_cost", "Cycle Degradation Cost", "mdi:battery-heart"
        )

    @property
    def native_value(self) -> float:
        return round(self.coordinator.battery.degradation_cost_eur_kwh, 4)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_battery_param(degradation_cost_eur_kwh=value)


class SolixMinProfitMarginNumber(_BaseSolixNumber):
    """Optional extra minimum profit hurdle (€/kWh) above RTE and degradation."""

    _attr_native_unit_of_measurement = "€/kWh"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 0.20
    _attr_native_step = 0.005

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "min_profit_margin",
            "Min Extra Profit Margin",
            "mdi:cash-plus",
        )

    @property
    def native_value(self) -> float:
        return round(self.coordinator.battery.min_profit_margin_eur_kwh, 4)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_battery_param(min_profit_margin_eur_kwh=value)
