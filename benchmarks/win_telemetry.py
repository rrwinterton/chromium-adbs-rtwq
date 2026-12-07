#!/usr/bin/env python3
# Copyright 2026 The Chromium Authors
# Zero-dependency Windows x64 OS process-tree, scheduling, cycle, and power telemetry.

import ctypes
import ctypes.wintypes as wintypes
import os
import statistics
import struct
import subprocess
import sys
import threading
import time

# NtQuerySystemInformation(SystemProcessInformation = 5)
_SYSTEM_PROCESS_INFORMATION = 5
_PROCESS_COMMAND_LINE_INFORMATION = 60
_STATUS_SUCCESS = 0x00000000
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_STATUS_BUFFER_TOO_SMALL = 0xC0000023
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001

# Verified x64 Windows 10/11 offsets for SYSTEM_PROCESS_INFORMATION (256 bytes)
# and SYSTEM_THREAD_INFORMATION (80 bytes).
_SPI_HEADER_SIZE = 256
_STI_STRUCT_SIZE = 80

# SYSTEM_POWER_STATUS
class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_uint32),
        ("BatteryFullLifeTime", ctypes.c_uint32),
    ]


# PDH_FMT_COUNTERVALUE (double)
class _PDH_FMT_COUNTERVALUE_DOUBLE(ctypes.Structure):
    _fields_ = [
        ("CStatus", wintypes.DWORD),
        ("_pad", wintypes.DWORD),
        ("doubleValue", ctypes.c_double),
    ]


_PDH_FMT_DOUBLE = 0x00000200
_ERROR_SUCCESS = 0


def _setup_ntdll():
    if sys.platform != "win32":
        return None
    ntdll = ctypes.windll.ntdll
    ntdll.NtQuerySystemInformation.argtypes = [
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    ntdll.NtQuerySystemInformation.restype = ctypes.c_uint32
    ntdll.NtQueryInformationProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_uint32
    return ntdll


def _setup_kernel32():
    if sys.platform != "win32":
        return None
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.TerminateProcess.argtypes = [ctypes.c_void_p, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    return k32


def get_process_cmdline(pid):
    """Return full command line of pid via NtQueryInformationProcess(60), or '' on failure."""
    if sys.platform != "win32":
        return ""
    ntdll = _setup_ntdll()
    k32 = _setup_kernel32()
    if ntdll is None or k32 is None:
        return ""
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf_size = 8192
        needed = ctypes.c_ulong(0)
        for _ in range(6):
            buf = ctypes.create_string_buffer(buf_size)
            status = ntdll.NtQueryInformationProcess(
                handle,
                _PROCESS_COMMAND_LINE_INFORMATION,
                buf,
                buf_size,
                ctypes.byref(needed),
            )
            if status == _STATUS_SUCCESS:
                # x64 UNICODE_STRING: Length(H), MaximumLength(H), 4-byte pad, Buffer(Q)
                byte_len, _max_len, ptr = struct.unpack_from("<HH4xQ", buf.raw, 0)
                if byte_len == 0 or not ptr:
                    return ""
                return ctypes.wstring_at(ptr, byte_len // 2)
            if status in (_STATUS_INFO_LENGTH_MISMATCH, _STATUS_BUFFER_TOO_SMALL):
                buf_size = max(buf_size * 2, needed.value + 512)
                continue
            return ""
        return ""
    except Exception:
        return ""
    finally:
        k32.CloseHandle(handle)


def find_pids_by_cmdline(substring, min_create_time=None, procs=None):
    """Return PIDs whose command line contains substring (browser processes first)."""
    if sys.platform != "win32" or not substring:
        return []
    if procs is None:
        procs = snapshot_system_processes()
    needle = str(substring).lower()
    matches = []
    for pid, p in procs.items():
        if pid <= 4:
            continue
        if min_create_time is not None and p["create_time"] < min_create_time:
            continue
        cmd = get_process_cmdline(pid)
        if cmd and needle in cmd.lower():
            is_child = 1 if "--type=" in cmd.lower() else 0
            matches.append((is_child, p["create_time"], pid))
    matches.sort()
    return [m[2] for m in matches]


def terminate_pid_tree(pid):
    """Best-effort termination of a process and its descendants on Windows."""
    if sys.platform != "win32":
        return
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(int(pid))],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except Exception:
        pass
    try:
        k32 = _setup_kernel32()
        if k32 is not None:
            handle = k32.OpenProcess(_PROCESS_TERMINATE, False, int(pid))
            if handle:
                try:
                    k32.TerminateProcess(handle, 1)
                finally:
                    k32.CloseHandle(handle)
    except Exception:
        pass


def snapshot_system_processes():
    """Return dict[pid, proc_dict] from NtQuerySystemInformation(SystemProcessInformation)."""
    ntdll = _setup_ntdll()
    if ntdll is None:
        return {}

    buf_size = 1024 * 1024
    raw = None
    needed = ctypes.c_ulong(0)
    for _ in range(8):
        buf = ctypes.create_string_buffer(buf_size)
        status = ntdll.NtQuerySystemInformation(
            _SYSTEM_PROCESS_INFORMATION, buf, buf_size, ctypes.byref(needed)
        )
        if status == _STATUS_SUCCESS:
            raw = buf.raw[: needed.value]
            break
        if status == _STATUS_INFO_LENGTH_MISMATCH:
            buf_size = max(buf_size * 2, needed.value + 262144)
            continue
        return {}

    if not raw:
        return {}

    procs = {}
    off = 0
    total_len = len(raw)
    while off + _SPI_HEADER_SIZE <= total_len:
        nxt, num_threads, priv_ws = struct.unpack_from("<IIq", raw, off)
        cycle_time, create_time, user_time, kernel_time = struct.unpack_from(
            "<Qqqq", raw, off + 24
        )
        pid, ppid = struct.unpack_from("<QQ", raw, off + 80)
        page_faults = struct.unpack_from("<I", raw, off + 128)[0]
        peak_ws, working_set = struct.unpack_from("<QQ", raw, off + 136)

        threads = []
        t_off = off + _SPI_HEADER_SIZE
        for _ in range(num_threads):
            if t_off + _STI_STRUCT_SIZE > total_len:
                break
            t_pid, t_tid, pri, base_pri, ctx_sw, state, wait_reason = struct.unpack_from(
                "<QQiiIII", raw, t_off + 40
            )
            threads.append(
                {
                    "pid": t_pid,
                    "tid": t_tid,
                    "priority": pri,
                    "base_priority": base_pri,
                    "context_switches": ctx_sw,
                    "state": state,
                    "wait_reason": wait_reason,
                }
            )
            t_off += _STI_STRUCT_SIZE

        procs[pid] = {
            "pid": pid,
            "ppid": ppid,
            "create_time": create_time,
            "num_threads": num_threads,
            "cycle_time": cycle_time,
            "user_time_100ns": user_time,
            "kernel_time_100ns": kernel_time,
            "working_set_bytes": working_set,
            "peak_working_set_bytes": peak_ws,
            "private_ws_bytes": max(0, priv_ws),
            "page_faults": page_faults,
            "threads": threads,
        }

        if nxt == 0:
            break
        off += nxt

    return procs


class ProcessTreeMonitor:
    """Monitors a root PID and all descendant processes via NtQuerySystemInformation."""

    def __init__(self, root_pid, sample_interval_sec=0.25, cmdline_match=None):
        self.root_pid = int(root_pid)
        self.sample_interval_sec = float(sample_interval_sec)
        self._cmdline_match = cmdline_match
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None

        self._root_create_time = None
        self._fallback_min_create_time = int((time.time() - 5.0 + 11644473600.0) * 10_000_000)
        self._adopted_pids = set()
        # Maps active tracked pid -> (pid, create_time)
        self._active_pid_keys = {}
        # Maps (pid, create_time) -> max observed counters
        self._proc_records = {}
        # Maps (pid, create_time, tid) -> max observed ContextSwitches
        self._thread_ctx = {}

        self._sample_count = 0
        self._max_concurrent_processes = 0
        self._max_thread_count = 0
        self._max_thread_priority = 0
        self._max_base_priority = 0
        self._high_priority_thread_samples = 0
        self._peak_tree_ws_bytes = 0
        self._peak_tree_private_ws_bytes = 0

    def adopted_pids(self):
        with self._lock:
            return sorted(self._adopted_pids)

    def start(self):
        self.sample_now()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop_event.wait(self.sample_interval_sec):
            self.sample_now()

    def stop(self):
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        # Final sample catches counters right before termination if still alive.
        self.sample_now()

    def sample_now(self):
        procs = snapshot_system_processes()
        if not procs:
            return
        with self._lock:
            self._sample_locked(procs)

    def _sample_locked(self, procs):
        self._sample_count += 1

        if self._root_create_time is None and self.root_pid in procs:
            self._root_create_time = procs[self.root_pid]["create_time"]

        # Drop tracked PIDs that have exited or been reused (different create_time)
        still_alive = {}
        for pid, key in self._active_pid_keys.items():
            p = procs.get(pid)
            if p is not None and p["create_time"] == key[1]:
                still_alive[pid] = key

        if self.root_pid in procs:
            rp = procs[self.root_pid]
            if self._root_create_time is None or rp["create_time"] == self._root_create_time:
                still_alive[self.root_pid] = (self.root_pid, rp["create_time"])

        # Handle Chrome de-elevation or stub-to-browser handoff where the launched
        # root_pid exits quickly and explorer.exe spawns the real browser tree.
        if not still_alive and self._cmdline_match:
            min_ct = (
                self._root_create_time - 50_000_000
                if self._root_create_time is not None
                else self._fallback_min_create_time
            )
            for apid in find_pids_by_cmdline(
                self._cmdline_match, min_create_time=min_ct, procs=procs
            ):
                ap = procs.get(apid)
                if ap is not None:
                    still_alive[apid] = (apid, ap["create_time"])
                    self._adopted_pids.add(apid)

        # Iteratively collect descendants of any tracked process (both currently
        # alive and previously tracked parent PIDs whose create_time >= root - 1s).
        known_parent_pids = set(still_alive.keys()) | {k[0] for k in self._proc_records.keys()}
        changed = True
        while changed:
            changed = False
            for pid, p in procs.items():
                if pid == 0 or pid in still_alive:
                    continue
                ppid = p["ppid"]
                if ppid != 0 and ppid in known_parent_pids:
                    if self._root_create_time is not None and p["create_time"] < (
                        self._root_create_time - 10_000_000
                    ):
                        continue
                    key = (pid, p["create_time"])
                    still_alive[pid] = key
                    known_parent_pids.add(pid)
                    changed = True

        self._active_pid_keys = still_alive
        if not still_alive:
            return

        tree_threads = 0
        tree_ws = 0
        tree_priv_ws = 0

        for pid, key in still_alive.items():
            p = procs[pid]
            tree_threads += p["num_threads"]
            tree_ws += max(p["working_set_bytes"], p["peak_working_set_bytes"])
            tree_priv_ws += p["private_ws_bytes"]

            rec = self._proc_records.get(key)
            if rec is None:
                rec = {
                    "cycle_time": 0,
                    "user_time_100ns": 0,
                    "kernel_time_100ns": 0,
                    "peak_ws_bytes": 0,
                    "private_ws_bytes": 0,
                    "page_faults": 0,
                }
                self._proc_records[key] = rec

            if p["cycle_time"] > rec["cycle_time"]:
                rec["cycle_time"] = p["cycle_time"]
            if p["user_time_100ns"] > rec["user_time_100ns"]:
                rec["user_time_100ns"] = p["user_time_100ns"]
            if p["kernel_time_100ns"] > rec["kernel_time_100ns"]:
                rec["kernel_time_100ns"] = p["kernel_time_100ns"]
            ws_val = max(p["working_set_bytes"], p["peak_working_set_bytes"])
            if ws_val > rec["peak_ws_bytes"]:
                rec["peak_ws_bytes"] = ws_val
            if p["private_ws_bytes"] > rec["private_ws_bytes"]:
                rec["private_ws_bytes"] = p["private_ws_bytes"]
            if p["page_faults"] > rec["page_faults"]:
                rec["page_faults"] = p["page_faults"]

            for th in p["threads"]:
                if th["priority"] > self._max_thread_priority:
                    self._max_thread_priority = th["priority"]
                if th["base_priority"] > self._max_base_priority:
                    self._max_base_priority = th["base_priority"]
                if th["priority"] >= 15:
                    self._high_priority_thread_samples += 1
                tkey = (key[0], key[1], th["tid"])
                prev_csw = self._thread_ctx.get(tkey, 0)
                if th["context_switches"] > prev_csw:
                    self._thread_ctx[tkey] = th["context_switches"]

        if len(still_alive) > self._max_concurrent_processes:
            self._max_concurrent_processes = len(still_alive)
        if tree_threads > self._max_thread_count:
            self._max_thread_count = tree_threads
        if tree_ws > self._peak_tree_ws_bytes:
            self._peak_tree_ws_bytes = tree_ws
        if tree_priv_ws > self._peak_tree_private_ws_bytes:
            self._peak_tree_private_ws_bytes = tree_priv_ws

    def summary(self):
        with self._lock:
            total_cycles = sum(r["cycle_time"] for r in self._proc_records.values())
            user_100ns = sum(r["user_time_100ns"] for r in self._proc_records.values())
            kernel_100ns = sum(r["kernel_time_100ns"] for r in self._proc_records.values())
            total_pf = sum(r["page_faults"] for r in self._proc_records.values())
            total_csw = sum(self._thread_ctx.values())

            user_ms = user_100ns / 10000.0
            kernel_ms = kernel_100ns / 10000.0
            total_ms = user_ms + kernel_ms
            kernel_pct = (kernel_ms / total_ms * 100.0) if total_ms > 0 else 0.0

            return {
                "process_count_seen": len(self._proc_records),
                "max_concurrent_processes": self._max_concurrent_processes,
                "max_thread_count": self._max_thread_count,
                "total_cycles": total_cycles,
                "user_cpu_ms": user_ms,
                "kernel_cpu_ms": kernel_ms,
                "total_cpu_ms": total_ms,
                "kernel_cpu_pct": kernel_pct,
                "total_context_switches": total_csw,
                "max_thread_priority": self._max_thread_priority,
                "max_base_priority": self._max_base_priority,
                "high_priority_thread_samples": self._high_priority_thread_samples,
                "peak_working_set_mb": self._peak_tree_ws_bytes / (1024.0 * 1024.0),
                "peak_private_ws_mb": self._peak_tree_private_ws_bytes / (1024.0 * 1024.0),
                "total_page_faults": total_pf,
                "sample_count": self._sample_count,
            }


def _query_cpu_mhz():
    if sys.platform != "win32":
        return []
    try:
        ncpu = os.cpu_count() or 1
        powrprof = ctypes.windll.powrprof
        # PROCESSOR_POWER_INFORMATION: 6 x ULONG (24 bytes) per logical CPU
        buf = (ctypes.c_uint32 * (6 * ncpu))()
        st = powrprof.CallNtPowerInformation(11, None, 0, buf, ctypes.sizeof(buf))
        if st != 0:
            return []
        # Index +2 is CurrentMhz inside each 6-ULONG struct
        return [int(buf[i * 6 + 2]) for i in range(ncpu) if buf[i * 6 + 2] > 0]
    except Exception:
        return []


def _query_system_power_status():
    if sys.platform != "win32":
        return None, None
    try:
        sps = _SYSTEM_POWER_STATUS()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
            return None, None
        ac = None if sps.ACLineStatus == 255 else (sps.ACLineStatus == 1)
        pct = None if sps.BatteryLifePercent == 255 else int(sps.BatteryLifePercent)
        return ac, pct
    except Exception:
        return None, None


class _PdhPowerSampler:
    """Best-effort PDH Energy Meter / Power Meter sampler (gracefully degrades)."""

    def __init__(self):
        self.pdh = None
        self.query = ctypes.c_void_p()
        self.counters = []
        self.power_source = "unavailable"
        self._init_pdh()

    def _init_pdh(self):
        if sys.platform != "win32":
            return
        try:
            pdh = ctypes.windll.pdh
            pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhOpenQueryW.restype = wintypes.LONG
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            pdh.PdhCloseQuery.restype = wintypes.LONG
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhCollectQueryData.restype = wintypes.LONG
            pdh.PdhGetFormattedCounterValue.argtypes = [
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(_PDH_FMT_COUNTERVALUE_DOUBLE),
            ]
            pdh.PdhGetFormattedCounterValue.restype = wintypes.LONG
            pdh.PdhAddEnglishCounterW.argtypes = [
                ctypes.c_void_p,
                wintypes.LPCWSTR,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            pdh.PdhAddEnglishCounterW.restype = wintypes.LONG
            pdh.PdhExpandWildCardPathW.argtypes = [
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD),
                wintypes.DWORD,
            ]
            pdh.PdhExpandWildCardPathW.restype = wintypes.LONG
            self.pdh = pdh
        except Exception:
            self.pdh = None
            return

        emi_paths = self._expand(r"\Energy Meter(*)\Power")
        pkg_paths = [p for p in emi_paths if "_PKG)" in p.upper()]
        non_total_emi = [p for p in emi_paths if "(_TOTAL)" not in p.upper()]
        candidates = [
            ("emi_rapl_pkg", pkg_paths),
            ("emi_pdh", [r"\Energy Meter(_Total)\Power"]),
            ("emi_pdh", non_total_emi),
            ("power_meter_pdh", [r"\Power Meter(_Total)\Power"]),
        ]
        for source_name, paths in candidates:
            if not paths:
                continue
            q = ctypes.c_void_p()
            if self.pdh.PdhOpenQueryW(None, None, ctypes.byref(q)) != _ERROR_SUCCESS:
                continue
            added = []
            for path in paths:
                ch = ctypes.c_void_p()
                if self.pdh.PdhAddEnglishCounterW(q, path, None, ctypes.byref(ch)) == _ERROR_SUCCESS:
                    added.append((path, ch))
            if added and self.pdh.PdhCollectQueryData(q) == _ERROR_SUCCESS:
                # Probe a brief second collect to reject counters that stay statically 0.0 (e.g. _Total\Power).
                time.sleep(0.05)
                probe_w = self._read_query_watts(q, added)
                if probe_w is not None and probe_w > 0.0:
                    self.query = q
                    self.counters = added
                    self.power_source = source_name
                    return
            self.pdh.PdhCloseQuery(q)

    def _expand(self, wildcard_path):
        try:
            needed = wintypes.DWORD(0)
            self.pdh.PdhExpandWildCardPathW(None, wildcard_path, None, ctypes.byref(needed), 0)
            if needed.value == 0:
                return []
            buf = ctypes.create_unicode_buffer(needed.value)
            if self.pdh.PdhExpandWildCardPathW(None, wildcard_path, buf, ctypes.byref(needed), 0) != _ERROR_SUCCESS:
                return []
            raw = ctypes.wstring_at(buf, needed.value)
            return [p for p in raw.split("\0") if p]
        except Exception:
            return []

    def read_watts(self):
        if self.pdh is None or not self.query or not self.counters:
            return None
        return self._read_query_watts(self.query, self.counters)

    def _read_query_watts(self, query, counters):
        try:
            if self.pdh.PdhCollectQueryData(query) != _ERROR_SUCCESS:
                return None
            total_w = 0.0
            any_valid = False
            for path, ch in counters:
                val = _PDH_FMT_COUNTERVALUE_DOUBLE()
                ctype = wintypes.DWORD(0)
                if (
                    self.pdh.PdhGetFormattedCounterValue(
                        ch, _PDH_FMT_DOUBLE, ctypes.byref(ctype), ctypes.byref(val)
                    )
                    == _ERROR_SUCCESS
                ):
                    v = float(val.doubleValue)
                    if v < 0:
                        continue
                    # Windows Energy Meter PDH counters report milliwatts.
                    if "Energy Meter" in path and ("RAPL_" in path or v > 500.0):
                        v /= 1000.0
                    # Avoid double counting _Total if combined with sub-counters.
                    if "_Total" in path and len(counters) > 1:
                        return v
                    total_w += v
                    any_valid = True
            return total_w if any_valid else None
        except Exception:
            return None

    def close(self):
        if self.pdh is not None and self.query:
            try:
                self.pdh.PdhCloseQuery(self.query)
            except Exception:
                pass
            self.query = ctypes.c_void_p()
            self.counters = []


class SystemPowerMonitor:
    """Samples hardware power (best-effort PDH), AC/battery state, and CPU MHz."""

    def __init__(self, sample_interval_sec=0.5):
        self.sample_interval_sec = float(sample_interval_sec)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self._pdh_sampler = None
        self._power_samples_w = []
        self._mhz_samples = []
        self._ac_online = None
        self._battery_pct = None

    def start(self):
        self._pdh_sampler = _PdhPowerSampler()
        self.sample_now()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop_event.wait(self.sample_interval_sec):
            self.sample_now()

    def sample_now(self):
        watts = self._pdh_sampler.read_watts() if self._pdh_sampler else None
        mhz = _query_cpu_mhz()
        ac, pct = _query_system_power_status()
        with self._lock:
            if watts is not None:
                self._power_samples_w.append(watts)
            if mhz:
                self._mhz_samples.extend(mhz)
            if ac is not None:
                self._ac_online = ac
            if pct is not None:
                self._battery_pct = pct

    def stop(self):
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self.sample_now()
        if self._pdh_sampler is not None:
            self._pdh_sampler.close()

    def summary(self):
        with self._lock:
            valid_power = [w for w in self._power_samples_w if w > 0.0]
            source = self._pdh_sampler.power_source if (self._pdh_sampler and valid_power) else "unavailable"
            return {
                "power_source": source,
                "mean_power_w": (
                    statistics.mean(valid_power) if valid_power else None
                ),
                "power_sample_count": len(valid_power),
                "ac_line_online": self._ac_online,
                "battery_percent": self._battery_pct,
                "avg_cpu_mhz": (
                    statistics.mean(self._mhz_samples) if self._mhz_samples else None
                ),
                "max_cpu_mhz": max(self._mhz_samples) if self._mhz_samples else None,
            }
