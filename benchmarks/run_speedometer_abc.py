#!/usr/bin/env python3
# Copyright 2026 The Chromium Authors
# Automated Thermally-Balanced 3-Way Speedometer 3.1 A/B/C Benchmark Harness
# Compares: legacy (Baseline Blink), adaptive (ADBS), and rtwq (ADBS + Windows RTWQ/MMCSS)
# Collects: throughput, paired statistics, Async/Sync & LoAF tail latency,
#           and Windows OS process-tree CPU cycles, context switches, priorities, and power.

import argparse
import functools
import http.server
import json
import math
import multiprocessing
import shutil
import socketserver
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

try:
    import win_telemetry
except ImportError:
    win_telemetry = None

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
    "rtwq_games": ["--blink-scheduler-mode=rtwq", "--blink-rtwq-mmcss-class=Games"],
    "rtwq_nommcss": ["--blink-scheduler-mode=rtwq", "--blink-rtwq-mmcss-class=none"],
    "rtwq_nohints": ["--blink-scheduler-mode=rtwq", "--blink-rtwq-disable-deadline-hints"],
    "rtwq_nopin": ["--blink-scheduler-mode=rtwq", "--blink-rtwq-disable-pcore-pin"],
    "rtwq_nosandbox": ["--blink-scheduler-mode=rtwq", "--no-sandbox"],
}

REPORTER_HOOK_JS = """
// Automated benchmark progress, LoAF/LongTask tail-latency, and completion reporter hook
(function() {
  window.__loafEntries = [];
  window.__longTaskEntries = [];
  window.__benchStarted = false;
  try {
    if (typeof PerformanceObserver !== "undefined") {
      const supported = PerformanceObserver.supportedEntryTypes || [];
      if (supported.includes("long-animation-frame")) {
        new PerformanceObserver((list) => {
          if (!window.__benchStarted) return;
          for (const entry of list.getEntries()) {
            window.__loafEntries.push({
              duration: Number(entry.duration || 0),
              blockingDuration: Number(entry.blockingDuration || 0),
            });
          }
        }).observe({ type: "long-animation-frame", buffered: false });
      }
      if (supported.includes("longtask")) {
        new PerformanceObserver((list) => {
          if (!window.__benchStarted) return;
          for (const entry of list.getEntries()) {
            window.__longTaskEntries.push({
              duration: Number(entry.duration || 0),
            });
          }
        }).observe({ type: "longtask", buffered: false });
      }
    }
  } catch (e) {}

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
      if (!window.__benchStarted) {
        window.__benchStarted = true;
      }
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
          perfMemory: perfMem,
          loafEntries: window.__loafEntries,
          longTaskEntries: window.__longTaskEntries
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


_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".wasm": "application/wasm",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".map": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


class SpeedometerHTTPHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        if len(args) >= 2 and str(args[1]) not in ("200", "304", "404"):
            print(f"    [HTTP] {format % args}", flush=True)

    def _safe_write(self, data):
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
            pass

    def _send_bytes(self, status, content_type, body, cache_control=None, send_body=True):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if cache_control:
                self.send_header("Cache-Control", cache_control)
            self.send_header("Connection", "close")
            self.end_headers()
            if send_body and body:
                self._safe_write(body)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
            pass

    def _serve_static(self, send_body=True):
        state = getattr(self.server, "active_state", None)
        if state is not None:
            state["connected_event"].set()

        clean_path = urllib.parse.unquote(self.path.split("?", 1)[0].split("#", 1)[0])
        if clean_path == "/resources/main.mjs":
            print("    [Server] Chrome requested /resources/main.mjs (benchmark initializing...)", flush=True)
            entry = self.server.get_cached_main_mjs(REPORTER_HOOK_JS)
            if entry is None:
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", send_body=send_body)
                return
            mime, body = entry
            self._send_bytes(
                200,
                mime,
                body,
                cache_control="no-store",
                send_body=send_body,
            )
            return

        entry = self.server.get_cached_file(clean_path)
        if entry is None:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", send_body=send_body)
            return
        mime, body = entry
        self._send_bytes(200, mime, body, send_body=send_body)

    def do_GET(self):
        self._serve_static(send_body=True)

    def do_HEAD(self):
        self._serve_static(send_body=False)

    def do_POST(self):
        state = getattr(self.server, "active_state", None)
        length = int(self.headers.get("Content-Length", "0"))
        try:
            raw = self.rfile.read(length) if length > 0 else b"{}"
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {}

        if state is not None:
            if self.path == "/__progress__":
                it = payload.get("completedIterations", 0)
                score = payload.get("latestScore")
                if it > state["last_logged_iteration"]:
                    state["last_logged_iteration"] = it
                    print(
                        f"    [Progress] Completed iteration {it}: score = {score:.2f}"
                        if score is not None
                        else f"    [Progress] Completed iteration {it}",
                        flush=True,
                    )
            elif self.path == "/__results__":
                if payload.get("error"):
                    print(f"    [Error] Benchmark reported error: {payload['error']}", flush=True)
                state["results"] = payload
                state["done_event"].set()

        self._send_bytes(200, "application/json", b'{"ok":true}')


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    request_queue_size = 256
    allow_reuse_address = True

    def __init__(self, server_address, speedometer_dir, active_state=None):
        self.speedometer_dir = Path(speedometer_dir).resolve()
        self.active_state = active_state
        self.file_cache = {}
        self.cache_lock = threading.Lock()
        super().__init__(server_address, SpeedometerHTTPHandler)

    def _resolve_target(self, url_path):
        rel = url_path.lstrip("/")
        if not rel:
            rel = "index.html"
        target = (self.speedometer_dir / rel).resolve()
        try:
            target.relative_to(self.speedometer_dir)
        except ValueError:
            return None
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            return None
        return target

    def get_cached_file(self, url_path):
        target = self._resolve_target(url_path)
        if target is None:
            return None
        key = str(target)
        with self.cache_lock:
            cached = self.file_cache.get(key)
        if cached is not None:
            return cached
        data = target.read_bytes()
        mime = _MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
        entry = (mime, data)
        with self.cache_lock:
            self.file_cache[key] = entry
        return entry

    def get_cached_main_mjs(self, hook_js):
        key = "__hooked_main_mjs__"
        with self.cache_lock:
            cached = self.file_cache.get(key)
        if cached is not None:
            return cached
        target = (self.speedometer_dir / "resources" / "main.mjs").resolve()
        if not target.is_file():
            return None
        content = target.read_text(encoding="utf-8") + "\n" + hook_js
        entry = ("text/javascript; charset=utf-8", content.encode("utf-8"))
        with self.cache_lock:
            self.file_cache[key] = entry
        return entry


def percentile(values, pct):
    """Linearly interpolated percentile (0..100) for a sequence of floats."""
    if not values:
        return 0.0
    s = sorted(float(v) for v in values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return s[int(k)]
    return s[f] * (c - k) + s[c] * (k - f)


def compute_iqr(values):
    if not values:
        return 0.0
    return percentile(values, 75.0) - percentile(values, 25.0)


def _betacf(a, b, x):
    """Continued fraction evaluation for incomplete beta function."""
    max_iter = 200
    eps = 3.0e-12
    fpmin = 1.0e-30
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def betainc(a, b, x):
    """Regularized incomplete beta I_x(a, b) using pure stdlib math."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def paired_t_test(xs, ys):
    """Two-tailed paired t-test comparing xs vs ys in pure stdlib."""
    pairs = [(float(x), float(y)) for x, y in zip(xs, ys)]
    n = len(pairs)
    if n < 2:
        return None
    diffs = [x - y for x, y in pairs]
    mean_diff = statistics.mean(diffs)
    sd_diff = statistics.stdev(diffs)
    df = n - 1
    if sd_diff == 0.0:
        if mean_diff == 0.0:
            return {"n": n, "df": df, "t_stat": 0.0, "p_value": 1.0, "mean_diff": 0.0}
        t_val = math.copysign(float("inf"), mean_diff)
        return {"n": n, "df": df, "t_stat": t_val, "p_value": 0.0, "mean_diff": mean_diff}
    se = sd_diff / math.sqrt(n)
    t_stat = mean_diff / se
    x = df / (df + t_stat * t_stat)
    p_value = max(0.0, min(1.0, betainc(df / 2.0, 0.5, x)))
    return {
        "n": n,
        "df": df,
        "t_stat": t_stat,
        "p_value": p_value,
        "mean_diff": mean_diff,
    }


def _summarize_latency_entries(entries, include_blocking=False):
    durations = [float(e.get("duration", 0.0)) for e in entries if e.get("duration") is not None]
    out = {
        "count": len(durations),
        "total_ms": sum(durations),
        "p50_ms": percentile(durations, 50.0),
        "p95_ms": percentile(durations, 95.0),
        "p99_ms": percentile(durations, 99.0),
        "max_ms": max(durations) if durations else 0.0,
    }
    if include_blocking:
        blocking = [
            float(e.get("blockingDuration", 0.0))
            for e in entries
            if e.get("blockingDuration") is not None
        ]
        out["total_blocking_ms"] = sum(blocking)
        out["p95_blocking_ms"] = percentile(blocking, 95.0)
        out["max_blocking_ms"] = max(blocking) if blocking else 0.0
    return out


def run_single_benchmark(
    label,
    extra_flags,
    iterations,
    chrome_exe,
    speedometer_dir,
    timeout_sec=600,
    headless=False,
    profile_dir=None,
    collect_telemetry=True,
    trace_file=None,
    server=None,
):
    state = {
        "results": None,
        "connected_event": threading.Event(),
        "done_event": threading.Event(),
        "last_logged_iteration": 0,
    }
    own_server = server is None
    if own_server:
        server = ThreadedHTTPServer(("127.0.0.1", 0), speedometer_dir, active_state=state)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
    else:
        server.active_state = state
    port = server.server_address[1]

    own_profile = profile_dir is None
    active_profile_dir = (
        tempfile.mkdtemp(prefix=f"chrome_sp3_{label}_") if own_profile else str(profile_dir)
    )
    url = f"http://127.0.0.1:{port}/index.html?startAutomatically&iterationCount={iterations}"

    cmd = [
        str(chrome_exe),
        f"--user-data-dir={active_profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--disable-extensions",
        "--disable-popup-blocking",
        "--enable-precise-memory-info",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--window-size=1280,900",
    ]
    if headless:
        cmd.append("--headless=new")
    if trace_file is not None:
        trace_path = Path(trace_file)
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        cmd.extend(
            [
                "--trace-startup=toplevel,blink,scheduler,latencyInfo",
                f"--trace-startup-file={trace_path}",
            ]
        )
    cmd.extend(extra_flags)
    cmd.append(url)

    print(f"\n>>> Starting [{label}] ({iterations} iterations) on port {port}...")
    print(f"    Flags: {' '.join(extra_flags)}")
    start_wall = time.perf_counter()
    stderr_path = Path(active_profile_dir) / "chrome_stderr.log"
    stderr_file = stderr_path.open("w+", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=stderr_file)

    proc_mon = None
    power_mon = None
    if collect_telemetry and win_telemetry is not None and sys.platform == "win32":
        proc_mon = win_telemetry.ProcessTreeMonitor(
            proc.pid,
            sample_interval_sec=0.25,
            cmdline_match=active_profile_dir,
        )
        power_mon = win_telemetry.SystemPowerMonitor(sample_interval_sec=0.5)
        proc_mon.start()
        power_mon.start()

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
        if proc_mon is not None:
            proc_mon.stop()
        if power_mon is not None:
            power_mon.stop()
        telemetry_data = None
        if proc_mon is not None or power_mon is not None:
            telemetry_data = {
                "process_tree": proc_mon.summary() if proc_mon else None,
                "power": power_mon.summary() if power_mon else None,
            }
        return state["results"], elapsed_wall, telemetry_data
    finally:
        if proc_mon is not None:
            try:
                proc_mon.stop()
            except Exception:
                pass
        if power_mon is not None:
            try:
                power_mon.stop()
            except Exception:
                pass
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass
        if win_telemetry is not None and sys.platform == "win32":
            remaining_pids = []
            if proc_mon is not None:
                remaining_pids.extend(proc_mon.adopted_pids())
            for found_pid in win_telemetry.find_pids_by_cmdline(active_profile_dir):
                if found_pid not in remaining_pids:
                    remaining_pids.append(found_pid)
            for pid in remaining_pids:
                win_telemetry.terminate_pid_tree(pid)
        try:
            stderr_file.close()
        except Exception:
            pass
        if own_server:
            server.shutdown()
            server.server_close()
        else:
            server.active_state = None
        time.sleep(0.5)
        if own_profile:
            shutil.rmtree(active_profile_dir, ignore_errors=True)


def summarize_results(results, wall_sec, telemetry=None):
    measured = results.get("measuredValuesList", [])
    scores = [float(m["score"]) for m in measured if "score" in m]
    warm_scores = scores[1:] if len(scores) > 1 else scores
    geomeans = [float(m["geomean"]) for m in measured if "geomean" in m]
    iter_totals = [float(m["total"]) for m in measured if "total" in m]

    metrics = results.get("metrics", {})
    suite_means = {}
    suite_sync_ms = {}
    suite_async_ms = {}
    all_sync_samples = []
    all_async_samples = []
    total_sync_ms = 0.0
    total_async_ms = 0.0

    for k, v in metrics.items():
        if not isinstance(v, dict):
            continue
        if not v.get("parent") and v.get("children"):
            suite_means[k] = v.get("mean")
        elif k.endswith("/Sync") and v.get("mean") is not None:
            total_sync_ms += float(v["mean"])
            suite_sync_ms[k] = float(v["mean"])
            vals = [float(x) for x in (v.get("values") or []) if isinstance(x, (int, float))]
            all_sync_samples.extend(vals if vals else [float(v["mean"])])
        elif k.endswith("/Async") and v.get("mean") is not None:
            total_async_ms += float(v["mean"])
            suite_async_ms[k] = float(v["mean"])
            vals = [float(x) for x in (v.get("values") or []) if isinstance(x, (int, float))]
            all_async_samples.extend(vals if vals else [float(v["mean"])])

    loaf_stats = _summarize_latency_entries(results.get("loafEntries") or [], include_blocking=True)
    longtask_stats = _summarize_latency_entries(
        results.get("longTaskEntries") or [], include_blocking=False
    )

    n_iters = max(1, len(scores))
    pt = (telemetry or {}).get("process_tree") or {}
    pw = (telemetry or {}).get("power") or {}
    mean_score = statistics.mean(scores) if scores else 0.0

    cycles_per_iter_b = (pt.get("total_cycles", 0) / n_iters / 1e9) if pt else None
    cycles_per_score_pt_b = (
        (pt.get("total_cycles", 0) / n_iters / mean_score / 1e9)
        if (pt and mean_score > 0)
        else None
    )
    cpu_ms_per_iter = (pt.get("total_cpu_ms", 0.0) / n_iters) if pt else None
    ctx_switches_per_iter = (pt.get("total_context_switches", 0) / n_iters) if pt else None

    mean_power_w = pw.get("mean_power_w")
    joules_per_iter = (mean_power_w * wall_sec / n_iters) if mean_power_w is not None else None
    score_per_watt = (
        (mean_score / mean_power_w) if (mean_power_w is not None and mean_power_w > 0) else None
    )

    return {
        "wall_sec": wall_sec,
        "scores": scores,
        "mean_score": mean_score,
        "warm_mean_score": statistics.mean(warm_scores) if warm_scores else 0.0,
        "warm_stdev_score": statistics.stdev(warm_scores) if len(warm_scores) > 1 else 0.0,
        "stdev_score": statistics.stdev(scores) if len(scores) > 1 else 0.0,
        "median_score": statistics.median(scores) if scores else 0.0,
        "iqr_score": compute_iqr(scores),
        "min_score": min(scores) if scores else 0.0,
        "max_score": max(scores) if scores else 0.0,
        "mean_geomean_ms": statistics.mean(geomeans) if geomeans else 0.0,
        "iter_totals_ms": iter_totals,
        "total_sync_ms": total_sync_ms,
        "total_async_ms": total_async_ms,
        "sync_p50_ms": percentile(all_sync_samples, 50.0),
        "sync_p95_ms": percentile(all_sync_samples, 95.0),
        "sync_p99_ms": percentile(all_sync_samples, 99.0),
        "sync_max_ms": max(all_sync_samples) if all_sync_samples else 0.0,
        "async_p50_ms": percentile(all_async_samples, 50.0),
        "async_p95_ms": percentile(all_async_samples, 95.0),
        "async_p99_ms": percentile(all_async_samples, 99.0),
        "async_max_ms": max(all_async_samples) if all_async_samples else 0.0,
        "loaf": loaf_stats,
        "longtask": longtask_stats,
        "suite_means_ms": suite_means,
        "suite_sync_ms": suite_sync_ms,
        "suite_async_ms": suite_async_ms,
        "perf_memory": results.get("perfMemory"),
        "telemetry": telemetry,
        "efficiency": {
            "cycles_per_iter_b": cycles_per_iter_b,
            "cycles_per_score_pt_b": cycles_per_score_pt_b,
            "cpu_ms_per_iter": cpu_ms_per_iter,
            "kernel_cpu_pct": pt.get("kernel_cpu_pct") if pt else None,
            "ctx_switches_per_iter": ctx_switches_per_iter,
            "max_thread_priority": pt.get("max_thread_priority") if pt else None,
            "peak_ws_mb": pt.get("peak_working_set_mb") if pt else None,
            "mean_power_w": mean_power_w,
            "joules_per_iter": joules_per_iter,
            "score_per_watt": score_per_watt,
            "power_source": pw.get("power_source", "unavailable"),
        },
    }


def round_mode_order(modes, round_idx):
    """Return thermally-balanced mode permutation for interleaved round_idx."""
    k = len(modes)
    if k <= 1:
        return list(modes)
    rot = (round_idx // 2) % k
    shifted = modes[rot:] + modes[:rot]
    if round_idx % 2 == 1:
        return list(reversed(shifted))
    return shifted


def aggregate_mode_runs(modes, round_runs_by_mode, baseline_key):
    """Aggregate per-round summaries into final mode statistics and paired t-tests."""
    aggregated = {}
    baseline_rounds = round_runs_by_mode.get(baseline_key, [])
    baseline_round_means = [r["mean_score"] for r in baseline_rounds]
    overall_base_mean = statistics.mean(baseline_round_means) if baseline_round_means else 0.0

    for mode in modes:
        runs = round_runs_by_mode.get(mode, [])
        all_scores = []
        warm_scores = []
        for r in runs:
            all_scores.extend(r["scores"])
            warm_scores.extend(r["scores"][1:] if len(r["scores"]) > 1 else r["scores"])

        round_means = [r["mean_score"] for r in runs]
        mean_score = statistics.mean(all_scores) if all_scores else 0.0
        warm_mean = statistics.mean(warm_scores) if warm_scores else 0.0

        # Paired within-round delta & t-test vs baseline
        paired_test = None
        if mode == baseline_key:
            delta_pct = 0.0
        elif len(runs) == len(baseline_rounds) and len(runs) >= 1:
            round_deltas = [
                ((m_val - b_val) / b_val * 100.0) if b_val > 0 else 0.0
                for m_val, b_val in zip(round_means, baseline_round_means)
            ]
            delta_pct = statistics.mean(round_deltas)
            if len(runs) >= 2:
                paired_test = paired_t_test(round_means, baseline_round_means)
        else:
            delta_pct = (
                ((mean_score - overall_base_mean) / overall_base_mean * 100.0)
                if overall_base_mean > 0
                else 0.0
            )

        def _mean_non_none(vals):
            clean = [v for v in vals if v is not None]
            return statistics.mean(clean) if clean else None

        eff_list = [r["efficiency"] for r in runs]
        loaf_list = [r["loaf"] for r in runs]
        lt_list = [r["longtask"] for r in runs]

        max_pri_vals = [
            e["max_thread_priority"] for e in eff_list if e.get("max_thread_priority") is not None
        ]
        peak_ws_vals = [e["peak_ws_mb"] for e in eff_list if e.get("peak_ws_mb") is not None]

        agg_mean_power = _mean_non_none([e.get("mean_power_w") for e in eff_list])
        agg_joules_iter = _mean_non_none([e.get("joules_per_iter") for e in eff_list])
        agg_score_watt = (
            (mean_score / agg_mean_power)
            if (agg_mean_power is not None and agg_mean_power > 0)
            else None
        )

        aggregated[mode] = {
            "rounds_completed": len(runs),
            "round_means": round_means,
            "all_scores": all_scores,
            "mean_score": mean_score,
            "warm_mean_score": warm_mean,
            "median_score": statistics.median(all_scores) if all_scores else 0.0,
            "iqr_score": compute_iqr(all_scores),
            "stdev_score": statistics.stdev(all_scores) if len(all_scores) > 1 else 0.0,
            "min_score": min(all_scores) if all_scores else 0.0,
            "max_score": max(all_scores) if all_scores else 0.0,
            "delta_vs_baseline_pct": delta_pct,
            "paired_t_test": paired_test,
            "total_sync_ms": statistics.mean([r["total_sync_ms"] for r in runs]) if runs else 0.0,
            "total_async_ms": statistics.mean([r["total_async_ms"] for r in runs]) if runs else 0.0,
            "sync_p95_ms": statistics.mean([r["sync_p95_ms"] for r in runs]) if runs else 0.0,
            "async_p95_ms": statistics.mean([r["async_p95_ms"] for r in runs]) if runs else 0.0,
            "async_p99_ms": statistics.mean([r["async_p99_ms"] for r in runs]) if runs else 0.0,
            "loaf": {
                "mean_count": statistics.mean([x["count"] for x in loaf_list]) if loaf_list else 0.0,
                "p95_ms": statistics.mean([x["p95_ms"] for x in loaf_list]) if loaf_list else 0.0,
                "max_ms": max([x["max_ms"] for x in loaf_list]) if loaf_list else 0.0,
                "mean_total_blocking_ms": (
                    statistics.mean([x["total_blocking_ms"] for x in loaf_list]) if loaf_list else 0.0
                ),
            },
            "longtask": {
                "mean_count": statistics.mean([x["count"] for x in lt_list]) if lt_list else 0.0,
                "p95_ms": statistics.mean([x["p95_ms"] for x in lt_list]) if lt_list else 0.0,
                "max_ms": max([x["max_ms"] for x in lt_list]) if lt_list else 0.0,
            },
            "efficiency": {
                "cycles_per_iter_b": _mean_non_none([e.get("cycles_per_iter_b") for e in eff_list]),
                "cycles_per_score_pt_b": _mean_non_none(
                    [e.get("cycles_per_score_pt_b") for e in eff_list]
                ),
                "cpu_ms_per_iter": _mean_non_none([e.get("cpu_ms_per_iter") for e in eff_list]),
                "kernel_cpu_pct": _mean_non_none([e.get("kernel_cpu_pct") for e in eff_list]),
                "ctx_switches_per_iter": _mean_non_none(
                    [e.get("ctx_switches_per_iter") for e in eff_list]
                ),
                "max_thread_priority": max(max_pri_vals) if max_pri_vals else None,
                "peak_ws_mb": max(peak_ws_vals) if peak_ws_vals else None,
                "mean_power_w": agg_mean_power,
                "joules_per_iter": agg_joules_iter,
                "score_per_watt": agg_score_watt,
            },
        }
    return aggregated


def _fmt_opt(val, fmt, suffix=""):
    if val is None:
        return "n/a"
    return f"{format(val, fmt)}{suffix}"


def print_summary_tables(modes, aggregated, baseline_key, args, schedule_mode):
    header_info = (
        f"rounds={args.rounds}, schedule={schedule_mode}, iters/round={args.iterations}, "
        f"bg_noise={args.bg_noise_threads}"
    )

    print("\n====================================================================================")
    print(f"1. THROUGHPUT & PAIRED STATISTICS ({header_info})")
    print("====================================================================================")
    print(
        f"| {'Mode':<16} | {'Mean':>7} | {'Warm':>7} | {'Median':>7} | "
        f"{'IQR':>6} | {'Delta':>8} | {'Paired p':>9} |"
    )
    print(
        f"| {'-'*16} | {'-'*7} | {'-'*7} | {'-'*7} | "
        f"{'-'*6} | {'-'*8} | {'-'*9} |"
    )
    for mode in modes:
        a = aggregated[mode]
        delta_str = "baseline" if mode == baseline_key else f"{a['delta_vs_baseline_pct']:+.2f}%"
        pt = a.get("paired_t_test")
        p_str = "-" if mode == baseline_key else (f"{pt['p_value']:.4f}" if pt else "n/a")
        print(
            f"| {mode:<16} | {a['mean_score']:7.2f} | {a['warm_mean_score']:7.2f} | "
            f"{a['median_score']:7.2f} | {a['iqr_score']:6.2f} | {delta_str:>8} | {p_str:>9} |"
        )

    print("\n====================================================================================")
    print("2. TAIL LATENCY & FRAME PACING (Suite Async ms & In-Page LoAF ms)")
    print("====================================================================================")
    print(
        f"| {'Mode':<16} | {'Async p95':>9} | {'Async p99':>9} | {'LoAF #':>7} | "
        f"{'LoAF p95':>8} | {'LoAF Max':>8} | {'Block ms':>9} |"
    )
    print(
        f"| {'-'*16} | {'-'*9} | {'-'*9} | {'-'*7} | "
        f"{'-'*8} | {'-'*8} | {'-'*9} |"
    )
    for mode in modes:
        a = aggregated[mode]
        lf = a["loaf"]
        print(
            f"| {mode:<16} | {a['async_p95_ms']:9.2f} | {a['async_p99_ms']:9.2f} | "
            f"{lf['mean_count']:7.1f} | {lf['p95_ms']:8.1f} | {lf['max_ms']:8.1f} | "
            f"{lf['mean_total_blocking_ms']:9.1f} |"
        )

    print("\n=======================================================================================")
    print("3. COMPUTE, SCHEDULING & POWER EFFICIENCY (Windows OS Process-Tree Telemetry)")
    print("=======================================================================================")
    print(
        f"| {'Mode':<16} | {'Cyc/Iter(B)':>11} | {'Cyc/Pt(B)':>9} | {'CPU ms/it':>9} | "
        f"{'Kern%':>6} | {'CtxSw/it':>9} | {'MaxPri':>6} | {'PeakWS':>8} | {'Power':>7} |"
    )
    print(
        f"| {'-'*16} | {'-'*11} | {'-'*9} | {'-'*9} | "
        f"{'-'*6} | {'-'*9} | {'-'*6} | {'-'*8} | {'-'*7} |"
    )
    for mode in modes:
        e = aggregated[mode]["efficiency"]
        pwr = (
            f"{e['mean_power_w']:.1f}W"
            if e.get("mean_power_w") is not None
            else "n/a"
        )
        ws = _fmt_opt(e.get("peak_ws_mb"), ".0f", "MB")
        print(
            f"| {mode:<16} | {_fmt_opt(e.get('cycles_per_iter_b'), '.2f'):>11} | "
            f"{_fmt_opt(e.get('cycles_per_score_pt_b'), '.3f'):>9} | "
            f"{_fmt_opt(e.get('cpu_ms_per_iter'), '.0f'):>9} | "
            f"{_fmt_opt(e.get('kernel_cpu_pct'), '.1f'):>6} | "
            f"{_fmt_opt(e.get('ctx_switches_per_iter'), '.0f'):>9} | "
            f"{_fmt_opt(e.get('max_thread_priority'), 'd'):>6} | "
            f"{ws:>8} | {pwr:>7} |"
        )
    print("=======================================================================================\n")


def main():
    parser = argparse.ArgumentParser(
        description="Thermally-Balanced 3-Way Speedometer 3.1 Runner (legacy vs adaptive vs rtwq)"
    )
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument(
        "--rounds",
        type=int,
        default=1,
        help="Number of benchmark rounds. With >1 round, interleaved mode rotation cancels thermal drift.",
    )
    parser.add_argument(
        "--schedule",
        choices=["auto", "interleaved", "sequential"],
        default="auto",
        help="Execution schedule across rounds ('auto' uses interleaved when --rounds > 1).",
    )
    parser.add_argument(
        "--cooldown-sec",
        type=float,
        default=15.0,
        help="Thermal cooldown sleep in seconds between interleaved rounds.",
    )
    parser.add_argument(
        "--mode-gap-sec",
        type=float,
        default=5.0,
        help="Short pause in seconds between consecutive mode runs inside a round.",
    )
    parser.add_argument(
        "--modes",
        type=str,
        default="legacy,adaptive,rtwq",
        help=f"Comma-separated list of modes from: {', '.join(MODE_PRESETS.keys())}",
    )
    parser.add_argument(
        "--bg-noise-threads",
        type=int,
        default=0,
        help="Background CPU-burn processes to simulate contention.",
    )
    parser.add_argument(
        "--noise-preheat-sec",
        type=float,
        default=0.0,
        help="Optional pre-heat delay after starting NoisePool so PL2 burns down before Round 1.",
    )
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to all modes.")
    parser.add_argument(
        "--keep-network-sandbox",
        action="store_true",
        help="Keep Windows NetworkServiceSandbox enabled (may crash if binary lacks LPAC ACLs).",
    )
    parser.add_argument(
        "--allow-field-trial-config",
        action="store_true",
        help="Keep unshipped fieldtrial_testing_config.json experiments active (default disables them via --disable-field-trial-config).",
    )
    parser.add_argument(
        "--disable-field-trial-config",
        action="store_true",
        help="Explicitly disable fieldtrial_testing_config.json (already the default behavior).",
    )
    parser.add_argument(
        "--warm-profile",
        action="store_true",
        help="Run a 1-iteration warm-up into one persistent temp profile per mode before Round 1 and reuse it across rounds.",
    )
    parser.add_argument(
        "--no-telemetry",
        action="store_true",
        help="Disable Windows OS process-tree and power telemetry.",
    )
    parser.add_argument(
        "--trace-dir",
        type=str,
        default="",
        help="Optional directory for Chrome startup Perfetto/JSON traces (<mode>_r<round>.json).",
    )
    parser.add_argument(
        "--extra-flags",
        type=str,
        default="",
        help="Extra space-separated Chrome flags applied to all modes.",
    )
    parser.add_argument("--chrome-exe", type=str, default=str(CHROME_EXE))
    parser.add_argument("--speedometer-dir", type=str, default=str(SPEEDOMETER_DIR))
    parser.add_argument("--output-json", type=str, default="speedometer3_abc_results.json")
    args = parser.parse_args()

    if args.rounds < 1:
        raise ValueError("--rounds must be >= 1")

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

    schedule_mode = args.schedule
    if schedule_mode == "auto":
        schedule_mode = "interleaved" if args.rounds > 1 else "sequential"

    disable_ft_config = not args.allow_field_trial_config
    collect_telemetry = not args.no_telemetry

    common_flags = []
    disabled_features = ["CalculateNativeWinOcclusion"]
    if args.no_sandbox:
        common_flags.append("--no-sandbox")
    elif not args.keep_network_sandbox:
        # Builds under C:\Users\<user>\Downloads lack LPAC ACLs for the Windows
        # Network Service AppContainer, while keeping the renderer sandbox on.
        disabled_features.append("NetworkServiceSandbox")
    common_flags.append(f"--disable-features={','.join(disabled_features)}")
    if disable_ft_config:
        common_flags.append("--disable-field-trial-config")
    if args.extra_flags.strip():
        common_flags.extend(args.extra_flags.strip().split())

    trace_dir = Path(args.trace_dir) if args.trace_dir.strip() else None
    if trace_dir is not None:
        trace_dir.mkdir(parents=True, exist_ok=True)

    persistent_profiles = {}
    if args.warm_profile:
        for mode in modes:
            persistent_profiles[mode] = tempfile.mkdtemp(prefix=f"chrome_sp3_warm_{mode}_")

    round_runs_by_mode = {m: [] for m in modes}
    run_history = []
    server = ThreadedHTTPServer(("127.0.0.1", 0), speedometer_dir)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        # Optional 1-iteration warm-up per mode (excluded from scored rounds).
        if args.warm_profile:
            print("\n=== Warm-Up Phase (1 unscored iteration per mode to populate GPU/V8 caches) ===")
            for idx, mode in enumerate(modes):
                if idx > 0 and args.mode_gap_sec > 0:
                    time.sleep(args.mode_gap_sec)
                flags = common_flags + MODE_PRESETS[mode]
                run_single_benchmark(
                    f"{mode}_warmup",
                    flags,
                    1,
                    chrome_exe,
                    speedometer_dir,
                    headless=args.headless,
                    profile_dir=persistent_profiles[mode],
                    collect_telemetry=False,
                    trace_file=None,
                    server=server,
                )
            if args.cooldown_sec > 0:
                print(f"    [Cooldown] Waiting {args.cooldown_sec:.1f}s before Round 1...")
                time.sleep(args.cooldown_sec)

        with NoisePool(args.bg_noise_threads):
            if args.bg_noise_threads > 0 and args.noise_preheat_sec > 0:
                print(
                    f"\n    [Preheat] Running {args.noise_preheat_sec:.1f}s thermal pre-heat "
                    "to burn down initial PL2 turbo before Round 1..."
                )
                time.sleep(args.noise_preheat_sec)
            if schedule_mode == "interleaved":
                for r_idx in range(args.rounds):
                    order = round_mode_order(modes, r_idx)
                    print(f"\n==================== ROUND {r_idx + 1}/{args.rounds} ORDER: {' -> '.join(order)} ====================")
                    for m_idx, mode in enumerate(order):
                        if m_idx > 0 and args.mode_gap_sec > 0:
                            time.sleep(args.mode_gap_sec)
                        flags = common_flags + MODE_PRESETS[mode]
                        tfile = (
                            (trace_dir / f"{mode}_r{r_idx + 1}.json")
                            if trace_dir is not None
                            else None
                        )
                        raw, wall, telem = run_single_benchmark(
                            f"{mode}_r{r_idx + 1}",
                            flags,
                            args.iterations,
                            chrome_exe,
                            speedometer_dir,
                            headless=args.headless,
                            profile_dir=persistent_profiles.get(mode),
                            collect_telemetry=collect_telemetry,
                            trace_file=tfile,
                            server=server,
                        )
                        summary = summarize_results(raw, wall, telem)
                        summary["round"] = r_idx + 1
                        summary["order_slot"] = m_idx + 1
                        round_runs_by_mode[mode].append(summary)
                        run_history.append({"round": r_idx + 1, "mode": mode, "slot": m_idx + 1, "summary": summary})
                        print(
                            f"<<< [{mode} r{r_idx + 1}] Mean: {summary['mean_score']:.2f} ± {summary['stdev_score']:.2f} "
                            f"(Warm: {summary['warm_mean_score']:.2f}, Async p95: {summary['async_p95_ms']:.2f} ms, "
                            f"LoAF #: {summary['loaf']['count']})"
                        )
                    if r_idx + 1 < args.rounds and args.cooldown_sec > 0:
                        print(f"\n    [Cooldown] Sleeping {args.cooldown_sec:.1f}s before next round...")
                        time.sleep(args.cooldown_sec)
            else:
                for m_idx, mode in enumerate(modes):
                    for r_idx in range(args.rounds):
                        if (m_idx > 0 or r_idx > 0) and args.mode_gap_sec > 0:
                            time.sleep(args.mode_gap_sec)
                        flags = common_flags + MODE_PRESETS[mode]
                        tfile = (
                            (trace_dir / f"{mode}_r{r_idx + 1}.json")
                            if trace_dir is not None
                            else None
                        )
                        raw, wall, telem = run_single_benchmark(
                            f"{mode}_r{r_idx + 1}" if args.rounds > 1 else mode,
                            flags,
                            args.iterations,
                            chrome_exe,
                            speedometer_dir,
                            headless=args.headless,
                            profile_dir=persistent_profiles.get(mode),
                            collect_telemetry=collect_telemetry,
                            trace_file=tfile,
                            server=server,
                        )
                        summary = summarize_results(raw, wall, telem)
                        summary["round"] = r_idx + 1
                        summary["order_slot"] = m_idx + 1
                        round_runs_by_mode[mode].append(summary)
                        run_history.append({"round": r_idx + 1, "mode": mode, "slot": m_idx + 1, "summary": summary})
                        print(
                            f"<<< [{mode} r{r_idx + 1}] Mean: {summary['mean_score']:.2f} ± {summary['stdev_score']:.2f} "
                            f"(Warm: {summary['warm_mean_score']:.2f}, Async p95: {summary['async_p95_ms']:.2f} ms, "
                            f"LoAF #: {summary['loaf']['count']})"
                        )
    finally:
        server.shutdown()
        server.server_close()
        for pdir in persistent_profiles.values():
            shutil.rmtree(pdir, ignore_errors=True)

    baseline_key = "legacy" if "legacy" in round_runs_by_mode else modes[0]
    aggregated = aggregate_mode_runs(modes, round_runs_by_mode, baseline_key)
    print_summary_tables(modes, aggregated, baseline_key, args, schedule_mode)

    # Preserve top-level `results` compatible with v1 consumers (when rounds==1, single run dict
    # or aggregated metrics; for multi-round keep aggregated metrics in `results` plus `rounds_by_mode`).
    out_data = {
        "schema_version": 2,
        "iterations_per_round": args.iterations,
        "rounds": args.rounds,
        "schedule": schedule_mode,
        "cooldown_sec": args.cooldown_sec,
        "mode_gap_sec": args.mode_gap_sec,
        "bg_noise_threads": args.bg_noise_threads,
        "headless": args.headless,
        "no_sandbox": args.no_sandbox,
        "disable_field_trial_config": disable_ft_config,
        "warm_profile": args.warm_profile,
        "telemetry_enabled": collect_telemetry,
        "modes": modes,
        "baseline_mode": baseline_key,
        "results": aggregated,
        "rounds_by_mode": round_runs_by_mode,
        "execution_history": run_history,
    }
    out_path = Path(args.output_json)
    if not out_path.is_absolute():
        out_path = Path.cwd() / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out_data, indent=2), encoding="utf-8")
    print(f"Saved detailed Phase 2 JSON results to {out_path}")


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
