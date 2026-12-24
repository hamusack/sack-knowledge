import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from sack_knowledge import summaries
from sack_knowledge.query import Query
from sack_knowledge.summaries import generate_summary, record_correction, release_pending_summary


@pytest.fixture
def corpus(tmp_path):
    database = tmp_path / "fixture.sqlite3"
    schema = Path(summaries.__file__).with_name("schema.sql").read_text()
    with closing(sqlite3.connect(database)) as db, db:
        # Exercise the additive upgrade from an existing database.
        db.executescript(schema.split("CREATE TABLE IF NOT EXISTS summary_inputs")[0])
        db.executescript("""
            INSERT INTO allow_list VALUES ('discord', 'fixture', 1, 1), ('discord', 'other', 1, 0);
            INSERT INTO persons VALUES (4, 'Fixture Person', NULL);
            INSERT INTO projects VALUES (5, 'Fixture Project', NULL);
            INSERT INTO events VALUES (6, '2025-01-01', NULL, 'Fixture Meeting');
        """)
        db.executemany("""
            INSERT INTO records(id, source, account, source_id, kind, created_at, fetched_at, body,
                                original_ref, channel_id, fingerprint, reply_source_id, project_id, event_id, deleted)
            VALUES (?, 'discord', ?, ?, 'message', ?, '2025-01-02', ?, ?, 'fixture-channel',
                    'fixture-fingerprint', ?, 5, 6, ?)
        """, (
            (1, "fixture", "root", "2025-01-01T09:00:00+00:00", "fixture root", "fixture:one", None, 0),
            (2, "fixture", "child", "2025-01-01T10:00:00+00:00", "fixture child", "fixture:two", "root", 0),
            (3, "other", "other", "2025-01-02T09:00:00+00:00", "fixture other", "fixture:three", None, 0),
            (4, "fixture", "deleted", "2025-01-01T09:00:00+00:00", "fixture deleted", "fixture:four", "root", 1),
        ))
        db.executescript("""
            INSERT INTO record_person_links VALUES (1, 4, 'sender'), (2, 4, 'mention');
            INSERT INTO ai_extracted_items(target_kind, target_id, body, evidence_ids, model, generated_at, state)
            VALUES ('record', 1, 'legacy fixture', '[1]', 'legacy', '2025-01-01', 'valid');
        """)
    config = {
        "storage": {"database": database, "query_log": tmp_path / "queries.jsonl"},
        "limits": {"search": 2000, "get": 6000, "count": 2000},
    }
    return database, Query(config), Query(config, default_external=True)


def run(database, generator, kind="thread", target=1, ids=(1, 2), model="fixture-local"):
    return generate_summary(database, target_kind=kind, target_id=target, record_ids=ids,
                            model=model, generator=generator)


def answer(request):
    return {"target_id": request["target_id"], "body": "generated fixture", "evidence_ids": [1]}


def unexpected(_):
    pytest.fail("The generator should have been skipped")


def write(database, sql, params=()):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(sql, params)


@pytest.mark.parametrize("kind,target", (("thread", 1), ("meeting", 6), ("day", 20250101),
                                        ("person", 4), ("project", 5)))
def test_generate_search_get_and_skip(corpus, kind, target):
    database, local, external = corpus
    assert external.search("legacy")["items"][0]["id"] == "r:1"
    requests = []

    def generate(request):
        requests.append(request)
        return answer(request)

    result = run(database, generate, kind, target)
    assert result["state"] == "valid"
    identifier = result["id"]
    assert [row["id"] for row in requests[0]["records"]] == [1, 2]
    assert requests[0]["records"][0]["original_ref"] == "fixture:one"
    item = local.get([identifier])["items"][0]
    assert item["body"] == "generated fixture"
    assert (item["target_kind"], item["target_id"], item["model"]) == (kind, target, "fixture-local")
    assert datetime.fromisoformat(item["generated_at"]).utcoffset() == timedelta(0)
    assert item["evidence_ids"] == ["r:1"]
    assert local.search("generated", person="4", project="5", start="2025-01-01", source="discord")["items"][0]["id"] == identifier
    assert local.search("generated", start="2025-01-02")["total"] == 0
    assert external.search("generated")["total"] == 0
    assert external.get([identifier])["items"] == []
    assert external.search("legacy")["items"][0]["id"] == "r:1"
    assert run(database, unexpected, kind, target, ids=(2, 1), model="another-label") == result


@pytest.mark.parametrize("change", [
    {"target_id": 2}, {"target_id": True}, {"body": "x" * 1201}, {"body": " "},
    {"body": "rejected\x00"}, {"body": "\ud800"}, {"evidence_ids": []},
    {"evidence_ids": [1, 1]}, {"evidence_ids": [1, 3]}, {"evidence_ids": [4]},
    {"evidence_ids": [999]}, {"evidence_ids": ["1"]}, {"evidence_ids": [True]},
    {"evidence_ids": (1,)}, {"rule": "rejected"},
])
def test_bad_outputs_retry_and_leave_empty_pending(corpus, change):
    database, local, _ = corpus
    attempts = []

    def reject(request):
        attempts.append(request["target_id"])
        return {"target_id": 1, "body": "rejected fixture", "evidence_ids": [1]} | change

    result = run(database, reject)
    assert result["state"] == "pending"
    assert attempts == [1, 1]
    assert local.get([result["id"]])["items"] == []
    assert local.search("rejected")["total"] == 0
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT body, evidence_ids FROM ai_extracted_items WHERE state='pending'").fetchone() == ("", "[]")
    assert run(database, unexpected) == result
    write(database, "UPDATE records SET body='modified' WHERE id=2")
    assert run(database, answer)["state"] == "valid"


def test_corrections_and_success_on_retry(corpus):
    database, _, _ = corpus
    record_correction(database, corrected_at="2025-01-02", target="summary", rule="Use fixture dates")
    record_correction(database, corrected_at="2025-01-01", target="summary", rule="Use fixture names")
    record_correction(database, corrected_at="2025-01-01", target="overview", rule="Use fixture roles")
    for rule in ("two\nlines", "trailing\n", "x" * 501, " "):
        with pytest.raises(ValueError):
            record_correction(database, corrected_at="2025-01-01", target="summary", rule=rule)
    attempts = []

    def retry(request):
        attempts.append(request)
        if len(attempts) == 1:
            request["records"][0]["body"] = "modified in callback"
            request["corrections"].clear()
            raise RuntimeError("rejected fixture")
        assert request["records"][0]["body"] == "fixture root"
        assert request["corrections"] == [
            {"corrected_at": "2025-01-01", "rule": "Use fixture names"},
            {"corrected_at": "2025-01-02", "rule": "Use fixture dates"},
        ]
        return answer(request)

    assert run(database, retry)["state"] == "valid"
    assert len(attempts) == 2

    def overview(request):
        assert request["body_limit"] == 600
        assert request["corrections"] == [{"corrected_at": "2025-01-01", "rule": "Use fixture roles"}]
        return answer(request)

    assert run(database, overview, "person", 4)["state"] == "valid"


def test_human_releases_only_one_pending_target_after_correction(corpus):
    database, local, _ = corpus
    pending = run(database, lambda _: None)
    other_pending = run(database, lambda _: None, "thread", 3, (3,))
    valid = run(database, answer, "meeting", 6)
    record_correction(database, corrected_at="2025-01-01", target="summary", rule="Use fixture dates")
    assert run(database, unexpected) == pending
    assert not release_pending_summary(database, target_kind="meeting", target_id=6)
    assert not release_pending_summary(database, target_kind="meeting", target_id=999)
    assert release_pending_summary(database, target_kind="thread", target_id=1)
    assert not release_pending_summary(database, target_kind="thread", target_id=1)
    assert local.get([pending["id"]])["items"] == []

    def corrected(request):
        assert request["corrections"] == [{"corrected_at": "2025-01-01", "rule": "Use fixture dates"}]
        return answer(request)

    assert run(database, corrected) == {"state": "valid", "id": pending["id"]}
    assert run(database, unexpected, "thread", 3, (3,)) == other_pending
    assert run(database, unexpected, "meeting", 6) == valid


@pytest.mark.parametrize("extra_id", [3, 999])
def test_invalid_proposed_selection_preserves_existing_valid_summary(corpus, extra_id):
    database, local, _ = corpus
    write(database, "UPDATE records SET body=? WHERE id=3", ("x" * 120_001,))
    original = run(database, answer, "project", 5)

    assert run(database, unexpected, "project", 5, (1, 2, extra_id)) == {"state": "invalid", "id": None}
    assert local.search("generated")["items"][0]["id"] == original["id"]
    assert local.get([original["id"]])["items"][0]["body"] == "generated fixture"
    assert run(database, unexpected, "project", 5) == original


@pytest.mark.parametrize("kind,target,ids", [
    ("thread", 1, (2,)), ("thread", 1, (1, 3)), ("thread", 1, (1, 4)), ("thread", 1, (1, 999)),
    ("meeting", 999, (1,)), ("day", 20250101, (1, 3)), ("person", 4, (1, 3)), ("project", 999, (1,)),
])
def test_reject_entire_unavailable_or_wrong_scope(corpus, kind, target, ids):
    database, _, _ = corpus
    assert run(database, unexpected, kind, target, ids)["state"] == "invalid"


@pytest.mark.parametrize("sql", [
    "UPDATE records SET body='updated' WHERE id=2",
    "UPDATE records SET deleted=1 WHERE id=2",
    "DELETE FROM records WHERE id=2",
    "UPDATE allow_list SET local_storage=0 WHERE target='other'",
    "DELETE FROM allow_list WHERE target='other'",
])
def test_any_supplied_input_can_invalidate(corpus, sql):
    database, local, _ = corpus
    result = run(database, answer, "project", 5, (1, 2, 3))
    write(database, sql)
    identifier = result["id"]
    assert local.search("generated")["total"] == 0
    assert local.get([identifier])["items"] == []
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT state FROM ai_extracted_items WHERE id=?", (int(identifier[2:]),)).fetchone() == ("invalid",)


def test_changed_selection_and_removed_person_link(corpus):
    database, local, _ = corpus
    result = run(database, answer, "person", 4)
    write(database, "DELETE FROM record_person_links WHERE record_id=2")
    assert local.get([result["id"]])["items"] == []
    assert run(database, unexpected, "person", 4)["state"] == "invalid"
    write(database, "INSERT INTO record_person_links VALUES (2, 4, 'mention')")
    assert local.get([result["id"]])["items"] == []
    assert run(database, answer, "person", 4)["state"] == "valid"
    assert run(database, answer, "person", 4, (1,))["state"] == "valid"
    assert run(database, unexpected, "person", 4, (1,))["state"] == "valid"


def test_thread_membership_uses_gmail_thread_or_selected_discord_reply_path(corpus):
    database, _, _ = corpus
    write(database, "UPDATE records SET reply_source_id='child', deleted=0 WHERE id=4")
    assert run(database, unexpected, ids=(1, 4))["state"] == "invalid"
    assert run(database, answer, ids=(1, 2, 4))["state"] == "valid"
    write(database, "UPDATE records SET source='gmail', reply_source_id=NULL WHERE id IN (1, 2, 4)")
    write(database, "INSERT INTO allow_list VALUES ('gmail', 'fixture', 1, 0)")
    assert run(database, answer, ids=(1, 4))["state"] == "valid"
    write(database, "UPDATE records SET channel_id='different-thread' WHERE id=4")
    assert run(database, unexpected, ids=(1, 4))["state"] == "invalid"


def test_unchanged_originals_skip_but_restored_access_requires_regeneration(corpus):
    database, local, _ = corpus
    result = run(database, answer, "project", 5, (1, 3))
    write(database, "UPDATE records SET fetched_at='2025-02-01' WHERE id=3")
    assert run(database, unexpected, "project", 5, (1, 3)) == result
    write(database, "UPDATE allow_list SET external_ai=1 WHERE target='other'")
    assert run(database, unexpected, "project", 5, (1, 3)) == result
    write(database, "UPDATE allow_list SET local_storage=0 WHERE target='other'")
    write(database, "UPDATE allow_list SET local_storage=1 WHERE target='other'")
    assert local.get([result["id"]])["items"] == []
    assert run(database, answer, "project", 5, (1, 3))["state"] == "valid"


def test_partial_schema_upgrade_and_sqlite_replacement(corpus):
    database, local, _ = corpus
    write(database, """
        CREATE TABLE summary_inputs (
            item_id INTEGER NOT NULL REFERENCES ai_extracted_items(id) ON DELETE CASCADE,
            record_id INTEGER NOT NULL, PRIMARY KEY(item_id, record_id)
        )
    """)
    result = run(database, answer, "project", 5, (1, 3))
    write(database, """
        INSERT OR REPLACE INTO records(id, source, account, source_id, kind, created_at, fetched_at, body,
                                       original_ref, channel_id, fingerprint, project_id)
        SELECT id, source, account, source_id, kind, created_at, fetched_at, 'replacement',
               original_ref, channel_id, fingerprint, project_id FROM records WHERE id=3
    """)
    assert local.get([result["id"]])["items"] == []
    assert run(database, answer, "project", 5, (1, 3))["state"] == "valid"
    write(database, "INSERT OR REPLACE INTO allow_list VALUES ('discord', 'other', 0, 0)")
    write(database, "INSERT OR REPLACE INTO allow_list VALUES ('discord', 'other', 1, 0)")
    assert local.get([result["id"]])["items"] == []


@pytest.mark.parametrize("sql", [
    "UPDATE records SET body='updated' WHERE id=2",
    "UPDATE records SET deleted=1 WHERE id=2",
    "UPDATE allow_list SET local_storage=0 WHERE target='fixture'",
])
def test_concurrent_changes_discard_valid_or_rejected_output(corpus, sql):
    database, local, _ = corpus
    calls = []

    def generate(request):
        calls.append(request)
        write(database, sql)
        return answer(request) if "body" in sql else None

    assert run(database, generate) == {"state": "invalid", "id": None}
    assert len(calls) == 1
    assert local.search("generated")["total"] == 0
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT count(*) FROM ai_extracted_items WHERE target_kind='thread'").fetchone() == (0,)


def test_concurrent_generation_cannot_overwrite_winner(corpus):
    database, local, _ = corpus

    def generate(request):
        assert run(database, answer)["state"] == "valid"
        return answer(request) | {"body": "stale fixture"}

    assert run(database, generate)["state"] == "invalid"
    assert local.search("stale")["total"] == 0
    assert local.search("generated")["total"] == 1


def test_concurrent_change_and_restore_discards_snapshot(corpus):
    database, local, _ = corpus

    def generate(request):
        write(database, "UPDATE allow_list SET local_storage=0 WHERE target='fixture'")
        write(database, "UPDATE allow_list SET local_storage=1 WHERE target='fixture'")
        return answer(request)

    assert run(database, generate)["state"] == "invalid"
    assert local.search("generated")["total"] == 0
