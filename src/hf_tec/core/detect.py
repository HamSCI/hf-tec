"""First-hop detector + Doppler 1st-moment + amplitude.

Implements Hysell 2018 §2: "At each time step, the beacon data
analysis algorithm determines the first range gate corresponding to
the first-hop echo. This is interpreted as the pseudorange of the
X-mode signal. The first moment of the Doppler spectrum in the given
range gate is then interpreted as the Doppler shift."
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

from scipy.special import gammaincinv

from .coherent import doppler_axis_hz, range_axis_km


@dataclass(frozen=True)
class Detection:
    """One first-hop detection from a 1-min incoherent-averaged matrix."""
    pseudorange_km: float
    doppler_hz: float
    amplitude_db: float
    snr_db: float
    noise_floor_db: float
    lock_quality: float
    range_bin: int


def estimate_noise_floor(power_matrix: np.ndarray, n_avg: int = 1) -> float:
    """Mean noise power of one cell, from the median of the whole matrix.

    The beacon fills a handful of cells, so it hardly moves the median.  Noise
    power averaged over ``n_avg`` spectra follows a gamma distribution, whose
    median lies a known step below its mean; dividing by that step gives the
    mean.  (The 30th percentile stood in for the mean until 2026-12-16 and
    read about 1.4 dB low, which let noise through the gate.)
    """
    flat = power_matrix[np.isfinite(power_matrix)]
    if flat.size == 0:
        return 0.0
    return float(np.median(flat)) / float(gammaincinv(n_avg, 0.5) / n_avg)


def first_hop_detection(
    power_matrix: np.ndarray,
    *,
    chip_microseconds: float,
    code_period_s: float,
    snr_threshold_db: float = 8.0,
    min_pseudorange_km: float = 100.0,
    max_pseudorange_km: float = 15000.0,
    max_doppler_hz: Optional[float] = None,
    n_avg: int = 1,
    floor_power: float = 0.0,
) -> Optional[Detection]:
    """Find the first range bin with a Doppler peak exceeding the SNR gate.

    ``power_matrix`` shape: (n_doppler, n_range), real, ≥0.

    ``max_doppler_hz`` limits the Doppler searched.  ``n_avg`` is the number
    of spectra averaged into the matrix.  ``floor_power`` is a level below
    which a peak may be only the code sidelobe of something stronger, on this
    transmitter or another; peaks under it are refused.

    Returns None if no bin meets the gate within the configured range
    window.
    """
    if power_matrix.ndim != 2:
        raise ValueError(f"power_matrix must be 2D, got shape {power_matrix.shape}")
    n_doppler, n_range = power_matrix.shape

    range_km = range_axis_km(n_range, chip_microseconds)
    doppler_hz = doppler_axis_hz(n_doppler, code_period_s)

    noise = estimate_noise_floor(power_matrix, n_avg) or 1e-12
    threshold_lin = max(noise * (10.0 ** (snr_threshold_db / 10.0)), floor_power)
    if max_doppler_hz is not None:
        near = np.abs(doppler_hz) <= max_doppler_hz + 1e-6
        power_matrix, doppler_hz = power_matrix[near], doppler_hz[near]

    valid_range = (range_km >= min_pseudorange_km) & (range_km <= max_pseudorange_km)
    valid_bins = np.flatnonzero(valid_range)
    if valid_bins.size == 0:
        return None

    # For each candidate range bin, the figure of merit is the peak power
    # across Doppler.  Walk in order of increasing range and return the
    # first bin that exceeds threshold.
    peaks = power_matrix.max(axis=0)
    for bin_idx in valid_bins[peaks[valid_bins] >= threshold_lin]:
        # A path between two gates shows in both: climb to the stronger.
        while bin_idx + 1 < n_range and peaks[bin_idx + 1] > peaks[bin_idx]:
            bin_idx += 1
        column = power_matrix[:, bin_idx]
        peak_power = float(column.max())
        # Found the first-hop.  The Doppler shift is the first moment of this
        # gate's spectrum, with the noise taken out: noise spreads over every
        # Doppler bin and would pull the moment toward zero.
        signal = column - noise
        total = float(signal.sum())
        if total <= 0.0:
            continue
        doppler_centroid = float(np.sum(doppler_hz * signal) / total)

        amplitude_db = 10.0 * np.log10(max(peak_power, 1e-30))
        noise_db = 10.0 * np.log10(max(noise, 1e-30))
        snr_db = amplitude_db - noise_db

        # Lock quality: how sharp is the peak relative to the rest of
        # this range bin's Doppler spectrum?  1.0 = sharp single tone,
        # 0.0 = flat.
        sorted_power = np.sort(column)[::-1]
        if sorted_power.size > 1 and sorted_power[0] > 0:
            lock = 1.0 - float(sorted_power[1] / sorted_power[0])
        else:
            lock = 1.0
        lock = max(0.0, min(1.0, lock))

        return Detection(
            pseudorange_km=float(range_km[bin_idx]),
            doppler_hz=doppler_centroid,
            amplitude_db=amplitude_db,
            snr_db=snr_db,
            noise_floor_db=noise_db,
            lock_quality=lock,
            range_bin=int(bin_idx),
        )

    return None
