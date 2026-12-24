import os
import re
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .calendar import allowed_targets, update_event_times
from .errors import LocalCommandError
from .query import encode
from .visibility import ensure_permission_revision


CHUNK_CHARACTERS = 2400
MAX_TRANSCRIPT_BYTES = 8 * 1024 * 1024
FILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def valid_id(value):
    return isinstance(value, str) and FILE_ID.fullmatch(value) is not None


def recording_scope(config):
    options = config.get("plaud", {})
    if not isinstance(options, dict) or not isinstance(ids := options.get("recording_ids", []), list):
        raise LocalCommandError("Configure Plaud recording_ids as an array of recording IDs.")
    if not all(valid_id(identifier) for identifier in ids):
        raise LocalCommandError("Invalid Plaud recording ID in the allow-list.")
    return {sha256(identifier.encode()).hexdigest(): identifier for identifier in ids}


def calendar_links(config, recordings):
    if not recordings:
        return {}
    mappings = config["plaud"].get("calendar_records", {})
    if not isinstance(mappings, dict):
        raise LocalCommandError("Configure Plaud calendar_records as a table.")
    links = {}
    for key, identifier in recordings.items():
        if identifier in mappings:
            target = mappings[identifier]
            links[key] = None
            if (isinstance(target, list) and len(target) == 3
                    and all(isinstance(value, str) and value.strip() and "\x00" not in value for value in target)):
                links[key] = (encode(target[:2]), target[2])
    return links


def fetch_transcript(identifier):
    if not valid_id(identifier):
        raise LocalCommandError("Invalid Plaud recording ID.")
    env = dict(os.environ, PLAUD_TELEMETRY_DISABLED="1", PLAUD_NO_UPDATE_NOTIFIER="1")
    try:
        local = Path.cwd() / "local"
        local.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(prefix=".plaud-", dir=local) as directory:
            path = Path(directory) / "transcript.txt"
            # CLI 0.3.15 can exit successfully without creating the output file.
            subprocess.run(["plaud", "transcript", identifier, "--output", str(path)], cwd=directory, env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=60, check=True)
            with path.open("rb") as output:
                raw = output.read(MAX_TRANSCRIPT_BYTES + 1)
            if len(raw) <= MAX_TRANSCRIPT_BYTES:
                body = raw.decode("utf-8")
                if body.strip() and "\x00" not in body:
                    return body
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    raise LocalCommandError("Could not read a Plaud transcript. Check CLI availability and authorization.")


def calendar_matches(db, config, links):
    if links and not isinstance(config.get("calendar", {}), dict):
        raise LocalCommandError("Invalid Calendar account allow-list.")
    targets = allowed_targets(config) if links else set()
    matches = {}
    for key, target in links.items():
        if target is None:
            continue
        account, source_id = target
        if account in targets:
            row = db.execute("""
                SELECT r.id, r.event_id, r.created_at, c.ends_at, a.permission_revision FROM records r
                JOIN allow_list a ON (a.source, a.target)=(r.source, r.account)
                LEFT JOIN chunks c ON c.first_record_id=r.id
                WHERE r.source='calendar' AND r.kind='event' AND r.account=? AND r.source_id=?
                  AND r.deleted=0 AND a.local_storage=1
            """, (account, source_id)).fetchone()
            if row is not None:
                matches[key] = row
    return matches


def link_event(db, match):
    record, event, start, end, _ = match
    if event is None:
        event = db.execute("INSERT INTO events(starts_at, ends_at) VALUES (?, ?)", (start, end)).lastrowid
        db.execute("UPDATE records SET event_id=? WHERE id=?", (event, record))
    else:
        update_event_times(db, event, start, end)
    return event


def retire(db, records):
    db.executemany("""
        DELETE FROM plaud_fts WHERE rowid IN (SELECT id FROM chunks WHERE first_record_id=?)
    """, ((record,) for record in records))
    db.executemany("UPDATE records SET deleted=1, event_id=NULL WHERE id=?", ((record,) for record in records))


def store_transcript(db, key, body, event, fetched, active):
    changed = False
    for start in range(0, len(body), CHUNK_CHARACTERS):
        part = body[start:start + CHUNK_CHARACTERS]
        source_id = f"{key}:{start}"
        active.pop(source_id, None)
        reference = f"plaud:{key}#chars={start}-{start + len(part)}"
        row = db.execute("""
            INSERT INTO records(source, account, source_id, kind, created_at, fetched_at, body,
                                original_ref, channel_id, fingerprint, event_id)
            VALUES ('plaud', 'local', ?, 'transcript', '', ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, account, source_id) DO UPDATE SET
                fetched_at=excluded.fetched_at, body=excluded.body, original_ref=excluded.original_ref,
                fingerprint=excluded.fingerprint, event_id=excluded.event_id, deleted=0
            WHERE (records.fingerprint, records.deleted, records.event_id)
               IS NOT (excluded.fingerprint, 0, excluded.event_id)
            RETURNING id
        """, (source_id, fetched, part, reference, key, sha256(part.encode()).hexdigest(), event)).fetchone()
        if row is not None:
            record, = row
            chunk, = db.execute("""
                INSERT INTO chunks(first_record_id, starts_at, ends_at, body) VALUES (?, '', '', ?)
                ON CONFLICT(first_record_id) DO UPDATE SET body=excluded.body
                RETURNING id
            """, (record, part)).fetchone()
            db.execute("INSERT OR IGNORE INTO chunk_records VALUES (?, ?)", (chunk, record))
            db.execute("DELETE FROM plaud_fts WHERE rowid=?", (chunk,))
            db.execute("INSERT INTO plaud_fts(rowid, body) VALUES (?, ?)", (chunk, part))
            changed = True
    retire(db, active.values())
    return changed or bool(active)


def require_current_scope(db, config, token, links, matches):
    row = db.execute("SELECT token FROM sync_state WHERE source='plaud' AND account='local'").fetchone()
    if row != (token,):
        raise LocalCommandError("Plaud sync scope changed. Run sync again.")
    if calendar_matches(db, config, links) != matches:
        raise LocalCommandError("A mapped Calendar record or its permission changed. Run sync again.")


def sync_plaud(config):
    recordings = recording_scope(config)
    database = Path(config["storage"]["database"])
    result = {"changed": 0, "unchanged": 0, "withdrawn": 0}
    if not recordings and not database.exists():
        return result
    database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(database, timeout=60)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(Path(__file__).with_name("schema.sql").read_text())
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS plaud_fts USING fts5(body, tokenize='trigram')")
        token = uuid4().hex
        db.execute("""
            INSERT INTO sync_state(source, account, token) VALUES ('plaud', 'local', ?)
            ON CONFLICT(source, account) DO UPDATE SET token=excluded.token
        """, (token,))
        active, withdrawn = {}, {}
        for record, source_id, key in db.execute("""
            SELECT id, source_id, channel_id FROM records WHERE source='plaud' AND deleted=0
        """):
            groups = active if key in recordings else withdrawn
            groups.setdefault(key, {})[source_id] = record
        for group in withdrawn.values():
            retire(db, group.values())
        result["withdrawn"] = len(withdrawn)

        try:
            links = calendar_links(config, recordings)
            if links:
                ensure_permission_revision(db)
            matches = calendar_matches(db, config, links)
        except LocalCommandError:
            db.execute("UPDATE records SET event_id=NULL WHERE source='plaud' AND event_id IS NOT NULL")
            db.commit()
            raise
        for key in recordings:
            event = matches[key][1] if key in matches else None
            db.execute("""
                UPDATE records SET event_id=NULL
                WHERE source='plaud' AND channel_id=? AND event_id IS NOT ?
            """, (key, event))

        # Publish the new scope before fetching and invalidate any older run on this database.
        db.commit()
        if matches.keys() != links.keys():
            raise LocalCommandError("A Plaud Calendar mapping is invalid, missing or is not authorized.")
        if not recordings:
            return result

        transcripts = {}
        for key, identifier in recordings.items():
            with db:
                db.execute("BEGIN")
                require_current_scope(db, config, token, links, matches)
            transcripts[key] = fetch_transcript(identifier)

        try:
            db.execute("BEGIN IMMEDIATE")
            require_current_scope(db, config, token, links, matches)
            fetched = datetime.now(UTC).isoformat(timespec="microseconds")
            events = {}
            for key, body in transcripts.items():
                event = None
                if key in matches:
                    match = matches[key]
                    if match[0] not in events:
                        events[match[0]] = link_event(db, match)
                    event = events[match[0]]
                changed = store_transcript(db, key, body, event, fetched, active.get(key, {}))
                result["changed" if changed else "unchanged"] += 1
        except sqlite3.Error:
            raise LocalCommandError("Could not store Plaud transcripts.") from None
    return result
