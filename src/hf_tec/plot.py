"""Draw range-sorted spectra (core/spectra.py) to a PNG an operator can judge.

Left: each minute's strongest Doppler bin at each path length.  A beacon
draws a steady horizontal line, or a band when the path spreads.
Right: the average spectrum over the same minutes.  A beacon makes a dark spot
near zero Doppler, at a path length a little beyond the great-circle distance.
Noise leaves both panels evenly speckled.

Needs matplotlib, which the recorder itself does not: ``pip install hf-tec[plot]``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

import numpy as np

from .core.spectra import read_spectra


#: Rows drawn over the whole path axis, each about two pixels tall.
MAX_ROWS = 320


def fold_gates(db: np.ndarray) -> tuple[np.ndarray, int]:
    """Share ``db``'s gates (axis 0) among at most MAX_ROWS rows; a row shows its
    strongest gate.  A beacon fills one gate in 3,000, far thinner than a pixel,
    and would otherwise vanish.  Noise rises too, but evenly."""
    per_row = -(-db.shape[0] // MAX_ROWS)
    return np.maximum.reduceat(db, np.arange(0, db.shape[0], per_row), axis=0), per_row


def plot_spectra(paths: Sequence[Path], out: Path, mark_km: Optional[float] = None) -> None:
    """One transmitter and frequency; ``paths`` are its hours, in any order."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    hours = sorted((read_spectra(p) for p in paths),
                   key=lambda s: s.time_unix[0] if s.time_unix.size else 0.0)
    if len({str(h.meta) for h in hours}) != 1:
        raise ValueError("the files differ in transmitter, frequency or settings; plot one set at a time")
    s = hours[0]
    t = np.concatenate([h.time_unix for h in hours])
    db = np.concatenate([h.snr_db for h in hours])
    if not t.size:
        raise ValueError("no complete minute in these files")

    step = s.path_km[1]
    dop = np.append(s.doppler_hz, s.doppler_hz[-1] + 0.1) - 0.05
    # Each minute gets its own column; a missing minute stays blank.
    minute = np.rint((t - t[0]) / 60).astype(int)
    grid = np.full((minute[-1] + 1, db.shape[1]), np.nan, np.float32)
    grid[minute] = db.max(axis=2)
    edges = mdates.date2num([datetime.fromtimestamp(t[0] + 60 * (i - 1), timezone.utc)
                             for i in range(grid.shape[0] + 1)])
    mean = 10 * np.log10(np.mean(10 ** (db / 10), axis=0))

    # Average first, then fold: folding first would raise the noise.
    rows, per_row = fold_gates(grid.T)
    mean, _ = fold_gates(mean)
    km = np.append(s.path_km[::per_row], s.path_km[-1] + step) - step / 2

    ink, muted = "#1f2328", "#6b7280"
    plt.rcParams.update({"font.size": 10, "text.color": ink, "axes.labelcolor": ink,
                         "xtick.color": muted, "ytick.color": muted, "axes.edgecolor": "#d0d4da"})
    fig, (a, b) = plt.subplots(1, 2, figsize=(12, 6.5), sharey=True, layout="constrained",
                               gridspec_kw={"width_ratios": [2.4, 1]})
    im = a.pcolormesh(edges, km, rows, cmap="Blues", vmin=5, vmax=12, rasterized=True)
    fig.colorbar(im, ax=a, label="Strongest Doppler bin, dB over noise", extend="both", pad=0.01)
    a.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=timezone.utc))
    a.set(xlabel=f"UTC, {datetime.fromtimestamp(t[0], timezone.utc):%Y-%m-%d}",
          ylabel="One-way path length (km)", title="Minute by minute")
    im = b.pcolormesh(dop, km, mean, cmap="Blues", vmin=0, rasterized=True,
                      vmax=max(3.0, float(mean.max())))
    fig.colorbar(im, ax=b, label="Average, dB over noise", pad=0.02)
    b.set(xlabel="Doppler (Hz)", title=f"Average of {t.size} min")
    if mark_km is not None:
        for ax in (a, b):
            ax.axhline(mark_km, color=ink, lw=1, ls=(0, (4, 4)))
        a.annotate(f"great circle, {mark_km:,.0f} km", (0.01, mark_km), xycoords=("axes fraction", "data"),
                   xytext=(0, -4), textcoords="offset points", va="top", fontsize=9)
    fig.suptitle(f"{s.meta['tx_id']}, {s.meta['frequency_hz'] / 1e6:.1f} MHz", x=0.01, ha="left", weight="bold")
    fig.savefig(out, dpi=130)
    plt.close(fig)
