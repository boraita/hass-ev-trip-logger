"""Grid / solar split of a home charge: pure maths, storage and wiring."""
from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.ev_trip_logger.const import (
    CONF_BATTERY,
    CONF_BATTERY_CAPACITY,
    CONF_CHARGE_SENSOR,
    CONF_ENERGY_PRICE,
    CONF_GRID_ENERGY_SENSOR,
    CONF_IDLE_TIMEOUT,
    CONF_MIN_TRIP_DISTANCE,
    CONF_NAME,
    CONF_ODOMETER,
    CONF_SOLAR_ENERGY_PRICE,
    CONF_SOLAR_ENERGY_SENSOR,
    CONF_VEHICLE_ON,
    DOMAIN,
)
from custom_components.ev_trip_logger.energy_origin import (
    counter_delta_kwh,
    split_cost,
    state_kwh,
)
from custom_components.ev_trip_logger.storage import ChargeRecord, TripStorage

ODO = "sensor.odometer"
BAT = "sensor.battery"
VOK = "binary_sensor.vehicle_on"
CHG = "binary_sensor.charging"
GRID = "sensor.wallbox_car_energy_grid"
SOLAR = "sensor.wallbox_car_energy_solar"


def _state(value: str, unit: str | None = "kWh") -> SimpleNamespace:
    attributes = {"unit_of_measurement": unit} if unit else {}
    return SimpleNamespace(state=value, attributes=attributes)


def test_state_kwh_converts_units_and_rejects_non_numbers() -> None:
    assert state_kwh(_state("12.5")) == 12.5
    assert state_kwh(_state("2500", "Wh")) == 2.5
    assert state_kwh(_state("0.004", "MWh")) == 4.0
    assert state_kwh(_state("7", None)) == 7.0
    assert state_kwh(_state("unavailable")) is None


def test_counter_delta_is_last_minus_first() -> None:
    assert counter_delta_kwh([100.0, None, 103.5, 108.0]) == 8.0
    # The counter only changes while charging: one sample means no growth.
    assert counter_delta_kwh([100.0]) == 0.0
    assert counter_delta_kwh([None, None]) is None
    assert counter_delta_kwh([]) is None


def test_counter_delta_survives_a_reset_inside_the_window() -> None:
    # 100 → 104, reset to 0, then 0 → 3: 7 kWh were delivered.
    assert counter_delta_kwh([100.0, 104.0, 0.0, 3.0]) == 7.0


def test_split_cost_prices_each_origin() -> None:
    assert split_cost(10.0, 5.0, 0.30) == pytest.approx(3.0)
    assert split_cost(10.0, 5.0, 0.30, 0.10) == pytest.approx(3.5)
    # A counter glitch must never produce a negative amount of money.
    assert split_cost(-1.0, 5.0, 0.30) == 0.0


@pytest.fixture
async def storage(hass: HomeAssistant) -> TripStorage:
    s = TripStorage(hass, f"test_{uuid.uuid4().hex}")
    await s.async_init()
    return s


def _charge(**overrides) -> ChargeRecord:
    now = dt_util.now()
    values = {
        "started_at": now - timedelta(hours=2),
        "ended_at": now,
        "kwh": 19.0,
        "price_per_kwh": 0.30,
        "total_cost": 5.70,
        "currency": "EUR",
        "soc_start": 50.0,
        "soc_end": 80.0,
        "location": "home",
        "notes": None,
    }
    values.update(overrides)
    return ChargeRecord(**values)


async def test_new_charge_has_no_split(storage: TripStorage) -> None:
    charge_id = await storage.async_insert_charge(_charge())
    stored = await storage.async_get_charge_by_id(charge_id)
    assert stored.grid_energy_kwh is None
    assert stored.solar_energy_kwh is None


async def test_set_origin_stores_split_and_reprices(storage: TripStorage) -> None:
    charge_id = await storage.async_insert_charge(_charge())
    updated = await storage.async_set_charge_energy_origin(
        charge_id, 8.0, 12.0, 2.40,
    )
    assert updated.grid_energy_kwh == 8.0
    assert updated.solar_energy_kwh == 12.0
    assert updated.total_cost == pytest.approx(2.40)
    # €/kWh stays consistent with the money paid over the battery kWh.
    assert updated.price_per_kwh == pytest.approx(2.40 / 19.0)
    assert updated.to_dict()["solar_energy_kwh"] == 12.0


async def test_set_origin_without_cost_keeps_the_price(
    storage: TripStorage,
) -> None:
    charge_id = await storage.async_insert_charge(_charge())
    updated = await storage.async_set_charge_energy_origin(
        charge_id, 8.0, 12.0, None,
    )
    assert updated.grid_energy_kwh == 8.0
    assert updated.total_cost == pytest.approx(5.70)
    assert updated.price_per_kwh == pytest.approx(0.30)


async def test_set_origin_on_missing_charge_returns_none(
    storage: TripStorage,
) -> None:
    assert await storage.async_set_charge_energy_origin(999, 1.0, 1.0, 0.3) is None


async def _setup(hass: HomeAssistant, **overrides) -> MockConfigEntry:
    hass.states.async_set(ODO, "1000")
    hass.states.async_set(BAT, "60")
    hass.states.async_set(VOK, STATE_OFF)
    hass.states.async_set(CHG, STATE_OFF)
    data = {
        CONF_NAME: "Test EV",
        CONF_ODOMETER: ODO,
        CONF_BATTERY: BAT,
        CONF_VEHICLE_ON: VOK,
        CONF_CHARGE_SENSOR: CHG,
        CONF_BATTERY_CAPACITY: 60.0,
        CONF_MIN_TRIP_DISTANCE: 0.5,
        CONF_IDLE_TIMEOUT: 1,
        CONF_ENERGY_PRICE: 0.30,
    }
    data.update(overrides)
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Test EV")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _run_a_charge(hass: HomeAssistant) -> None:
    hass.states.async_set(CHG, STATE_ON)
    await hass.async_block_till_done()
    hass.states.async_set(BAT, "90")
    await hass.async_block_till_done()
    hass.states.async_set(CHG, STATE_OFF)
    await hass.async_block_till_done()


async def test_split_is_scheduled_after_a_home_charge(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = await _setup(
        hass,
        **{CONF_GRID_ENERGY_SENSOR: GRID, CONF_SOLAR_ENERGY_SENSOR: SOLAR},
    )
    coordinator = hass.data[DOMAIN][entry.entry_id]
    calls: list[int] = []

    async def _fake_split(*, charge_id: int, **_kw):
        calls.append(charge_id)

    monkeypatch.setattr(
        coordinator, "async_split_charge_origin_service", _fake_split,
    )
    await _run_a_charge(hass)
    charge_id = coordinator.last_charge.charge_id
    assert charge_id is not None
    # Deferred: the wallbox publishes its final counters after the close.
    assert calls == []
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
    await hass.async_block_till_done()
    assert calls == [charge_id]


async def test_no_split_without_both_counters(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = await _setup(hass, **{CONF_GRID_ENERGY_SENSOR: GRID})
    coordinator = hass.data[DOMAIN][entry.entry_id]
    calls: list[int] = []

    async def _fake_split(*, charge_id: int, **_kw):
        calls.append(charge_id)

    monkeypatch.setattr(
        coordinator, "async_split_charge_origin_service", _fake_split,
    )
    await _run_a_charge(hass)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
    await hass.async_block_till_done()
    assert calls == []
    assert await coordinator.async_split_charge_origin_service(charge_id=1) is None


async def test_split_service_prices_grid_and_solar(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = await _setup(
        hass,
        **{
            CONF_GRID_ENERGY_SENSOR: GRID,
            CONF_SOLAR_ENERGY_SENSOR: SOLAR,
            CONF_SOLAR_ENERGY_PRICE: 0.05,
        },
    )
    coordinator = hass.data[DOMAIN][entry.entry_id]
    charge_id = await coordinator.storage.async_insert_charge(_charge())
    growth = {GRID: 8.0, SOLAR: 12.0}

    async def _fake_growth(entity_id, _start, _end):
        return growth[entity_id]

    monkeypatch.setattr(coordinator, "_async_counter_growth_kwh", _fake_growth)
    updated = await coordinator.async_split_charge_origin_service(
        charge_id=charge_id,
    )
    assert updated.grid_energy_kwh == 8.0
    assert updated.solar_energy_kwh == 12.0
    # 8 kWh at the 0.30 already on the row + 12 kWh at 0.05.
    assert updated.total_cost == pytest.approx(8.0 * 0.30 + 12.0 * 0.05)

    # No energy through the wallbox (a charge away from home): untouched.
    other_id = await coordinator.storage.async_insert_charge(_charge())
    growth.update({GRID: 0.0, SOLAR: 0.0})
    assert (
        await coordinator.async_split_charge_origin_service(charge_id=other_id)
        is None
    )
    untouched = await coordinator.storage.async_get_charge_by_id(other_id)
    assert untouched.total_cost == pytest.approx(5.70)
    assert untouched.grid_energy_kwh is None
