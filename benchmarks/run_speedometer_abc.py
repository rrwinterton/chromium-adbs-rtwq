#!/usr/bin/env python3
# Copyright 2026 The Chromium Authors
# Automated 3-Way A/B/C Speedometer 3.1 Benchmark Harness
# Compares: legacy (Baseline Blink), adaptive (ADBS), and rtwq (ADBS + Windows RTWQ/MMCSS)

import argparse
import functools
import http.server
import json
import multiprocessing
import shutil
import socketserver
import statistics
import subprocess
import tempfile
import threading
import time
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent


def _detect_chromium_src():
    for candidate in (
        REPO_DIR.parent / "src",
        REPO_DIR / "src",
        Path.cwd() / "src",
    ):
        if candidate.is_dir():
            return candidate
    return REPO_DIR.parent / "src"


CHROMIUM_SRC_DIR = _detect_chromium_src()
CHROME_EXE = CHROMIUM_SRC_DIR / "out" / "Release_PGO" / "chrome.exe"
SPEEDOMETER_DIR = CHROMIUM_SRC_DIR / "third_party" / "speedometer" / "v3.1"

MODE_PRESETS = {
    "legacy": ["--blink-scheduler-mode=legacy"],
    "adaptive": ["--blink-scheduler-mode=adaptive"],
    "adaptive_dynamic": [
        "--blink-scheduler-mode=adaptive",
        "--blink-adaptive-dynamic-budget",
    ],
    "rtwq": ["--blink-scheduler-mode=rtwq"],
    "rtwq_nosandbox": ["--blink-scheduler-mode=rtwq", "--no-sandbox"],
}

REPORTER_HOOK_JS = """
// Automated benchmark progress & completion reporter hook
(function() {
  if (globalThis.benchmarkClient) {
    const origHandleError = globalThis.benchmarkClient.handleError.bind(globalThis.benchmarkClient);
    globalThis.benchmarkClient.handleError = function(err) {
      window.__speedometerError = String(err && (err.stack || err.message || err));
      return origHandleError(err);
    };
  }
  const hookInterval = setInterval(() => {
    const client = globalThis.benchmarkClient;
    if (!client) return;
    if (client._isRunning) {
      fetch("/__progress__", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          finishedTests: client._finishedTestCount,
          stepCount: client.stepCount,
          completedIterations: client._measuredValuesList ? client._measuredValuesList.length : 0,
          latestScore: (client._measuredValuesList && client._measuredValuesList.length > 0)
            ? client._measuredValuesList[client._measuredValuesList.length - 1].score
            : null
        })
      }).catch(() => {});
    }
    if (client._hasResults && !window.__reportedSpeedometerResults) {
      window.__reportedSpeedometerResults = true;
      clearInterval(hookInterval);
      const perfMem = performance && performance.memory ? {
        usedJSHeapSize: performance.memory.usedJSHeapSize,
        totalJSHeapSize: performance.memory.totalJSHeapSize,
      } : null;
      fetch("/__results__", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          error: window.__speedometerError || null,
          measuredValuesList: client._measuredValuesList,
          metrics: client._metrics,
          perfMemory: perfMem
        })
      }).catch((err) => console.error("Failed to report results:", err));
    }
  }, 500);
})();
"""


def _cpu_noise_worker(stop_event):
    x = 1.0001
    while not stop_event.is_set():
        for _ in range(50000):
            x = (x * 1.000003 + 0.5) % 100000.0


class NoisePool:
    def __init__(self, num_threads):
        self.num_threads = max(0, int(num_threads))
        self.stop_event = None
        self.procs = []

    def __enter__(self):
        if self.num_threads > 0:
            self.stop_event = multiprocessing.Event()
            for _ in range(self.num_threads):
                p = multiprocessing.Process(
                    target=_cpu_noise_worker, args=(self.stop_event,), daemon=True
                )
                p.start()
                self.procs.append(p)
            print(f"    [Noise] Started {self.num_threads} background CPU-burn processes.")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.stop_event is not None:
            self.stop_event.set()
        for p in self.procs:
            p.join(timeout=2)
            if p.is_alive():
                p.terminate()
        self.procs.clear()


class SpeedometerHTTPHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".mjs": "text/javascript; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".wasm": "application/wasm",
    }

    def __init__(self, *args, directory=None, state=None, **kwargs):
        self.state = state
        super().__init__(*args, directory=directory, **kwargs)

    def log_message(self, format, *args):
        if len(args) >= 2 and str(args[1]) not in ("200", "304"):
            print(f"    [HTTP] {format % args}", flush=True)

    def do_GET(self):
        self.state["connected_event"].set()
        clean_path = self.path.split("?", 1)[0].split("#", 1)[0]
        if clean_path == "/resources/main.mjs":
            print("    [Server] Chrome requested /resources/main.mjs (benchmark initializing...)", flush=True)
            file_path = Path(self.directory) / "resources" / "main.mjs"
            content = file_path.read_text(encoding="utf-8") + "\n" + REPORTER_HOOK_JS
            encoded = content.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(encoded)
            return
        return super().do_GET()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {}

        if self.path == "/__progress__":
            it = payload.get("completedIterations", 0)
            score = payload.get("latestScore")
            if it > self.state["last_logged_iteration"]:
                self.state["last_logged_iteration"] = it
                print(
                    f"    [Progress] Completed iteration {it}: score = {score:.2f}"
                    if score is not None
                    else f"    [Progress] Completed iteration {it}",
                    flush=True,
                )
        elif self.path == "/__results__":
            if payload.get("error"):
                print(f"    [Error] Benchmark reported error: {payload['error']}", flush=True)
            self.state["results"] = payload
            self.state["done_event"].set()

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def run_single_benchmark(label, extra_flags, iterations, chrome_exe, speedometer_dir, timeout_sec=600, headless=False):
    state = {
        "results": None,
        "connected_event": threading.Event(),
        "done_event": threading.Event(),
        "last_logged_iteration": 0,
    }
    handler = functools.partial(
        SpeedometerHTTPHandler, directory=str(speedometer_dir), state=state
    )
    server = ThreadedHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    profile_dir = tempfile.mkdtemp(prefix=f"chrome_sp3_{label}_")
    url = f"http://127.0.0.1:{port}/index.html?startAutomatically&iterationCount={iterations}"

    cmd = [
        str(chrome_exe),
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--disable-extensions",
        "--disable-popup-blocking",
        "--enable-precise-memory-info",
        "--window-size=1280,900",
    ]
    if headless:
        cmd.append("--headless=new")
    cmd.extend(extra_flags)
    cmd.append(url)

    print(f"\n>>> Starting [{label}] ({iterations} iterations) on port {port}...")
    print(f"    Flags: {' '.join(extra_flags)}")
    start_wall = time.perf_counter()
    stderr_path = Path(profile_dir) / "chrome_stderr.log"
    stderr_file = stderr_path.open("w+", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=stderr_file
    )

    def _read_stderr_tail():
        try:
            stderr_file.flush()
            text = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
            lines = text.splitlines()[-15:]
            return "\n".join(lines)
        except Exception:
            return ""

    try:
        if not state["connected_event"].wait(timeout=15):
            tail = _read_stderr_tail()
            raise RuntimeError(
                f"Chrome did not connect to local Speedometer server within 15s "
                f"(proc poll={proc.poll()})\n--- chrome stderr ---\n{tail}"
            )
        finished = state["done_event"].wait(timeout=timeout_sec)
        elapsed_wall = time.perf_counter() - start_wall
        if not finished or not state["results"]:
            tail = _read_stderr_tail()
            raise RuntimeError(
                f"Benchmark [{label}] timed out or did not return results after "
                f"{elapsed_wall:.1f}s (proc poll={proc.poll()})\n--- chrome stderr ---\n{tail}"
            )
        return state["results"], elapsed_wall
    finally:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass
        try:
            stderr_file.close()
        except Exception:
            pass
        server.shutdown()
        server.server_close()
        time.sleep(0.5)
        shutil.rmtree(profile_dir, ignore_errors=True)


def summarize_results(results, wall_sec):
    measured = results.get("measuredValuesList", [])
    scores = [m["score"] for m in measured if "score" in m]
    warm_scores = scores[1:] if len(scores) > 1 else scores
    geomeans = [m["geomean"] for m in measured if "geomean" in m]
    metrics = results.get("metrics", {})
    suite_means = {}
    suite_sync_ms = {}
    suite_async_ms = {}
    total_sync_ms = 0.0
    total_async_ms = 0.0
    for k, v in metrics.items():
        if not isinstance(v, dict):
            continue
        if not v.get("parent") and v.get("children"):
            suite_means[k] = v.get("mean")
        elif k.endswith("/Sync") and v.get("mean") is not None:
            total_sync_ms += v["mean"]
            suite_sync_ms[k] = v["mean"]
        elif k.endswith("/Async") and v.get("mean") is not None:
            total_async_ms += v["mean"]
            suite_async_ms[k] = v["mean"]
    return {
        "wall_sec": wall_sec,
        "scores": scores,
        "mean_score": statistics.mean(scores) if scores else 0.0,
        "warm_mean_score": statistics.mean(warm_scores) if warm_scores else 0.0,
        "warm_stdev_score": statistics.stdev(warm_scores) if len(warm_scores) > 1 else 0.0,
        "stdev_score": statistics.stdev(scores) if len(scores) > 1 else 0.0,
        "median_score": statistics.median(scores) if scores else 0.0,
        "max_score": max(scores) if scores else 0.0,
        "mean_geomean_ms": statistics.mean(geomeans) if geomeans else 0.0,
        "total_sync_ms": total_sync_ms,
        "total_async_ms": total_async_ms,
        "suite_means_ms": suite_means,
        "suite_sync_ms": suite_sync_ms,
        "suite_async_ms": suite_async_ms,
        "perf_memory": results.get("perfMemory"),
    }


def main():
    parser = argparse.ArgumentParser(
        description="3-Way Speedometer 3.1 A/B/C Runner (legacy vs adaptive vs rtwq)"
    )
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument(
        "--modes",
        type=str,
        default="legacy,adaptive,rtwq",
        help=f"Comma-separated list of modes from: {', '.join(MODE_PRESETS.keys())}",
    )
    parser.add_argument("--bg-noise-threads", type=int, default=0,
                        help="Background CPU-burn processes to simulate contention.")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--no-sandbox", action="store_true",
                        help="Pass --no-sandbox to all modes.")
    parser.add_argument("--keep-network-sandbox", action="store_true",
                        help="Keep Windows NetworkServiceSandbox enabled (may crash if binary lacks LPAC ACLs).")
    parser.add_argument("--extra-flags", type=str, default="",
                        help="Extra space-separated Chrome flags applied to all modes.")
    parser.add_argument("--chrome-exe", type=str, default=str(CHROME_EXE))
    parser.add_argument("--speedometer-dir", type=str, default=str(SPEEDOMETER_DIR))
    parser.add_argument("--output-json", type=str, default="speedometer3_abc_results.json")
    args = parser.parse_args()

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    for m in modes:
        if m not in MODE_PRESETS:
            raise ValueError(f"Unknown mode '{m}'. Valid modes: {list(MODE_PRESETS.keys())}")

    chrome_exe = Path(args.chrome_exe)
    speedometer_dir = Path(args.speedometer_dir)
    if not chrome_exe.exists():
        raise FileNotFoundError(f"Chrome binary not found: {chrome_exe}")
    if not speedometer_dir.exists():
        raise FileNotFoundError(f"Speedometer 3.1 dir not found: {speedometer_dir}")

    common_flags = []
    if args.no_sandbox:
        common_flags.append("--no-sandbox")
    elif not args.keep_network_sandbox:
        # Builds under C:\Users\<user>\Downloads lack LPAC ACLs for the Windows
        # Network Service AppContainer, while keeping the renderer sandbox on.
        common_flags.append("--disable-features=NetworkServiceSandbox")
    if args.extra_flags.strip():
        common_flags.extend(args.extra_flags.strip().split())

    summaries = {}
    with NoisePool(args.bg_noise_threads):
        for idx, mode in enumerate(modes):
            if idx > 0:
                time.sleep(5.0)
            flags = common_flags + MODE_PRESETS[mode]
            raw, wall = run_single_benchmark(
                mode,
                flags,
                args.iterations,
                chrome_exe,
                speedometer_dir,
                headless=args.headless,
            )
            summary = summarize_results(raw, wall)
            summaries[mode] = summary
            print(
                f"<<< [{mode}] Mean: {summary['mean_score']:.2f} ± {summary['stdev_score']:.2f} "
                f"(Warm: {summary['warm_mean_score']:.2f}, Median: {summary['median_score']:.2f}, "
                f"Max: {summary['max_score']:.2f}, Sync: {summary['total_sync_ms']:.2f} ms, "
                f"Async: {summary['total_async_ms']:.2f} ms)"
            )

    baseline_key = "legacy" if "legacy" in summaries else modes[0]
    base_mean = summaries[baseline_key]["mean_score"]

    print("\n================================================================================")
    print(f"SPEEDOMETER 3.1 A/B/C SUMMARY (iters={args.iterations}, bg_noise={args.bg_noise_threads})")
    print("================================================================================")
    print(f"| {'Mode':<18} | {'Mean':>7} | {'Warm':>7} | {'Median':>7} | {'Sync ms':>8} | {'Async ms':>8} | {'Delta':>8} |")
    print(f"| {'-'*18} | {'-'*7} | {'-'*7} | {'-'*7} | {'-'*8} | {'-'*8} | {'-'*8} |")
    for mode in modes:
        s = summaries[mode]
        delta = ((s["mean_score"] - base_mean) / base_mean * 100.0) if base_mean > 0 else 0.0
        delta_str = "baseline" if mode == baseline_key else f"{delta:+.2f}%"
        print(
            f"| {mode:<18} | {s['mean_score']:7.2f} | {s['warm_mean_score']:7.2f} | "
            f"{s['median_score']:7.2f} | {s['total_sync_ms']:8.2f} | {s['total_async_ms']:8.2f} | {delta_str:>8} |"
        )
    print("================================================================================")

    out_data = {
        "iterations": args.iterations,
        "bg_noise_threads": args.bg_noise_threads,
        "headless": args.headless,
        "no_sandbox": args.no_sandbox,
        "modes": modes,
        "results": summaries,
    }
    out_path = Path(args.output_json)
    if not out_path.is_absolute():
        out_path = Path.cwd() / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out_data, indent=2), encoding="utf-8")
    print(f"Saved detailed JSON results to {out_path}")


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
