"""Range-sorted Doppler spectra: one picture a minute, kept to judge by eye.

Hysell (2026-12-16): the eye remains the best detector of a faint beacon, and
range-sorted spectrograms show it best.  Each minute's range-Doppler power is
kept here whether or not the detector fired, as dB over the noise.

One file per UTC hour, transmitter and frequency,
``YYYY/MM/DD/HH-<TX>-<kHz>.spec``: fixed-size rows, appended, with a ``.json``
beside it that gives the axes.  About 63 kB a minute per transmitter and
frequency.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

from .coherent import doppler_axis_hz, range_axis_km

#: Longest path kept.  The farthest receiver so far lies about 4,900 km from
#: the Alaskan transmitters; later hops take longer.
MAX_PATH_KM = 9_000.0
_DB_MIN, _DB_STEP = -10.0, 0.25      # one byte covers -10 to +53.75 dB


def _row_dtype(n_range: int, n_doppler: int) -> np.dtype:
    return np.dtype([("time_unix", "<f8"), ("noise", "<f4"),
                     ("epoch_offset_us", "<f4"), ("db", "u1", (n_range, n_doppler))])


@dataclass(frozen=True)
class Spectra:
    meta: dict
    time_unix: np.ndarray        # end of each minute, UTC seconds
    path_km: np.ndarray          # one-way path length of each gate
    doppler_hz: np.ndarray       # ascending
    snr_db: np.ndarray           # (minute, gate, doppler), over the mean noise


class SpectraWriter:
    def __init__(self, root: Path, *, gate_microseconds: int, code_period_s: float,
                 max_doppler_hz: float):
        self.root = Path(root)
        self.gate_us = gate_microseconds
        self.period_s = code_period_s
        self.max_doppler_hz = max_doppler_hz

    def write(self, tx_id: str, frequency_hz: int, ts: datetime, power: np.ndarray,
              noise: float, epoch_offset_s: float) -> None:
        """``power``: (doppler in FFT order, range), as the accumulator gives it."""
        axis = doppler_axis_hz(power.shape[0], self.period_s)
        order = np.argsort(axis)
        order = order[np.abs(axis[order]) <= self.max_doppler_hz + 1e-6]
        gates = int((range_axis_km(power.shape[1], self.gate_us) <= MAX_PATH_KM).sum())
        p = power[order, :gates].T / (noise or 1e-30)
        db = (10.0 * np.log10(np.maximum(p, 1e-9)) - _DB_MIN) / _DB_STEP
        row = np.zeros(1, _row_dtype(gates, order.size))
        row["time_unix"], row["noise"] = ts.timestamp(), noise
        row["epoch_offset_us"] = epoch_offset_s * 1e6
        row["db"][0] = np.clip(np.rint(db), 0, 255)

        day = self.root / f"{ts:%Y/%m/%d}"
        day.mkdir(parents=True, exist_ok=True)
        meta = {
            "tx_id": tx_id, "frequency_hz": int(frequency_hz),
            "gate_microseconds": self.gate_us, "n_range": gates,
            "doppler_hz": [round(float(v), 6) for v in axis[order]],
            "db_min": _DB_MIN, "db_step": _DB_STEP,
        }
        text = json.dumps(meta, indent=1)
        stem, n = f"{ts:%H}-{tx_id}-{frequency_hz // 1000}", 1
        while True:                     # a changed setting starts a new file
            path = day / (f"{stem}.spec" if n == 1 else f"{stem}-{n}.spec")
            side = path.with_suffix(".json")
            if not side.exists():
                side.write_text(text)
            if side.read_text() == text:
                break
            n += 1
        # A crash can leave part of a row; drop it so later rows stay readable.
        with open(path, "ab") as f:
            whole = f.tell() // row.nbytes * row.nbytes
            if whole != f.tell():
                f.truncate(whole)
            f.write(row.tobytes())


def read_spectra(path: Path) -> Spectra:
    path = Path(path)
    meta = json.loads(path.with_suffix(".json").read_text())
    dt = _row_dtype(meta["n_range"], len(meta["doppler_hz"]))
    raw = path.read_bytes()
    rows = np.frombuffer(raw, dt, count=len(raw) // dt.itemsize)
    return Spectra(
        meta=meta, time_unix=rows["time_unix"].copy(),
        path_km=range_axis_km(meta["n_range"], meta["gate_microseconds"]),
        doppler_hz=np.array(meta["doppler_hz"]),
        snr_db=rows["db"] * np.float32(meta["db_step"]) + np.float32(meta["db_min"]))
