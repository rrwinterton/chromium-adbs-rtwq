#!/usr/bin/env python3
# Copyright 2026 The Chromium Authors
# Smoke/unit tests for benchmarks/win_telemetry.py.

import subprocess
import sys
import time
import unittest
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

import win_telemetry  # noqa: E402


CHILD_AND_GRANDCHILD_SCRIPT = """
import subprocess
import sys
import time

grandchild_code = (
    "x = 1.0001\\n"
    "for i in range(6000000):\\n"
    "    x = (x * 1.000001 + 0.1) % 10000.0\\n"
)
gc = subprocess.Popen([sys.executable, "-c", grandchild_code])
x = 1.0001
for i in range(6000000):
    x = (x * 1.000001 + 0.1) % 10000.0
time.sleep(0.35)
gc.wait(timeout=15)
"""


class WinTelemetryTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows-only telemetry")
    def test_process_tree_and_power_monitors(self):
        proc = subprocess.Popen([sys.executable, "-c", CHILD_AND_GRANDCHILD_SCRIPT])
        proc_mon = win_telemetry.ProcessTreeMonitor(proc.pid, sample_interval_sec=0.1)
        power_mon = win_telemetry.SystemPowerMonitor(sample_interval_sec=0.2)

        proc_mon.start()
        power_mon.start()
        try:
            rc = proc.wait(timeout=20)
            self.assertEqual(rc, 0)
        finally:
            proc_mon.stop()
            power_mon.stop()

        summary = proc_mon.summary()
        power = power_mon.summary()

        print("ProcessTree summary:", summary)
        print("SystemPower summary:", power)

        self.assertGreaterEqual(summary["process_count_seen"], 2)
        self.assertGreater(summary["total_cycles"], 0)
        self.assertGreater(summary["total_context_switches"], 0)
        self.assertGreater(summary["total_cpu_ms"], 0.0)
        self.assertGreater(summary["peak_working_set_mb"], 0.0)
        self.assertGreater(summary["max_thread_priority"], 0)

        self.assertIsInstance(power, dict)
        self.assertIn("power_source", power)
        self.assertIn(
            power["power_source"],
            ("emi_rapl_pkg", "emi_pdh", "power_meter_pdh", "unavailable"),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
