"""Reproducible performance benchmark suite for Mnemosylva.

Measures directory traversal, metadata stat, SHA-256 hashing, SQLite upsert/commit,
peak memory usage, and paginated SQLite query latency with EXPLAIN QUERY PLAN.
Results are printed to stdout and appended to the same JSON-lines log rendered
at ``/performance`` in the web UI.
"""

import argparse
import contextlib
import json
import math
import os
import random
import shutil
import sqlite3
import tempfile
import time
import tracemalloc
from datetime import datetime, timedelta

from app.config import PERF_LOG_PATH, PER_PAGE, VALID_SORT_COLS
from app.connectors import LocalStorageConnector
from app.db import create_db, get_connection, query_files
from app.hashing import HashJobManager
from app.performance import append_perf_entry, build_perf_entry, format_perf_line
from app.scanning import Scanner
from app.search import build_where_clause, normalize_sort

EXTENSIONS = ('.txt', '.md', '.py', '.json', '.pdf', '.jpg', '.png', '.csv', '.log', '.zip')
JUNK_FILES = ('METADATA', 'RECORD', 'WHEEL', 'foo.pyc', 'bar.pyo', '.DS_Store')
WORDS = ('report', 'invoice', 'notes', 'backup', 'photo', 'dataset', 'archive', 'draft', 'spec', 'summary')

PROFILES: dict[str, dict] = {
    'tiny': {'file_count': 500, 'dir_count': 25, 'min_bytes': 1024, 'max_bytes': 8 * 1024},
    'mixed': {'file_count': 200, 'dir_count': 20, 'min_bytes': 2 * 1024, 'max_bytes': 1024 * 1024},
    'large': {'file_count': 10, 'dir_count': 4, 'min_bytes': 16 * 1024 * 1024, 'max_bytes': 16 * 1024 * 1024},
}


def _write_pseudo_random_file(path: str, size: int, rng: random.Random) -> None:
    """Write ``size`` bytes quickly using a deterministic repeating block."""
    block_size = min(max(size, 1), 65536)
    seed_block = rng.randbytes(block_size)
    remaining = size
    with open(path, 'wb') as f:
        while remaining > 0:
            chunk = seed_block if remaining >= block_size else seed_block[:remaining]
            f.write(chunk)
            remaining -= len(chunk)


def generate_corpus(root_dir: str, profile_name: str, seed: int = 42) -> None:
    """Create a deterministic synthetic directory tree for ``profile_name``."""
    spec = PROFILES[profile_name]
    rng = random.Random(seed)
    dirs = []
    for i in range(spec['dir_count']):
        depth_dir = os.path.join(root_dir, f'dir_{i // 5}', f'sub_{i}')
        os.makedirs(depth_dir, exist_ok=True)
        dirs.append(depth_dir)

    for i in range(spec['file_count']):
        target_dir = dirs[i % len(dirs)]
        if profile_name != 'large' and i % 15 == 0:
            name = f'{i:05d}_{JUNK_FILES[i % len(JUNK_FILES)]}'
        else:
            word = WORDS[i % len(WORDS)]
            ext = EXTENSIONS[i % len(EXTENSIONS)]
            name = f'{word}_{i:05d}{ext}'
        size = rng.randint(spec['min_bytes'], spec['max_bytes'])
        _write_pseudo_random_file(os.path.join(target_dir, name), size, rng)


def run_scan_benchmark(
    scan_dir: str,
    db_path: str,
    profile_label: str,
    *,
    verbose: bool = False,
    use_tracemalloc: bool = False,
    notes: str | None = None,
    hash_files: bool = False,
) -> dict:
    """Run ``Scanner.scan_directory`` once and return its enriched benchmark record."""
    create_db(db_path)
    scanner = Scanner(
        db_path=db_path,
        connector=LocalStorageConnector(),
        perf_log_path=None,
    )

    peak_heap_mb: float | None = None
    if use_tracemalloc:
        tracemalloc.start()

    try:
        if verbose:
            with open(os.devnull, 'w', encoding='utf-8') as devnull, contextlib.redirect_stdout(devnull):
                meta = scanner.scan_directory(scan_dir, demo_mode=False, verbose=True)
        else:
            meta = scanner.scan_directory(scan_dir, demo_mode=False, verbose=False)

        hash_duration = 0.0
        bytes_hashed = 0
        hash_errors = 0
        if hash_files:
            conn = get_connection(db_path)
            try:
                file_ids = [row[0] for row in conn.execute('SELECT id FROM files ORDER BY id')]
            finally:
                conn.close()

            if file_ids:
                manager = HashJobManager(db_path, LocalStorageConnector())
                try:
                    job = manager.request_hashes(file_ids)
                    while job['status'] in ('queued', 'running'):
                        time.sleep(0.01)
                        job = manager.get_job(job['id'])
                    hash_duration = job['duration_sec']
                    bytes_hashed = job['bytes_hashed']
                    hash_errors = sum(
                        1 for item in job['files'].values()
                        if item['status'] in ('failed', 'stale')
                    )
                finally:
                    manager.shutdown()
    finally:
        if use_tracemalloc:
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            peak_heap_mb = round(peak_bytes / (1024 * 1024), 2)

    scan_perf = meta['perf']
    scan_stages = scan_perf['stages']
    duration_sec = scan_perf['duration_sec'] + hash_duration
    entry = build_perf_entry(
        kind='benchmark',
        profile=profile_label,
        scan_dir=scan_dir,
        status='completed_with_hash_errors' if hash_errors else scan_perf['status'],
        demo_mode=False,
        verbose=verbose,
        file_count=scan_perf['file_count'],
        dir_count=scan_perf['dir_count'],
        error_count=scan_perf['error_count'] + hash_errors,
        total_bytes=scan_perf['total_bytes'],
        unique_types=scan_perf['unique_types'],
        duration_sec=duration_sec,
        walk_sec=scan_stages['walk_sec'],
        stat_sec=scan_stages['stat_sec'],
        hash_sec=hash_duration,
        upsert_sec=scan_stages['upsert_sec'],
        commit_sec=scan_stages['commit_sec'],
        db_size_bytes=scan_perf['db_size_bytes'],
        bytes_hashed=bytes_hashed,
        hash_mode='all' if hash_files else 'metadata_only',
        peak_heap_mb=peak_heap_mb,
        notes=notes,
    )
    entry['profile'] = profile_label
    return entry


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Compute a linear-interpolated percentile from a sorted list."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * (pct / 100.0)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    frac = rank - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def _explain_query_plan(
    conn: sqlite3.Connection,
    show_junk: bool,
    search_query: str | None,
    sort: str,
    direction: str,
    offset: int,
) -> tuple[str, bool]:
    sort, direction = normalize_sort(sort, direction)
    where, params = build_where_clause(show_junk, search_query)
    order_by = f"ORDER BY {VALID_SORT_COLS[sort]} {direction.upper()}"
    sql = f"EXPLAIN QUERY PLAN SELECT name, path, size, modified FROM files {where} {order_by} LIMIT ? OFFSET ?"
    rows = conn.execute(sql, params + [PER_PAGE, offset]).fetchall()
    details = ' | '.join(str(r[3]) for r in rows)
    full_scan = 'SCAN ' in details.upper()
    return details, full_scan


def seed_query_db(db_path: str, row_count: int, seed: int = 123) -> float:
    """Populate a synthetic SQLite index with ``row_count`` rows; return elapsed seconds."""
    create_db(db_path)
    rng = random.Random(seed)
    base_dt = datetime(2026, 1, 1)
    conn = get_connection(db_path)
    t0 = time.perf_counter()
    try:
        batch: list[tuple] = []
        for i in range(row_count):
            if i % 20 == 0:
                name = JUNK_FILES[i % len(JUNK_FILES)]
            else:
                name = f'{WORDS[i % len(WORDS)]}_{i:06d}{EXTENSIONS[i % len(EXTENSIONS)]}'
            path = f'/synthetic/dir_{i // 250}/sub_{(i // 25) % 10}/{name}'
            size = rng.randint(256, 50 * 1024 * 1024)
            dt = (base_dt + timedelta(seconds=i * 37)).isoformat()
            digest = f'{i:064x}'
            batch.append((path, name, size, dt, dt, digest))
            if len(batch) >= 5000:
                conn.executemany(
                    "INSERT OR REPLACE INTO files (path, name, size, created, modified, hash) VALUES (?, ?, ?, ?, ?, ?)",
                    batch,
                )
                batch.clear()
        if batch:
            conn.executemany(
                "INSERT OR REPLACE INTO files (path, name, size, created, modified, hash) VALUES (?, ?, ?, ?, ?, ?)",
                batch,
            )
        conn.commit()
    finally:
        conn.close()
    return time.perf_counter() - t0


def run_query_benchmarks(db_path: str, row_count: int, iterations: int) -> list[dict]:
    """Benchmark representative paginated queries and inspect their SQLite plans."""
    last_page = max(1, row_count // PER_PAGE)
    cases = [
        ('default_modified_desc_p1', False, None, 'modified', 'desc', 1),
        ('show_junk_modified_desc_p1', True, None, 'modified', 'desc', 1),
        ('sort_size_desc_p1', False, None, 'size', 'desc', 1),
        ('sort_name_asc_p1', False, None, 'name', 'asc', 1),
        ('search_common_term', False, 'report', 'modified', 'desc', 1),
        ('search_no_match', False, 'zzzz_nonexistent_token', 'modified', 'desc', 1),
        ('deep_pagination_last_page', False, None, 'modified', 'desc', last_page),
    ]

    results: list[dict] = []
    plan_conn = get_connection(db_path)
    try:
        for name, show_junk, q, sort, direction, page in cases:
            # Warm-up query
            _, total, _, actual_page = query_files(
                db_path, show_junk, q, sort, direction, page, PER_PAGE
            )
            timings_ms: list[float] = []
            for _ in range(iterations):
                t0 = time.perf_counter()
                query_files(db_path, show_junk, q, sort, direction, actual_page, PER_PAGE)
                timings_ms.append((time.perf_counter() - t0) * 1000.0)
            timings_ms.sort()
            offset = (actual_page - 1) * PER_PAGE
            plan, full_scan = _explain_query_plan(plan_conn, show_junk, q, sort, direction, offset)
            results.append({
                'name': name,
                'row_count': row_count,
                'iterations': iterations,
                'total_matched': total,
                'p50_ms': round(_percentile(timings_ms, 50), 3),
                'p95_ms': round(_percentile(timings_ms, 95), 3),
                'p99_ms': round(_percentile(timings_ms, 99), 3),
                'min_ms': round(timings_ms[0], 3),
                'max_ms': round(timings_ms[-1], 3),
                'plan': plan,
                'full_scan': full_scan,
            })
    finally:
        plan_conn.close()
    return results


def print_query_table(results: list[dict]) -> None:
    """Print a readable summary table of SQLite query latency benchmarks."""
    print(f"\nSQLite Query Benchmarks ({results[0]['row_count']:,} rows, {results[0]['iterations']} iterations each):")
    header = f"  {'Query':<28} {'Matched':>8} {'p50 ms':>8} {'p95 ms':>8} {'p99 ms':>8}  {'Plan'}"
    print(header)
    print('  ' + '-' * (len(header) + 12))
    for r in results:
        tag = 'SCAN' if r['full_scan'] else 'INDEX'
        print(
            f"  {r['name']:<28} {r['total_matched']:>8,} "
            f"{r['p50_ms']:>8.2f} {r['p95_ms']:>8.2f} {r['p99_ms']:>8.2f}  [{tag}] {r['plan']}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description='Benchmark Mnemosylva scanning, hashing, and SQLite queries.')
    parser.add_argument(
        '--profile',
        choices=('tiny', 'mixed', 'large', 'all'),
        default='mixed',
        help='Synthetic corpus profile to generate and scan (default: mixed).',
    )
    parser.add_argument('--dir', dest='target_dir', help='Scan an existing directory instead of generating a corpus.')
    parser.add_argument('--rows', type=int, default=10000, help='Rows for SQLite query benchmark (0 to skip, default: 10000).')
    parser.add_argument('--iterations', type=int, default=25, help='Iterations per query benchmark (default: 25).')
    parser.add_argument('--db', dest='db_path', help='Optional SQLite DB path for scan benchmarks (default: temp file).')
    parser.add_argument('--log', dest='log_path', default=PERF_LOG_PATH, help=f'Performance log path (default: {PERF_LOG_PATH}).')
    parser.add_argument('--no-log', action='store_true', help='Do not append results to the performance log.')
    hash_group = parser.add_mutually_exclusive_group()
    hash_group.add_argument('--hash', action='store_true', help='Explicitly hash every file in the benchmark corpus.')
    hash_group.add_argument('--compare-hashing', action='store_true', help='Compare metadata-only and explicit-hash scans on the same corpus.')
    parser.add_argument('--rescan', action='store_true', help='Also run an immediate warm re-scan of each corpus.')
    parser.add_argument('--verbose', action='store_true', help='Enable verbose scan formatting (stdout redirected to devnull).')
    parser.add_argument('--compare-verbose', action='store_true', help='Benchmark both verbose=False and verbose=True.')
    parser.add_argument('--tracemalloc', action='store_true', help='Measure peak Python heap allocation with tracemalloc.')
    parser.add_argument('--keep-corpus', action='store_true', help='Keep generated synthetic directories.')
    parser.add_argument('--json', action='store_true', help='Print full JSON benchmark output to stdout.')
    args = parser.parse_args()
    if args.compare_hashing and args.db_path:
        parser.error('--db cannot be used with --compare-hashing; comparison runs require separate fresh databases')

    work_dir = tempfile.mkdtemp(prefix='mnemosylva_bench_')
    all_entries: list[dict] = []
    try:
        targets: list[tuple[str, str]] = []
        if args.target_dir:
            targets.append(('custom', os.path.abspath(args.target_dir)))
        else:
            profile_names = list(PROFILES.keys()) if args.profile == 'all' else [args.profile]
            for name in profile_names:
                corpus_dir = os.path.join(work_dir, f'corpus_{name}')
                print(f"Generating '{name}' synthetic corpus...")
                generate_corpus(corpus_dir, name)
                targets.append((name, corpus_dir))

        for label, scan_dir in targets:
            modes = (
                [(False, 'metadata-only'), (True, 'hash-enabled')]
                if args.compare_hashing
                else [(args.hash, 'hash-enabled' if args.hash else 'metadata-only')]
            )
            for hash_files, mode_name in modes:
                if args.db_path:
                    db_path = args.db_path
                else:
                    suffix = f'_{mode_name.replace("-", "_")}' if args.compare_hashing else ''
                    db_path = os.path.join(work_dir, f'index_{label}{suffix}.db')
                if os.path.exists(db_path) and (not args.db_path or args.compare_hashing):
                    os.remove(db_path)

                entry = run_scan_benchmark(
                    scan_dir,
                    db_path,
                    label,
                    verbose=args.verbose,
                    use_tracemalloc=args.tracemalloc,
                    notes=(
                        f'hash_mode={mode_name}; process peak RSS is a high-water mark'
                        if args.compare_hashing
                        else f'hash_mode={mode_name}'
                    ),
                    hash_files=hash_files,
                )
                all_entries.append(entry)
                print(f"[{label} {mode_name}] {format_perf_line(entry)}")

                if args.compare_verbose:
                    v_entry = run_scan_benchmark(
                        scan_dir,
                        db_path,
                        label,
                        verbose=True,
                        use_tracemalloc=args.tracemalloc,
                        notes=f'hash_mode={mode_name}; verbose=True',
                        hash_files=hash_files,
                    )
                    all_entries.append(v_entry)
                    print(f"[{label} {mode_name} verbose] {format_perf_line(v_entry)}")

                if args.rescan:
                    re_entry = run_scan_benchmark(
                        scan_dir,
                        db_path,
                        label,
                        verbose=args.verbose,
                        use_tracemalloc=args.tracemalloc,
                        notes=f'hash_mode={mode_name}; warm re-scan',
                        hash_files=hash_files,
                    )
                    all_entries.append(re_entry)
                    print(f"[{label} {mode_name} rescan] {format_perf_line(re_entry)}")

        if args.rows > 0:
            q_db_path = os.path.join(work_dir, 'query_bench.db')
            seed_sec = seed_query_db(q_db_path, args.rows)
            print(f"\nSeeded {args.rows:,} synthetic rows into SQLite in {seed_sec:.3f}s ({args.rows / seed_sec:,.0f} rows/s).")
            q_results = run_query_benchmarks(q_db_path, args.rows, args.iterations)
            print_query_table(q_results)
            if all_entries:
                all_entries[-1]['query_benchmarks'] = q_results

        if not args.no_log:
            for entry in all_entries:
                append_perf_entry(args.log_path, entry)
            print(f"\nLogged {len(all_entries)} benchmark entry/entries to {args.log_path}")

        if args.json:
            print(json.dumps(all_entries, indent=2))
    finally:
        if args.keep_corpus:
            print(f"Kept synthetic workspace at: {work_dir}")
        else:
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == '__main__':
    main()
