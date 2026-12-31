"""Physics module for intelligent preheating."""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from .const import (
    DEFAULT_MASS_FACTOR,
    DEFAULT_LOSS_FACTOR,
)
from .heatup_fit import fit_heatup

_LOGGER = logging.getLogger(__name__)

from homeassistant.util import dt as dt_util
from datetime import timedelta
from .math_preheat import integrate_forecast

MIN_RISE = 0.3  # K, smaller rises are noise
MAX_HEATUP_SAMPLES = 14
MIN_HEATUP_SAMPLES = 3  # below this the previous mass/loss stay in use


def _valid_samples(raw) -> list[tuple]:
    """Usable stored heat-ups (duration, rise, outdoor delta or None); drops malformed ones."""
    samples = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue
        numbers = item[:2] if item[2] is None else item
        if all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in numbers) and item[1] >= MIN_RISE:
            samples.append(tuple(item))
    return samples[-MAX_HEATUP_SAMPLES:]


@dataclass
class ThermalModelData:
    """Holds the learned parameters."""
    mass_factor: float # Minutes to raise 1°C internally
    loss_factor: float # Additional minutes per 1°C difference to outside
    sample_count: int
    avg_error: float = 0.0 # Exponential Moving Average of absolute error used for quality metric
    deadtime: float = 0.0 # V3: Deadtime (Totzeit) in minutes
    heatup_samples: list | None = None # Recent heat-ups: (duration_min, rise_k, outdoor_delta_k | None)

class ThermalPhysics:
    """
    V2 Physics Model (Updated v2.7.1)
    
    Model: duration = deadtime + (mass * delta_t_in) + (loss * delta_t_out)
    Learning: mass and loss are refitted from the last 14 heat-ups (see heatup_fit).
    
    Parameters:
        mass_factor (float): Minutes to raise 1K internally [min/K]
            - Represents thermal capacity of room + furnishings
            - Typical: 10-300, depending on heating system and how far the valve opens
        
        loss_factor (float): Additional minutes per 1K outdoor delta [min/K]
            - Represents transmission losses through envelope
            - Physical: Inverse of (UA / Power) normalized to temp lift
            - 0 is normal: the term only grows if the heat-ups show an outdoor influence
            - V2 change: Previously scaled by (delta_t_in/2), now linear.
            - Migration: Old values are automatically reset to profile defaults.
        
        deadtime (float): System lag before heat reaches room [min]
            - Radiator inertia + valve response + piping delay
            - Typical: 5-15 min (radiators), 45-120 min (floor)
            
    Example:
        # Radiator system, 2K lift, 10K outdoor delta:
        # duration = 15 (deadtime) + 20*2 (mass) + 5*10 (loss) = 105 min
    """

    def __init__(self, data: ThermalModelData | None = None, 
                 profile_data: dict | None = None) -> None:
        """Initialize with existing data or defaults."""
        self._profile_data = profile_data
        self.heatup_samples = _valid_samples(getattr(data, "heatup_samples", None))
        
        # Load Defaults from Profile or Constants
        initial_mass = DEFAULT_MASS_FACTOR
        initial_deadtime = 0.0
        
        if profile_data:
            initial_mass = profile_data.get("default_mass", DEFAULT_MASS_FACTOR)
            initial_deadtime = profile_data.get("deadtime", 0.0)

        if data:
            self.mass_factor = data.mass_factor if data.mass_factor is not None else initial_mass
            self.loss_factor = data.loss_factor if data.loss_factor is not None else DEFAULT_LOSS_FACTOR
            self.sample_count = data.sample_count
            
            # Sanitize Avg Error and Deadtime (getattr returns None if attr is None!)
            d_err = getattr(data, "avg_error", 0.0)
            self.avg_error = d_err if d_err is not None else 0.0
            
            d_time = getattr(data, "deadtime", 0.0)
            self.deadtime = d_time if d_time is not None else 0.0
            
            # A deadtime of exactly 0.0 means "never measured" (the analyzer never reports 0
            # and the EMA cannot reach it), regardless of how many samples mass/loss have.
            # Use the profile default instead of silently dropping the deadtime term.
            if self.deadtime == 0.0 and profile_data:
                self.deadtime = initial_deadtime
        else:
            self.mass_factor = initial_mass
            self.loss_factor = DEFAULT_LOSS_FACTOR
            self.sample_count = 0
            self.avg_error = 0.0
            self.deadtime = initial_deadtime

    def reset(self, profile_data: dict | None = None) -> None:
        """Reset learned parameters to the (given or initial) heating profile defaults."""
        if profile_data is not None:
            self._profile_data = profile_data
        profile = self._profile_data or {}

        self.mass_factor = profile.get("default_mass", DEFAULT_MASS_FACTOR)
        self.loss_factor = profile.get("default_loss", DEFAULT_LOSS_FACTOR)
        self.deadtime = profile.get("deadtime", 0.0)
        self.sample_count = 0
        self.avg_error = 0.0
        self.heatup_samples = []

    def calculate_duration(self, delta_t_internal: float, delta_t_external: float) -> float:
        """
        Calculate required preheat minutes.
        V3 Refined (v2.7.1 Fix): Duration = Deadtime + (Mass * Delta_In) + (Loss * Delta_Out)
        Removed incorrect loss_scaler (dt_in/2.0) causing physical inconsistency.
        """
        # 1. If we are already at or above target, no preheat needed.
        if delta_t_internal <= 0:
            return 0.0
            
        dt_in = delta_t_internal
        dt_out = max(0.0, delta_t_external) 

        duration = self.deadtime + (self.mass_factor * dt_in) + (self.loss_factor * dt_out)
        return max(0.0, duration)

    def calculate_effective_outdoor_temp(self, forecasts: list[dict], duration_hours: float) -> float:
        """
        Calculate effective outdoor temperature for a duration starting NOW.
        Uses Time-Weighted Average (Trapezoidal Integration).
        Moved from WeatherService (v2.9.1) for architectural purity.
        """
        if not forecasts: return 10.0 # Fallback
        
        now = dt_util.utcnow()
        end_dt = now + timedelta(hours=duration_hours)
        
        return integrate_forecast(forecasts, now, end_dt)
    
    def update_deadtime(self, new_deadtime: float) -> None:
        """Update the deadtime parameter (usually from DeadtimeAnalyzer)."""
        # Cold start: take the first measured value as-is; afterwards apply EMA smoothing (0.2/0.8).
        if self.deadtime == 0.0:
            self.deadtime = new_deadtime
        else:
            # Slow adaptation for deadtime
            self.deadtime = (0.2 * new_deadtime) + (0.8 * self.deadtime)
            
    def get_confidence(self) -> int:
        """Return confidence score 0-100% based on sample count."""
        if self.sample_count <= 0:
            return 0
        return min(100, int((self.sample_count / 20.0) * 100))

    @property
    def health_score(self) -> int:
        """Return the health score of the model (0-100%)."""
        score = 100
        
        if self.avg_error > 15.0:
            penalty = (self.avg_error - 15.0) * 2.0 
            score -= int(penalty)

        if self.loss_factor > 40.0:
            score -= 10

        return max(0, min(100, score))

    def update_model(self, actual_duration: float, delta_t_in: float, delta_t_out: float,
                     valve_position: float | None = None, outdoor_valid: bool = True) -> bool:
        """Record a heat-up and refit mass and loss from the recent ones."""
        # 1. Reject Noise (Input Guard)
        if delta_t_in < MIN_RISE:
            _LOGGER.debug("Skipping learning: Internal DeltaT %.1f too small (Noise)", delta_t_in)
            return False

        if valve_position is not None:
             expected_min = min(15.0, delta_t_in * 5.0) # V2.7.1: Relaxed from 2.0 to 5.0 check
             if valve_position < expected_min:
                 _LOGGER.debug("Skipping learning: Valve %.1f%% below expected %.1f%%", valve_position, expected_min)
                 return False

        predicted = self.calculate_duration(delta_t_in, delta_t_out)
        error = actual_duration - predicted
        
        abs_error = abs(error)
        self.avg_error = (0.2 * abs_error) + (0.8 * self.avg_error)

        # 2. Store the raw run (the deadtime may still change) as calculate_duration sees it
        sample = (actual_duration, delta_t_in, max(0.0, delta_t_out) if outdoor_valid else None)
        self.heatup_samples = [*self.heatup_samples, sample][-MAX_HEATUP_SAMPLES:]
        self.sample_count += 1

        # 3. Refit
        if len(self.heatup_samples) >= MIN_HEATUP_SAMPLES:
            self.mass_factor, self.loss_factor = fit_heatup(self.heatup_samples, self.deadtime)
        return True

    def to_dict(self) -> dict:
        """Export data."""
        return {
            "mass_factor": self.mass_factor,
            "loss_factor": self.loss_factor,
            "sample_count": self.sample_count,
            "avg_error": self.avg_error,
            "deadtime": self.deadtime,
            "heatup_samples": list(self.heatup_samples),
        }
