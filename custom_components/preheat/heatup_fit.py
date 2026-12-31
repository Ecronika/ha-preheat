"""Heat-up fit: thermal mass and outdoor loss from recorded heat-ups.

Standard library only and no Home Assistant imports, so other projects can reuse it as is.
"""
from __future__ import annotations

from collections.abc import Sequence
from statistics import median

MASS_MIN, MASS_MAX = 1.0, 480.0  # min/K
LOSS_MIN, LOSS_MAX = 0.0, 50.0  # min/K
MASS_RIDGE = 0.5  # pulls mass towards the median rate of the samples
LOSS_RIDGE = 500.0  # pulls loss towards 0 unless the data support an outdoor term


def fit_heatup(
    samples: Sequence[tuple[float, float, float | None]], deadtime: float
) -> tuple[float, float]:
    """Return (mass, loss) for duration = deadtime + mass * rise + loss * outdoor_delta.

    Ridge least squares with both values >= 0. `samples` are (duration_min, rise_k,
    outdoor_delta_k or None if unknown): at least one, each with rise_k > 0.
    """
    outdoor = median([o for _, _, o in samples if o is not None] or [0.0])
    y = [max(0.0, duration - deadtime) for duration, _, _ in samples]
    a = [rise for _, rise, _ in samples]
    b = [outdoor if o is None else o for _, _, o in samples]

    saa = sum(v * v for v in a) + MASS_RIDGE
    sbb = sum(v * v for v in b) + LOSS_RIDGE
    sab = sum(v * w for v, w in zip(a, b))
    say = sum(v * w for v, w in zip(a, y)) + MASS_RIDGE * median(w / v for v, w in zip(a, y))
    sby = sum(v * w for v, w in zip(b, y))

    det = saa * sbb - sab * sab  # > 0 thanks to the ridge terms
    mass = (say * sbb - sby * sab) / det
    loss = (sby * saa - say * sab) / det
    if loss < 0:
        mass, loss = say / saa, 0.0
    elif mass < 0:
        mass, loss = 0.0, sby / sbb

    return min(MASS_MAX, max(MASS_MIN, mass)), min(LOSS_MAX, max(LOSS_MIN, loss))
