"""Manual Google Calendar sync through an injected read-only events.list adapter.

Load a TOML config with the account alias and allowed Calendar IDs listed under
[calendar.accounts], then call sync_calendar(config, alias, calendar_id, list_events).
The adapter receives the account alias and Google events.list keyword parameters.
Return the decoded response and translate HTTP 410 on syncToken requests
to CalendarSyncTokenExpired.
The adapter is responsible for selecting the correct account; use concrete Calendar IDs.

Search imported titles, descriptions, and locations with the local CLI:
    python -m sack_knowledge search --source calendar --target body '<term>'

Apply permission edits offline, including an empty or omitted [calendar.accounts]:
    python -m sack_knowledge --config local/config.toml calendar-permissions
Revoked events stay stored and become searchable locally if re-enabled.
Run calendar-permissions before searching a database written by the earlier
shared-index implementation to move its Calendar postings to the local index.

Recurring series are stored without expanding instances. Calendar-local
all-day dates are represented as midnight UTC for search and date filtering.
"""

import sqlite3
from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import MethodType
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import LocalCommandError
from .query import encode, timestamp
from .visibility import ensure_permission_revision, google_account_binding, require_google_reader_binding


class CalendarSyncTokenExpired(Exception):
    """The injected adapter received HTTP 410 from events.list."""


def allowed_targets(config):
    accounts = config.get("calendar", {}).get("accounts", {})
    if not isinstance(accounts, dict):
        raise LocalCommandError("Invalid Calendar account allow-list")
    targets = set()
    for account, calendars in accounts.items():
        if not isinstance(account, str) or not account.strip() or not isinstance(calendars, list):
            raise LocalCommandError("Invalid Calendar account allow-list")
        for calendar in calendars:
            if not isinstance(calendar, str) or not calendar.strip():
                raise LocalCommandError("Invalid Calendar ID in allow-list")
            targets.add(encode([account, calendar]))
    return targets


def list_page(list_events, account, request):
    try:
        return list_events(account, **request)
    except CalendarSyncTokenExpired:
        expired = True
    except Exception:
        expired = False
    # Adapter exceptions can include request URLs, tokens or response bodies.
    if expired:
        raise CalendarSyncTokenExpired()
    raise LocalCommandError("Calendar events.list failed")


def fetch_events(list_events, account, calendar, token, require_current):
    request = {"calendarId": calendar, "showDeleted": True, "singleEvents": False}
    if token is not None:
        request["syncToken"] = token
    events = {}
    seen_pages = set()
    while True:
        require_current()
        page = list_page(list_events, account, request)
        if not isinstance(page, dict) or not isinstance(page.get("items", []), list):
            raise ValueError("Invalid Calendar page")
        for event in page.get("items", []):
            if not isinstance(event, dict) or not isinstance(event.get("id"), str) or not event["id"]:
                raise ValueError("Invalid Calendar event ID")
            events[event["id"]] = event
        if "nextPageToken" not in page:
            next_token = page.get("nextSyncToken")
            if not isinstance(next_token, str) or not next_token:
                raise ValueError("Missing Calendar sync token")
            return events, next_token
        page_token = page["nextPageToken"]
        if (not isinstance(page_token, str) or not page_token or page_token in seen_pages
                or "nextSyncToken" in page):
            raise ValueError("Invalid Calendar pagination")
        seen_pages.add(page_token)
        request["pageToken"] = page_token


def event_time(value):
    if "dateTime" not in value:
        return timestamp(value["date"])
    parsed = datetime.fromisoformat(value["dateTime"])
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(value["timeZone"]))
    return timestamp(parsed.isoformat())


def remove_chunk(db, record):
    db.execute("DELETE FROM calendar_fts WHERE rowid IN (SELECT id FROM chunks WHERE first_record_id=?)", (record,))
    db.execute("DELETE FROM chunks WHERE first_record_id=?", (record,))


def update_event_times(db, event_id, start, end):
    db.execute("""
        UPDATE events SET starts_at=?, ends_at=? WHERE id=? AND (starts_at, ends_at) IS NOT (?, ?)
    """, (start, end, event_id, start, end))


def upsert_event(db, target, calendar, event, now):
    start, end = event_time(event["start"]), event_time(event["end"])
    edited = timestamp(event["updated"]) if event.get("updated") else None
    title = event.get("summary") or ""
    body = "\n".join(value for value in (title, event.get("description"), event.get("location")) if value)
    source_id = event["id"]
    ref = event.get("htmlLink") or encode([calendar, source_id])
    fingerprint = sha256(encode([event["start"], event["end"], edited, title, body, ref]).encode()).hexdigest()
    inserted = db.execute("""
        INSERT INTO records(source, account, source_id, kind, created_at, fetched_at, edited_at,
                            title, body, original_ref, channel_id, fingerprint)
        VALUES ('calendar', ?, ?, 'event', ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, account, source_id) DO UPDATE SET
            created_at=excluded.created_at, fetched_at=excluded.fetched_at, edited_at=excluded.edited_at,
            title=excluded.title, body=excluded.body, original_ref=excluded.original_ref,
            fingerprint=excluded.fingerprint, deleted=0
        WHERE records.deleted=1 OR records.fingerprint<>excluded.fingerprint
        RETURNING id, event_id
    """, (target, source_id, start, now, edited, title, body, ref, calendar, fingerprint)).fetchone()
    if inserted is None:
        return
    record, event_id = inserted
    if event_id is not None:
        update_event_times(db, event_id, start, end)
    remove_chunk(db, record)
    chunk = db.execute("INSERT INTO chunks(first_record_id, starts_at, ends_at, body) VALUES (?, ?, ?, ?)",
                       (record, start, end, body)).lastrowid
    db.execute("INSERT INTO chunk_records VALUES (?, ?)", (chunk, record))
    db.execute("INSERT INTO calendar_fts(rowid, body) VALUES (?, ?)", (chunk, body))


@contextmanager
def calendar_database(config):
    path = Path(config["storage"]["database"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=60)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(Path(__file__).with_name("schema.sql").read_text())
        with db:
            db.execute("BEGIN IMMEDIATE")
            ensure_permission_revision(db)
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='calendar_fts' AND type='table'").fetchone():
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS calendar_fts USING fts5(body, tokenize='trigram')")
                # Move postings from the earlier shared-index implementation without changing stored events.
                db.execute("""
                    INSERT OR REPLACE INTO calendar_fts(rowid, body)
                    SELECT c.id, c.body FROM chunks c JOIN records r ON r.id=c.first_record_id
                    WHERE r.source='calendar' AND r.deleted=0
                """)
                db.execute("""
                    DELETE FROM chunk_fts WHERE rowid IN (
                        SELECT c.id FROM chunks c JOIN records r ON r.id=c.first_record_id
                        WHERE r.source='calendar'
                    )
                """)
        yield db


def apply_permissions(db, targets):
    with db:
        db.execute("""
            UPDATE allow_list SET local_storage=0, external_ai=0, permission_revision=permission_revision+1
            WHERE source='calendar' AND (local_storage<>0 OR external_ai<>0)
              AND target NOT IN (SELECT value FROM json_each(?))
        """, (encode(sorted(targets)),))
        db.executemany("""
            INSERT INTO allow_list(source, target, local_storage, external_ai) VALUES ('calendar', ?, 1, 0)
            ON CONFLICT(source, target) DO UPDATE SET local_storage=1, external_ai=0,
                permission_revision=permission_revision+1 WHERE local_storage<>1 OR external_ai<>0
        """, ((target,) for target in sorted(targets)))


def apply_calendar_permissions(config):
    """Apply the current Calendar allow-list without fetching or deleting events."""
    targets = allowed_targets(config)
    with calendar_database(config) as db:
        apply_permissions(db, targets)
    return {"enabled_calendars": len(targets)}


def permitted_sync_state(db, target):
    return db.execute("""
        SELECT s.token, s.last_success, a.permission_revision FROM allow_list a
        LEFT JOIN sync_state s ON s.source=a.source AND s.account=a.target
        WHERE a.source='calendar' AND a.target=? AND a.local_storage=1
    """, (target,)).fetchone()


def sync_calendar(config, account, calendar, list_events: Callable, *, apply_config=True):
    """Sync one allow-listed calendar. Enrolled aliases require an applied allow-list."""
    targets = allowed_targets(config)
    target = encode([account, calendar])
    with calendar_database(config) as db:
        bound_email = google_account_binding(db, account)
        if bound_email is not None:
            from .google_readers import GoogleReadOnlyReader

            if not isinstance(list_events, MethodType) or list_events.__func__ is not GoogleReadOnlyReader.list_events:
                raise LocalCommandError("A bound Google account requires a GoogleReadOnlyReader events method")
            require_google_reader_binding(list_events.__self__, account, bound_email)
        elif apply_config:
            apply_permissions(db, targets)
        previous = permitted_sync_state(db, target)
        if target not in targets or previous is None:
            raise LocalCommandError("Calendar sync requires explicit account and calendar permission")

        def require_current():
            if permitted_sync_state(db, target) != previous:
                raise LocalCommandError("Calendar permission or sync state changed during fetch")
            if google_account_binding(db, account) != bound_email:
                raise LocalCommandError("Calendar account binding changed during fetch")

        token = previous[0]
        if token is not None:
            try:
                events, next_token = fetch_events(list_events, account, calendar, token, require_current)
            except CalendarSyncTokenExpired:
                token = None
        full = token is None
        if full:
            try:
                events, next_token = fetch_events(list_events, account, calendar, None, require_current)
            except CalendarSyncTokenExpired:
                raise LocalCommandError("Calendar full sync failed with HTTP 410") from None
        with db:
            db.execute("BEGIN IMMEDIATE")
            require_current()
            now = timestamp(datetime.now(UTC).isoformat())
            active = set()
            cancelled = set()
            try:
                for source_id, event in events.items():
                    if event.get("status") == "cancelled":
                        cancelled.add(source_id)
                    else:
                        upsert_event(db, target, calendar, event, now)
                        active.add(source_id)
            except (KeyError, AttributeError, OverflowError, TypeError, ValueError, ZoneInfoNotFoundError):
                raise LocalCommandError("Invalid Calendar event fields") from None
            if full:
                cancelled.update(source_id for (source_id,) in db.execute("""
                    SELECT source_id FROM records WHERE source='calendar' AND account=? AND deleted=0
                """, (target,)) if source_id not in active)
            for source_id in cancelled:
                removed = db.execute("""
                    UPDATE records SET deleted=1
                    WHERE source='calendar' AND account=? AND source_id=? AND deleted=0 RETURNING id
                """, (target, source_id)).fetchone()
                if removed is not None:
                    remove_chunk(db, removed[0])
            db.execute("""
                INSERT INTO sync_state(source, account, token, last_success) VALUES ('calendar', ?, ?, ?)
                ON CONFLICT(source, account) DO UPDATE SET token=excluded.token, last_success=excluded.last_success
            """, (target, next_token, now))
    return {"full": full, "events": len(active)}
