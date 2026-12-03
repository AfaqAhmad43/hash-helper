"""Helpers for the retention tests: synthetic backups with chosen creation times, a data folder, and the application locks.

Synthetic files in tmp_path only: a template backup is made once from a disposable database, and every other backup is a copy
of its bytes with its own name and manifest (validation checks the manifest, hash, structure and counts, not the creation time)."""

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from hash_helper import backup, restore
from hash_helper.locking import StartupLocks
from hash_helper.storage import Store

NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def make_template(folder: Path) -> SimpleNamespace:
    folder.mkdir(parents=True, exist_ok=True)
    store = Store.open(folder / "template.db")
    made = backup.create_backup(store._conn, folder, backup.KIND_MANUAL)
    assert made.state == backup.STATE_CREATED, made.reason
    store.close()
    path = Path(made.path)
    manifest = backup.read_manifest(path.with_name(backup.manifest_name(path.name)))
    return SimpleNamespace(data=path.read_bytes(), manifest=manifest)


def make_backup(folder, template, created: datetime, kind=backup.KIND_MANUAL, *, token: str | None = None, damage: bool = False) -> str:
    """A valid backup (or, with ``damage``, one whose bytes no longer match its manifest) created at ``created``."""
    iso = created.astimezone(timezone.utc).isoformat(timespec="seconds")
    name = backup.backup_name(iso, kind)
    if token:
        name = name[: name.rindex("-") + 1] + token + ".sqlite"
    folder = Path(folder)
    data = template.data
    manifest = replace(template.manifest, file=name, created_at=iso, kind=kind)
    (folder / name).write_bytes(data + b"\0" if damage else data)
    (folder / backup.manifest_name(name)).write_bytes(manifest.to_json_bytes())
    return name


def make_env(tmp_path, template) -> SimpleNamespace:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    dest = tmp_path / "backups"
    dest.mkdir(exist_ok=True)
    return SimpleNamespace(data=data, dest=dest, tmp=tmp_path, template=template)


def started_locks(data) -> StartupLocks:
    """An instance that has started normally: presence shared, the gate released."""
    locks = StartupLocks(data)
    assert locks.gate_shared() and locks.presence_shared()
    locks.release_gate()
    return locks


def names(folder) -> set[str]:
    return {p.name for p in Path(folder).iterdir()}


def backup_names(folder) -> set[str]:
    return {n for n in names(folder) if backup.BACKUP_NAME.match(n)}


def digest(folder) -> dict:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(folder).iterdir() if p.is_file()}


def finished_marker(env, name: str, state=restore.NOT_APPLIED) -> restore.Marker:
    """A restore marker that refers to ``name`` (not applied: finished, so it does not refuse a cleanup)."""
    manifest = backup.read_manifest(env.dest / backup.manifest_name(name))
    marker = restore.Marker(
        "0123456789abcdef", "2026-01-01T00:00:00+00:00", state, "2026-01-01T00:00:00+00:00", str(env.dest), name,
        backup.kind_of_name(name), manifest.sha256, manifest.size, manifest.schema_version, "0" * 64,
        safety_file="HashHelper-backup-prerestore-20260101T000000Z-0a0a0a0a.sqlite", safety_sha256="1" * 64,
        old_live_sha256="2" * 64, old_live_size=1,
        outcome_code="cancelled" if state in (restore.NOT_APPLIED, restore.UNCERTAIN) else None)
    restore.write_marker(env.data, marker)
    return marker
