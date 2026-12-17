# Chromium Unified Adaptive Deadline & Windows RTWQ Scheduler (`v3-max-pgo-lnl`)

A reproducible cumulative patch set and benchmark harness integrating three Blink main-thread schedulers into a single official PGO + ThinLTO Chromium binary selected at runtime via `--blink-scheduler-mode`:

1. **`legacy`** — Stock Chromium priority-based `TaskQueueSelector` and `MessagePumpDefault`.
2. **`adaptive`** — Adaptive Deadline-Based Scheduler (`ADBS`): unified EDF `SequenceManager` scheduling with configurable admission guard (`admission_guard_floor`), dynamic urgency promotion (`approaching_threshold_ratio`), budget relaxation, and optional dynamic EWMA contraction/deferral.
3. **`rtwq`** — `adaptive` EDF core paired with `base::sequence_manager::RtwqWinBridge` (dynamic `RTWorkQ.dll` + `Avrt.dll`, contention-safe MMCSS `Games` default priority protection, hybrid P-core `SetThreadSelectedCpuSets` pinning with distributed non-CPU0 ideal processor assignment, lock-free direct `WaitForMultipleObjects` wait on high-resolution timers, and idle-only `RtwqSetDeadline2` hints — all working inside the Windows renderer sandbox).

---

## Base Chromium Revision & Verification

- **Base Commit:** `e67f4ba268d8ab51eec526dd7e1a7b09a4ffd1b1` (`[Actor] Preserve active tab selection across background detachment`, Chromium `161.0.8196.0`)
- **Build Configuration:** `is_official_build = true`, `chrome_pgo_phase = 2`, `use_thin_lto = true`, `thin_lto_enable_optimizations = true` ([`configs/args.release_pgo.gn`](configs/args.release_pgo.gn))
- **Unit Tests (`out\Release_Test`):**
  - `base_unittests.exe --gtest_filter="*SequenceManager*:*TaskQueue*:*Deadline*:*Rtwq*:*MessagePumpDefault*"`: **419 / 419 PASSED**
  - `blink_platform_unittests.exe --gtest_filter="*MainThreadScheduler*:*AdaptiveDeadline*"`: **120 / 120 PASSED**

---

## Baseline Speedometer 3.1 Results (`v1-baseline`)

Measured on **Intel Core Ultra 7 268V (Lunar Lake, 4 P-cores + 4 LPE-cores)**, Windows 11 26H2, 10 iterations per mode using [`benchmarks/run_speedometer_abc.py`](benchmarks/run_speedometer_abc.py):

### Uncontended ([`benchmarks/results/speedometer3_abc_uncontended.json`](benchmarks/results/speedometer3_abc_uncontended.json))

| Mode | Mean | Warm Mean (iters 2–10) | Median | Max | Delta vs. `legacy` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `legacy` | 31.19 | 32.04 | 32.91 | 33.46 | baseline |
| `adaptive` | 33.55 | 34.48 | 34.44 | 34.97 | **+7.57%** |
| `rtwq` | 33.25 | 34.22 | 34.58 | 35.10 | **+6.60%** |

### Contended — 6 Background CPU-Burn Processes, Order-Balanced ABC + CBA

To cancel Lunar Lake PL2 → PL1 thermal throttling across a 30-iteration run, contention was measured in both forward (`legacy -> adaptive -> rtwq`) and reversed (`rtwq -> adaptive -> legacy`) orders:

| Mode | ABC Mean ([unreversed](benchmarks/results/speedometer3_abc_contended.json)) | CBA Mean ([reversed](benchmarks/results/speedometer3_abc_contended_reversed.json)) | Balanced Mean | Delta vs. `legacy` |
| :--- | :---: | :---: | :---: | :---: |
| `legacy` | 23.66 | 18.54 | **21.10** | baseline |
| `adaptive` | 20.22 | 19.82 | **20.02** | -5.12% |
| `rtwq` | 20.31 | 27.83 | **24.07** | **+14.08%** |

---

## Phase 2 Interleaved Results (`--disable-field-trial-config --warm-profile`, 4 Rounds × 5 Iterations)

### Uncontended ([`benchmarks/results/phase2_uncontended.json`](benchmarks/results/phase2_uncontended.json))

| Mode | Mean | Warm | Median | Delta vs. `legacy` | Paired `p` | Async p95 | LoAF # | Power | Score/W |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `legacy` | 31.82 | 33.45 | 33.41 | baseline | — | 12.60 ms | 39.8 | 12.7 W | 2.512 |
| `adaptive` | 33.44 | 35.08 | 34.87 | **+5.07%** | `0.0004` | 11.79 ms | 32.3 | 12.9 W | **2.585** |
| `rtwq` | **33.88** | **35.52** | **35.29** | **+6.46%** | `0.0001` | **11.50 ms** | **30.8 (-22.6%)** | 13.2 W | 2.560 |

### Contended — 6 Background CPU-Burn Processes ([`benchmarks/results/phase2_contended.json`](benchmarks/results/phase2_contended.json))

| Mode | Mean | Median | Async p99 | Power | Joules/iter | Score/W |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `legacy` | 19.82 | 18.59 | 28.65 ms | 20.2 W | 89.7 J | 0.980 |
| `adaptive` | 18.81 | **19.69** | 28.72 ms | 17.3 W | **82.0 J** | **1.090 (+11.2%)** |
| `rtwq` | 18.82 | **19.23** | **27.74 ms** | 17.4 W | **82.3 J** | **1.079 (+10.1%)** |

*(In `phase2_contended.json`, `legacy` started in Round 1 Slot 1 under cold-chassis PL2 boost at 20.2 W average before PL1 saturation at 17.3–17.4 W; on median score and energy efficiency, `adaptive` and `rtwq` both outperform `legacy` by ~10–11% Score/W.)*

---

## Phase 3 Optimized RTWQ Results (`v2-rtwq-optimized`, `--disable-field-trial-config --warm-profile`)

Phase 3 optimizations: lock-free direct `WaitForMultipleObjects` wait on `{event, high-res timer}` removing the RTWQ worker-thread hop and per-sleep mutex locks, contention-safe MMCSS `Games` default (eliminating `Pro Audio`'s 20% starvation throttle), spread non-CPU0 ideal P-core assignment, and lazy `SelectionReferenceTime` QPC sampling.

### Uncontended (2 Interleaved Rounds × 4 Iterations — [`benchmarks/results/phase3_uncontended.json`](benchmarks/results/phase3_uncontended.json))

| Mode | Mean | Warm | Median | Delta (`p`) | Async p95 / p99 | LoAF # | Power | J/iter | Score/W |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `legacy` | 30.62 | 32.62 | 32.57 | baseline | 12.13 / 14.56 ms | 30.0 | 14.0 W | 44.8 J | 2.194 |
| `adaptive` | 32.35 | 34.46 | **34.27** | **+5.66%** (`0.0322`) | 11.54 / **13.38 ms** | 26.5 | 13.8 W | 44.4 J | 2.342 |
| `rtwq` | **32.44** | **34.56** | 34.25 | **+5.94%** (`0.0127`) | **11.15** / 13.48 ms | **25.0** | **12.5 W** | **40.8 J (-8.9%)** | **2.599 (+18.5%)** |

### PL1-Preheated Contended — 6 CPU-Burn Processes (2 Rounds × 4 Iters, `--noise-preheat-sec 25` — [`benchmarks/results/phase3_contended.json`](benchmarks/results/phase3_contended.json))

| Mode | Mean | Warm | Median | Delta | Async p95 / p99 | LoAF # / Block ms | Cyc/Pt | CtxSw/it | Power | Score/W |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `legacy` | 17.39 | 18.60 | 18.64 | baseline | 25.80 / 29.58 ms | 101.5 / 439.5 ms | 1.310B | 37,397 | 16.9 W | 1.027 |
| `adaptive` | 18.45 | 19.72 | 19.49 | **+6.10%** | 23.62 / 27.43 ms | 96.0 / 316.0 ms | 1.237B | 36,073 | 17.0 W | 1.085 |
| `rtwq` | **18.99** | **20.25** | **19.81** | **+9.26%** | **22.79 / 25.93 ms** | **94.5 / 297.7 ms (-32%)** | **1.170B (-10.7%)** | **35,527** | 17.0 W | **1.116 (+8.7%)** |

*(With 25s pre-heat burning down PL2 turbo beforehand, all contended runs operated at 16.9–17.0 W PL1 steady state.)*

---

## Phase 4 Results (`v3-max-pgo-lnl` / `Release_PGO_Max`, `--disable-field-trial-config --warm-profile`)

Phase 4 adds [`patches/optional_perf_tweaks.patch`](patches/optional_perf_tweaks.patch) (PartitionAlloc empty slot-span ring & renderer `SchedulerLoopQuarantine` removal, `kRecordLockAcquisitionTime` off, `LockImpl` 64-spin before `AcquireSRWLockExclusive`, V8 `MUST_USE_FOREGROUND` worker policy, and 16-token HTML parser yield throttling), [`patches/optional_x86_64_v3_lnl.patch`](patches/optional_x86_64_v3_lnl.patch) (`/arch:AVX2` + `/clang:-mtune=pantherlake`), `enable_separate_pgo = false` + `disable_fieldtrial_testing_config = true`, and `3×` local Speedometer + `1×` official Win64 merged PGO + ThinLTO ([`configs/args.release_pgo_max.gn`](configs/args.release_pgo_max.gn)), packaged into `out\Release_PGO_Max\mini_installer.exe`. See [`PHASE4_RESULTS.md`](PHASE4_RESULTS.md) for the full breakdown.

### Uncontended (4 Interleaved Rounds × 5 Iters — [`phase4_uncontended.json`](benchmarks/results/phase4_uncontended.json)) vs. Official Chrome 158 ([`phase4_stock_chrome158.json`](benchmarks/results/phase4_stock_chrome158.json))

| Build / Mode | Mean | Warm | Median | Delta (`p`) | Async p95 / p99 | LoAF # / Block ms | Cyc/Pt | Power | Score/W |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Official Chrome 158 (`stock`) | 28.41 | 30.24 | 29.45 | -0.04% vs. `legacy` | 13.56 / 21.54 ms | 59.0 / 28.6 ms | 0.516B | **12.84 W** | 2.211 |
| `Release_PGO_Max` (`legacy`) | 28.42 | 29.93 | 29.20 | baseline | 14.68 / 21.25 ms | 56.0 / 26.8 ms | 0.506B | 14.94 W | 1.902 |
| `Release_PGO_Max` (`adaptive`) | 30.12 | 31.49 | 30.89 | **+6.06%** (`0.0390`) | 11.62 / 19.59 ms | 47.8 / 30.6 ms | 0.476B | 15.38 W | 1.958 |
| `Release_PGO_Max` (`rtwq`) | **39.02** | **41.03** | **40.71** | **+37.41%** (`0.0004`) | **10.27 / 12.00 ms** | **29.5 / 0.0 ms** | **0.354B** | 15.89 W | **2.456 (+29.1%)** |

### PL1-Preheated Contended — 6 CPU-Burn Processes (2 Rounds × 4 Iters, `--noise-preheat-sec 25` — [`benchmarks/results/phase4_contended.json`](benchmarks/results/phase4_contended.json))

| Mode | Mean | Warm | Median | Delta (`p`) | Async p95 / p99 | LoAF # / p95 ms | Cyc/Pt | Kern% | Power | Score/W |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `legacy` | **20.32** | **21.64** | **21.36** | baseline | **21.89 / 25.08 ms** | **93.5** / 90.1 ms | **1.002B** | 19.6% | **16.92 W** | **1.201** |
| `adaptive` | 20.04 | 21.52 | 20.88 | -1.34% (`0.1637`) | 22.87 / 26.01 ms | 100.0 / 96.3 ms | 1.061B | 19.0% | 17.03 W | 1.177 |
| `rtwq` | 20.11 | 21.43 | 21.26 | -1.00% (`0.5855`) | 22.70 / 26.03 ms | 107.5 / **84.2 ms** | 1.092B | **17.8%** | 16.96 W | 1.186 |

*(All three Phase 4 contended modes gained +5.9% to +16.8% over Phase 3 `17.39–18.99` at steady 16.9–17.0 W PL1.)*

### Head-to-Head vs. Official Chrome `159.0.8154.108` (4 Rounds × 5 Iters — [`phase4_uncontended_vs_chrome159.json`](benchmarks/results/phase4_uncontended_vs_chrome159.json), [`phase4_stock_chrome159.json`](benchmarks/results/phase4_stock_chrome159.json))

| Build / Mode | Mean | Warm | Median | Peak | IQR | vs. Chrome 159 | vs. `legacy` (`p`) | Async p95 / p99 | LoAF # / Block ms | Cyc/Pt | Power | Score/W |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Chrome `159.0.8154.108` | 33.02 | 34.98 | 34.69 | 36.77 | 2.64 | baseline | — | 12.47 / 15.28 ms | 30.8 / 0.0 ms | 0.406B | **11.19 W** | **2.951** |
| `Release_PGO_Max` (`legacy`) | 33.13 | 35.07 | 34.87 | 36.20 | 1.86 | +0.33% | baseline | 11.68 / 15.57 ms | 38.5 / 9.2 ms | 0.408B | 13.35 W | 2.482 |
| `Release_PGO_Max` (`adaptive`) | 34.82 | 36.70 | 36.32 | 38.32 | 1.85 | **+5.45%** | **+5.10%** (`0.0005`) | 10.66 / 13.09 ms | 34.8 / 3.8 ms | 0.391B | 14.07 W | 2.475 |
| `Release_PGO_Max` (`rtwq`) | **38.40** | **40.36** | **40.04** | **42.41** | **1.59** | **+16.29%** | **+15.92%** (`0.0006`) | **10.41 / 12.27 ms** | **21.8 / 0.0 ms** | **0.352B** | 14.18 W | 2.709 |

*(Note: automated harness runs use a fresh temp `--user-data-dir` without Google's live Finch variations seed, 5 iterations per launch [20% weight on cold iter 1], and unfocused background windows — where `rtwq` maintains P-core `CpuSet` + MMCSS `Games` turbo residency at `14.18 W` while unfocused stock Chrome draws `11.19 W` vs. manual foreground ~`39.8`.)*

---

## Repository Layout

| Path | Purpose |
| :--- | :--- |
| [`patches/unified_adbs_rtwq_scheduler.patch`](patches/unified_adbs_rtwq_scheduler.patch) | Clean cumulative Chromium scheduler patch (39 files: 33 modified + 6 new) |
| [`patches/win_sdk_26100_compat.patch`](patches/win_sdk_26100_compat.patch) | Optional compatibility patch when building with Windows SDK `10.0.26100.0` on VS 2026 |
| [`patches/optional_perf_tweaks.patch`](patches/optional_perf_tweaks.patch) | Optional Phase 4 PartitionAlloc, `LockImpl` spin, V8 job policy, and HTML parser yield optimizations |
| [`patches/optional_x86_64_v3_lnl.patch`](patches/optional_x86_64_v3_lnl.patch) | Optional Lunar Lake / Panther Lake `/arch:AVX2` + `-mtune=pantherlake` compiler tuning (`use_intel_lnl_opt`) |
| [`configs/args.release_pgo.gn`](configs/args.release_pgo.gn) | Official PGO + ThinLTO GN build arguments |
| [`configs/args.release_pgo_gen.gn`](configs/args.release_pgo_gen.gn) | Phase 1 local PGO instrumentation GN arguments (`Release_PGO_Gen`) |
| [`configs/args.release_pgo_max.gn`](configs/args.release_pgo_max.gn) | Phase 2 merged local (`3×`) + official (`1×`) PGO + ThinLTO GN arguments (`Release_PGO_Max`) |
| [`configs/.gclient.example`](configs/.gclient.example) | Example `.gclient` enabling `checkout_pgo_profiles = True` |
| [`scripts/apply_patches.ps1`](scripts/apply_patches.ps1) | PowerShell 5.1 helper to create the branch and apply patches cleanly |
| [`scripts/collect_local_pgo.py`](scripts/collect_local_pgo.py) | Local PGO `.profraw` collector (with graceful Chrome shutdown) and `3:1` official profile merger |
| [`benchmarks/run_speedometer_abc.py`](benchmarks/run_speedometer_abc.py) | Thermally-balanced interleaved 3-way Speedometer 3.1 runner with LoAF/Async tail-latency & OS telemetry |
| [`benchmarks/win_telemetry.py`](benchmarks/win_telemetry.py) | Zero-dependency Windows x64 process-tree (`NtQuerySystemInformation`), cycle, priority, and PDH power sampler |
| [`benchmarks/test_win_telemetry.py`](benchmarks/test_win_telemetry.py) | Unit/smoke test for `ProcessTreeMonitor` and `SystemPowerMonitor` |
| [`benchmarks/results/`](benchmarks/results/) | Captured `v1-baseline`, `phase2`, `phase3`, and `phase4` JSON results |
| [`PHASE4_RESULTS.md`](PHASE4_RESULTS.md) | Summary of Phase 4 results, test methodology, and mode value propositions |
| [`REPRODUCE.md`](REPRODUCE.md) | Full build, flag reference, and reproduction instructions |

---

## Quick Start

```powershell
# 1. Apply the unified scheduler patch to your Chromium src checkout
.\scripts\apply_patches.ps1 -ChromiumSrc "C:\path\to\chromium\src"

# 2. Copy build configuration and generate Ninja files
Copy-Item .\configs\args.release_pgo.gn C:\path\to\chromium\src\out\Release_PGO\args.gn
cd C:\path\to\chromium\src
gn gen out\Release_PGO
autoninja -C out\Release_PGO chrome

# 3. Run the thermally-balanced Phase 2 benchmark (disables unshipped field trials by default)
python3.bat .\benchmarks\run_speedometer_abc.py --rounds 4 --iterations 5 --warm-profile --cooldown-sec 15 --chrome-exe C:\path\to\chromium\src\out\Release_PGO\chrome.exe --speedometer-dir C:\path\to\chromium\src\third_party\speedometer\v3.1
```

Outputs three summary tables — **Throughput & Paired Statistics** (including two-tailed paired `p`-values), **Tail Latency & Frame Pacing** (`Async p95/p99` and in-page `LoAF`), and **Compute, Scheduling & Power Efficiency** (`Cyc/Iter`, `Cyc/Pt`, `CtxSw/it`, `MaxPri`, `PeakWS`, and PDH `Power`) — and writes detailed per-round + aggregated JSON results. See [`REPRODUCE.md`](REPRODUCE.md) for full options and manual PowerShell launch commands.

---

## License

Patches and build scripts targeting Chromium follow Chromium's [BSD-3-Clause license](https://chromium.googlesource.com/chromium/src/+/main/LICENSE).
