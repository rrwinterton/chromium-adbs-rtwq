#!/usr/bin/env python3
# Copyright 2026 The Chromium Authors
# Local Phase 1 PGO profile collector for Chromium ADBS+RTWQ on Speedometer 3.1.
# Runs Speedometer 3.1 across rtwq, adaptive, and legacy modes under
# LLVM_PROFILE_FILE, gracefully shuts Chrome down so atexit flushes every
# .profraw, merges them into local_only.profdata, and combines 3:1 with
# Google's official Win64 PGO profile.

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
BENCHMARKS_DIR = REPO_DIR / "benchmarks"
if str(BENCHMARKS_DIR) not in sys.path:
    sys.path.insert(0, str(BENCHMARKS_DIR))

from run_speedometer_abc import CHROMIUM_SRC_DIR, SPEEDOMETER_DIR, ThreadedHTTPServer  # noqa: E402
import win_telemetry  # noqa: E402


def _parse_plan(plan_str):
    plan = []
    for item in plan_str.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" not in item:
            raise ValueError(f"Invalid plan item '{item}', expected mode:iterations")
        mode, iters_str = item.split(":", 1)
        mode = mode.strip()
        iters = int(iters_str.strip())
        if mode not in ("legacy", "adaptive", "rtwq") or iters < 1:
            raise ValueError(f"Invalid plan entry '{item}'")
        plan.append((mode, iters))
    if not plan:
        raise ValueError("Empty --plan")
    return plan


def _default_official_profdata(src_dir):
    txt = src_dir / "chrome" / "build" / "win64.pgo.txt"
    if not txt.is_file():
        raise FileNotFoundError(f"Official win64.pgo.txt not found: {txt}")
    filename = txt.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    profdata = src_dir / "chrome" / "build" / "pgo_profiles" / filename
    if not profdata.is_file():
        raise FileNotFoundError(
            f"Official Win64 PGO profile not found: {profdata}. "
            "Ensure checkout_pgo_profiles is enabled in .gclient and gclient runhooks ran."
        )
    return profdata


def _graceful_shutdown_chrome(proc, user_data_dir, timeout_sec=30.0):
    """Send WM_CLOSE (taskkill /PID without /F or /T) and wait for clean flush."""
    time.sleep(1.0)  # Let page settle before closing window

    pids = win_telemetry.find_pids_by_cmdline(user_data_dir)
    if proc.poll() is None and proc.pid not in pids:
        pids.append(proc.pid)

    browser_pids = []
    for pid in pids:
        cmd = win_telemetry.get_process_cmdline(pid)
        if not cmd or "--type=" not in cmd.lower():
            browser_pids.append(pid)
    if not browser_pids:
        browser_pids = list(pids)

    if browser_pids:
        print(f"    [PGO] Sending graceful WM_CLOSE to browser PID(s): {browser_pids}", flush=True)
        for pid in browser_pids:
            subprocess.run(
                ["taskkill", "/PID", str(int(pid))],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        remaining = win_telemetry.find_pids_by_cmdline(user_data_dir)
        if not remaining and proc.poll() is not None:
            print("    [PGO] Chrome exited cleanly; profile buffers flushed.", flush=True)
            return
        time.sleep(0.5)

    remaining = win_telemetry.find_pids_by_cmdline(user_data_dir)
    if proc.poll() is None and proc.pid not in remaining:
        remaining.append(proc.pid)
    if remaining:
        print(
            f"    [Warning] Chrome PID(s) {remaining} still alive after {timeout_sec:.0f}s; forcing cleanup.",
            flush=True,
        )
        for pid in remaining:
            win_telemetry.terminate_pid_tree(pid)


def _profraw_stats(profraw_dir):
    files = sorted(p for p in profraw_dir.glob("*.profraw") if p.is_file() and p.stat().st_size > 0)
    total_bytes = sum(p.stat().st_size for p in files)
    return files, total_bytes


def _run_mode_collection(server, chrome_exe, profraw_dir, mode, iterations):
    user_data_dir = tempfile.mkdtemp(prefix=f"chrome_pgo_{mode}_")
    state = {
        "results": None,
        "connected_event": threading.Event(),
        "done_event": threading.Event(),
        "last_logged_iteration": 0,
    }
    server.active_state = state
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/index.html?startAutomatically&iterationCount={iterations}"

    env = os.environ.copy()
    env["LLVM_PROFILE_FILE"] = str(profraw_dir / f"pgo-{mode}-%p-%m.profraw")

    cmd = [
        str(chrome_exe),
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-default-apps",
        "--disable-sync",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-features=Translate,OptimizationHints,MediaRouter",
        "--metrics-recording-only",
        "--mute-audio",
        "--window-size=1280,900",
        "--no-sandbox",
        "--disable-field-trial-config",
        f"--blink-scheduler-mode={mode}",
        url,
    ]

    print(f"\n>>> [PGO Collect] Mode={mode}, Iterations={iterations}, Port={port}", flush=True)
    stderr_path = Path(user_data_dir) / "chrome_stderr.log"
    stderr_file = stderr_path.open("w+", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=stderr_file, env=env)

    try:
        if not state["connected_event"].wait(timeout=30):
            stderr_file.flush()
            tail = "\n".join(stderr_path.read_text(encoding="utf-8", errors="replace").splitlines()[-20:])
            raise RuntimeError(
                f"Chrome ({mode}) did not connect to Speedometer server within 30s "
                f"(poll={proc.poll()})\n--- chrome stderr ---\n{tail}"
            )
        if not state["done_event"].wait(timeout=360) or not state["results"]:
            stderr_file.flush()
            tail = "\n".join(stderr_path.read_text(encoding="utf-8", errors="replace").splitlines()[-20:])
            raise RuntimeError(
                f"Chrome ({mode}) did not finish Speedometer 3.1 within 360s "
                f"(poll={proc.poll()})\n--- chrome stderr ---\n{tail}"
            )
        err = state["results"].get("error")
        if err:
            raise RuntimeError(f"Speedometer error in {mode}: {err}")
        measured = state["results"].get("measuredValuesList", [])
        scores = [float(m["score"]) for m in measured if "score" in m]
        mean_score = sum(scores) / len(scores) if scores else 0.0
        print(f"    [PGO] {mode} completed {len(scores)} iters (Mean instrumented score={mean_score:.2f})", flush=True)
    finally:
        _graceful_shutdown_chrome(proc, user_data_dir, timeout_sec=30.0)
        server.active_state = None
        try:
            stderr_file.close()
        except Exception:
            pass
        time.sleep(0.5)
        shutil.rmtree(user_data_dir, ignore_errors=True)

    files, total_bytes = _profraw_stats(profraw_dir)
    print(
        f"    [PGO] Total non-empty .profraw files so far: {len(files)} "
        f"({total_bytes / (1024 * 1024):.1f} MB)",
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser(
        description="Collect local PGO .profraw profiles across scheduler modes and merge 3:1 with official Win64 .profdata"
    )
    parser.add_argument(
        "--chrome-exe",
        type=str,
        default=str(CHROMIUM_SRC_DIR / "out" / "Release_PGO_Gen" / "chrome.exe"),
    )
    parser.add_argument(
        "--profraw-dir",
        type=str,
        default=str(CHROMIUM_SRC_DIR / "out" / "Release_PGO_Gen" / "profraw"),
    )
    parser.add_argument(
        "--output-merged",
        type=str,
        default=str(CHROMIUM_SRC_DIR / "out" / "Release_PGO_Gen" / "merged_rtwq_win64.profdata"),
    )
    parser.add_argument(
        "--llvm-profdata",
        type=str,
        default=str(CHROMIUM_SRC_DIR / "third_party" / "llvm-build" / "Release+Asserts" / "bin" / "llvm-profdata.exe"),
    )
    parser.add_argument(
        "--official-profdata",
        type=str,
        default="",
        help="Optional explicit path to official Win64 .profdata (defaults to chrome/build/win64.pgo.txt).",
    )
    parser.add_argument("--local-weight", type=int, default=3)
    parser.add_argument("--official-weight", type=int, default=1)
    parser.add_argument("--plan", type=str, default="rtwq:3,adaptive:2,legacy:2")
    args = parser.parse_args()

    chrome_exe = Path(args.chrome_exe).resolve()
    profraw_dir = Path(args.profraw_dir).resolve()
    output_merged = Path(args.output_merged).resolve()
    llvm_profdata = Path(args.llvm_profdata).resolve()
    official_profdata = (
        Path(args.official_profdata).resolve()
        if args.official_profdata.strip()
        else _default_official_profdata(CHROMIUM_SRC_DIR)
    )
    plan = _parse_plan(args.plan)

    if not chrome_exe.is_file():
        raise FileNotFoundError(f"Instrumented Chrome not found: {chrome_exe}")
    if not llvm_profdata.is_file():
        raise FileNotFoundError(f"llvm-profdata.exe not found: {llvm_profdata}")
    if not SPEEDOMETER_DIR.is_dir():
        raise FileNotFoundError(f"Speedometer 3.1 dir not found: {SPEEDOMETER_DIR}")

    if profraw_dir.exists():
        shutil.rmtree(profraw_dir)
    profraw_dir.mkdir(parents=True, exist_ok=True)
    output_merged.parent.mkdir(parents=True, exist_ok=True)

    server = ThreadedHTTPServer(("127.0.0.1", 0), SPEEDOMETER_DIR)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        for mode, iters in plan:
            _run_mode_collection(server, chrome_exe, profraw_dir, mode, iters)
    finally:
        server.shutdown()
        server.server_close()

    profraw_files, total_bytes = _profraw_stats(profraw_dir)
    total_mb = total_bytes / (1024 * 1024)
    if len(profraw_files) < 3 or total_mb < 10.0:
        raise RuntimeError(
            f"Insufficient PGO raw profile data collected: {len(profraw_files)} non-empty files, "
            f"{total_mb:.2f} MB (expected >= 3 files and >= 10 MB)."
        )

    local_only = output_merged.parent / "local_only.profdata"
    input_list_file = output_merged.parent / "profraw_inputs.txt"
    input_list_file.write_text("\n".join(str(p) for p in profraw_files) + "\n", encoding="utf-8")

    print(f"\n>>> [PGO Merge 1/2] Merging {len(profraw_files)} .profraw files -> {local_only}...", flush=True)
    res1 = subprocess.run(
        [
            str(llvm_profdata),
            "merge",
            "--failure-mode=warn",
            f"--output={local_only}",
            f"--input-files={input_list_file}",
        ],
        check=False,
    )
    if res1.returncode != 0 or not local_only.is_file() or local_only.stat().st_size == 0:
        raise RuntimeError(f"llvm-profdata local merge failed with exit code {res1.returncode}")

    print(
        f"\n>>> [PGO Merge 2/2] Merging {args.local_weight}x local + {args.official_weight}x official -> {output_merged}...",
        flush=True,
    )
    res2 = subprocess.run(
        [
            str(llvm_profdata),
            "merge",
            f"--output={output_merged}",
            f"--weighted-input={args.local_weight},{local_only}",
            f"--weighted-input={args.official_weight},{official_profdata}",
        ],
        check=False,
    )
    if res2.returncode != 0 or not output_merged.is_file() or output_merged.stat().st_size == 0:
        raise RuntimeError(f"llvm-profdata weighted merge failed with exit code {res2.returncode}")

    print("\n=== Local PGO Collection & Merge Summary ===")
    print(f"  Raw .profraw count : {len(profraw_files)} ({total_mb:.2f} MB)")
    print(f"  local_only.profdata: {local_only.stat().st_size / (1024 * 1024):.2f} MB ({local_only})")
    print(f"  Official Win64     : {official_profdata.stat().st_size / (1024 * 1024):.2f} MB ({official_profdata.name})")
    print(f"  Merged output      : {output_merged.stat().st_size / (1024 * 1024):.2f} MB ({output_merged})")


if __name__ == "__main__":
    main()
