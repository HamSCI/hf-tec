"""HfTecSource — wideband I/Q ingest from radiod via ka9q-python.

Subscribes to one ka9q-radio channel per Tx frequency.  Provisioned
dynamically through ``RadiodControl.ensure_channel`` so radiod does
not need a static channel fragment — adding a frequency to the
recorder config is sufficient.  Frames are emitted at the code-period
boundary (10,000 samples at 100 kS/s = 100 ms by default),
timestamped off the GPSDO-clocked RTP counter: the first sample's UTC
is derived once via the shared hamsci_dsp.timing anchor helper
(ka9q rtp_to_utc + the hf-timestd authority offset), then every
frame's label is pure sample-count projection
(METROLOGY.md §4.5 RTP-reference invariant).  The host wall clock is
used only as a loudly-warned fallback when no RTP timing is available.

ka9q-python is the only mandatory runtime dependency for live
capture; it is lazy-imported so the rest of the package (config,
contract, tests) remains usable without it.

Implementation follows the codar-sounder reference: provision via
``RadiodControl.ensure_channel(encoding=4, ...)`` (F32LE) to avoid an
S16BE byte-swap pathology in the ka9q-python / radiod combination
deployed on the suite hosts; sample-sanitise NaN / overflow values
produced by the resequencer's gap-fill regions to zero so they
cannot poison the autocorrelation downstream.
"""

from __future__ import annotations

import logging
import queue as _q
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterator, Optional, Protocol

import numpy as np

from hamsci_dsp.timing import AnchorUTC


logger = logging.getLogger(__name__)


class SourceStalled(RuntimeError):
    """Raised by ``frames()`` when no I/Q has arrived for longer than the
    configured stall timeout.  Propagates up to the pipeline worker, which
    closes the source and re-subscribes on its exponential-backoff path —
    turning an otherwise-silent radiod stall into a self-healing restart."""


@dataclass(frozen=True)
class IqFrame:
    """One code-period frame of complex I/Q with UTC anchor."""
    frequency_hz: int
    sample_rate_hz: int
    samples: np.ndarray            # complex64, shape (n_samples,)
    timestamp_utc: datetime
    rtp_anchor_ns: Optional[int] = None
    radiod_id: str = ""
    # Cumulative samples dropped (queue overflow) before this frame's first
    # sample.  The timestamp already accounts for the gap, so this is purely
    # provenance: a change in this value between consecutive frames marks a
    # discontinuity downstream consumers may wish to flag.
    dropped_samples_before: int = 0
    # How long after the code-period mark the first sample falls, within half
    # a sample.  A code's delay is its place in the frame plus this.
    code_epoch_offset_s: float = 0.0


class IqFrameSource(Protocol):
    """Anything that yields IqFrames for one frequency."""

    def frames(self) -> Iterator[IqFrame]: ...
    def close(self) -> None: ...


# ---------------------------------------------------------------------------
# Live source — ka9q-python RadiodControl + RadiodStream
# ---------------------------------------------------------------------------


@dataclass
class HfTecSource:
    """Live RTP I/Q source for one Tx frequency."""
    radiod_status: str            # mDNS hostname of the radiod
    frequency_hz: int
    sample_rate_hz: int = 100_000
    filter_guard_hz: int = 1500
    frame_n_samples: int = 10_000
    client_id: str = "hf-tec"
    radiod_id: str = ""
    preset: str = "iq"
    # Raise SourceStalled if no samples arrive for this many seconds.  Frames
    # flow every code period (100 ms) whenever radiod is alive — independent
    # of whether any beacon is being detected — so a multi-second silence is
    # a dead stream, not merely a quiet band.  0 disables the watchdog.
    stall_timeout_s: float = 30.0

    _control: object = field(default=None, init=False, repr=False)
    _stream: object = field(default=None, init=False, repr=False)
    _channel_info: object = field(default=None, init=False, repr=False)
    _sample_queue: object = field(default=None, init=False, repr=False)
    _stopped: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _anchor_first_rtp: Optional[int] = field(default=None, init=False, repr=False)
    # RTP-reference timing: the UTC of the first sample, derived ONCE via
    # the shared hamsci_dsp.timing helper (ka9q rtp_to_utc + the hf-timestd
    # authority offset); every frame label then projects off it by sample
    # count.  _authority_reader is injectable
    # for tests; defaults to the real /run/hf-timestd/authority.json reader.
    _authority_reader: object = field(default=None, init=False, repr=False)
    _anchor_utc: Optional[datetime] = field(default=None, init=False, repr=False)
    # The anchor itself.  Its snapshot is what the §3 timing_authority_applied
    # report describes: the registration the labels ride, not a fresh read.
    _anchor: Optional[AnchorUTC] = field(default=None, init=False, repr=False)
    # Cumulative samples dropped on queue overflow (RX thread writes, frame
    # iterator reads).  Folded into the sample-count timestamp projection so a
    # backlog advances the timeline by the real gap instead of mislabelling
    # subsequent frames as contiguous.
    _dropped_samples: int = field(default=0, init=False, repr=False)
    # Samples received so far, dropped ones included (RX thread only).  Each
    # queued chunk carries the count at its first sample, so the reader sees
    # exactly where a gap fell.
    _rx_samples: int = field(default=0, init=False, repr=False)

    # ---- ka9q lazy import ---------------------------------------------------

    @staticmethod
    def _import_ka9q():
        from ka9q.control import RadiodControl    # type: ignore[import-not-found]
        from ka9q.stream import RadiodStream      # type: ignore[import-not-found]
        return RadiodControl, RadiodStream

    # ---- lifecycle ----------------------------------------------------------

    def open(self) -> None:
        if self._stream is not None:
            return
        RadiodControl, RadiodStream = self._import_ka9q()

        nyquist = self.sample_rate_hz // 2
        low_edge = -(nyquist - self.filter_guard_hz)
        high_edge = +(nyquist - self.filter_guard_hz)

        logger.info(
            "opening ka9q channel: status=%s freq=%d sr=%d filter=[%+d,%+d] Hz "
            "preset=%s encoding=F32LE",
            self.radiod_status, self.frequency_hz, self.sample_rate_hz,
            low_edge, high_edge, self.preset,
        )

        # client_id makes ka9q-python derive a per-(client, radiod)
        # multicast destination so this stream doesn't share a multicast
        # group with peer clients on the same radiod.  CONTRACT v0.3 §7 /
        # ka9q-python ≥ 3.14.0.
        self._control = RadiodControl(
            self.radiod_status,
            client_id=self.client_id,
        )
        # Force F32LE (encoding=4) IQ.  ka9q-python's default S16BE
        # delivers byte-swap-corrupted samples on these hosts
        # (codar-sounder learned this the hard way).
        self._channel_info = self._control.ensure_channel(
            frequency_hz=float(self.frequency_hz),
            preset=self.preset,
            sample_rate=int(self.sample_rate_hz),
            encoding=4,                # F32LE
            agc_enable=0,              # policy 2026-10-23: no per-channel AGC,
            gain=0.0,                  # fixed 0 dB (the iq preset defaults agc=yes)
            low_edge=float(low_edge),
            high_edge=float(high_edge),
        )
        logger.info(
            "channel ready: ssrc=%s mcast=%s:%d",
            getattr(self._channel_info, "ssrc", "?"),
            getattr(self._channel_info, "multicast_address", "?"),
            getattr(self._channel_info, "port", 0),
        )

        # Bounded queue.  ka9q delivers ~30 ms batches; 64 entries ≈ 2 s
        # of buffering — enough for jitter, not enough to mask a real
        # backlog.
        self._sample_queue = _q.Queue(maxsize=64)
        self._stream = RadiodStream(
            channel=self._channel_info,
            on_samples=self._on_samples,
        )
        self._stream.start()

    def close(self) -> None:
        self._stopped.set()
        try:
            if self._stream is not None and hasattr(self._stream, "stop"):
                self._stream.stop()
        except Exception:
            logger.exception("ka9q stream stop failed")
        self._stream = None

    @property
    def anchor(self) -> Optional[AnchorUTC]:
        """The anchor every frame label projects from (None until the first
        frame).  Its ``timing_authority_applied()`` gives this channel's
        honest §3 report."""
        return self._anchor

    # ---- ka9q callback ------------------------------------------------------

    def _on_samples(self, samples, quality) -> None:
        """Runs on the ka9q-python RX thread."""
        if self._stopped.is_set():
            return
        if self._anchor_first_rtp is None:
            first_rtp = getattr(quality, "first_rtp_timestamp", None)
            if first_rtp is not None:
                self._anchor_first_rtp = int(first_rtp)
        arr = np.asarray(samples, dtype=np.complex64)
        # Resequencer-garbage sanitisation (codar-sounder lessons): NaN
        # and overflow values would poison the autocorrelation downstream.
        if not np.all(np.isfinite(arr)):
            arr = np.where(np.isfinite(arr), arr, np.complex64(0))
        too_large = np.abs(arr) > 100.0
        if np.any(too_large):
            arr = np.where(too_large, np.complex64(0), arr)
        item = (self._rx_samples, arr)
        self._rx_samples += int(arr.size)
        try:
            self._sample_queue.put_nowait(item)
        except _q.Full:
            try:
                _, dropped = self._sample_queue.get_nowait()
                self._dropped_samples += int(dropped.size)
                self._sample_queue.put_nowait(item)
                logger.warning(
                    "sample queue full at %d Hz; dropped %d samples "
                    "(cumulative %d) — frame labels advance over the gap",
                    self.frequency_hz, int(dropped.size),
                    self._dropped_samples,
                )
            except Exception:
                pass

    # ---- RTP-reference timing -----------------------------------------------

    def _compute_anchor_utc(self) -> datetime:
        """UTC of the very first sample delivered, derived from the RTP
        counter (ka9q rtp_to_utc against the captured
        first_rtp_timestamp + channel_info) plus the hf-timestd authority
        offset.  This is the §4.5 RTP-reference invariant in concrete form:
        time is hf-timestd's product; the client consumes it and never
        re-samples the host clock per frame.  Falls back to wall-clock-now
        with an explicit warning only if the RTP timestamp was never
        captured or rtp_to_utc returns None.

        The anchor acquisition itself is delegated to the shared
        ``hamsci_dsp.timing.acquire_anchor_utc`` helper (sigmond fleet
        timing primitive); only the per-frame projection stays local."""
        from ka9q import rtp_to_utc  # type: ignore
        from hamsci_dsp.timing import acquire_anchor_utc, AuthorityReader

        if self._authority_reader is None:
            self._authority_reader = AuthorityReader()

        a = acquire_anchor_utc(
            first_rtp=self._anchor_first_rtp,
            channel_info=self._channel_info,
            rtp_to_utc=rtp_to_utc,
            authority_reader=self._authority_reader,
            samples_behind=0,
            sample_rate=int(self.sample_rate_hz),
        )
        logger.info(
            "HfTecSource: frame anchor %s (rtp=%r, source=%s, authority=%s, "
            "offset=%+.6fs) @ %d Hz",
            a.datetime.isoformat(), self._anchor_first_rtp, a.source,
            (a.snapshot.t_level_active if a.snapshot else "unavailable"),
            a.offset_seconds, self.frequency_hz,
        )
        self._anchor = a
        return a.datetime

    # ---- frame iterator -----------------------------------------------------

    def _to_next_mark(self, position: int) -> tuple[int, float]:
        """Samples to skip from ``position`` to the sample nearest the next
        code-period mark, and how long after the mark that sample falls (s).

        Every transmitter starts its code on the 100 ms marks of UTC, so a
        frame that starts anywhere else reads every delay wrong by the
        difference."""
        period_s = self.frame_n_samples / self.sample_rate_hz
        anchor = self._anchor_utc
        # Fraction of a second only: the marks repeat within each second.
        into_us = anchor.microsecond + position * 1e6 / self.sample_rate_hz
        into_samples = (into_us % (period_s * 1e6)) * self.sample_rate_hz / 1e6
        nearest = round(into_samples)
        skip = (self.frame_n_samples - nearest) % self.frame_n_samples
        return skip, (into_samples - nearest) / self.sample_rate_hz

    def frames(self) -> Iterator[IqFrame]:
        """Yield one IqFrame per code period, each starting on a UTC mark.

        Each frame is exactly ``frame_n_samples`` complex64 samples with no
        gap inside.  Samples before the first mark, and the partial frame a
        gap interrupts, are discarded.
        """
        if self._stream is None:
            self.open()
        assert self._sample_queue is not None  # noqa: S101

        buf = np.empty(self.frame_n_samples, dtype=np.complex64)
        filled = 0
        position = 0          # sample count at the next expected sample
        skip: Optional[int] = None   # samples still to discard; None = find the mark
        late_s = 0.0
        lost = 0
        last_rx = _time.monotonic()

        while not self._stopped.is_set():
            try:
                start, chunk = self._sample_queue.get(timeout=1.0)
            except _q.Empty:
                if (
                    self.stall_timeout_s > 0
                    and _time.monotonic() - last_rx > self.stall_timeout_s
                ):
                    raise SourceStalled(
                        f"no I/Q for {self.stall_timeout_s:.0f}s at "
                        f"{self.frequency_hz} Hz (radiod {self.radiod_id!r} "
                        f"stalled); forcing re-subscribe"
                    )
                continue
            last_rx = _time.monotonic()
            # Anchor the first sample's UTC once off the RTP counter (+
            # authority offset), then label every frame by pure sample-count
            # projection — never re-sampling the host clock (METROLOGY §4.5).
            if self._anchor_utc is None:
                self._anchor_utc = self._compute_anchor_utc()
            if start != position:
                lost += start - position
                position, filled, skip = start, 0, None
            if skip is None:
                skip, late_s = self._to_next_mark(position)
            idx = min(skip, chunk.size)
            skip -= idx
            position += idx
            while idx < chunk.size:
                take = min(chunk.size - idx, self.frame_n_samples - filled)
                buf[filled : filled + take] = chunk[idx : idx + take]
                filled += take
                idx += take
                position += take
                if filled == self.frame_n_samples:
                    ts = self._anchor_utc + timedelta(
                        seconds=(position - self.frame_n_samples) / self.sample_rate_hz)
                    yield IqFrame(
                        frequency_hz=self.frequency_hz,
                        sample_rate_hz=self.sample_rate_hz,
                        samples=buf.copy(),
                        timestamp_utc=ts,
                        rtp_anchor_ns=self._anchor_first_rtp,
                        radiod_id=self.radiod_id,
                        dropped_samples_before=lost,
                        code_epoch_offset_s=late_s,
                    )
                    filled = 0
