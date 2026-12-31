"""Performance metrics recording, log reading, and summary helpers."""

import json
import os
import sys
import threading
from datetime import datetime, timezone

_LOG_LOCK = threading.Lock()

STAGE_SPECS = (
    ('walk_sec', 'Walk', '#4a90d9'),
    ('stat_sec', 'Stat', '#36b9cc'),
    ('hash_sec', 'Hash (SHA-256)', '#e67e22'),
    ('upsert_sec', 'DB Upsert', '#27ae60'),
    ('commit_sec', 'DB Commit', '#8e44ad'),
    ('overhead_sec', 'Overhead', '#95a5a6'),
)


def measure_peak_rss_mb() -> float:
    """Return the process peak resident set size in megabytes."""
    if sys.platform == 'win32':
        return round(_windows_peak_rss_bytes() / (1024 * 1024), 2)

    import resource

    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == 'darwin':
        return round(rss / (1024 * 1024), 2)
    return round(rss / 1024, 2)


def _windows_peak_rss_bytes() -> int:
    """Read the process peak working set using the Windows process API."""
    import ctypes
    from ctypes import wintypes

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ('cb', wintypes.DWORD),
            ('PageFaultCount', wintypes.DWORD),
            ('PeakWorkingSetSize', ctypes.c_size_t),
            ('WorkingSetSize', ctypes.c_size_t),
            ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
            ('QuotaPagedPoolUsage', ctypes.c_size_t),
            ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
            ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
            ('PagefileUsage', ctypes.c_size_t),
            ('PeakPagefileUsage', ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL('kernel32.dll', use_last_error=True)
    psapi = ctypes.WinDLL('psapi.dll', use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ProcessMemoryCounters),
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    if not psapi.GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(),
        ctypes.byref(counters),
        counters.cb,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return counters.PeakWorkingSetSize


def get_db_size_bytes(db_path: str) -> int:
    """Return the SQLite database file size in bytes, or 0 if unavailable."""
    try:
        return os.path.getsize(db_path)
    except OSError:
        return 0


def build_perf_entry(
    *,
    kind: str,
    scan_dir: str,
    status: str,
    demo_mode: bool,
    verbose: bool,
    file_count: int,
    dir_count: int,
    error_count: int,
    total_bytes: int,
    unique_types: int,
    duration_sec: float,
    walk_sec: float,
    stat_sec: float,
    hash_sec: float,
    upsert_sec: float,
    commit_sec: float,
    db_size_bytes: int,
    bytes_hashed: int = 0,
    hash_mode: str = 'metadata_only',
    peak_rss_mb: float | None = None,
    profile: str | None = None,
    peak_heap_mb: float | None = None,
    query_benchmarks: list[dict] | None = None,
    notes: str | None = None,
) -> dict:
    """Construct a structured performance log entry for a scan or benchmark run."""
    safe_duration = max(duration_sec, 0.0)
    accounted = walk_sec + stat_sec + hash_sec + upsert_sec + commit_sec
    overhead_sec = max(0.0, safe_duration - accounted)

    files_per_sec = round(file_count / safe_duration, 1) if safe_duration > 0 else 0.0
    dirs_per_sec = round(dir_count / safe_duration, 1) if safe_duration > 0 else 0.0
    total_mb = total_bytes / (1024 * 1024)
    hashed_mb = bytes_hashed / (1024 * 1024)
    mb_per_sec = round(hashed_mb / safe_duration, 2) if safe_duration > 0 else 0.0
    indexed_mb_per_sec = round(total_mb / safe_duration, 2) if safe_duration > 0 else 0.0
    bytes_per_file = round(db_size_bytes / file_count, 1) if file_count > 0 and db_size_bytes > 0 else 0.0

    entry: dict = {
        'timestamp': datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds'),
        'kind': kind,
        'profile': profile,
        'scan_dir': scan_dir,
        'status': status,
        'demo_mode': demo_mode,
        'verbose': verbose,
        'file_count': file_count,
        'dir_count': dir_count,
        'error_count': error_count,
        'total_bytes': total_bytes,
        'bytes_hashed': bytes_hashed,
        'hash_mode': hash_mode,
        'unique_types': unique_types,
        'duration_sec': round(safe_duration, 6),
        'files_per_sec': files_per_sec,
        'dirs_per_sec': dirs_per_sec,
        'mb_per_sec': mb_per_sec,
        'indexed_mb_per_sec': indexed_mb_per_sec,
        'stages': {
            'walk_sec': round(walk_sec, 6),
            'stat_sec': round(stat_sec, 6),
            'hash_sec': round(hash_sec, 6),
            'upsert_sec': round(upsert_sec, 6),
            'commit_sec': round(commit_sec, 6),
            'overhead_sec': round(overhead_sec, 6),
        },
        'peak_rss_mb': measure_peak_rss_mb() if peak_rss_mb is None else round(peak_rss_mb, 2),
        'db_size_bytes': db_size_bytes,
        'bytes_per_file': bytes_per_file,
    }

    if peak_heap_mb is not None:
        entry['peak_heap_mb'] = round(peak_heap_mb, 2)
    if query_benchmarks:
        entry['query_benchmarks'] = query_benchmarks
    if notes:
        entry['notes'] = notes
    return entry


def append_perf_entry(log_path: str, entry: dict) -> None:
    """Append a single JSON-lines performance entry to ``log_path``."""
    parent = os.path.dirname(log_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    line = json.dumps(entry, separators=(',', ':')) + '\n'
    with _LOG_LOCK:
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(line)


def load_perf_entries(log_path: str, limit: int = 200) -> list[dict]:
    """Load performance entries from ``log_path``, newest first."""
    if not log_path or not os.path.exists(log_path):
        return []
    entries: list[dict] = []
    with _LOG_LOCK:
        with open(log_path, 'r', encoding='utf-8') as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    entries.append(item)
    entries.reverse()
    return entries[:limit]


def summarize_perf_entries(entries: list[dict]) -> dict:
    """Build template-ready summary data from newest-first performance entries."""
    scan_count = sum(1 for e in entries if e.get('kind') == 'scan')
    benchmark_count = sum(1 for e in entries if e.get('kind') == 'benchmark')
    latest = entries[0] if entries else None

    latest_stages: list[dict] = []
    if latest:
        stages = latest.get('stages') or {}
        total_sec = max(float(latest.get('duration_sec') or 0.0), 0.0)
        for key, label, color in STAGE_SPECS:
            sec = float(stages.get(key) or 0.0)
            pct = (sec / total_sec * 100.0) if total_sec > 0 else 0.0
            latest_stages.append({
                'key': key,
                'label': label,
                'color': color,
                'sec': sec,
                'ms': sec * 1000.0,
                'pct': pct,
            })

    # Recent runs oldest-to-newest for the throughput bar chart
    recent = list(reversed(entries[:20]))
    max_fps = max((float(e.get('files_per_sec') or 0.0) for e in recent), default=0.0)
    chart_runs: list[dict] = []
    for e in recent:
        fps = float(e.get('files_per_sec') or 0.0)
        height_pct = (fps / max_fps * 100.0) if max_fps > 0 else 0.0
        chart_runs.append({
            'kind': e.get('kind', 'scan'),
            'label': e.get('profile') or os.path.basename(str(e.get('scan_dir') or '').rstrip('/\\')) or 'scan',
            'timestamp': e.get('timestamp', ''),
            'files_per_sec': fps,
            'mb_per_sec': float(e.get('mb_per_sec') or 0.0),
            'file_count': int(e.get('file_count') or 0),
            'duration_sec': float(e.get('duration_sec') or 0.0),
            'height_pct': max(height_pct, 2.0) if fps > 0 else 0.0,
        })

    latest_query_entry = next((e for e in entries if e.get('query_benchmarks')), None)

    return {
        'total_runs': len(entries),
        'scan_count': scan_count,
        'benchmark_count': benchmark_count,
        'latest': latest,
        'latest_stages': latest_stages,
        'chart_runs': chart_runs,
        'max_fps': max_fps,
        'latest_query_entry': latest_query_entry,
        'latest_query_benchmarks': latest_query_entry.get('query_benchmarks', []) if latest_query_entry else [],
    }


def format_perf_line(entry: dict) -> str:
    """Format a compact one-line summary suitable for console logs."""
    stages = entry.get('stages') or {}
    return (
        f"[PERF] {entry.get('status')} | {entry.get('file_count')} files, "
        f"{entry.get('dir_count')} dirs | {entry.get('duration_sec'):.3f}s "
        f"({entry.get('files_per_sec'):.1f} files/s, {entry.get('mb_per_sec'):.2f} MB/s) | "
        f"walk={stages.get('walk_sec', 0):.3f}s stat={stages.get('stat_sec', 0):.3f}s "
        f"hash={stages.get('hash_sec', 0):.3f}s/{entry.get('bytes_hashed', 0)} bytes "
        f"upsert={stages.get('upsert_sec', 0):.3f}s "
        f"commit={stages.get('commit_sec', 0):.3f}s | "
        f"RSS={entry.get('peak_rss_mb', 0):.1f} MB"
    )
