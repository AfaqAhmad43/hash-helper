"""Tests for hash_helper.discovery. Synthetic folders in temp directories only."""

import builtins
import hashlib
import io
import os
import stat
import subprocess
from types import SimpleNamespace

import pytest

from hash_helper import discovery, hashing
from hash_helper.discovery import (
    SKIPPED_CIRCULAR,
    SKIPPED_DIRECTORY,
    SKIPPED_FILE,
    SKIPPED_GONE,
    SKIPPED_LINK,
    SKIPPED_NOT_ORDINARY,
    discover,
    is_hidden,
    is_redirection,
)

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows-specific behaviour")


def write(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def rel(result, root):
    return sorted(os.path.relpath(f.path, root) for f in result.files)


def snapshot(root):
    """Everything observable about a tree: names, sizes, modification times and contents."""
    out = {}
    for current, dirs, files in os.walk(root):
        for name in dirs + files:
            p = os.path.join(current, name)
            st = os.stat(p)
            out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns, open(p, "rb").read() if os.path.isfile(p) else None)
    return out


@pytest.fixture
def tree(tmp_path):
    """root/ with nested folders, assorted extensions, an extensionless file and an empty folder."""
    root = tmp_path / "root"
    write(root / "a.txt", b"a")
    write(root / "README", b"no extension")
    write(root / "song.FLAC", b"flac")
    write(root / "sub" / "b.mp3", b"bb")
    write(root / "sub" / "deeper" / "c.dat", b"ccc")
    write(root / "sub" / "deeper" / "deepest" / "d", b"d")
    write(root / "other" / "e.weird-ext", b"eeee")
    (root / "empty").mkdir()
    (root / "other" / "also_empty").mkdir()
    return root


def make_junction(link, target):
    out = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
    if out.returncode != 0:
        pytest.skip(f"cannot create a junction here: {out.stdout}{out.stderr}")


def remove_junction(link):
    os.rmdir(link)  # removes only the link, never the target


# -- recursive discovery ------------------------------------------------------------------------------


def test_discovers_all_files_recursively(tree):
    result = discover(tree)
    assert rel(result, tree.parent) == sorted(
        os.path.join("root", p) for p in [
            "a.txt", "README", "song.FLAC", os.path.join("sub", "b.mp3"),
            os.path.join("sub", "deeper", "c.dat"), os.path.join("sub", "deeper", "deepest", "d"),
            os.path.join("other", "e.weird-ext"),
        ])
    assert result.skipped == [] and not result.cancelled and result.error is None


def test_every_extension_and_extensionless_files_are_included(tree):
    names = {f.name for f in discover(tree).files}
    assert {"a.txt", "README", "song.FLAC", "b.mp3", "c.dat", "d", "e.weird-ext"} <= names


def test_metadata_is_collected(tree):
    by_name = {f.name: f for f in discover(tree).files}
    assert by_name["a.txt"].size == 1 and by_name["c.dat"].size == 3 and by_name["README"].size == 12
    assert by_name["a.txt"].path == str(tree / "a.txt") and os.path.isabs(by_name["a.txt"].path)
    assert by_name["a.txt"].details  # accessibility information is always present


def test_folders_are_counted_and_empty_folders_add_no_files(tree):
    result = discover(tree)
    assert result.folders_scanned == 7  # root, empty, other, also_empty, sub, deeper, deepest
    assert all(os.path.isfile(f.path) for f in result.files)


def test_empty_folder_gives_an_empty_result(tmp_path):
    (tmp_path / "nothing").mkdir()
    result = discover(tmp_path / "nothing")
    assert result.files == [] and result.skipped == [] and result.error is None and result.folders_scanned == 1


def test_order_is_stable_and_depth_first_alphabetical(tree):
    first = [f.path for f in discover(tree).files]
    assert first == [f.path for f in discover(tree).files]
    names = [f.name for f in discover(tree).files]
    # files of a folder first (case-insensitive), then its subfolders in alphabetical order
    assert names == ["a.txt", "README", "song.FLAC", "e.weird-ext", "b.mp3", "c.dat", "d"]


def test_unicode_and_spaced_names(tmp_path):
    write(tmp_path / "r" / "ünï cödé ✓" / "file with spaces.ext")
    assert [f.name for f in discover(tmp_path / "r").files] == ["file with spaces.ext"]


def test_every_result_is_inside_the_selected_folder(tree):
    root = os.path.abspath(tree)
    assert all(f.path.startswith(root + os.sep) for f in discover(tree).files)


# -- the selected folder itself --------------------------------------------------------------------------


def test_missing_folder(tmp_path):
    result = discover(tmp_path / "nope")
    assert result.files == [] and "not found" in result.error


def test_a_file_is_not_a_folder(tmp_path):
    f = write(tmp_path / "f.txt")
    assert "not a folder" in discover(f).error


@windows_only
def test_a_junction_cannot_be_the_selected_folder(tmp_path):
    real = write(tmp_path / "real" / "inside.txt").parent
    link = tmp_path / "link"
    make_junction(link, real)
    try:
        result = discover(link)
        assert result.files == [] and "junction" in result.error
    finally:
        remove_junction(link)


# -- hidden files ----------------------------------------------------------------------------------------------


def hide(path):
    if os.name == "nt":
        import ctypes

        assert ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x2)  # FILE_ATTRIBUTE_HIDDEN
    return path


def hidden_name():
    return "hidden.txt" if os.name == "nt" else ".hidden.txt"


def test_hidden_files_are_excluded_by_default_and_counted(tree):
    hide(write(tree / hidden_name()))
    result = discover(tree)
    assert hidden_name() not in {f.name for f in result.files}
    assert result.hidden_skipped == 1


def test_hidden_files_are_included_on_request(tree):
    hide(write(tree / hidden_name()))
    result = discover(tree, include_hidden=True)
    found = {f.name: f for f in result.files}
    assert hidden_name() in found and result.hidden_skipped == 0
    if os.name == "nt":
        assert "hidden" in found[hidden_name()].details


def test_a_hidden_folder_and_its_contents_are_excluded_by_default(tree):
    hidden_dir = tree / (".h" if os.name != "nt" else "hdir")
    write(hidden_dir / "inside.txt")
    hide(hidden_dir)
    assert "inside.txt" not in {f.name for f in discover(tree).files}
    assert discover(tree).hidden_skipped >= 1
    assert "inside.txt" in {f.name for f in discover(tree, include_hidden=True).files}


# -- links, junctions, reparse points ---------------------------------------------------------------------------


@windows_only
def test_a_junction_to_an_outside_folder_is_skipped_and_never_entered(tmp_path):
    root = tmp_path / "root"
    write(root / "mine.txt")
    outside = write(tmp_path / "outside" / "secret.txt").parent
    link = root / "linked"
    make_junction(link, outside)
    try:
        result = discover(root)
        assert [f.name for f in result.files] == ["mine.txt"]  # nothing from outside
        assert [(os.path.basename(s.path), s.outcome) for s in result.skipped] == [("linked", SKIPPED_LINK)]
        assert "0xA0000003" in result.skipped[0].details
    finally:
        remove_junction(link)


@windows_only
def test_a_circular_junction_cannot_cause_a_loop(tmp_path):
    root = tmp_path / "root"
    write(root / "sub" / "f.txt")
    loop = root / "sub" / "loop"
    make_junction(loop, root)  # points back at the folder being scanned
    try:
        result = discover(root)
        assert [f.name for f in result.files] == ["f.txt"]  # listed once, not endlessly
        assert [s.outcome for s in result.skipped] == [SKIPPED_LINK]
    finally:
        remove_junction(loop)


@windows_only
def test_a_junction_to_a_folder_inside_the_root_is_still_not_followed(tmp_path):
    root = tmp_path / "root"
    write(root / "real" / "once.txt")
    link = root / "alias"
    make_junction(link, root / "real")
    try:
        result = discover(root)
        assert [f.name for f in result.files] == ["once.txt"]  # the real folder only, never via the alias
        assert any(s.outcome == SKIPPED_LINK for s in result.skipped)
    finally:
        remove_junction(link)


def test_a_symbolic_link_is_skipped(tmp_path):
    root = tmp_path / "root"
    target = write(tmp_path / "elsewhere" / "t.txt")
    (root).mkdir()
    try:
        os.symlink(target.parent, root / "dirlink", target_is_directory=True)
        os.symlink(target, root / "filelink")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted here")
    write(root / "real.txt")
    result = discover(root)
    assert [f.name for f in result.files] == ["real.txt"]
    assert sorted(os.path.basename(s.path) for s in result.skipped) == ["dirlink", "filelink"]


class FakeEntry:
    """A scandir entry with controllable metadata, for cases a test machine cannot create for real."""

    def __init__(self, path, *, mode=stat.S_IFREG | 0o644, size=3, attributes=0, ino=0, symlink=False,
                 junction=False, stat_error=None, tag=0):
        self.path, self.name = path, os.path.basename(path)
        self._info = SimpleNamespace(st_mode=mode, st_size=size, st_file_attributes=attributes, st_ino=ino,
                                     st_dev=1, st_reparse_tag=tag)
        self._symlink, self._junction, self._error = symlink, junction, stat_error

    def stat(self, follow_symlinks=True):
        assert follow_symlinks is False, "discovery must never follow links"
        if self._error:
            raise self._error
        return self._info

    def is_symlink(self):
        return self._symlink

    def is_junction(self):
        return self._junction


class FakeScandir:
    def __init__(self, entries):
        self._entries = entries

    def __enter__(self):
        return iter(self._entries)

    def __exit__(self, *exc):
        return False


def patch_scandir(monkeypatch, listing, real_for=()):
    """listing maps a directory path -> entries (or an exception to raise)."""
    real = os.scandir

    def fake(path):
        if path in listing:
            value = listing[path]
            if isinstance(value, BaseException):
                raise value
            return FakeScandir(value)
        return real(path)

    monkeypatch.setattr(discovery.os, "scandir", fake)


def test_is_redirection_detects_symlinks_junctions_and_reparse_points():
    regular = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0)
    assert not is_redirection(regular)
    assert is_redirection(SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=0))  # POSIX-style link
    assert is_redirection(SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT))
    assert is_redirection(SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT))
    assert not is_redirection(SimpleNamespace(st_mode=stat.S_IFREG))  # no attributes at all (POSIX)


def test_entries_flagged_by_any_signal_are_never_followed(tmp_path, monkeypatch):
    root = str(tmp_path)
    flagged = [
        FakeEntry(os.path.join(root, "sym"), mode=stat.S_IFDIR, symlink=True),
        FakeEntry(os.path.join(root, "junc"), mode=stat.S_IFDIR, junction=True),
        FakeEntry(os.path.join(root, "reparse_dir"), mode=stat.S_IFDIR, attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT, tag=0xA000000C),
        FakeEntry(os.path.join(root, "cloud_file"), attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT, tag=0x9000601A),
        FakeEntry(os.path.join(root, "link_by_mode"), mode=stat.S_IFLNK),
        FakeEntry(os.path.join(root, "ok.txt")),
    ]
    patch_scandir(monkeypatch, {root: flagged})
    result = discover(root)
    assert [f.name for f in result.files] == ["ok.txt"]
    assert sorted(os.path.basename(s.path) for s in result.skipped if s.outcome == SKIPPED_LINK) == sorted(
        ["sym", "junc", "reparse_dir", "cloud_file", "link_by_mode"])
    assert result.folders_scanned == 1  # none of the flagged folders was entered


def test_a_non_ordinary_entry_is_reported(tmp_path, monkeypatch):
    root = str(tmp_path)
    patch_scandir(monkeypatch, {root: [FakeEntry(os.path.join(root, "pipe"), mode=stat.S_IFIFO)]})
    result = discover(root)
    assert result.files == [] and [s.outcome for s in result.skipped] == [SKIPPED_NOT_ORDINARY]


def test_a_folder_seen_twice_is_not_scanned_twice(tmp_path, monkeypatch):
    root = str(tmp_path)
    a, b = os.path.join(root, "a"), os.path.join(root, "b")
    patch_scandir(monkeypatch, {
        root: [FakeEntry(a, mode=stat.S_IFDIR, ino=500), FakeEntry(b, mode=stat.S_IFDIR, ino=500)],  # same identity
        a: [FakeEntry(os.path.join(a, "f.txt"))],
        b: [FakeEntry(os.path.join(b, "g.txt"))],
    })
    result = discover(root)
    assert [f.name for f in result.files] == ["f.txt"]
    assert [s.outcome for s in result.skipped] == [SKIPPED_CIRCULAR]


# -- errors -----------------------------------------------------------------------------------------------------------


def test_an_inaccessible_folder_is_reported_and_the_scan_continues(tree, monkeypatch):
    locked = str(tree / "sub")
    patch_scandir(monkeypatch, {locked: PermissionError(13, "Access is denied")})
    result = discover(tree)
    assert [(os.path.basename(s.path), s.outcome) for s in result.skipped] == [("sub", SKIPPED_DIRECTORY)]
    assert "Access is denied" in result.skipped[0].details
    names = {f.name for f in result.files}
    assert {"a.txt", "README", "e.weird-ext"} <= names  # unrelated folders were still scanned
    assert not names & {"b.mp3", "c.dat", "d"}  # only the locked subtree is missing


@windows_only
def test_a_really_inaccessible_folder_is_reported(tmp_path):
    root = tmp_path / "root"
    write(root / "ok.txt")
    locked = root / "locked"
    write(locked / "hidden_from_us.txt")
    user = os.environ.get("USERNAME", "")
    denied = subprocess.run(["icacls", str(locked), "/deny", f"{user}:(OI)(CI)(RX)"], capture_output=True)
    if denied.returncode != 0:
        pytest.skip("cannot change permissions here")
    try:
        result = discover(root)
        assert [f.name for f in result.files] == ["ok.txt"]
        assert [s.outcome for s in result.skipped] == [SKIPPED_DIRECTORY]
    finally:
        subprocess.run(["icacls", str(locked), "/remove:d", user], capture_output=True)


def test_a_folder_that_disappears_is_reported(tree, monkeypatch):
    patch_scandir(monkeypatch, {str(tree / "other"): FileNotFoundError(2, "gone")})
    result = discover(tree)
    assert [s.outcome for s in result.skipped] == [SKIPPED_GONE]
    assert "a.txt" in {f.name for f in result.files}


def test_files_that_disappear_or_cannot_be_inspected_do_not_stop_the_scan(tmp_path, monkeypatch):
    root = str(tmp_path)
    entries = [
        FakeEntry(os.path.join(root, "gone.txt"), stat_error=FileNotFoundError(2, "gone")),
        FakeEntry(os.path.join(root, "denied.txt"), stat_error=PermissionError(13, "Access is denied")),
        FakeEntry(os.path.join(root, "weird.txt"), stat_error=OSError(5, "Input/output error")),
        FakeEntry(os.path.join(root, "fine.txt")),
    ]
    patch_scandir(monkeypatch, {root: entries})
    result = discover(root)
    assert [f.name for f in result.files] == ["fine.txt"]
    assert {os.path.basename(s.path): s.outcome for s in result.skipped} == {
        "gone.txt": SKIPPED_GONE, "denied.txt": SKIPPED_FILE, "weird.txt": SKIPPED_FILE}
    assert "Access is denied" in next(s for s in result.skipped if s.path.endswith("denied.txt")).details


def test_an_unreadable_listing_midway_is_reported(tmp_path, monkeypatch):
    root = str(tmp_path)

    class Broken:
        def __enter__(self):
            raise OSError(5, "Input/output error")

        def __exit__(self, *exc):
            return False

    real = os.scandir
    monkeypatch.setattr(discovery.os, "scandir", lambda p: Broken() if p == root else real(p))
    result = discover(root)
    assert [s.outcome for s in result.skipped] == [SKIPPED_DIRECTORY] and result.files == []


# -- cancellation and progress ---------------------------------------------------------------------------------


def test_cancelling_before_the_scan_finds_nothing(tree):
    result = discover(tree, cancel_check=lambda: True)
    assert result.cancelled and result.files == []


def test_cancelling_midway_returns_what_was_found_so_far(tree):
    calls = {"n": 0}

    def cancel_after_a_few():
        calls["n"] += 1
        return calls["n"] > 4

    result = discover(tree, cancel_check=cancel_after_a_few)
    assert result.cancelled
    assert 0 < len(result.files) < 7  # partial, and clearly flagged as such


def test_progress_is_reported_with_final_totals(tree):
    seen = []
    result = discover(tree, progress_callback=lambda files, folders, current: seen.append((files, folders, current)))
    assert seen and seen[-1][:2] == (len(result.files), result.folders_scanned)


# -- read-only, no contents, no writes ----------------------------------------------------------------------------


def test_discovery_never_reads_file_contents(tree, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("discovery must not open or hash files")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(io, "open", forbidden)
    monkeypatch.setattr(os, "open", forbidden)
    monkeypatch.setattr(hashlib, "sha256", forbidden)
    monkeypatch.setattr(hashing, "hash_file", forbidden)
    result = discover(tree)  # would raise if anything tried to read a file
    assert len(result.files) == 7


def test_discovery_never_modifies_anything(tree):
    before = snapshot(tree)
    listing = sorted(os.listdir(tree.parent))
    discover(tree)
    discover(tree, include_hidden=True)
    assert snapshot(tree) == before and sorted(os.listdir(tree.parent)) == listing


def test_discovery_has_no_database_dependency():
    assert not hasattr(discovery, "Store") and not hasattr(discovery, "sqlite3")


def test_is_hidden_rules():
    assert is_hidden(".x", SimpleNamespace()) is True  # no attributes: a leading dot
    assert is_hidden("x", SimpleNamespace()) is False
    assert is_hidden("x", SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_HIDDEN)) is True
    assert is_hidden(".dotfile_on_windows", SimpleNamespace(st_file_attributes=0)) is False  # dotfiles are ordinary on Windows


def test_junctions_are_still_caught_when_the_entry_has_no_is_junction_method(tmp_path, monkeypatch):
    """Older Python versions have no DirEntry.is_junction(): the file attributes must suffice."""
    class OldStyleEntry(FakeEntry):
        is_junction = None  # makes getattr(entry, "is_junction") return None, as if the method did not exist

    root = str(tmp_path)
    entries = [
        OldStyleEntry(os.path.join(root, "junction"), mode=stat.S_IFDIR, attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT, tag=0xA0000003),
        OldStyleEntry(os.path.join(root, "ok.txt")),
    ]
    patch_scandir(monkeypatch, {root: entries})
    result = discover(root)
    assert [f.name for f in result.files] == ["ok.txt"]
    assert [(os.path.basename(s.path), s.outcome) for s in result.skipped] == [("junction", SKIPPED_LINK)]
