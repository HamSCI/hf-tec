"""What hf-tec needs to hear and range Hysell's beacons (2026-12-16).

The whole locked chain runs here on a simulated beacon: noise, a path delay,
a Doppler shift, and a stream that starts anywhere in the 100 ms code period.
SNR is referred to 50 kHz, the beacon's chip rate.
"""

from __future__ import annotations

import json
import queue
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from hf_tec import config as C
from hf_tec.core import detect
from hf_tec.core.correlate import generate_prn_code
from hf_tec.core.output import OutputSink
from hf_tec.core.pipeline import FreqPipeline
from hf_tec.core.stream import HfTecSource, IqFrame
from hf_tec.stations import load_stations

FS, N, F0 = 100_000, 10_000, 2_900_000
C_KM_S = 299_792.458
T0 = datetime(2027, 1, 5, 2, 0, tzinfo=timezone.utc)


def _cfg(tmp_path, **sinks):
    return C.Config(
        station=C.StationConfig(station_id="RX"), ka9q=C.Ka9qConfig(status_address="rx"),
        frequencies=(C.FrequencyConfig(center_hz=F0),), processing=C.ProcessingConfig(),
        mode=C.ModeConfig(), transmitters_enabled=("POKER_FLAT", "GAKONA"),
        sinks=C.SinksConfig(hamsci_sink=False, **sinks),
        instance=C.InstanceConfig(reporter_id="RX"), config_path=tmp_path / "x.toml")


def _beacon(seed, delay_us, doppler_hz, snr_db, periods=600, start_us=0):
    """One minute of one transmitter, (periods, N) at 100 kS/s, starting
    ``start_us`` after a 100 ms mark."""
    code = np.repeat(generate_prn_code(seed, 5_000), 2)
    wave = np.roll(code, (delay_us - start_us) // 10)
    t = np.arange(periods * N).reshape(periods, N) / FS
    return 10 ** (snr_db / 20) * wave * np.exp(2j * np.pi * doppler_hz * t)


def _noise(seed, periods=600):
    r = np.random.default_rng(seed)
    return r.standard_normal((periods, N)) + 1j * r.standard_normal((periods, N))


def _run(tmp_path, iq, cfg=None, epoch_offset_s=0.0, gap_after=None, source=None):
    cfg = cfg or _cfg(tmp_path)
    sink = OutputSink(cfg, instance="RX", data_root=tmp_path)
    pipe = FreqPipeline(cfg=cfg, freq_cfg=cfg.frequencies[0], stations=load_stations(C_REPO),
                        source=source, sink=sink, radiod_id="rx", rx_station_id="RX")
    for i, x in enumerate(iq):
        late = 1.0 if gap_after is not None and i >= gap_after else 0.0
        pipe.process_frame(IqFrame(F0, FS, x.astype(np.complex64),
                                   T0 + timedelta(seconds=i * 0.1 + late),
                                   code_epoch_offset_s=epoch_offset_s))
    sink.close()
    out = [json.loads(l) for p in sorted((tmp_path / "RX" / "locked").rglob("*.jsonl"))
           for l in p.read_text().splitlines()]
    return {r["tx_id"]: r for r in out}, out


C_REPO = Path(__file__).resolve().parents[1] / "data" / "stations.toml"


# -- 1. the waveform on the air --------------------------------------------

def test_defaults_match_the_code_hysell_sends_now():
    p = C.ProcessingConfig()
    assert (p.chip_microseconds, p.code_chips, p.code_period_ms) == (20, 5_000, 100)


def test_shipped_template_matches_it_too(tmp_path):
    t = Path(__file__).resolve().parents[1] / "config" / "hf-tec-config.toml.template"
    p = C.load_config(path=t).processing
    assert (p.chip_microseconds, p.code_chips) == (20, 5_000)


def test_a_config_still_on_the_old_code_gets_a_warning():
    from hf_tec.contract import build_validate
    import dataclasses
    cfg = _cfg(Path("/tmp"))
    cfg = dataclasses.replace(cfg, processing=C.ProcessingConfig(chip_microseconds=10, code_chips=10_000))
    msgs = [i["message"] for i in build_validate(cfg, load_stations(C_REPO))["issues"]]
    assert any("5000" in m and "20" in m for m in msgs), msgs
    assert not any("5000" in i["message"] for i in
                   build_validate(_cfg(Path("/tmp")), load_stations(C_REPO))["issues"])


def test_palmer_no_longer_transmits():
    assert load_stations(C_REPO).transmitter("PALMER").status == "receive-only"


# -- 2. the 100 ms mark, and one-way distance --------------------------------

def _source_with(chunks, anchor_s):
    src = HfTecSource(radiod_status="x", frequency_hz=F0, sample_rate_hz=FS, frame_n_samples=N)
    src._stream = object()
    src._sample_queue = queue.Queue()
    src._anchor_utc = datetime(2027, 1, 5, tzinfo=timezone.utc) + timedelta(seconds=anchor_s)
    for c in chunks:
        src._sample_queue.put(c)
    return src


def _take(src, k):
    g = src.frames()
    out = [next(g) for _ in range(k)]
    src._stopped.set()
    return out


@pytest.mark.parametrize("late_s", [0.0, 0.01234, 0.05555, 0.0999])
def test_every_frame_starts_on_the_100_ms_mark(late_s):
    """Sample k carries the value k, so the first sample names its instant."""
    ramp = np.arange(4 * N).astype(np.complex64)
    frames = _take(_source_with([(0, ramp)], late_s), 2)
    for f in frames:
        into = f.timestamp_utc.microsecond % 100_000
        assert min(into, 100_000 - into) <= 5                     # half a sample
        t_first = late_s + f.samples[0].real / FS
        assert abs(t_first / 0.1 - round(t_first / 0.1)) * 0.1 <= 5.1e-6


def test_the_fraction_of_a_sample_is_kept():
    f = _take(_source_with([(0, np.zeros(2 * N, np.complex64))], 0.0123440), 1)[0]
    assert f.code_epoch_offset_s == pytest.approx(4e-6, abs=1e-7)


def test_a_gap_does_not_knock_the_frames_off_the_mark():
    ramp = np.arange(6 * N).astype(np.complex64)
    lost = 3_217
    chunks = [(0, ramp[:15_000]), (15_000 + lost, ramp[15_000 + lost:])]
    frames = _take(_source_with(chunks, 0.0), 3)
    assert [int(f.samples[0].real) % N for f in frames] == [0, 0, 0]
    assert [int(f.samples[0].real) for f in frames] == [0, 2 * N, 3 * N]
    assert frames[1].dropped_samples_before == lost


def test_path_delay_becomes_one_way_distance(tmp_path):
    iq = _noise(1) + _beacon(1, 8_000, 0.2, -38)
    got, _ = _run(tmp_path, iq, epoch_offset_s=4e-6)
    r = got["GAKONA"]
    assert r["pseudorange_km"] == pytest.approx((8_000e-6 + 4e-6) * C_KM_S, abs=0.5)   # 2,400 km
    assert r["group_delay_us"] == pytest.approx(8_004, abs=1)
    assert r["doppler_hz"] == pytest.approx(0.2, abs=0.06)
    assert "POKER_FLAT" not in got


def test_qa_looks_where_the_detector_reports():
    from hf_tec import qa
    for chip in (10, 20):
        assert qa.range_km_to_bin(400.2 * chip * 1e-6 * C_KM_S, chip) == 400


def test_a_gap_restarts_the_coherent_window(tmp_path):
    """Samples on both sides of a gap cannot add in phase."""
    iq = _noise(2, 700) + _beacon(1, 8_000, 0.2, -38, 700)
    _, rows = _run(tmp_path, iq, gap_after=550)
    assert rows == []          # 550 then 150 periods: no whole unbroken minute


# -- 3. noise alone stays silent ----------------------------------------------

def test_noise_floor_is_the_mean_noise_power():
    r = np.random.default_rng(3)
    m = r.gamma(6, 1 / 6, (100, 5_000))
    assert detect.estimate_noise_floor(m, n_avg=6) == pytest.approx(1.0, rel=0.01)


def test_noise_rarely_crosses_the_default_gate():
    """Two hours of noise: at the old gate about one minute in five reported
    a beacon at 10,000 chips."""
    p, r = C.ProcessingConfig(), np.random.default_rng(4)
    hits = 0
    for _ in range(120):
        m = r.standard_gamma(6, (100, 5_000), dtype=np.float32) / 6
        hits += detect.first_hop_detection(
            m, chip_microseconds=20, code_period_s=0.1, snr_threshold_db=p.snr_threshold_db,
            max_doppler_hz=p.max_doppler_hz, n_avg=6) is not None
    assert hits == 0


def test_a_weak_beacon_still_shows(tmp_path):
    got, _ = _run(tmp_path, _noise(5) + _beacon(0, 11_660, -0.1, -48))
    assert got["POKER_FLAT"]["range_bin"] == 1_166


def test_a_path_between_two_chips_loses_little(tmp_path):
    """Half a chip off the 20-us grid, whole-chip gates lost half the
    amplitude and missed this beacon."""
    got, _ = _run(tmp_path, _noise(12) + _beacon(1, 8_010, 0.2, -47))
    assert got["GAKONA"]["range_bin"] == 801
    assert got["GAKONA"]["group_delay_us"] == pytest.approx(8_010)


# -- 4. interference -------------------------------------------------------------

def test_a_steady_carrier_does_not_hide_the_beacon(tmp_path):
    t = np.arange(600 * N).reshape(600, N) / FS
    iq = _noise(6) + _beacon(1, 8_000, 0.2, -40) + 14 * np.exp(2j * np.pi * 1303.7 * t)
    got, _ = _run(tmp_path, iq)
    assert got["GAKONA"]["range_bin"] == 800
    assert "POKER_FLAT" not in got


def test_static_crashes_do_not_hide_the_beacon(tmp_path):
    iq = _noise(7) + _beacon(1, 8_000, 0.2, -40)
    r = np.random.default_rng(8)
    for row in iq:
        k = r.integers(0, N - 50)
        row[k:k + 50] *= 300
    got, _ = _run(tmp_path, iq)
    assert got["GAKONA"]["range_bin"] == 800


def test_a_strong_transmitter_is_not_reported_as_the_other_one(tmp_path):
    got, _ = _run(tmp_path, _noise(9) + _beacon(0, 8_000, 0.2, -5))
    assert got["POKER_FLAT"]["range_bin"] == 800
    assert "GAKONA" not in got


def test_interference_limit_can_be_switched_off():
    from hf_tec.core.correlate import limit_outliers
    x = np.array([1, 1, 1, 1, 50], np.complex64)
    assert np.abs(limit_outliers(x, 5.0)).max() == pytest.approx(5.0)
    assert limit_outliers(x, 0.0) is x
    z = np.array([0, 0, 0, 3], np.complex64)        # mostly zero-filled: leave alone
    assert limit_outliers(z, 5.0) is z


# -- 5. range-sorted spectra, the picture to judge by eye -------------------------

def test_each_minute_leaves_a_range_sorted_spectrum(tmp_path):
    from hf_tec.core.spectra import read_spectra
    _run(tmp_path, _noise(10) + _beacon(1, 8_000, 0.2, -40))
    files = sorted((tmp_path / "RX" / "spectra").rglob("*.spec"))
    assert sorted(f.name.split("-")[1] for f in files) == ["GAKONA", "POKER_FLAT"]
    s = read_spectra(next(f for f in files if "GAKONA" in f.name))
    assert s.snr_db.shape[0] == 1
    k, d = np.unravel_index(np.argmax(s.snr_db[0]), s.snr_db[0].shape)
    assert s.path_km[k] == pytest.approx(8_000e-6 * C_KM_S, abs=0.5)
    assert s.doppler_hz[d] == pytest.approx(0.2, abs=1e-6)
    assert np.all(np.diff(s.doppler_hz) > 0) and abs(s.doppler_hz).max() <= 1.01
    assert s.path_km[-1] >= 8_900
    assert np.median(s.snr_db) == pytest.approx(0, abs=0.5)


def test_spectra_are_kept_when_nothing_is_detected(tmp_path):
    _, rows = _run(tmp_path, _noise(11))
    assert rows == []
    assert len(list((tmp_path / "RX" / "spectra").rglob("*.spec"))) == 2


def test_spectra_can_be_switched_off(tmp_path):
    _run(tmp_path, _noise(11), cfg=_cfg(tmp_path, range_spectra=False))
    assert not (tmp_path / "RX" / "spectra").exists()


def test_minutes_append_and_a_torn_last_row_is_ignored(tmp_path):
    from hf_tec.core.spectra import SpectraWriter, read_spectra
    w = SpectraWriter(tmp_path, gate_microseconds=20, code_period_s=0.1, max_doppler_hz=1.0)
    for m in range(3):
        w.write("GAKONA", F0, T0 + timedelta(minutes=m), np.ones((100, 5_000)), 1.0, 0.0)
    f, = tmp_path.rglob("*.spec")
    f.write_bytes(f.read_bytes() + b"torn")
    s = read_spectra(f)
    assert list(s.time_unix) == [(T0 + timedelta(minutes=m)).timestamp() for m in range(3)]


# -- a distance is only as good as the clock behind it ------------------------------

def test_the_record_says_how_far_the_clock_could_move_the_distance(tmp_path):
    class Snap:
        t_level_active = "T4"
        standard = {"time_uncertainty_ns": 40_000_000.0}

    class Src:
        anchor = type("A", (), {"snapshot": Snap()})()

    got, _ = _run(tmp_path, _noise(1) + _beacon(1, 8_000, 0.2, -38), source=Src())
    r = got["GAKONA"]
    assert r["timing_tier"] == "T4"
    assert r["pseudorange_uncertainty_km"] == pytest.approx(0.040 * C_KM_S, rel=1e-3)   # 12,000 km


def test_without_an_authority_the_distance_claims_nothing(tmp_path):
    got, _ = _run(tmp_path, _noise(1) + _beacon(1, 8_000, 0.2, -38))
    assert got["GAKONA"]["timing_tier"] is None
    assert got["GAKONA"]["pseudorange_uncertainty_km"] is None


def test_plot_draws_the_hour(tmp_path):
    pytest.importorskip("matplotlib")
    from hf_tec.cli import main
    _run(tmp_path, _noise(10) + _beacon(1, 8_000, 0.2, -40))
    spec = next((tmp_path / "RX" / "spectra").rglob("*GAKONA*.spec"))
    out = tmp_path / "g.png"
    assert main(["plot", str(spec), "--out", str(out), "--mark-km", "2400"]) == 0
    assert out.read_bytes()[:4] == b"\x89PNG"


def test_a_beacon_one_gate_wide_still_shows_when_the_picture_has_fewer_rows():
    """3,000 gates share about 600 pixel rows.  Drawn as they are, a beacon in
    one gate thins to a fifth of a pixel and the eye misses it."""
    from hf_tec.plot import fold_gates
    db = np.zeros((3001, 4), np.float32)
    db[1207, 2] = 9.0
    rows, per_row = fold_gates(db)
    assert len(rows) <= 320
    assert rows[1207 // per_row, 2] == 9.0
    assert rows.sum() == 9.0
