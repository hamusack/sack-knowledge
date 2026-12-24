"""Local Gmail storage for a caller-provided, read-only adapter."""

import os
import re
import sqlite3
import stat
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from .errors import LocalCommandError
from .gmail_content import extract_gmail_content
from .query import encode
from .visibility import ensure_permission_revision, google_account_binding, require_google_reader_binding


class GmailNotFound(Exception):
    """The adapter received HTTP 404 from the requested Gmail method."""


class GmailReader(Protocol):
    """Return complete pages and history for the requested mailbox."""

    def mailbox_history_id(self, account: str) -> str: ...
    def list_messages(self, account: str, **params) -> dict: ...
    def get_message(self, account: str, message_id: str, *, format: str) -> dict: ...
    def list_history(self, account: str, **params) -> dict: ...


@contextmanager
def _database(config):
    try:
        path = Path(config["storage"]["database"])
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=60)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA temp_store=FILE")
            db.executescript(Path(__file__).with_name("schema.sql").read_text())
            with db:
                db.execute("BEGIN IMMEDIATE")
                ensure_permission_revision(db)
                db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS gmail_fts USING fts5(body, tokenize='trigram')")
            yield db
    except (OSError, sqlite3.Error, UnicodeError):
        pass
    else:
        return
    raise LocalCommandError("Gmail local storage failed")


def _identifier(value):
    if not isinstance(value, str) or not value or not value.isprintable() or value != value.strip():
        raise LocalCommandError("Invalid Gmail identifier")
    return value


def apply_gmail_permissions(config):
    """Replace the allow-list offline with {account_alias: 'personal'}."""
    gmail = config.get("gmail", {})
    accounts = gmail.get("accounts", {}) if isinstance(gmail, dict) else None
    if not isinstance(accounts, dict) or any(value != "personal" for value in accounts.values()):
        raise LocalCommandError("Gmail permission requires a whole personal account")
    for account in accounts:
        _identifier(account)
    with _database(config) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            UPDATE allow_list SET local_storage=0, external_ai=0, permission_revision=permission_revision+1
            WHERE source='gmail' AND local_storage=1 AND target NOT IN (SELECT value FROM json_each(?))
        """, (encode(list(accounts)),))
        db.executemany("""
            INSERT INTO allow_list(source, target, local_storage, external_ai) VALUES ('gmail', ?, 1, 0)
            ON CONFLICT(source, target) DO UPDATE SET local_storage=1, external_ai=0,
                permission_revision=permission_revision+1 WHERE local_storage<>1 OR external_ai<>0
        """, ((account,) for account in accounts))
    return {"enabled_accounts": len(accounts)}


def _request(permit, method, account, *args, **params):
    permit()
    try:
        return method(account, *args, **params)
    except GmailNotFound:
        missing = True
    except Exception:
        missing = False
    # Adapter exceptions may contain private request or response details.
    if missing:
        raise GmailNotFound()
    raise LocalCommandError("Gmail adapter request failed")


def _history_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise LocalCommandError("Invalid Gmail history ID")
    return value


def _objects(parent, key):
    items = parent.get(key, [])
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise LocalCommandError("Invalid Gmail page entries")
    return items


def _pages(request, method, account, **params):
    seen = set()
    while True:
        page = request(method, account, **params)
        if not isinstance(page, dict):
            raise LocalCommandError("Invalid Gmail page")
        token = page.get("nextPageToken")
        if "nextPageToken" in page:
            if not isinstance(token, str) or not token or token in seen:
                raise LocalCommandError("Invalid Gmail pagination")
            seen.add(token)
        yield page, token
        if token is None:
            return
        params["pageToken"] = token


def _stage_change(db, message_id, deleted):
    db.execute("""
        INSERT INTO stage(message_id, pending, deleted) VALUES (?, ?, ?)
        ON CONFLICT(message_id) DO UPDATE SET pending=excluded.pending, deleted=excluded.deleted
    """, (_identifier(message_id), not deleted, deleted))


def _history(db, reader, request, account, start):
    previous = int(start)
    for page, token in _pages(request, reader.list_history, account, startHistoryId=start):
        for entry in _objects(page, "history"):
            current = int(_history_id(entry.get("id")))
            if current <= previous:
                raise LocalCommandError("Unordered Gmail history")
            previous = current
            for key in ("messagesAdded", "messagesDeleted"):
                for change in _objects(entry, key):
                    message = change.get("message")
                    if not isinstance(message, dict):
                        raise LocalCommandError("Invalid Gmail history message")
                    _stage_change(db, message.get("id"), key == "messagesDeleted")
        if token is None:
            checkpoint = _history_id(page.get("historyId"))
            if int(checkpoint) < previous:
                raise LocalCommandError("Regressing Gmail checkpoint")
            return checkpoint


def _store_original(root, month, content):
    account_key = sha256(content.account.encode()).hexdigest()
    message_key = sha256(content.source_id.encode()).hexdigest()
    filename = f"{message_key}-{content.raw_sha256}.eml"
    directories = ("gmail", month, account_key)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(root, flags)
        stack.callback(os.close, directory)
        for part in directories:
            try:
                os.mkdir(part, mode=0o700, dir_fd=directory)
            except FileExistsError:
                pass
            os.fsync(directory)
            directory = os.open(part, flags, dir_fd=directory)
            stack.callback(os.close, directory)

        temporary = f".sack-knowledge-gmail-{uuid4().hex}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(content.raw_bytes)
                output.flush()
                os.fsync(output.fileno())
            try:
                os.link(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError:
                fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as existing:
                    if (not stat.S_ISREG(os.fstat(existing.fileno()).st_mode)
                            or file_digest(existing, "sha256").hexdigest() != content.raw_sha256):
                        raise LocalCommandError("Gmail original file collision")
        finally:
            os.unlink(temporary, dir_fd=directory)
        os.fsync(directory)
    return "/".join((*directories, filename))


def _fetch_pending(db, reader, request, archive, account):
    for (message_id,) in db.execute("SELECT message_id FROM stage WHERE pending=1"):
        try:
            response = request(reader.get_message, account, message_id, format="raw")
        except GmailNotFound:
            db.execute("UPDATE stage SET deleted=1 WHERE message_id=?", (message_id,))
            continue
        try:
            content = extract_gmail_content(response, account=account, fetched_at=datetime.now(UTC))
            created_at = (datetime(1970, 1, 1, tzinfo=UTC)
                          + timedelta(milliseconds=content.internal_date_ms)).isoformat(timespec="microseconds")
        except (ValueError, OverflowError):
            raise LocalCommandError("Invalid Gmail RAW response") from None
        if content.source_id != message_id:
            raise LocalCommandError("Mismatched Gmail message identifier")
        ref = archive(created_at[:7], content)
        body = "\n".join(filter(None, (content.subject, content.body)))
        db.execute("""
            UPDATE stage SET thread_id=?, created_at=?, fetched_at=?,
                original_ref=?, raw_sha256=?, subject=?, body=? WHERE message_id=?
        """, (content.thread_id, created_at, content.fetched_at.isoformat(timespec="microseconds"),
              ref, content.raw_sha256, content.subject, body, message_id))
    db.execute("UPDATE stage SET pending=0 WHERE pending=1")


def _full(db, guard, reader, request, fetch_pending, account, start):
    db.execute("DELETE FROM stage")
    anchor = _history_id(request(reader.mailbox_history_id, account))
    if start is not None and int(anchor) < int(start):
        raise LocalCommandError("Regressing Gmail checkpoint")
    paginated = False
    for page, token in _pages(request, reader.list_messages, account, includeSpamTrash=True):
        paginated |= token is not None
        for message in _objects(page, "messages"):
            _stage_change(db, message.get("id"), False)
    # History cannot recover an unchanged ID skipped when a page boundary shifts.
    if paginated and _history_id(request(reader.mailbox_history_id, account)) != anchor:
        raise LocalCommandError("Gmail mailbox changed during paginated listing")
    # Confirm disappearance of stored messages before marking them deleted.
    db.executemany("""
        INSERT OR IGNORE INTO stage(message_id, pending, deleted) VALUES (?, 1, 0)
    """, guard.execute("SELECT source_id FROM records WHERE source='gmail' AND account=? AND deleted=0", (account,)))
    fetch_pending()
    return _history(db, reader, request, account, anchor)


def _sync_state(db, account):
    return db.execute("""
        SELECT s.token, s.last_success, a.permission_revision FROM allow_list a
        LEFT JOIN sync_state s ON s.source=a.source AND s.account=a.target
        WHERE a.source='gmail' AND a.target=? AND a.local_storage=1
    """, (account,)).fetchone()


def _publish(db, account, checkpoint):
    now = datetime.now(UTC).isoformat(timespec="microseconds")
    # Keep existing chunks for unchanged originals so previously returned IDs still work.
    db.execute("""
        DELETE FROM stage WHERE deleted=0 AND EXISTS (
            SELECT 1 FROM records r WHERE r.source='gmail' AND r.account=? AND r.source_id=stage.message_id
            AND r.deleted=0 AND (r.fingerprint,r.created_at,r.channel_id) =
                (stage.raw_sha256,stage.created_at,stage.thread_id)
        )
    """, (account,))
    affected = """
        SELECT c.id FROM chunks c JOIN records r ON r.id=c.first_record_id
        JOIN stage s ON s.message_id=r.source_id WHERE r.source='gmail' AND r.account=?
    """
    db.execute(f"DELETE FROM gmail_fts WHERE rowid IN ({affected})", (account,))
    db.execute(f"DELETE FROM chunks WHERE id IN ({affected})", (account,))
    db.execute("""
        UPDATE records SET deleted=1 WHERE source='gmail' AND account=? AND source_id IN
            (SELECT message_id FROM stage WHERE deleted=1)
    """, (account,))
    db.execute("""
        INSERT INTO records(source, account, source_id, kind, channel_id, created_at, fetched_at,
                            original_ref, fingerprint, title, body)
        SELECT 'gmail', ?, message_id, 'email', thread_id, created_at, fetched_at, original_ref, raw_sha256, subject, body
        FROM stage WHERE deleted=0
        ON CONFLICT(source, account, source_id) DO UPDATE SET
            channel_id=excluded.channel_id, created_at=excluded.created_at, fetched_at=excluded.fetched_at,
            original_ref=excluded.original_ref, fingerprint=excluded.fingerprint,
            title=excluded.title, body=excluded.body, deleted=0
    """, (account,))
    changed = """
        FROM records r JOIN stage s ON s.message_id=r.source_id
        WHERE r.source='gmail' AND r.account=? AND s.deleted=0
    """
    db.execute("INSERT INTO chunks(first_record_id, starts_at, ends_at, body) "
               "SELECT r.id, r.created_at, r.created_at, r.body " + changed, (account,))
    for table, fields in (("chunk_records(chunk_id, record_id)", "c.id, r.id"),
                          ("gmail_fts(rowid, body)", "c.id, r.body")):
        db.execute(f"""
            INSERT INTO {table} SELECT {fields}
            FROM chunks c JOIN records r ON r.id=c.first_record_id
            JOIN stage s ON s.message_id=r.source_id
            WHERE r.source='gmail' AND r.account=? AND s.deleted=0
        """, (account,))
    db.execute("""
        INSERT INTO sync_state(source, account, token, last_success) VALUES ('gmail', ?, ?, ?)
        ON CONFLICT(source, account) DO UPDATE SET token=excluded.token, last_success=excluded.last_success
    """, (account, checkpoint, now))


def sync_gmail(config, account: str, reader: GmailReader, *, root=Path("local")):
    """Sync one explicitly enabled account and return whether a full scan ran."""
    _identifier(account)
    path = config["storage"]["database"]
    with _database(config) as db, closing(sqlite3.connect(path, timeout=60)) as guard:
        previous = _sync_state(db, account)
        if previous is None:
            raise LocalCommandError("Gmail sync requires explicit personal account permission")
        bound_email = google_account_binding(db, account)
        require_google_reader_binding(reader, account, bound_email)

        def require_current(connection):
            if _sync_state(connection, account) != previous:
                raise LocalCommandError("Gmail permission or sync state changed during fetch")
            if google_account_binding(connection, account) != bound_email:
                raise LocalCommandError("Gmail account binding changed during fetch")

        def archive(month, content):
            # Serialize one original write with offline permission changes.
            with guard:
                guard.execute("BEGIN IMMEDIATE")
                require_current(guard)
                Path(root).mkdir(mode=0o700, parents=True, exist_ok=True)
                return _store_original(root, month, content)

        request = partial(_request, partial(require_current, guard))
        fetch_pending = partial(_fetch_pending, db, reader, request, archive, account)
        db.execute("""
            CREATE TEMP TABLE stage(
                message_id TEXT PRIMARY KEY, pending INTEGER, deleted INTEGER,
                thread_id TEXT, created_at TEXT, fetched_at TEXT,
                original_ref TEXT, raw_sha256 TEXT, subject TEXT, body TEXT
            )
        """)
        start = previous[0]
        full = start is None
        if not full:
            try:
                checkpoint = _history(db, reader, request, account, start)
            except GmailNotFound:
                full = True
        if full:
            try:
                checkpoint = _full(db, guard, reader, request, fetch_pending, account, start)
            except GmailNotFound:
                raise LocalCommandError("Gmail full sync could not establish a checkpoint") from None
        fetch_pending()
        # TEMP data is private to this connection and survives this commit.
        db.commit()
        with db:
            db.execute("BEGIN IMMEDIATE")
            require_current(db)
            _publish(db, account, checkpoint)
    return {"full": full}
