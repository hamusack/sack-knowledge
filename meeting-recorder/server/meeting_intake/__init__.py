import fcntl
import json
import logging
import os
import shutil
import stat
import tempfile
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .manifest import MANIFEST, component, read_manifest, regular_file, snapshot, verify_files

GIB = 1024 ** 3
INTAKE_STAGE = "committed"
LOG = logging.getLogger(__name__)


def now():
    return datetime.now(timezone.utc).isoformat()


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def read_json(path):
    with regular_file(path) as stream:
        return json.load(stream)


def complete_stage(path, state, name):
    state["completed_at"][name] = now()
    state["last_completed_stage"] = name
    write_json(path, state)


@dataclass(frozen=True)
class Config:
    intake: Path
    store: Path
    receipts: Path
    tombstones: Path
    warn_free_bytes: int = 50 * GIB
    stop_free_bytes: int = 20 * GIB

    @classmethod
    def load(cls, path):
        with path.open("rb") as stream:
            data = tomllib.load(stream)
        for key in ("intake", "store", "receipts", "tombstones"):
            data[key] = Path(data[key]).resolve()
        return cls(**data)

    def __post_init__(self):
        if (type(self.warn_free_bytes) is not int or type(self.stop_free_bytes) is not int
                or not 0 <= self.stop_free_bytes <= self.warn_free_bytes):
            raise ValueError("expected integer thresholds with 0 <= stop <= warn")
        roots = [path.resolve() for path in (self.intake, self.store, self.receipts, self.tombstones)]
        for index, root in enumerate(roots):
            if any(root.is_relative_to(other) or other.is_relative_to(root)
                   for other in roots[:index]):
                raise ValueError("configured directories must be separate")


class Intake:
    def __init__(self, config, free_bytes=lambda path: shutil.disk_usage(path).free):
        self.config = config
        self.free_bytes = free_bytes
        for path in (config.intake, config.store, config.receipts, config.tombstones):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)

    @contextmanager
    def locked(self):
        fd = os.open(self.config.store, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def status(self):
        free = self.free_bytes(self.config.store)
        level = "ok"
        if free < self.config.stop_free_bytes:
            level = "stop"
        elif free < self.config.warn_free_bytes:
            level = "warn"
        return {"free_bytes": free, "level": level, "checked_at": now()}

    def receipt_path(self, recording_id):
        return self.config.receipts / f"{recording_id}.ack.json"

    def tombstone_path(self, recording_id):
        return self.config.tombstones / f"{recording_id}.json"

    def acknowledge(self, stored, recording_id, count):
        path = stored / "state.json"
        try:
            state = read_json(path)
        except FileNotFoundError:
            state = {"session_id": recording_id, "completed_at": {}}
            complete_stage(path, state, INTAKE_STAGE)
        write_json(self.receipt_path(recording_id), {
            "schema": "meeting-recording-ack/v1",
            "session_id": recording_id,
            "status": "committed",
            "received_at": state["completed_at"][INTAKE_STAGE],
            "files": count,
            "sha256_ok": True,
        })

    def accept(self, session):
        entries = snapshot(session)
        recording_id, files = read_manifest(session)
        if recording_id != session.name:
            raise ValueError("session directory must match session_id")
        if self.tombstone_path(recording_id).exists():
            raise ValueError("recording was deleted")
        stored = self.config.store / recording_id
        already_stored = os.path.lexists(stored)
        if already_stored:
            stored_id, stored_files = read_manifest(stored)
            if stored_id != recording_id or stored_files != files:
                raise ValueError("recording ID conflict")
        elif self.status()["level"] == "stop":
            return
        verify_files(session, files, entries)
        if entries != snapshot(session):
            raise ValueError("session changed during verification")
        if not already_stored:
            sync_directory(session)
            session.rename(stored)
            sync_directory(self.config.store)
            sync_directory(self.config.intake)
        self.acknowledge(stored, recording_id, len(files))

    def scan(self):
        with self.locked():
            # A committed rename may have survived a crash before its receipt.
            for stored in sorted(self.config.store.iterdir()):
                if not stored.is_dir() or stored.is_symlink():
                    continue
                try:
                    if self.tombstone_path(stored.name).exists():
                        self.finish_delete(stored.name)
                    elif not self.receipt_path(stored.name).exists():
                        recording_id, files = read_manifest(stored)
                        if recording_id != stored.name:
                            raise ValueError("stored session directory must match session_id")
                        self.acknowledge(stored, recording_id, len(files))
                except (ValueError, OSError) as error:
                    LOG.error("Could not recover stored session %r: %s", stored.name, error)
            for session in sorted(self.config.intake.iterdir()):
                try:
                    mode = session.lstat().st_mode
                    if stat.S_ISLNK(mode):
                        raise ValueError("session directory is a symlink")
                    if not stat.S_ISDIR(mode) or not os.path.lexists(session / MANIFEST):
                        continue
                    self.accept(session)
                except (ValueError, OSError) as error:
                    LOG.warning("Rejected %r: %s", session.name, error)
            status = self.status()
            write_json(self.config.receipts / "status.json", status)
            return status

    def finish_delete(self, recording_id):
        receipt = self.receipt_path(recording_id)
        receipt.unlink(missing_ok=True)
        sync_directory(receipt.parent)
        stored = self.config.store / recording_id
        if stored.exists():
            shutil.rmtree(stored)
            sync_directory(self.config.store)

    def delete(self, recording_id):
        component(recording_id)
        with self.locked():
            tombstone = self.tombstone_path(recording_id)
            stored = self.config.store / recording_id
            if not tombstone.exists():
                if not stored.is_dir() or stored.is_symlink():
                    raise ValueError("recording is not stored")
                write_json(tombstone, {"session_id": recording_id, "deleted_at": now()})
            self.finish_delete(recording_id)

    def run_stages(self, recording_id, stages):
        component(recording_id)
        stages = list(stages)
        names = [INTAKE_STAGE, *(name for name, _ in stages)]
        if len(set(names)) != len(names) or any(not name for name in names):
            raise ValueError("stage names must be distinct and nonempty")
        with self.locked():
            if self.tombstone_path(recording_id).exists():
                raise ValueError("recording was deleted")
            stored = self.config.store / recording_id
            path = stored / "state.json"
            state = read_json(path)
            next_index = names.index(state["last_completed_stage"])
            if list(state["completed_at"]) != names[:next_index + 1]:
                raise ValueError("completed stages must match the ordered stage list")
            for name, stage in stages[next_index:]:
                stage(stored)
                complete_stage(path, state, name)
