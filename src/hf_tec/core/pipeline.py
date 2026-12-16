"""FreqPipeline — per-frequency orchestrator.

Owns: I/Q source for one Tx frequency, replica bank for every enabled
Tx at that frequency, coherent + incoherent integrators (one per Tx),
first-hop detector, output sink.

Per Hysell 2018 §2 the per-minute record is the lowest-cadence
artefact.  The pipeline emits one record per (Tx, freq) per minute
after six successive 10-s coherent windows are incoherently averaged.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Optional

import numpy as np

from ..config import Config, FrequencyConfig
from ..stations import Station, StationDb
from .coherent import (
    SPEED_OF_LIGHT_M_S, CoherentStack, IncoherentAccumulator, doppler_axis_hz,
)
from .correlate import ReplicaBank, correlate_bank
from .detect import Detection, estimate_noise_floor, first_hop_detection
from .output import OutputSink
from .spectra import SpectraWriter
from .stream import IqFrame, IqFrameSource


logger = logging.getLogger(__name__)

#: A random-phase code of 5,000 chips leaves a weak copy of itself at every
#: wrong delay, and of every other transmitter's signal: 37 dB down on average,
#: up to about 27 dB down at the worst gate.  A peak this far below the
#: strongest one on the frequency proves nothing.
CODE_SIDELOBE_DB: float = 25.0


@dataclass
class FreqPipeline:
    cfg: Config
    freq_cfg: FrequencyConfig
    stations: StationDb
    source: IqFrameSource
    sink: OutputSink
    radiod_id: str
    rx_station_id: str

    _gate_us: float = field(default=0.0, init=False, repr=False)
    _spectra: Optional[SpectraWriter] = field(default=None, init=False, repr=False)
    _bank: ReplicaBank = field(init=False, repr=False)
    _coherent: dict[str, CoherentStack] = field(default_factory=dict, init=False, repr=False)
    _incoherent: dict[str, IncoherentAccumulator] = field(default_factory=dict, init=False, repr=False)
    _last_frame_ts: Optional[object] = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        proc = self.cfg.processing
        samples_per_frame = self.freq_cfg.sample_rate_hz * proc.code_period_ms // 1000
        samples_per_chip = samples_per_frame // proc.code_chips
        if samples_per_chip < 1:
            raise ValueError(
                f"sample_rate {self.freq_cfg.sample_rate_hz} is too low for "
                f"chip_us={proc.chip_microseconds}, code_chips={proc.code_chips}"
            )

        # Width of one range gate: one sample, half of a 20-us chip at 100 kS/s.
        self._gate_us = 1e6 / self.freq_cfg.sample_rate_hz
        self._spectra = None
        if self.cfg.sinks.range_spectra:
            self._spectra = SpectraWriter(
                self.sink.data_root / self.sink.instance / "spectra",
                gate_microseconds=self._gate_us,
                code_period_s=proc.code_period_ms / 1000.0,
                max_doppler_hz=proc.max_doppler_hz,
            )

        self._bank = ReplicaBank(
            n_samples=samples_per_frame,
            samples_per_chip=samples_per_chip,
        )
        enabled_tx = self._enabled_transmitters_at_freq()
        wired_tx: list[Station] = []
        for tx in enabled_tx:
            if tx.prn_seed is None:
                logger.warning(
                    "FreqPipeline[%d Hz]: skipping transmitter %s "
                    "(no prn_seed in stations DB) — add `prn_seed = N` "
                    "to its [transmitters.%s] block before enabling.",
                    self.freq_cfg.center_hz, tx.site_id, tx.site_id,
                )
                continue
            self._bank.add(tx.site_id, self.freq_cfg.center_hz, prn_seed=tx.prn_seed)
            self._coherent[tx.site_id] = CoherentStack(
                n_reps=proc.coherent_reps,
                n_range_bins=samples_per_frame,
            )
            self._incoherent[tx.site_id] = IncoherentAccumulator(
                n_windows=proc.incoherent_windows,
            )
            wired_tx.append(tx)
        logger.info(
            "FreqPipeline[%d Hz] ready: %d transmitter(s): %s",
            self.freq_cfg.center_hz, len(wired_tx),
            ", ".join(t.site_id for t in wired_tx),
        )

    def _enabled_transmitters_at_freq(self) -> list[Station]:
        out: list[Station] = []
        for tx_id in self.cfg.transmitters_enabled:
            tx = self.stations.transmitter(tx_id)
            if tx is None:
                continue
            if self.freq_cfg.center_hz in tx.frequencies_hz:
                out.append(tx)
        return out

    def process_frame(self, frame: IqFrame) -> None:
        """Consume one code-period I/Q frame; emit records when full."""
        if frame.frequency_hz != self.freq_cfg.center_hz:
            return
        # Samples on two sides of a gap do not add in phase: start again.
        period_s = self.cfg.processing.code_period_ms / 1000.0
        if self._last_frame_ts is not None:
            step = (frame.timestamp_utc - self._last_frame_ts).total_seconds()
            if abs(step - period_s) > period_s / 2:
                for tx_id, stack in self._coherent.items():
                    stack.reset()
                    self._incoherent[tx_id].reset()
        self._last_frame_ts = frame.timestamp_utc

        # Correlate against every replica at once.  Range profiles are
        # complex, one gate per sample.
        profiles = correlate_bank(
            frame.samples, self._bank, self.cfg.processing.interference_limit)
        minute: dict[str, np.ndarray] = {}

        for tx_id, profile in profiles.items():
            stack = self._coherent[tx_id]
            full = stack.push(profile)
            if not full:
                continue
            # Coherent window complete → range-Doppler matrix.
            rd = stack.range_doppler()
            stack.reset()

            acc = self._incoherent[tx_id]
            done = acc.push(rd)
            if not done:
                continue
            # Incoherent average complete → emit one record.
            power = acc.average()
            acc.reset()

            minute[tx_id] = power

        if not minute:
            return
        # Every transmitter's minute ends on the same frame.  The strongest
        # peak on the frequency sets how faint another may be and still count.
        proc = self.cfg.processing
        near = np.abs(doppler_axis_hz(proc.coherent_reps, period_s)) <= proc.max_doppler_hz + 1e-6
        strongest = max(float(p[near].max()) for p in minute.values())
        floor_power = strongest * 10.0 ** (-CODE_SIDELOBE_DB / 10.0)
        for tx_id, power in minute.items():
            if self._spectra is not None:
                self._spectra.write(
                    tx_id, self.freq_cfg.center_hz, frame.timestamp_utc, power,
                    estimate_noise_floor(power, proc.incoherent_windows),
                    frame.code_epoch_offset_s)
            self._emit(tx_id, frame, power, floor_power)

    def _clock(self) -> tuple[Optional[str], Optional[float]]:
        """The timing tier behind the labels, and the distance (km) its
        uncertainty could move every pseudorange."""
        anchor = getattr(self.source, "anchor", None)
        snap = getattr(anchor, "snapshot", None)
        if snap is None:
            return None, None
        u_ns = (getattr(snap, "standard", None) or {}).get("time_uncertainty_ns")
        return (getattr(snap, "t_level_active", None),
                None if u_ns is None else float(u_ns) * 1e-9 * SPEED_OF_LIGHT_M_S / 1e3)

    def _emit(self, tx_id: str, frame: IqFrame, power_matrix, floor_power: float) -> None:
        proc = self.cfg.processing
        det: Optional[Detection] = first_hop_detection(
            power_matrix,
            chip_microseconds=self._gate_us,
            code_period_s=proc.code_period_ms / 1000.0,
            snr_threshold_db=proc.snr_threshold_db,
            min_pseudorange_km=proc.min_pseudorange_km,
            max_pseudorange_km=proc.max_pseudorange_km,
            max_doppler_hz=proc.max_doppler_hz,
            n_avg=proc.incoherent_windows,
            floor_power=floor_power,
        )
        if det is None:
            logger.debug("tx=%s freq=%d: no first-hop above SNR gate",
                         tx_id, self.freq_cfg.center_hz)
            return
        delay_s = det.range_bin * self._gate_us * 1e-6 + frame.code_epoch_offset_s
        det = replace(det, pseudorange_km=delay_s * SPEED_OF_LIGHT_M_S / 1e3)
        tier, u_km = self._clock()
        self.sink.write_detection(
            tx_id=tx_id,
            rx_id=self.rx_station_id,
            radiod_id=self.radiod_id,
            frequency_hz=self.freq_cfg.center_hz,
            timestamp_utc=frame.timestamp_utc,
            detection=det,
            group_delay_us=delay_s * 1e6,
            timing_tier=tier,
            pseudorange_uncertainty_km=u_km,
        )

    def close(self) -> None:
        try:
            self.source.close()
        except Exception:
            logger.exception("source close failed")
