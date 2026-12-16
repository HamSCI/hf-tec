# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when
working with code in this repository.

## What this project is

**hf-tec** is a Python client for the HamSCI (Ham Radio
Science Citizen Investigation) sigmond suite that mimics the receive
sites of the high-frequency (HF) PRN-coded beacon network described
by Hysell et al. (2018, *JGR Space Physics* 123:6851–6864) and
Aricoche & Hysell (2024, *JGR ML&C* 1).  It subscribes to per-frequency
I/Q multicast streams from `radiod` via `ka9q-python`, correlates each
frame against a bank of pseudorandom-noise replicas, and produces
JSON-Lines (JSONL) per-minute records of pseudorange, Doppler shift,
and amplitude for each (transmitter, receiver, frequency) link.

Part of the HamSCI sigmond suite — see
`/opt/git/sigmond/sigmond/CLAUDE.md` (orchestrator) and
`/opt/git/sigmond/CLAUDE.md` (umbrella) for cross-repo context.
Follows the same Pattern A install layout and contract surface as
`psk-recorder`, `wspr-recorder`, `hfdl-recorder`, `codar-sounder`,
and `hf-timestd`.

Documentation layout:

- `README.md` — top-level summary + status + install.
- `docs/RECEIVER.md` — receiver methodology (network description,
  waveform parameters, DSP chain, output schema, open gaps).
- this file — developer / operator briefing.

## Status

**v0.1.0 — scaffolding, locked-mode-capable as of 2026-05-29.**
Full DSP pipeline structured.  Hysell's per-station PRN generator
is wired in (`core/correlate.py:generate_prn_code`); the recorder
defaults to locked mode.  Per-Tx seeds in `data/stations.toml`:
Poker Flat = 0, Gakona = 1, Palmer = 2.  Cornell is still planned
and has no seed assigned, so the pipeline skips it with a warning.

Outstanding from `docs/RECEIVER.md` §6: amplitude calibration
reference (lower priority — only affects cross-receiver
comparison, not the per-receiver inversion).  All other
previously-open gaps are closed.

## Authors

- Michael Hauan (AC0G, GitHub: mijahauan)
- Repo: https://github.com/HamSCI/hf-tec

## Quick reference

```bash
# Development — uv canonical
uv sync --extra dev
uv run pytest tests/ -v
uv run pytest tests/test_correlate.py -v       # one file
uv run pytest -k contract -v                   # by keyword

# Production install / upgrade (uses sigmond's shared _ensure_uv helper)
sudo ./scripts/install.sh           # first-run: user, venv, config, systemd
sudo ./scripts/deploy.sh            # ongoing: refresh editable install + restart

# CLI (current — verify against `hf-tec --help`)
hf-tec inventory --json      # per-instance resource view
hf-tec validate --json       # config validation
hf-tec version --json        # version + git sha
hf-tec status                # health check
hf-tec daemon --config /etc/hf-tec/hf-tec-config.toml --instance my-rx888
```

## Architecture

```
radiod (ka9q-radio, IQ preset)
  │  one channel per known Tx frequency (2.9 + 3.4 MHz)
  │  ka9q-python ensure_channel(low_edge, high_edge) → ~100 kHz BW,
  │  100 kS/s decimated I/Q
  ▼
hf-tec daemon (one per radiod, = one systemd instance)
  │
  ├─ FreqPipeline(2.9 MHz)
  │    ├─ ka9q.MultiStream subscription → 100 ms frames (10,000 samples)
  │    ├─ ReplicaBank: one PRN replica per known Tx, precomputed FFT
  │    ├─ correlate frame against every replica in parallel (FFT-based)
  │    ├─ stack 100 successive range profiles (10 s coherent integration)
  │    ├─ slow-time FFT → range-Doppler matrix per Tx
  │    ├─ 6 × 10-s power averaging (1 min incoherent integration)
  │    └─ first-hop detector → (pseudorange, Doppler, amplitude) per Tx
  ├─ FreqPipeline(3.4 MHz)
  ▼
Output (core/output.py)
  │   one JSONL record per (Tx, Rx, freq) per minute
  │   /var/lib/hf-tec/<radiod_id>/YYYY/MM/DD.jsonl
  │   additive hf_tec.spots row via sigmond.hamsci_sink.Writer
```

## Project structure

```
src/hf_tec/
  cli.py              # argparse entry; subcommands listed above
  config.py           # TOML loader, per-instance resolution
  contract.py         # inventory/validate JSON builders (contract v0.8)
  stations.py         # known Tx/Rx site database (loaded from
                      # /etc/hf-tec/stations.toml)
  version.py          # GIT_INFO dict for provenance
  core/
    daemon.py         # HfTecRecorder: orchestrates per-frequency pipelines
    stream.py         # HfTecSource: ka9q-python wideband I/Q + framing
    correlate.py      # PRN code generator (STUB) + FFT-based correlator
    coherent.py       # coherent integration → range-Doppler matrix
    detect.py         # first-hop detector + Doppler 1st-moment + amplitude
    pipeline.py       # FreqPipeline: per-frequency orchestrator
    output.py         # JSONL writer + hamsci_sink writer
tests/                # config / contract / correlator / detector tests
config/
  hf-tec-config.toml.template
data/
  stations.toml       # network topology — three Alaska Tx (Poker Flat,
                      # Gakona, Palmer) + planned Cornell; per-site
                      # prn_seed required for locked-mode correlation
systemd/
  hf-tec@.service  # Template unit; %i = radiod_id
scripts/
  install.sh          # First-run bootstrap (Pattern A)
  deploy.sh           # Editable-install refresh
deploy.toml           # Sigmond deploy manifest
docs/
  RECEIVER.md         # Methodology and open gaps
```

## Key design decisions

- **One systemd instance per radiod** (`hf-tec@<radiod_id>.service`),
  matching the other recorders.
- **One ka9q-radio channel per Tx frequency.** Wideband I/Q at ≈100 kS/s,
  with `low_edge`/`high_edge` overrides on `ensure_channel` so the
  full ±50 kHz around each Tx frequency is captured (matches Hysell §2's
  100 kS/s decimated rate).
- **FFT-based circular cross-correlation** for the PRN correlator —
  5,000-chip code at 20 µs, 10,000-sample frame starting on a UTC
  100 ms mark, single 10,000-point FFT pair
  per (Tx, freq) per 100 ms.  Replica FFTs precomputed once at startup.
- **Coherent integration over 10 s** (100 successive code reps) yields
  0.1 Hz Doppler resolution and 100× post-correlator gain.
- **Incoherent integration over 1 min** (6 × 10 s power averaging)
  matches Hysell §2's 1-minute cadence.
- **First-hop only** (matches Hysell 2018 + 2024) — first range bin
  exceeding the configured SNR threshold above noise floor.
- **JSONL canonical L1 artefact**, additive hamsci sink for cross-client
  aggregation; optional `.out.mod` legacy writer for direct JRO
  inversion pipeline consumption is a follow-up.
- **No real detection yet.**  Everything is proven on synthetic signals
  only.  The beacons run only when Dr. Hysell switches them on.
- **`pseudorange_km` is the one-way path** (delay × c, never halved).
  Dr. Hysell quotes HALF the path (equivalent monostatic range; their
  reply, 2026-12-16), so halve ours before comparing with their numbers.
- **The first peak is usually sporadic E**, and it is real (same reply).
  Never skip it as a ground wave.
- **Range-sorted spectra** (`core/spectra.py`, `hf-tec plot`) let a person
  judge an hour by eye, whatever the detector decided.

## Client contract (v0.8)

`src/hf_tec/contract.py` declares
`CONTRACT_VERSION = "0.8"`.  Authoritative spec:
`/opt/git/sigmond/sigmond/docs/CLIENT-CONTRACT.md`.

Sections implemented in scaffolding:

- **§1 / §2 / §3 / §4 / §5** — native TOML config, radiod-id binding,
  self-describe CLI (`inventory`/`validate`/`version` `--json`),
  templated systemd unit, `deploy.toml` manifest.
- **§6 / §7** — uses ka9q-python `MultiStream`; data destination read
  from `ChannelInfo`, never client-specified.
- **§8** — `RADIOD_<id>_CHAIN_DELAY_NS` read from `coordination.env`.
- **§10 / §11** — `log_paths` in inventory output; daemon process log
  goes to systemd journal.  `HF_TEC_LOG_LEVEL` /
  `CLIENT_LOG_LEVEL` honored on startup.
- **§12** — validate hardening (config presence, station list sanity,
  PRN-stub warning surfaced explicitly).
- **§17** — hamsci sink writer (`hf_tec.spots`) alongside canonical
  JSONL.
- **§18 (timing authority)** — every source anchors through
  `hamsci_dsp.timing.acquire_anchor_utc` (`core/stream.py:_compute_anchor_utc`).
  That helper maps the first RTP timestamp with `ka9q.rtp_to_utc` and adds
  hf-timestd's published RTP→UTC offset whenever
  `/run/hf-timestd/authority.json` reads fresh.  Every frame label then
  projects off that anchor by sample count (METROLOGY §4.5 RTP-reference
  invariant), so the labels ride the authority.  `inventory` reports
  `uses_timing_calibration = true` and reads `timing_authority_applied` from
  the block the running daemon leaves at
  `/var/lib/hf-tec/<instance>/timing-authority.json` once a minute
  (`core/applied_state.py`).  A stale or absent file reads as null.  Only
  the absolute code-epoch PRN alignment on top of this anchor remains open
  (`TEC-F-092`).

Deferred:

- **§14** — config init/edit wizard via `sigmond.wizard_dispatch`
  (operator hand-edits the TOML for now).

## Production paths

- Config: `/etc/hf-tec/hf-tec-config.toml`
- Stations DB: `/etc/hf-tec/stations.toml`
- JSONL spool: `/var/lib/hf-tec/<radiod_id>/YYYY/MM/DD.jsonl`
- Per-band logs: systemd journal — `journalctl -u hf-tec@<radiod_id>`
- Venv: `/opt/hf-tec/venv`
- Source: `/opt/git/sigmond/hf-tec` (editable install)
- Service user: `hftec:hftec`

## References

- Hysell et al. (2018) — receiver architecture and DSP chain
  (§2 specifies the full chain: 10 MS/s ADC → 1 MS/s → 100 kS/s →
  100 ms code rep → 10 s coherent → 1 min incoherent).
- Aricoche & Hysell (2024) — current network topology (5 Tx, 6 Rx),
  expanded observables (amplitude added to the 2018 pseudorange +
  Doppler).
- `README.md` — operator-facing overview.
- `docs/RECEIVER.md` — methodology with explicit gap markers.
