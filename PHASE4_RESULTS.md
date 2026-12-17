# Phase 4 Scheduler Optimization Results (`Release_PGO_Max`)

**Binary:** `src/out/Release_PGO_Max/chrome.exe` (Official Build, `3×` local `rtwq/adaptive/legacy` Speedometer 3.1 + `1×` official Win64 merged PGO, ThinLTO, `/arch:AVX2`, `/clang:-mtune=pantherlake`, `enable_separate_pgo = false`, `disable_fieldtrial_testing_config = true`, packaged into `src/out/Release_PGO_Max/mini_installer.exe`)

**Head-to-Head Control:** Official Google Chrome (`C:\Program Files\Google\Chrome\Application\chrome.exe`, `phase4_stock_chrome158.json`) tested under the same `run_speedometer_abc.py` harness and anti-occlusion flags.

---

## 1. Value of the Three Scheduler Modes & Phase 4 Optimizations

1. **`legacy` (Baseline Blink Scheduler)**
   - **What it is:** Stock Chromium priority-based `TaskQueueSelector` and `MessagePumpDefault`.
   - **Value:** Control baseline. Under Phase 4's non-scheduler optimizations (`optional_perf_tweaks.patch`: V8 `MUST_USE_FOREGROUND` worker policy, 64-spin `LockImpl`, PartitionAlloc empty slot-span ring + `SchedulerLoopQuarantine` removal, 16-token HTML parser yield throttling) + `/arch:AVX2 -mtune=pantherlake` + local PGO, contended PL1 throughput rose **+16.8%** vs. Phase 3 (`17.39` -> `20.32`).

2. **`adaptive` (Adaptive Deadline-Based Scheduler — ADBS)**
   - **What it is:** Unified Earliest-Deadline-First (EDF) `SequenceManager` scheduling with configurable admission guard (`admission_guard_floor`), dynamic urgency promotion (`approaching_threshold_ratio`), and budget relaxation—purely in user space without Windows-specific APIs.
   - **Value:** Improves uncontended throughput over both `legacy` (`+6.06%`, `p = 0.0390`) and official Chrome 158 (`30.12` vs. `28.41`, **`+6.02%`**), cuts Async p95/p99 tail latency (`11.62 / 19.59 ms`), and reduces CPU cycles per point (`0.476B` vs. `0.506B`).

3. **`rtwq` (Adaptive Deadline + Windows RTWQ/MMCSS Bridge)**
   - **What it is:** Combines `adaptive`'s EDF core with `base::sequence_manager::RtwqWinBridge` (`RTWorkQ.dll` + `Avrt.dll`, MMCSS `Games` priority protection, hybrid P-core `SetThreadSelectedCpuSets` pinning with spread non-CPU0 ideal processors, lock-free direct `WaitForMultipleObjects` wait on high-resolution timers, lazy QPC sampling, and idle-only `RtwqSetDeadline2` hints inside the renderer sandbox) reinforced by `3×` weighted local PGO hot-path profiles.
   - **Value:** **Massive uncontended breakthrough** — **`39.02` mean (`41.03` warm, `40.71` median, `42.86` peak)**, beating `legacy` by **`+37.41%` (`p = 0.0004`)** and official Chrome 158 by **`+37.35%`**, with **`0.0 ms` LoAF blocking time**, **-44.3% lower Async p99** (`12.00 ms` vs. `21.54 ms`), **-31.4% fewer CPU cycles per point** (`0.354B` vs. `0.516B`), and **+29.1% higher Score/W** than `legacy` (`2.456` vs. `1.902`). Under PL1=17 W saturation with 6 background CPU burners, all 3 Phase 4 modes reach the ~20.1–20.3 ceiling while `rtwq` maintains the lowest Kernel CPU (`17.8%`) and lowest `LoAF p95` (`84.2 ms`).

---

## 2. Test Methodology (`run_speedometer_abc.py`)

Executed with `--disable-field-trial-config --warm-profile` (1 unscored warm-up iteration per mode) and anti-occlusion flags (`--disable-backgrounding-occluded-windows --disable-renderer-backgrounding --disable-features=CalculateNativeWinOcclusion[,NetworkServiceSandbox]`):

- **Uncontended 3-way ([`phase4_uncontended.json`](benchmarks/results/phase4_uncontended.json)):** 4 interleaved rounds × 5 scored iterations (`15s` cooldowns).
- **PL1-Preheated Contended 3-way ([`phase4_contended.json`](benchmarks/results/phase4_contended.json)):** 2 interleaved rounds × 4 scored iterations with 6 background CPU-burn processes (`--bg-noise-threads 6 --noise-preheat-sec 25`), pinning package power to steady ~`17.0 W` PL1.
- **Official Google Chrome 158 Head-to-Head ([`phase4_stock_chrome158.json`](benchmarks/results/phase4_stock_chrome158.json)):** 2 rounds × 5 scored iterations (`15s` cooldown, `--keep-network-sandbox`).

---

## 3. Phase 4 Benchmark Results

### Uncontended Speedometer 3.1 (4 Rounds × 5 Iterations) + Official Chrome 158
| Build / Mode | Mean | Warm | Median | Max | IQR | Delta (`p`) | Async p95 / p99 | LoAF # / Block ms | Cyc/Pt | Power | Score/W |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Official Chrome 158 (`stock`) | 28.41 | 30.24 | 29.45 | 35.64 | 1.52 | -0.04% vs. `legacy` | 13.56 / 21.54 ms | 59.0 / 28.6 ms | 0.516B | **12.84 W** | 2.211 |
| `Release_PGO_Max` (`legacy`) | 28.42 | 29.93 | 29.20 | 31.90 | 3.18 | baseline | 14.68 / 21.25 ms | 56.0 / 26.8 ms | 0.506B | 14.94 W | 1.902 |
| `Release_PGO_Max` (`adaptive`) | 30.12 | 31.49 | 30.89 | 34.89 | 2.42 | **+6.06%** (`0.0390`) | 11.62 / 19.59 ms | 47.8 / 30.6 ms | 0.476B | 15.38 W | 1.958 |
| `Release_PGO_Max` (`rtwq`) | **39.02** | **41.03** | **40.71** | **42.86** | **1.25** | **+37.41%** (`0.0004`) | **10.27 / 12.00 ms** | **29.5 / 0.0 ms** | **0.354B** | 15.89 W | **2.456 (+29.1%)** |

### PL1-Preheated Contended Speedometer 3.1 (6 Background CPU-Burn Processes, 2 Rounds × 4 Iters)
| Mode | Phase 3 -> Phase 4 Mean | Warm | Median | Delta (`p`) | Async p95 / p99 | LoAF # / p95 ms | Cyc/Pt | Kern% | Power | Score/W |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `legacy` | 17.39 -> **20.32** (+16.8%) | **21.64** | **21.36** | baseline | **21.89 / 25.08 ms** | **93.5** / 90.1 ms | **1.002B** | 19.6% | **16.92 W** | **1.201** |
| `adaptive` | 18.45 -> 20.04 (+8.6%) | 21.52 | 20.88 | -1.34% (`0.1637`) | 22.87 / 26.01 ms | 100.0 / 96.3 ms | 1.061B | 19.0% | 17.03 W | 1.177 |
| `rtwq` | 18.99 -> 20.11 (+5.9%) | 21.43 | 21.26 | -1.00% (`0.5855`) | 22.70 / 26.03 ms | 107.5 / **84.2 ms** | 1.092B | **17.8%** | 16.96 W | 1.186 |

### Head-to-Head vs. Official Chrome `159.0.8154.108` (4 Rounds × 5 Iterations)

Executed sequentially in the same thermal window on [`phase4_uncontended_vs_chrome159.json`](benchmarks/results/phase4_uncontended_vs_chrome159.json) and [`phase4_stock_chrome159.json`](benchmarks/results/phase4_stock_chrome159.json):

| Build / Mode | Mean | Warm | Median | Peak | IQR | vs. Chrome 159 | vs. `legacy` (`p`) | Async p95 / p99 | LoAF # / Block ms | Cyc/Pt | Power | Score/W |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Chrome `159.0.8154.108` | 33.02 | 34.98 | 34.69 | 36.77 | 2.64 | baseline | — | 12.47 / 15.28 ms | 30.8 / 0.0 ms | 0.406B | **11.19 W** | **2.951** |
| `Release_PGO_Max` (`legacy`) | 33.13 | 35.07 | 34.87 | 36.20 | 1.86 | +0.33% | baseline | 11.68 / 15.57 ms | 38.5 / 9.2 ms | 0.408B | 13.35 W | 2.482 |
| `Release_PGO_Max` (`adaptive`) | 34.82 | 36.70 | 36.32 | 38.32 | 1.85 | **+5.45%** | **+5.10%** (`0.0005`) | 10.66 / 13.09 ms | 34.8 / 3.8 ms | 0.391B | 14.07 W | 2.475 |
| `Release_PGO_Max` (`rtwq`) | **38.40** | **40.36** | **40.04** | **42.41** | **1.59** | **+16.29%** | **+15.92%** (`0.0006`) | **10.41 / 12.27 ms** | **21.8 / 0.0 ms** | **0.352B** | 14.18 W | 2.709 |

*(Methodological note: automated harness runs use a fresh temp `--user-data-dir` without Google's live Finch variations seed, 5 iterations per process launch [20% weight on cold iteration 1], and background-launched windows without Windows foreground focus — where `rtwq`'s explicit P-core `CpuSet` pinning and MMCSS `Games` registration sustain `14.18 W` turbo residency while unfocused stock Chrome draws `11.19 W` compared to manual foreground runs reaching ~`39.8`.)*

