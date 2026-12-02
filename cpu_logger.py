"""
cpu_logger.py — per-process CPU logger for the sim PC, so we know what actually
uses the CPU during a round (the i7-7700 sits near 100% while GSPro runs).

Every INTERVAL seconds it writes one CSV row per process that used at least
MIN_PCT of the total CPU, plus a `_system` row with total CPU busy %, to
logs/cpu/cpu_YYYYMMDD_HHMMSS.csv. Standard library only (ctypes → Win32), so
nothing to install; it costs well under 1% of one core itself.

Processes are labelled so the ones that matter can be told apart:
  python          → the script, e.g. "python api.py"
  chrome / msedge → the process type, e.g. "chrome gpu-process", "chrome renderer",
                    "chrome utility:video_capture" (tab casting shows up here / gpu)
  ffmpeg          → "ffmpeg (TV stream)" for api.py's GSPro screen stream
  tshark/dumpcap  → "(wire live)" / "(wire archive)" for wire_collector.py

Usage:
    python cpu_logger.py                               # log until Ctrl+C
    python cpu_logger.py --report logs/cpu/cpu_....csv # rank processes, whole file
    python cpu_logger.py --report FILE --from 13:30 --to 15:43
"""

import argparse
import csv
import ctypes
import ctypes.wintypes as wt
import os
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

import ops_config as sim_config

INTERVAL = 5.0     # seconds between samples
MIN_PCT = 0.2      # only log processes using at least this % of total CPU
OUT_DIR = sim_config.DC_ROOT / "logs" / "cpu"      # with the other logs, in bay-capture's folder

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
ProcessCommandLineInformation = 60
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004 - 2**32
NCPU = os.cpu_count() or 1


class FILETIME(ctypes.Structure):
    _fields_ = [("lo", wt.DWORD), ("hi", wt.DWORD)]

    def value(self):
        return (self.hi << 32) | self.lo   # 100-ns units


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [("Length", wt.USHORT), ("MaximumLength", wt.USHORT), ("Buffer", ctypes.c_void_p)]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


kernel32.QueryProcessCycleTime.argtypes = [wt.HANDLE, ctypes.POINTER(ctypes.c_ulonglong)]
kernel32.QueryIdleProcessorCycleTime.argtypes = [ctypes.POINTER(wt.ULONG), ctypes.c_void_p]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.POINTER(FILETIME)] * 4
kernel32.GetSystemTimes.argtypes = [ctypes.POINTER(FILETIME)] * 3
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
psapi.EnumProcesses.argtypes = [ctypes.POINTER(wt.DWORD), wt.DWORD, ctypes.POINTER(wt.DWORD)]
psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wt.DWORD]
ntdll.NtQueryInformationProcess.restype = ctypes.c_long
ntdll.NtQueryInformationProcess.argtypes = [wt.HANDLE, ctypes.c_ulong, ctypes.c_void_p,
                                            ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]


def list_pids():
    size = 4096
    while True:
        arr = (wt.DWORD * size)()
        needed = wt.DWORD()
        if not psapi.EnumProcesses(arr, ctypes.sizeof(arr), ctypes.byref(needed)):
            return []
        count = needed.value // ctypes.sizeof(wt.DWORD)
        if count < size:
            return list(arr[:count])
        size *= 2


def idle_cycles():
    """CPU cycles spent idle, summed over all logical processors."""
    arr = (ctypes.c_ulonglong * NCPU)()
    size = wt.ULONG(ctypes.sizeof(arr))
    kernel32.QueryIdleProcessorCycleTime(ctypes.byref(size), arr)
    return sum(arr)


def image_name(h):
    buf = ctypes.create_unicode_buffer(1024)
    n = wt.DWORD(len(buf))
    if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
        return os.path.basename(buf.value)
    return None


def command_line(h):
    ret = ctypes.c_ulong(0)
    status = ntdll.NtQueryInformationProcess(h, ProcessCommandLineInformation, None, 0, ctypes.byref(ret))
    if ret.value == 0 or (status != STATUS_INFO_LENGTH_MISMATCH and status < 0 and ret.value == 0):
        return ""
    buf = ctypes.create_string_buffer(ret.value)
    if ntdll.NtQueryInformationProcess(h, ProcessCommandLineInformation, buf, ret.value, ctypes.byref(ret)) < 0:
        return ""
    us = UNICODE_STRING.from_buffer(buf)
    if not us.Buffer or not us.Length:
        return ""
    return ctypes.wstring_at(us.Buffer, us.Length // 2)


# The capture tools' children, recognised by what is on their command lines.
_GSPRO_TITLE = "title=" + sim_config.get("screen.gspro_window_title")
_WIRE_PORT = str(sim_config.get("ports.open_connect"))
_WIRE_PCAP = sim_config.path("paths.wire_pcap").stem


def label_for(name, cmd):
    """A readable label that separates the processes we care about."""
    low = (name or "").lower()
    c = cmd or ""
    if low in ("python.exe", "pythonw.exe"):
        parts = [p.strip('"') for p in c.split()]
        script = next((p for p in parts[1:] if p.endswith(".py")), None)
        if script:
            return "python " + os.path.basename(script)
        return "python " + " ".join(parts[1:3]) if len(parts) > 1 else "python"
    if low in ("chrome.exe", "msedge.exe"):
        base = low[:-4]
        kind = next((p.split("=", 1)[1] for p in c.split() if p.startswith("--type=")), None)
        if kind is None:
            return base + " browser"
        if kind == "utility":
            sub = next((p.split("=", 1)[1] for p in c.split() if p.startswith("--utility-sub-type=")), "")
            return f"{base} utility:{sub.split('.')[-1] or '?'}"
        return f"{base} {kind}"
    if low == "ffmpeg.exe" and _GSPRO_TITLE in c:
        return "ffmpeg (TV stream)"
    if low == "tshark.exe" and _WIRE_PORT in c:
        return "tshark (wire live)"
    if low == "dumpcap.exe" and _WIRE_PORT in c:
        # wire_collector's own dumpcap writes the pcap; live tshark spawns another one
        return "dumpcap (wire archive)" if _WIRE_PCAP in c else "dumpcap (tshark live)"
    return name or "?"


class ProcInfo:
    __slots__ = ("created", "name", "label", "cpu")

    def __init__(self, created, name, label, cpu):
        self.created, self.name, self.label, self.cpu = created, name, label, cpu


def sample(cache):
    """Return {pid: (ProcInfo, cpu_cycles, working_set_bytes)} for every process we can open.

    CPU use is measured in CPU cycles (QueryProcessCycleTime), not GetProcessTimes:
    Windows charges process *time* on a ~15.6 ms timer tick, so bursty work like a
    game feeding the GPU is badly under-counted. On 2026-09-14 time-based gave the
    system 21.5% busy and GSPro 13.3% while cycles gave 70.7% / 52.9% and HWiNFO
    read 78.3% — the first report of a round was wrong by ~4x."""
    out = {}
    for pid in list_pids():
        if pid == 0:
            continue
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid) \
            or kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            continue
        try:
            c, e, k, u = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            if not kernel32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                continue
            cycles = ctypes.c_ulonglong()
            if not kernel32.QueryProcessCycleTime(h, ctypes.byref(cycles)):
                continue
            created, cpu = c.value(), cycles.value
            info = cache.get(pid)
            if info is None or info.created != created:        # new process (or pid reused)
                name = image_name(h)
                info = ProcInfo(created, name, label_for(name, command_line(h)), cpu)
                cache[pid] = info
            mem = PROCESS_MEMORY_COUNTERS()
            mem.cb = ctypes.sizeof(mem)
            ws = mem.WorkingSetSize if psapi.GetProcessMemoryInfo(h, ctypes.byref(mem), mem.cb) else 0
            out[pid] = (info, cpu, ws)
        finally:
            kernel32.CloseHandle(h)
    for gone in set(cache) - set(out):
        del cache[gone]
    return out


def run():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"cpu_{datetime.now():%Y%m%d_%H%M%S}.csv"
    print(f"[cpu_logger] every {INTERVAL:.0f}s, processes >= {MIN_PCT}% of total CPU ({NCPU} logical CPUs) -> {path}")
    cache = {}
    prev = sample(cache)
    prev_idle = idle_cycles()
    prev_t = time.monotonic()
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        # cpu_pct_total = share of all CPU cycles in the interval (busy + idle, all threads)
        w.writerow(["time", "pid", "label", "exe", "cpu_pct_total", "cpu_pct_one_thread", "working_set_mb"])
        n = 0
        while True:
            time.sleep(max(0.0, INTERVAL - (time.monotonic() - prev_t)))
            now = sample(cache)
            idle = idle_cycles()
            t = time.monotonic()
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            deltas = {}
            for pid, (info, cpu, ws) in now.items():
                before = prev.get(pid)
                if before and before[0] is info:
                    deltas[pid] = (info, max(0, cpu - before[1]), ws)
            idle_d = max(0, idle - prev_idle)
            # Protected processes can't be opened, so the denominator slightly
            # undercounts busy cycles — matched HWiNFO within ~8 points when tested.
            total = idle_d + sum(d for _, d, _ in deltas.values())
            busy = 100.0 * (1 - idle_d / total) if total else 0.0
            w.writerow([stamp, "", "_system", "", f"{busy:.1f}", "", ""])
            for pid, (info, d, ws) in deltas.items():
                pct_total = 100.0 * d / total if total else 0.0
                if pct_total >= MIN_PCT:
                    w.writerow([stamp, pid, info.label, info.name, f"{pct_total:.2f}",
                                f"{pct_total * NCPU:.1f}", f"{ws / 2**20:.0f}"])
            fh.flush()
            prev, prev_idle, prev_t = now, idle, t
            n += 1
            if n % 120 == 0:
                print(f"[cpu_logger] {n} samples, system busy {busy:.0f}%")


def report(path, t_from=None, t_to=None, top=25):
    """Rank labels by average share of total CPU across the samples in the window."""
    rows = list(csv.DictReader(open(path, encoding="utf-8")))

    def in_window(r):
        hm = r["time"][11:16]
        return (t_from is None or hm >= t_from) and (t_to is None or hm <= t_to)

    rows = [r for r in rows if in_window(r)]
    stamps = sorted({r["time"] for r in rows})
    if not stamps:
        sys.exit("no samples in that window")
    per_label = {}
    for r in rows:
        if r["label"] == "_system":
            continue
        per_label.setdefault(r["label"], {}).setdefault(r["time"], 0.0)
        per_label[r["label"]][r["time"]] += float(r["cpu_pct_total"])   # sum same-label processes
    system = [float(r["cpu_pct_total"]) for r in rows if r["label"] == "_system"]
    n = len(stamps)
    print(f"{path}\n{n} samples, {stamps[0]} -> {stamps[-1]}  ({NCPU} logical CPUs)")
    print(f"system CPU busy: avg {statistics.mean(system):.1f}%  "
          f"time >= 95%: {100 * sum(s >= 95 for s in system) / len(system):.0f}%\n")
    print(f"{'label':34} {'avg %':>7} {'p95 %':>7} {'max %':>7}   (% of total CPU; 100% = all {NCPU} threads)")
    ranked = []
    for label, by_t in per_label.items():
        series = [by_t.get(s, 0.0) for s in stamps]
        srt = sorted(series)
        ranked.append((statistics.mean(series), srt[int(0.95 * (n - 1))], srt[-1], label))
    for avg, p95, mx, label in sorted(ranked, reverse=True)[:top]:
        print(f"{label[:34]:34} {avg:7.2f} {p95:7.2f} {mx:7.2f}")
    print(f"\nlisted total avg: {sum(r[0] for r in ranked):.1f}%  (processes under {MIN_PCT}% per sample aren't logged)")


def main():
    p = argparse.ArgumentParser(description="Per-process CPU logger / report")
    p.add_argument("--report", metavar="CSV", help="summarise a log instead of logging")
    p.add_argument("--from", dest="t_from", metavar="HH:MM", help="report window start")
    p.add_argument("--to", dest="t_to", metavar="HH:MM", help="report window end")
    p.add_argument("--top", type=int, default=25)
    args = p.parse_args()
    if args.report:
        report(args.report, args.t_from, args.t_to, args.top)
    else:
        try:
            run()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
