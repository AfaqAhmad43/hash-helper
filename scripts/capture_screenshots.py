"""Capture screenshots of the running Hash-Helper window for visual review (light and dark, several sizes and scales).

SAFETY: everything shown is synthetic. A throw-away library of tiny generated files and a disposable database are
created in a temporary folder (the real application database is never opened), and only the application's own widgets
are rendered to images with ``QWidget.grab()``: no screen capture, no other window, no desktop is ever captured. The
windows are created with ``WA_DontShowOnScreen`` so they can be laid out at any size without appearing on screen. The
native Windows title bar is not part of a widget grab and is therefore not in the images.

    python scripts/capture_screenshots.py --out <folder outside the repository>
    python scripts/capture_screenshots.py --out shots --scale 1.5 --sizes 1040x820 --themes dark

Time is simulated too: the database stamps its rows and the screens work out relative ages ("3 days ago") from one fake
clock that the script moves forward between phases, so the gallery shows varied, reproducible ages whenever it is made.
(The clock of the capture process is patched from this script only; no application or storage source is changed.)

Display scaling is simulated for the whole process with Qt's own scale factor (Windows' Settings scaling cannot be changed
from a script).
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def parse() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--out", required=True, help="folder for the PNG files (created if needed)")
    p.add_argument("--themes", default="light,dark")
    p.add_argument("--sizes", default="1440x900,1040x820,820x600")
    p.add_argument("--scale", type=float, default=1.0, help="simulated display scaling, e.g. 1, 1.25, 1.5, 2")
    p.add_argument("--states", default="all", help="comma list, or 'all'")
    return p.parse_args()


ARGS = parse()
os.environ["QT_SCALE_FACTOR_ROUNDING_POLICY"] = "PassThrough"
if ARGS.scale != 1.0:
    os.environ["QT_SCALE_FACTOR"] = str(ARGS.scale)
os.environ.pop("QT_QPA_PLATFORM", None)
WORK = tempfile.mkdtemp(prefix="hh_shots_")
os.environ["HASH_HELPER_DATA_DIR"] = os.path.join(WORK, "data")

from PySide6.QtCore import QEvent, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QHoverEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from hash_helper import main_window, storage, timefmt  # noqa: E402
from hash_helper.hashing import HashingCancelled, HashingError, hash_file  # noqa: E402
from hash_helper.main_window import PAGE_DASHBOARD, PAGE_DISCOVERY, PAGE_FILES, PAGE_ACTIVITY, PAGE_BACKUP, PAGE_HISTORY, PAGE_SETTINGS, MainWindow  # noqa: E402
from hash_helper.storage import END_CANCELLED, Store  # noqa: E402
from hash_helper.ui.theme import ThemeManager, ThemeMode  # noqa: E402

class FakeClock:
    """One clock for the database's time stamps and for the screens' relative ages."""

    def __init__(self, start: datetime) -> None:
        self.moment = start

    def now(self) -> datetime:
        return self.moment

    def advance(self, **delta) -> None:
        self.moment += timedelta(**delta)


CLOCK = FakeClock(datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=4, hours=7))
storage._utc_now = lambda: CLOCK.now().isoformat(timespec="seconds")  # noqa: SLF001 (this script only)
timefmt.set_clock(CLOCK.now)

app = QApplication([])
theme = ThemeManager(app)
theme.install()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
SCALE = ("%g" % ARGS.scale)


def pump(ms: int = 0) -> None:
    end = time.monotonic() + ms / 1000
    while True:
        app.processEvents()
        if time.monotonic() >= end:
            break
        time.sleep(0.003)


def library() -> tuple[Store, dict[str, Path]]:
    """A synthetic library: several albums of tiny files, a few without baselines, some that will verify as changed/missing."""
    store = Store.open(os.path.join(WORK, "data", "hash_helper.db"))
    root = Path(WORK) / "Music"
    spec = {
        "Aurora Lane - Night Signals (2019)": [
            "01 - Intro.flac", "02 - A Considerably Longer Track Title That Keeps Going And Going.flac", "03 - Harbor Lights.flac",
            "04 - Kitchen Radio.flac", "05 - Skylight (live).flac", "06 - Outro.flac", "cover.jpg", "album.cue", "notes.txt",
        ],
        "Marlowe Quartet - Four Seasons": ["01 - Opening.flac", "02 - Allegro.flac", "03 - Adagio.flac", "booklet.pdf", "folder.jpg"],
        "Various - Compilation Vol. 2": ["Ünïcödé — 日本語のタイトル.flac", "07 - Interlude.flac", "08 - Reprise.flac"],
    }
    files: dict[str, Path] = {}
    n = 0
    for folder, names in spec.items():
        (root / folder).mkdir(parents=True, exist_ok=True)
        for name in names:
            n += 1
            path = root / folder / name
            path.write_bytes(bytes([n % 251]) * (400 + n * 37))
            files[name] = path
            if name in ("notes.txt", "06 - Outro.flac"):
                store.add_registration_without_baseline(path, path.stat().st_size)
            else:
                store.add_registration(hash_file(path))
    (root / "Marlowe Quartet - Four Seasons" / "folder.jpg").write_bytes(b"changed after registration")  # -> CHANGED
    files["02 - A Considerably Longer Track Title That Keeps Going And Going.flac"].write_bytes(b"edited")  # -> CHANGED
    os.remove(files["cover.jpg"])  # -> MISSING
    os.remove(files["booklet.pdf"])  # -> MISSING
    return store, files


class Gate:
    """Makes hashing of chosen files fail or wait, so that INACCESSIBLE and a running operation can be shown."""

    def __init__(self) -> None:
        self.block_on = None
        self.reached = threading.Event()
        self.release = threading.Event()

    def __call__(self, path, progress_callback=None, cancel_check=None, **kw):
        name = os.path.basename(str(path))
        if name == "05 - Skylight (live).flac":
            raise HashingError("Access is denied", "inaccessible")
        if self.block_on and name == self.block_on:
            self.reached.set()
            while not self.release.is_set():
                if cancel_check and cancel_check():
                    raise HashingCancelled()
                time.sleep(0.003)
        return hash_file(path, progress_callback=progress_callback, cancel_check=cancel_check, **kw)


def wait_idle(window: MainWindow, limit: float = 30.0) -> None:
    end = time.monotonic() + limit
    while window._verifier is not None or window._thread is not None:
        app.processEvents()
        if time.monotonic() > end:
            raise SystemExit("a run did not finish")
        time.sleep(0.003)
    pump(150)


def make_window(store, size: tuple[int, int], **kw) -> MainWindow:
    window = MainWindow(store=store, theme=theme, **kw)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    window.resize(*size)
    window.show()
    pump(150)
    return window


def save(window, name: str, mode: str, size: tuple[int, int]) -> None:
    pump(120)
    path = OUT / f"{mode}_{size[0]}x{size[1]}_{SCALE}x_{name}.png"
    window.grab().save(str(path))
    print("saved", path.name, flush=True)


def row_for(window, file_name: str) -> int:
    t = window._list
    return next(r for r in range(t.rowCount()) if t.cell_text(r, 0) == file_name)


def hover_row(window, row: int) -> None:
    t = window._list
    index = t.model().index(row, 0)
    pos = QPointF(t.visualRect(index).center())
    viewport = t.viewport()
    QApplication.sendEvent(viewport, QHoverEvent(QEvent.Type.HoverMove, pos, viewport.mapToGlobal(pos), QPointF(0, 0)))
    pump(80)


def capture_discovery_states(window: MainWindow, mode: str, size: tuple[int, int]) -> None:
    """The Folder discovery page in each of its states (the scan itself is real, or replaced by a controllable one)."""
    from hash_helper import discovery_view
    from hash_helper.discovery import DiscoveredFile, DiscoveryResult

    music = str(Path(WORK) / "Music")
    window._discovery_table.clearSelection()
    window.discover_folder(music)  # a real scan of the synthetic library, then ONE row selected
    end = time.monotonic() + 20
    while window._worker is not None and time.monotonic() < end:
        app.processEvents()
    pump(200)
    table = window._discovery_table
    table.selectRow(next(r for r in range(table.rowCount()) if table.cell_text(r, 5) == "Not registered"))
    save(window, "discovery_one_selected", mode, size)
    table.clearSelection()

    real = discovery_view.discover

    def slow(partial: bool):
        def run(root, include_hidden=False, cancel_check=None, progress_callback=None):
            result = DiscoveryResult(root=root, folders_scanned=3)
            if partial:
                result.files = [DiscoveredFile(f"track {i}.flac", os.path.join(root, f"track {i}.flac"), 1000 + i, "No restrictions reported")
                                for i in range(1, 6)]
            if progress_callback:
                progress_callback(len(result.files) or 42, 3, os.path.join(root, "Aurora Lane - Night Signals (2019)"))
            while not cancel_check():
                time.sleep(0.003)
            result.cancelled = True
            return result
        return run

    for name, partial in (("discovery_scanning", True),):
        discovery_view.discover = slow(partial)
        window.discover_folder(music)
        pump(250)
        save(window, name, mode, size)
        window._cancel_hashing()
        end = time.monotonic() + 10
        while window._worker is not None and time.monotonic() < end:
            app.processEvents()
        pump(150)
        save(window, "discovery_cancelled_partial", mode, size)
    discovery_view.discover = slow(False)
    window.discover_folder(music)
    pump(250)
    window._cancel_hashing()
    end = time.monotonic() + 10
    while window._worker is not None and time.monotonic() < end:
        app.processEvents()
    pump(150)
    save(window, "discovery_cancelled_empty", mode, size)
    discovery_view.discover = real
    empty = Path(WORK) / "EmptyFolder"
    empty.mkdir(exist_ok=True)
    window.discover_folder(str(empty))
    end = time.monotonic() + 10
    while window._worker is not None and time.monotonic() < end:
        app.processEvents()
    pump(150)
    save(window, "discovery_no_files", mode, size)
    window.discover_folder(str(Path(WORK) / "no such folder"))
    end = time.monotonic() + 10
    while window._worker is not None and time.monotonic() < end:
        app.processEvents()
    pump(150)
    save(window, "discovery_failed", mode, size)


def main() -> None:
    store, files = library()  # registered 4 days and 7 hours ago
    gate = Gate()
    main_window.hash_file = gate
    modes = [m for m in ARGS.themes.split(",") if m]
    sizes = [tuple(int(v) for v in s.split("x")) for s in ARGS.sizes.split(",")]
    wanted = None if ARGS.states == "all" else set(ARGS.states.split(","))

    def want(name: str) -> bool:
        return wanted is None or name in wanted

    CLOCK.advance(days=1, hours=2)
    probe = make_window(store, (1280, 820))
    probe._list_verify_all_button.click()  # a real Verify All: the history gets a completed run (and INACCESSIBLE, MISSING, CHANGED)
    wait_idle(probe)
    CLOCK.advance(days=2, hours=5)
    gate.block_on = "03 - Harbor Lights.flac"  # a second run that is cancelled midway
    gate.reached.clear()
    probe._list.select_ids([r.id for r in store.list_registered()[:6]])
    probe._list_verify_selected_button.click()
    end = time.monotonic() + 20
    while not gate.reached.is_set() and time.monotonic() < end:
        app.processEvents()
    probe._cancel_hashing()
    wait_idle(probe)
    gate.block_on = None
    CLOCK.advance(hours=21)
    first = store.list_registered()[0]
    run = store.begin_verification(first.id, first.baseline_sha256)  # a run that has no end record
    probe.close()
    CLOCK.advance(hours=3)  # "now": the open run started 3 hours ago, the cancelled one a day ago, the first Verify All 3 days ago

    for mode in modes:
        theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
        for size in sizes:
            w = make_window(store, size)
            if want("dashboard"):
                w._tabs.setCurrentIndex(PAGE_DASHBOARD)  # where the application opens
                w.refresh_list()
                pump(250)
                save(w, "dashboard_populated", mode, size)
            w._tabs.setCurrentIndex(PAGE_FILES)
            w.refresh_list()
            names = ["01 - Intro.flac", "03 - Harbor Lights.flac", "04 - Kitchen Radio.flac"]
            w._list.select_ids([store.get_by_path(files[n]).id for n in names])
            hover_row(w, row_for(w, "06 - Outro.flac"))
            if want("registered"):
                save(w, "registered", mode, size)
            w._list.clearSelection()
            if want("selected_one"):  # one file selected: what is stored about it (the dock is opened in a narrow window)
                w._list.select_ids([store.get_by_path(files["cover.jpg"]).id])
                w._panel.set_folded(False)
                pump(120)
                save(w, "selected_one", mode, size)
                w._list.select_ids([store.get_by_path(files["06 - Outro.flac"]).id])  # no baseline: Create Baseline is offered
                pump(120)
                save(w, "selected_nobaseline", mode, size)
                w._list.clearSelection()
            if want("review"):  # the single-file review in the same panel, after Calculate SHA-256
                w.select_path(str(files["01 - Intro.flac"]))
                w.calculate_hash()
                wait_idle(w)
                pump(150)
                save(w, "review", mode, size)
                w._panel.set_mode("selected")  # switching away and back keeps the review's content
                w._panel.set_mode("review")
                w._selected_path = None
                w._clear_result()
                w._update_buttons()
            if want("registered_search"):
                w._list_search.setText("aurora")
                w._apply_list_filter()
                save(w, "registered_search", mode, size)
            if want("registered_filter"):
                w._list_search.setText("")
                w._list_status_filter.setCurrentIndex(1)  # Last result: Changed
                save(w, "registered_filter_changed", mode, size)
            if want("registered_nomatch"):
                w._list_status_filter.setCurrentIndex(0)
                w._list_search.setText("no such file anywhere")
                w._apply_list_filter()
                save(w, "registered_nomatch", mode, size)
            w._list_search.setText("")
            w._list_status_filter.setCurrentIndex(0)
            w._apply_list_filter()
            w._list.clearSelection()
            if want("discovery"):
                w._tabs.setCurrentIndex(PAGE_DISCOVERY)
                save(w, "discovery_initial", mode, size)
                (Path(WORK) / "Music" / "new.txt").write_bytes(b"new")  # one file that is not registered yet
                w.discover_folder(str(Path(WORK) / "Music"))
                end = time.monotonic() + 20
                while w._worker is not None and time.monotonic() < end:
                    app.processEvents()
                pump(200)
                w.select_all_discovered()
                save(w, "discovery_scanned", mode, size)
                t = w._discovery_table
                for path, outcome in ((files["01 - Intro.flac"], "Registered with baseline"), (files["cover.jpg"], "Missing"),
                                      (files["07 - Interlude.flac"], "Changed during hashing"), (files["08 - Reprise.flac"], "Cancelled")):
                    t.set_batch_outcome(str(path), outcome)
                save(w, "discovery_batch_result", mode, size)
                if want("discovery_states"):
                    capture_discovery_states(w, mode, size)  # (new.txt is still there: one file is not registered yet)
                (Path(WORK) / "Music" / "new.txt").unlink(missing_ok=True)  # so the next theme or size scans the same files
            if want("history"):
                w._tabs.setCurrentIndex(PAGE_HISTORY)
                w._history_view.refresh()
                w._history_view._runs_table.selectRow(1)
                pump(150)
                save(w, "history", mode, size)
            if want("dialog") and size == sizes[0]:
                w._tabs.setCurrentIndex(PAGE_FILES)
                shot = {}

                def grab_modal():
                    dialog = app.activeModalWidget()
                    if dialog is not None:
                        shot["pixmap"] = dialog.grab()
                        dialog.reject()

                QTimer.singleShot(700, grab_modal)
                w._ask_authorization(
                    "Register 3 files and create baselines",
                    "Register 3 files, each with an initial SHA-256 baseline?",
                    "Each file will be read in full to calculate its SHA-256. Files are only read, never changed. A baseline is "
                    "never replaced or updated later. If a file cannot be read completely, nothing is recorded for it.",
                    "Register and Create Baselines",
                )
                if "pixmap" in shot:
                    shot["pixmap"].save(str(OUT / f"{mode}_dialog_authorization_{SCALE}x.png"))
                    print("saved dialog", mode, flush=True)
            w.close()

    if want("busy"):
        # A real Verify All writes to the (disposable) database, so it runs after every other state has been captured:
        # the light and dark images of the other states then show exactly the same data.
        size = sizes[1 if len(sizes) > 1 else 0]
        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            w = make_window(store, size)
            w._tabs.setCurrentIndex(PAGE_FILES)
            gate.block_on = "02 - Allegro.flac"
            gate.reached.clear()
            gate.release.clear()
            w._list_verify_all_button.click()
            end = time.monotonic() + 20
            while not gate.reached.is_set() and time.monotonic() < end:
                app.processEvents()
            pump(200)
            w._progress.setValue(42)
            save(w, "busy_disabled_controls", mode, size)
            w._cancel_hashing()
            wait_idle(w)
            gate.block_on = None
            w.close()

    if want("storage_problem"):
        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            w = make_window(None, (1280, 820), storage_problem="The database is locked by another program.")
            save(w, "storage_problem", mode, (1280, 820))
            w.close()
    if want("empty"):
        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            empty = Store.open(os.path.join(WORK, "empty.db"))
            w = make_window(empty, (1280, 820))
            for index, label in ((PAGE_DASHBOARD, "dashboard_empty"), (PAGE_FILES, "registered_empty"), (PAGE_DISCOVERY, "discovery_empty"), (PAGE_HISTORY, "history_empty")):
                w._tabs.setCurrentIndex(index)
                save(w, label, mode, (1280, 820))
            w.close()
            empty.close()
    if want("history_problems"):  # the two empty states that are not "nothing recorded yet"
        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            w = make_window(None, (1280, 820))
            w._tabs.setCurrentIndex(PAGE_HISTORY)
            save(w, "history_unavailable", mode, (1280, 820))
            w.close()
            bad = Store.open(os.path.join(WORK, "bad.db"))
            bad.list_verification_runs = lambda *a, **k: (_ for _ in ()).throw(storage.StorageError("The database is locked."))
            w = make_window(bad, (1280, 820))
            w._tabs.setCurrentIndex(PAGE_HISTORY)
            w._history_view.refresh()
            save(w, "history_failed", mode, (1280, 820))
            w.close()
            bad.close()
    if want("dashboard_scenarios"):  # a library nobody has verified yet, and one whose history cannot be read
        fresh_files = Path(WORK) / "Unverified"
        fresh_files.mkdir(exist_ok=True)
        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            fresh_store = Store.open(os.path.join(WORK, f"fresh_{mode}.db"))
            for i, name in enumerate(("Notes.txt", "Photo 001.jpg", "Photo 002.jpg", "Draft.docx")):
                path = fresh_files / f"{mode}_{name}"
                path.write_bytes(bytes([i + 1]) * 300)
                if i == 3:
                    fresh_store.add_registration_without_baseline(path, path.stat().st_size)
                else:
                    fresh_store.add_registration(hash_file(path))
            for size in sizes:
                w = make_window(fresh_store, size)
                w._tabs.setCurrentIndex(PAGE_DASHBOARD)
                pump(250)
                save(w, "dashboard_unverified", mode, size)
                w.close()
            fresh_store.close()
            broken = Store.open(os.path.join(WORK, f"fresh_{mode}.db"))
            broken.verification_overview = lambda *a, **k: (_ for _ in ()).throw(storage.StorageError("The database is locked."))
            w = make_window(broken, (1280, 820))
            w._tabs.setCurrentIndex(PAGE_DASHBOARD)
            pump(250)
            save(w, "dashboard_history_unreadable", mode, (1280, 820))
            w.close()
            broken.close()
    if want("activity"):  # populated (with problems), empty, could not be read, unavailable, and events missing from the log
        from hash_helper import activity as act

        for text, event, outcome, category in (
            ("Registration failed: the database was busy. Nothing was recorded.", act.EV_REGISTRATION_FAILED, act.OUTCOME_FAILED, act.CATEGORY_REGISTRATION),
            ("Baseline creation failed: it could not be confirmed whether the baseline was saved.", act.EV_BASELINE_FAILED, act.OUTCOME_NOT_CONFIRMED, act.CATEGORY_BASELINE),
            ("Batch cancelled. 42 registered, 3 skipped, 1 failed, 54 not processed (of 100).", act.EV_BATCH_FINISHED, act.OUTCOME_CANCELLED, act.CATEGORY_REGISTRATION),
            ("Registration failed: The file could not be read. Nothing was recorded.", act.EV_FILE_UNREADABLE, act.OUTCOME_FAILED, act.CATEGORY_ERROR),
        ):
            CLOCK.advance(minutes=7)
            store.record_activity(act.NewActivity(category, event, outcome, text, path=str(Path(WORK) / "Music" / "Harbor Lights.flac")))
        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            for size in sizes:
                w = make_window(store, size)
                w._tabs.setCurrentIndex(PAGE_ACTIVITY)
                pump(250)
                w._activity_view._table.selectRow(2)
                save(w, "activity_populated", mode, size)
                w.close()
            w = make_window(store, (1040, 820))
            w._activity_view.set_unrecorded(2)
            w._tabs.setCurrentIndex(PAGE_ACTIVITY)
            pump(250)
            run_row = next(i for i, e in enumerate(w._activity_view.entries()) if e.event == act.EV_RUN_COMPLETED)
            w._activity_view._table.selectRow(run_row)  # a run's end: the detail offers its history
            save(w, "activity_run_selected_unrecorded", mode, (1040, 820))
            w.close()
            empty = Store.open(os.path.join(WORK, f"activity_empty_{mode}.db"))
            w = make_window(empty, (1040, 820))
            w._tabs.setCurrentIndex(PAGE_ACTIVITY)
            pump(250)
            save(w, "activity_empty", mode, (1040, 820))
            w.close()
            empty.close()
            w = make_window(None, (1040, 820))
            w._tabs.setCurrentIndex(PAGE_ACTIVITY)
            save(w, "activity_unavailable", mode, (1040, 820))
            w.close()
            bad = Store.open(os.path.join(WORK, f"activity_bad_{mode}.db"))
            bad.list_activity = lambda *a, **k: (_ for _ in ()).throw(storage.StorageError("The database is locked."))
            w = make_window(bad, (1040, 820))
            w._tabs.setCurrentIndex(PAGE_ACTIVITY)
            pump(250)
            save(w, "activity_failed", mode, (1040, 820))
            w.close()
            bad.close()
    if want("backup"):  # backups and safety copies listed apart; valid, invalid, unrecognised; no destination; unavailable destination
        import sqlite3 as _sqlite3

        from hash_helper import backup as bk
        from hash_helper.settings import SettingsStore

        root = Path(WORK) / "backup-shots"
        dest, data = root / "Backups", root / "data"
        dest.mkdir(parents=True, exist_ok=True)
        data.mkdir(parents=True, exist_ok=True)
        safety = data / bk.SAFETY_FOLDER_NAME
        manual = []
        for days in (6, 3, 1):
            CLOCK.advance(days=1) if days == 6 else CLOCK.advance(days=2 if days == 3 else 1)
            manual.append(bk.create_backup(store._conn, dest, bk.KIND_MANUAL))
        damaged = Path(manual[1].path)
        raw = bytearray(damaged.read_bytes())
        raw[len(raw) // 2] ^= 0xFF
        damaged.write_bytes(bytes(raw))  # one backup was damaged after it was made: Validate will say so
        (dest / "HashHelper-backup-manual-20260101T000000Z-aaaaaaaa.sqlite").write_bytes(b"unfinished")
        (dest / "HashHelper-backup-manual-20260101T000000Z-bbbbbbbb.sqlite.manifest.json").write_bytes(b"{}")
        bad = "HashHelper-backup-manual-20260101T000000Z-cccccccc.sqlite"
        (dest / bad).write_bytes(b"x")
        (dest / (bad + ".manifest.json")).write_bytes(b"not a manifest")
        old = _sqlite3.connect(os.path.join(WORK, "old_schema.db"))
        Store.open(os.path.join(WORK, "old_schema.db")).close()
        old.execute("DROP TABLE IF EXISTS activity_log")
        old.execute("PRAGMA user_version = 4")
        old.commit()
        CLOCK.advance(hours=1)
        bk.make_safety_copy(old, safety)  # a real safety copy of an older (schema 4) database
        old.close()
        CLOCK.advance(days=1)
        bk.make_safety_copy(store._conn, safety)
        shots = SettingsStore(data / "settings.json", database_path=data / "hash_helper.db")
        shots.update(backup_destination=str(dest))  # (the theme is set per mode below)

        def open_page(size, settings, name, validate=None):
            w = make_window(store, size, settings_store=settings)
            w._tabs.setCurrentIndex(PAGE_BACKUP)
            view = w._backup_view
            while view.is_busy():
                app.processEvents()
                time.sleep(0.01)
            pump(150)
            if validate is not None:
                section, row = validate
                (view._backups if section == "dest" else view._safety).table.selectRow(row)
                view.validate_selected()
                while view.is_busy():
                    app.processEvents()
                    time.sleep(0.01)
            return w

        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            shots.update(theme=mode)
            for size in sizes:
                w = open_page(size, shots, "backup_populated", validate=("dest", 0))
                save(w, "backup_populated", mode, size)
                w.close()
            w = open_page((1040, 820), shots, "backup_invalid", validate=("dest", 1))
            save(w, "backup_invalid_selected", mode, (1040, 820))
            w.close()
            w = open_page((1040, 820), shots, "backup_safety", validate=("safety", 0))
            w._backup_view._safety.table.selectRow(1)
            w._backup_view.validate_selected()
            while w._backup_view.is_busy():
                app.processEvents()
                time.sleep(0.01)
            save(w, "backup_safety_older_schema", mode, (1040, 820))
            w.close()
            none = SettingsStore(data / f"none_{mode}.json", database_path=data / "hash_helper.db")
            none.update(theme=mode)
            w = open_page((1040, 820), none, "backup_none")
            save(w, "backup_no_destination", mode, (1040, 820))
            w.close()
            gone = SettingsStore(data / f"gone_{mode}.json", database_path=data / "hash_helper.db")
            gone.update(backup_destination=str(root / "Unplugged drive"), theme=mode)
            w = open_page((1040, 820), gone, "backup_gone")
            save(w, "backup_destination_unavailable", mode, (1040, 820))
            w.close()
    if want("restore"):  # the restore card in each state, the pre-restore list, and the restore preview dialog
        from hash_helper import backup as bk
        from hash_helper import restore as rs
        from hash_helper.restore_dialog import RestorePreviewDialog
        from hash_helper.settings import SettingsStore

        root = Path(WORK) / "restore-shots"
        dest, data = root / "Backups", root / "data"
        dest.mkdir(parents=True, exist_ok=True)
        data.mkdir(parents=True, exist_ok=True)
        CLOCK.advance(days=1)
        made = bk.create_backup(store._conn, dest, bk.KIND_MANUAL)
        CLOCK.advance(hours=2)
        pre = bk.make_pre_restore_backup(store._conn, data / bk.PRE_RESTORE_FOLDER_NAME)
        bk.make_safety_copy(store._conn, data / bk.SAFETY_FOLDER_NAME)
        manifest = bk.read_manifest(Path(made.manifest_path))
        manifest_sha = bk.file_sha256(Path(made.manifest_path))[0]
        now = storage._utc_now()

        def marker(state, **extra):
            return rs.Marker("0123456789abcdef", now, state, now, str(dest), Path(made.path).name, bk.KIND_MANUAL, manifest.sha256,
                             manifest.size, manifest.schema_version, manifest_sha, **extra)

        safety = dict(safety_file=Path(pre.path).name, safety_sha256=pre.sha256, old_live_sha256="a" * 64, old_live_size=1000)
        states = {
            "pending": (marker(rs.REQUESTED), None),
            "deferred": (marker(rs.REQUESTED), rs.RestoreOutcome(rs.OUT_DEFERRED, None, "0123456789abcdef", Path(made.path).name)),
            "applied": (marker(rs.APPLIED, **safety), rs.RestoreOutcome(rs.OUT_APPLIED_NOW, None, "0123456789abcdef", Path(made.path).name, Path(pre.path).name)),
            "found_applied": (marker(rs.APPLIED, **safety), rs.RestoreOutcome(rs.OUT_ALREADY_APPLIED, None, "0123456789abcdef", Path(made.path).name, Path(pre.path).name)),
            "not_applied": (marker(rs.NOT_APPLIED, outcome_code="sidecar_present"), None),
            "uncertain": (marker(rs.UNCERTAIN, outcome_code="live_matches_neither", **safety), None),
        }
        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            ss = SettingsStore(data / f"settings_{mode}.json", database_path=data / "hash_helper.db")
            ss.update(backup_destination=str(dest), theme=mode)
            for name, (mk, outcome) in states.items():
                rs.write_marker(data, mk)
                sizes_for = sizes if name in ("pending", "applied") else [(1040, 820)]
                for size in sizes_for:
                    w = make_window(store, size, settings_store=ss, startup_outcome=outcome)
                    w._tabs.setCurrentIndex(PAGE_BACKUP)
                    while w._backup_view.is_busy():
                        app.processEvents()
                        time.sleep(0.01)
                    pump(150)
                    save(w, f"restore_{name}", mode, size)
                    w.close()
            rs.remove_marker(data)
            labels = {bk.KIND_MANUAL: "Backup"}
            dialog = RestorePreviewDialog(
                backup_name=Path(made.path).name, kind_label="Backup", created_at=manifest.created_at,
                backup_schema=manifest.schema_version, current_schema=storage.SCHEMA_VERSION, app_version=manifest.app_version,
                size=manifest.size, backup=bk.summarize_backup(Path(made.path)), current=bk.record_summary(store._conn))
            dialog.confirm.setChecked(True)
            dialog.show()
            pump(150)
            path = OUT / f"{mode}_dialog_{SCALE}x_restore_preview.png"
            dialog.grab().save(str(path))
            print("saved", path.name, flush=True)
            dialog.close()
    if want("automatic"):  # the Backup page's automatic-backup status in each state (the start-up check really runs)
        from hash_helper import backup as bk
        from hash_helper import restore as rs
        from hash_helper.settings import SettingsStore

        root = Path(WORK) / "automatic-shots"
        data = root / "data"
        data.mkdir(parents=True, exist_ok=True)

        def automatic_window(settings, size, outcome=None):
            w = make_window(store, size, settings_store=settings, startup_outcome=outcome)
            w._tabs.setCurrentIndex(PAGE_BACKUP)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and not (w._auto_started and not w._busy() and w._backup_cancel is None):
                app.processEvents()
                time.sleep(0.01)
            while w._backup_view.is_busy():
                app.processEvents()
                time.sleep(0.01)
            pump(300)
            return w

        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            size = (1040, 820)
            folder = root / f"Backups-{mode}"
            folder.mkdir(exist_ok=True)
            for old in folder.iterdir():
                old.unlink()

            def settings_for(name, **changes):
                ss = SettingsStore(data / f"{name}_{mode}.json", database_path=data / "hash_helper.db")
                ss.update(theme=mode, **changes)
                return ss

            w = automatic_window(settings_for("off", backup_destination=str(folder)), size)
            save(w, "automatic_off", mode, size)
            w.close()
            w = automatic_window(settings_for("created", backup_destination=str(folder), auto_backup_enabled=True), size)
            save(w, "automatic_created", mode, size)
            w.close()
            w = automatic_window(settings_for("created", backup_destination=str(folder), auto_backup_enabled=True), size)
            save(w, "automatic_not_due", mode, size)  # the next start: one is already recent, so nothing is made
            w.close()
            w = automatic_window(
                settings_for("skipped", backup_destination=str(root / "Unplugged drive"), auto_backup_enabled=True), size)
            save(w, "automatic_skipped", mode, size)
            w.close()
            w = automatic_window(settings_for("nodest", auto_backup_enabled=True), size)
            save(w, "automatic_no_destination", mode, size)
            w.close()
            rs.write_marker(data, rs.Marker(
                "0123456789abcdef", storage._utc_now(), rs.REQUESTED, storage._utc_now(), str(folder),
                next(p.name for p in folder.iterdir() if p.name.endswith(".sqlite")), bk.KIND_AUTOMATIC, "a" * 64, 1, 7, "b" * 64))
            w = automatic_window(settings_for("pending", backup_destination=str(folder), auto_backup_enabled=True), size)
            save(w, "automatic_restore_pending", mode, size)
            w.close()
            rs.remove_marker(data)
    if want("retention"):  # the cleanup: the Backup page, the preview in each state, the results, and the Settings card
        import shutil

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
        from retention_support import make_backup, make_template, started_locks  # noqa: E402

        from hash_helper import backup as bk
        from hash_helper import restore as rs
        from hash_helper import retention as rt
        from hash_helper.cleanup_dialog import STATE_PLANNING, CleanupPreviewDialog
        from hash_helper.settings import SettingsStore

        root = Path(WORK) / "retention-shots"
        data = root / "data"
        data.mkdir(parents=True, exist_ok=True)
        template = make_template(root / "template")
        now_utc = datetime.now(timezone.utc)

        def fill(folder: Path, ages) -> None:
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
            for index, age in enumerate(ages):
                make_backup(folder, template, now_utc - timedelta(days=age), bk.KIND_AUTOMATIC if index % 3 == 0 else bk.KIND_MANUAL)

        def shot_dialog(dialog, name: str, mode: str) -> None:
            dialog.show()
            deadline = time.monotonic() + 30
            while dialog.state == STATE_PLANNING and time.monotonic() < deadline:
                pump(20)
            pump(250)
            path = OUT / f"{mode}_dialog_{SCALE}x_{name}.png"
            dialog.grab().save(str(path))
            print("saved", path.name, flush=True)

        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            size = (1040, 820)
            folder = root / f"Backups-{mode}"
            fill(folder, (2, 9, 20, 40, 75, 120, 150, 200, 260, 330, 400, 480))
            make_backup(folder, template, now_utc - timedelta(days=50), damage=True)
            ss = SettingsStore(data / f"retention_{mode}.json", database_path=data / "hash_helper.db")
            ss.update(theme=mode, backup_destination=str(folder), retention_keep_count=5, retention_keep_days=90)
            locks = started_locks(data)
            w = make_window(store, size, settings_store=ss, startup_locks=locks)
            w._tabs.setCurrentIndex(PAGE_BACKUP)
            while w._backup_view.is_busy():
                pump(10)
            pump(200)
            save(w, "retention_backup_page", mode, size)
            dialog = CleanupPreviewDialog(str(folder), 5, 90, data, parent=w)
            shot_dialog(dialog, "retention_preview", mode)
            dialog._confirm.setChecked(True)
            dialog._kept_toggle.setChecked(True)
            pump(200)
            path = OUT / f"{mode}_dialog_{SCALE}x_retention_confirmed.png"
            dialog.grab().save(str(path))
            print("saved", path.name, flush=True)
            dialog.reject()
            planner_gate = threading.Event()

            def slow(destination, keep, days, *, data_dir, cancel, progress):
                progress("Checking backups", 7, 13)
                planner_gate.wait(1.5)
                raise bk.BackupCancelled()

            dialog = CleanupPreviewDialog(str(folder), 5, 90, data, parent=w, planner=slow)
            dialog.show()
            pump(600)
            path = OUT / f"{mode}_dialog_{SCALE}x_retention_checking.png"
            dialog.grab().save(str(path))
            print("saved", path.name, flush=True)
            planner_gate.set()
            dialog.reject()
            # the cleanup itself, then what the page says
            w._run_cleanup_dialog = lambda d: (
                [pump(20) for _ in iter(lambda: d.state == STATE_PLANNING, False)], d._confirm.setChecked(True),
                d.delete_button.click(), True)[-1]
            w._on_cleanup_requested()
            deadline = time.monotonic() + 60
            while (w._cleanup_thread is not None or w._busy()) and time.monotonic() < deadline:
                pump(20)
            pump(300)
            save(w, "retention_result_completed", mode, size)
            stopped = rt.CleanupResult(
                rt.OUT_STOPPED, "in_use", "x", planned=4,
                deleted=[rt.DeletedBackup("a", bk.KIND_MANUAL, "2020-01-01T00:00:00+00:00", 81920, "posix")],
                not_deleted=["b", "c", "d"])
            w._backup_view.show_cleanup_result("error", "Cleanup stopped", rt.result_lines(stopped))
            save(w, "retention_result_stopped", mode, size)
            w._backup_view.show_cleanup_result("warning", "Cleanup did not run", rt.result_lines(rt.CleanupResult(rt.OUT_REFUSED, "another_running")))
            save(w, "retention_result_refused", mode, size)
            w._backup_view.hide_cleanup_result()
            w._tabs.setCurrentIndex(PAGE_SETTINGS)
            pump(200)
            w._settings_view._scroll.ensureWidgetVisible(w._settings_view.keep_days)
            pump(200)
            save(w, "retention_settings", mode, size)
            w.close()
            locks.close()
            fill(folder, (3, 20, 45))
            dialog = CleanupPreviewDialog(str(folder), 5, 90, data)
            shot_dialog(dialog, "retention_nothing", mode)
            dialog.reject()
            fill(folder, (2, 9, 20, 40, 75, 120, 150, 200))
            rs.write_marker(data, rs.Marker(
                "0123456789abcdef", storage._utc_now(), rs.REQUESTED, storage._utc_now(), str(folder),
                next(p.name for p in folder.iterdir() if p.name.endswith(".sqlite")), bk.KIND_MANUAL, "a" * 64, 1, 7, "b" * 64))
            dialog = CleanupPreviewDialog(str(folder), 5, 90, data)
            shot_dialog(dialog, "retention_refused", mode)
            dialog.reject()
            rs.remove_marker(data)
    if want("settings"):  # the Settings page: normal, with a damaged file, and with a change that could not be saved
        from hash_helper.settings import SettingsStore

        folder = Path(WORK) / "settings-data"
        folder.mkdir(exist_ok=True)
        for mode in modes:
            theme.set_mode(ThemeMode.LIGHT if mode == "light" else ThemeMode.DARK)
            good = SettingsStore(folder / f"settings_{mode}.json", database_path=folder / "hash-helper.db")
            good.update(include_hidden=True, start_page="files", theme=mode)
            for size in sizes:
                saved = SettingsStore(good.path, database_path=folder / "hash-helper.db")
                saved.load()  # read once, as at startup
                w = make_window(store, size, settings_store=saved)
                w._tabs.setCurrentIndex(PAGE_SETTINGS)
                save(w, "settings", mode, size)
                w.close()
            bad = folder / f"damaged_{mode}.json"
            bad.write_bytes(b"{this is not json")
            damaged = SettingsStore(bad, database_path=folder / "hash-helper.db")
            damaged.load()
            w = make_window(store, (1040, 820), settings_store=damaged)
            w._tabs.setCurrentIndex(PAGE_SETTINGS)
            save(w, "settings_damaged", mode, (1040, 820))
            w.close()
            blocked = SettingsStore(folder / "no-such-folder" / "blocked", database_path=folder / "hash-helper.db")
            blocked.path.parent.parent.joinpath("no-such-folder").write_text("a file where the folder should be")  # makes saving fail
            w = make_window(store, (1040, 820), settings_store=blocked)
            w._tabs.setCurrentIndex(PAGE_SETTINGS)
            w._settings_view.start_combo.setCurrentIndex(w._settings_view.start_combo.findData("files"))
            save(w, "settings_save_failed", mode, (1040, 820))
            w.close()
            blocked.path.parent.parent.joinpath("no-such-folder").unlink()
        theme.set_mode(ThemeMode.LIGHT)
    if want("theme_switch"):
        theme.set_mode(ThemeMode.LIGHT)
        w = make_window(store, (1280, 820))
        w._tabs.setCurrentIndex(PAGE_FILES)
        w._list.select_ids([store.get_by_path(files["03 - Harbor Lights.flac"]).id])
        save(w, "theme_switch_1_light", "live", (1280, 820))
        theme.set_mode(ThemeMode.DARK)  # the same open window, switched while it is showing
        save(w, "theme_switch_2_dark", "live", (1280, 820))
        theme.set_mode(ThemeMode.LIGHT)
        save(w, "theme_switch_3_back_to_light", "live", (1280, 820))
        w.close()
    store.close()
    theme.uninstall()
    print("done:", OUT)


main()
