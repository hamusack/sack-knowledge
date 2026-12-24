import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from .errors import LocalCommandError


def scope(config):
    options = config.get("obsidian", {})
    if not isinstance(options, dict) or not isinstance(folders := options.get("folders", []), list):
        raise LocalCommandError("Configure Obsidian folders as an array of relative folder paths.")
    if not folders:
        return None, ()
    root = options.get("vault_root")
    if not isinstance(root, str) or "\x00" in root:
        raise LocalCommandError("Configure an absolute Obsidian vault root.")
    root = Path(root)
    if root.anchor != "/" or root == Path("/") or ".." in root.parts:
        raise LocalCommandError("Configure an absolute Obsidian vault root below '/'.")
    allowed = set()
    for folder in folders:
        if not isinstance(folder, str) or "\x00" in folder:
            raise LocalCommandError("Invalid Obsidian folder.")
        path = Path(folder)
        if path.anchor or not path.parts or any(part.startswith(".") for part in path.parts):
            raise LocalCommandError("Obsidian folders must be non-hidden relative paths below the vault root.")
        allowed.add(path)
    return root, tuple(sorted(path for path in allowed if not any(parent in allowed for parent in path.parents)))


@contextmanager
def directory(path, parent=None):
    fd = os.open(path.anchor or ".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent)
    try:
        parts = path.parts[1:] if path.anchor else path.parts
        for part in parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def file_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def verify_directory(path, fd, parent=None):
    with directory(path, parent) as reopened:
        if not os.path.samestat(os.fstat(fd), os.fstat(reopened)):
            raise LocalCommandError("An Obsidian folder was replaced during the scan. Run sync again.")


def notes(fd, folder):
    before = file_stamp(os.fstat(fd))
    with os.scandir(fd) as entries:
        for entry in entries:
            if entry.name.startswith("."):
                continue
            path = folder / entry.name
            info = entry.stat(follow_symlinks=False)
            if S_ISDIR(info.st_mode):
                with directory(Path(entry.name), fd) as child:
                    yield from notes(child, path)
            elif S_ISREG(info.st_mode) and path.suffix.lower() in (".md", ".markdown"):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(entry.name, flags, dir_fd=fd), "rb") as file:
                    opened = os.fstat(file.fileno())
                    if not S_ISREG(opened.st_mode) or file_stamp(opened) != file_stamp(info):
                        raise LocalCommandError("A note changed during the Obsidian scan. Run sync again.")
                    raw = file.read()
                    if file_stamp(os.fstat(file.fileno())) != file_stamp(info):
                        raise LocalCommandError("A note changed during the Obsidian scan. Run sync again.")
                yield path, raw, info.st_mtime_ns
    if file_stamp(os.fstat(fd)) != before:
        raise LocalCommandError("A folder changed during the Obsidian scan. Run sync again.")


def retire(db, rows):
    db.executemany("UPDATE records SET deleted=1 WHERE id=?", ((row[0],) for row in rows))
    db.executemany("DELETE FROM obsidian_fts WHERE rowid=?", ((row[1],) for row in rows))


def store_note(db, root, path, raw, mtime_ns, fetched):
    body = raw.decode("utf-8")
    if "\x00" in body:
        raise LocalCommandError("Obsidian notes must be UTF-8 Markdown without NUL characters.")
    seconds, nanoseconds = divmod(mtime_ns, 1_000_000_000)
    modified = datetime.fromtimestamp(seconds, UTC).replace(microsecond=nanoseconds // 1000)
    date = modified.isoformat(timespec="microseconds")
    stamp = f"{date.removesuffix('+00:00')}{nanoseconds % 1000:03d}+00:00"
    identifier = path.as_posix()
    row = db.execute("""
        INSERT INTO records(source, account, source_id, kind, created_at, edited_at, fetched_at,
                            title, body, original_ref, channel_id, fingerprint)
        VALUES ('obsidian', ?, ?, 'note', ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, account, source_id) DO UPDATE SET
            created_at=excluded.created_at, edited_at=excluded.edited_at, fetched_at=excluded.fetched_at,
            body=excluded.body, fingerprint=excluded.fingerprint, deleted=0
        WHERE (records.edited_at, records.fingerprint, records.deleted)
           IS NOT (excluded.edited_at, excluded.fingerprint, 0)
        RETURNING id
    """, (str(root), identifier, date, stamp, fetched, path.stem, body, (root / path).as_uri(),
          identifier, sha256(raw).hexdigest())).fetchone()
    if row is None:
        return False
    chunk, = db.execute("""
        INSERT INTO chunks(first_record_id, starts_at, ends_at, body) VALUES (?, ?, ?, ?)
        ON CONFLICT(first_record_id) DO UPDATE SET
            starts_at=excluded.starts_at, ends_at=excluded.ends_at, body=excluded.body
        RETURNING id
    """, (row[0], date, date, body)).fetchone()
    db.execute("INSERT OR IGNORE INTO chunk_records VALUES (?, ?)", (chunk, row[0]))
    db.execute("DELETE FROM obsidian_fts WHERE rowid=?", (chunk,))
    db.execute("INSERT INTO obsidian_fts(rowid, body) VALUES (?, ?)", (chunk, body))
    return True


def sync_obsidian(config):
    root, folders = scope(config)
    database = Path(config["storage"]["database"])
    result = {"changed": 0, "unchanged": 0, "removed": 0, "withdrawn": 0}
    if not folders and not database.exists():
        return result
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database, timeout=60)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(Path(__file__).with_name("schema.sql").read_text())
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS obsidian_fts USING fts5(body, tokenize='trigram')")
        active, withdrawn = {}, []
        for record, chunk, account, name in db.execute("""
            SELECT r.id, c.id, r.account, r.source_id FROM records r
            JOIN chunks c ON c.first_record_id=r.id WHERE r.source='obsidian' AND r.deleted=0
        """):
            if account == str(root) and any(folder in Path(name).parents for folder in folders):
                active[name] = (record, chunk)
            else:
                withdrawn.append((record, chunk))
        retire(db, withdrawn)
        result["withdrawn"] = len(withdrawn)
        if not folders:
            return result

        # Apply explicit withdrawals even if the remaining folders cannot be scanned.
        db.execute("SAVEPOINT scan")
        try:
            fetched = datetime.now(UTC).isoformat(timespec="microseconds")
            with directory(root) as vault:
                for folder in folders:
                    with directory(folder, vault) as fd:
                        for path, raw, mtime_ns in notes(fd, folder):
                            changed = store_note(db, root, path, raw, mtime_ns, fetched)
                            result["changed" if changed else "unchanged"] += 1
                            active.pop(path.as_posix(), None)
                        verify_directory(folder, fd, vault)
                verify_directory(root, vault)
            retire(db, list(active.values()))
            result["removed"] = len(active)
        except (OSError, UnicodeError, LocalCommandError):
            db.execute("ROLLBACK TO scan")
            db.commit()
            raise LocalCommandError("Could not complete the Obsidian scan. Check allowed folders and UTF-8 notes.") from None
    return result
