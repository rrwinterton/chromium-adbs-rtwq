# Unified 3-Mode Blink Scheduler (`legacy` / `adaptive` / `rtwq`) — Build & Reproduction Guide

This repository packages a cumulative patch set and benchmark harness to build a single official PGO + ThinLTO Chromium binary (`src\out\Release_PGO\chrome.exe`) integrating all three Blink scheduler modes behind command-line flags:

1. **`legacy` (Baseline Blink Scheduler)**: Stock Chromium priority-based `TaskQueueSelector` and `MessagePumpDefault`.
2. **`adaptive` (Upgraded Adaptive Deadline Scheduler)**: `SequenceManager` unified EDF scheduler with configurable `admission_guard_floor`, dynamic `approaching_threshold_ratio`, `allow_budget_relaxation_above_nominal`, and optional dynamic EWMA budget contraction/deferral.
3. **`rtwq` (Adaptive Deadline + Windows RTWQ/MMCSS OS Bridge)**: Mode 2's EDF core combined with `base::sequence_manager::RtwqWinBridge` (dynamic `RTWorkQ.dll` + `Avrt.dll`, MMCSS `Games` default priority protection, hybrid P-core `CpuSet` pinning with distributed non-CPU0 ideal processor assignment, lock-free direct `WaitForMultipleObjects` wait on high-res waitable timers, and idle-only `RtwqSetDeadline2` hints).

---

## 1. Base Chromium Revision & Files Included

- **Base Tip-of-Tree Commit**: `e67f4ba268d8ab51eec526dd7e1a7b09a4ffd1b1` (`[Actor] Preserve active tab selection across background detachment`, Chromium `161.0.8196.0`)
- **Cumulative Scheduler Patch**: [`patches/unified_adbs_rtwq_scheduler.patch`](patches/unified_adbs_rtwq_scheduler.patch) (`39` files: `33` modified + `6` new; `3,151` insertions / `53` deletions)
- **Optional Local SDK Patch**: [`patches/win_sdk_26100_compat.patch`](patches/win_sdk_26100_compat.patch) (`4` files allowing builds with Windows SDK `10.0.26100.0` instead of `10.0.28000.0` under VS 2026)
- **Optional Phase 4 Performance & Architecture Patches**:
  - [`patches/optional_perf_tweaks.patch`](patches/optional_perf_tweaks.patch) (6 files: PartitionAlloc ring/quarantine, `kRecordLockAcquisitionTime` off, 64-spin `LockImpl`, V8 foreground worker policy, 16-token HTML parser yield throttling)
  - [`patches/optional_x86_64_v3_lnl.patch`](patches/optional_x86_64_v3_lnl.patch) (2 files: `use_intel_lnl_opt` adding `/arch:AVX2` + `/clang:-mtune=pantherlake`)
- **GN Build Configs**: [`configs/args.release_pgo.gn`](configs/args.release_pgo.gn) (Phase 3 official PGO), [`configs/args.release_pgo_gen.gn`](configs/args.release_pgo_gen.gn) (Phase 4 Step 1 PGI), [`configs/args.release_pgo_max.gn`](configs/args.release_pgo_max.gn) (Phase 4 Step 2 merged PGO + ThinLTO)
- **Local PGO Collector & Merger**: [`scripts/collect_local_pgo.py`](scripts/collect_local_pgo.py)
- **3-Way Benchmark Harness & Telemetry**: [`benchmarks/run_speedometer_abc.py`](benchmarks/run_speedometer_abc.py), [`benchmarks/win_telemetry.py`](benchmarks/win_telemetry.py), [`benchmarks/test_win_telemetry.py`](benchmarks/test_win_telemetry.py)

---

## 2. Applying the Cumulative Patch

Place [`configs/.gclient.example`](configs/.gclient.example) as `.gclient` in your Chromium workspace root (enables `"checkout_pgo_profiles": True`), then sync and apply:

```powershell
# 1. Fetch Chromium (set DEPOT_TOOLS_WIN_TOOLCHAIN=0 for local VS installation)
set DEPOT_TOOLS_WIN_TOOLCHAIN=0
set GYP_MSVS_VERSION=2026
set GYP_DEFINES="target_arch=x64"
gclient sync -D
```

Use the helper script from this repository:

```powershell
# Creates branch unified-adbs-rtwq at e67f4ba268... and applies the scheduler patch
.\scripts\apply_patches.ps1 -ChromiumSrc "C:\path\to\chromium\src"

# Add -ApplyWinSdk26100Compat if building on Windows SDK 10.0.26100.0 instead of 10.0.28000.0
# Add -SkipCheckout to apply via git apply --3way onto your current HEAD
```

Or apply manually inside `src`:

```powershell
cd src
git checkout -b unified-adbs-rtwq e67f4ba268d8ab51eec526dd7e1a7b09a4ffd1b1
git apply --3way ..\chromium-adbs-rtwq\patches\unified_adbs_rtwq_scheduler.patch

# Optional (Windows SDK 10.0.26100.0 only):
git apply ..\chromium-adbs-rtwq\patches\win_sdk_26100_compat.patch

# Optional (Phase 4: non-scheduler perf tweaks + Lunar Lake AVX2/pantherlake tuning):
git apply ..\chromium-adbs-rtwq\patches\optional_perf_tweaks.patch
git apply ..\chromium-adbs-rtwq\patches\optional_x86_64_v3_lnl.patch
```

---

## 3. Build Configuration (`configs/args.release_pgo.gn`)

Copy [`configs/args.release_pgo.gn`](configs/args.release_pgo.gn) to `src\out\Release_PGO\args.gn` (see [`configs/args.release_pgo.gn`](configs/args.release_pgo.gn) for the exact GN arguments):

```powershell
New-Item -ItemType Directory -Force src\out\Release_PGO | Out-Null
Copy-Item .\configs\args.release_pgo.gn src\out\Release_PGO\args.gn

$env:DEPOT_TOOLS_WIN_TOOLCHAIN = "0"
$env:GYP_MSVS_VERSION = "2026"
$env:GYP_DEFINES = "target_arch=x64"
cd src
gn gen out\Release_PGO
autoninja -C out\Release_PGO chrome
```

> **Optional benchmarking tip:** To prevent non-branded Chromium builds from automatically enabling unshipped experimental trials in `testing/variations/fieldtrial_testing_config.json` (e.g., `SkiaGraphiteWinIntel`, `V8Turbolev`, `ExtremeLightweightUAFDetector`), either add `disable_fieldtrial_testing_config = true` to `args.gn` before building, or pass `--disable-field-trial-config` at runtime.

### Phase 4 Max-Speed Build: Local 2-Phase PGO (`3:1` Merge) + `mini_installer`

Reproduces `out\Release_PGO_Max` (`chrome.exe` + `mini_installer.exe`) with local Speedometer `.profraw` data weighted `3:1` alongside Google's official Win64 `.profdata` (ensure `llvm-profdata.exe` is present in `third_party\llvm-build\Release+Asserts\bin\`):

```powershell
# 1. Build PGO-instrumented Chrome (`out\Release_PGO_Gen`)
New-Item -ItemType Directory -Force src\out\Release_PGO_Gen | Out-Null
Copy-Item .\configs\args.release_pgo_gen.gn src\out\Release_PGO_Gen\args.gn
cd src
gn gen out\Release_PGO_Gen
autoninja -C out\Release_PGO_Gen -j 4 chrome

# 2. Collect .profraw across rtwq/adaptive/legacy and merge 3:1 with official Win64 .profdata
.\third_party\cpython3\host\bin\python3.exe ..\chromium-adbs-rtwq\scripts\collect_local_pgo.py

# 3. Build ThinLTO + merged-PGO Chrome & Windows installer (`out\Release_PGO_Max`)
New-Item -ItemType Directory -Force out\Release_PGO_Max | Out-Null
Copy-Item ..\chromium-adbs-rtwq\configs\args.release_pgo_max.gn out\Release_PGO_Max\args.gn
gn gen out\Release_PGO_Max
autoninja -C out\Release_PGO_Max -j 4 chrome mini_installer
```

---

## 4. Command-Line Flags Reference

### Primary Mode Selector
- **Mode 1 — Baseline Blink** *(default)*:
  ```powershell
  .\src\out\Release_PGO\chrome.exe --blink-scheduler-mode=legacy
  ```
- **Mode 2 — Adaptive Deadline**:
  ```powershell
  .\src\out\Release_PGO\chrome.exe --blink-scheduler-mode=adaptive
  ```
- **Mode 3 — Adaptive Deadline + Windows RTWQ/MMCSS**:
  ```powershell
  .\src\out\Release_PGO\chrome.exe --blink-scheduler-mode=rtwq
  ```

### Optional Tuning & Ablation Flags (Propagated Browser -> Renderer)
- `--blink-adaptive-dynamic-budget` — Enables dynamic EWMA budget contraction & early-completion deferral.
- `--blink-adaptive-guard-ms=<int>` — Overrides `admission_guard_floor` in ms (default `17`; `0` = pure EDF).
- `--blink-adaptive-promo-ratio=<float>` — Overrides `approaching_threshold_ratio` in `[0.0, 1.0]` (default `0.25`).
- `--blink-adaptive-relax-above-nominal` — Allows budgets to relax above nominal up to `max_deadline`.
- `--blink-rtwq-mmcss-class=<string>` — MMCSS class (`Games` default, `Pro Audio`, `Audio`, or `none`).
- `--blink-rtwq-private-queue` — Uses private `RTWQ_STANDARD_WORKQUEUE` instead of shared MMCSS work queue.
- `--blink-rtwq-disable-pcore-pin` — Disables foreground P-core `SetThreadSelectedCpuSets` pinning.
- `--blink-rtwq-disable-deadline-hints` — Disables idle-only `RtwqSetDeadline2` hints.

---

## 5. Verified Unit Tests & Runtime Checks (`v2-rtwq-optimized`)

- **Unit Tests (`out\Release_Test`)**:
  - `.\out\Release_Test\base_unittests.exe --gtest_filter="*SequenceManager*:*TaskQueue*:*Deadline*:*Rtwq*:*MessagePumpDefault*"` -> **419 / 419 PASSED** (includes `DirectHighResWaitAndEarlySignal` and full process/timer coverage)
  - `.\out\Release_Test\blink_platform_unittests.exe --gtest_filter="*MainThreadScheduler*:*AdaptiveDeadline*"` -> **120 / 120 PASSED**.
- **Official PGO Binary Verification (`out\Release_PGO\chrome.exe`)**:
  - `legacy`: `MaxThreadPri=15` (`Modules=[]`)
  - `adaptive`: `MaxThreadPri=15` (`kRealtimeAudio`)
  - `rtwq`: `MaxThreadPri=17` (MMCSS `Games`), `RTWorkQ.dll` + `Avrt.dll` loaded cleanly inside the Windows renderer sandbox.

---

## 6. Running 3-Way A/B/C Benchmarks

> **Windows Downloads folder note:** Uninstalled binaries under `C:\Users\<user>\Downloads\...` lack Windows AppContainer/LPAC ACLs for the Network Service process, so [`benchmarks/run_speedometer_abc.py`](benchmarks/run_speedometer_abc.py) passes `--disable-features=NetworkServiceSandbox` by default (keeping the Blink renderer sandbox intact; pass `--keep-network-sandbox` to override or `--no-sandbox` to disable all sandboxing).

### Phase 2 Interleaved Benchmark & Efficiency Telemetry

`benchmarks/run_speedometer_abc.py` now defaults to `--disable-field-trial-config` (pass `--allow-field-trial-config` to opt back into Chromium's unshipped `fieldtrial_testing_config.json`), supports thermally-balanced multi-round execution (`--rounds`, `--schedule interleaved`, `--cooldown-sec`, `--warm-profile`), captures in-page `long-animation-frame` (LoAF) & `longtask` tail-latency metrics, and attaches `benchmarks/win_telemetry.py` (`NtQuerySystemInformation` process-tree cycles, context switches, max thread priority, working set, and best-effort PDH power) to print 3 summary tables:

1. **Throughput & Paired Statistics**: Mean, Warm Mean, Median, IQR, Paired Delta %, and pure-stdlib two-tailed paired t-test `p`-value.
2. **Tail Latency & Frame Pacing**: Suite `Async p95/p99` ms plus in-page `LoAF` count, `p95`, `Max`, and `Blocking` ms.
3. **Compute, Scheduling & Power Efficiency**: Billions of CPU cycles per iteration (`Cyc/Iter(B)`), cycles per Speedometer point (`Cyc/Pt(B)`), `CPU ms/it`, `Kern%`, context switches/iteration (`CtxSw/it`), `MaxPri`, `PeakWS`, and `Power` (when EMI/Power Meter PDH counters are accessible).

### Uncontended Speedometer 3.1 (Interleaved 4 Rounds × 5 Iterations + Warm Cache)
```powershell
python3.bat .\benchmarks\run_speedometer_abc.py --rounds 4 --iterations 5 --warm-profile --cooldown-sec 15 --modes legacy,adaptive,rtwq --output-json speedometer3_phase2_uncontended.json
```

### Contended Speedometer 3.1 (6 Background CPU-Burn Processes, PL1-Preheated Interleaved Rounds)
```powershell
python3.bat .\benchmarks\run_speedometer_abc.py --rounds 4 --iterations 5 --warm-profile --cooldown-sec 15 --bg-noise-threads 6 --noise-preheat-sec 25 --modes legacy,adaptive,rtwq --output-json speedometer3_phase3_contended.json
```

*(Optional: pass `--trace-dir .\traces` to capture Chrome startup Perfetto traces `<mode>_r<round>.json` across `toplevel,blink,scheduler,latencyInfo`, or run `python3.bat .\benchmarks\test_win_telemetry.py` to verify OS telemetry self-tests.)*

### Legacy Single-Round Repro (v1-baseline Reference)
For thermally balanced single-block validation matching `v1-baseline`, run forward ABC and reversed CBA with a cooldown between blocks:

```powershell
python3.bat .\benchmarks\run_speedometer_abc.py --iterations 10 --modes legacy,adaptive,rtwq --bg-noise-threads 6 --extra-flags "--disable-field-trial-config" --output-json speedometer3_abc_contended.json
Start-Sleep -Seconds 30
python3.bat .\benchmarks\run_speedometer_abc.py --iterations 10 --modes rtwq,adaptive,legacy --bg-noise-threads 6 --extra-flags "--disable-field-trial-config" --output-json speedometer3_abc_contended_reversed.json
```

**Observed `v1-baseline` Contended Balance Summary (6 CPU-burn processes):**
- [`benchmarks/results/speedometer3_abc_contended.json`](benchmarks/results/speedometer3_abc_contended.json) (`legacy -> adaptive -> rtwq`): `legacy=23.66`, `adaptive=20.22`, `rtwq=20.31`
- [`benchmarks/results/speedometer3_abc_contended_reversed.json`](benchmarks/results/speedometer3_abc_contended_reversed.json) (`rtwq -> adaptive -> legacy`): `rtwq=27.83`, `adaptive=19.82`, `legacy=18.54`
- **Order-balanced mean:** `legacy=21.10`, `adaptive=20.02` (`-5.12%`), **`rtwq=24.07` (`+14.08%` vs. `legacy`)**

### Manual Launch on Official `browserbench.org` (PowerShell)
```powershell
$chrome = ".\src\out\Release_PGO\chrome.exe"
$url    = "https://browserbench.org/Speedometer3.1/"

& $chrome --blink-scheduler-mode=legacy   --disable-field-trial-config --disable-features=NetworkServiceSandbox --user-data-dir="$env:TEMP\sp3_legacy"   --no-first-run --no-default-browser-check $url
& $chrome --blink-scheduler-mode=adaptive --disable-field-trial-config --disable-features=NetworkServiceSandbox --user-data-dir="$env:TEMP\sp3_adaptive" --no-first-run --no-default-browser-check $url
& $chrome --blink-scheduler-mode=rtwq     --disable-field-trial-config --disable-features=NetworkServiceSandbox --user-data-dir="$env:TEMP\sp3_rtwq"     --no-first-run --no-default-browser-check $url
```
