"""Benchmark the Registered files list with a large SYNTHETIC library and a DISPOSABLE database.

Nothing here touches a real library or the real application database: the database is created in a
temporary directory (HASH_HELPER_DATA_DIR is pointed at it) and deleted afterwards, and the "files" are
only rows (no file is created, read, or hashed).

It measures, one at a time: database retrieval, model population, the first render, an in-place reload,
sorting, searching and filtering, selection, single-row updates, and memory. It reports what it measured
and the machine it ran on; it asserts nothing, because timings depend on the machine.

    python scripts/benchmark_registered_files.py                 # 100,000 files
    python scripts/benchmark_registered_files.py --files 20000
    QT_QPA_PLATFORM=offscreen python scripts/benchmark_registered_files.py   # no window
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import platform
import sqlite3
import statistics
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

OUTCOMES = (("MATCH", 940), ("CHANGED", 30), ("MISSING", 15), ("INACCESSIBLE", 10), ("INCOMPLETE", 5))


def working_set_mib() -> float:
    """This process's working set in MiB (Windows only; 0.0 elsewhere)."""
    if os.name != "nt":
        return 0.0

    class Counters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi = ctypes.WinDLL("psapi")
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb)
    return counters.WorkingSetSize / (1024 * 1024)


def seed(db_path: str, files: int) -> dict:
    """Fill a fresh database with ``files`` registrations through the real schema (all its triggers run).

    90% have a baseline. One completed ``multi_file`` run covers every baselined file (mixed outcomes), and
    a second, cancelled run with no results covers every twentieth, so the latest attempt differs from the
    last definitive result for some files.
    """
    from hash_helper.storage import Store

    Store.open(db_path).close()  # creates the current schema
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    started = "2026-11-30T10:00:00+00:00"
    conn.execute("BEGIN")
    registered, baselined = [], []
    for i in range(1, files + 1):
        path = rf"D:\Music\Library\Artist {i // 5000:03d}\Album {i // 50:05d} (2019) [FLAC]\Track {i:06d} - A Reasonably Long Title.flac"
        registered.append((path, path.lower(), os.path.basename(path), 20_000_000 + (i * 7919) % 60_000_000, started))
    conn.executemany(
        "INSERT INTO registered_files (path, path_key, file_name, size_bytes, registered_at) VALUES (?, ?, ?, ?, ?)",
        registered,
    )
    for i in range(1, files + 1):
        if i % 10 != 0:  # every tenth file is registered WITHOUT a baseline
            baselined.append(
                (i, "SHA-256", hashlib.sha256(str(i).encode()).hexdigest(), registered[i - 1][3], started, "initial_registration")
            )
    conn.executemany(
        "INSERT INTO baselines (file_id, algorithm, sha256, size_bytes, created_at, origin) VALUES (?, ?, ?, ?, ?, ?)",
        baselined,
    )
    baseline_ids = {row[0]: row[1] for row in conn.execute("SELECT file_id, id FROM baselines")}
    conn.execute("INSERT INTO verification_runs (scope, started_at) VALUES ('multi_file', ?)", (started,))
    conn.executemany(
        "INSERT INTO verification_run_targets (run_id, file_id, baseline_id) VALUES (1, ?, ?)", list(baseline_ids.items())
    )
    wheel = [name for name, weight in OUTCOMES for _ in range(weight)]
    results = []
    for n, (file_id, baseline_id) in enumerate(baseline_ids.items()):
        outcome = wheel[n % len(wheel)]
        sha = size = None
        if outcome == "MATCH":
            sha, size = hashlib.sha256(str(file_id).encode()).hexdigest(), registered[file_id - 1][3]
        elif outcome == "CHANGED":
            sha, size = hashlib.sha256(b"changed" + str(file_id).encode()).hexdigest(), 1
        results.append((1, file_id, baseline_id, outcome, sha, size, "2026-11-30T10:05:00+00:00"))
    conn.executemany(
        "INSERT INTO verification_results (run_id, file_id, baseline_id, outcome, current_sha256, current_size, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        results,
    )
    conn.execute("INSERT INTO verification_run_ends (run_id, state, ended_at) VALUES (1, 'completed', '2026-11-30T10:06:00+00:00')")
    conn.execute("INSERT INTO verification_runs (scope, started_at) VALUES ('multi_file', '2026-12-01T09:00:00+00:00')")
    conn.executemany(
        "INSERT INTO verification_run_targets (run_id, file_id, baseline_id) VALUES (2, ?, ?)",
        [(f, b) for f, b in baseline_ids.items() if f % 20 == 0],
    )
    conn.execute("INSERT INTO verification_run_ends (run_id, state, ended_at) VALUES (2, 'cancelled', '2026-12-01T09:00:05+00:00')")
    conn.execute("COMMIT")
    conn.close()
    return {"registered": files, "with_baseline": len(baselined), "results": len(results)}


def best_of(repeats, fn):
    """(best, median) seconds over ``repeats`` runs of ``fn``, plus the last return value."""
    times, value = [], None
    for _ in range(repeats):
        started = time.perf_counter()
        value = fn()
        times.append(time.perf_counter() - started)
    return min(times), statistics.median(times), value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--files", type=int, default=100_000, help="registered files to create (default 100000)")
    parser.add_argument("--repeats", type=int, default=3, help="repeats per measurement (default 3)")
    parser.add_argument("--json", help="also write the results to this JSON file")
    parser.add_argument("--keep", action="store_true", help="keep the disposable database folder and print where it is")
    parser.add_argument("--use-db", help="reuse a database that an earlier --keep run seeded (skips the slow seeding)")
    args = parser.parse_args()

    if args.use_db:
        work = str(Path(args.use_db).resolve().parent.parent)  # <work>/data/hash_helper.db
    else:
        work = tempfile.mkdtemp(prefix="hh_bench_")
    os.environ["HASH_HELPER_DATA_DIR"] = os.path.join(work, "data")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    import PySide6
    from hash_helper.file_list import ATTEMPT, DEFINITIVE, NAME, PATH, REGISTERED, SIZE, RegisteredFileTable
    from hash_helper.storage import Store

    app = QApplication([])
    db_path = os.path.join(work, "data", "hash_helper.db")
    results: dict[str, object] = {}
    if args.use_db:
        conn = sqlite3.connect(db_path)
        counts = {
            "registered": conn.execute("SELECT count(*) FROM registered_files").fetchone()[0],
            "with_baseline": conn.execute("SELECT count(*) FROM baselines").fetchone()[0],
            "results": conn.execute("SELECT count(*) FROM verification_results").fetchone()[0],
        }
        conn.close()
        args.files = counts["registered"]
        results["seed_seconds"] = 0.0
    else:
        os.makedirs(os.path.dirname(db_path))
        t0 = time.perf_counter()
        counts = seed(db_path, args.files)
        results["seed_seconds"] = round(time.perf_counter() - t0, 2)
    store = Store.open(db_path)
    n = args.files
    rep = args.repeats

    base_mem = working_set_mib()
    b, m, records = best_of(rep, store.list_registered)
    results["db_list_registered"] = (b, m)
    b, m, history = best_of(rep, store.verification_overview)
    results["db_verification_overview"] = (b, m)

    table = RegisteredFileTable()
    table.resize(1200, 700)
    mem_before_load = working_set_mib()
    b, m, _ = best_of(1, lambda: table.load(records, history))
    results["model_first_load"] = (b, b)
    results["model_reload_in_place"] = best_of(rep, lambda: table.load(records, history))[:2]

    def render():
        table.show()
        app.processEvents()
        return table.grab()

    b, m, _ = best_of(1, render)
    results["first_render_show_and_grab"] = (b, b)
    results["repaint"] = best_of(rep, lambda: (table.viewport().repaint(), app.processEvents()))[:2]
    mem_after_load = working_set_mib()

    def measure_sort(column, order):
        """Time one sort (and the repaint after it). Each repeat starts from registration order."""
        times = []
        for _ in range(rep):
            table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)  # untimed: back to registration order
            app.processEvents()
            started = time.perf_counter()
            table.sortByColumn(column, order)
            app.processEvents()
            times.append(time.perf_counter() - started)
        return min(times), statistics.median(times)

    for column, label in ((NAME, "name"), (PATH, "path"), (SIZE, "size"), (REGISTERED, "registered"), (ATTEMPT, "attempt"), (DEFINITIVE, "definitive")):
        results[f"sort_{label}_asc"] = measure_sort(column, Qt.SortOrder.AscendingOrder)
    results["sort_name_desc"] = measure_sort(NAME, Qt.SortOrder.DescendingOrder)
    table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
    app.processEvents()

    def filtered(text, mask=0):
        table.set_filter(text, mask)
        app.processEvents()
        return table.rowCount()

    def measure_filter(text, mask=0, clear_after=False):
        """Time one filter change (and the repaint that follows). Each repeat starts from the other state."""
        times = []
        for _ in range(rep):
            if clear_after:
                filtered(text, mask)  # untimed: get into the filtered state first
                started = time.perf_counter()
                filtered("")
            else:
                filtered("")  # untimed: start from the unfiltered list
                started = time.perf_counter()
                filtered(text, mask)
            times.append(time.perf_counter() - started)
        return min(times), statistics.median(times)

    results["filter_text_one_word"] = measure_filter("track 0042")
    results["filter_text_matches_nothing"] = measure_filter("zzzz-no-such")
    results["filter_status_changed"] = measure_filter("", 1)
    results["filter_text_and_status"] = measure_filter("album 0001", 8)
    results["filter_cleared"] = measure_filter("track 0042", clear_after=True)
    results["rows_matching_one_word"] = filtered("track 0042")
    filtered("")

    table.selectAll()
    app.processEvents()
    results["select_all_then_selected_records"] = best_of(rep, lambda: len(table.selected_records()))[:2]
    block = [r.id for r in records[: n // 2]]  # one contiguous block of rows
    scattered = [r.id for r in records[::50]]  # 2% of the rows, one at a time
    results["select_ids_half_the_rows_as_a_block"] = best_of(rep, lambda: (table.select_ids(block), app.processEvents()))[:2]
    results["select_ids_2pct_scattered_rows"] = best_of(rep, lambda: (table.select_ids(scattered), app.processEvents()))[:2]
    table.select_ids(block)
    results["reload_with_half_selected_as_a_block"] = best_of(rep, lambda: table.load(records, history))[:2]
    table.select_ids(scattered)
    results["reload_with_2pct_scattered_selected"] = best_of(rep, lambda: table.load(records, history))[:2]
    results["selected_after_reload"] = table.selected_count()
    table.clearSelection()

    sample = records[: min(1000, n)]
    started = time.perf_counter()
    for record in sample:
        table.update_history(record.id, history.get(record.id))
    results["update_history_per_row_ms"] = round((time.perf_counter() - started) * 1000 / len(sample), 4)

    mem_end = working_set_mib()
    results["memory_mib"] = {
        "process_before_data": round(base_mem, 1),
        "after_records_loaded_from_db": round(mem_before_load, 1),
        "after_table_load_and_render": round(mem_after_load, 1),
        "after_everything": round(mem_end, 1),
        "table_cost_over_loaded_records": round(mem_after_load - mem_before_load, 1),
    }
    db_size = os.path.getsize(db_path) / (1024 * 1024)

    print(f"Hash-Helper registered-files benchmark: {n:,} synthetic registered files ({counts['with_baseline']:,} with a baseline, {counts['results']:,} stored results)")
    print(f"Environment: {platform.platform()} | Python {platform.python_version()} | PySide6 {PySide6.__version__} | "
          f"Qt platform: {app.platformName()} | CPUs: {os.cpu_count()} | {platform.processor()}")
    print(f"Disposable database: {db_size:.0f} MiB (seeded in {results['seed_seconds']} s); repeats per measurement: {rep}")
    print(f"{'measurement':<44}{'best (s)':>10}{'median (s)':>12}")
    for key, value in results.items():
        if isinstance(value, tuple):
            print(f"{key:<44}{value[0]:>10.3f}{value[1]:>12.3f}")
    print(f"rows matching the one-word search: {results['rows_matching_one_word']:,}; selected after the scattered reload: {results['selected_after_reload']:,}")
    print(f"update_history, one row at a time: {results['update_history_per_row_ms']} ms per row")
    print("memory (working set, MiB):", json.dumps(results["memory_mib"]))
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2), encoding="utf-8")
    store.close()
    table.deleteLater()
    if args.keep:
        print(f"Disposable database kept at: {db_path}  (reuse it with --use-db)")
    else:
        import shutil

        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
