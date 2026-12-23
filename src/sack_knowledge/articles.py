import sqlite3
from contextlib import closing
from datetime import UTC, date as calendar_date, datetime, time
from hashlib import sha256
from pathlib import Path

from .errors import LocalCommandError


def import_article(config, file, article_id, title, date):
    article_id, title = article_id.strip(), title.strip()
    if not article_id or not title or "\x00" in article_id + title:
        raise LocalCommandError("Provide a nonempty article ID and title without NUL characters.")
    try:
        authored = calendar_date.fromisoformat(date)
        if date != authored.isoformat():
            raise ValueError
    except ValueError:
        raise LocalCommandError("Use a valid article date in YYYY-MM-DD format.") from None
    if not file.is_file() or file.suffix.lower() not in (".md", ".markdown"):
        raise LocalCommandError("Provide one Markdown file ending in .md or .markdown.")
    original_ref = file.resolve().as_uri()
    try:
        raw = file.read_bytes()
        body = raw.decode("utf-8")
    except (OSError, UnicodeError):
        raise LocalCommandError("Could not read the Markdown file as UTF-8.") from None
    if not body.strip() or "\x00" in body:
        raise LocalCommandError("Provide a nonempty Markdown file without NUL characters.")
    created = datetime.combine(authored, time(), UTC).isoformat(timespec="microseconds")
    fetched = datetime.now(UTC).isoformat(timespec="microseconds")
    fingerprint = sha256(raw).hexdigest()

    database = Path(config["storage"]["database"])
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database, timeout=60)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(Path(__file__).with_name("schema.sql").read_text())
        db.execute("BEGIN IMMEDIATE")
        # Article text must not contribute to the shared external ranking corpus.
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS article_fts USING fts5(body, tokenize='trigram')")
        changed = db.execute("""
            INSERT INTO records(source, account, source_id, kind, created_at, fetched_at,
                                title, body, original_ref, channel_id, fingerprint)
            VALUES ('article', 'local', ?, 'article', ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, account, source_id) DO UPDATE SET
                created_at=excluded.created_at, fetched_at=excluded.fetched_at, title=excluded.title,
                body=excluded.body, original_ref=excluded.original_ref, fingerprint=excluded.fingerprint,
                deleted=0
            WHERE (records.created_at, records.title, records.original_ref, records.fingerprint, records.deleted)
               IS NOT (excluded.created_at, excluded.title, excluded.original_ref, excluded.fingerprint, 0)
        """, (article_id, created, fetched, title, body, original_ref, article_id, fingerprint)).rowcount
        record_id, chunk_id = db.execute("""
            SELECT r.id, c.id FROM records r LEFT JOIN chunks c ON c.first_record_id=r.id
            WHERE r.source='article' AND r.account='local' AND r.source_id=?
        """, (article_id,)).fetchone()
        status = "unchanged"
        if chunk_id is None:
            chunk_id = db.execute("""
                INSERT INTO chunks(first_record_id, starts_at, ends_at, body) VALUES (?, ?, ?, ?)
            """, (record_id, created, created, body)).lastrowid
            db.execute("INSERT INTO chunk_records VALUES (?, ?)", (chunk_id, record_id))
            status = "imported"
        elif changed:
            db.execute("""
                UPDATE chunks SET starts_at=?, ends_at=?, body=?
                WHERE id=?
            """, (created, created, body, chunk_id))
            status = "updated"
        if status != "unchanged" or not db.execute(
            "SELECT 1 FROM article_fts WHERE rowid=?", (chunk_id,)
        ).fetchone():
            db.execute("DELETE FROM article_fts WHERE rowid=?", (chunk_id,))
            db.execute("INSERT INTO article_fts(rowid, body) VALUES (?, ?)", (chunk_id, body))
    return {"id": f"c:{chunk_id}", "status": status}
