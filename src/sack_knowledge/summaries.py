import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

from .visibility import visible_record


BODY_LIMITS = {"thread": 1200, "meeting": 1200, "day": 1200, "person": 600, "project": 600}
MAX_RECORDS = 100
MAX_INPUT_TEXT = 120_000
RECORD_FIELDS = ("id", "source", "created_at", "original_ref", "title", "body")


def has_summary_inputs(db):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='summary_inputs'").fetchone() is not None


def person_link(alias, target):
    return f"""EXISTS (
        SELECT 1 FROM record_person_links l JOIN persons p ON p.id=l.person_id
        WHERE l.record_id={alias}.id AND p.id={target}
    )"""


VISIBLE_SUMMARY = f"""
    item.state='valid'
    AND EXISTS (SELECT 1 FROM summary_inputs i WHERE i.item_id=item.id)
    AND NOT EXISTS (
        SELECT 1 FROM summary_inputs i WHERE i.item_id=item.id AND NOT EXISTS (
            SELECT 1 FROM records input WHERE input.id=i.record_id AND {visible_record("input")}
                AND (item.target_kind<>'person' OR {person_link("input", "item.target_id")})
        )
    )
"""


@contextmanager
def open_summary_database(database):
    uri = Path(database).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=60)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.executescript("BEGIN IMMEDIATE;\n" + Path(__file__).with_name("schema.sql").read_text())
        yield db


def bounded_text(value, limit):
    if type(value) is not str or len(value) > limit or not value.strip() or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def record_correction(database, *, corrected_at, target, rule):
    """Store an operator-supplied correction for summaries or overviews."""
    day = date.fromisoformat(corrected_at).isoformat()
    if (day != corrected_at or target not in ("summary", "overview")
            or not bounded_text(rule, 500) or rule.splitlines() != [rule]):
        raise ValueError("Use YYYY-MM-DD, summary or overview, and a single line of up to 500 characters")
    with open_summary_database(database) as db, db:
        return db.execute("INSERT INTO corrections(corrected_at, target, rule) VALUES (?, ?, ?)",
                          (day, target, rule.strip())).lastrowid


def is_id(value):
    return type(value) is int and 0 < value < 2**63


def target_day(kind, target):
    if type(kind) is not str or kind not in BODY_LIMITS or not is_id(target):
        raise ValueError("Invalid summary target")
    return date.fromisoformat(f"{target:08d}").isoformat() if kind == "day" else None


def release_pending_summary(database, *, target_kind, target_id):
    """Let an operator make a single pending target eligible for generation."""
    target_day(target_kind, target_id)
    with open_summary_database(database) as db, db:
        return db.execute("""
            UPDATE ai_extracted_items AS item SET state='invalid'
            WHERE item.target_kind=? AND item.target_id=? AND item.state='pending'
              AND EXISTS (SELECT 1 FROM summary_inputs i WHERE i.item_id=item.id)
        """, (target_kind, target_id)).rowcount > 0


def scoped_records(db, kind, target, ids, day):
    where, params = {
        "thread": ("1", ()),
        "meeting": ("r.event_id=?", (target,)),
        "day": ("substr(r.created_at, 1, 10)=?", (day,)),
        "person": (person_link("r", "?"), (target,)),
        "project": ("r.project_id=?", (target,)),
    }[kind]
    records = db.execute(f"""
        SELECT {', '.join('r.' + field for field in RECORD_FIELDS)}, r.account, r.channel_id,
               r.source_id, r.reply_source_id
        FROM records r WHERE r.id IN (SELECT value FROM json_each(?))
            AND {visible_record()} AND {where}
        ORDER BY r.id
    """, (json.dumps(ids), *params)).fetchall()
    if len(records) != len(ids) or (kind == "thread" and not thread_members(records, target)):
        return None
    return [{field: row[field] for field in RECORD_FIELDS} for row in records]


def thread_members(records, target):
    root = next((row for row in records if row["id"] == target), None)
    if root is None or root["source"] not in ("gmail", "discord"):
        return False
    scope = (root["source"], root["account"], root["channel_id"])
    if not all((row["source"], row["account"], row["channel_id"]) == scope for row in records):
        return False
    if root["source"] == "gmail":
        return True
    parents = {row["source_id"]: row["reply_source_id"] for row in records}
    for source_id in parents:
        seen = set()
        while source_id != root["source_id"]:
            if source_id not in parents or source_id in seen:
                return False
            seen.add(source_id)
            source_id = parents[source_id]
    return True


def validated_output(result, target, ids, limit):
    if (type(result) is not dict or len(result) != 3 or any(type(key) is not str for key in result)
            or result.keys() != {"target_id", "body", "evidence_ids"}):
        return None
    body, evidence = result["body"], result["evidence_ids"]
    if (not is_id(result["target_id"]) or result["target_id"] != target or not bounded_text(body, limit)
            or type(evidence) is not list or not 1 <= len(evidence) <= len(ids)
            or not all(is_id(record) and record in ids for record in evidence)
            or len(set(evidence)) != len(evidence)):
        return None
    return body.strip(), json.dumps(evidence)


def generate_summary(database, *, target_kind, target_id, record_ids, model, generator):
    """Generate one explicitly scoped, local-only summary using a trusted local callable."""
    day = target_day(target_kind, target_id)
    if (not isinstance(record_ids, (list, tuple)) or not 1 <= len(record_ids) <= MAX_RECORDS
            or not all(is_id(record) for record in record_ids) or len(set(record_ids)) != len(record_ids)):
        raise ValueError("Provide 1 to 100 distinct integer record IDs")
    if not bounded_text(model, 120) or not callable(generator):
        raise ValueError("Specify a model label and a trusted local callable")
    ids = tuple(sorted(record_ids))
    limit = BODY_LIMITS[target_kind]
    invalid = {"state": "invalid", "id": None}
    with open_summary_database(database) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA data_version").fetchone()[0]
            records = scoped_records(db, target_kind, target_id, ids, day)
            if records is None or sum(len(row["body"]) + len(row["title"] or "") for row in records) > MAX_INPUT_TEXT:
                return invalid
            previous = db.execute("""
                SELECT item.id, item.state FROM ai_extracted_items item
                WHERE item.target_kind=? AND item.target_id=?
                  AND EXISTS (SELECT 1 FROM summary_inputs i WHERE i.item_id=item.id)
            """, (target_kind, target_id)).fetchone()
            if previous and previous["state"] != "invalid":
                old_ids = tuple(row[0] for row in db.execute(
                    "SELECT record_id FROM summary_inputs WHERE item_id=? ORDER BY record_id", (previous["id"],)
                ))
                if old_ids == ids:
                    return {"state": previous["state"], "id": f"s:{previous['id']}"}
                db.execute("UPDATE ai_extracted_items SET state='invalid' WHERE id=?", (previous["id"],))
            corrections = db.execute("""
                SELECT corrected_at, rule FROM corrections WHERE target=? ORDER BY corrected_at, id
            """, ("overview" if target_kind in ("person", "project") else "summary",)).fetchall()

        output = None
        for _ in range(2):
            if db.execute("PRAGMA data_version").fetchone()[0] != version:
                return invalid
            try:
                result = generator({
                    "target_kind": target_kind, "target_id": target_id, "model": model, "body_limit": limit,
                    "records": [row.copy() for row in records], "corrections": [dict(row) for row in corrections],
                })
            except Exception:
                continue
            output = validated_output(result, target_id, ids, limit)
            if output is not None:
                break

        with db:
            db.execute("BEGIN IMMEDIATE")
            # Reject even a change that was reverted while the callback was running.
            if (db.execute("PRAGMA data_version").fetchone()[0] != version
                    or scoped_records(db, target_kind, target_id, ids, day) != records):
                return invalid
            body, evidence = output if output is not None else ("", "[]")
            state = "valid" if output is not None else "pending"
            generated_at = datetime.now(UTC).isoformat(timespec="microseconds")
            if previous is None:
                item_id = db.execute("""
                    INSERT INTO ai_extracted_items(target_kind, target_id, body, evidence_ids, model, generated_at, state)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (target_kind, target_id, body, evidence, model, generated_at, state)).lastrowid
            else:
                item_id = previous["id"]
                db.execute("""
                    UPDATE ai_extracted_items SET body=?, evidence_ids=?, model=?, generated_at=?, state=? WHERE id=?
                """, (body, evidence, model, generated_at, state, item_id))
                db.execute("DELETE FROM summary_inputs WHERE item_id=?", (item_id,))
            db.executemany("INSERT INTO summary_inputs(item_id, record_id) VALUES (?, ?)",
                           ((item_id, record) for record in ids))
            return {"state": state, "id": f"s:{item_id}"}
