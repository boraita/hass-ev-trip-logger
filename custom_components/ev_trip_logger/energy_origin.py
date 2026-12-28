"""Split a home charge between grid and solar energy, and price it.

A wallbox that follows the photovoltaic surplus delivers a mix of grid
and solar energy, and pricing the whole session at the grid tariff
overstates what the charge cost. When the wallbox (or its integration)
exposes two cumulative energy counters, one per origin, the growth of
each counter over the session window gives the split, and only the grid
share is paid at the grid tariff.

Pure functions, no Home Assistant imports: the coordinator feeds them
recorder samples and stores the result.
"""
from __future__ import annotations

import itertools
from collections.abc import Iterable
from typing import Any

# Multiplier to kWh for the units an energy counter can declare.
_UNIT_TO_KWH = {"wh": 0.001, "kwh": 1.0, "mwh": 1000.0}


def state_kwh(state_obj: Any) -> float | None:
    """Energy in kWh from one recorder state, or None when not numeric.

    `state_obj` is a Home Assistant State (or anything with `.state` and
    `.attributes`). The unit is read from `unit_of_measurement`; a
    missing or unknown unit is treated as kWh.
    """
    raw = getattr(state_obj, "state", None)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    attributes = getattr(state_obj, "attributes", None) or {}
    unit = str(attributes.get("unit_of_measurement") or "kWh").lower()
    return value * _UNIT_TO_KWH.get(unit, 1.0)


def counter_delta_kwh(readings: Iterable[float | None]) -> float | None:
    """Growth of a cumulative counter over a window, in kWh.

    `readings` are the counter values in time order, the first one being
    the value in effect when the window opened. None entries (unknown /
    unavailable) are skipped. Returns None when fewer than one reading
    is usable. A counter that was reset inside the window (last below
    first) is summed step by step, counting only the increases, so the
    energy delivered after the reset is not lost.
    """
    values = [value for value in readings if value is not None]
    if not values:
        return None
    delta = values[-1] - values[0]
    if delta >= 0:
        return delta
    return sum(
        later - earlier
        for earlier, later in itertools.pairwise(values)
        if later > earlier
    )


def split_cost(
    grid_kwh: float,
    solar_kwh: float,
    grid_price_per_kwh: float,
    solar_price_per_kwh: float = 0.0,
) -> float:
    """Money paid for a charge whose energy came from two origins.

    `grid_kwh` and `solar_kwh` are wallbox-side energies; the prices are
    in currency per kWh. `solar_price_per_kwh` is 0 for self-produced
    energy valued as free, or the feed-in tariff when the owner counts
    the export revenue given up.
    """
    return (
        max(grid_kwh, 0.0) * grid_price_per_kwh
        + max(solar_kwh, 0.0) * solar_price_per_kwh
    )
