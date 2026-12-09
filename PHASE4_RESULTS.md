# Phase 4 Scheduler Optimization Results (`Release_PGO_Max`)

**Binary:** `src/out/Release_PGO_Max/chrome.exe` (Official Build, `3×` local `rtwq` Speedometer 3.1 + `1×` official Win64 merged PGO, ThinLTO, `/arch:AVX2`, `/clang:-mtune=pantherlake`)

---

## 1. Value of the Three Scheduler Modes

1. **`legacy` (Baseline Blink Scheduler)**
   - **What it is:** Stock Chromium priority-based `TaskQueueSelector` and `MessagePumpDefault`.
   - **Value:** Serves as the control baseline for throughput, tail latency, and energy efficiency. Without deadline-aware scheduling or OS thread-scheduling hints, it suffers higher long-animation-frame (LoAF) counts, higher async tail latency, and greater CPU-cycle cost per benchmark point (`Cyc/Pt`).

2. **`adaptive` (Adaptive Deadline-Based Scheduler — ADBS)**
   - **What it is:** Unified Earliest-Deadline-First (EDF) `SequenceManager` scheduling with configurable admission guard (`admission_guard_floor`), dynamic urgency promotion (`approaching_threshold_ratio`), and budget relaxation.
   - **Value:** Improves scheduling efficiency purely in user space—no Windows-specific APIs required. In Phase 4, **`adaptive` delivers the strongest contended throughput and responsiveness** (`+8.67%` mean score, `-11.7%` `Cyc/Pt`, and `-32.4%` LoAF blocking time vs. `legacy`) while also posting `+5.99%` uncontended.

3. **`rtwq` (Adaptive Deadline + Windows RTWQ/MMCSS Bridge)**
   - **What it is:** Combines `adaptive`'s EDF core with `base::sequence_manager::RtwqWinBridge` (dynamic `RTWorkQ.dll` + `Avrt.dll`, MMCSS `Games` priority protection, hybrid P-core `SetThreadSelectedCpuSets` pinning, lock-free direct `WaitForMultipleObjects` wait on high-resolution timers, and idle-only `RtwqSetDeadline2` hints—all operating inside the Windows renderer sandbox).
   - **Value:** **Delivers the highest uncontended throughput and lowest tail latency** (`+6.90%` mean score, `11.47 ms` Async p95, `31.0` LoAFs, and lowest `0.451B` `Cyc/Pt`), and consistently reduces context switches under contention (`36,602` vs. `37,841` in `legacy`) with statistically significant contended gains (`+4.83%`, `p = 0.0250`).

---

## 2. Summary of Tests

Both benchmarks were executed using `chromium-adbs-rtwq/benchmarks/run_speedometer_abc.py` with `--disable-field-trial-config --warm-profile` (1 unscored warm-up iteration per mode to populate GPU/V8 caches), followed by **2 interleaved rounds × 4 scored iterations** (`legacy -> adaptive -> rtwq` in Round 1, reversed `rtwq -> adaptive -> legacy` in Round 2) with 15s thermal cooldowns between rounds to cancel thermal drift:

- **Uncontended Speedometer 3.1 ([`phase4_uncontended.json`](benchmarks/results/phase4_uncontended.json)):** Measures peak single-tab browser responsiveness, JS/DOM throughput, Async tail latency (`p95`/`p99`), and In-Page Long Animation Frames (LoAF) on an otherwise idle system.
- **PL1-Preheated Contended Speedometer 3.1 ([`phase4_contended.json`](benchmarks/results/phase4_contended.json)):** Spawns 6 background CPU-burn processes (`--bg-noise-threads 6`) with a 25-second thermal pre-heat (`--noise-preheat-sec 25`) before Round 1 so initial PL2 turbo boost is burned down and all modes compete under steady-state ~17 W PL1 power saturation and hybrid-core contention.

---

## 3. Phase 4 Benchmark Results

### Uncontended Speedometer 3.1
| Mode | Mean | Warm | Median | Delta (`p`) | Async p95 / p99 | LoAF # | Cyc/Pt | Power |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `legacy` | 30.55 | 32.61 | 32.48 | baseline | 12.04 / 14.37 ms | 35.0 | 0.477B | 15.8 W |
| `adaptive` | 32.38 | 34.50 | 34.29 | **+5.99%** (`0.0530`) | 11.87 / 13.29 ms | 33.5 | 0.459B | 16.0 W |
| `rtwq` | **32.65** | **34.84** | **34.49** | **+6.90%** (`0.0698`) | **11.47 / 13.17 ms** | **31.0** | **0.451B** | 15.9 W |

### PL1-Preheated Contended Speedometer 3.1 (6 Background CPU-Burn Processes)
| Mode | Mean | Warm | Median | Delta (`p`) | Async p95 / p99 | LoAF # / Block ms | Cyc/Pt | CtxSw/it | Power |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `legacy` | 17.02 | 18.30 | 18.23 | baseline | 26.73 / 31.22 ms | 102.5 / 503.9 ms | 1.384B | 37,841 | 16.9 W |
| `adaptive` | **18.49** | **19.69** | **19.49** | **+8.67%** (`0.0963`) | **24.16 / 28.06 ms** | **92.5 / 340.6 ms** | **1.222B** | 37,831 | 17.0 W |
| `rtwq` | 17.84 | 19.05 | 18.98 | **+4.83%** (`0.0250`) | 24.79 / 29.45 ms | 100.5 / 446.1 ms | 1.301B | **36,602** | 17.0 W |
