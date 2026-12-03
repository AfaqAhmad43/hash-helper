"""Retention (U10c-2): which backups a cleanup may delete, and how the deletion is made safe.

Synthetic backups, disposable folders and temporary directories only. Nothing here touches a real backup or a music library."""

import ctypes
import os
import subprocess
import threading
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from retention_support import (
    NOW, ago, backup_names, digest, finished_marker, make_backup, make_env, make_template, names, started_locks)
from hash_helper import backup, restore, retention, winfile
from hash_helper.locking import StartupLocks
from hash_helper.restore import HardStop
from hash_helper.retention import (
    KEPT_COUNT, KEPT_FUTURE, KEPT_INVALID, KEPT_NEWEST, KEPT_REFERENCED, KEPT_YOUNG, OUT_CANCELLED, OUT_COMPLETED, OUT_REFUSED,
    OUT_STOPPED, run_cleanup)
from hash_helper.settings import Settings, parse_settings

M, A = backup.KIND_MANUAL, backup.KIND_AUTOMATIC


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return make_template(tmp_path_factory.mktemp("template"))


@pytest.fixture
def env(tmp_path, template):
    return make_env(tmp_path, template)


@pytest.fixture
def locks(env):
    held = started_locks(env.data)
    yield held
    held.close()


def plan(env, keep=10, days=90, **kw):
    return retention.preview(env.dest, keep, days, data_dir=env.data, now=NOW, **kw)


def eligible(env, keep=10, days=90):
    return {item.name for item in plan(env, keep, days).eligible}


def reasons(p):
    return {k.name: k.reason for k in p.kept}


def clean(env, locks, keep=10, days=90, confirmed=None, **kw):
    if confirmed is None:
        confirmed = [item.name for item in plan(env, keep, days).eligible]
    return run_cleanup(env.dest, keep, days, confirmed, data_dir=env.data, locks=locks, now=NOW, **kw)


def old_set(env, count, start=100, kind=M):
    """``count`` valid backups, the newest ``start`` days old and each one a day older than the one before."""
    return [make_backup(env.dest, env.template, ago(start + i), kind) for i in range(count)]


# -- the settings --------------------------------------------------------------------------------------------------------------------


def test_the_retention_settings_default_to_ten_backups_and_ninety_days_and_have_no_switch():
    settings = Settings()
    assert (settings.retention_keep_count, settings.retention_keep_days) == (10, 90)
    assert not any("enabled" in key for key in settings.to_json() if key.startswith("retention"))


@pytest.mark.parametrize("key,low,high", [("retention_keep_count", 1, 1000), ("retention_keep_days", 1, 3650)])
def test_the_retention_bounds_are_enforced_and_a_stored_odd_value_is_kept(key, low, high):
    for value in (low, 7, high):
        assert getattr(parse_settings({key: value}), key) == value
    default = getattr(Settings(), key)
    for bad in (low - 1, high + 1, 0, -5, True, 2.5, "10", None):
        assert getattr(parse_settings({key: bad}), key) == default


# -- the rule: exactly what is eligible ----------------------------------------------------------------------------------------------


def test_exactly_ten_valid_old_backups_delete_nothing_and_eleven_delete_the_oldest(env):
    made = old_set(env, 10)
    assert eligible(env) == set()
    assert reasons(plan(env))[made[0]] == KEPT_NEWEST
    made.append(make_backup(env.dest, env.template, ago(110)))
    assert eligible(env) == {made[-1]}


def test_the_age_limit_is_strict_89_90_and_91_days(env):
    newest = make_backup(env.dest, env.template, ago(1))
    d89 = make_backup(env.dest, env.template, ago(89))
    d90 = make_backup(env.dest, env.template, ago(90))
    d90_plus = make_backup(env.dest, env.template, NOW - timedelta(days=90, seconds=1))
    d91 = make_backup(env.dest, env.template, ago(91))
    got = plan(env, keep=1, days=90)
    assert {i.name for i in got.eligible} == {d90_plus, d91}
    assert reasons(got)[d89] == KEPT_YOUNG and reasons(got)[d90] == KEPT_YOUNG and reasons(got)[newest] == KEPT_NEWEST


def test_every_valid_backup_younger_than_the_age_limit_is_kept_even_beyond_the_count(env):
    young = [make_backup(env.dest, env.template, ago(1 + i)) for i in range(15)]
    old = make_backup(env.dest, env.template, ago(200))
    got = plan(env, keep=3, days=90)
    assert {i.name for i in got.eligible} == {old}
    assert all(reasons(got)[n] in (KEPT_NEWEST, KEPT_COUNT, KEPT_YOUNG) for n in young)


def test_the_newest_valid_backup_is_always_kept_even_when_it_is_ancient(env):
    only = make_backup(env.dest, env.template, ago(2000))
    got = plan(env, keep=1, days=30)
    assert got.eligible == [] and reasons(got) == {only: KEPT_NEWEST}
    older = make_backup(env.dest, env.template, ago(2100))
    assert {i.name for i in plan(env, keep=1, days=30).eligible} == {older}


def test_manual_and_automatic_backups_are_ranked_together_and_the_newest_automatic_may_be_deleted(env):
    newest = make_backup(env.dest, env.template, ago(100), M)
    auto_new = make_backup(env.dest, env.template, ago(101), A)
    manual_old = make_backup(env.dest, env.template, ago(102), M)
    auto_old = make_backup(env.dest, env.template, ago(103), A)
    got = plan(env, keep=2, days=30)
    assert {i.name for i in got.eligible} == {manual_old, auto_old}
    assert {i.kind for i in got.eligible} == {M, A}
    # the only automatic backups left are older than the interval would like: deleting is allowed to make one due
    everything_automatic = [make_backup(env.dest, env.template, ago(300 + i), A) for i in range(3)]
    assert {i.name for i in plan(env, keep=1, days=30).eligible} >= set(everything_automatic)
    assert newest and auto_new


def test_equal_creation_times_are_ranked_by_name(env):
    low = make_backup(env.dest, env.template, ago(100), token="00000001")
    high = make_backup(env.dest, env.template, ago(100), token="ffffffff")
    got = plan(env, keep=1, days=30)
    assert {i.name for i in got.eligible} == {low}
    assert reasons(got)[high] == KEPT_NEWEST


def test_an_invalid_backup_is_never_deleted_and_takes_no_slot(env):
    good = old_set(env, 3)
    broken = make_backup(env.dest, env.template, ago(50), damage=True)  # newer than all of them, but not valid
    got = plan(env, keep=2, days=30)
    assert {i.name for i in got.eligible} == {good[2]}  # the invalid one did not push a valid one out of the protected two
    assert reasons(got)[broken] == KEPT_INVALID
    assert next(k for k in got.kept if k.name == broken).detail


def test_a_future_dated_backup_counts_as_recent(env):
    future = make_backup(env.dest, env.template, NOW + timedelta(days=30))
    future2 = make_backup(env.dest, env.template, NOW + timedelta(days=20))
    old = make_backup(env.dest, env.template, ago(400))
    got = plan(env, keep=1, days=30)
    assert {i.name for i in got.eligible} == {old}
    assert reasons(got)[future] == KEPT_NEWEST and reasons(got)[future2] == KEPT_FUTURE


def test_a_backup_a_restore_request_refers_to_is_kept(env):
    made = old_set(env, 4)
    finished_marker(env, made[3])
    got = plan(env, keep=1, days=30)
    assert {i.name for i in got.eligible} == {made[1], made[2]}
    assert reasons(got)[made[3]] == KEPT_REFERENCED


def test_the_age_is_reported_in_whole_days(env):
    old_set(env, 2, start=100)
    got = plan(env, keep=1, days=30)
    assert [i.age_days for i in got.eligible] == [101]


# -- refusals: the whole cleanup, never a partial one ---------------------------------------------------------------------------------


@pytest.mark.parametrize("state", [restore.REQUESTED, restore.SAFETY_DONE, restore.STAGED])
def test_a_pending_restore_refuses_the_entire_cleanup(env, locks, state):
    made = old_set(env, 13)
    finished_marker(env, made[0], state)
    assert plan(env).refusal == "restore_pending"
    result = clean(env, locks, confirmed=made[10:])
    assert (result.outcome, result.code) == (OUT_REFUSED, "restore_pending") and result.deleted == []
    assert backup_names(env.dest) == set(made)


def test_an_uncertain_restore_and_an_unreadable_marker_refuse_the_cleanup(env, locks):
    made = old_set(env, 12)
    finished_marker(env, made[0], restore.UNCERTAIN)
    assert clean(env, locks, confirmed=[made[11]]).code == "restore_uncertain"
    restore.marker_path(env.data).write_bytes(b"{ not json")
    assert plan(env).refusal == "marker_unreadable"
    assert clean(env, locks, confirmed=[made[11]]).code == "marker_unreadable"
    assert backup_names(env.dest) == set(made)


@pytest.mark.parametrize("state", [restore.APPLIED, restore.NOT_APPLIED])
def test_a_finished_restore_does_not_refuse_the_cleanup_but_its_backup_stays(env, locks, state):
    made = old_set(env, 13)
    finished_marker(env, made[12], state)
    result = clean(env, locks, keep=10, days=30)
    assert result.outcome == OUT_COMPLETED
    assert made[12] in backup_names(env.dest) and {d.name for d in result.deleted} == set(made[10:12])


def test_no_destination_and_a_missing_destination_are_refused(env, locks):
    assert retention.preview(None, 10, 90, data_dir=env.data, now=NOW).refusal == "no_destination"
    missing = env.tmp / "gone"
    assert retention.preview(missing, 10, 90, data_dir=env.data, now=NOW).refusal == "destination_unavailable"
    assert run_cleanup(missing, 10, 90, [], data_dir=env.data, locks=locks, now=NOW).code == "destination_unavailable"
    assert locks.holds() == {"gate": None, "presence": "shared"}


def test_more_candidates_than_the_limit_are_refused_not_attempted(env, locks, monkeypatch):
    old_set(env, 4)
    monkeypatch.setattr(retention, "MAX_CANDIDATES", 3)
    assert plan(env).refusal == "too_many"
    assert clean(env, locks, confirmed=["x"]).code == "too_many"


# -- scope: only manual and automatic backups in the destination -------------------------------------------------------------------------


def test_nothing_outside_the_backups_of_the_destination_is_ever_touched(env, locks):
    made = old_set(env, 13)
    before = digest(env.dest)
    other = env.tmp / "elsewhere"
    other.mkdir()
    foreign = [make_backup(other, env.template, ago(500 + i)) for i in range(12)]
    safety, pre_restore = env.data / backup.SAFETY_FOLDER_NAME, env.data / backup.PRE_RESTORE_FOLDER_NAME
    for folder, kind in ((safety, backup.KIND_PRE_MIGRATION), (pre_restore, backup.KIND_PRE_RESTORE)):
        folder.mkdir()
        for i in range(12):
            make_backup(folder, env.template, ago(900 + i), kind)
    sub = env.dest / "nested"
    sub.mkdir()
    nested = make_backup(sub, env.template, ago(800))
    (env.dest / "notes.txt").write_text("keep me")
    (env.dest / "HashHelper-backup-manual-20200101T000000Z-deadbeef.sqlite").write_bytes(b"incomplete: no manifest")
    (env.dest / "HashHelper-backup-manual-20200101T000000Z-deadbeef.sqlite.partial").write_bytes(b"partial")
    (env.dest / "HashHelper-backup-manual-20190101T000000Z-cafef00d.sqlite.manifest.json").write_bytes(b"{}")
    (env.dest / "HashHelper-backup-manual-20190101T000000Z-12345678.sqlite.manifest.json.partial").write_bytes(b"{")
    (env.dest / "HashHelper-backup-premigration-20190101T000000Z-abababab.sqlite").write_bytes(b"x")
    guarded = {p: digest(p) for p in (other, safety, pre_restore, sub)}
    others_before = {n: v for n, v in digest(env.dest).items() if n not in set(made) | {backup.manifest_name(m) for m in made}}
    result = clean(env, locks, keep=10, days=30)
    assert result.outcome == OUT_COMPLETED and {d.name for d in result.deleted} == set(made[10:])
    assert {p: digest(p) for p in guarded} == guarded
    assert {n: v for n, v in digest(env.dest).items() if n in others_before} == others_before
    assert foreign and nested and before


# -- the cleanup itself ---------------------------------------------------------------------------------------------------------------------


def test_a_confirmed_cleanup_deletes_exactly_the_planned_backups_manifest_first_and_nothing_else(env, locks):
    made = old_set(env, 14)
    order, seen = [], {}

    def hook(point):
        order.append(point)
        if point.startswith("manifest_deleted:"):
            name = point.split(":", 1)[1]
            seen[name] = ((env.dest / name).exists(), (env.dest / backup.manifest_name(name)).exists())

    gone = []
    result = clean(env, locks, keep=10, days=30, hook=hook, on_deleted=gone.append)
    expected = set(made[10:])
    assert result.outcome == OUT_COMPLETED and result.planned == 4 and result.not_deleted == [] and result.orphan is None
    assert {d.name for d in result.deleted} == expected and [d.name for d in gone] == [d.name for d in result.deleted]
    assert seen == {n: (True, False) for n in expected}  # the manifest was already gone while the backup file still existed
    assert [d.name for d in result.deleted] == list(reversed(made[10:]))  # oldest first
    assert backup_names(env.dest) == set(made[:10])
    assert not [n for n in names(env.dest) if n.endswith(".manifest.json") and n[:-len(".manifest.json")] in expected]
    assert all(d.method in ("posix", "classic") and d.size == env.template.manifest.size for d in result.deleted)
    assert locks.holds() == {"gate": None, "presence": "shared"}
    for name in made[:10]:
        assert backup.validate_backup(env.dest / name, backup.DESTINATION_KINDS).valid


def test_the_preview_is_read_only_and_deletes_nothing(env):
    made = old_set(env, 14)
    before = digest(env.dest)
    got = plan(env, keep=10, days=30)
    assert len(got.eligible) == 4 and digest(env.dest) == before and backup_names(env.dest) == set(made)
    assert all(item.backup_identity is None for item in got.eligible)  # advisory: nothing pinned, nothing recorded


def test_only_confirmed_and_still_eligible_backups_are_deleted(env, locks):
    made = old_set(env, 14)
    result = clean(env, locks, keep=10, days=30, confirmed=[made[13], made[0], "HashHelper-backup-manual-20200101T000000Z-00000000.sqlite"])
    assert {d.name for d in result.deleted} == {made[13]}  # the newest was never eligible; the unknown name was ignored
    assert result.dropped == 2
    assert backup_names(env.dest) == set(made) - {made[13]}


def test_a_crash_between_the_two_deletions_leaves_an_inert_orphan_that_is_never_found_again(env, locks):
    made = old_set(env, 12)

    def hook(point):
        if point == f"manifest_deleted:{made[11]}":
            raise HardStop(point)

    with pytest.raises(HardStop):
        clean(env, locks, keep=10, days=30, hook=hook)
    assert (env.dest / made[11]).exists() and not (env.dest / backup.manifest_name(made[11])).exists()
    scan = backup.scan_folder(env.dest, backup.DESTINATION_KINDS)
    assert made[11] not in {e.name for e in scan.backups}
    assert next(e for e in scan.others if e.name == made[11]).state == backup.STATE_INCOMPLETE
    assert not backup.validate_backup(env.dest / made[11], backup.DESTINATION_KINDS).valid
    assert locks.holds() == {"gate": None, "presence": "shared"}
    again = clean(env, locks, keep=10, days=30)
    assert [d.name for d in again.deleted] == [made[10]]  # the one the crashed run never reached
    assert (env.dest / made[11]).exists()  # the orphan is never rediscovered as valid and never deleted later
    assert clean(env, locks, keep=10, days=30).deleted == [] and (env.dest / made[11]).exists()


def test_it_stops_on_the_first_error_and_reports_exactly_what_was_and_was_not_deleted(env, locks, monkeypatch):
    monkeypatch.setattr(retention, "PIN_WAIT_SECONDS", 0.001)
    made = old_set(env, 14)  # eligible, oldest first: made[13], made[12], made[11], made[10]
    holder = {}

    def hook(point):
        if point == f"planning_pins_closed:{made[12]}":
            holder["f"] = open(env.dest / made[12], "r+b")  # another program has it open for writing

    try:
        result = clean(env, locks, keep=10, days=30, hook=hook)
    finally:
        holder["f"].close()
    assert result.outcome == OUT_STOPPED and (result.code, result.name) == ("in_use", made[12])
    assert [d.name for d in result.deleted] == [made[13]]
    assert result.not_deleted == [made[12], made[11], made[10]] and result.orphan is None
    assert backup_names(env.dest) == set(made) - {made[13]}
    assert all((env.dest / backup.manifest_name(n)).exists() for n in made[:13])
    assert locks.holds() == {"gate": None, "presence": "shared"}
    text = " ".join(retention.result_lines(result))
    assert "stopped" in text and "1 backup was deleted" in text and "3 confirmed backups were not deleted" in text


def test_a_backup_replaced_between_planning_and_deletion_is_not_deleted(env, locks):
    made = old_set(env, 12)
    target = made[11]

    def hook(point):
        if point == f"planning_pins_closed:{target}":
            data = (env.dest / target).read_bytes()
            os.remove(env.dest / target)
            (env.dest / target).write_bytes(data)  # identical bytes, but a different file

    result = clean(env, locks, keep=10, days=30, hook=hook)
    assert (result.outcome, result.code, result.name) == (OUT_STOPPED, "changed", target) and result.deleted == []
    assert (env.dest / target).exists() and (env.dest / backup.manifest_name(target)).exists()


@pytest.mark.parametrize("which", ["backup", "manifest"])
def test_a_file_modified_between_planning_and_deletion_is_not_deleted(env, locks, which):
    made = old_set(env, 11)
    target = made[10]
    path = env.dest / (target if which == "backup" else backup.manifest_name(target))

    def hook(point):
        if point == f"planning_pins_closed:{target}":
            with open(path, "ab") as handle:
                handle.write(b" ")

    result = clean(env, locks, keep=10, days=30, hook=hook)
    assert (result.outcome, result.code) == (OUT_STOPPED, "changed") and result.deleted == []
    assert (env.dest / target).exists() and (env.dest / backup.manifest_name(target)).exists()


def test_pinned_files_cannot_be_changed_removed_renamed_or_replaced_while_a_cleanup_runs(env, locks):
    made = old_set(env, 12)
    seen = {}

    def hook(point):
        if point != "planned":
            return
        for name in (made[0], backup.manifest_name(made[0]), made[11]):  # a protected and an eligible file
            path = env.dest / name
            for label, attempt in (
                ("remove", lambda: os.remove(path)), ("rename", lambda: os.rename(path, str(path) + ".x")),
                ("write", lambda: open(path, "r+b").close()),
                ("replace", lambda: (Path(str(path) + ".new").write_bytes(b"x"), os.replace(str(path) + ".new", path)))):
                try:
                    attempt()
                    seen[(name, label)] = "allowed"
                except OSError:
                    seen[(name, label)] = "refused"
        try:
            os.rename(env.dest, str(env.dest) + "_renamed")
            seen["folder"] = "allowed"
        except OSError:
            seen["folder"] = "refused"
        try:  # the folder CAN get a new file: it cannot be sealed, which is why the deletion list is fixed
            (env.dest / "newcomer.txt").write_text("x")
            seen["create"] = "allowed"
        except OSError:
            seen["create"] = "refused"

    result = clean(env, locks, keep=10, days=30, hook=hook)
    assert result.outcome == OUT_COMPLETED
    assert set(seen.values()) == {"refused", "allowed"} and seen["create"] == "allowed" and seen["folder"] == "refused"
    assert all(v == "refused" for k, v in seen.items() if isinstance(k, tuple))
    (env.dest / "newcomer.txt").unlink()


def test_a_newer_backup_added_after_the_check_changes_nothing_because_the_deletion_list_is_fixed(env, locks):
    """The regression test for ranking at deletion time. Two newer valid backups (one manual, one automatic) appear after the
    last new-candidate check and before the deletion. A cleanup that ranked again then would also free two backups that were
    protected when it was planned; this one deletes exactly its list."""
    made = old_set(env, 11)  # one eligible: made[10]
    added = []

    def hook(point):
        if point == f"before:{made[10]}":  # after the new-candidate check, before the deletion
            added.append(make_backup(env.dest, env.template, ago(20), M))
            added.append(make_backup(env.dest, env.template, ago(30), A))

    result = clean(env, locks, keep=10, days=30, hook=hook)
    assert result.outcome == OUT_COMPLETED and [d.name for d in result.deleted] == [made[10]]
    assert set(made[:10]) | set(added) == backup_names(env.dest)  # made[8] and made[9] would have been freed by a re-rank
    for name in made[:10] + added:
        assert backup.validate_backup(env.dest / name, backup.DESTINATION_KINDS).valid
    assert plan(env).eligible and {i.name for i in plan(env).eligible} == {made[8], made[9]}  # a NEW cleanup would see them


def test_a_backup_that_appears_between_two_deletions_stops_the_cleanup_and_reports_the_partial_result(env, locks):
    made = old_set(env, 14)
    added = []

    def hook(point):
        if point == f"before:{made[13]}":
            added.append(make_backup(env.dest, env.template, ago(20)))

    result = clean(env, locks, keep=10, days=30, hook=hook)
    assert (result.outcome, result.code, result.name) == (OUT_STOPPED, "candidate_added", added[0])
    assert [d.name for d in result.deleted] == [made[13]] and result.not_deleted == [made[12], made[11], made[10]]
    assert backup_names(env.dest) == set(made) - {made[13]} | set(added)


def test_a_backup_that_appears_before_a_deletion_stops_the_cleanup_without_deleting_anything(env, locks):
    made = old_set(env, 13)
    added = []

    def hook(point):
        if point == "planned":
            added.append(make_backup(env.dest, env.template, ago(5)))

    result = clean(env, locks, keep=10, days=30, hook=hook)
    assert (result.outcome, result.code, result.name) == (OUT_STOPPED, "candidate_added", added[0])
    assert result.deleted == [] and backup_names(env.dest) == set(made) | set(added)


def test_a_backup_that_appears_during_planning_stops_the_cleanup_before_the_first_deletion(env, locks):
    made = old_set(env, 13)
    added = []

    def progress(stage, done, total):
        if stage == "Checking backups" and done == 1 and not added:
            added.append(make_backup(env.dest, env.template, ago(5)))

    result = clean(env, locks, keep=10, days=30, progress=progress)
    assert (result.outcome, result.code) == (OUT_STOPPED, "candidate_added") and result.deleted == []
    assert backup_names(env.dest) == set(made) | set(added)


def test_a_backup_file_that_cannot_be_pinned_stops_the_whole_cleanup_before_any_deletion(env, locks, monkeypatch):
    monkeypatch.setattr(retention, "PIN_WAIT_SECONDS", 0.001)
    made = old_set(env, 13)
    with open(env.dest / made[4], "r+b"):  # a protected candidate is open for writing elsewhere
        result = clean(env, locks, keep=10, days=30)
    assert (result.outcome, result.code, result.name) == (OUT_STOPPED, "in_use", made[4]) and result.deleted == []
    assert backup_names(env.dest) == set(made)


def test_cancelling_is_honoured_between_backups_and_while_planning(env, locks):
    made = old_set(env, 14)
    cancel = threading.Event()
    result = clean(env, locks, keep=10, days=30, cancel=cancel, on_deleted=lambda d: cancel.set())
    assert result.outcome == OUT_CANCELLED and len(result.deleted) == 1 and len(result.not_deleted) == 3
    assert backup_names(env.dest) == set(made) - {made[13]}
    text = " ".join(retention.result_lines(result))
    assert "Cancelled after deleting 1 backup" in text and "3 confirmed backups were not deleted" in text
    before = digest(env.dest)
    cancelled = threading.Event()
    cancelled.set()
    early = clean(env, locks, keep=10, days=30, cancel=cancelled)
    assert early.outcome == OUT_CANCELLED and early.deleted == [] and digest(env.dest) == before


def test_a_hard_linked_backup_is_not_an_ordinary_file_and_stops_the_cleanup(env, locks):
    made = old_set(env, 12)
    os.link(env.dest / made[11], env.tmp / "second-name")
    result = clean(env, locks, keep=10, days=30)
    assert (result.outcome, result.code, result.name) == (OUT_STOPPED, "not_ordinary", made[11]) and result.deleted == []
    assert backup_names(env.dest) == set(made)


def test_a_destination_that_is_a_junction_is_resolved_to_its_real_folder(env, locks):
    made = old_set(env, 12)
    junction = env.tmp / "link"
    made_link = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(env.dest)], capture_output=True)
    if made_link.returncode != 0:
        pytest.skip("a junction could not be created here")
    confirmed = [i.name for i in retention.preview(junction, 10, 30, data_dir=env.data, now=NOW).eligible]
    result = run_cleanup(junction, 10, 30, confirmed, data_dir=env.data, locks=locks, now=NOW)
    assert result.outcome == OUT_COMPLETED and {d.name for d in result.deleted} == set(made[10:])
    assert backup_names(env.dest) == set(made[:10])
    subprocess.run(["cmd", "/c", "rmdir", str(junction)], capture_output=True)


def test_a_read_only_backup_is_reported_as_a_partial_deletion(env, locks):
    made = old_set(env, 11)
    path = env.dest / made[10]
    os.chmod(path, 0o444)
    try:
        result = clean(env, locks, keep=10, days=30)
        assert (result.outcome, result.code, result.name) == (OUT_STOPPED, "delete_refused", made[10])
        assert result.orphan == made[10] and result.deleted == []  # the manifest was deleted first; the backup file remains
        assert path.exists() and not (env.dest / backup.manifest_name(made[10])).exists()
        assert "manifest is gone but the backup file remains" in " ".join(retention.result_lines(result))
    finally:
        os.chmod(path, 0o666)


def test_a_read_only_manifest_stops_before_anything_is_deleted(env, locks):
    made = old_set(env, 11)
    manifest = env.dest / backup.manifest_name(made[10])
    os.chmod(manifest, 0o444)
    try:
        result = clean(env, locks, keep=10, days=30)
        assert (result.outcome, result.code) == (OUT_STOPPED, "delete_refused") and result.orphan is None
        assert (env.dest / made[10]).exists() and manifest.exists()
    finally:
        os.chmod(manifest, 0o666)


# -- the application locks -----------------------------------------------------------------------------------------------------------------


def test_a_cleanup_needs_the_start_up_locks(env):
    made = old_set(env, 12)
    for locks in (None, StartupLocks(env.data)):  # none at all, or a lock object that is not holding presence
        result = run_cleanup(env.dest, 10, 30, [made[11]], data_dir=env.data, locks=locks, now=NOW)
        assert (result.outcome, result.code) == (OUT_REFUSED, "no_locks")
    assert backup_names(env.dest) == set(made)


def test_another_running_instance_refuses_the_cleanup_and_this_instances_presence_is_restored(env, locks):
    made = old_set(env, 12)
    other = started_locks(env.data)
    try:
        result = clean(env, locks, keep=10, days=30, confirmed=[made[11]])
        assert (result.outcome, result.code) == (OUT_REFUSED, "another_running") and result.deleted == []
        assert locks.holds() == {"gate": None, "presence": "shared"}
        probe = StartupLocks(env.data)  # the gate is free again, so another instance can start
        assert probe.gate_shared() and probe.presence_shared()
        probe.close()
    finally:
        other.close()
    assert clean(env, locks, keep=10, days=30).outcome == OUT_COMPLETED  # and once it has gone the cleanup runs


def test_another_instance_that_is_starting_refuses_the_cleanup(env, locks):
    made = old_set(env, 12)
    starting = StartupLocks(env.data)
    assert starting.gate_shared()
    try:
        result = clean(env, locks, keep=10, days=30, confirmed=[made[11]])
        assert (result.outcome, result.code) == (OUT_REFUSED, "another_starting")
        assert locks.holds() == {"gate": None, "presence": "shared"}
    finally:
        starting.close()


def test_no_other_instance_can_start_or_hold_presence_while_the_cleanup_runs(env, locks):
    old_set(env, 12)
    seen = {}

    def hook(point):
        if point == "planned":
            other = StartupLocks(env.data)
            seen["gate"] = other.gate_shared()
            seen["presence"] = other.presence_shared() if seen["gate"] else None
            seen["held"] = locks.holds()
            other.close()

    assert clean(env, locks, keep=10, days=30, hook=hook).outcome == OUT_COMPLETED
    assert seen == {"gate": False, "presence": None, "held": {"gate": "exclusive", "presence": "exclusive"}}


@pytest.mark.parametrize("failure", [RuntimeError("boom"), HardStop("crash"), KeyboardInterrupt()])
def test_an_unexpected_error_releases_every_pin_and_lock(env, locks, failure):
    made = old_set(env, 12)

    def hook(point):
        if point == "planned":
            raise failure

    try:
        result = clean(env, locks, keep=10, days=30, hook=hook)
        assert (result.outcome, result.code) == (OUT_STOPPED, "unexpected_error")
    except (HardStop, KeyboardInterrupt):
        pass
    assert locks.holds() == {"gate": None, "presence": "shared"}
    for name in (made[0], backup.manifest_name(made[0]), made[11]):  # no pin is left behind: the files can be changed again
        os.rename(env.dest / name, env.dest / (name + ".moved"))
    probe = StartupLocks(env.data)
    assert probe.gate_exclusive() is True  # nothing is holding the gate
    probe.close()


def test_a_failed_presence_upgrade_restores_presence_before_the_gate_is_released(env, locks, monkeypatch):
    made = old_set(env, 12)
    order = []
    real_shared, real_gate = locks.presence_shared, locks.release_gate
    monkeypatch.setattr(locks, "presence_exclusive", lambda: (_ for _ in ()).throw(OSError(5, "denied")))
    monkeypatch.setattr(locks, "presence_shared", lambda: order.append("presence") or real_shared())
    monkeypatch.setattr(locks, "release_gate", lambda: order.append("gate") or real_gate())
    result = clean(env, locks, keep=10, days=30, confirmed=[made[11]])
    assert (result.outcome, result.code) == (OUT_REFUSED, "lock_failed")
    assert order == ["presence", "gate"] and locks.holds() == {"gate": None, "presence": "shared"}


# -- the native handle helpers ---------------------------------------------------------------------------------------------------------------


def test_the_classic_deletion_is_used_when_the_posix_variant_is_unsupported_and_never_a_path(tmp_path, monkeypatch):
    path = tmp_path / "victim.bin"
    path.write_bytes(b"data")
    real = winfile._kernel32

    class Shim:
        def __getattr__(self, name):
            return getattr(real, name)

        def SetFileInformationByHandle(self, handle, kind, *args):  # noqa: N802
            if kind == winfile.FileDispositionInfoEx:
                ctypes.set_last_error(87)  # the POSIX disposition is not supported here
                return False
            return real.SetFileInformationByHandle(handle, kind, *args)

    monkeypatch.setattr(winfile, "_kernel32", Shim())
    handle = winfile.open_pin(path, delete=True)
    try:
        assert winfile.delete_by_handle(handle) == "classic"
    finally:
        winfile.close(handle)
    assert not path.exists()


def test_a_deletion_that_is_refused_deletes_nothing(tmp_path):
    path = tmp_path / "locked.bin"
    path.write_bytes(b"data")
    os.chmod(path, 0o444)
    handle = winfile.open_pin(path, delete=True)
    try:
        with pytest.raises(winfile.DeleteRefused):
            winfile.delete_by_handle(handle)
    finally:
        winfile.close(handle)
        os.chmod(path, 0o666)
    assert path.exists()


def test_a_pin_reports_identity_size_links_and_the_real_path(tmp_path):
    path = tmp_path / "a.bin"
    path.write_bytes(b"12345")
    first = winfile.open_pin(path)
    try:
        info = winfile.handle_info(first)
        assert (info.size, info.links, info.is_reparse, info.is_directory) == (5, 1, False, False)
        assert winfile.final_path(first).lower().endswith("a.bin")
        assert winfile.hash_handle(first)[1] == 5 and winfile.read_handle(first, 3) == b"1234"
        assert winfile.hash_handle(first)[0] == winfile.hash_handle(first)[0]
    finally:
        winfile.close(first)
    path.unlink()
    path.write_bytes(b"12345")  # identical bytes, a different file
    second = winfile.open_pin(path)
    try:
        assert winfile.handle_info(second).identity != info.identity
    finally:
        winfile.close(second)
    with pytest.raises(FileNotFoundError):
        winfile.open_pin(tmp_path / "missing.bin")


def test_a_pin_with_delete_access_blocks_ordinary_readers_and_a_plain_pin_does_not(tmp_path):
    path = tmp_path / "b.bin"
    path.write_bytes(b"abc")
    plain = winfile.open_pin(path)
    try:
        assert path.read_bytes() == b"abc"
        with pytest.raises(PermissionError):
            path.write_bytes(b"x")
    finally:
        winfile.close(plain)
    deleting = winfile.open_pin(path, delete=True)
    try:
        with pytest.raises(PermissionError):
            path.read_bytes()
        assert winfile.hash_path(path)[1] == 3  # the handle-based hash still reads it
        with pytest.raises(winfile.SharingViolation):
            winfile.open_pin(path)  # and a second pin by us conflicts: why the planning pins are closed first
    finally:
        winfile.close(deleting)
